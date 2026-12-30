"""Phase: Streamlined Bugfix Track (1 CEO Gate).

Autonomous pipeline on `shipyard/<run-id>/feature`:
1. QA / Triage reproduces the bug, diagnoses root cause, and writes a failing
   regression test (or verified reproduction command).
2. Developer implements the minimal, clean root-cause fix and verifies regression
   + full test suite pass.
3. Fresh-context Code Reviewer + fresh QA Engineer verify fix & regression suite
   with bounded rework (up to `max_task_fix_cycles`, default 3) + Architect escalation.
4. DevOps / Release Engineer prepares `<run_dir>/PR_SUMMARY.md` and changelog notes.
"""

import json
import os
import sys
import time
from pathlib import Path

_SCRIPT_DIR = (
    os.path.dirname(os.path.abspath(__file__))
    if "__file__" in globals()
    else next(
        (
            p
            for p in (
                os.path.expanduser("~/.gemini/config/skills/shipyard/scripts"),
                os.path.expanduser("~/.gemini/config/plugins/shipyard/skills/shipyard/scripts"),
            )
            if os.path.isdir(p)
        ),
        os.path.expanduser("~/.gemini/config/plugins/shipyard/skills/shipyard/scripts"),
    )
)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import common

repo_root = Path(args.get("repo_root") or (WORKSPACES[0] if WORKSPACES else os.getcwd())).resolve()
run_id = args["run_id"]
feedback = (args.get("feedback") or "").strip()

cfg = common.load_config(repo_root)
state = common.load_state(repo_root, run_id)
budget = common.resolve_budget(cfg, "bugfix", args)
rdir = common.run_dir_path(repo_root, run_id, cfg)
feature_branch = state["feature_branch"]
base_branch = state["base_branch"]
repo_profile = common.load_repo_profile(repo_root)

rework_cfg = cfg.get("rework") or {}
max_cycles = int(rework_cfg.get("max_task_fix_cycles", 3))
architect_escalation_enabled = bool(rework_cfg.get("architect_escalation", True))

qa_model = common.resolve_model(cfg, "qa")
dev_model = common.resolve_model(cfg, "developer_complex")
reviewer_model = common.resolve_model(cfg, "reviewer")
arch_model = common.resolve_model(cfg, "architect")
devops_model = common.resolve_model(cfg, "devops")

qa_report_path = rdir / "qa-report.md"
pr_summary_path = rdir / "PR_SUMMARY.md"

t0 = time.monotonic()

common.ensure_branch_checked_out(repo_root, feature_branch)
state["status"] = "running"
state["current_phase"] = "bugfix"
common.save_state(repo_root, run_id, state)

TRIAGE_SCHEMA = {
    "type": "object",
    "required": ["reproduced", "root_cause", "affected_files", "repro_command", "regression_test_path", "fix_plan"],
    "properties": {
        "reproduced": {"type": "boolean"},
        "root_cause": {"type": "string"},
        "affected_files": {"type": "array", "items": {"type": "string"}},
        "repro_command": {"type": "string"},
        "repro_output_summary": {"type": "string"},
        "regression_test_path": {"type": "string"},
        "fix_plan": {"type": "string"},
    },
}


def _commit_if_dirty(msg: str) -> str:
    rc, status_out, _ = common.git_run(repo_root, ["status", "--porcelain"], check=False)
    if rc == 0 and status_out.strip():
        common.git_run(repo_root, ["add", "-A"], check=False)
        common.git_run(repo_root, ["commit", "-m", msg], check=False)
    _, sha, _ = common.git_run(repo_root, ["rev-parse", "--short", "HEAD"], check=False)
    return sha or ""


async def run_bugfix(scope):
    profile_commands = (repo_profile or {}).get("commands") or {}
    cmd_overrides = (cfg.get("verification") or {}).get("commands_override") or {}
    effective_cmds = {k: (cmd_overrides.get(k) or profile_commands.get(k) or "") for k in ("build", "lint", "typecheck", "test", "e2e")}
    feedback_block = f"\n## CEO Revision Feedback\n{feedback}\n" if feedback else ""

    phase("Bug Triage & Regression Reproduction")
    triage_prompt = f"""You are the QA / Triage Engineer for `/shipyard` investigating a bug on `{feature_branch}`.
Repository root: `{repo_root}`

## Bug Report
{state['goal']}

## Clarifications
{json.dumps(state.get('clarifications') or {}, indent=2)}
{feedback_block}
## Known Repo Commands
{json.dumps(effective_cmds, indent=2)}

## Instructions
1. Locate the root cause in the codebase.
2. Write a failing regression test (committed or saved cleanly on `{feature_branch}`) that reproduces the exact bug, and run it to prove it fails BEFORE the fix (if a unit/integration test is not feasible, run a minimal reproducible command and explain why).
3. Do NOT fix the production bug yet—only reproduce, diagnose root cause, and outline a concise `fix_plan`.

Return structured JSON via `finish`."""

    triage = await agent(
        triage_prompt,
        schema=TRIAGE_SCHEMA,
        role="QA — Bug Repro & Triage",
        model=qa_model,
        workspace="inherit",
    )
    _commit_if_dirty(f"test(shipyard): add failing regression test for {state['slug']}")
    log("Triage root cause:", triage["root_cause"])

    phase("Developer — Root Cause Fix")
    dev_handle = agent(
        f"You are a Senior Software Engineer fixing a bug on `{feature_branch}` in `{repo_root}`. Make minimal, clean root-cause fixes without unrelated refactors, verify with real commands, and commit cleanly.",
        role="Dev — Bugfix",
        model=dev_model,
        workspace="inherit",
    )

    rejection_history = []
    cycles_used = 0
    try:
        fix_prompt = f"""Fix the bug diagnosed below on `{feature_branch}`.

## Bug Report
{state['goal']}
{feedback_block}
## Triage Findings
{json.dumps(triage, indent=2)}

## Known Verification Commands
{json.dumps(effective_cmds, indent=2)}

## Instructions
1. Implement the clean root-cause fix (do not weaken or delete the regression test).
2. Run the regression test AND full build/lint/typecheck/test suite; confirm everything passes.
3. Commit cleanly on `{feature_branch}` and return JSON via `finish`."""
        dev_res = await dev_handle(fix_prompt, common.DEV_SCHEMA)
        _commit_if_dirty(f"fix(shipyard): {state['slug']}")

        async def verify_bugfix(label: str) -> tuple[dict, dict]:
            phase(f"Independent Review & QA ({label})")
            diff_summary = common.get_diff_summary(repo_root, base_branch, feature_branch)
            bounded_diff = common.get_bounded_diff(repo_root, base_branch, feature_branch, max_chars=8000)

            async def run_rev(_):
                p = f"""You are an independent Code Reviewer auditing a bugfix on `{feature_branch}` ({label}).
Inspect changes (READ-ONLY). Changed files: {common.compact_json(diff_summary.get('changed_files') or [])}
Bug: {state['goal']}
Root cause: {triage['root_cause']}

## Bounded Diff (`{base_branch}..{feature_branch}`)
```diff
{bounded_diff}
```

Verify the fix truly addresses the root cause (not a band-aid), introduces no regressions or security issues, and has a solid regression test.
Return structured JSON via `finish`."""
                return await agent(p, schema=common.REVIEW_SCHEMA, role=f"Review Bugfix ({label})", model=reviewer_model, workspace="inherit")

            async def run_qa(_):
                p = f"""You are an independent QA Engineer verifying a bugfix on `{feature_branch}` ({label}).
Repository root: `{repo_root}` | Repro command: `{triage.get('repro_command')}` | Commands: {common.compact_json(effective_cmds)}
Changed files: {common.compact_json(diff_summary.get('changed_files') or [])}
1. Run the regression test AND full test/build/lint suite for real.
2. Confirm the bug is resolved and no regressions were introduced.
3. Write concise verification evidence to `{qa_report_path}`.
Return structured JSON via `finish`."""
                return await agent(p, schema=common.QA_SCHEMA, role=f"QA Bugfix ({label})", model=qa_model, workspace="inherit")

            pair = await parallel(["rev", "qa"], lambda k: run_rev(k) if k == "rev" else run_qa(k))
            return pair[0], pair[1]

        rev_res, qa_res = await verify_bugfix("pass-1")

        while (not (rev_res["approved"] and qa_res["passed"])) and (cycles_used < max_cycles):
            cycles_used += 1
            rejection_history.append({"cycle": cycles_used, "review": rev_res, "qa": qa_res})
            log(f"Bugfix rejected (cycle {cycles_used}/{max_cycles}); sending back to Developer.")
            rework_prompt = f"""Your bugfix did not pass verification (Cycle {cycles_used}/{max_cycles}).

Code Review approved: `{rev_res['approved']}`
Blocking review issues: {json.dumps(rev_res.get('blocking_issues') or [], indent=2)}

QA passed: `{qa_res['passed']}`
QA defects: {json.dumps(qa_res.get('blocking_defects') or [], indent=2)}

Fix every issue cleanly, re-run regression + full test suite, commit on `{feature_branch}`, and return JSON via `finish`."""
            dev_res = await dev_handle(rework_prompt, common.DEV_SCHEMA)
            _commit_if_dirty(f"fix(shipyard): address bugfix review/QA findings (cycle {cycles_used})")
            rev_res, qa_res = await verify_bugfix(f"fix-{cycles_used}")

        arch_diag = None
        if (not (rev_res["approved"] and qa_res["passed"])) and architect_escalation_enabled:
            rejection_history.append({"cycle": cycles_used + 1, "review": rev_res, "qa": qa_res})
            phase("Architect — Bugfix Escalation")
            esc_prompt = f"""You are the Software Architect intervening on a stuck bugfix on `{feature_branch}`.
Bug: {state['goal']}
Triage: {common.compact_json(triage)}
Rejection history (trimmed): {common.compact_json(common.summarize_rejection_history(rejection_history))}
Inspect `git -C "{repo_root}" diff {base_branch}..{feature_branch}` (read-only) and return diagnosis & recovery instructions via `finish`."""
            arch_diag = await agent(esc_prompt, schema=common.ARCHITECT_ESCALATION_SCHEMA, role="Architect — Bugfix Escalation", model=arch_model, workspace="inherit")
            if arch_diag["recoverable"]:
                dev_res = await dev_handle(
                    f"Architect recovery plan:\nRoot cause: {arch_diag['root_cause']}\nInstructions: {arch_diag['guidance_for_developer']}\n\nApply fix, verify tests pass, commit on `{feature_branch}`, and return JSON via `finish`.",
                    common.DEV_SCHEMA,
                )
                _commit_if_dirty("fix(shipyard): apply architect-guided bugfix")
                rev_res, qa_res = await verify_bugfix("post-architect")
    finally:
        del dev_handle

    if not (rev_res["approved"] and qa_res["passed"]):
        return {
            "status": "escalate_ceo",
            "triage": triage,
            "review": rev_res,
            "qa": qa_res,
            "architect_diagnosis": arch_diag,
            "qa_report_path": str(qa_report_path),
        }

    phase("DevOps — PR Summary")
    diff_info = common.get_diff_summary(repo_root, base_branch, feature_branch)
    devops_prompt = f"""You are the DevOps / Release Engineer writing a clean bugfix PR summary at `{pr_summary_path}` (repo-level artifacts only).
Bug: {state['goal']}
Root cause: {triage['root_cause']}
Regression test: {triage.get('regression_test_path')} ({triage.get('repro_command')})
QA Report: `{qa_report_path}`
Diff summary: {json.dumps(diff_info, indent=2)}
Update `CHANGELOG.md` if one already exists in the repo, commit any changelog edit on `{feature_branch}`, write `{pr_summary_path}`, and return JSON via `finish`."""
    devops_res = await agent(devops_prompt, schema=common.DEVOPS_SCHEMA, role="DevOps — Bugfix PR Summary", model=devops_model, workspace="inherit")
    _commit_if_dirty("chore(shipyard): update changelog for bugfix")

    return {
        "status": "completed",
        "triage": triage,
        "review": rev_res,
        "qa": qa_res,
        "devops": devops_res,
        "qa_report_path": str(qa_report_path),
        "pr_summary_path": devops_res["pr_summary_path"],
        "diff_summary": common.get_diff_summary(repo_root, base_branch, feature_branch),
    }


try:
    out = await with_budget(
        run_bugfix,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    common.record_metrics(state, "bugfix", toks, elapsed)
    state["artifacts"]["qa_report"] = out.get("qa_report_path")
    if out.get("pr_summary_path"):
        state["artifacts"]["pr_summary"] = out["pr_summary_path"]

    if out["status"] == "escalate_ceo":
        state["status"] = "escalate_ceo"
        state["current_phase"] = "bugfix"
    else:
        state["status"] = "awaiting_gate"
        state["pending_gate"] = "gate_1_release"
        state["current_phase"] = "release"

    common.save_state(repo_root, run_id, state)
    out["next_gate"] = state["pending_gate"]
    out["feature_branch"] = feature_branch
    out["tokens_used"] = toks
    out["elapsed_seconds"] = elapsed
    print(json.dumps(out, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    log("Bugfix hit budget cap:", exc)
    state["status"] = "budget_paused"
    state["current_phase"] = "bugfix"
    common.record_metrics(state, "bugfix", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "bugfix",
        "reason": str(exc),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
