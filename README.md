# Pipeline — a domain-agnostic dev orchestration harness

Concrete scaffolding for the pipeline in [`DESIGN.md`](DESIGN.md).
**Claude plans + writes tests + reviews; a local model implements; a deterministic harness judges.**

This repo **is** the harness — nothing here is tied to any particular product or domain. Run it
directly at the repo root (backlog, config, runs all live here), or vendor it into a target repo.
See [Using it on a project](#using-it-on-a-project).

## Status of each file

| File | State | Design ref |
|---|---|---|
| `schemas.py` | ✅ implemented — Plan / Task / Gate / TaskResult / BacklogItem + helpers | §6, §14-16 |
| `config.yaml` | ✅ implemented — backend, envelope, gates, claude, plan budget, escalation, paths | §2, §9, §10, §11, §12 |
| `store.py` | ✅ implemented — backlog parse/dump, ready-items, run persistence | §14, §6 |
| `gates.py` | ✅ implemented — fail-fast subprocess gate runner + template render | §9 |
| `refdoc.py` | ✅ implemented — idempotent upsert of the living `PROJECT_REFERENCE.md` | §14 |
| `policy.py` | ✅ implemented — pure governance: plan-budget split + escalation-block decision | §11, §12 |
| `plan_review.py` | ✅ implemented — deterministic plan→HTML render (Mermaid DAG) + pinned lavish annotator wrapper | §5 |
| `worktree.py` | ✅ implemented — git-model dispatch plumbing: on-`main` guard + per-item worktree + staged-test materialization; wired into `pipe run` | §14 |
| `coder.py` | ✅ implemented (M1) — local/Claude coder loop: impl to pass the test, guarded retry, commit-on-green, provenance-stamped result | §8, §16 |
| `planner.py` | 🚧 stub (M2) — Claude: feature → tasks + failing tests | §5-§7 |
| `reviewer.py` | 🚧 stub (M2) — Claude: compliance-first review + fixes + PR | §10 |
| `orchestrator.py` | 🟡 partial — `plan_batch` scheduler + budget/escalation controls real; per-item `run_item` stubs at the LLM stages | §5, §11, §12, §14 |
| `cli.py` | ✅ implemented — command surface; LLM stages degrade to M0 guidance | §5 |

The implemented files carry the real contracts; the stubs raise `NotImplementedError` with the
exact post-conditions a real implementation must satisfy. Nothing here fakes a passing stage.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# point config.yaml -> backend.base_url / backend.model at your loaded local model
pytest -q            # run the harness's own test suite
```

## Using it on a project

Two ways to drive a target repo:

**A) Run in place.** Keep this repo as-is, and set the paths in `config.yaml` (or `$PIPELINE_CONFIG`)
to point at the target repo. Backlog/runs stay here; gate commands run against the target.

**B) Vendor it in.** Copy the harness into the target repo as `.pipeline/` and run it from there:

```bash
# from the root of the repo you want to drive:
cp -r <this-repo> .pipeline && rm -rf .pipeline/.git
PIPELINE_CONFIG=.pipeline/config.yaml python .pipeline/cli.py list
# and set paths.backlog_dir / runs_dir / worktrees_dir to .pipeline/backlog etc.
```

Config resolves in this order: explicit `--`arg → `$PIPELINE_CONFIG` → `./config.yaml` → `config.yaml`
next to the module. So a vendored copy Just Works if you export `PIPELINE_CONFIG` (or run from `.pipeline/`).

Either way, adapt `config.yaml` to the target:

- `plan.governing_docs` → your project's objectives / architecture / design-system docs
- `paths.docs_dir` / `paths.reference_doc` / `paths.adr_dir` → where specs & the living reference doc land
- `gates.pythonpath_roots`, `gates.*`, `git.prep_commands` → your repo's source roots, gate commands, and setup
- `review.checklist` → the review categories your domain needs (add whatever regulatory/privacy categories apply)

Nothing in the harness code references a specific product, domain, or industry — all of that is
configuration.

## Commands

Entry point: `python cli.py <command>` (add `alias pipe='python cli.py'` to taste).

| Command | Stage (design §5) | Status |
|---|---|---|
| `pipe list` | show backlog + status | ✅ works |
| `pipe new <TITLE> [...]` | create a backlog item (auto `ITEM-NNNN` id) | ✅ works |
| `pipe show <ID>` | one item + its plan/run state | ✅ works |
| `pipe rm <ID> [-y]` | delete a backlog item (confirm unless `-y`) | ✅ works |
| `pipe plan <ID>` | PLAN — Claude → tasks + failing tests | 🚧 M2 → prints M0 steps |
| `pipe re-plan <ID> [-m NOTE] [--run] [--fresh] [--autonomous]` | fork a missed item into `<root>-replan-NN` (original + PR preserved), seed it with the source context + a corrective note, run a **re-plan-aware interview** (shows the previous plan + figma + note; `--autonomous` skips it), then **incrementally** PLAN only the corrective delta on top of the previous attempt (`--fresh` = full rebuild). Stops at the review gate — where plan-review shows the prior plan + delta + prototype + figma (`--run` dispatches through, building on the previous attempt's unmerged branch when needed) | ✅ works |
| `pipe plan-review <ID> [--render-only\|--stop]` | optional §5 gate — render plan → HTML + open annotator (lavish); `--stop` tears the server down | ✅ works (needs `plan.json`) |
| `pipe run <ID> [--task TID]` | CODE — guards clean `main`, dispatches in a per-item worktree, gated per task, pushes the branch | ✅ works (needs `plan.json`; local tasks need the AI Computer) |
| `pipe gate <ID> --task <TID>` | GATE — deterministic verify (test→lint→type→eval) | ✅ works (reads `plan.json`) |
| `pipe review <ID>` | REVIEW + PR — Claude, compliance-first | 🚧 M2 → prints M0 steps |
| `pipe night [--graph] [--dry-run] [--yes]` | unattended batch dispatch of the approved backlog (§18). Default: deps must be `done` at start. `--graph`: walk the WHOLE dep graph in one run via a `night/<ts>` integration branch, ending in one draft PR into `main` | ✅ works (needs approved plans; AI Computer) |

The stubbed stages don't crash — they print exactly what to do by hand for M0.

### Typical M0 loop for one item

```bash
pipe list                      # find a `ready` item
pipe plan ITEM-001             # (today: prints steps; Claude produces plan.json + failing tests)
pipe run ITEM-001 --task T1    # (today: prints who codes T1; hand it to your model / Claude)
pipe gate ITEM-001 --task T1   # ✅ runs the real gates against the working tree
pipe review ITEM-001           # (today: prints the compliance-review + PR steps)
```

## M0 — do PLAN by hand first (recommended next step)

Before building `planner.py`/`coder.py`, validate the load-bearing assumption — **can Claude
break a feature into envelope-sized tasks with tests a local model can pass?**

1. Pick a `ready` item (see `backlog/ITEM-001.md`).
2. Ask Claude to PLAN it: produce the `Plan` (envelope-sized `Task`s) and write each task's
   **failing test**, flagging any task whose `est_output_tokens` exceeds the envelope.
3. Paste a task + its test into your local model; check the test goes green.
4. Run the gates by hand: `pytest <test_file> -q`, `ruff check`, `mypy`.

If tasks come out too big, fix the planning rules — that is the cheapest possible place to learn it.

## Then automate

- **M1:** `coder.py` retry loop against your backend (biggest value, smallest risk).
- **M2:** `planner.py` + `reviewer.py` + auto-PR.
- **M3:** eval-gate integration, resumable runs, escalation-to-Claude.
