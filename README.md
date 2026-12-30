# Shipyard

An [Antigravity](https://antigravity.google) plugin and `/shipyard` skill that orchestrates an AI software company—**PM, UI/UX Designer, Architect, Developers, Code Reviewer, QA Engineer, and DevOps/Release Engineer** (plus a **Codebase Scout**)—using `run_workflow`, wave-based parallel git worktrees, adversarial verification, and CEO stage gates.

## Highlights

- **Tiered tracks & CEO gates** — Right-sized workflows for `epic` (3 gates), `feature` (2 gates), and `bug` (1 gate), with an interactive launcher menu on bare `/shipyard`.
- **Fresh-context adversarial verification** — Code Review and QA always run in brand-new agent contexts separate from the Developer who wrote the code.
- **Wave-based parallel git worktrees** — Independent tasks execute concurrently on ephemeral branches (`shipyard/<run-id>/<task-id>`) and merge back into `shipyard/<run-id>/feature` with automated conflict resolution.
- **Bounded rework & escalation** — Configurable fix cycles with automatic Architect intervention before escalating to you.
- **Resumable runs & soft budgets** — Run state persists atomically in `.shipyard/runs/<run-id>/state.json`, and every phase runs under configurable token, agent, and time budgets.
- **Run-scoped safety guard** — A `PreToolUse` hook (`safety_guard.py`) activates **only** when `.shipyard/runs/.active` is present, leaving non-shipyard sessions untouched.
- **Zero Python dependencies** — Built strictly on the Python 3 standard library (CI targets Python 3.12).

## Requirements

- Antigravity (`agy`) with plugin and `run_workflow` support
- Python 3 (standard library only; tested on 3.12)
- Git
- Bash (for `install.sh` and `scripts/pack.sh`)

## Installation

### From a GitHub Release archive

Download `shipyard-<version>.tar.gz` (and optionally `shipyard-<version>.tar.gz.sha256` to verify it) from the [Releases](https://github.com/teramni/shipyard/releases) page, then install:

```bash
tar -xzf shipyard-1.2.0.tar.gz
cd shipyard-1.2.0
./install.sh
```

Or install directly from the packed tarball without extracting it manually:

```bash
./install.sh --from /path/to/shipyard-1.2.0.tar.gz
```

### From source

```bash
git clone https://github.com/teramni/shipyard.git
cd shipyard
./install.sh
```

### Install options

By default, `install.sh` installs to `$HOME/.gemini/config` (or `$AGY_CONFIG_DIR` if set). You can override the target directory:

```bash
./install.sh --config-dir /path/to/config
```

`install.sh` validates all JSON manifests and syntax-checks Python files before copying, backs up any previous install to `plugins/.shipyard.bak.<timestamp>`, and symlinks `skills/shipyard` to `../plugins/shipyard/skills/shipyard`.

> Restart `agy` (or start a new session) after installing or upgrading.

## Usage

Invoke `/shipyard` inside an Antigravity session:

| Command | Behavior |
| :--- | :--- |
| `/shipyard` | Open an interactive launcher menu to pick a sub-mode or enter a goal. |
| `/shipyard <goal>` / `/shipyard start <goal>` | Auto-classify track (`epic`, `feature`, or `bug`) and UI applicability, run a quick ambiguity check if needed, and start. |
| `/shipyard epic <goal>` | Greenfield or large multi-module initiative (3 CEO gates). |
| `/shipyard feature <goal>` | Scoped feature or refactor in an existing repository (2 CEO gates). |
| `/shipyard bug <issue>` | Streamlined reproduce → fix → review/QA → release prep track (1 CEO gate). |
| `/shipyard onboard` | Scan or refresh `.shipyard/repo-profile.json` using the Codebase Scout. |
| `/shipyard status` | Show active and recent runs, pending gates, wave progress, and token usage. |
| `/shipyard resume [run-id]` | Resume a paused/active run from its saved phase, gate, or wave (shows a picker if multiple runs are resumable). |

## Tracks & Stage Gates

| Track | Best For | Flow |
| :--- | :--- | :--- |
| **`epic`** | Greenfield projects or large multi-module work | `[Scout*] → Discovery → [Gate 1] → Architecture → [Gate 2] → [Wave 0 Bootstrap**] → Wave Build → Verify & Release → [Gate 3]` |
| **`feature`** | Scoped features, enhancements, or refactors | `[Scout*] → Light Discovery + Architecture → [Gate 1] → Wave Build → Verify & Release → [Gate 2]` |
| **`bug`** | Bugfixes, regressions, or crashes | `[Scout*] → Repro + Fix + Review + QA + Release Prep → [Gate 1]` |

- `*` Codebase Scout (`phase_onboard.py`) runs automatically on brownfield repos if `.shipyard/repo-profile.json` is missing or older than 14 days.
- `**` Wave 0 Bootstrap (`phase_bootstrap.py`) runs automatically on greenfield repos after Gate 2.

At the final release gate, your changes live on `shipyard/<run-id>/feature` with a generated `PR_SUMMARY.md` — `shipyard` never pushes to or merges into `main`/`master` without explicit instruction.

## Roles

| Role | Default Model | Responsibility |
| :--- | :--- | :--- |
| **Codebase Scout** *(support)* | `flash` | Profiles brownfield repos into `.shipyard/repo-profile.json` (read-only). |
| **Product Manager** (`pm`) | `inherit` | Writes PRD / feature specs with numbered Acceptance Criteria (`AC-*`). |
| **UI/UX Designer** (`uiux`) | `pro` | Produces UX specs, wireframes, and post-build visual/a11y audits when UI applies. |
| **Software Architect** (`architect`) | `inherit` | Designs Tech Spec, ADRs, wave-based Task DAG, and handles rework escalation. |
| **Developer** (`developer_complex` / `developer_standard`) | `pro` / `flash` | Implements one task in its dedicated git worktree with unit tests. |
| **Code Reviewer** (`reviewer` / `reviewer_standard`) | `inherit` / `flash` | Fresh-context per-task and holistic final diff/security review (read-only). |
| **QA Engineer** (`qa`) | `pro` | Independent verification against every `AC-*` with real command evidence. |
| **DevOps / Release Engineer** (`devops`) | `flash` | Scaffolds CI/Docker/config artifacts and prepares `CHANGELOG.md` and `PR_SUMMARY.md` (repo-level artifacts only). |

## Configuration

Defaults live in [`src/skills/shipyard/config.default.json`](src/skills/shipyard/config.default.json). Override any subset per repository by creating `.shipyard/config.json` (or `.shipyard/config.yaml`):

- **`models`** — Model overrides per role (`scout`, `pm`, `uiux`, `architect`, `developer_complex`, `developer_standard`, `reviewer`, `reviewer_standard`, `qa`, `devops`, `conflict_resolver`, `retro`).
- **`rework`** — `max_task_fix_cycles` (`3`), `max_feature_fix_cycles` (`2`), `max_conflict_attempts` (`1`), `architect_escalation` (`true`).
- **`budgets`** — Per-phase soft limits (`max_tokens`, `max_agents`, `max_seconds`).
- **`artifacts`** — Paths for `specs_dir` (`docs/specs`), `adr_dir` (`docs/adr`), `runs_dir` (`.shipyard/runs`), `repo_profile_path`, and `gitignore_runs` (`true`, excludes runs/profile via `.git/info/exclude`).
- **`git`** — `branch_prefix` (`shipyard`), `protected_branches` (`["main", "master"]`), `worktree_mode` (`wave_parallel`), `github_auto_pr` (`false`), `github_sync_issues` (`false`).
- **`greenfield`** — Optional `preferred_stacks`.
- **`verification`** — `require_real_command_evidence` (`true`), `ui_visual_check` (`true`), and `commands_override` (`build`, `lint`, `typecheck`, `test`, `e2e`).

## Safety Guard

`src/hooks.json` registers a `PreToolUse` hook on `run_command` that runs `src/hooks/safety_guard.py`. When `.shipyard/runs/.active` is **not** present, every command is allowed immediately. While a run is active, it blocks:

- Force pushes and direct pushes, commits, merges, rebases, cherry-picks, hard resets, or branch deletions on protected branches (`git.protected_branches`, default `main`/`master`), plus `git config --global` changes
- Live cloud/infrastructure mutations (`terraform`/`tofu`, `pulumi`, `kubectl`, `helm`, mutating `aws`/`gcloud`/`az`, hosting deploys, `docker push`, and package publishes via `npm`/`pnpm`/`yarn`/`cargo`/`twine`/`dotnet`)
- Destructive `rm -rf` targeting root, home, system paths, the repo root, or `.git`
- Accessing user credential directories (`~/.ssh`, `~/.aws`, `~/.kube`, `~/.gnupg`, `~/.netrc`)

Pausing, aborting, or finishing a run removes `.shipyard/runs/.active` so normal terminal workflows are unaffected.

## Development

### Repository layout

```text
.
├── install.sh                 # Install/upgrade from src/, extracted bundle, or tarball
├── scripts/
│   └── pack.sh                # Validate and package into dist/shipyard-<version>.tar.gz
├── src/                       # Plugin source (version in src/plugin.json)
│   ├── plugin.json
│   ├── hooks.json
│   ├── hooks/
│   │   └── safety_guard.py    # Run-scoped PreToolUse safety guard
│   └── skills/
│       └── shipyard/
│           ├── SKILL.md
│           ├── config.default.json
│           ├── references/    # roles.md, tracks-and-gates.md, templates.md
│           └── scripts/       # common.py and phase_*.py run_workflow scripts
├── tests/                     # unittest suites (common, phase scripts, safety guard)
└── .github/workflows/         # CI and tag-based Release workflows
```

### Run tests

```bash
python3 -m unittest discover -s tests -v
```

### Pack a release archive

```bash
./scripts/pack.sh
# Or choose a custom output directory:
./scripts/pack.sh --output-dir /path/to/out
```

`scripts/pack.sh` checks required files, validates all JSON manifests, syntax-checks all Python files (allowing top-level `await` in `phase_*.py` without creating `__pycache__/` in `src/`), strips transient files (`__pycache__/`, `*.pyc`, `*.pyo`, `.DS_Store`, `*.bak*`), and outputs `dist/shipyard-<version>.tar.gz`.

## Versioning & Releases

`"version"` in [`src/plugin.json`](src/plugin.json) is the single source of truth read by `scripts/pack.sh`, `install.sh`, and `.github/workflows/release.yml`.

To cut a release, bump `"version"` in `src/plugin.json` and push a matching `v<version>` tag (for example `v1.2.0`). GitHub Actions verifies the tag matches `src/plugin.json`, builds `shipyard-<version>.tar.gz` and its `.sha256` checksum, and publishes them to the GitHub Release.

## License

MIT — see [LICENSE](LICENSE).
