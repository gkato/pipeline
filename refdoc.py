"""Reference-doc maintenance (design §14 — documented stage side-effect).

The PLAN and REVIEW stages keep a single human-readable *living* doc in sync — one section
per backlog item plus an index table — so "what was decided and built per item" lives in one
place instead of being scattered across plan.json, commits, and the PR body.

The doc is maintained by **idempotent upsert against HTML-comment markers**, not heading
parsing, so hand-edits to surrounding prose survive and re-running a stage never duplicates a
section. Path comes from `config.paths.reference_doc`.

This module owns only the markdown concern; persistence of items/plans stays in store.py.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from schemas import BacklogItem, Executor, ItemStatus, ItemType, Plan, TaskResult

_INDEX_START = "<!-- index:start -->"
_INDEX_END = "<!-- index:end -->"
_INDEX_HEADER = "| ID | Title | Status | Coder | Planned | Executed |"
_INDEX_SEP = "|---|---|---|---|---|---|"

# Statuses at/after which an item counts as "planned" / "executed" for the index date stamps.
_PLANNED_OR_BEYOND = {ItemStatus.PLANNED, ItemStatus.CODING, ItemStatus.REVIEW, ItemStatus.DONE}

_TEMPLATE = f"""# Project — Reference Doc

*Living record of every backlog item: what was decided when it was **planned**, and what changed
when it was **executed**. Maintained automatically by the `.pipeline` harness (PLAN / REVIEW).*

> - **On `pipe plan <ID>`** — add/refresh the item's section + index row. Status → `planned`.
> - **On `pipe run` / `pipe review <ID>`** — update status, task results, and the index row.
> - **"When it makes sense"** — items with a task plan (or specs) get a full section; trivial
>   items get an index row only.

## Index

{_INDEX_START}
{_INDEX_HEADER}
{_INDEX_SEP}
{_INDEX_END}
"""


# --------------------------------------------------------------------------- #
# Marker helpers (pure string ops)
# --------------------------------------------------------------------------- #
def _markers(item_id: str) -> tuple[str, str]:
    return f"<!-- item:{item_id}:start -->", f"<!-- item:{item_id}:end -->"


def _replace_block(text: str, start: str, end: str, new_block: str) -> str:
    """Replace the inclusive [start..end] span with `new_block`; append if absent."""
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
    if pattern.search(text):
        return pattern.sub(lambda _m: new_block, text, count=1)
    sep = "" if text.endswith("\n\n") else ("\n" if text.endswith("\n") else "\n\n")
    return f"{text}{sep}---\n\n{new_block}\n"


def _row_id(line: str) -> str:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    return cells[0] if cells else ""


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def _coder_label(plan: Plan | None, config: dict) -> str:
    """Human label for who codes the item, inferred from task executors."""
    if not plan or not plan.tasks:
        return "—"
    execs = {t.executor for t in plan.tasks}
    if execs == {Executor.CLAUDE}:
        return f"Claude ({config.get('claude', {}).get('model', 'claude')})"
    if execs == {Executor.LOCAL}:
        return f"local ({config.get('backend', {}).get('model', 'local')})"
    return "mixed (Claude + local)"


def _stamp(item: BacklogItem) -> str:
    return (item.updated or date.today()).isoformat()


def render_index_row(item: BacklogItem, plan: Plan | None, config: dict) -> str:
    planned = _stamp(item) if item.status in _PLANNED_OR_BEYOND else "—"
    executed = _stamp(item) if item.status == ItemStatus.DONE else "—"
    return (
        f"| {item.id} | {item.title} | {item.status.value} | "
        f"{_coder_label(plan, config)} | {planned} | {executed} |"
    )


def render_section(
    item: BacklogItem,
    plan: Plan | None,
    config: dict,
    *,
    results: list[TaskResult] | None = None,
) -> str:
    """The full per-item block, wrapped in its start/end markers."""
    start, end = _markers(item.id)
    lines = [
        start,
        f"## {item.id} — {item.title}",
        f"**Status:** {item.status.value} · **Coder:** {_coder_label(plan, config)} "
        f"· **Updated:** {_stamp(item)}",
        "",
    ]
    if item.description.strip():
        lines += [item.description.strip(), ""]

    if plan and plan.tasks:
        res = {r.task_id: r for r in (results or [])}
        lines += [
            f"### Tasks ({len(plan.tasks)}) — critical-path depth {plan.critical_path_depth()}",
            "| ID | Task | Executor | Test | Depends | Status |",
            "|---|---|---|---|---|---|",
        ]
        for t in plan.topo_order():
            r = res.get(t.id)
            status = r.status.value if r else "pending"
            lines.append(
                f"| {t.id} | {t.title} | {t.executor.value} | "
                f"{t.test_file or '—'} | {', '.join(t.depends_on) or '—'} | {status} |"
            )
        lines.append("")

    lines.append(end)
    return "\n".join(lines)


def _has_full_section(item: BacklogItem, plan: Plan | None) -> bool:
    """"When it makes sense": a task plan (any code track) or a spec earns a full section."""
    return bool(plan and plan.tasks) or item.type == ItemType.SPEC


# --------------------------------------------------------------------------- #
# Upsert
# --------------------------------------------------------------------------- #
def _ensure_file(path: Path) -> str:
    if path.exists():
        return path.read_text()
    return _TEMPLATE


def _upsert_index_row(text: str, row: str, item_id: str) -> str:
    block_re = re.compile(re.escape(_INDEX_START) + r".*?" + re.escape(_INDEX_END), re.DOTALL)
    m = block_re.search(text)
    if not m:  # malformed/missing index — rebuild a fresh one
        fresh = f"{_INDEX_START}\n{_INDEX_HEADER}\n{_INDEX_SEP}\n{row}\n{_INDEX_END}"
        return f"{text.rstrip()}\n\n{fresh}\n"
    data = [ln for ln in m.group(0).splitlines() if ln not in (_INDEX_START, _INDEX_END)]
    body = [ln for ln in data if ln.strip() and ln.strip() not in (_INDEX_HEADER, _INDEX_SEP)]
    replaced = False
    for i, ln in enumerate(body):
        if _row_id(ln) == item_id:
            body[i] = row
            replaced = True
            break
    if not replaced:
        body.append(row)
    rebuilt = "\n".join([_INDEX_START, _INDEX_HEADER, _INDEX_SEP, *body, _INDEX_END])
    return block_re.sub(lambda _m: rebuilt, text, count=1)


def upsert(
    item: BacklogItem,
    plan: Plan | None,
    config: dict,
    *,
    results: list[TaskResult] | None = None,
) -> Path:
    """Create/refresh the item's index row (always) and its section (when it makes sense)."""
    path = Path(config["paths"]["reference_doc"])
    path.parent.mkdir(parents=True, exist_ok=True)

    text = _ensure_file(path)
    text = _upsert_index_row(text, render_index_row(item, plan, config), item.id)
    if _has_full_section(item, plan):
        start, end = _markers(item.id)
        text = _replace_block(text, start, end, render_section(item, plan, config, results=results))

    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text)
    return path
