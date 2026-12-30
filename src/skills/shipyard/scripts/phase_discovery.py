"""Phase: Discovery (PM + optional UI/UX Designer).

Produces:
- Permanent PRD / Lightweight Feature Spec in `<specs_dir>/<slug>.md`
- UX Specification in `<run_dir>/ux-spec.md` (when `ui_applicable` is true)
Supports CEO revision feedback cleanly on re-runs.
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
budget = common.resolve_budget(cfg, "discovery", args)
rdir = common.run_dir_path(repo_root, run_id, cfg)
specs_rel = (cfg.get("artifacts") or {}).get("specs_dir", "docs/specs")
spec_path = repo_root / specs_rel / f"{state['slug']}.md"
ux_spec_path = rdir / "ux-spec.md"
repo_profile = common.load_repo_profile(repo_root)
prd_template = common.read_template_section("1.")
lang_note = common.language_instruction(cfg)

t0 = time.monotonic()

# Ensure feature branch is active before writing permanent spec docs
common.ensure_branch_checked_out(repo_root, state["feature_branch"])
state["status"] = "running"
state["current_phase"] = "discovery"
common.save_state(repo_root, run_id, state)

pm_model = common.resolve_model(cfg, "pm")
uiux_model = common.resolve_model(cfg, "uiux")


async def run_discovery(scope):
    phase("PM — Product Specification")
    profile_block = common.compact_json(repo_profile) if repo_profile else "Greenfield repository (no existing codebase)."
    feedback_block = (
        f"\n## CEO Revision Feedback (MUST address every item)\n{feedback}\n"
        if feedback
        else ""
    )
    depth_note = (
        "Write a comprehensive PRD covering full problem context, user stories, flows, edge cases, security/privacy, assumptions, risks, and numbered Acceptance Criteria (AC-1..AC-N)."
        if mode == "full"
        else "Write a crisp, focused Lightweight Feature Spec (concise problem, scope/non-goals, edge cases/security, and numbered Acceptance Criteria AC-1..AC-N)."
    )

    pm_prompt = f"""You are the Product Manager (`pm`) for `/shipyard`.
Repository root: `{repo_root}`
Run ID: `{run_id}` | Track: `{state['track']}` | Greenfield: `{state['greenfield']}` | Mode: `{mode}`
{lang_note}
## CEO Goal
{state['goal']}

## CEO Clarifications
{common.compact_json(state.get('clarifications') or {})}
{feedback_block}
## Repository Profile
{profile_block}

## Instructions
1. {depth_note}
2. If brownfield, inspect relevant existing docs/code briefly to ground your spec in reality (do NOT modify source code).
3. Write the specification markdown file to: `{spec_path}` (create parent directories if needed).
4. Follow the PRD / Feature Spec template conventions below:
{prd_template}
5. Every Acceptance Criterion (`AC-1`, `AC-2`, ...) MUST be concrete, observable, and directly testable by QA.
6. Set `ui_applicable` truthfully (`true` if user-facing UI/frontend changes are needed, `false` for pure backend/API/CLI/infra).

Return structured JSON via `finish` matching the required schema."""

    pm_result = await agent(
        pm_prompt,
        schema=common.PM_SCHEMA,
        role="PM — Spec & AC",
        model=pm_model,
        workspace="inherit",
    )
    log("PM completed spec:", pm_result["spec_path"], f"({len(pm_result['acceptance_criteria'])} ACs)")

    # Determine if UI/UX should run (CEO flag OR PM detection)
    run_uiux = bool(state.get("ui_applicable") or pm_result.get("ui_applicable"))
    ux_result = None

    if run_uiux:
        phase("UI/UX Designer — Flows & Wireframes")
        ux_prompt = f"""You are the UI/UX Designer (`uiux`) for `/shipyard`.
Repository root: `{repo_root}`
Run ID: `{run_id}` | Greenfield: `{state['greenfield']}`

## Approved/Draft Product Spec
Read `{spec_path}` in full first.
{feedback_block}
## Repository Profile
{profile_block}

## Instructions
1. If brownfield, inspect existing UI components, styles, and design tokens so your design integrates seamlessly. If greenfield, establish a clean, cohesive visual design system and tokens.
2. Produce a thorough UX Specification at `{ux_spec_path}` containing:
   - User flows (Mermaid flowchart/state diagrams)
   - Screen/component layouts & wireframes (clear ASCII wireframes or an optional companion HTML preview under `{rdir}/ux-preview.html`)
   - All UI states: Default, Loading, Empty, Error, Validation
   - Design tokens (palette, typography, spacing, reusable component contracts)
   - Concrete Accessibility (`a11y`) checklist (keyboard navigation, focus, ARIA labels, contrast)
3. Do NOT modify production source code in this phase.

Return structured JSON via `finish` matching the required schema."""

        ux_result = await agent(
            ux_prompt,
            schema=common.UIUX_SPEC_SCHEMA,
            role="UI/UX — Flows & Spec",
            model=uiux_model,
            workspace="inherit",
        )
        log("UI/UX completed spec:", ux_result["ux_spec_path"])
    else:
        log("UI/UX Designer auto-skipped (backend/CLI/non-UI task).")

    return {"pm": pm_result, "ux": ux_result, "ui_applicable": run_uiux}


try:
    result = await with_budget(
        run_discovery,
        max_tokens=budget["max_tokens"],
        max_agents=budget["max_agents"],
        max_seconds=budget["max_seconds"],
    )
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()

    state["ui_applicable"] = result["ui_applicable"]
    state["artifacts"]["spec"] = result["pm"]["spec_path"]
    state["artifacts"]["acceptance_criteria"] = result["pm"]["acceptance_criteria"]
    if result["ux"]:
        state["artifacts"]["ux_spec"] = result["ux"]["ux_spec_path"]
    common.atomic_write_json(rdir / "discovery-summary.json", result)

    if state["track"] == "epic":
        state["status"] = "awaiting_gate"
        state["pending_gate"] = "gate_1_discovery"
        state["current_phase"] = "architecture"
    else:
        # Feature track proceeds straight into light architecture before Gate 1
        state["status"] = "running"
        state["current_phase"] = "architecture"

    common.record_metrics(state, "discovery", toks, elapsed)
    common.save_state(repo_root, run_id, state)

    print(json.dumps({
        "status": "completed",
        "next_gate": state["pending_gate"],
        "pm": result["pm"],
        "ux": result["ux"],
        "ui_applicable": result["ui_applicable"],
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
except BudgetExceeded as exc:
    elapsed = round(time.monotonic() - t0, 2)
    toks = tokens_used()
    log("Discovery hit budget cap:", exc)
    state["status"] = "budget_paused"
    state["current_phase"] = "discovery"
    common.record_metrics(state, "discovery", toks, elapsed)
    common.save_state(repo_root, run_id, state)
    print(json.dumps({
        "status": "budget_paused",
        "phase": "discovery",
        "reason": str(exc),
        "tokens_used": toks,
        "elapsed_seconds": elapsed,
    }, indent=2))
