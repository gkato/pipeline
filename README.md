# Pipeline

**A local-first dev orchestration harness.** Claude plans the work and writes the tests, a
**local model** writes the implementation, and a **deterministic gate** (your test/lint/type suite)
is the source of truth for "is it correct." The expensive cloud model is used only where judgment
matters — planning and review — while the bulk coding runs on a model on your own machine.

```
backlog item ──▶ PLAN ──▶ [plan-review] ──▶ CODE ──▶ GATE ──▶ REVIEW ──▶ draft PR
                (Claude)      (human)       (local)  (tests)  (Claude)   (human merges)
                 writes                      writes   judge    fixes +
                 tasks+tests                 code             sign-off
```

- **Domain-agnostic** — nothing here is tied to a product, language, or industry. What to build,
  which docs to align to, and which gates to run are all configuration.
- **Envelope-driven** — the planner breaks a feature into tasks small enough for a local model to
  complete in one shot (a bounded output budget), so cheap hardware can carry the load.
- **Human-in-the-loop by design** — a human approves each plan before code is written, and every PR
  opens as a **draft**. The harness never merges.
- **Backend-agnostic** — the coder talks to any OpenAI-compatible `/v1` endpoint (LM Studio, vLLM,
  llama.cpp, Ollama, TGI, …).

See [`DESIGN.md`](DESIGN.md) for the full rationale and architecture.

---

## Requirements

| Tool | Needed for | Notes |
|---|---|---|
| **Python 3.11+** | everything | the harness itself |
| **git** | CODE / REVIEW | dispatch runs in per-item git worktrees |
| A **local OpenAI-compatible LLM server** | CODE | LM Studio, vLLM, llama.cpp, Ollama, TGI — anything exposing `/v1` |
| **Claude CLI** (`claude`) *or* an Anthropic API key | PLAN, REVIEW | `claude` on your `PATH` and authenticated, or set `claude.mode: sdk` + `ANTHROPIC_API_KEY` |
| **GitHub CLI** (`gh`), authenticated | REVIEW | opens the draft PR |
| **Node + pnpm** | *optional* | only if your target project has frontend (JS/TS) gates |
| **npx** + **Figma MCP** | *optional* | only for the visual `plan-review` annotator / design-frame comparison |

You don't need all of these to start — `list` / `new` / `show` / `gate` work with nothing but
Python. Add the local backend when you want CODE, and the Claude CLI when you want PLAN/REVIEW.

---

## Installation

```bash
git clone <your-fork-url> pipeline
cd pipeline

python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

pytest -q                            # sanity-check the install (runs the harness's own tests)
```

Add a shell alias so the commands read like the docs:

```bash
alias pipe='python cli.py'
```

Everything below assumes that alias; without it, use `python cli.py <command>`.

---

## Configuration

All behavior lives in [`config.yaml`](config.yaml). The few things you'll set first:

### 1. Point the coder at your local model

```yaml
backend:
  base_url: "http://localhost:8000/v1"   # your LM Studio / vLLM / Ollama / … endpoint
  model: "your-loaded-model-id"
  api_key: "sk-local"                    # local servers ignore this; keep it non-empty
  temperature: 0.1
```

### 2. Choose how Claude runs (PLAN / REVIEW)

```yaml
claude:
  mode: "cli"                            # uses the `claude` binary on your PATH
  model: "claude-opus-4-8"
  # mode: "sdk"  ->  uses the anthropic SDK + $ANTHROPIC_API_KEY (uncomment anthropic in requirements.txt)
```

### 3. Point plans at *your* project's docs

The planner reads these into context and every task must cite which objective / architecture
section it serves — this is what keeps the backlog goals-driven. Replace the placeholders in
[`docs/architecture/`](docs/architecture) with your real docs, or repoint these keys:

```yaml
plan:
  governing_docs:
    - "docs/architecture/OBJECTIVES.md"
    - "docs/architecture/ARCHITECTURE.md"
    - "docs/architecture/DESIGN-SYSTEM.md"

review:
  checklist: ["alignment", "pii", "audit", "security", "correctness", "code_quality"]
  # add whatever privacy / regulatory categories your domain needs
```

### 4. Gates — the deterministic judge

The defaults are a Python stack (`pytest` / `ruff` / `mypy`). Change them to match your project:

```yaml
gates:
  test: "pytest {test_file} -q"
  lint: "ruff check {files}"
  type: "mypy {files}"
  pythonpath_roots: ["src"]              # source roots prepended to PYTHONPATH when gating
```

### Secrets (optional)

Copy [`.env.example`](.env.example) to `.env` (gitignored) for any local-only secrets. It's loaded
at startup; already-set environment variables win.

---

## Quick start

```bash
# 1. Create a backlog item (or edit backlog/ITEM-0001-ExampleFeature.md, the included template)
pipe new "Add a /health endpoint"

# 2. PLAN it — Claude interviews you, then produces envelope-sized tasks + a failing test each
pipe plan ITEM-0002-AddAHealthEndpoint

# 3. (optional) Review the plan visually before any code is written
pipe plan-review ITEM-0002-AddAHealthEndpoint
pipe plan-review ITEM-0002-AddAHealthEndpoint --approve      # makes it eligible for `pipe night`

# 4. CODE — the local model implements each task in a worktree, gated as it goes
pipe run ITEM-0002-AddAHealthEndpoint

# 5. REVIEW — Claude reviews the whole branch diff, applies fixes, opens a DRAFT PR
pipe review ITEM-0002-AddAHealthEndpoint
```

Or, once a set of items is planned and approved, let the whole queue run unattended:

```bash
pipe night --graph --yes      # walks the dependency graph → one draft PR into main
```

`pipe night` refuses to start unless `main` is clean, the local backend is reachable, and (if
chaining review) the Claude CLI is available — it fails fast, never mid-run.

---

## Commands

Entry point: `python cli.py <command>` (or `pipe <command>` with the alias).

| Command | What it does |
|---|---|
| `pipe list` | list backlog items + status |
| `pipe status` | what the harness is doing right now (live run state) |
| `pipe new <TITLE>` | create a backlog item (auto-assigns the next `ITEM-NNNN` id) |
| `pipe show <ID>` | one item + its plan/run state |
| `pipe rm <ID> [-y]` | delete a backlog item |
| `pipe plan <ID> [--autonomous]` | **PLAN** — interview + Claude generates tasks & failing tests (`--autonomous` skips the interview) |
| `pipe re-plan <ID> [-m NOTE] [--run] [--fresh]` | fork a missed item and re-plan only the corrective delta on top of the previous attempt |
| `pipe plan-review <ID> [--approve\|--stop]` | render the plan to HTML (task-DAG + optional UI prototype) and open it for feedback; `--approve` marks it night-eligible |
| `pipe run <ID> [--task TID]` | **CODE** — dispatch in a per-item worktree, gated per task, pushes the branch |
| `pipe gate <ID> --task <TID>` | **GATE** — run the deterministic verify (test → lint → type → eval) |
| `pipe review <ID>` | **REVIEW + PR** — Claude reviews the branch diff, applies fixes, opens a draft PR |
| `pipe night [--graph] [--dry-run] [--yes]` | unattended batch dispatch of the approved, planned backlog |
| `pipe check-tests [ID]` | scan staged failing tests for structural defects before dispatch |

Run `pipe <command> -h` for the full flag list of any command.

---

## Project layout

```
config.yaml            # all configuration (backend, gates, claude, paths, budgets, checklist)
cli.py                 # command surface  ── this is what `pipe` runs
planner.py             # PLAN   : Claude — feature → tasks + failing tests
coder.py               # CODE   : local model (or Claude fallback) → implementation that passes the test
gates.py               # GATE   : deterministic test/lint/type/eval runner
reviewer.py            # REVIEW : Claude — branch-diff review, fixes, draft PR
plan_review.py         # optional visual plan-review gate (HTML + annotator)
worktree.py            # git-model plumbing (per-item worktrees, clean-main guard)
schemas.py             # data contracts (Plan / Task / Gate / TaskResult / BacklogItem)
store.py               # backlog + run persistence
policy.py  refdoc.py   # budget/escalation governance; the living reference doc
backlog/               # one Markdown file per work item (YAML frontmatter + description)
docs/architecture/     # the governing docs your plans align to (placeholders — replace these)
runs/                  # per-run state & artifacts (generated; gitignored)
tests/                 # the harness's own test suite
```

---

## Using it inside another repo

The harness can drive a target repo two ways:

**A) Run in place.** Keep this as its own checkout and set the `paths` in `config.yaml` (or
`$PIPELINE_CONFIG`) to point at the target repo. Backlog and run state stay here; gates and git
operations run against the target.

**B) Vendor it in.** Copy the harness into the target repo (e.g. as `.pipeline/`) and run it there:

```bash
cp -r pipeline .pipeline && rm -rf .pipeline/.git
PIPELINE_CONFIG=.pipeline/config.yaml python .pipeline/cli.py list
# then set paths.backlog_dir / runs_dir / worktrees_dir under .pipeline/ in config.yaml
```

Config is resolved in this order: explicit arg → `$PIPELINE_CONFIG` → `./config.yaml` → a
`config.yaml` next to the module. A vendored copy works as soon as `PIPELINE_CONFIG` is exported.

---

## Development

```bash
pytest -q            # full test suite
ruff check .         # lint
```

Contributions welcome — please keep the deterministic contracts intact and add a test for any new
stage behavior. The test suite runs entirely offline (Claude, the local backend, `gh`, and git
remotes are all faked), so `pytest` needs no credentials.

---

## License

Add a `LICENSE` file for your chosen license before publishing (MIT and Apache-2.0 are common
choices for tooling like this), and reference it here.
