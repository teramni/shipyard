"""Phase: Architecture & Wave Task DAG Planning.

Produces:
- Technical Specification in `<run_dir>/tech-spec.md`
- Permanent ADRs in `<adr_dir>/NNNN-<slug>.md`
- Validated Wave-based Task DAG in `<run_dir>/tasks.json`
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
mode = args.get("mode", "full")  # "full" (epic) or "light" (feature)
feedback = (args.get("feedback") or "").strip()

cfg = common.load_config(repo_root)
state = common.load_state(repo_root, run_id)
budget = common.resolve_budget(cfg, "architecture", args)
rdir = common.run_dir_path(repo_root, run_id, cfg)
tech_spec_path = rdir / "tech-spec.md"
tasks_path = rdir / "tasks.json"
adr_rel = (cfg.get("artifacts") or {}).get("adr_dir", "docs/adr")
adr_dir = repo_root / adr_rel
next_adr = common.next_adr_number(repo_root, cfg)
repo_profile = common.load_repo_profile(repo_root)
preferred_stacks = (cfg.get("greenfield") or {}).get("preferred_stacks") or []
lang_note = common.language_instruction(cfg)

t0 = time.monotonic()

common.ensure_branch_checked_out(repo_root, state["feature_branch"])
state["status"] = "running"
state["current_phase"] = "architecture"
common.save_state(repo_root, run_id, state)

arch_model = common.resolve_model(cfg, "architect")
devops_model = common.resolve_model(cfg, "devops")


async def run_architecture(scope):
    spec_file = state["artifacts"].get("spec", "")
    ux_file = state["artifacts"].get("ux_spec", "")
    profile_block = common.compact_json(repo_profile) if repo_profile else "Greenfield repository (empty/new project)."
    feedback_block = (
        f"\n## CEO Revision Feedback (MUST address every item)\n{feedback}\n"
        if feedback
        else ""
    )

    devops_notes = ""
    if mode == "full":
        phase("DevOps — Delivery & CI Constraints Input")
        devops_prompt = f"""You are the DevOps / Release Engineer (`devops`) providing brief pre-architecture delivery input for `/shipyard`.
Repository root: `{repo_root}` | Greenfield: `{state['greenfield']}`
Read `{spec_file}`.
Repository profile: {profile_block}

In <= 12 bullet points, advise the Architect on repo-level delivery considerations ONLY (build/CI checks, Docker/dev-env reproducibility, `.env.example` secrets hygiene, test runner integration). Do NOT propose live cloud mutations and do NOT edit files. Return plain text via `finish`."""
        devops_notes = await agent(
            devops_prompt,
            schema={"type": "string"},
            role="DevOps — Arch Input",
            model=devops_model,
            workspace="inherit",
        )

    phase("Architect — Tech Spec, ADRs & Wave Task DAG")
    stack_guidance = (
        f"Greenfield project: recommend the best-fit tech stack with clear rationale in `recommended_stack` and an ADR. User preferred stacks (honored if suitable, otherwise explain why): {preferred_stacks or 'none specified (stack-agnostic)'}. Note: Wave 0 bootstrap will scaffold the repo skeleton, linter, tests, CI, and Dockerfile BEFORE Wave 1 feature tasks start."
        if state["greenfield"]
        else "Brownfield repository: follow existing language, framework, patterns, and test/build tooling strictly."
    )

    arch_prompt = f"""You are the Software Architect (`architect`) for `/shipyard`.
Repository root: `{repo_root}`
Run ID: `{run_id}` | Track: `{state['track']}` | Mode: `{mode}` | Greenfield: `{state['greenfield']}`
{lang_note}
## Inputs to Read First
- Product Spec: `{spec_file}`
- UX Spec: `{ux_file or 'N/A (non-UI task)'}`
- Repository Profile:
{profile_block}
- DevOps Delivery Notes:
{devops_notes or 'Standard repo-level CI/Docker/env hygiene.'}
{feedback_block}

## Architectural Responsibilities
1. {stack_guidance}
2. Inspect relevant existing files in `{repo_root}` (if brownfield) so interfaces, types, paths, and dependencies are exact. Do NOT implement feature code yet.
3. Write the Technical Specification to `{tech_spec_path}` covering:
   - Component/module design, data models, API/interface contracts, error handling, and security controls.
   - Integration plan and verification strategy.
4. Write Architecture Decision Record(s) in `{adr_dir}` starting at ADR number `{next_adr:04d}` (e.g. `{adr_dir}/{next_adr:04d}-<slug>.md`) for every significant technical or stack decision (at least 1 ADR for greenfield/epics; create ADRs for features when non-trivial trade-offs exist).
5. Design a **Wave-based Parallel Task DAG** in your `finish` JSON output:
   - Partition implementation into atomic, well-scoped tasks (`T1`, `T2`, ...) grouped into sequential `waves` (`1, 2, ...`).
   - **CRITICAL**: Tasks in the SAME wave run concurrently in separate git worktrees—give same-wave tasks **disjoint `owned_paths`** wherever possible to minimize merge conflicts!
   - Every dependency in `depends_on` MUST belong to a strictly earlier wave (`dep_wave < current_wave`).
   - Every Acceptance Criterion (`AC-*`) from `{spec_file}` must be covered by at least one task.
   - Mark `complexity` as `"complex"` (uses `pro` model: core architecture, tricky concurrency/security/data layer) or `"standard"` (uses `flash` model: well-specified CRUD, UI components, boilerplate, tests).
   - Provide concrete `verification_commands` per task.

Return structured JSON via `finish` matching the required schema."""

    arch_handle = agent(
        "You are the Software Architect for /shipyard. Produce rigorous designs and valid wave task DAGs.",
        role="Architect — Design & DAG",
        model=arch_model,
        workspace="inherit",
    )
    try:
        arch_result = await arch_handle(arch_prompt, common.ARCHITECT_SCHEMA)
        dag_errors = common.validate_task_dag(arch_result)
        if dag_errors:
            log("Task DAG validation issues found; asking Architect to repair:", dag_errors)
            fix_prompt = (
                "Your Wave Task DAG failed structural validation with these errors:\n- "
                + "\n- ".join(dag_errors)
                + "\n\nFix the `waves` structure (ensure wave numbers start at 1, IDs are unique, and `depends_on` only references earlier waves) and return the complete corrected JSON via `finish`."
            )
            arch_result = await arch_handle(fix_prompt, common.ARCHITECT_SCHEMA)
            dag_errors = common.validate_task_dag(arch_result)
            if dag_errors:
                raise RuntimeError(f"Architect produced invalid Task DAG after retry: {dag_errors}")
    finally:
        del arch_handle

    return arch_result


try:
    arch_result = await with_budget(
        run_architecture,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()

    common.atomic_write_json(tasks_path, arch_result)

    # Commit permanent specs & ADRs cleanly to the feature branch when configured
    if (cfg.get("artifacts") or {}).get("commit_permanent_docs", True):
        common.git_run(repo_root, ["add", (cfg.get("artifacts") or {}).get("specs_dir", "docs/specs"), adr_rel], check=False)
        rc_diff, _, _ = common.git_run(repo_root, ["diff", "--cached", "--quiet"], check=False)
        if rc_diff != 0:
            common.git_run(repo_root, ["commit", "-m", f"docs(shipyard): add specs and ADRs for {state['slug']}"], check=False)

    state["artifacts"]["tech_spec"] = arch_result["tech_spec_path"]
    state["artifacts"]["adrs"] = arch_result["adr_paths"]
    state["artifacts"]["tasks"] = str(tasks_path)
    state["status"] = "awaiting_gate"
    if state["track"] == "epic":
        state["pending_gate"] = "gate_2_architecture"
        state["current_phase"] = "bootstrap" if state["greenfield"] else "build"
    else:
        state["pending_gate"] = "gate_1_spec_and_plan"
        state["current_phase"] = "build"

    common.record_metrics(state, "architecture", toks, elapsed)
    common.save_state(repo_root, run_id, state)

    total_tasks = sum(len(w["tasks"]) for w in arch_result["waves"])
    log(f"Architecture complete: {len(arch_result['waves'])} waves, {total_tasks} tasks ({toks['total_tokens']} tokens, {elapsed}s)")
    print(json.dumps({
        "status": "completed",
        "next_gate": state["pending_gate"],
        "tech_spec_path": arch_result["tech_spec_path"],
        "adr_paths": arch_result["adr_paths"],
        "tasks_path": str(tasks_path),
        "recommended_stack": arch_result.get("recommended_stack"),
        "wave_count": len(arch_result["waves"]),
        "task_count": total_tasks,
        "summary": arch_result["summary"],
        "risks": arch_result["risks"],
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    log("Architecture hit budget cap:", exc)
    state["status"] = "budget_paused"
    state["current_phase"] = "architecture"
    common.record_metrics(state, "architecture", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "architecture",
        "reason": str(exc),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
