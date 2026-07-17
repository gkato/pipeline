# Dev Orchestration Pipeline — Design

*A hybrid planning/coding/review pipeline: **Claude plans + writes tests + reviews** (the brain, cloud), a **local coder model** writes the implementation (the hands, on-machine), and a **deterministic harness** is the source of truth for "is it correct."*

> This is **development tooling**, not a product feature. It describes how we turn a backlog item into a reviewed PR. It is deliberately built around a strict set of invariants — eval-gated changes, an audit trail, no sensitive data sent to external LLMs, hard cost caps — because the tool that builds a codebase should respect the same rules it helps enforce. Point the `plan.governing_docs` in `config.yaml` at your own project's objectives/architecture/design-system docs to make it domain-aware.

---

## 1. Goals & non-goals

**Goals**
- Take one **feature / backlog item** → a reviewed PR with minimal hands-on time.
- Spend expensive Claude tokens **only at the boundaries** (plan + tests, review, escalation), not per-task.
- Keep the bulk-coding loop **free and local**, on whatever model/backend the user runs.
- Make correctness a **deterministic gate** (Claude-authored tests + lint/types/evals), never a judgment call by the local model.

**Non-goals**
- Letting the local model run an open-ended autonomous tool loop. Small/mid local models are not reliable agents; they are reliable *single-shot code generators* for tight tasks. The pipeline is built around that.
- Replacing human sign-off. A human gate stays before merge (mirrors the platform's HITL invariant).
- Sending any sensitive or personal data to an external model. Code and synthetic fixtures only.

---

## 2. The local coder is backend-agnostic

The pipeline targets **any local model behind any inference backend**, as long as it exposes an **OpenAI-compatible `/v1` endpoint**. That covers the realistic spread:

| Backend | Example models | Endpoint |
|---|---|---|
| LM Studio | Gemma 3 12B, Qwen2.5-Coder 14B | `http://localhost:1234/v1` |
| vLLM | Qwen3 27B, Llama 3.x 70B | `http://localhost:8000/v1` |
| llama.cpp (`llama-server`) | any GGUF | `http://localhost:8080/v1` |
| Ollama | any pulled model | `http://localhost:11434/v1` |
| TGI | any HF model | `http://localhost:8080/v1` |

The orchestrator only needs **base URL + model name** in config — swap models/backends freely without touching pipeline logic.

### Capability envelope (the planner's hard constraints)

Every task the planner emits **must fit a model anywhere in this range**, because we don't assume which one is loaded:

- **Model size:** 3B – 31B
- **Context window:** 64k – 128k tokens
- **Max output:** 4k – 8k tokens

The binding limit is **output**: 4k–8k tokens ≈ **~300–600 lines of code per task**. A task whose target file can't be *fully rewritten* inside ~4k output tokens (with room left for reasoning) is **too big and must be split during planning**. Context budget (64k–128k) bounds how much surrounding code we inject as read-only context — generous, but not "the whole repo."

---

## 3. The core insight (why this shape)

A small/mid local model **fails** at: holding a large repo in context, multi-step plan/execute/debug loops, and emitting clean unified diffs. It **succeeds** at: writing one small file to satisfy a test that already exists, when handed the exact context.

So every design decision flows from one rule:

> **Claude breaks the feature into tasks small enough for a 3B–31B model to one-shot, writes the failing test for each, and the harness — not the local model — decides whether each one passed.**

This is also why Claude only acts at the boundaries: if tasks are right-sized and tests are pre-written, the middle is mechanical.

---

## 4. Roles

| Actor | Runs where | Cost | Responsibility |
|---|---|---|---|
| **Claude (planner + test author)** | Cloud (`claude -p` or Anthropic SDK) | $$ | Feature/backlog item → ordered, right-sized task specs **+ the failing test for each** |
| **Local coder model** | Local, any OpenAI-compatible backend | free | One task + its test → implementation that makes the test pass |
| **Deterministic harness** | Local | free | Apply change, run test/lint/type/eval gates, retry-with-feedback |
| **Claude (reviewer)** | Cloud | $$ | Review cumulative branch diff for **privacy / security / audit** + correctness; write fixes; open PR |
| **Human** | — | — | Final gate before merge |

---

## 5. Pipeline (state machine)

```
              ┌─────────────────────────┐
  feature/    │ 1. PLAN + WRITE TESTS    │  Claude: feature → Plan{tasks[]},
  backlog  →  │    (Claude)              │  each task ships a FAILING test
              └────────────┬─────────────┘
                           │  (human approves plan — optional gate)
                           ▼
                    ┌─────────────┐
                    │ 2. DISPATCH │  orchestrator: pop next ready task
                    └──────┬──────┘
                           ▼
              ┌─────────────────────────┐
              │ 3. CODE (local model)   │◄────────────┐
              │   write impl to pass    │             │ retry w/ gate output
              │   the pre-written test  │             │ (max N attempts)
              └────────────┬────────────┘             │
                           ▼                          │
              ┌─────────────────────────┐             │
              │ 4. GATE (harness)       │── fail ─────┘
              │  test → lint → type     │
              │  → eval                 │── fail N times ─► ESCALATE (Claude/human)
              └────────────┬────────────┘
                           │ pass → commit task on feature branch
                           ▼
                 more tasks? ── yes ──► DISPATCH
                           │ no
                           ▼
              ┌─────────────────────────┐
              │ 5. REVIEW (Claude)      │  privacy/security/audit + correctness;
              │                         │  apply fixes as new commits
              └────────────┬────────────┘
                           ▼
                    ┌─────────────┐
                    │ 6. PR       │  open PR; human is final reviewer
                    └─────────────┘
```

Each task is **one commit** on a feature branch, so review and `git bisect` stay clean, and Claude's review fixes land as commits on top.

---

## 6. Data model

The contract between stages. Persisted as JSON on disk (`.pipeline/runs/run-<id>/`) so a run is resumable and auditable — a small echo of the platform's event/audit substrate.

```jsonc
// Plan — Claude's output from stage 1 (covers the WHOLE feature)
{
  "backlog_ref": "JIRA-1234",
  "summary": "Add de-ID pre-check to the document intake connector",
  "branch": "feat/intake-deid-precheck",
  "tasks": [ /* Task[] — topologically ordered, each within the capability envelope */ ]
}

// Task — the unit the local model codes. MUST be self-contained AND fit the envelope.
{
  "id": "T1",
  "title": "Add DeIDResult dataclass",
  "depends_on": [],
  "target_files": ["src/intake/deid.py"],     // ideally ONE file, rewriteable in <~4k output tokens
  "context_files": ["src/intake/types.py"],    // read-only, injected (kept well under 64k ctx)
  "test_file": "tests/intake/test_deid.py",     // ← AUTHORED BY CLAUDE, committed before coding
  "instruction": "Implement so tests/intake/test_deid.py passes. Define a frozen dataclass ...",
  "gate": {
    "test": "pytest tests/intake/test_deid.py -q",   // the pre-written test = the objective target
    "lint": "ruff check src/intake/deid.py",
    "type": "mypy src/intake/deid.py",
    "eval": null                                       // set when the task touches an agent/skill
  },
  "max_attempts": 3,
  "est_output_tokens": 1200                             // planner's self-check vs the 4k–8k cap
}

// TaskResult — harness output per task
{
  "task_id": "T1",
  "status": "passed | escalated | failed",
  "attempts": 2,
  "commit": "a1b2c3d",
  "gate_log": "…last gate output…"
}
```

---

## 7. Test-first is mandatory (the contract)

This is no longer optional — it is the backbone:

1. During **PLAN**, Claude writes a **failing test** for every task. The content is *staged* on `main` under `runs/<id>/tests/…` and materialized into `test_file` on the PR branch at dispatch (see §14 "Git model"), so `main` never goes red. Claude is good at tests; this is where its judgment is spent.
2. The local model in **CODE** is told exactly one thing: *make `test_file` pass without editing it.*
3. The **GATE** runs that same test. The target is objective and pre-agreed — the local model can't "decide" it's done.

The harness **forbids the local model from modifying `test_file`** (reject + retry if it tries). This is what lets a 3B–31B model succeed reliably: it's solving a closed problem, not interpreting intent.

---

## 8. The local coder loop (stage 3 — the critical part)

The orchestrator talks to the configured backend via the `openai` SDK (`base_url` + `model` from config).

**Output format:** ask for the **full contents of each target file**, not a diff — whole-file rewrite is the most reliable format across small/mid models, and it's why the envelope caps task size at ~300–600 LOC. The orchestrator validates the model only touched declared `target_files` (and never `test_file`).

```
for attempt in 1..max_attempts:
    prompt = build_prompt(task, current_target_contents, context_files,
                          test_file_contents, last_gate_error)
    response = local_model.complete(prompt)        # OpenAI-compatible /v1/chat/completions
    files = parse_files(response)
    if files touch test_file or anything outside target_files: reject, retry
    if any file exceeds output budget / was truncated: reject, retry (task likely too big)
    write files to working tree
    gate = run_gates(task.gate)                    # ordered: test → lint → type → eval
    if gate.ok:
        git commit -m "T{id}: {title}"
        return PASSED
    last_gate_error = gate.first_failure_output    # fed back verbatim next attempt
return ESCALATE
```

Key properties:
- **Deterministic gate is the judge**; the local model never self-grades.
- **Error feedback is verbatim** — pasting the exact failing test/lint output back is the single biggest quality lever for smaller models.
- **Bounded** by `max_attempts` (default 3), then escalate.
- **Sandboxed** — only the fixed `gate` commands run; the model never invents shell.
- **Truncation = re-plan signal** — a target that won't fit the output budget proves the task was sized wrong.

### Executor selection — local vs Claude (per task)

Each task carries an `executor`: **`local`** (default) or **`claude`**. This makes "Claude codes it" a *deliberate, planned* choice — distinct from the *reactive* escalation in §11 (which flips a failed `local` task to Claude). Same test, same gates, same commit-per-task either way — only the generator changes.

Choose **`claude`** for:
- **Base architecture & scaffolding** — abstractions, interfaces, module boundaries; high-judgment, low-LOC, expensive to get wrong.
- **The reference task** — Claude codes the *first* instance of a pattern (an agent, a connector); the local model then mimics it across the repetitive siblings, which *raises* the local first-pass rate.
- **Cross-cutting / abstract tasks** the envelope can't shrink enough for a 3B–31B model.

Rules:
- The **envelope size cap does not apply to `claude` tasks** (`Task.envelope_applies()` is False) — Claude isn't bound by the local output budget.
- **Test-first separation weakens when Claude both writes the test and the code.** For `claude`-coded tasks, require **human-reviewed tests** + the §16 mutation score to preserve an independent target. (This is the §Open-questions "test trust" risk, sharper.)
- The planner *recommends* the executor; a human can override per task. Track it (§16) so you can compare cost/quality of `claude` vs `local` work.

---

## 9. Verification gates (stage 4)

Ordered, fail-fast, all local. Tuned to this stack:

1. **Test** — `pytest` on the Claude-authored `test_file` (the objective target).
2. **Lint/format** — `ruff check` + `ruff format --check` on target files.
3. **Types** — `mypy` (or `pyright`) on target files.
4. **Eval** — when the task touches an **agent/skill/prompt**, run its eval suite. *Platform invariant: never ship an agent without a passing eval suite — enforced at task level.*

A task is `passed` only if **every** applicable gate is green.

---

## 10. Review & PR (stages 5–6, Claude)

Once all tasks are `passed`/`escalated`, Claude reviews the **cumulative branch diff** (`git diff main...HEAD`) — not individual tasks — to catch cross-task seams the local model can't see. The review is explicitly checklisted against **compliance first, then security, then correctness, then code quality**:

**Compliance (the mandate — tailor these categories to your domain via `review.checklist`)**
- **PII / privacy** — no personal identifiers introduced in code, logs, fixtures, or error messages; identifiers are minimized and access-scoped; no sensitive data sent to external LLMs; anonymization is invoked at the boundary and **not inlined into agent code**.
- **Data handling** — minimum-necessary access, no sensitive data in logs/traces/telemetry, encryption/retention assumptions intact. (Regulated domains add their own categories here via `review.checklist`.)
- **Audit** — every new agent decision emits an `AuditEvent`; the change preserves a reconstructable, defendable audit trail; no silent state changes outside the event substrate.

**Security (cybersecurity — anchored to architecture §7)**
- **Injection & untrusted input** — no SQL/command/path injection; user-submitted documents and tool outputs treated as untrusted (prompt-injection vector per arch §7); no agent decision trusts model-layer guardrails over the data tier.
- **AuthZ / least privilege** — the trust chain `agent identity → tool call → policy check → data access` is enforced; tool-call permissions and tenant isolation respected; no broadened scope or bypassed policy check.
- **Secrets & crypto** — no hardcoded secrets, keys, or tokens in code/fixtures/logs; secrets read from the secrets manager; encryption-in-transit/at-rest assumptions intact; no weak/ad-hoc crypto.
- **Output & supply chain** — output validation on agent results; no unvetted/new dependencies pulled in; **OWASP LLM Top 10** and standard OWASP web risks used as the standing checklist.

**Correctness**
- Integration across task boundaries, time-sensitive/SLA paths, agent/prompt versioning + canary, cost caps on new loops.

**Code quality**
- Readability and adherence to project conventions (matches surrounding style, naming, comment density); no dead code, leftover debug, or commented-out blocks.
- Sound structure — no needless duplication, reasonable function size, clear boundaries; errors handled, not swallowed; meaningful logging that honors the no-sensitive-data-in-logs invariant.
- Tests are honest (no asserts weakened to pass); for `claude`-coded tasks, the human-reviewed-test + mutation-score guard from §8 holds.

Claude then **applies the fixes itself** as additional commits and opens the PR (`gh pr create`) with a body summarizing: what was planned, which tasks the local model completed, which escalated and why, and what Claude changed in review — including an explicit **privacy/security/audit sign-off line**. The human is the final reviewer/merger.

---

## 11. Failure & escalation

| Situation | Handling |
|---|---|
| Local model fails a task N times | Escalate: **Claude** codes that one task (cheap — already scoped + has a test), or flag for human. |
| Model edits the test or out-of-scope files | Reject pre-gate, retry; counts toward N. |
| Output truncated / file too big to rewrite | Reject → signal to re-plan that task smaller (envelope violation). |
| Gate command itself broken | Hard stop; orchestrator bug, not a model failure. |

Escalation-to-Claude is the **reactive** form of executor selection — the pressure valve that keeps a run from stalling on the local model's weak spots. The **proactive** form is planning a task as `executor: claude` up front (§8) when you already know it's base-architecture or reference work. Both keep Claude usage bounded and intentional.

---

## 12. Cost & safety summary

- **Claude usage is O(1) per feature** (plan+tests + review + occasional escalation), independent of task count → predictable spend, aligned with the platform's hard-cost-cap ethos.
- **The local model is free** → the iterative middle costs only wall-clock, on whatever hardware/model you run.
- **No sensitive data leaves the machine**: the coder is local by construction; Claude only sees code + synthetic fixtures, and the review stage is itself a compliance gate.
- **Auditable**: every run is a directory of Plan/Task/TaskResult JSON + a clean per-task commit history.

---

## 13. Tech stack & layout

```
.pipeline/
  orchestrator.py        # state machine, git ops, gate runner
  planner.py             # Claude: feature → Plan + failing tests
  coder.py               # local model via openai SDK → any /v1 backend (base_url+model from config)
  reviewer.py            # Claude: privacy/security/audit + correctness review, fixes, gh pr create
  gates.py               # pytest / ruff / mypy / eval runners
  schemas.py             # Plan, Task, TaskResult (pydantic)
  config.yaml            # backend base_url, model name, envelope limits, max_attempts
  runs/run-<id>/...       # persisted run state (resumable, auditable)
```

- **Claude calls:** `claude -p --output-format json` (reuses local config/skills) *or* Anthropic SDK for CI embedding.
- **Local model calls:** `openai` SDK, `base_url` + `model` from `config.yaml` — swap LM Studio ↔ vLLM ↔ llama.cpp ↔ Ollama freely.
- **Git:** one branch per feature, one commit per task, review fixes on top.

---

## 14. Backlog management & batching

**The backlog is the entry point of the pipeline** (it sits logically before §5 PLAN).

**Source of truth — phased:**
1. **Phase A (now): local store is canonical.** `.pipeline/backlog/` is the only system; no tracker dependency. Lets the pipeline run before any tooling decision.
2. **Phase B (cutover): migrate to the tracker.** Once a tracker (Jira/Linear/GitHub) is chosen, a one-time exporter pushes the **full local backlog history** (items + status + metrics) into it.
3. **Phase C (after cutover): tracker is canonical.** The pipeline reads items *from* the tracker and writes status back; `.pipeline/backlog/` becomes a local cache/mirror, not the master.

Design the item schema below so it round-trips cleanly to a tracker (stable `id`, `tracker_ref`, status enum that maps to tracker columns) — that's what makes the Phase B cutover a migration rather than a rewrite.

**Store:** `.pipeline/backlog/`, one file per item, markdown + YAML frontmatter:

```yaml
---
id: ITEM-001
title: Add de-ID pre-check to document intake connector
type: code                    # code | spec | spike | infra | eval  (selects the track — see below)
tracker_ref: JIRA-1234        # optional link back to Jira/Linear/GitHub
priority: P1                  # or a WSJF score (value ÷ size)
status: ready                 # draft → ready → planned → coding → review → done | blocked
depends_on: [ITEM-000]        # item-level dependencies
size_tasks: null              # filled by PLAN (see §15)
created: 2026-06-17
updated: 2026-06-17
---
# Description / acceptance criteria (free text Claude reads during PLAN)
```

**Lifecycle:**
```
draft → ready → planned → coding → review → done
                   │                  ▲
                   └──── blocked ──────┘   (dependency / conflict / escalation)
```
- `draft` = raw capture. Requirements are **not** hand-authored here — PLAN elicits them.
- `ready` = PLAN has run at least once (the **planning interview**); the item is now specified
  enough to break into tasks. `ready` is a *result of* PLAN, never a precondition for it — you do
  not detail an item into `ready` before planning (see [`AGENTS.md`](../AGENTS.md)).
- `planned` = PLAN's task breakdown has run; tasks + tests + estimate exist, nothing dispatched yet.
- `coding`/`review`/`done` track the §5 state machine.

**Living reference doc (documented stage side-effect).** PLAN and REVIEW also maintain a single
human-readable doc at `paths.reference_doc` (default `docs/architecture/PROJECT_REFERENCE.md`)
— one section per item (decisions, scope, task table, status) plus an index table. It's the "why is
the codebase shaped this way" record, distilled from the planning interview and execution outcomes.
Implemented in `refdoc.py` as an **idempotent upsert against HTML-comment markers** (hand-edits to
surrounding prose survive; re-running a stage never duplicates a section). "When it makes sense":
items with a task plan (or specs) get a full section; trivial items get an index row only.

**Yes — create many items before coding.** Two independent phases:
1. **Plan-ahead (batch):** run PLAN on every `ready` item to get its task breakdown, failing tests, and `size_tasks` estimate. Cheap Claude cost paid up front; nothing is built yet. Now you can see total backlog size and forecast (§15).
2. **Schedule:** a scheduler dispatches the next `planned` item by priority + dependency-readiness. Coding runs async on the local model.

**Concurrency & conflicts:** one **branch or git worktree per item**. Each item declares the file globs it expects to touch (aggregated from its tasks' `target_files`); the scheduler **serializes items with overlapping globs** and may run non-overlapping items in parallel worktrees.

### Git model — the pipe flow lives on `main`

The backlog is project state, like a database: **items, `plan.json`, and status live on `main`**, and the pipe flow operates there. `pipe new` / `plan` / `plan-review` / `list` / `show` all run on `main` with **no manual branching**, so item ids, `pipe list`, and plan-ahead (§above) stay coherent — a backlog fragmented across feature branches collides on ids and hides the queue.

**`pipe run` is the only interactive stage that leaves `main`.** It owns branch/worktree creation: it cuts the per-item branch (or worktree, per Concurrency above), runs CODE → GATE per task there, and opens the PR. The human/agent working copy stays on `main`. `pipe night` (§18) reuses this exact dispatch core per item, so batch dispatch inherits the same isolation guarantees.

**Failing tests never touch `main`'s green suite.** Test-first (§7) still holds, but the RED phase is confined to the PR branch:

- **PLAN (on `main`)** authors each task's failing test but *stages* its content under `runs/<id>/tests/…` — outside the collected `tests/` path — so `main` stays green.
- **`pipe run` (per-item branch)** materializes the staged tests into their real `tests/…` locations (RED), the coder turns them green, commit-per-task; the now-green branch is what merges.

Net: `main` only ever holds **backlog metadata + merged-green code**; the RED → GREEN lifecycle of every test file happens entirely on its PR branch.

### Item types & routing tracks

Not every item ends in code. The item's `type` chooses **who executes** and **what the gate is** — but the backlog state machine, scheduling, dependencies, and metrics shell are identical for all types. The local 3B–31B model only ever runs the `code` track; architecture and specification work is high-judgment and stays with Claude + human.

| Type | What it produces | Executor | Gate (definition of done) | Track |
|---|---|---|---|---|
| **code** | implementation | local model (Claude writes tests) | test → lint → type → eval (§9) | full §5 pipeline |
| **spec** | a spec / architecture doc / **ADR** | **Claude drafts, human decides** | doc-lint (markdown, links, ADR template complete) **+ human sign-off** | docs PR, no coder loop |
| **spike** | findings + **spawned follow-up items** | Claude (research) ± human | human review of findings | time-boxed; output feeds backlog |
| **infra** | IaC / config | local model **or** Claude | swap gate: `terraform validate/plan`, config schema check (not pytest) | code-track shell, different gate |
| **eval** | a new/updated agent eval set | Claude authors evals | the eval suite runs + is non-trivial | code-track shell, eval gate only |

Key consequences:

- **No deterministic test → human sign-off is the gate.** For `spec`/`spike`, "done" is explicit human approval (mirrors the platform's HITL invariant), plus mechanical doc checks. There is no pytest target to make green, so the local-model loop is skipped entirely.
- **Spec/architecture items are usually *upstream*.** They exist to unblock code items and are wired via `depends_on` — e.g. a `code` item declares `depends_on: [SPEC-007]`, so the scheduler won't dispatch it until the architecture decision is `done`. This is the main reason **plan-ahead** (§above) matters: plan the spec, lock the decision, *then* the code items that reference it become runnable.
- **Artifacts land in-repo.** Spec/ADR docs are committed (e.g. `docs/architecture/`, `docs/adr/NNNN-*.md`) and reviewed like code — this very document is an example of a `spec` item's output.
- **Spikes fan out, they don't converge.** A spike's deliverable is *more backlog items* (usually `code` items, now well-specified because the unknowns were resolved) plus a findings note — not a merge.

This keeps one backlog and one set of controls over a mixed stream of coding, architecture, research, infra, and eval work — the local model simply isn't invoked for the non-code tracks.

---

## 15. Sizing & deadline estimation

**Size unit = number of envelope-sized tasks** the planner emits. Because each task is mechanically bounded to ~300–600 LOC (§2), task count is a far more honest size signal than story points — it's derived, not guessed. Recorded as `size_tasks` on the item.

**Secondary signals (per item):**
- Σ `est_output_tokens` across tasks — total generation work.
- **Critical-path depth** = longest chain through the task `depends_on` DAG → the minimum number of *serial* coding rounds (can't be parallelized away).
- **Parallel width** = count of independent (no-dep) tasks → how much a batching backend (e.g. vLLM) can overlap.

**Deadline forecast:**
```
item_ETA ≈ critical_path_depth × avg_task_cycle_time
           + (remaining_tasks ÷ parallel_throughput)
           × (1 + escalation_rate)      # escalated tasks cost a Claude round-trip
```
- Drive it off **measured** `avg_task_cycle_time` and `throughput` (§16), not estimates.
- For commitments, run a **Monte Carlo** over the task DAG sampling from the historical per-task cycle-time distribution → **P50 / P85 completion dates** instead of a single fragile number.

**Whole-backlog forecast:** Σ `size_tasks` across all `planned` **code** items ÷ throughput → release burndown and "when is the backlog empty" projection.

**Non-code items (spec/spike/infra/eval, §14) size differently** — there's no task count. Give them a light effort bucket (S/M/L) and **forecast them on their own lead-time history**, not the code throughput model; mixing them would distort both. They still appear on the critical path, so a spec item that blocks code items contributes its lead time to the dependent code item's ETA.

---

## 16. Quality & performance metrics

Everything below is **derivable from artifacts the pipeline already persists** — stage-transition timestamps in `runs/<id>/events.jsonl`, the per-task commit history, and the reviewer's structured output. Emit a metrics event on every stage transition (mirrors the platform's event substrate) and aggregate with a small `metrics.py`.

**Flow / performance**
| Metric | Definition | Tells you |
|---|---|---|
| **Task cycle time** | dispatch → passing commit | local-model speed per unit |
| **Item lead time** | `ready` → PR opened (→ merged) | end-to-end delivery speed |
| **Throughput** | tasks/day, items/week | capacity for forecasting (§15) |
| **WIP** | items in `coding`+`review` at once | overload / queueing |
| **First-pass rate** | % tasks green on attempt 1 | task-sizing + model fit |
| **Attempts/task** | retry distribution | where the model struggles |
| **Escalation rate** | % tasks bounced to Claude/human | how much the local model can't carry |
| **Gate-failure breakdown** | which gate fails most (test/lint/type/eval) | targeted improvement |
| **By executor** | cycle time / first-pass / cost split `claude` vs `local` (§8) | is paying for Claude-coding worth it where used |

**Quality**
| Metric | Definition | Target |
|---|---|---|
| **Review findings / item** | issues Claude caught pre-merge, by category (privacy/security/audit/correctness) | trending **down** as specs/model improve |
| **Compliance escape rate** | privacy/security issues found **after** merge | **~0** — any is a P0 |
| **Change-failure rate** (DORA) | % PRs needing a follow-up fix/revert | low |
| **Post-merge defect rate** | bugs traced back to a task, per 100 tasks | low |
| **Eval pass rate** | for agent/skill-touching tasks | 100% (platform invariant) |
| **Mutation score** | mutation-testing on Claude-authored tests | high — guards against trivially-passable tests (the §Open-questions "test trust" risk) |

The compliance and DORA rows are the ones that matter for a regulated platform: a falling **review-findings** trend with a **zero escape rate** is the evidence that the local-model loop is safe to lean on harder.

---

## 17. Phased rollout

1. **M0 — manual spine:** Claude plans + writes failing tests; you paste each task to your local model by hand; gates run via a Makefile. Proves task-sizing fits the envelope before building automation.
2. **M1 — automate the coder loop:** `coder.py` + `gates.py` + retry-with-feedback against the configured backend. Biggest value, smallest risk.
3. **M2 — automate the boundaries:** `planner.py` (with test authoring) and `reviewer.py` (with the compliance checklist), auto-PR.
4. **M3 — hardening:** eval-gate integration, resumable runs, escalation-to-Claude, multi-backend config matrix.

Start at M0 on a real backlog item: it will tell you immediately whether your tasks fit the 4k–8k output envelope — the single thing that makes or breaks this pipeline.

---

## 18. Unattended batch dispatch — `pipe night`

`pipe run` drives **one** item. `pipe night` walks an **approved, planned backlog** and dispatches it unattended — the "good night, have fun" mode: leave a reviewed queue running overnight on the machine hosting your local model, wake up to reviewed (draft) PRs. The autonomy is legitimate only because the HITL is **front-loaded**: a human planned each item and *approved the exact plan* before night touches it. Night never plans, never reviews *plans*, and never merges.

**The approval gate (the "planned AND reviewed" contract).** `PLANNED` means only that a plan exists — not that a human blessed it. So an item is night-eligible only when `pipe plan-review <ID> --approve` has written `runs/<id>/plan.approved`, a sentinel carrying the SHA-256 of `plan.json`. Re-planning changes the hash and **silently invalidates the approval** — you cannot approve one plan and have night run a different one.

**Selection & ordering.** Dispatchable = `PLANNED` + approved + every dependency already `done` **at night start**. Night doesn't merge, so an item whose dependency only completes *the same night* can't see that code (it's on an unmerged branch); such same-night dependents are **deferred** to the next night (or to after a human merge). A consequence of "deps must be done at start" is that the dispatchable set has no internal edges — order is stable backlog order.

**Per-item flow.** For each item: the shared dispatch core (§14 git model — worktree → CODE → GATE per task, escalation blocking §11) then, if the item went green and `chain_review` is on, REVIEW (§10) opens a **draft** PR. Draft, not ready: the human still promotes/merges, keeping the HITL final gate crisp.

**Ceilings & circuit breaker (§12 cost discipline).** One night run is bounded by `max_items`, a `token_budget` (v1 meters summed plan `est_output_tokens`), `max_blocked` (total), and `max_consecutive_blocked` — the important one: N blocks in a row means something is systemically wrong (backend down), so stop before burning the budget on the rest. Unlike a single-objective overnight loop, backlog items are independent, so the default is **continue-past-blocked**, not abort-on-first-failure.

**Preflight (needs a running local backend).** Before dispatching, night refuses unless: `main` is clean, the local-model backend answers on `/models` (the concrete "the backend is up" check — a machine with no local model server fails here), and — if chaining review — the Claude CLI is available. It fails early, never mid-run. Each run drops a journal at `runs/night-<ts>/summary.{json,md}`.

---

## Open questions

- **Envelope enforcement:** do we hard-fail planning when `est_output_tokens` > cap, or just warn and let the truncation gate catch it?
- **Eval-gate latency:** agent eval suites may be slow; gate evals per-task or once at review?
- **Escalation policy:** auto-hand failed tasks to Claude, or batch them for human decision?
- **Concurrency:** independent tasks could run in parallel against a vLLM server's batching — worth it in M1, or keep serial?
- **Test trust:** Claude writes the test *and* later reviews the code — do we want an independent check that the test itself is meaningful (not trivially passable)? (Mutation score in §16 is the proposed guard.)
- **Backlog source of truth:** ~~resolved~~ — phased (§14): local-canonical now → one-time export to the chosen tracker → tracker-canonical with the local store as a mirror. Open sub-question: which tracker, and does the §16 metrics history travel with the cutover?
