"""Phase: Holistic Verification & Release Preparation.

Runs on the assembled `shipyard/<run-id>/feature` branch:
1. Optional targeted fix pass if CEO requested revisions at the final gate (`args["feedback"]`).
2. Bounded verification loop (up to `max_feature_fix_cycles`, default 2, + Architect escalation):
   - Fresh QA Engineer: runs full build/lint/typecheck/regression suite, authors & runs
     acceptance/integration tests mapped 1:1 to PM's `AC-*`, runs UI/browser verification
     if `ui_applicable` & tooling available, writes `<run_dir>/qa-report.md`.
   - Parallel fresh Holistic Code Reviewer (full feature diff security/spec audit) +
     UI/UX Designer visual/a11y review (when `ui_applicable` is true).
   - If any gate rejects: Developer fixes all blocking defects on feature branch and loops.
3. DevOps / Release Engineer prepares repo-level delivery artifacts (CI updates,
   `.env.example`, Dockerfile/scripts, CHANGELOG, and `<run_dir>/PR_SUMMARY.md`).
4. Sets state to `awaiting_gate` for the Final CEO Release Gate.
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
ceo_feedback = (args.get("feedback") or "").strip()

cfg = common.load_config(repo_root)
state = common.load_state(repo_root, run_id)
budget = common.resolve_budget(cfg, "verify_release", args)
rdir = common.run_dir_path(repo_root, run_id, cfg)
feature_branch = state["feature_branch"]
base_branch = state["base_branch"]
ui_applicable = bool(state.get("ui_applicable"))
repo_profile = common.load_repo_profile(repo_root)

rework_cfg = cfg.get("rework") or {}
max_cycles = int(rework_cfg.get("max_feature_fix_cycles", 2))
architect_escalation_enabled = bool(rework_cfg.get("architect_escalation", True))

qa_model = common.resolve_model(cfg, "qa")
reviewer_model = common.resolve_model(cfg, "reviewer")
uiux_model = common.resolve_model(cfg, "uiux")
dev_model = common.resolve_model(cfg, "developer_complex")
arch_model = common.resolve_model(cfg, "architect")
devops_model = common.resolve_model(cfg, "devops")

spec_file = state["artifacts"].get("spec", "")
tech_file = state["artifacts"].get("tech_spec", "")
ux_file = state["artifacts"].get("ux_spec", "")
qa_report_path = rdir / "qa-report.md"
review_report_path = rdir / "review-report.md"
pr_summary_path = rdir / "PR_SUMMARY.md"

t0 = time.monotonic()

common.ensure_branch_checked_out(repo_root, feature_branch)
state["status"] = "running"
state["current_phase"] = "verify_release"
common.save_state(repo_root, run_id, state)


def _commit_if_dirty(msg: str) -> str:
    rc, status_out, _ = common.git_run(repo_root, ["status", "--porcelain"], check=False)
    if rc == 0 and status_out.strip():
        common.git_run(repo_root, ["add", "-A"], check=False)
        common.git_run(repo_root, ["commit", "-m", msg], check=False)
    _, sha, _ = common.git_run(repo_root, ["rev-parse", "--short", "HEAD"], check=False)
    return sha or ""


async def run_verify_and_release(scope):
    profile_commands = (repo_profile or {}).get("commands") or {}
    cmd_overrides = (cfg.get("verification") or {}).get("commands_override") or {}
    effective_cmds = {k: (cmd_overrides.get(k) or profile_commands.get(k) or "") for k in ("build", "lint", "typecheck", "test", "e2e")}
    ui_visual_enabled = bool((cfg.get("verification") or {}).get("ui_visual_check", True)) and ui_applicable

    # Apply CEO revision feedback first if this is a post-gate revision re-run
    if ceo_feedback:
        phase("CEO Revision Implementation")
        rev_dev_prompt = f"""You are a Senior Software Engineer (`developer`) addressing CEO Final Gate revision feedback on `{feature_branch}`.
Repository root: `{repo_root}`
Product Spec: `{spec_file}` | Tech Spec: `{tech_file}`{f' | UX Spec: `{ux_file}`' if ux_file else ''}

## CEO Revision Feedback (MUST address completely)
{ceo_feedback}

Implement the requested changes cleanly, update/add tests, run verification commands ({json.dumps(effective_cmds)}), commit on `{feature_branch}`, and return JSON via `finish`."""
        await agent(
            rev_dev_prompt,
            schema=common.DEV_SCHEMA,
            role="Dev — CEO Revisions",
            model=dev_model,
            workspace="inherit",
        )
        _commit_if_dirty("fix(shipyard): address CEO final gate revision feedback")

    async def run_verification_pass(pass_label: str, prev_ver: dict | None = None) -> dict:
        run_qa_flag = True if prev_ver is None else (not prev_ver["qa"]["passed"])
        run_rev_flag = True if prev_ver is None else (not prev_ver["review"]["approved"])
        run_ux_flag = ui_applicable and (True if prev_ver is None else (not prev_ver["uiux_review"]["approved"]))

        if run_qa_flag:
            phase(f"QA Verification ({pass_label})")
            ui_qa_instructions = (
                "4. UI Verification: Because `ui_applicable` is true, check whether Playwright, Cypress, Vitest/Jest DOM, or headless browser tooling is available in the repo/environment. Run real browser/visual/E2E checks if available; otherwise run component/DOM/a11y tests and clearly report the exact verification mode in `ui_verification_mode`."
                if ui_visual_enabled
                else "4. UI Verification: Not applicable (non-UI task); set `ui_verification_mode` to `skipped (non-UI)`."
            )

            qa_prompt = f"""You are an independent QA Engineer (`qa`) executing full feature verification for `/shipyard` ({pass_label}).
Repository root: `{repo_root}` | Branch: `{feature_branch}` (base: `{base_branch}`)

## Inputs to Read First
- Product Spec & Acceptance Criteria: `{spec_file}`
- Tech Spec: `{tech_file}`
- Known Repo Commands: {common.compact_json(effective_cmds)}

## Responsibilities
1. Detect and run the full real repository verification suite (build, lint, typecheck, existing regression tests). Never fabricate command results.
2. Author (or verify existing) integration/acceptance tests that map 1:1 to EVERY Acceptance Criterion (`AC-*`) in `{spec_file}`, run them, and commit any new test files cleanly on `{feature_branch}`.
3. If any check fails or any AC cannot be proven with real execution, set `passed: false` and list exact actionable `blocking_defects`.
{ui_qa_instructions}
5. Write a detailed Markdown QA report to `{qa_report_path}` including an explicit AC Traceability Matrix and command logs.

Return structured JSON via `finish`."""
            qa_res = await agent(
                qa_prompt,
                schema=common.QA_SCHEMA,
                role=f"QA Engineer ({pass_label})",
                model=qa_model,
                workspace="inherit",
            )
            _commit_if_dirty(f"test(shipyard): add/update QA acceptance tests ({pass_label})")
        else:
            log(f"Skipping QA ({pass_label}) — already passed in prior cycle.")
            qa_res = prev_ver["qa"]

        if run_rev_flag or run_ux_flag:
            phase(f"Holistic Code Review{' + UI/UX Audit' if run_ux_flag else ''} ({pass_label})")

        async def run_holistic_review(_):
            rev_prompt = f"""You are an independent Principal Code Reviewer (`reviewer`) performing the HOLISTIC FINAL AUDIT for `/shipyard` ({pass_label}).
Repository root: `{repo_root}` | Diff to inspect (READ-ONLY): `git -C "{repo_root}" diff {base_branch}..{feature_branch}`

## Context
- Product Spec: `{spec_file}`
- Tech Spec: `{tech_file}`
- QA Report: `{qa_report_path}` (QA passed: `{qa_res['passed']}`)

## Audit Scope (Do NOT edit files)
1. Review the ENTIRE assembled diff across all tasks (including QA tests) for cross-task integration bugs, architectural drift, dead code, race conditions, and unhandled edge cases.
2. Security audit: auth/authz, injection (SQL/CMD/XSS), CSRF/SSRF, path traversal, secret exposure, insecure defaults, dependency risks.
3. Verify full compliance with all Acceptance Criteria in `{spec_file}`.
4. Set `approved: true` ONLY if there are ZERO blocking issues.

Return structured JSON via `finish`."""
            return await agent(
                rev_prompt,
                schema=common.REVIEW_SCHEMA,
                role=f"Holistic Review ({pass_label})",
                model=reviewer_model,
                workspace="inherit",
            )

        async def run_uiux_audit(_):
            ux_prompt = f"""You are the UI/UX Designer (`uiux`) performing post-build visual, UX, and accessibility review for `/shipyard` ({pass_label}).
Repository root: `{repo_root}` | Diff: `git -C "{repo_root}" diff {base_branch}..{feature_branch}`
UX Spec: `{ux_file or 'None — evaluate against Product Spec and UX best practices'}`
Product Spec: `{spec_file}`

Inspect the built UI code/styles/components (and any rendered output/screenshots from `{qa_report_path}` if available; READ-ONLY — do NOT edit source code).
Verify user flows, empty/loading/error states, design token consistency, responsiveness, and accessibility (keyboard nav, ARIA, contrast, semantic HTML).
Mark `approved: false` only for genuine UX/a11y regressions or missing required states; put polish suggestions in `non_blocking_notes`.

Return structured JSON via `finish`."""
            return await agent(
                ux_prompt,
                schema=common.UIUX_REVIEW_SCHEMA,
                role=f"UI/UX Review ({pass_label})",
                model=uiux_model,
                workspace="inherit",
            )

        if run_rev_flag and run_ux_flag:
            audit_results = await parallel(["review", "uiux"], lambda kind: run_holistic_review(kind) if kind == "review" else run_uiux_audit(kind))
            review_res, ux_review_res = audit_results[0], audit_results[1]
        elif run_rev_flag:
            review_res = await run_holistic_review("review")
            ux_review_res = (
                prev_ver["uiux_review"]
                if prev_ver is not None
                else {
                    "approved": True,
                    "summary": "Auto-skipped (non-UI task).",
                    "verification_method": "skipped",
                    "blocking_issues": [],
                    "non_blocking_notes": [],
                }
            )
        elif run_ux_flag:
            review_res = prev_ver["review"]
            ux_review_res = await run_uiux_audit("uiux")
        else:
            review_res = prev_ver["review"]
            ux_review_res = prev_ver["uiux_review"]

        all_passed = bool(qa_res["passed"] and review_res["approved"] and ux_review_res["approved"])
        return {
            "passed": all_passed,
            "qa": qa_res,
            "review": review_res,
            "uiux_review": ux_review_res,
        }

    history = []
    ver = await run_verification_pass("pass-1")
    cycle = 0

    while (not ver["passed"]) and (cycle < max_cycles):
        cycle += 1
        history.append({"cycle": cycle, **ver})
        log(f"Feature verification failed (fix cycle {cycle}/{max_cycles}). Dispatching Developer fix.")
        phase(f"Feature Defect Fix (Cycle {cycle})")

        fix_prompt = f"""You are a Senior Software Engineer (`developer`) fixing feature-level verification defects on `{feature_branch}` (Cycle {cycle}/{max_cycles}).
Repository root: `{repo_root}`

## Blocking Findings to Resolve
- QA passed: `{ver['qa']['passed']}`
  QA defects: {common.compact_json(ver['qa'].get('blocking_defects') or [])}
- Holistic Code Review approved: `{ver['review']['approved']}`
  Review blocking issues: {common.compact_json(ver['review'].get('blocking_issues') or [])}
- UI/UX Review approved: `{ver['uiux_review']['approved']}`
  UI/UX blocking issues: {common.compact_json(ver['uiux_review'].get('blocking_issues') or [])}

Fix EVERY blocking defect cleanly, run `{common.compact_json(effective_cmds)}`, commit on `{feature_branch}`, and return JSON via `finish`."""
        await agent(
            fix_prompt,
            schema=common.DEV_SCHEMA,
            role=f"Dev — Verify Fix {cycle}",
            model=dev_model,
            workspace="inherit",
        )
        _commit_if_dirty(f"fix(shipyard): resolve verification defects (cycle {cycle})")
        ver = await run_verification_pass(f"fix-{cycle}", prev_ver=ver)

    arch_diag = None
    if (not ver["passed"]) and architect_escalation_enabled:
        history.append({"cycle": cycle + 1, **ver})
        phase("Architect — Feature Verification Escalation")
        esc_prompt = f"""You are the Software Architect (`architect`) intervening after feature-level verification failed across {len(history)} pass(es) on `{feature_branch}`.
Repository root: `{repo_root}` | Spec: `{spec_file}` | Tech Spec: `{tech_file}`
Verification history (trimmed):
{common.compact_json(common.summarize_rejection_history(history))}

Inspect the codebase (read-only), identify the root cause, and determine if 1 final Architect-guided fix pass is `recoverable: true` or if CEO intervention is needed. Return JSON via `finish`."""
        arch_diag = await agent(
            esc_prompt,
            schema=common.ARCHITECT_ESCALATION_SCHEMA,
            role="Architect — Verify Escalation",
            model=arch_model,
            workspace="inherit",
        )
        if arch_diag["recoverable"]:
            guided_prompt = f"""Apply Architect's exact recovery plan on `{feature_branch}`:
Root cause: {arch_diag['root_cause']}
Instructions: {arch_diag['guidance_for_developer']}

Fix all issues, run verification commands, commit on `{feature_branch}`, and return JSON via `finish`."""
            await agent(
                guided_prompt,
                schema=common.DEV_SCHEMA,
                role="Dev — Architect Guided Fix",
                model=dev_model,
                workspace="inherit",
            )
            _commit_if_dirty("fix(shipyard): apply architect-guided verification fix")
            ver = await run_verification_pass("post-architect", prev_ver=ver)

    # Write durable Review summary artifact
    blocking_lines = []
    for item in ver["review"].get("blocking_issues") or []:
        if isinstance(item, dict):
            loc = f"{item.get('file', '?')}:{item.get('line', '')}".rstrip(":")
            blocking_lines.append(
                f"- **[{item.get('severity', 'HIGH')}]** `{loc}` — {item.get('issue', '')} (Fix: {item.get('required_fix', '')})"
            )
        else:
            blocking_lines.append(f"- {item}")

    review_md = [
        f"# Holistic Code Review & UI/UX Sign-Off (`{run_id}`)",
        "",
        f"- **Holistic Review Approved**: `{ver['review']['approved']}`",
        f"- **UI/UX Review Approved**: `{ver['uiux_review']['approved']}` ({ver['uiux_review'].get('verification_method', 'n/a')})",
        "",
        "## Holistic Review Summary",
        ver["review"]["summary"],
        "",
        "## Blocking Issues",
        "\n".join(blocking_lines) or "- None",
        "",
        "## Non-Blocking Notes",
        "\n".join(f"- {n}" for n in (ver["review"].get("non_blocking_notes") or [])) or "- None",
        "",
        "## UI/UX Summary",
        ver["uiux_review"]["summary"],
    ]
    common.atomic_write_text(review_report_path, "\n".join(review_md) + "\n")

    if not ver["passed"]:
        return {
            "status": "escalate_ceo",
            "verification": ver,
            "architect_diagnosis": arch_diag,
            "qa_report_path": str(qa_report_path),
            "review_report_path": str(review_report_path),
        }

    phase("DevOps — Release Artifacts & PR Summary")
    diff_info = common.get_diff_summary(repo_root, base_branch, feature_branch)
    devops_prompt = f"""You are the DevOps / Release Engineer (`devops`) finalizing release preparation for `/shipyard`.
Repository root: `{repo_root}` | Branch: `{feature_branch}` (base: `{base_branch}`)

## STRICT BOUNDARY
REPO-LEVEL DELIVERY ARTIFACTS ONLY. NEVER run live cloud, cluster, deploy, registry push, or publish commands.

## Inputs
- Product Spec: `{spec_file}`
- ADRs: {json.dumps(state['artifacts'].get('adrs') or [])}
- QA Report: `{qa_report_path}`
- Review Report: `{review_report_path}`
- Diff Summary: {json.dumps(diff_info, indent=2)}

## Instructions
1. Check whether any new environment variables, build steps, Dockerfile updates, or CI workflow checks are needed for this change; update `.env.example`, CI workflow, Dockerfile, or `CHANGELOG.md` cleanly if warranted.
2. Stage and commit any repo-level delivery artifact updates on `{feature_branch}`.
3. Write a crisp, executive-ready PR description to `{pr_summary_path}` containing:
   - Summary & links to Specs/ADRs
   - Key changes
   - Verification evidence table (exact commands + results from `{qa_report_path}`)
   - Acceptance Criteria traceability table (`AC-*`)
   - Code Review & UI/UX sign-off summary
   - Rollout / env vars / migration / rollback checklist

Return structured JSON via `finish`."""
    devops_res = await agent(
        devops_prompt,
        schema=common.DEVOPS_SCHEMA,
        role="DevOps — Release & PR Prep",
        model=devops_model,
        workspace="inherit",
    )
    _commit_if_dirty("chore(shipyard): update release and delivery artifacts")

    return {
        "status": "completed",
        "verification": ver,
        "devops": devops_res,
        "qa_report_path": str(qa_report_path),
        "review_report_path": str(review_report_path),
        "pr_summary_path": devops_res["pr_summary_path"],
        "diff_summary": common.get_diff_summary(repo_root, base_branch, feature_branch),
    }


try:
    out = await with_budget(
        run_verify_and_release,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    common.record_metrics(state, "verify_release", toks, elapsed)

    state["artifacts"]["qa_report"] = out.get("qa_report_path")
    state["artifacts"]["review_report"] = out.get("review_report_path")
    if out.get("pr_summary_path"):
        state["artifacts"]["pr_summary"] = out["pr_summary_path"]

    if out["status"] == "escalate_ceo":
        state["status"] = "escalate_ceo"
        state["current_phase"] = "verify_release"
    else:
        state["status"] = "awaiting_gate"
        state["pending_gate"] = "gate_3_release" if state["track"] == "epic" else "gate_2_release"
        state["current_phase"] = "release"

    common.save_state(repo_root, run_id, state)
    out["next_gate"] = state["pending_gate"]
    out["feature_branch"] = feature_branch
    out["gh_cli_available"] = common.check_github_available()
    out["github_auto_pr"] = bool((cfg.get("git") or {}).get("github_auto_pr", False))
    out["tokens_used"] = toks
    out["elapsed_seconds"] = elapsed
    print(json.dumps(out, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    log("Verify/Release hit budget cap:", exc)
    state["status"] = "budget_paused"
    state["current_phase"] = "verify_release"
    common.record_metrics(state, "verify_release", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "verify_release",
        "reason": str(exc),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
