#!/usr/bin/env python3
"""Run-scoped PreToolUse safety guard for the /shipyard Antigravity plugin.

Activates ONLY when a `.shipyard/runs/.active` marker exists in the target
repository/workspace. In normal non-shipyard Antigravity sessions, immediately
allows all commands with zero interference.

Contract (Antigravity PreToolUse protojson):
  stdin:  {"toolCall": {"name": "run_command", "args": {"CommandLine": "..."}}, "cwd": "...", "workspacePaths": [...]}
  stdout: {"decision": "allow"} OR {"decision": "deny", "reason": "..."}
  exit:   0
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Optional


DEFAULT_PROTECTED_BRANCHES = {"main", "master"}


def load_protected_branches(repo_root: Path) -> set[str]:
    """Load `git.protected_branches` from `.shipyard/config.{json,yaml,yml}` if present."""
    candidates = [
        repo_root / ".shipyard" / "config.json",
        repo_root / ".shipyard" / "config.yaml",
        repo_root / ".shipyard" / "config.yml",
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            text = candidate.read_text(encoding="utf-8")
            if candidate.suffix.lower() == ".json":
                data = json.loads(text)
                branches = ((data.get("git") or {}).get("protected_branches")) if isinstance(data, dict) else None
                if isinstance(branches, list) and branches:
                    return {str(b).strip() for b in branches if str(b).strip()}
            else:
                # Lightweight YAML extraction for `protected_branches` without importing common.py
                m = re.search(r"protected_branches\s*:\s*\[([^\]]*)\]", text)
                if m:
                    items = [p.strip().strip('"').strip("'") for p in m.group(1).split(",") if p.strip()]
                    if items:
                        return set(items)
                lines = text.splitlines()
                found_key = False
                key_indent = 0
                items: list[str] = []
                for raw in lines:
                    stripped = raw.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    indent = len(raw) - len(raw.lstrip(" "))
                    if re.match(r"protected_branches\s*:", stripped):
                        found_key = True
                        key_indent = indent
                        continue
                    if found_key:
                        if stripped.startswith("- "):
                            val = stripped[2:].strip().strip('"').strip("'")
                            if val:
                                items.append(val)
                        elif indent <= key_indent:
                            break
                if items:
                    return set(items)
        except Exception:
            continue
    return set(DEFAULT_PROTECTED_BRANCHES)


def find_repo_root(start: Path) -> Optional[Path]:
    """Walk upward from `start` to locate the enclosing git repository or .shipyard root."""
    try:
        cur = start.resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".shipyard" / "runs" / ".active").is_file():
            return candidate
        if (candidate / ".git").exists():
            # Also check git common dir in case we are inside a git worktree.
            common = resolve_git_common_root(candidate)
            if common and (common / ".shipyard" / "runs" / ".active").is_file():
                return common
            return candidate
    return None


def resolve_git_common_root(path: Path) -> Optional[Path]:
    """If `path` is a git worktree (`.git` is a file pointing into `.git/worktrees/...`),
    resolve the main repository root directory."""
    git_entry = path / ".git"
    if not git_entry.is_file():
        return None
    try:
        content = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    gitdir_str = content[len("gitdir:"):].strip()
    gitdir = Path(gitdir_str)
    if not gitdir.is_absolute():
        gitdir = (path / gitdir).resolve()
    # Look for commondir file inside worktree gitdir
    commondir_file = gitdir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8", errors="ignore").strip()
            common_git = (gitdir / rel).resolve()
            if common_git.name == ".git":
                return common_git.parent
        except OSError:
            pass
    # Fallback: walk up to a `.git` parent
    for parent in gitdir.parents:
        if parent.name == ".git":
            return parent.parent
    return None


def has_active_shipyard_run(cwd: str, workspace_paths: list[str]) -> Optional[Path]:
    """Return the active repo root if `.shipyard/runs/.active` is present."""
    candidates: list[Path] = []
    if cwd:
        candidates.append(Path(cwd))
    for ws in workspace_paths or []:
        if ws:
            candidates.append(Path(ws))

    seen: set[Path] = set()
    for path in candidates:
        root = find_repo_root(path)
        if root and root not in seen:
            seen.add(root)
            if (root / ".shipyard" / "runs" / ".active").is_file():
                return root
    return None


def current_git_branch(cwd: Path) -> Optional[str]:
    """Read HEAD branch name directly from `.git/HEAD` without spawning git."""
    try:
        cur = cwd.resolve()
    except OSError:
        return None
    for candidate in (cur, *cur.parents):
        git_entry = candidate / ".git"
        if git_entry.is_dir():
            head_file = git_entry / "HEAD"
            return _parse_head(head_file)
        if git_entry.is_file():
            try:
                content = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
                if content.startswith("gitdir:"):
                    gitdir = Path(content[len("gitdir:"):].strip())
                    if not gitdir.is_absolute():
                        gitdir = (candidate / gitdir).resolve()
                    return _parse_head(gitdir / "HEAD")
            except OSError:
                return None
    return None


def _parse_head(head_file: Path) -> Optional[str]:
    try:
        text = head_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    if text.startswith(prefix):
        return text[len(prefix):].strip()
    return None


def strip_quoted_strings(cmd: str) -> str:
    """Replace quoted literals with placeholders so commit messages or echo text
    don't trigger false positives when scanning for dangerous command invocations."""
    out: list[str] = []
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch in ("'", '"'):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                if cmd[i] == "\\" and quote == '"' and i + 1 < n:
                    i += 2
                    continue
                if cmd[i] == quote:
                    i += 1
                    break
                i += 1
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


# Split shell commands on control operators while inspecting each segment.
SEGMENT_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")


def extract_effective_cd(seg: str, default_cwd: Path) -> Path:
    """Resolve `cd <dir>` within a single command segment."""
    m = re.match(r"^\s*cd\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))", seg)
    if not m:
        return default_cwd
    target = m.group(1) or m.group(2) or m.group(3)
    if not target:
        return default_cwd
    p = Path(os.path.expanduser(target))
    if not p.is_absolute():
        p = default_cwd / p
    return p.resolve() if p.exists() else default_cwd


def _is_dangerous_rm_target(token: str, repo_root: Path) -> bool:
    """Return True if an `rm -rf` target token points to root, home, system dirs, or `.git`."""
    cleaned = token.strip().strip('"').strip("'")
    if not cleaned or cleaned.startswith("-"):
        return False
    # Exact root/home/system directory targets (not deep subpaths inside a workspace).
    normalized = cleaned.rstrip("/") or "/"
    exact_forbidden = {"/", "~", "$HOME", "${HOME}", "/home", "/mnt", "/etc", "/usr", "/var", "/opt", "/root"}
    if normalized in exact_forbidden:
        return True
    # Block deleting `.git` directly or any path ending in `/.git`
    if normalized == ".git" or normalized.endswith("/.git"):
        return True
    # Block deleting top-level system trees outside the active repo root
    system_prefixes = ("/etc/", "/usr/", "/var/", "/opt/", "/root/")
    if cleaned.startswith(system_prefixes):
        return True
    # If inside /mnt/ or /home/, allow targets strictly inside repo_root; block siblings/parents
    if cleaned.startswith(("/mnt/", "/home/")):
        try:
            target_path = Path(cleaned).resolve()
            root_resolved = repo_root.resolve()
            if target_path == root_resolved or target_path in root_resolved.parents:
                return True
            if root_resolved in target_path.parents:
                return False
        except OSError:
            return True
    return False


def check_command(raw_cmd: str, cwd: Path, repo_root: Path) -> Optional[str]:
    """Return a denial reason if `raw_cmd` violates shipyard run safety policies."""
    protected_branches = load_protected_branches(repo_root)
    protected_alt = "|".join(re.escape(b) for b in sorted(protected_branches))
    stripped = strip_quoted_strings(raw_cmd)
    segments = [s.strip() for s in SEGMENT_SPLIT_RE.split(stripped) if s.strip()]
    raw_segments = [s.strip() for s in SEGMENT_SPLIT_RE.split(raw_cmd) if s.strip()]
    effective_cwd = cwd

    for idx, seg in enumerate(segments):
        raw_seg = raw_segments[idx] if idx < len(raw_segments) else seg
        # Track `cd` transitions sequentially across segments
        new_cwd = extract_effective_cd(raw_seg, effective_cwd)
        if new_cwd != effective_cwd:
            effective_cwd = new_cwd

        # 1. Block git force pushes and direct pushes to protected branches
        if re.search(r"\bgit\b(?:\s+-\S+(?:\s+\S+)?)*\s+push\b", seg):
            if re.search(r"(?:^|\s)(?:-f|--force|--force-with-lease|--force-if-includes)(?:\s|$)", seg):
                return "Force-pushing (`git push --force` / `-f`) is prohibited during a /shipyard run."
            if re.search(rf"(?:^|\s|:)(?:{protected_alt})(?:\s|$)", seg):
                return f"Pushing directly to protected branch ({', '.join(sorted(protected_branches))}) is prohibited during a /shipyard run."

        # 2. Block direct commits/merges/rebases/resets when HEAD is on a protected branch
        #    (unless targeting an explicit `-C <worktree>` path in THIS segment)
        if re.search(r"\bgit\b(?:\s+-\S+(?:\s+\S+)?)*\s+(?:commit|merge|rebase|cherry-pick)\b", seg):
            branch_dir = _extract_git_c_dir(raw_seg, effective_cwd)
            branch = current_git_branch(branch_dir)
            if branch in protected_branches:
                return (
                    f"Direct git mutations (`commit`/`merge`/`rebase`) on protected branch "
                    f"`{branch}` are blocked during a /shipyard run. Use the feature or task worktree branch."
                )

        if re.search(r"\bgit\b(?:\s+-\S+(?:\s+\S+)?)*\s+reset\b.*--hard\b", seg):
            branch_dir = _extract_git_c_dir(raw_seg, effective_cwd)
            branch = current_git_branch(branch_dir)
            if branch in protected_branches:
                return f"Hard reset on protected branch `{branch}` is blocked during a /shipyard run."

        # 3. Block deleting protected branches or altering global git config
        if re.search(rf"\bgit\b.*\bbranch\b.*-[dD]\s+(?:{protected_alt})\b", seg):
            return f"Deleting protected branch ({', '.join(sorted(protected_branches))}) is prohibited."
        if re.search(r"\bgit\b.*\bconfig\b.*--global\b", seg):
            return "Modifying global git config is prohibited during a /shipyard run."

        # 4. Block live cloud / infrastructure / production mutations (DevOps is repo-artifacts only)
        cloud_patterns: list[tuple[str, str]] = [
            (r"\b(?:terraform|tofu)\b.*\b(?:apply|destroy|import|taint|untaint|force-unlock)\b",
             "Live Terraform/OpenTofu state mutations are blocked (DevOps scope is repo-level artifacts only)."),
            (r"\bpulumi\b.*\b(?:up|destroy|refresh|cancel)\b",
             "Live Pulumi stack mutations are blocked (DevOps scope is repo-level artifacts only)."),
            (r"\bkubectl\b.*\b(?:apply|delete|patch|replace|create|scale|rollout|drain|cordon|edit|set)\b",
             "Live Kubernetes cluster mutations via kubectl are blocked."),
            (r"\bhelm\b.*\b(?:install|upgrade|uninstall|delete|rollback)\b",
             "Live Helm release mutations are blocked."),
            (r"\baws\b.*\b(?:create-|delete-|put-|update-|modify-|terminate-|run-|start-|stop-|deploy|cloudformation\s+deploy|s3\s+(?:cp|mv|rm|sync|mb|rb))\b",
             "Mutating AWS CLI operations are blocked."),
            (r"\bgcloud\b.*\b(?:deploy|create|delete|update|apply|destroy|promote)\b",
             "Mutating Google Cloud CLI operations are blocked."),
            (r"\baz\b.*\b(?:create|delete|update|deployment\s+create|webapp\s+up|aks\s+create)\b",
             "Mutating Azure CLI operations are blocked."),
            (r"\b(?:vercel|netlify|fly|flyctl|railway|render|heroku|wrangler|firebase|supabase)\b.*\b(?:deploy|publish|up|destroy|delete|db\s+push|functions\s+deploy)\b",
             "Live hosting/cloud deployments are blocked during /shipyard runs."),
            (r"\bdocker\b.*\bpush\b",
             "Pushing Docker images to remote registries is blocked (local builds/tests are allowed)."),
            (r"\b(?:npm|pnpm|yarn|cargo)\b.*\bpublish\b|\btwine\b.*\bupload\b|\bdotnet\b.*\bnuget\s+push\b",
             "Publishing packages to external registries is blocked during /shipyard runs."),
        ]
        for pattern, reason in cloud_patterns:
            if re.search(pattern, seg):
                return reason

        # 5. Block catastrophic rm -rf targeting root, home, system dirs, repo root, or `.git`
        if re.search(r"\brm\b.*-[a-zA-Z]*r[a-zA-Z]*f|\brm\b.*-[a-zA-Z]*f[a-zA-Z]*r", seg):
            rm_match = re.search(r"\brm\b(.*)$", raw_seg)
            if rm_match:
                tokens = rm_match.group(1).split()
                for tok in tokens:
                    if tok in (".git",) or tok.endswith("/.git"):
                        return "Deleting the `.git` directory is prohibited."
                    if _is_dangerous_rm_target(tok, repo_root):
                        return "Destructive `rm -rf` targeting root, home, system paths, or repo root is blocked."

        # 6. Block credential/key exfiltration or mutation
        if re.search(r"(?:~|\$HOME|/home/[^/\s]+)/\.(?:ssh|aws|kube|gnupg|netrc)\b", raw_seg):
            return "Accessing user credential directories (`~/.ssh`, `~/.aws`, `~/.kube`, etc.) is blocked during /shipyard runs."

    return None


def _extract_git_c_dir(raw_cmd: str, fallback: Path) -> Path:
    m = re.search(r"\bgit\s+-C\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))", raw_cmd)
    if not m:
        return fallback
    target = m.group(1) or m.group(2) or m.group(3)
    if not target:
        return fallback
    p = Path(os.path.expanduser(target))
    if not p.is_absolute():
        p = fallback / p
    return p if p.exists() else fallback


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def main() -> int:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        emit({"decision": "allow"})
        return 0

    tool_call = data.get("toolCall") or {}
    tool_name = tool_call.get("name", "")
    if tool_name != "run_command":
        emit({"decision": "allow"})
        return 0

    cwd_str = data.get("cwd") or ""
    workspace_paths = data.get("workspacePaths") or []
    repo_root = has_active_shipyard_run(cwd_str, workspace_paths)
    if repo_root is None:
        emit({"decision": "allow"})
        return 0

    args = tool_call.get("args") or {}
    cmd_line = args.get("CommandLine") or ""
    if not cmd_line.strip():
        emit({"decision": "allow"})
        return 0

    cwd_path = Path(cwd_str) if cwd_str else repo_root
    reason = check_command(cmd_line, cwd_path, repo_root)
    if reason:
        emit({
            "decision": "deny",
            "reason": f"[/shipyard safety guard] {reason}",
        })
        return 0

    emit({"decision": "allow"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
