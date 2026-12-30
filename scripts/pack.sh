#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_DIR="$REPO_ROOT/src"
OUT_DIR="$REPO_ROOT/dist"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --output-dir)
      if [[ $# -lt 2 ]]; then
        echo "Error: --output-dir requires a path" >&2
        exit 1
      fi
      OUT_DIR="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: ./scripts/pack.sh [--output-dir PATH]"
      echo "Validates src/ and builds dist/shipyard-<version>.tar.gz."
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if [[ ! -f "$SRC_DIR/plugin.json" ]]; then
  echo "Error: could not find $SRC_DIR/plugin.json" >&2
  exit 1
fi

if [[ ! -f "$REPO_ROOT/install.sh" ]]; then
  echo "Error: could not find $REPO_ROOT/install.sh" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# Validate JSON manifests and syntax-check Python files without leaving __pycache__ in src/.
python3 - "$SRC_DIR" <<'PY'
import ast
import json
import os
import sys

src_dir = sys.argv[1]

required = [
    "plugin.json",
    "hooks.json",
    os.path.join("skills", "shipyard", "SKILL.md"),
    os.path.join("skills", "shipyard", "config.default.json"),
]
for rel in required:
    full = os.path.join(src_dir, rel)
    if not os.path.isfile(full):
        raise SystemExit(f"Error: missing required file: {rel}")

json_count = 0
py_count = 0
for root, dirs, files in os.walk(src_dir):
    dirs[:] = [d for d in dirs if d != "__pycache__"]
    for name in sorted(files):
        full = os.path.join(root, name)
        if name.endswith(".json"):
            with open(full, "r", encoding="utf-8") as fh:
                json.load(fh)
            json_count += 1
        elif name.endswith(".py"):
            with open(full, "r", encoding="utf-8") as fh:
                source = fh.read()
            # Antigravity run_workflow scripts (phase_*.py) allow top-level await.
            flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT if name.startswith("phase_") else 0
            compile(source, full, "exec", flags=flags)
            py_count += 1

print(f"Validated {json_count} JSON file(s) and {py_count} Python file(s).")
PY

NAME="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["name"])' "$SRC_DIR/plugin.json")"
VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$SRC_DIR/plugin.json")"

BUNDLE_NAME="${NAME}-${VERSION}"
STAGE_ROOT="$TMP_DIR/$BUNDLE_NAME"
mkdir -p "$STAGE_ROOT/$NAME" "$OUT_DIR"

# Copy clean plugin files (excluding __pycache__, *.pyc, .DS_Store, *.bak*).
python3 - "$SRC_DIR" "$STAGE_ROOT/$NAME" <<'PY'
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

cp -a "$REPO_ROOT/install.sh" "$STAGE_ROOT/install.sh"
chmod +x "$STAGE_ROOT/install.sh"

ARCHIVE_PATH="$(cd "$OUT_DIR" && pwd)/${BUNDLE_NAME}.tar.gz"
tar -czf "$ARCHIVE_PATH" -C "$TMP_DIR" "$BUNDLE_NAME"

echo "Packed: $ARCHIVE_PATH"
