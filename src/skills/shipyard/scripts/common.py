#!/usr/bin/env python3
"""Shared stdlib-only library & Coordinator CLI for the /shipyard Antigravity plugin.

Design goals:
- Zero third-party dependencies (runs cleanly on stock python3 without PyYAML).
- Supports JSON natively plus a clean pure-stdlib YAML-subset parser for optional
  `.shipyard/config.yaml` / `~/.gemini/config/shipyard.yaml` user overrides.
- Atomic state persistence for resumability across conversations and budget pauses.
- Deterministic git branch, `.git/info/exclude`, worktree, and merge operations.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional


SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS_DIR.parent
DEFAULT_CONFIG_PATH = SKILL_DIR / "config.default.json"
GLOBAL_CONFIG_CANDIDATES = [
    Path.home() / ".gemini" / "config" / "shipyard.json",
    Path.home() / ".gemini" / "config" / "shipyard.yaml",
    Path.home() / ".gemini" / "config" / "shipyard.yml",
]
VALID_MODELS = {"inherit", "pro", "flash", "flash_lite"}


# ---------------------------------------------------------------------------
# Pure-stdlib YAML subset parser (handles user `.shipyard/config.yaml` overrides)
# ---------------------------------------------------------------------------

def _parse_scalar(val: str) -> Any:
    s = val.strip()
    if not s or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except Exception:
                return s[1:-1]
        return s[1:-1]
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
        try:
            return json.loads(s)
        except Exception:
            if s.startswith("[") and s.endswith("]"):
                inner = s[1:-1].strip()
                if not inner:
                    return []
                return [_parse_scalar(part) for part in inner.split(",")]
            return s
    if re.fullmatch(r"-?\d+", s):
        try:
            return int(s)
        except ValueError:
            pass
    if re.fullmatch(r"-?\d+\.\d+", s):
        try:
            return float(s)
        except ValueError:
            pass
    return s


def _strip_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            if idx == 0 or line[idx - 1] != "\\":
                in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def parse_simple_yaml(text: str) -> Any:
    """Parse JSON or a standard indentation-based YAML subset (dicts, lists, scalars)."""
    stripped = text.strip()
    if not stripped:
        return {}
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(stripped)

    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_inline_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.strip()))

    if not lines:
        return {}

    def parse_block(index: int, min_indent: int) -> tuple[Any, int]:
        if index >= len(lines):
            return {}, index
        first_indent, first_content = lines[index]
        if first_content.startswith("- ") or first_content == "-":
            result_list: list[Any] = []
            while index < len(lines):
                ind, content = lines[index]
                if ind < min_indent or ind != first_indent:
                    break
                if not (content.startswith("- ") or content == "-"):
                    break
                rest = content[2:].strip() if content.startswith("- ") else ""
                index += 1
                if not rest:
                    if index < len(lines) and lines[index][0] > ind:
                        val, index = parse_block(index, lines[index][0])
                        result_list.append(val)
                    else:
                        result_list.append(None)
                elif ":" in rest and not rest.startswith(('"', "'", "[", "{")):
                    # Inline mapping start inside list item
                    key, _, v = rest.partition(":")
                    item: dict[str, Any] = {}
                    v = v.strip()
                    if v:
                        item[key.strip()] = _parse_scalar(v)
                    elif index < len(lines) and lines[index][0] > ind:
                        sub_val, index = parse_block(index, lines[index][0])
                        item[key.strip()] = sub_val
                    else:
                        item[key.strip()] = None
                    if index < len(lines) and lines[index][0] > ind:
                        extra, index = parse_block(index, lines[index][0])
                        if isinstance(extra, dict):
                            item.update(extra)
                    result_list.append(item)
                else:
                    result_list.append(_parse_scalar(rest))
            return result_list, index

        def _parse_block_scalar(start_idx: int, parent_indent: int, style: str) -> tuple[str, int]:
            folded = style.startswith(">")
            chunks: list[str] = []
            idx = start_idx
            while idx < len(lines) and lines[idx][0] > parent_indent:
                chunks.append(lines[idx][1])
                idx += 1
            return (" ".join(chunks) if folded else "\n".join(chunks)), idx

        result_dict: dict[str, Any] = {}
        while index < len(lines):
            ind, content = lines[index]
            if ind < min_indent or ind != first_indent:
                break
            if content.startswith("- ") or content == "-":
                break
            if ":" not in content:
                index += 1
                continue
            key, _, val_str = content.partition(":")
            key = key.strip().strip('"').strip("'")
            val_str = val_str.strip()
            index += 1
            if val_str in ("|", "|-", "|+", ">", ">-", ">+"):
                block_val, index = _parse_block_scalar(index, ind, val_str)
                result_dict[key] = block_val
            elif val_str:
                result_dict[key] = _parse_scalar(val_str)
            elif index < len(lines) and lines[index][0] > ind:
                nested, index = parse_block(index, lines[index][0])
                result_dict[key] = nested
            elif (
                index < len(lines)
                and lines[index][0] == ind
                and (lines[index][1].startswith("- ") or lines[index][1] == "-")
            ):
                # Support same-indent YAML block lists:
                # items:
                # - one
                # - two
                nested, index = parse_block(index, ind)
                result_dict[key] = nested
            else:
                result_dict[key] = None
        return result_dict, index

    parsed, _ = parse_block(0, lines[0][0])
    return parsed


def load_data_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        data = parse_simple_yaml(text)
    return data if isinstance(data, dict) else {}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = deep_merge(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def slugify(text: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:max_len].strip("-")) or "run"


# ---------------------------------------------------------------------------
# Config, State, Repo Profile & Reference Loaders
# ---------------------------------------------------------------------------

def load_config(repo_root: str | Path) -> dict[str, Any]:
    repo = Path(repo_root).resolve()
    cfg = load_data_file(DEFAULT_CONFIG_PATH)

    for global_candidate in GLOBAL_CONFIG_CANDIDATES:
        if global_candidate.is_file():
            cfg = deep_merge(cfg, load_data_file(global_candidate))
            break

    repo_candidates = [
        repo / ".shipyard" / "config.json",
        repo / ".shipyard" / "config.yaml",
        repo / ".shipyard" / "config.yml",
    ]
    for candidate in repo_candidates:
        if candidate.is_file():
            cfg = deep_merge(cfg, load_data_file(candidate))
            break

    return cfg


def resolve_model(cfg: dict[str, Any], role_key: str) -> str:
    models = cfg.get("models") or {}
    val = str(models.get(role_key, "inherit"))
    return val if val in VALID_MODELS else "inherit"


def compact_json(data: Any) -> str:
    """Serialize data as compact JSON (no indentation) to save prompt tokens."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def language_instruction(cfg: dict[str, Any]) -> str:
    """Return a concise output-language directive when config `language` is non-English."""
    lang = str((cfg or {}).get("language") or "en").strip()
    if not lang or lang.lower().startswith("en"):
        return ""
    return f"\n## Language Requirement\nWrite human-facing prose, specs, summaries, and reports in `{lang}` (keep code, identifiers, file paths, and JSON keys in English).\n"


def read_template_section(heading_prefix: str) -> str:
    """Extract a single `## <heading_prefix>...` section from `references/templates.md`."""
    content = read_reference("templates.md")
    if not content:
        return ""
    pattern = re.compile(rf"(^##\s+{re.escape(heading_prefix)}[^\n]*\n.*?)(?=^##\s+|\Z)", re.MULTILINE | re.DOTALL)
    m = pattern.search(content)
    return m.group(1).strip() if m else content[:1800]


def resolve_budget(cfg: dict[str, Any], phase_name: str, args: Optional[dict[str, Any]] = None) -> dict[str, int]:
    args = args or {}
    budgets = cfg.get("budgets") or {}
    base = dict(budgets.get(phase_name) or {"max_tokens": 2000000, "max_agents": 12, "max_seconds": 1200})
    raw_mult = args.get("budget_multiplier", 1.0)
    mult = float(raw_mult) if raw_mult is not None else 1.0
    if mult <= 0:
        raise ValueError(f"budget_multiplier must be positive, got {mult}")
    if mult != 1.0:
        base["max_tokens"] = int(base["max_tokens"] * mult)
        base["max_agents"] = max(int(base["max_agents"] * mult), base["max_agents"] + 2)
        base["max_seconds"] = int(base["max_seconds"] * mult)
    for k in ("max_tokens", "max_agents", "max_seconds"):
        if args.get(k) is not None:
            base[k] = int(args[k])
    return base


def runs_dir_path(repo_root: str | Path, cfg: Optional[dict[str, Any]] = None) -> Path:
    repo = Path(repo_root).resolve()
    cfg = cfg or load_config(repo)
    rel = (cfg.get("artifacts") or {}).get("runs_dir", ".shipyard/runs")
    return repo / rel


def run_dir_path(repo_root: str | Path, run_id: str, cfg: Optional[dict[str, Any]] = None) -> Path:
    return runs_dir_path(repo_root, cfg) / run_id


def active_marker_path(repo_root: str | Path, cfg: Optional[dict[str, Any]] = None) -> Path:
    return runs_dir_path(repo_root, cfg) / ".active"


def repo_profile_path(repo_root: str | Path, cfg: Optional[dict[str, Any]] = None) -> Path:
    repo = Path(repo_root).resolve()
    cfg = cfg or load_config(repo)
    rel = (cfg.get("artifacts") or {}).get("repo_profile_path", ".shipyard/repo-profile.json")
    return repo / rel


def load_state(repo_root: str | Path, run_id: str) -> dict[str, Any]:
    path = run_dir_path(repo_root, run_id) / "state.json"
    if not path.is_file():
        raise FileNotFoundError(f"Run state not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(repo_root: str | Path, run_id: str, state: dict[str, Any]) -> Path:
    state["updated_at"] = utc_now_iso()
    path = run_dir_path(repo_root, run_id) / "state.json"
    atomic_write_json(path, state)
    return path


def load_repo_profile(repo_root: str | Path) -> Optional[dict[str, Any]]:
    p = repo_profile_path(repo_root)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_repo_profile(repo_root: str | Path, profile: dict[str, Any]) -> Path:
    profile["updated_at"] = utc_now_iso()
    p = repo_profile_path(repo_root)
    atomic_write_json(p, profile)
    return p


def needs_onboard(repo_root: str | Path, max_age_days: int = 14) -> bool:
    p = repo_profile_path(repo_root)
    if not p.is_file():
        return True
    try:
        mtime = dt.datetime.fromtimestamp(p.stat().st_mtime, tz=dt.timezone.utc)
        age = dt.datetime.now(dt.timezone.utc) - mtime
        return age.days >= max_age_days
    except OSError:
        return True


def record_metrics(state: dict[str, Any], phase_name: str, tokens_dict: dict[str, Any], elapsed_seconds: float) -> None:
    metrics = state.setdefault("metrics", {"phases": {}, "total_tokens": 0, "total_seconds": 0.0})
    phases = metrics.setdefault("phases", {})
    prev = phases.get(phase_name) or {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "total_tokens": 0, "seconds": 0.0, "runs": 0}
    for k in ("input_tokens", "output_tokens", "cache_read_tokens", "total_tokens"):
        prev[k] = int(prev.get(k, 0)) + int(tokens_dict.get(k, 0))
    prev["seconds"] = round(float(prev.get("seconds", 0.0)) + float(elapsed_seconds), 2)
    prev["runs"] = int(prev.get("runs", 0)) + 1
    phases[phase_name] = prev
    metrics["total_tokens"] = sum(int(v.get("total_tokens", 0)) for v in phases.values())
    metrics["total_seconds"] = round(sum(float(v.get("seconds", 0.0)) for v in phases.values()), 2)


def read_reference(name: str) -> str:
    p = SKILL_DIR / "references" / name
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8")


def next_adr_number(repo_root: str | Path, cfg: Optional[dict[str, Any]] = None) -> int:
    repo = Path(repo_root).resolve()
    cfg = cfg or load_config(repo)
    adr_dir = repo / ((cfg.get("artifacts") or {}).get("adr_dir", "docs/adr"))
    if not adr_dir.is_dir():
        return 1
    max_num = 0
    for f in adr_dir.iterdir():
        m = re.match(r"^(\d+)-", f.name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    return max_num + 1


# ---------------------------------------------------------------------------
# Git, Worktree & Repo Inspection Helpers
# ---------------------------------------------------------------------------

def git_run(repo_root: str | Path, git_args: list[str], check: bool = True) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *git_args],
        cwd=str(repo_root),
        text=True,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(git_args)} failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def is_git_repo(repo_root: str | Path) -> bool:
    rc, _, _ = git_run(repo_root, ["rev-parse", "--is-inside-work-tree"], check=False)
    return rc == 0


def current_branch(repo_root: str | Path) -> Optional[str]:
    rc, out, _ = git_run(repo_root, ["symbolic-ref", "--short", "HEAD"], check=False)
    if rc == 0 and out:
        return out
    rc, out, _ = git_run(repo_root, ["rev-parse", "--short", "HEAD"], check=False)
    return out if rc == 0 else None


def has_commits(repo_root: str | Path) -> bool:
    rc, _, _ = git_run(repo_root, ["rev-parse", "--verify", "HEAD"], check=False)
    return rc == 0


def is_working_tree_dirty(repo_root: str | Path) -> bool:
    rc, out, _ = git_run(repo_root, ["status", "--porcelain"], check=False)
    return rc == 0 and bool(out.strip())


def detect_greenfield(repo_root: str | Path) -> bool:
    repo = Path(repo_root).resolve()
    if not repo.exists():
        return True
    ignored = {".git", ".shipyard", ".DS_Store", ".agents", ".agent"}
    entries = [p.name for p in repo.iterdir() if p.name not in ignored]
    if not entries:
        return True
    if not is_git_repo(repo) and len(entries) <= 2 and all(e.lower() in {"readme.md", "license", ".gitignore"} for e in entries):
        return True
    return False


def ensure_git_exclude(repo_root: str | Path, patterns: list[str]) -> None:
    repo = Path(repo_root).resolve()
    rc, git_common_dir, _ = git_run(repo, ["rev-parse", "--git-common-dir"], check=False)
    if rc != 0 or not git_common_dir:
        return
    common_path = Path(git_common_dir)
    if not common_path.is_absolute():
        common_path = (repo / common_path).resolve()
    exclude_file = common_path / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8").splitlines() if exclude_file.is_file() else []
    changed = False
    for pat in patterns:
        if pat not in existing:
            existing.append(pat)
            changed = True
    if changed:
        exclude_file.write_text("\n".join(existing).rstrip() + "\n", encoding="utf-8")


def ensure_branch_checked_out(repo_root: str | Path, branch_name: str, base_ref: Optional[str] = None) -> None:
    rc, _, _ = git_run(repo_root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"], check=False)
    if rc == 0:
        git_run(repo_root, ["checkout", branch_name])
    else:
        cmd = ["checkout", "-b", branch_name]
        if base_ref:
            cmd.append(base_ref)
        git_run(repo_root, cmd)


def create_task_worktree(
    repo_root: str | Path,
    run_id: str,
    task_id: str,
    base_branch: str,
    cfg: Optional[dict[str, Any]] = None,
) -> tuple[Path, str]:
    repo = Path(repo_root).resolve()
    cfg = cfg or load_config(repo)
    prefix = (cfg.get("git") or {}).get("branch_prefix", "shipyard")
    safe_task = slugify(task_id, max_len=24)
    task_branch = f"{prefix}/{run_id}/{safe_task}"
    wt_path = run_dir_path(repo, run_id, cfg) / "worktrees" / safe_task

    # Clean up any leftover worktree from a prior interrupted attempt
    if wt_path.exists():
        git_run(repo, ["worktree", "remove", "--force", str(wt_path)], check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    git_run(repo, ["worktree", "prune"], check=False)

    # Reset or create task branch from latest base_branch
    rc, _, _ = git_run(repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{task_branch}"], check=False)
    if rc == 0:
        git_run(repo, ["branch", "-D", task_branch], check=False)

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    git_run(repo, ["worktree", "add", "-b", task_branch, str(wt_path), base_branch])
    return wt_path, task_branch


def remove_task_worktree(
    repo_root: str | Path,
    wt_path: str | Path,
    task_branch: Optional[str] = None,
    delete_branch: bool = True,
) -> None:
    repo = Path(repo_root).resolve()
    wt = Path(wt_path)
    git_run(repo, ["worktree", "remove", "--force", str(wt)], check=False)
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    git_run(repo, ["worktree", "prune"], check=False)
    if delete_branch and task_branch:
        git_run(repo, ["branch", "-D", task_branch], check=False)


def merge_task_branch(
    repo_root: str | Path,
    feature_branch: str,
    task_branch: str,
    task_id: str,
    task_title: str,
) -> dict[str, Any]:
    """Merge `task_branch` into `feature_branch`. Leaves conflict state intact if conflicted."""
    repo = Path(repo_root).resolve()
    git_run(repo, ["checkout", feature_branch])
    msg = f"shipyard({task_id}): merge {task_title}"
    rc, out, err = git_run(repo, ["merge", "--no-ff", "-m", msg, task_branch], check=False)
    if rc == 0:
        _, commit_sha, _ = git_run(repo, ["rev-parse", "--short", "HEAD"])
        return {"merged": True, "conflicts": [], "commit": commit_sha, "message": out}

    # Gather conflicted files
    _, conflict_out, _ = git_run(repo, ["diff", "--name-only", "--diff-filter=U"], check=False)
    conflicts = [line.strip() for line in conflict_out.splitlines() if line.strip()]
    return {
        "merged": False,
        "conflicts": conflicts,
        "commit": None,
        "message": (err or out).strip(),
    }


def get_diff_summary(repo_root: str | Path, base_ref: str, head_ref: str = "HEAD") -> dict[str, Any]:
    _, stat, _ = git_run(repo_root, ["diff", "--stat", f"{base_ref}..{head_ref}"], check=False)
    _, files_out, _ = git_run(repo_root, ["diff", "--name-only", f"{base_ref}..{head_ref}"], check=False)
    _, log_out, _ = git_run(repo_root, ["log", "--oneline", f"{base_ref}..{head_ref}"], check=False)
    return {
        "diff_stat": stat,
        "changed_files": [f.strip() for f in files_out.splitlines() if f.strip()],
        "commits": [c.strip() for c in log_out.splitlines() if c.strip()],
    }


def get_bounded_diff(repo_root: str | Path, base_ref: str, head_ref: str = "HEAD", max_chars: int = 8000) -> str:
    """Return a bounded unified diff snippet to reduce redundant agent repo scans."""
    rc, out, _ = git_run(repo_root, ["diff", f"{base_ref}..{head_ref}"], check=False)
    if rc != 0 or not out:
        return ""
    if len(out) <= max_chars:
        return out
    return out[:max_chars] + f"\n... (diff truncated at {max_chars} chars; run `git diff {base_ref}..{head_ref}` for full diff)"


def run_commands_check(cwd: str | Path, commands: list[str], timeout_seconds: int = 300) -> dict[str, Any]:
    """Run verification commands deterministically in `cwd` before spawning a Code Reviewer."""
    results: list[dict[str, Any]] = []
    all_passed = True
    for cmd in commands:
        cmd = (cmd or "").strip()
        if not cmd:
            continue
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                shell=True,
                text=True,
                capture_output=True,
                timeout=timeout_seconds,
            )
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            snippet = combined[-1500:] if len(combined) > 1500 else combined
            passed = proc.returncode == 0
            if not passed:
                all_passed = False
            results.append({
                "command": cmd,
                "exit_code": proc.returncode,
                "passed": passed,
                "output_tail": snippet,
            })
        except subprocess.TimeoutExpired:
            all_passed = False
            results.append({
                "command": cmd,
                "exit_code": 124,
                "passed": False,
                "output_tail": f"Command timed out after {timeout_seconds}s.",
            })
        except OSError as exc:
            all_passed = False
            results.append({
                "command": cmd,
                "exit_code": 127,
                "passed": False,
                "output_tail": str(exc),
            })
    return {"passed": all_passed, "results": results}


def summarize_rejection_history(history: list[dict[str, Any]], max_issues_per_cycle: int = 6) -> list[dict[str, Any]]:
    """Trim rejection/verification history down to concise blocking facts to avoid prompt bloat."""
    trimmed: list[dict[str, Any]] = []
    for item in history or []:
        entry: dict[str, Any] = {"cycle": item.get("cycle")}
        if item.get("summary"):
            entry["summary"] = str(item["summary"])[:300]
        if item.get("blocking_issues"):
            entry["blocking_issues"] = [
                {
                    "severity": i.get("severity"),
                    "file": i.get("file"),
                    "line": i.get("line"),
                    "issue": str(i.get("issue", ""))[:240],
                    "required_fix": str(i.get("required_fix", ""))[:240],
                }
                for i in (item["blocking_issues"] or [])[:max_issues_per_cycle]
            ]
        for key in ("review", "qa", "uiux_review"):
            sub = item.get(key)
            if isinstance(sub, dict):
                sub_summary: dict[str, Any] = {}
                if "approved" in sub:
                    sub_summary["approved"] = sub["approved"]
                if "passed" in sub:
                    sub_summary["passed"] = sub["passed"]
                if sub.get("blocking_issues"):
                    sub_summary["blocking_issues"] = [
                        (
                            f"{b.get('file')}:{b.get('line','')} {str(b.get('issue',''))[:180]}"
                            if isinstance(b, dict)
                            else str(b)[:180]
                        )
                        for b in (sub["blocking_issues"] or [])[:max_issues_per_cycle]
                    ]
                if sub.get("blocking_defects"):
                    sub_summary["blocking_defects"] = [
                        str(d)[:200] for d in (sub["blocking_defects"] or [])[:max_issues_per_cycle]
                    ]
                entry[key] = sub_summary
        trimmed.append(entry)
    return trimmed


def check_github_available() -> bool:
    return shutil.which("gh") is not None


def validate_task_dag(tasks_data: dict[str, Any]) -> list[str]:
    """Validate Architect's Wave Task DAG for structural correctness."""
    errors: list[str] = []
    waves = tasks_data.get("waves")
    if not isinstance(waves, list) or not waves:
        return ["Task DAG must contain a non-empty 'waves' list."]
    # Sort waves by numeric wave index so out-of-order lists don't cause false dep errors
    indexed_waves = [w for w in waves if isinstance(w, dict)]
    indexed_waves.sort(key=lambda w: w.get("wave") if isinstance(w.get("wave"), int) else -1)
    seen_ids: dict[str, int] = {}
    for w in indexed_waves:
        w_num = w.get("wave")
        if not isinstance(w_num, int) or w_num < 1:
            errors.append(f"Invalid wave number: {w_num}")
            continue
        tasks = w.get("tasks") or []
        if not tasks:
            errors.append(f"Wave {w_num} has no tasks.")
            continue
        for t in tasks:
            tid = str(t.get("id") or "").strip()
            if not tid:
                errors.append(f"Wave {w_num} contains a task with empty id.")
                continue
            if tid in seen_ids:
                errors.append(f"Duplicate task id: {tid}")
            seen_ids[tid] = w_num
        for t in tasks:
            tid = str(t.get("id") or "").strip()
            for dep in t.get("depends_on") or []:
                if dep not in seen_ids:
                    errors.append(f"Task {tid} (wave {w_num}) depends on unknown or later-wave task '{dep}'.")
                elif seen_ids[dep] >= w_num:
                    errors.append(f"Task {tid} (wave {w_num}) depends on '{dep}' in wave {seen_ids[dep]} (must be earlier wave).")
    return errors


# ---------------------------------------------------------------------------
# Shared JSON Schemas for `run_workflow` Agent `finish` Contracts
# ---------------------------------------------------------------------------

SCOUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["repo_name", "languages", "frameworks", "commands", "conventions", "architecture_summary"],
    "properties": {
        "repo_name": {"type": "string"},
        "languages": {"type": "array", "items": {"type": "string"}},
        "frameworks": {"type": "array", "items": {"type": "string"}},
        "package_manager": {"type": "string"},
        "has_ui": {"type": "boolean"},
        "ui_stack": {"type": "string"},
        "commands": {
            "type": "object",
            "properties": {
                "install": {"type": "string"},
                "build": {"type": "string"},
                "lint": {"type": "string"},
                "typecheck": {"type": "string"},
                "test": {"type": "string"},
                "e2e": {"type": "string"},
            },
        },
        "existing_rules_files": {"type": "array", "items": {"type": "string"}},
        "key_directories": {"type": "array", "items": {"type": "string"}},
        "conventions": {"type": "array", "items": {"type": "string"}},
        "architecture_summary": {"type": "string"},
    },
}

PM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["spec_path", "title", "summary", "acceptance_criteria", "risks", "assumptions", "ui_applicable"],
    "properties": {
        "spec_path": {"type": "string"},
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "acceptance_criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "statement"],
                "properties": {
                    "id": {"type": "string"},
                    "statement": {"type": "string"},
                },
            },
        },
        "non_goals": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "ui_applicable": {"type": "boolean"},
    },
}

UIUX_SPEC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["ux_spec_path", "summary", "screens_or_components", "a11y_requirements"],
    "properties": {
        "ux_spec_path": {"type": "string"},
        "summary": {"type": "string"},
        "screens_or_components": {"type": "array", "items": {"type": "string"}},
        "design_tokens_summary": {"type": "string"},
        "a11y_requirements": {"type": "array", "items": {"type": "string"}},
    },
}

ARCHITECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["tech_spec_path", "adr_paths", "summary", "waves", "risks"],
    "properties": {
        "tech_spec_path": {"type": "string"},
        "adr_paths": {"type": "array", "items": {"type": "string"}},
        "recommended_stack": {"type": "string"},
        "summary": {"type": "string"},
        "risks": {"type": "array", "items": {"type": "string"}},
        "waves": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["wave", "rationale", "tasks"],
                "properties": {
                    "wave": {"type": "integer"},
                    "rationale": {"type": "string"},
                    "tasks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["id", "title", "description", "complexity", "depends_on", "owned_paths", "acceptance_criteria", "verification_commands"],
                            "properties": {
                                "id": {"type": "string"},
                                "title": {"type": "string"},
                                "description": {"type": "string"},
                                "complexity": {"type": "string", "enum": ["standard", "complex"]},
                                "depends_on": {"type": "array", "items": {"type": "string"}},
                                "owned_paths": {"type": "array", "items": {"type": "string"}},
                                "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                                "verification_commands": {"type": "array", "items": {"type": "string"}},
                                "ui_task": {"type": "boolean"},
                            },
                        },
                    },
                },
            },
        },
    },
}

DEV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["success", "summary", "files_changed", "commands_run", "commit_sha"],
    "properties": {
        "success": {"type": "boolean"},
        "summary": {"type": "string"},
        "files_changed": {"type": "array", "items": {"type": "string"}},
        "commands_run": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["command", "exit_code", "summary"],
                "properties": {
                    "command": {"type": "string"},
                    "exit_code": {"type": "integer"},
                    "summary": {"type": "string"},
                },
            },
        },
        "commit_sha": {"type": "string"},
        "notes": {"type": "string"},
    },
}

REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["approved", "summary", "blocking_issues", "non_blocking_notes"],
    "properties": {
        "approved": {"type": "boolean"},
        "summary": {"type": "string"},
        "blocking_issues": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "file", "issue", "required_fix"],
                "properties": {
                    "severity": {"type": "string"},
                    "file": {"type": "string"},
                    "line": {"type": "string"},
                    "issue": {"type": "string"},
                    "required_fix": {"type": "string"},
                },
            },
        },
        "non_blocking_notes": {"type": "array", "items": {"type": "string"}},
        "security_checked": {"type": "boolean"},
    },
}

QA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["passed", "qa_report_path", "summary", "commands_run", "ac_matrix", "blocking_defects"],
    "properties": {
        "passed": {"type": "boolean"},
        "qa_report_path": {"type": "string"},
        "summary": {"type": "string"},
        "commands_run": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["command", "exit_code", "summary"],
                "properties": {
                    "command": {"type": "string"},
                    "exit_code": {"type": "integer"},
                    "summary": {"type": "string"},
                },
            },
        },
        "ac_matrix": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["ac_id", "test_name", "status", "evidence"],
                "properties": {
                    "ac_id": {"type": "string"},
                    "test_name": {"type": "string"},
                    "status": {"type": "string"},
                    "evidence": {"type": "string"},
                },
            },
        },
        "ui_verification_mode": {"type": "string"},
        "blocking_defects": {"type": "array", "items": {"type": "string"}},
        "commit_sha": {"type": "string"},
    },
}

UIUX_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["approved", "summary", "blocking_issues", "non_blocking_notes"],
    "properties": {
        "approved": {"type": "boolean"},
        "summary": {"type": "string"},
        "verification_method": {"type": "string"},
        "blocking_issues": {"type": "array", "items": {"type": "string"}},
        "non_blocking_notes": {"type": "array", "items": {"type": "string"}},
    },
}

DEVOPS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["pr_summary_path", "summary", "files_updated", "commit_sha"],
    "properties": {
        "pr_summary_path": {"type": "string"},
        "summary": {"type": "string"},
        "files_updated": {"type": "array", "items": {"type": "string"}},
        "env_vars_added": {"type": "array", "items": {"type": "string"}},
        "commit_sha": {"type": "string"},
    },
}

ARCHITECT_ESCALATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["recoverable", "root_cause", "guidance_for_developer", "ceo_escalation_summary"],
    "properties": {
        "recoverable": {"type": "boolean"},
        "root_cause": {"type": "string"},
        "guidance_for_developer": {"type": "string"},
        "ceo_escalation_summary": {"type": "string"},
    },
}

RETRO_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["proposal_path", "summary", "lessons_learned", "suggested_profile_updates"],
    "properties": {
        "proposal_path": {"type": "string"},
        "summary": {"type": "string"},
        "lessons_learned": {"type": "array", "items": {"type": "string"}},
        "suggested_profile_updates": {"type": "array", "items": {"type": "string"}},
        "suggested_adr_or_doc_updates": {"type": "array", "items": {"type": "string"}},
    },
}


# ---------------------------------------------------------------------------
# Coordinator CLI Subcommands (invoked by SKILL.md)
# ---------------------------------------------------------------------------

def cmd_preflight(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    greenfield = detect_greenfield(repo)
    git_ok = is_git_repo(repo)
    branch = current_branch(repo) if git_ok else None
    dirty = is_working_tree_dirty(repo) if git_ok else False
    active_file = active_marker_path(repo, cfg)
    active_run_id = active_file.read_text(encoding="utf-8").strip() if active_file.is_file() else None
    return {
        "repo_root": str(repo),
        "greenfield": greenfield,
        "is_git_repo": git_ok,
        "current_branch": branch,
        "working_tree_dirty": dirty,
        "needs_onboard": False if greenfield else needs_onboard(repo),
        "repo_profile_exists": repo_profile_path(repo, cfg).is_file(),
        "active_run_id": active_run_id,
        "gh_cli_available": check_github_available(),
        "config_summary": {
            "models": cfg.get("models"),
            "github_auto_pr": (cfg.get("git") or {}).get("github_auto_pr", False),
            "preferred_stacks": (cfg.get("greenfield") or {}).get("preferred_stacks", []),
        },
    }


def cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    repo.mkdir(parents=True, exist_ok=True)
    cfg = load_config(repo)
    active_file = active_marker_path(repo, cfg)
    if active_file.is_file() and not getattr(args, "force", False):
        existing_id = active_file.read_text(encoding="utf-8").strip()
        raise RuntimeError(
            f"Another /shipyard run is currently active ({existing_id}). "
            f"Pause/abort it first, resume it, or re-run with --force."
        )
    greenfield = args.greenfield.lower() == "true"
    ui_applicable = args.ui.lower() == "true"
    track = args.track.lower()
    if track not in ("epic", "feature", "bug"):
        raise ValueError(f"Unsupported track: {track}")

    clarifications: Any = {}
    if args.clarifications_json:
        try:
            clarifications = json.loads(args.clarifications_json)
        except json.JSONDecodeError:
            clarifications = {"notes": args.clarifications_json}

    # Ensure git repository exists and has a base commit before branching
    if not is_git_repo(repo):
        git_run(repo, ["init", "-b", "main"])
    if not has_commits(repo):
        git_run(repo, ["commit", "--allow-empty", "-m", "chore: initial repository commit"])

    base_branch = current_branch(repo) or "main"
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = slugify(args.goal, max_len=28)
    run_id = f"{stamp}-{slug}"

    prefix = (cfg.get("git") or {}).get("branch_prefix", "shipyard")
    feature_branch = f"{prefix}/{run_id}/feature"

    # Configure git exclusions for transient state BEFORE creating run dir
    if (cfg.get("artifacts") or {}).get("gitignore_runs", True):
        ensure_git_exclude(repo, [".shipyard/runs/", ".shipyard/repo-profile.json"])

    # Create and check out feature branch BEFORE arming `.active` so protected branches stay untouched
    ensure_branch_checked_out(repo, feature_branch, base_ref=base_branch)

    rdir = run_dir_path(repo, run_id, cfg)
    rdir.mkdir(parents=True, exist_ok=True)
    onboard_needed = (not greenfield) and needs_onboard(repo)

    state: dict[str, Any] = {
        "run_id": run_id,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "repo_root": str(repo),
        "track": track,
        "greenfield": greenfield,
        "ui_applicable": ui_applicable,
        "goal": args.goal,
        "slug": slug,
        "clarifications": clarifications,
        "base_branch": base_branch,
        "feature_branch": feature_branch,
        "status": "initialized",
        "current_phase": "onboard" if onboard_needed else ("bugfix" if track == "bug" else "discovery"),
        "pending_gate": None,
        "gates": [],
        "artifacts": {},
        "build_progress": {
            "completed_waves": [],
            "tasks": {},
        },
        "metrics": {
            "phases": {},
            "total_tokens": 0,
            "total_seconds": 0.0,
        },
    }
    save_state(repo, run_id, state)

    # Arm run-scoped safety hook
    atomic_write_text(active_marker_path(repo, cfg), run_id + "\n")

    return {
        "run_id": run_id,
        "run_dir": str(rdir),
        "base_branch": base_branch,
        "feature_branch": feature_branch,
        "track": track,
        "greenfield": greenfield,
        "ui_applicable": ui_applicable,
        "needs_onboard": onboard_needed,
        "safety_hook_armed": True,
    }


def cmd_gate(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    state = load_state(repo, args.run_id)
    decision = args.decision.lower()
    if decision not in ("approve", "revise", "pause", "abort"):
        raise ValueError(f"Unsupported gate decision: {decision}")

    entry = {
        "gate": args.gate,
        "decision": decision,
        "feedback": args.feedback or "",
        "timestamp": utc_now_iso(),
    }
    state.setdefault("gates", []).append(entry)

    if decision == "approve":
        state["pending_gate"] = None
        state["status"] = "running"
    elif decision == "revise":
        state["status"] = "running"
    elif decision == "pause":
        state["status"] = "paused"
        active = active_marker_path(repo, cfg)
        if active.is_file():
            active.unlink()
    elif decision == "abort":
        state["status"] = "aborted"
        state["pending_gate"] = None
        active = active_marker_path(repo, cfg)
        if active.is_file():
            active.unlink()

    save_state(repo, args.run_id, state)
    return {"run_id": args.run_id, "gate": args.gate, "decision": decision, "status": state["status"]}


def cmd_arm(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    atomic_write_text(active_marker_path(repo, cfg), f"{args.run_id}\n")
    return {"armed": True, "run_id": args.run_id}


def cmd_disarm(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    marker = active_marker_path(repo, cfg)
    removed = False
    if marker.is_file():
        marker.unlink()
        removed = True
    return {"armed": False, "removed": removed}


def cmd_finish(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    state = load_state(repo, args.run_id)
    state["status"] = args.outcome
    state["pending_gate"] = None
    state["finished_at"] = utc_now_iso()
    save_state(repo, args.run_id, state)
    marker = active_marker_path(repo, cfg)
    if marker.is_file():
        marker.unlink()
    return {
        "run_id": args.run_id,
        "status": state["status"],
        "feature_branch": state.get("feature_branch"),
        "safety_hook_armed": False,
        "metrics": state.get("metrics"),
    }


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    rroot = runs_dir_path(repo, cfg)
    active = active_marker_path(repo, cfg)
    active_id = active.read_text(encoding="utf-8").strip() if active.is_file() else None
    runs: list[dict[str, Any]] = []
    if rroot.is_dir():
        for entry in sorted(rroot.iterdir(), reverse=True):
            sf = entry / "state.json"
            if sf.is_file():
                try:
                    st = json.loads(sf.read_text(encoding="utf-8"))
                    runs.append({
                        "run_id": st.get("run_id"),
                        "track": st.get("track"),
                        "goal": st.get("goal"),
                        "status": st.get("status"),
                        "current_phase": st.get("current_phase"),
                        "pending_gate": st.get("pending_gate"),
                        "feature_branch": st.get("feature_branch"),
                        "completed_waves": (st.get("build_progress") or {}).get("completed_waves", []),
                        "total_tokens": (st.get("metrics") or {}).get("total_tokens", 0),
                        "updated_at": st.get("updated_at"),
                    })
                except Exception:
                    continue
    return {
        "repo_root": str(repo),
        "active_run_id": active_id,
        "repo_profile_exists": repo_profile_path(repo, cfg).is_file(),
        "runs": runs,
    }


def cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo).resolve()
    cfg = load_config(repo)
    run_id = args.run_id
    if not run_id:
        st = cmd_status(args)
        candidates = [r for r in st["runs"] if r["status"] not in ("approved", "aborted")]
        if not candidates and st["runs"]:
            candidates = st["runs"]
        if not candidates:
            raise FileNotFoundError("No /shipyard runs found in this repository.")
        run_id = candidates[0]["run_id"]
    return load_state(repo, run_id)


def main() -> int:
    parser = argparse.ArgumentParser(description="/shipyard workflow coordinator helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--repo", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--repo", required=True)
    p_init.add_argument("--track", required=True)
    p_init.add_argument("--goal", required=True)
    p_init.add_argument("--ui", default="false")
    p_init.add_argument("--greenfield", default="false")
    p_init.add_argument("--clarifications-json", default="")
    p_init.add_argument("--force", action="store_true", help="Override an existing active run marker")

    p_gate = sub.add_parser("gate")
    p_gate.add_argument("--repo", required=True)
    p_gate.add_argument("--run-id", required=True)
    p_gate.add_argument("--gate", required=True)
    p_gate.add_argument("--decision", required=True)
    p_gate.add_argument("--feedback", default="")

    p_arm = sub.add_parser("arm")
    p_arm.add_argument("--repo", required=True)
    p_arm.add_argument("--run-id", required=True)

    p_disarm = sub.add_parser("disarm")
    p_disarm.add_argument("--repo", required=True)

    p_fin = sub.add_parser("finish")
    p_fin.add_argument("--repo", required=True)
    p_fin.add_argument("--run-id", required=True)
    p_fin.add_argument("--outcome", default="approved")

    p_stat = sub.add_parser("status")
    p_stat.add_argument("--repo", required=True)

    p_insp = sub.add_parser("inspect")
    p_insp.add_argument("--repo", required=True)
    p_insp.add_argument("--run-id", default="")

    parsed = parser.parse_args()
    handlers = {
        "preflight": cmd_preflight,
        "init": cmd_init,
        "gate": cmd_gate,
        "arm": cmd_arm,
        "disarm": cmd_disarm,
        "finish": cmd_finish,
        "status": cmd_status,
        "inspect": cmd_inspect,
    }
    try:
        result = handlers[parsed.cmd](parsed)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
