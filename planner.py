"""PLAN stage (design §5-§7). Claude turns a feature into envelope-sized tasks AND writes
the failing test for each. Boundary stage -> runs on Claude (cli or sdk), not the local model.

Interactive mode (default): runs an intensive terminal interview with the user across 5 sections
(~22 questions), then feeds answers + governing docs into Claude to generate the Plan JSON and
failing test files.

Autonomous mode (--autonomous flag): skips the interview; Claude infers everything from the
backlog item description + governing docs alone. Use for night/batch runs.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from schemas import BacklogItem, Plan

# ────────────────────────────────────────────────────────────────────────────────
# Interview helpers
# ────────────────────────────────────────────────────────────────────────────────

_BOLD  = "\033[1m"
_CYAN  = "\033[96m"
_GREEN = "\033[92m"
_DIM   = "\033[2m"
_RESET = "\033[0m"


def _header(text: str) -> None:
    print(f"\n{_BOLD}{_CYAN}{'─' * 60}{_RESET}")
    print(f"{_BOLD}{_CYAN}{text}{_RESET}")
    print(f"{_BOLD}{_CYAN}{'─' * 60}{_RESET}")


def _ask(prompt: str, default: str = "") -> str:
    """Free-text question. Empty input returns `default`."""
    hint = f" {_DIM}[Enter = {default!r}]{_RESET}" if default else ""
    raw = input(f"{_BOLD}{prompt}{_RESET}{hint}\n> ").strip()
    return raw if raw else default


def _ask_yn(prompt: str, default: bool = True) -> bool:
    """Yes/No question."""
    hint = "Y/n" if default else "y/N"
    raw = input(f"{_BOLD}{prompt}{_RESET} [{hint}] ").strip().lower()
    if not raw:
        return default
    return raw.startswith("y")


def _ask_mc(prompt: str, options: list[str], multi: bool = True) -> list[str]:
    """Multiple-choice question. Options labeled A, B, C…
    multi=True → comma-separated letters; multi=False → single letter.
    Returns list of selected option strings."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    print(f"\n{_BOLD}{prompt}{_RESET}")
    for i, opt in enumerate(options):
        print(f"  {_GREEN}{letters[i]}{_RESET}) {opt}")
    hint = "e.g. A,C" if multi else "single letter"
    raw = input(f"  Choice ({hint}): ").strip().upper()
    selected = []
    for char in raw.replace(",", "").replace(" ", ""):
        idx = letters.find(char)
        if 0 <= idx < len(options):
            selected.append(options[idx])
    return selected


def _ask_single(prompt: str, options: list[str]) -> str:
    """Single-choice question. Returns selected option string (or first if invalid)."""
    result = _ask_mc(prompt, options, multi=False)
    return result[0] if result else options[0]


# ────────────────────────────────────────────────────────────────────────────────
# The interview
# ────────────────────────────────────────────────────────────────────────────────

def _replan_context_banner(item: BacklogItem, prior_plan: Plan) -> None:
    """Show the previous attempt's plan + figma so the re-plan interview is answered in context.

    The corrective note lives in the item description (the '## Re-plan guidance' block), which the
    interview prints at Q1; here we surface what was ALREADY built so the human's answers target
    the delta rather than restating the whole feature."""
    print(f"\n{_BOLD}{_CYAN}{'━' * 60}{_RESET}")
    print(f"{_BOLD}{_CYAN}  RE-PLAN — building on a previous attempt{_RESET}")
    print(f"{_BOLD}{_CYAN}{'━' * 60}{_RESET}")
    print(f"{_DIM}This is a re-plan. Answer the interview as a CORRECTION: what should change vs.")
    print("the previous attempt below, given the guidance in the description. Claude also gets")
    print(f"the governing architecture docs, the figma refs, this prior plan, and your note.{_RESET}")
    print(f"\n{_BOLD}Previously planned tasks — {prior_plan.summary}{_RESET}")
    for t in prior_plan.tasks:
        files = ", ".join(t.target_files) or "—"
        print(f"  {_DIM}·{_RESET} {t.id} [{t.executor.value}] {t.title}  {_DIM}({files}){_RESET}")
    if item.figma_refs:
        print(f"\n{_BOLD}Intended design (figma):{_RESET}")
        for ref in item.figma_refs:
            print(f"  {_DIM}·{_RESET} {ref}")


def run_interview(item: BacklogItem, config: dict, prior_plan: Plan | None = None) -> dict:  # noqa: ARG001
    """Run the intensive 5-section planning interview. Returns structured answers dict.

    When `prior_plan` is set this is a re-plan: the previous attempt's tasks + figma are shown as
    context first (see `_replan_context_banner`) so answers steer the corrective delta."""
    answers: dict = {}

    print(f"\n{_BOLD}{'═' * 60}{_RESET}")
    print(f"{_BOLD}  PLAN INTERVIEW — {item.id}{_RESET}")
    print(f"{_BOLD}  {item.title}{_RESET}")
    print(f"{_BOLD}{'═' * 60}{_RESET}")
    print(f"\n{_DIM}This interview gathers context so Claude can produce a precise,")
    print(f"architecture-aligned plan with correct task decomposition.{_RESET}")
    print(f"{_DIM}Take your time — the quality of your answers directly shapes the plan.{_RESET}")

    if prior_plan is not None:
        _replan_context_banner(item, prior_plan)

    # ── Section 1: Feature Understanding ──────────────────────────────────────
    _header("SECTION 1 of 5 — Feature Understanding")

    print(f"\n{_DIM}Current description:{_RESET}\n  {item.description or '(none)'}\n")
    refined = _ask(
        "1/22  Confirm or refine the feature description. What exactly are you building?\n"
        "      (Press Enter to accept the description above as-is)",
        default=item.description or "",
    )
    answers["description"] = refined

    answers["primary_value"] = _ask(
        "2/22  What is the primary value this feature delivers to the business or user?\n"
        "      Be specific — cost reduction, compliance guarantee, UX speed, etc."
    )

    actors = _ask_mc(
        "3/22  Which roles/actors interact with this feature? (select all that apply)",
        [
            "End user / customer",
            "Reviewer / approver",
            "Compliance / audit officer",
            "Platform / tenant admin",
            "AI agent (automated, no human)",
            "API integrator / external system",
        ],
        multi=True,
    )
    answers["actors"] = actors if actors else ["unspecified"]

    answers["out_of_scope"] = _ask(
        "4/22  What is explicitly OUT OF SCOPE for this iteration?\n"
        "      Name things that might seem related but should NOT be built now."
    )

    # ── Section 2: Technical Scope ─────────────────────────────────────────────
    _header("SECTION 2 of 5 — Technical Scope")

    layers = _ask_mc(
        "5/22  Which layers does this change touch? (select all that apply)",
        [
            "API / backend  (FastAPI, Python)",
            "BFF  (Node/TypeScript)",
            "Frontend / Next.js  (React)",
            "Database schema  (Alembic migration)",
            "Infra / config / pipeline",
        ],
        multi=True,
    )
    answers["layers"] = layers if layers else ["unknown"]

    deps = _ask_mc(
        "6/22  Which existing services does this depend on or extend? (select all that apply)",
        [
            "Auth / Identity",
            "Audit log",
            "Approval / HITL gate",
            "Background jobs / scheduler",
            "Data anonymization",
            "Model / LLM gateway",
            "File / document storage",
            "Notifications",
            "Eval harness",
            "Core domain model",
            "Plugin / connector registry",
            "Search / knowledge base",
        ],
        multi=True,
    )
    answers["existing_service_deps"] = deps if deps else ["none"]

    answers["new_tables"] = _ask_yn("7/22  Does this introduce new database tables?", default=False)
    if answers["new_tables"]:
        answers["new_tables_detail"] = _ask(
            "      → What tables? Give names and 1-line purpose for each."
        )

    answers["new_endpoints"] = _ask_yn("8/22  Does this add new API endpoints?", default=False)
    if answers["new_endpoints"]:
        answers["new_endpoints_detail"] = _ask(
            "      → Describe the endpoints (method + path + purpose, one per line)."
        )

    answers["new_frontend"] = _ask_yn(
        "9/22  Does this add new frontend pages or components?", default=False
    )
    if answers["new_frontend"]:
        answers["new_frontend_detail"] = _ask(
            "      → Describe the pages/components (name + purpose)."
        )
        figma = _ask(
            "      → Figma frame URL(s) for the intended design? (comma-separated; blank = none)\n"
            "        Shown next to the generated prototype at plan-review for comparison.",
            default="",
        )
        if figma:
            # Persisted onto the backlog item by cmd_plan's save; plan-review reads it back.
            item.figma_refs = [u.strip() for u in figma.split(",") if u.strip()]

    answers["key_files"] = _ask(
        "10/22 Which files or directories will this primarily change?\n"
        "      (blank = unknown, let Claude decide)",
        default="",
    )

    # ── Section 3: Compliance & Platform Invariants ────────────────────────────
    _header("SECTION 3 of 5 — Compliance & Platform Invariants")

    answers["handles_sensitive_data"] = _ask_yn(
        "11/22 Does this feature handle personal or otherwise sensitive data?", default=False
    )
    if answers["handles_sensitive_data"]:
        answers["sensitive_data_detail"] = _ask(
            "      → Where exactly? (e.g. 'display only, already anonymized' vs 'raw personal data')"
        )

    answers["audit_level"] = _ask_single(
        "12/22 Does this need audit log entries?",
        [
            "Yes — all mutations (create/update/delete)",
            "Yes — specific high-value actions only",
            "No audit entries needed",
        ],
    )

    answers["needs_hitl"] = _ask_yn(
        "13/22 Does this introduce HITL (human-in-the-loop) escalation points?", default=False
    )
    if answers["needs_hitl"]:
        answers["hitl_detail"] = _ask(
            "      → Where are the escalation triggers and what does the reviewer see?"
        )

    answers["needs_rbac"] = _ask_yn(
        "14/22 Does this need RBAC permission checks (role-gated access)?", default=False
    )
    if answers["needs_rbac"]:
        answers["rbac_detail"] = _ask(
            "      → Which roles can do what? (e.g. 'reviewer: read-only; admin: write')"
        )

    answers["touches_deadlines"] = _ask_yn(
        "15/22 Does this touch time-sensitive deadlines / SLAs?", default=False
    )

    # ── Section 4: Task Design Hints ──────────────────────────────────────────
    _header("SECTION 4 of 5 — Task Design Hints")

    answers["task_sizing"] = _ask_single(
        "16/22 How should tasks be sized?",
        [
            "Many small tasks  (1-2 files each, local model, fast iteration)",
            "Few larger tasks  (Claude executor, more context per task)",
            "Mixed  (small for boilerplate, large for core logic)",
        ],
    )

    claude_tasks = _ask_mc(
        "17/22 Which kinds of tasks should use the Claude executor (not local model)?",
        [
            "Base architecture / new module structure / new abstractions",
            "Cross-cutting concerns  (auth guards, audit hooks, access-control wiring)",
            "Tricky domain logic  (business rules, eval scoring, HITL routing)",
            "None — assign all tasks to the local model",
        ],
        multi=True,
    )
    answers["claude_executor_for"] = claude_tasks if claude_tasks else ["planner decides"]

    answers["trickiest_parts"] = _ask(
        "18/22 What are the trickiest or most uncertain parts of this feature?\n"
        "      Where might the implementation surprise you or require extra care?"
    )

    answers["integration_concerns"] = _ask(
        "19/22 Any integration concerns with already-completed items?\n"
        "      (e.g. 'must not break the eval harness', 'extends HITL gate service')"
    )

    # ── Section 5: Acceptance Criteria ────────────────────────────────────────
    _header("SECTION 5 of 5 — Acceptance Criteria")

    answers["done_definition"] = _ask(
        "20/22 What does 'done' look like for this feature?\n"
        "      How will you verify the implementation is complete and correct?"
    )

    answers["key_edge_cases"] = _ask(
        "21/22 What are the most important edge cases or error scenarios to test?\n"
        "      Think: empty states, permission violations, concurrent writes, bad input."
    )

    answers["extra_constraints"] = _ask(
        "22/22 Any additional constraints, preferences, or notes?\n"
        "      (blank = nothing more to add)",
        default="",
    )

    print(f"\n{'─' * 60}")
    print(f"{_GREEN}Interview complete. Calling Claude…{_RESET}")
    print(f"{'─' * 60}\n")

    return answers


# ────────────────────────────────────────────────────────────────────────────────
# Governing docs loader
# ────────────────────────────────────────────────────────────────────────────────

_MAX_DOC_CHARS = 12_000


def _load_governing_docs(config: dict) -> str:
    docs = config.get("plan", {}).get("governing_docs", [])
    root = Path(".")
    parts = []
    for rel in docs:
        p = root / rel
        if p.exists():
            content = p.read_text(encoding="utf-8")
            if len(content) > _MAX_DOC_CHARS:
                content = content[:_MAX_DOC_CHARS] + "\n\n[truncated — see full file for more]"
            parts.append(f"### {rel}\n\n{content}")
        else:
            parts.append(f"### {rel}\n\n[file not found at {p}]")
    return "\n\n---\n\n".join(parts)


# ────────────────────────────────────────────────────────────────────────────────
# Prompt builder
# ────────────────────────────────────────────────────────────────────────────────

_PLAN_SCHEMA_DOC = """
## Plan JSON schema (output EXACTLY this structure)

```json
{
  "backlog_ref": "<item.id>",
  "summary": "<one paragraph — MUST cite the objective and architecture section this serves>",
  "branch": "feat/<item-id-lowercase-kebab>",
  "tasks": [
    {
      "id": "T1",
      "title": "<imperative phrase>",
      "depends_on": [],
      "target_files": ["<repo-relative path to write>"],
      "context_files": ["<repo-relative paths to read — existing files for reference>"],
      "test_file": "<repo-relative path of the failing test Claude will write>",
      "instruction": "<complete, standalone instruction — model sees ONLY target+context files>",
      "gate": {
        "test": "pytest <test_file> -x -q",
        "lint": "ruff check <target_files joined by space>",
        "type": "mypy <target_files joined by space>"
      },
      "executor": "local",
      "max_attempts": 3,
      "est_output_tokens": 1500
    }
  ]
}
```

Field rules:
- executor: "local" for repetitive/boilerplate tasks; "claude" for architecture, abstractions, cross-cutting wiring (auth, audit, access control), tricky domain logic
- test_file: required for every code/eval task; omit (null) only for infra/config-only tasks
- gate.type for TypeScript files: use "pnpm --filter @app/web tsc --noEmit" instead of mypy
- est_output_tokens: planner's estimate of output tokens needed; keep <= output_token_cap for executor=local
- depends_on: list task IDs whose output is required before this task can start
- instruction MUST be self-contained — the coding model only sees target_files + context_files, no other context
"""

_TEST_FILE_FORMAT = """
## Test file format

After the JSON block, emit one `# file:` block per test file:

    # file: <repo-relative path>
    ```
    <complete test file contents — must FAIL before coding starts>
    ```

The test MUST fail before the implementation exists (red-green-refactor).
Write tests that import from the target_file's module and assert the correct behavior.
For Python: use pytest. For TypeScript: use vitest with describe/it/expect.
"""


def build_plan_prompt(
    item: BacklogItem,
    config: dict,
    answers: dict | None,
    prior_plan: Plan | None = None,
) -> str:
    env = config.get("envelope", {})
    output_token_cap = env.get("output_tokens_min", 8000)
    max_loc = env.get("max_loc_per_task", 300)

    docs = _load_governing_docs(config)

    # Incremental re-plan: name what the previous attempt already built so PLAN produces only the
    # corrective delta instead of the whole feature again (the item's description carries the
    # 'Re-plan guidance' block describing what was wrong). See cli.cmd_re_plan.
    prior_section = ""
    if prior_plan is not None and prior_plan.tasks:
        prior_lines = [
            f"  - {t.id} · {t.title}  [{t.executor.value}]  files: {', '.join(t.target_files) or '—'}"
            for t in prior_plan.tasks
        ]
        prior_section = "\n".join(
            [
                "\n## Incremental re-plan — build on existing work",
                "",
                "A PREVIOUS attempt already implemented the tasks below and their code is present "
                "in the repository. This is a CORRECTIVE re-plan: the 'Re-plan guidance' block in "
                "the description above says what came out wrong.",
                "",
                f"Previously implemented tasks (summary: {prior_plan.summary}):",
                *prior_lines,
                "",
                "Plan ONLY the incremental tasks needed to correct the outcome per that guidance. "
                "Do NOT re-create tasks whose output is already correct — instead add new tasks or "
                "target EXISTING files to modify them. A task may target a file a prior task wrote. "
                "Keep the plan as small as the correction allows; if the guidance implies removing "
                "prior work, add an explicit task that does so. depends_on refers to tasks in THIS "
                "plan only (prior work is assumed already present, not a dependency).",
            ]
        )

    answers_section = ""
    if answers:
        lines = []
        for k, v in answers.items():
            if isinstance(v, list):
                lines.append(f"  {k}: {', '.join(v) if v else 'none'}")
            elif isinstance(v, bool):
                lines.append(f"  {k}: {'yes' if v else 'no'}")
            else:
                lines.append(f"  {k}: {v}")
        answers_section = "\n## Planning interview answers\n\n" + "\n".join(lines)
    else:
        answers_section = "\n## Planning mode\n\nAutonomous — infer everything from item description and governing docs."

    parts = [
        "You are the PLAN stage of an automated software delivery pipeline.",
        "Your job is to decompose a backlog item into the smallest possible envelope-sized tasks,",
        "write a failing test for each, and output a Plan JSON that the coding harness will execute.",
        "",
        "## Governing docs (architecture, objectives, design system)",
        "",
        docs,
        "",
        "## Backlog item",
        "",
        f"  id:          {item.id}",
        f"  title:       {item.title}",
        f"  type:        {item.type.value}",
        f"  description: {item.description or '(no description)'}",
        "",
        answers_section,
        prior_section,
        "",
        "## Envelope constraints",
        "",
        f"  output_token_cap (local model): {output_token_cap}",
        f"  max_loc_per_task:               {max_loc}",
        "",
        _PLAN_SCHEMA_DOC,
        "",
        _TEST_FILE_FORMAT,
        "",
        "## Critical instructions",
        "",
        "1. summary MUST cite which objective (from the objectives doc) and which architecture section",
        "   (from the architecture reference) this item serves. REVIEW checks this.",
        "2. Prefer MANY SMALL tasks over few large ones. Each task rewrites at most 1-3 files.",
        "3. Every code/eval task MUST have test_file set and a corresponding `# file:` block.",
        "   The test must import from the target module and fail before the implementation exists.",
        "4. Task instructions must be fully self-contained — the local model sees ONLY the files",
        "   listed in target_files + context_files. No implicit context.",
        "5. Assign executor=claude to: new module architecture, new abstractions, auth/access-control",
        "   wiring, audit hook integration, tricky domain logic.",
        "   Assign executor=local to: repetitive CRUD, boilerplate, straightforward UI components.",
        "6. For Python targets: gate.type = 'mypy <targets>'.",
        "   For TypeScript targets: gate.type = 'pnpm --filter @app/web tsc --noEmit'.",
        "7. Dependencies: if task B reads a file written by task A, B must depend_on A.",
        "8. est_output_tokens: estimate realistically. For executor=local, MUST be <= output_token_cap.",
        "",
        "Output EXACTLY one ```json block (the Plan), then `# file:` blocks for all test files.",
        "No other text after the test files.",
    ]
    return "\n".join(parts)


# ────────────────────────────────────────────────────────────────────────────────
# Claude call
# ────────────────────────────────────────────────────────────────────────────────

_JSON_FENCE = re.compile(r"```json\s*(?P<body>\{.*?\})\s*```", re.DOTALL)
_FILE_FENCE = re.compile(
    r"^#\s*file:\s*(?P<path>\S+)\s*\n```[^\n]*\n(?P<body>.*?)```",
    re.MULTILINE | re.DOTALL,
)


def _call_claude(prompt: str, config: dict) -> str:
    """Call claude CLI with prompt, return text response."""
    claude = config.get("claude", {})
    cmd = claude.get("cli_cmd", "claude -p --output-format json").split()
    timeout_s = min(claude.get("cli_timeout_s", 2400), 600)  # plan calls cap at 10 min
    proc = subprocess.run(
        cmd, input=prompt, capture_output=True, text=True, cwd=".", timeout=timeout_s
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Claude CLI exited {proc.returncode}: {proc.stderr.strip()[:500]}"
        )
    out = proc.stdout.strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return out
    return data["result"] if isinstance(data, dict) and "result" in data else out


# ────────────────────────────────────────────────────────────────────────────────
# Parse + write
# ────────────────────────────────────────────────────────────────────────────────

def _parse_plan(raw: str, item_id: str) -> Plan:
    """Extract the ```json Plan block from Claude's response and validate it."""
    m = _JSON_FENCE.search(raw)
    if not m:
        raise ValueError(
            "Claude did not produce a ```json block in its response.\n"
            f"First 500 chars of response:\n{raw[:500]}"
        )
    try:
        data = json.loads(m.group("body"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Claude's JSON block is not valid JSON: {exc}") from exc

    # Ensure backlog_ref matches
    data.setdefault("backlog_ref", item_id)

    try:
        plan = Plan.model_validate(data)
    except Exception as exc:
        raise ValueError(f"Plan JSON doesn't match schema: {exc}") from exc

    # Structural validation
    plan.topo_order()  # raises ValueError on cycle

    return plan


def _write_test_files(raw: str) -> list[str]:
    """Extract `# file:` blocks and write them to disk. Returns list of written paths."""
    written = []
    root = Path(".")
    for m in _FILE_FENCE.finditer(raw):
        rel = m.group("path").strip()
        content = m.group("body")
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written.append(rel)
    return written


def _commit_test_files(item_id: str, written: list[str]) -> None:
    """Stage and commit the written test files."""
    subprocess.run(["git", "-C", ".", "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", ".", "commit", "-m", f"plan({item_id}): add failing test files"],
        check=True,
        capture_output=True,
    )


# ────────────────────────────────────────────────────────────────────────────────
# Public entry point
# ────────────────────────────────────────────────────────────────────────────────

def plan_feature(
    item: BacklogItem,
    config: dict,
    autonomous: bool = False,
    prior_plan: Plan | None = None,
) -> Plan:
    """Break `item` into a Plan and write each task's failing test.

    Interactive mode (default): runs an intensive terminal interview, then calls Claude.
    Autonomous mode: skips the interview and calls Claude directly.

    `prior_plan` turns this into an INCREMENTAL re-plan: PLAN is told the listed tasks were
    already implemented (their code is in the repo) and asked for only the corrective delta,
    rather than rebuilding the whole feature. Used by `pipe re-plan` (see cli.cmd_re_plan).
    """
    answers = None if autonomous else run_interview(item, config, prior_plan=prior_plan)

    prompt = build_plan_prompt(item, config, answers, prior_plan=prior_plan)

    print("  Calling Claude to generate plan…", flush=True)
    raw = _call_claude(prompt, config)
    print("  Claude responded. Parsing plan…", flush=True)

    plan = _parse_plan(raw, item.id)
    print(f"  Plan parsed: {len(plan.tasks)} task(s), branch {plan.branch!r}")

    written = _write_test_files(raw)
    if written:
        print(f"  Test files written: {', '.join(written)}")
        _commit_test_files(item.id, written)
        print(f"  Committed {len(written)} test file(s).")
    else:
        print("  No test file blocks found in response — commit test files manually if needed.")

    return plan
