"""Phase: Opt-In Post-Ship Retrospective.

Runs ONLY after CEO approves the final release gate and opts into a retro.
Read-only analysis of the completed run that writes `<run_dir>/retro-proposal.md`
proposing updates to `.shipyard/repo-profile.json`, ADRs, or `AGENTS.md`.
Never mutates committed repository files without explicit CEO approval.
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
budget = common.resolve_budget(cfg, "retro", args)
rdir = common.run_dir_path(repo_root, run_id, cfg)
proposal_path = rdir / "retro-proposal.md"
retro_model = common.resolve_model(cfg, "retro")
t0 = time.monotonic()

phase("Post-Ship Retrospective")


async def run_retro(scope):
    state_digest = {
        "run_id": state.get("run_id"),
        "track": state.get("track"),
        "goal": state.get("goal"),
        "status": state.get("status"),
        "completed_waves": (state.get("build_progress") or {}).get("completed_waves", []),
        "tasks": {
            tid: {
                "status": info.get("status"),
                "cycles": info.get("cycles"),
                "reason": info.get("reason"),
            }
            for tid, info in ((state.get("build_progress") or {}).get("tasks") or {}).items()
        },
        "metrics": state.get("metrics"),
    }
    prompt = f"""You are the Engineering Retrospective Analyst for `/shipyard`.
Repository root: `{repo_root}` | Run ID: `{run_id}`

## Run State & Metrics (Digest)
{common.compact_json(state_digest)}

## Instructions (DO NOT edit committed repository files)
1. Inspect the run artifacts in `{rdir}` (build-summary.json, qa-report.md, review-report.md, PR_SUMMARY.md if present) and `.shipyard/repo-profile.json` if present.
2. Identify concrete lessons learned:
   - What caused rework cycles or merge conflicts (if any)?
   - Should `.shipyard/repo-profile.json` be updated with newly discovered commands, conventions, or directories?
   - Are there any durable engineering gotchas worth adding to `AGENTS.md` or a follow-up ADR?
3. Write a concise, actionable proposal markdown file ONLY at `{proposal_path}` so the CEO can approve or skip each suggestion.

Return structured JSON via `finish`."""
    return await agent(
        prompt,
        schema=common.RETRO_SCHEMA,
        role="Retrospective Analyst",
        model=retro_model,
        workspace="inherit",
    )


try:
    res = await with_budget(
        run_retro,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    state["artifacts"]["retro_proposal"] = res["proposal_path"]
    common.record_metrics(state, "retro", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "completed",
        "retro": res,
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    state["status"] = "budget_paused"
    state["current_phase"] = "retro"
    common.record_metrics(state, "retro", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "retro",
        "reason": str(exc),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
