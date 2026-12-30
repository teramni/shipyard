"""Phase: Wave-Based Parallel Build Engine.

Executes Architect's Wave Task DAG (`<run_dir>/tasks.json`):
- For each wave W:
  1. Creates isolated git worktrees sequentially (avoiding .git ref lock races).
  2. Runs pending tasks in parallel:
     - Stateful Developer implements code + unit tests in isolated worktree.
     - Fresh-context Code Reviewer audits task diff against spec & security rules.
     - Bounded rework loop (up to `max_task_fix_cycles`, default 3) with fresh-context re-review.
     - Architect escalation + 1 guided recovery cycle if still rejected.
  3. Merges approved task branches sequentially into `shipyard/<run-id>/feature`:
     - On conflict: invokes Conflict Resolver + re-runs build/tests + fresh Code Review.
     - On unresolved conflict or task escalation: checkpoints cleanly for CEO.
  4. Removes merged task worktrees & temporary task branches, updating `state.json`.
- Supports seamless `/shipyard resume` by skipping tasks already marked `merged`.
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
cfg = common.load_config(repo_root)
state = common.load_state(repo_root, run_id)
budget = common.resolve_budget(cfg, "build", args)
rdir = common.run_dir_path(repo_root, run_id, cfg)

tasks_file = Path(state["artifacts"]["tasks"])
tasks_doc = json.loads(tasks_file.read_text(encoding="utf-8"))
repo_profile = common.load_repo_profile(repo_root)
feature_branch = state["feature_branch"]

rework_cfg = cfg.get("rework") or {}
max_fix_cycles = int(rework_cfg.get("max_task_fix_cycles", 3))
max_conflict_attempts = int(rework_cfg.get("max_conflict_attempts", 1))
architect_escalation_enabled = bool(rework_cfg.get("architect_escalation", True))

reviewer_model = common.resolve_model(cfg, "reviewer")
reviewer_standard_model = common.resolve_model(cfg, "reviewer_standard")
arch_model = common.resolve_model(cfg, "architect")
resolver_model = common.resolve_model(cfg, "conflict_resolver")
worktree_mode = str((cfg.get("git") or {}).get("worktree_mode") or "wave_parallel").lower()
lang_note = common.language_instruction(cfg)

spec_file = state["artifacts"].get("spec", "")
tech_file = state["artifacts"].get("tech_spec", "")
ux_file = state["artifacts"].get("ux_spec", "")
ac_lookup = {
    str(item.get("id")): str(item.get("statement", ""))
    for item in (state["artifacts"].get("acceptance_criteria") or [])
    if isinstance(item, dict) and item.get("id")
}

t0 = time.monotonic()

common.ensure_branch_checked_out(repo_root, feature_branch)
state["status"] = "running"
state["current_phase"] = "build"
common.save_state(repo_root, run_id, state)


def _format_blocking_issues(issues: list) -> str:
    lines = []
    for idx, item in enumerate(issues or [], 1):
        loc = f"{item.get('file', '?')}:{item.get('line', '')}".rstrip(":")
        lines.append(
            f"{idx}. [{item.get('severity', 'HIGH')}] `{loc}` — {item.get('issue', '')}\n"
            f"   Required fix: {item.get('required_fix', '')}"
        )
    return "\n".join(lines) or "(No details provided)"


def _ensure_worktree_committed(wt_path: Path, task_id: str, title: str) -> str:
    """Commit any leftover tracked/untracked changes in the task worktree so nothing is lost."""
    rc, status_out, _ = common.git_run(wt_path, ["status", "--porcelain"], check=False)
    if rc == 0 and status_out.strip():
        common.git_run(wt_path, ["add", "-A"], check=False)
        common.git_run(
            wt_path,
            ["commit", "-m", f"feat({task_id}): {title}"],
            check=False,
        )
    _, sha, _ = common.git_run(wt_path, ["rev-parse", "--short", "HEAD"], check=False)
    return sha or ""


async def execute_single_task(entry: dict) -> dict:
    task = entry["task"]
    wt_path = Path(entry["wt_path"])
    task_branch = entry["task_branch"]
    tid = task["id"]
    complexity = task.get("complexity", "complex")
    dev_model = common.resolve_model(
        cfg,
        "developer_complex" if complexity == "complex" else "developer_standard",
    )
    task_reviewer_model = reviewer_model if complexity == "complex" else reviewer_standard_model

    profile_commands = (repo_profile or {}).get("commands") or {}
    verify_cmds = task.get("verification_commands") or [
        c for c in [
            profile_commands.get("lint"),
            profile_commands.get("typecheck"),
            profile_commands.get("build"),
            profile_commands.get("test"),
        ]
        if c
    ]
    task_ac_ids = task.get("acceptance_criteria") or []
    task_ac_block = "\n".join(
        f"- **{ac_id}**: {ac_lookup[ac_id]}" if ac_id in ac_lookup else f"- **{ac_id}**"
        for ac_id in task_ac_ids
    ) or "- (See task description)"
    ux_note = f"- UX Spec: `{ux_file}`" if (ux_file and task.get("ui_task")) else "- UX Spec: N/A"

    standing = f"""You are a Senior Software Engineer (`developer`) working on task `{tid}` for `/shipyard`.
CRITICAL ISOLATION RULES:
- Your dedicated git worktree is: `{wt_path}` (branch `{task_branch}`).
- Perform ALL file reads/edits and shell commands inside `{wt_path}` ONLY. Never modify files in `{repo_root}` directly and never touch `main`/`master`.
- Stay strictly within your task scope and `owned_paths` unless a minimal shared export/registration edit is unavoidable.
- Run real build/lint/typecheck/unit-test commands and report honest results. Never fake passing tests.
- Commit all changes cleanly on `{task_branch}` before calling `finish`."""

    dev_handle = agent(
        standing,
        role=f"Dev {tid} ({complexity})",
        model=dev_model,
        workspace="inherit",
    )

    rejection_history = []
    cycles_used = 0

    try:
        initial_prompt = f"""Implement task `{tid}`: **{task['title']}**

## Worktree
`{wt_path}` (branch `{task_branch}`)

## Task Specification
{task['description']}

- Owned paths: {common.compact_json(task.get('owned_paths') or [])}
- Verification commands to run: {common.compact_json(verify_cmds)}

### Acceptance Criteria Covered (Read full spec only if ambiguous)
{task_ac_block}

## Context Documents (Read only relevant sections)
- Product Spec: `{spec_file}`
- Tech Spec: `{tech_file}`
{ux_note}
{lang_note}

## Steps
1. Read the relevant sections of the specs and existing files inside `{wt_path}`.
2. Implement the task cleanly with unit tests covering happy paths, edge cases, and error handling.
3. Run the verification commands inside `{wt_path}` and ensure they pass.
4. Stage and commit all changes in `{wt_path}` on branch `{task_branch}` (`git status` must be clean).
5. Return structured JSON via `finish`."""

        dev_res = await dev_handle(initial_prompt, common.DEV_SCHEMA)
        commit_sha = _ensure_worktree_committed(wt_path, tid, task["title"])
        dev_res["commit_sha"] = commit_sha or dev_res.get("commit_sha", "")

        def _precheck_failure_to_review(check_res: dict) -> dict:
            blocking = []
            for item in check_res.get("results") or []:
                if not item.get("passed"):
                    blocking.append({
                        "severity": "HIGH",
                        "file": "(verification command)",
                        "line": "",
                        "issue": f"Command `{item['command']}` exited with code {item['exit_code']}.",
                        "required_fix": f"Fix the failure and re-run `{item['command']}`. Output tail:\n{item.get('output_tail', '')[:600]}",
                    })
            return {
                "approved": False,
                "summary": "Deterministic pre-check failed before Code Review (skipped Reviewer LLM call to save tokens).",
                "blocking_issues": blocking,
                "non_blocking_notes": [],
                "security_checked": False,
            }

        async def run_fresh_review(cycle_label: str, last_dev: dict) -> dict:
            if verify_cmds:
                precheck = common.run_commands_check(wt_path, verify_cmds)
                if not precheck["passed"]:
                    log(f"Task {tid} failed deterministic pre-check ({cycle_label}); skipping Reviewer LLM call.")
                    return _precheck_failure_to_review(precheck)

            review_prompt = f"""You are an independent, adversarial Code Reviewer (`reviewer`) for `/shipyard`.
You are reviewing task `{tid}` (**{task['title']}**) in a FRESH context.

## Worktree & Branch to Audit (READ-ONLY — do NOT modify files)
- Worktree path: `{wt_path}`
- Diff command to inspect: `git -C "{wt_path}" diff {feature_branch}..{task_branch}`
- Commits: `git -C "{wt_path}" log --stat {feature_branch}..{task_branch}`

## Task Contract
- Description: {task['description']}
- Owned paths: {common.compact_json(task.get('owned_paths') or [])}
- Acceptance Criteria:
{task_ac_block}
- Specs (consult only if needed): `{spec_file}`, `{tech_file}`{f', `{ux_file}`' if (ux_file and task.get('ui_task')) else ''}

## Developer's Reported Verification
{common.compact_json(last_dev.get('commands_run') or [])}

## Audit Checklist
1. Inspect the actual git diff and modified files inside `{wt_path}`.
2. Verify correctness, edge cases, error handling, security (input validation, auth/authz, injection, secrets, path traversal), and adherence to Tech Spec & owned paths.
3. Verify unit tests genuinely test the behavior (not trivial/mocked-away assertions) and that real test/build commands succeeded (deterministic pre-check already passed).
4. Set `approved: true` ONLY if there are ZERO blocking issues. Every blocking issue must specify `severity`, `file`, `line`, `issue`, and `required_fix`.

Return structured JSON via `finish`."""
            return await agent(
                review_prompt,
                schema=common.REVIEW_SCHEMA,
                role=f"Review {tid} ({cycle_label})",
                model=task_reviewer_model,
                workspace="inherit",
            )

        review_res = await run_fresh_review("pass-1", dev_res)

        while (not review_res["approved"]) and (cycles_used < max_fix_cycles):
            cycles_used += 1
            rejection_history.append({
                "cycle": cycles_used,
                "summary": review_res["summary"],
                "blocking_issues": review_res["blocking_issues"],
            })
            log(f"Task {tid} rejected on review (fix cycle {cycles_used}/{max_fix_cycles}): {len(review_res['blocking_issues'])} blocking issue(s)")

            fix_prompt = f"""Code Reviewer REJECTED your work on task `{tid}` (Fix Cycle {cycles_used}/{max_fix_cycles}).

## Blocking Findings to Fix
{_format_blocking_issues(review_res['blocking_issues'])}

## Reviewer Summary
{review_res['summary']}

Fix EVERY blocking finding inside `{wt_path}`, add/update tests to cover the fixes, re-run verification commands, commit on `{task_branch}`, and return updated JSON via `finish`."""
            dev_res = await dev_handle(fix_prompt, common.DEV_SCHEMA)
            commit_sha = _ensure_worktree_committed(wt_path, tid, f"{task['title']} (fix {cycles_used})")
            dev_res["commit_sha"] = commit_sha or dev_res.get("commit_sha", "")
            review_res = await run_fresh_review(f"fix-{cycles_used}", dev_res)

        # Architect escalation if still failing after bounded fix cycles
        arch_diagnosis = None
        if (not review_res["approved"]) and architect_escalation_enabled:
            rejection_history.append({
                "cycle": cycles_used + 1,
                "summary": review_res["summary"],
                "blocking_issues": review_res["blocking_issues"],
            })
            log(f"Task {tid} exhausted {max_fix_cycles} fix cycles — escalating to Architect.")
            esc_prompt = f"""You are the Software Architect (`architect`) intervening on blocked task `{tid}` (**{task['title']}**).

Worktree: `{wt_path}` | Diff: `git -C "{wt_path}" diff {feature_branch}..{task_branch}`
Task spec: {common.compact_json(task)}
Rejection history across {len(rejection_history)} review passes (trimmed):
{common.compact_json(common.summarize_rejection_history(rejection_history))}

Inspect the code/diff in `{wt_path}` (read-only).
Determine:
1. Root cause of why Dev and Reviewer are stuck.
2. Whether this is `recoverable: true` with 1 final Architect-guided fix pass (if so, give exact, unambiguous `guidance_for_developer`), OR `recoverable: false` requiring CEO intervention (design contradiction, missing external dependency, ambiguous requirement).

Return structured JSON via `finish`."""
            arch_diagnosis = await agent(
                esc_prompt,
                schema=common.ARCHITECT_ESCALATION_SCHEMA,
                role=f"Architect Escalation {tid}",
                model=arch_model,
                workspace="inherit",
            )

            if arch_diagnosis["recoverable"]:
                log(f"Architect provided recovery guidance for {tid}; running 1 guided pass.")
                guided_prompt = f"""Architect Intervention Guidance for `{tid}`:
Root cause: {arch_diagnosis['root_cause']}

Exact instructions from Architect:
{arch_diagnosis['guidance_for_developer']}

Latest Reviewer blocking issues:
{_format_blocking_issues(review_res['blocking_issues'])}

Apply the Architect's exact fix inside `{wt_path}`, run all verification commands, commit on `{task_branch}`, and return JSON via `finish`."""
                dev_res = await dev_handle(guided_prompt, common.DEV_SCHEMA)
                commit_sha = _ensure_worktree_committed(wt_path, tid, f"{task['title']} (architect-guided fix)")
                dev_res["commit_sha"] = commit_sha or dev_res.get("commit_sha", "")
                review_res = await run_fresh_review("post-architect", dev_res)

        if review_res["approved"]:
            return {
                "task_id": tid,
                "title": task["title"],
                "status": "approved",
                "wt_path": str(wt_path),
                "task_branch": task_branch,
                "commit_sha": dev_res.get("commit_sha", ""),
                "cycles": cycles_used,
                "dev_summary": dev_res["summary"],
                "review_summary": review_res["summary"],
                "non_blocking_notes": review_res.get("non_blocking_notes") or [],
            }

        return {
            "task_id": tid,
            "title": task["title"],
            "status": "escalate_ceo",
            "wt_path": str(wt_path),
            "task_branch": task_branch,
            "cycles": cycles_used,
            "rejection_history": rejection_history,
            "latest_review": review_res,
            "architect_diagnosis": arch_diagnosis,
        }
    except BudgetExceeded:
        raise
    except Exception as exc:
        return {
            "task_id": tid,
            "title": task["title"],
            "status": "escalate_ceo",
            "wt_path": str(wt_path),
            "task_branch": task_branch,
            "cycles": cycles_used,
            "error": str(exc),
            "rejection_history": rejection_history,
        }
    finally:
        del dev_handle


async def resolve_merge_conflict(task: dict, task_branch: str, conflicts: list, merged_so_far: list) -> dict:
    """Resolve git merge conflict on `feature_branch` and verify with build/tests + fresh Code Review."""
    profile_commands = (repo_profile or {}).get("commands") or {}
    verify_cmds = [
        c for c in [
            profile_commands.get("lint"),
            profile_commands.get("typecheck"),
            profile_commands.get("build"),
            profile_commands.get("test"),
        ]
        if c
    ]
    tid = task["id"]
    prior_review_feedback = ""

    for attempt in range(1, max_conflict_attempts + 1):
        log(f"Conflict Resolver attempt {attempt}/{max_conflict_attempts} for {tid}: {conflicts}")
        feedback_section = (
            f"\n## Prior Attempt Review Feedback (MUST fix before finishing)\n{prior_review_feedback}\n"
            if prior_review_feedback
            else ""
        )
        resolve_prompt = f"""You are the Conflict Resolver (`conflict_resolver`) for `/shipyard`.
Repository root: `{repo_root}` | Active branch: `{feature_branch}` (merge with `{task_branch}`).

## Conflicting Files
{common.compact_json(conflicts)}

## Incoming Task Spec (`{tid}`)
{common.compact_json(task)}

## Already Merged Tasks in This Wave
{common.compact_json(merged_so_far)}
{feedback_section}
## Reference Specs
- Product Spec: `{spec_file}`
- Tech Spec: `{tech_file}`

## Instructions
1. Inspect every conflicted file in `{repo_root}` and preserve the semantics of BOTH the already-merged branch AND incoming task `{tid}` cleanly.
2. Remove all conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`).
3. Run verification commands in `{repo_root}`: {common.compact_json(verify_cmds)} and ensure everything compiles and passes.
4. Stage resolved files and commit the resolution on `{feature_branch}` (`git commit --no-edit` if mid-merge, or a normal fix commit if amending a prior attempt).
5. Return structured JSON via `finish`."""

        res = await agent(
            resolve_prompt,
            schema=common.DEV_SCHEMA,
            role=f"Conflict Resolver {tid} (attempt {attempt})",
            model=resolver_model,
            workspace="inherit",
        )

        # Ensure merge state is actually committed
        _, unmerged, _ = common.git_run(repo_root, ["diff", "--name-only", "--diff-filter=U"], check=False)
        if unmerged.strip():
            log(f"Unresolved conflict markers remain for {tid}: {unmerged}")
            prior_review_feedback = f"Unresolved conflict markers remain in: {unmerged.strip()}"
            continue

        # Fresh Code Reviewer verifies the merge commit
        review_prompt = f"""You are a fresh-context Code Reviewer verifying a git merge conflict resolution on `{feature_branch}` for task `{tid}` (**{task['title']}**).
Inspect `git -C "{repo_root}" show HEAD` and verify:
1. No leftover conflict markers or accidentally dropped changes from either side.
2. Verification commands ran and passed: {common.compact_json(res.get('commands_run') or [])}.
3. Code is clean and safe.
Return structured JSON via `finish`."""
        rev = await agent(
            review_prompt,
            schema=common.REVIEW_SCHEMA,
            role=f"Review Merge {tid} (attempt {attempt})",
            model=reviewer_model,
            workspace="inherit",
        )
        if rev["approved"]:
            _, sha, _ = common.git_run(repo_root, ["rev-parse", "--short", "HEAD"], check=False)
            return {"resolved": True, "commit": sha, "summary": res["summary"]}
        log(f"Conflict resolution review rejected for {tid}: {rev['summary']}")
        prior_review_feedback = f"Summary: {rev['summary']}\n{_format_blocking_issues(rev.get('blocking_issues') or [])}"

    common.git_run(repo_root, ["merge", "--abort"], check=False)
    return {
        "resolved": False,
        "conflicts": conflicts,
        "reason": f"Failed to cleanly resolve & verify merge conflict for {tid} after {max_conflict_attempts} attempt(s).",
    }


async def run_all_waves(scope):
    waves = sorted(tasks_doc.get("waves") or [], key=lambda w: w["wave"])
    task_progress = state.setdefault("build_progress", {}).setdefault("tasks", {})
    completed_waves = set(state["build_progress"].get("completed_waves") or [])
    non_blocking_notes = []

    for wave_obj in waves:
        w_num = wave_obj["wave"]
        if w_num in completed_waves:
            log(f"Skipping Wave {w_num} (already completed in state.json).")
            continue

        wave_tasks = wave_obj.get("tasks") or []
        pending_tasks = [t for t in wave_tasks if (task_progress.get(t["id"]) or {}).get("status") != "merged"]
        if not pending_tasks:
            completed_waves.add(w_num)
            state["build_progress"]["completed_waves"] = sorted(completed_waves)
            common.save_state(repo_root, run_id, state)
            continue

        phase(f"Wave {w_num} — Parallel Build ({len(pending_tasks)} task(s))")
        common.ensure_branch_checked_out(repo_root, feature_branch)

        # Create worktrees sequentially to prevent git ref/index lock contention
        wave_entries = []
        for t in pending_tasks:
            wt_path, task_branch = common.create_task_worktree(repo_root, run_id, t["id"], feature_branch, cfg)
            wave_entries.append({
                "task": t,
                "wt_path": str(wt_path),
                "task_branch": task_branch,
            })

        if worktree_mode == "sequential":
            log(f"Launching Wave {w_num} tasks sequentially (worktree_mode=sequential):", [e["task"]["id"] for e in wave_entries])
            results = []
            for entry in wave_entries:
                results.append(await execute_single_task(entry))
        else:
            log(f"Launching Wave {w_num} tasks in parallel:", [e["task"]["id"] for e in wave_entries])
            results = await parallel(wave_entries, execute_single_task)

        escalations = [r for r in results if r["status"] != "approved"]
        approved_results = [r for r in results if r["status"] == "approved"]

        # Merge approved tasks sequentially into feature_branch
        phase(f"Wave {w_num} — Integration Merge")
        task_by_id = {t["id"]: t for t in pending_tasks}
        merged_in_wave = []

        for res in approved_results:
            tid = res["task_id"]
            task_obj = task_by_id[tid]
            merge_out = common.merge_task_branch(
                repo_root,
                feature_branch,
                res["task_branch"],
                tid,
                res["title"],
            )
            if merge_out["merged"]:
                common.remove_task_worktree(repo_root, res["wt_path"], res["task_branch"], delete_branch=True)
                task_progress[tid] = {
                    "status": "merged",
                    "cycles": res["cycles"],
                    "commit": merge_out["commit"],
                    "summary": res["dev_summary"],
                }
                merged_in_wave.append({"task_id": tid, "title": res["title"]})
                non_blocking_notes.extend([f"[{tid}] {n}" for n in res.get("non_blocking_notes") or []])
                log(f"Merged {tid} -> {feature_branch} ({merge_out['commit']})")
            else:
                log(f"Merge conflict integrating {tid}: {merge_out['conflicts']}")
                conflict_res = await resolve_merge_conflict(
                    task_obj,
                    res["task_branch"],
                    merge_out["conflicts"],
                    merged_in_wave,
                )
                if conflict_res["resolved"]:
                    common.remove_task_worktree(repo_root, res["wt_path"], res["task_branch"], delete_branch=True)
                    task_progress[tid] = {
                        "status": "merged",
                        "cycles": res["cycles"],
                        "commit": conflict_res["commit"],
                        "summary": f"{res['dev_summary']} (conflict resolved)",
                    }
                    merged_in_wave.append({"task_id": tid, "title": res["title"]})
                    log(f"Resolved & merged {tid} -> {feature_branch} ({conflict_res['commit']})")
                else:
                    task_progress[tid] = {
                        "status": "escalated",
                        "cycles": res["cycles"],
                        "branch": res["task_branch"],
                        "worktree": res["wt_path"],
                        "reason": conflict_res["reason"],
                    }
                    escalations.append({
                        "task_id": tid,
                        "title": res["title"],
                        "status": "escalate_ceo",
                        "type": "merge_conflict",
                        "task_branch": res["task_branch"],
                        "wt_path": res["wt_path"],
                        "details": conflict_res,
                    })

            common.save_state(repo_root, run_id, state)

        if escalations:
            for esc in escalations:
                tid = esc["task_id"]
                if tid not in task_progress or task_progress[tid].get("status") != "escalated":
                    task_progress[tid] = {
                        "status": "escalated",
                        "cycles": esc.get("cycles", 0),
                        "branch": esc.get("task_branch"),
                        "worktree": esc.get("wt_path"),
                        "reason": esc.get("error") or "Failed review after bounded rework and Architect intervention.",
                    }
            common.save_state(repo_root, run_id, state)
            return {
                "status": "escalate_ceo",
                "wave": w_num,
                "escalations": escalations,
                "merged_in_wave": merged_in_wave,
                "non_blocking_notes": non_blocking_notes,
            }

        completed_waves.add(w_num)
        state["build_progress"]["completed_waves"] = sorted(completed_waves)
        common.save_state(repo_root, run_id, state)
        log(f"Wave {w_num} completed and integrated.")

    return {
        "status": "completed",
        "completed_waves": sorted(completed_waves),
        "non_blocking_notes": non_blocking_notes,
    }


try:
    build_out = await with_budget(
        run_all_waves,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    common.record_metrics(state, "build", toks, elapsed)
    common.atomic_write_json(rdir / "build-summary.json", build_out)

    if build_out["status"] == "escalate_ceo":
        state["status"] = "escalate_ceo"
        state["current_phase"] = "build"
    else:
        state["status"] = "running"
        state["current_phase"] = "verify_release"

    common.save_state(repo_root, run_id, state)
    build_out["tokens_used"] = toks
    build_out["elapsed_seconds"] = elapsed
    build_out["diff_summary"] = common.get_diff_summary(repo_root, state["base_branch"], feature_branch)
    print(json.dumps(build_out, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    log("Build hit budget cap — checkpointing progress:", exc)
    state["status"] = "budget_paused"
    state["current_phase"] = "build"
    common.record_metrics(state, "build", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "build",
        "reason": str(exc),
        "completed_waves": state["build_progress"].get("completed_waves", []),
        "tasks": state["build_progress"].get("tasks", {}),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
