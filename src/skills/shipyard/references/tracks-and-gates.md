# Tracks, Stage Gates, State Machine & Escalation Rules

## 1. Track Comparison

| Track | When Selected | Phases & Gates |
| :--- | :--- | :--- |
| **`epic`** | Greenfield project from scratch, or large multi-module initiative | `[Scout*] -> Discovery -> [CEO Gate 1] -> Architecture -> [CEO Gate 2] -> [Wave 0 Bootstrap**] -> Wave Build -> Verify & Release -> [CEO Gate 3]` |
| **`feature`** | Scoped new feature, enhancement, or multi-file refactor in an existing repo | `[Scout*] -> Light Discovery + Architecture -> [CEO Gate 1] -> Wave Build -> Verify & Release -> [CEO Gate 2]` |
| **`bug`** | Bugfix, regression, crash, or targeted defect in an existing repo | `[Scout*] -> Repro + Fix + Review + QA + Release Prep -> [CEO Gate 1]` |

- `*` Codebase Scout (`phase_onboard.py`) runs automatically on brownfield repos if `.shipyard/repo-profile.json` is missing or older than 14 days.
- `**` Wave 0 Bootstrap (`phase_bootstrap.py`) runs automatically on greenfield repos after Gate 2.

---

## 2. Run State Schema (`.shipyard/runs/<run-id>/state.json`)

Every phase reads and updates `state.json` atomically so `/shipyard resume` can
recover cleanly across conversations or after budget/escalation pauses:

- `run_id`: Unique slug (`YYYYMMDD-HHMMSS-<slug>`)
- `track`: `"epic" | "feature" | "bug"`
- `greenfield`: `bool`
- `ui_applicable`: `bool`
- `goal`: Original user request
- `clarifications`: Answers from the smart ambiguity check
- `base_branch`: Original branch (e.g., `main`)
- `feature_branch`: `shipyard/<run-id>/feature`
- `status`: `"initialized" | "running" | "awaiting_gate" | "paused" | "budget_paused" | "escalate_ceo" | "approved" | "aborted"`
- `current_phase`: Current/next phase identifier
- `pending_gate`: Gate name awaiting CEO decision (or `null`)
- `gates`: History of CEO gate decisions + revision feedback
- `artifacts`: Paths to generated PRD, UX spec, Tech spec, ADRs, Task DAG, QA report, Review report, PR summary
- `build_progress`:
  - `completed_waves`: list of completed wave numbers
  - `tasks`: map of `task_id -> {"status": "pending|merged|escalated|failed", "cycles": int, "commit": str, "notes": str}`
- `metrics`: Per-phase `tokens_used` and `elapsed_seconds`

---

## 3. Rework & Escalation Ladder

### Per-Task Build Loop (`phase_build.py`)
1. Developer implements task in isolated worktree (`shipyard/<run-id>/<task-id>`) and runs real verification commands.
2. Fresh-context Code Reviewer audits task diff against task spec and security rules.
3. If rejected:
   - Cycles `1 .. max_task_fix_cycles` (default `3`): Developer (retaining its task context) fixes all blocking findings and re-runs tests; a **brand-new** Code Reviewer verifies the updated diff.
   - If still rejected after `max_task_fix_cycles` and `architect_escalation: true`:
     - **Architect Intervention**: Architect (`inherit`) inspects the task spec, diff, and all rejection logs; produces corrective technical guidance (or revised design instructions).
     - Developer gets 1 Architect-guided recovery cycle + fresh Code Review.
   - If still failing: task is marked `escalated` and wave returns `status = "escalate_ceo"` with full diagnostic context.

### Parallel Wave Merge-Conflict Protocol (`phase_build.py`)
1. After all tasks in Wave `W` pass per-task Review, each approved task branch merges sequentially (`git merge --no-ff`) into `shipyard/<run-id>/feature`.
2. If `git merge` reports conflicts:
   - Conflict Resolver (`inherit`) receives both task specs, the conflicting file list, and conflict markers; resolves conflicts, runs full build + unit tests, and commits the merge.
   - Fresh-context Code Reviewer audits the merge resolution commit (`git show HEAD`).
   - If resolution or review fails after `max_conflict_attempts` (default `1`), `git merge --abort` restores clean state and escalates cleanly to CEO with conflict details.
3. Cleanly merged task worktrees and temporary task branches are removed immediately.

### Feature-Level Verification Loop (`phase_verify_release.py`)
1. QA Engineer executes full stack-aware verification + acceptance tests for all `AC-*` + UI checks (if `ui_applicable`).
2. UI/UX Designer performs post-build visual/a11y review (if `ui_applicable`).
3. Holistic Code Reviewer audits the full feature diff (`base_branch..feature_branch`).
4. If QA, UI/UX (blocking), or Holistic Review rejects:
   - Up to `max_feature_fix_cycles` (default `2`): a Developer fixes defects on `shipyard/<run-id>/feature` and re-runs tests, followed by fresh-context re-verification.
   - If still failing: Architect intervention → CEO escalation.

---

## 4. Soft Phase Budgets & Checkpointing
Every workflow script wraps its agent orchestration in `with_budget(fn, max_tokens=..., max_agents=..., max_seconds=...)` using values from merged config (optionally scaled by `args["budget_multiplier"]`).
- When `BudgetExceeded` fires:
  - The script catches `BudgetExceeded`, saves all completed work/waves/artifacts to `state.json`, sets `status = "budget_paused"`, logs token/time usage, and exits cleanly with a structured JSON payload.
  - The Executive Coordinator presents the exact checkpoint to the CEO so `/shipyard resume` continues right where it stopped without losing completed work.
