"""Phase: Brownfield Codebase Scout (Onboard).

Inspects an existing repository read-only and saves `.shipyard/repo-profile.json`
so downstream PM, UI/UX, Architect, Developer, Reviewer, QA, and DevOps agents
share accurate knowledge of the stack, conventions, and real test/build commands.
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
run_id = args.get("run_id")
force = bool(args.get("force", False))
cfg = common.load_config(repo_root)
budget = common.resolve_budget(cfg, "onboard", args)
t0 = time.monotonic()

if not force and not common.needs_onboard(repo_root):
    profile = common.load_repo_profile(repo_root)
    log("Using cached repo profile:", common.repo_profile_path(repo_root, cfg))
    print(json.dumps({"status": "cached", "profile_path": str(common.repo_profile_path(repo_root, cfg)), "profile": profile}, indent=2))
else:
    phase("Codebase Scout")
    scout_model = common.resolve_model(cfg, "scout")

    async def run_onboard(scope):
        prompt = f"""You are the Codebase Scout for `/shipyard`.
Repository root: `{repo_root}`

Task (READ-ONLY — do NOT edit any files):
1. Inspect the repository layout, build/package manifests (e.g., package.json, pyproject.toml, go.mod, Cargo.toml, *.csproj, Makefile, docker-compose), CI workflows, test setup, and any existing `AGENTS.md` / `GEMINI.md` / `README.md`.
2. Identify the exact real commands for install, build, lint, typecheck, test, and e2e (leave empty string `""` if not configured).
3. Identify whether the repo has a UI/frontend (`has_ui`, `ui_stack`), key directories, coding/testing conventions, and a concise architecture summary.

Return your findings via `finish` matching the required JSON schema."""
        profile = await agent(
            prompt,
            schema=common.SCOUT_SCHEMA,
            role="Codebase Scout",
            model=scout_model,
            workspace="inherit",
        )
        return profile

    try:
        profile = await with_budget(
            run_onboard,
            max_tokens=budget["max_tokens"],
            max_agents=budget["max_agents"],
            max_seconds=budget["max_seconds"],
        )
        profile_path = common.save_repo_profile(repo_root, profile)
        elapsed = round(time.monotonic() - t0, 2)
        toks = tokens_used()
        log(f"Saved repo profile to {profile_path} ({toks['total_tokens']} tokens, {elapsed}s)")
        if run_id:
            state = common.load_state(repo_root, run_id)
            state["artifacts"]["repo_profile"] = str(profile_path)
            common.record_metrics(state, "onboard", toks, elapsed)
            common.save_state(repo_root, run_id, state)
        print(json.dumps({
            "status": "completed",
            "profile_path": str(profile_path),
            "profile": profile,
            "tokens_used": toks,
            "elapsed_seconds": elapsed,
        }, indent=2))
    except BudgetExceeded as exc:
        elapsed = round(time.monotonic() - t0, 2)
        toks = tokens_used()
        log("Onboard hit budget cap:", exc)
        if run_id:
            state = common.load_state(repo_root, run_id)
            state["status"] = "budget_paused"
            state["current_phase"] = "onboard"
            common.record_metrics(state, "onboard", toks, elapsed)
            common.save_state(repo_root, run_id, state)
        print(json.dumps({
            "status": "budget_paused",
            "phase": "onboard",
            "reason": str(exc),
            "tokens_used": toks,
            "elapsed_seconds": elapsed,
        }, indent=2))
