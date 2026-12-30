#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${AGY_CONFIG_DIR:-$HOME/.gemini/config}"
FROM_ARCHIVE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config-dir)
      if [[ $# -lt 2 ]]; then
        echo "Error: --config-dir requires a path" >&2
        exit 1
      fi
      CONFIG_DIR="$2"
      shift 2
      ;;
    --from)
      if [[ $# -lt 2 ]]; then
        echo "Error: --from requires a tarball path" >&2
        exit 1
      fi
      FROM_ARCHIVE="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./install.sh [--config-dir PATH] [--from TARBALL]"
      echo "Installs or upgrades the shipyard plugin (default: \$HOME/.gemini/config)."
      echo "Without --from, installs from ./src (repo) or ./shipyard (extracted bundle)."
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

SRC_DIR=""
if [[ -n "$FROM_ARCHIVE" ]]; then
  if [[ ! -f "$FROM_ARCHIVE" ]]; then
    echo "Error: archive not found: $FROM_ARCHIVE" >&2
    exit 1
  fi
  EXTRACT_DIR="$TMP_DIR/extract"
  mkdir -p "$EXTRACT_DIR"
  tar -xzf "$FROM_ARCHIVE" -C "$EXTRACT_DIR"

  if [[ -f "$EXTRACT_DIR/shipyard/plugin.json" ]]; then
    SRC_DIR="$EXTRACT_DIR/shipyard"
  elif [[ -f "$EXTRACT_DIR/plugin.json" ]]; then
    SRC_DIR="$EXTRACT_DIR"
  else
    FOUND_PLUGIN="$(find "$EXTRACT_DIR" -maxdepth 3 -type f -name plugin.json | head -n 1 || true)"
    if [[ -n "$FOUND_PLUGIN" ]]; then
      SRC_DIR="$(dirname "$FOUND_PLUGIN")"
    fi
  fi
elif [[ -f "$SCRIPT_DIR/src/plugin.json" ]]; then
  SRC_DIR="$SCRIPT_DIR/src"
elif [[ -f "$SCRIPT_DIR/shipyard/plugin.json" ]]; then
  SRC_DIR="$SCRIPT_DIR/shipyard"
fi

if [[ -z "$SRC_DIR" || ! -f "$SRC_DIR/plugin.json" ]]; then
  echo "Error: could not locate plugin.json in source directory or archive" >&2
  exit 1
fi

# Validate JSON manifests and syntax-check Python files before modifying the target install.
python3 - "$SRC_DIR" <<'PY'
import ast
import json
import os
import sys

src_dir = sys.argv[1]

for root, dirs, files in os.walk(src_dir):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for name in sorted(files):
        full = os.path.join(root, name)
        if name.endswith(".json"):
            with open(full, "r", encoding="utf-8") as fh:
                json.load(fh)
        elif name.endswith(".py"):
            with open(full, "r", encoding="utf-8") as fh:
                source = fh.read()
            # Antigravity run_workflow scripts (phase_*.py) allow top-level await.
            flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT if name.startswith("phase_") else 0
            compile(source, full, "exec", flags=flags)
PY

PLUGINS_DIR="$CONFIG_DIR/plugins"
SKILLS_DIR="$CONFIG_DIR/skills"
DEST_DIR="$PLUGINS_DIR/shipyard"
SKILL_LINK="$SKILLS_DIR/shipyard"
BACKUP_DIR=""

mkdir -p "$PLUGINS_DIR" "$SKILLS_DIR"

if [[ -d "$DEST_DIR" ]]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  BACKUP_DIR="$PLUGINS_DIR/.shipyard.bak.$STAMP"
  cp -a "$DEST_DIR" "$BACKUP_DIR"
  rm -rf "$DEST_DIR"
fi

# Copy clean plugin files (excluding __pycache__, *.pyc, .DS_Store, *.bak*).
python3 - "$SRC_DIR" "$DEST_DIR" <<'PY'
import fnmatch
import os
import shutil
import sys

src_dir, dest_dir = sys.argv[1], sys.argv[2]
exclude_dirs = {"__pycache__"}
exclude_files = ("*.pyc", "*.pyo", ".DS_Store", "*.bak*")

for root, dirs, files in os.walk(src_dir):
    dirs[:] = [d for d in sorted(dirs) if d not in exclude_dirs]
    rel_root = os.path.relpath(root, src_dir)
    target_root = dest_dir if rel_root == "." else os.path.join(dest_dir, rel_root)
    os.makedirs(target_root, exist_ok=True)
    for name in sorted(files):
        if any(fnmatch.fnmatch(name, pat) for pat in exclude_files):
            continue
        shutil.copy2(os.path.join(root, name), os.path.join(target_root, name))
PY

rm -rf "$SKILL_LINK"
ln -s "../plugins/shipyard/skills/shipyard" "$SKILL_LINK"

VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$DEST_DIR/plugin.json")"
echo "Installed shipyard v${VERSION} to: $DEST_DIR"
echo "Linked slash command skill: $SKILL_LINK -> ../plugins/shipyard/skills/shipyard"
if [[ -n "$BACKUP_DIR" ]]; then
  echo "Previous version backed up at: $BACKUP_DIR"
fi
echo "Restart agy (or start a new session) to pick up the update."
