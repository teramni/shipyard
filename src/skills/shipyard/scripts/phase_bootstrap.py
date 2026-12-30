"""Phase: Wave 0 Greenfield Bootstrap (Architect + DevOps).

Runs after CEO Gate 2 on greenfield projects:
1. Scaffolds project skeleton, dependency manifest, linter/typechecker, test runner,
   shared types/config, `.gitignore`, `.env.example`, CI workflow, and Dockerfile.
2. Verifies the skeleton builds and runs a smoke test with real commands.
3. Commits Wave 0 cleanly to `shipyard/<run-id>/feature` and updates `.shipyard/repo-profile.json`
   so parallel Wave 1 Developers have a rock-solid baseline.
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
budget = common.resolve_budget(cfg, "bootstrap", args)
t0 = time.monotonic()

common.ensure_branch_checked_out(repo_root, state["feature_branch"])
state["status"] = "running"
state["current_phase"] = "bootstrap"
common.save_state(repo_root, run_id, state)

arch_model = common.resolve_model(cfg, "architect")
devops_model = common.resolve_model(cfg, "devops")

BOOTSTRAP_DEVOPS_SCHEMA = {
    **common.DEV_SCHEMA,
    "properties": {
        **common.DEV_SCHEMA["properties"],
        "repo_profile": common.SCOUT_SCHEMA,
    },
}


async def run_bootstrap(scope):
    spec_file = state["artifacts"].get("spec", "")
    tech_file = state["artifacts"].get("tech_spec", "")
    ux_file = state["artifacts"].get("ux_spec", "")
    tasks_file = state["artifacts"].get("tasks", "")

    phase("Wave 0 — Architect Skeleton & Harness")
    arch_prompt = f"""You are the Software Architect (`architect`) executing Wave 0 Greenfield Bootstrap for `/shipyard`.
Repository root: `{repo_root}` | Active branch: `{state['feature_branch']}`

## Approved Plans (Read First)
- Product Spec: `{spec_file}`
- Tech Spec: `{tech_file}`
- UX Spec: `{ux_file or 'N/A'}`
- Wave Task DAG: `{tasks_file}`

## Instructions
1. Scaffold the clean foundational repository structure (package/project manifests, source & test directories, core shared interfaces/types, linter/formatter/typechecker config, test runner config, and a minimal passing smoke test).
2. Do NOT implement Wave 1+ feature tasks yet—only the shared foundation needed so Wave 1 tasks can build and test in parallel without stepping on each other.
3. Install dependencies if available locally (if sandbox blocks network downloads, scaffold manifests cleanly and document offline test strategy clearly without failing silently).
4. Run real build/lint/smoke-test commands to verify the skeleton works.
5. Stage and commit your Wave 0 skeleton on `{state['feature_branch']}` (never touch `main`/`master`).

Return structured JSON via `finish` matching the required schema."""

    arch_res = await agent(
        arch_prompt,
        schema=common.DEV_SCHEMA,
        role="Wave 0 — Architect Skeleton",
        model=arch_model,
        workspace="inherit",
    )
    log("Wave 0 skeleton result:", arch_res["summary"])

    phase("Wave 0 — DevOps CI, Docker & Hygiene")
    devops_prompt = f"""You are the DevOps / Release Engineer (`devops`) completing Wave 0 Greenfield Bootstrap for `/shipyard`.
Repository root: `{repo_root}` | Active branch: `{state['feature_branch']}`

Read `{tech_file}` and inspect the Wave 0 skeleton just committed.

## Instructions (REPO-LEVEL ARTIFACTS ONLY — NO live cloud/prod commands)
1. Create/refine `.gitignore` (keeping `.shipyard/runs/` ignored too if appropriate), `.env.example`, CI workflow (e.g. `.github/workflows/ci.yml` running lint, typecheck, build, and tests), and a clean `Dockerfile` / `Makefile` if appropriate for the stack.
2. Validate any config syntax where possible (e.g., JSON/YAML/Dockerfile syntax check).
3. Stage and commit your Wave 0 delivery files on `{state['feature_branch']}`.
4. Include an accurate `repo_profile` object in your `finish` output summarizing the newly bootstrapped stack, directories, conventions, and exact install/build/lint/typecheck/test/e2e commands (eliminates a redundant Scout agent call).

Return structured JSON via `finish` matching the required schema."""

    devops_res = await agent(
        devops_prompt,
        schema=BOOTSTRAP_DEVOPS_SCHEMA,
        role="Wave 0 — DevOps Baseline",
        model=devops_model,
        workspace="inherit",
    )
    log("Wave 0 DevOps result:", devops_res["summary"])

    profile = devops_res.get("repo_profile")
    if not profile:
        profile = {
            "repo_name": repo_root.name,
            "languages": [],
            "frameworks": [],
            "commands": {},
            "conventions": [],
            "architecture_summary": arch_res["summary"],
        }
    return {"architect": arch_res, "devops": devops_res, "profile": profile}


try:
    res = await with_budget(
        run_bootstrap,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    profile_path = common.save_repo_profile(repo_root, res["profile"])
    state["artifacts"]["repo_profile"] = str(profile_path)
    state["build_progress"]["wave_0_bootstrap"] = {
        "completed": True,
        "architect_commit": res["architect"]["commit_sha"],
        "devops_commit": res["devops"]["commit_sha"],
    }
    state["current_phase"] = "build"
    common.record_metrics(state, "bootstrap", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    log(f"Wave 0 bootstrap complete ({toks['total_tokens']} tokens, {elapsed}s)")
    print(json.dumps({
        "status": "completed",
        "architect": res["architect"],
        "devops": res["devops"],
        "repo_profile": str(profile_path),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    log("Bootstrap hit budget cap:", exc)
    state["status"] = "budget_paused"
    state["current_phase"] = "bootstrap"
    common.record_metrics(state, "bootstrap", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "bootstrap",
        "reason": str(exc),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
