# shipyard

Source repository for the **shipyard** Antigravity plugin and `/shipyard` skill.

## Directory Layout

```text
.
├── .gitignore
├── README.md
├── install.sh                 # Install from src/, extracted bundle, or tarball
├── scripts/
│   └── pack.sh                # Validate and package into dist/shipyard-<version>.tar.gz
└── src/                       # Plugin source (version in src/plugin.json)
    ├── plugin.json
    ├── hooks.json
    ├── hooks/
    │   └── safety_guard.py
    └── skills/
        └── shipyard/
            ├── SKILL.md
            ├── config.default.json
            ├── references/
            └── scripts/
```

## Pack a Release Archive

Build a self-contained tarball (`dist/shipyard-<version>.tar.gz`):

```bash
./scripts/pack.sh
```

Or specify a custom output directory:

```bash
./scripts/pack.sh --output-dir /path/to/out
```

`pack.sh` checks required files, validates all JSON files, syntax-checks all Python files (without polluting `src/` with `__pycache__/`), strips junk files (`__pycache__/`, `*.pyc`, `.DS_Store`, `*.bak*`), and creates a tarball with:

```text
shipyard-<version>/
├── install.sh
└── shipyard/
    └── ...
```

## Install

Install directly from source (defaults to `$HOME/.gemini/config`):

```bash
./install.sh
```

Install into a custom config directory:

```bash
./install.sh --config-dir /path/to/config
```

Install directly from a packed archive:

```bash
./install.sh --from dist/shipyard-1.1.0.tar.gz
```

Or extract a packed archive and run its bundled installer:

```bash
tar -xzf dist/shipyard-1.1.0.tar.gz
cd shipyard-1.1.0
./install.sh
```

Restart `agy` (or start a new session) after installing or upgrading.

## Versioning & Releases

Update `"version"` in `src/plugin.json` — `scripts/pack.sh`, `install.sh`, and the release workflow all read it as the single source of truth.

To cut a release, push a matching `v<version>` tag (for example `v1.1.0`). GitHub Actions will build `shipyard-<version>.tar.gz` and its `.sha256` checksum and attach them to the GitHub Release.

## Source Repository

```bash
git clone git@github.com:teramni/shipyard.git
cd shipyard
./install.sh
```

## License

MIT — see [LICENSE](LICENSE).
