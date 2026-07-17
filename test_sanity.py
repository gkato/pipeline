"""Static detection of structurally-defective staged tests.

A legitimate RED test fails on an *assertion* (or on a not-yet-built symbol). A *defective* test
fails for a structural reason no implementation can fix — so the coder burns every local + Claude
attempt on an impossible target, then blocks the item (and its dependents). Two classes seen from
the PLAN stage so far:

  - SQLAlchemy ``text("… :N …")`` where a colon+digit (e.g. the ``:1`` inside a JSON literal
    ``{"x":1}``) is mis-parsed as a bind parameter → StatementError, never the asserted DB error.
  - ``from __future__ import annotations`` + a route defined in the test with
    ``Annotated[..., Depends(factory(...))]`` whose factory is imported *inside* a fixture — the
    stringised annotation can't resolve the Depends against module globals, so every request 422s.

Purely static + fast. Extend `DEFECT_PATTERNS` as new classes surface. This is advisory: it flags
tests for a human to fix before dispatch wastes attempts on them.
"""

from __future__ import annotations

import re
from pathlib import Path

_COLON_DIGIT = re.compile(r":\d")


# `INSERT INTO workflow (…, name) VALUES (…, '<literal>')` — a hardcoded workflow name. The DB
# enforces uq_workflow_tenant_name (tenant_id + name unique), so a helper that hardcodes the name
# raises UniqueViolation the moment it's used twice in one tenant — a defective test setup. Bind a
# unique name instead (e.g. derived from the row id). Scoped to the workflow INSERT's own
# VALUES(...) parens so it can't over-match a literal from a following statement.
# The name is the value right after the tenant (`:t,`). Flag a *standalone* string literal there
# (followed by ',' or ')') — that's a fixed, collision-prone name. A literal concatenated with a
# unique value ('wf-' || CAST(:id AS text)) is followed by '||', not ',' / ')', so it won't match.
# Line-scoped so it can't span statements.
_INSERT_WORKFLOW_LITERAL = re.compile(r"INSERT INTO workflow\b[^\n]*?:t,\s*'[^']+'\s*[,)]", re.I)


def _workflow_hardcoded_name(src: str) -> bool:
    return any("INSERT INTO workflow" in ln and _INSERT_WORKFLOW_LITERAL.search(ln)
               for ln in src.splitlines())


def _text_colon_digit(src: str) -> bool:
    """A `text(...)` SQL string containing ':<digit>' — SQLAlchemy reads it as a bind param named
    by a digit (impossible), so a JSON literal like {"x":1} breaks compilation regardless of the
    code. Scanned per-line so a stray colon-digit elsewhere (e.g. a `postgres:16` image tag) can't
    false-match across statements."""
    return any("text(" in line and _COLON_DIGIT.search(line) for line in src.splitlines())

# NOTE: the T5-class defect (future-annotations + Annotated[...Depends(factory())] whose factory is
# imported in a nested scope → the route 422s) is real but hard to static-detect precisely without
# false-positiving on legit in-test-function imports. Left out until there's a precise check; the
# ":<digit>" SQL class below is high-confidence (a bind param can't be named by a digit, ever).

DEFECT_PATTERNS: list[tuple[str, object]] = [
    (
        "SQLAlchemy text() SQL contains ':<digit>' — mis-parsed as a bind parameter (e.g. JSON "
        "`{\"x\":1}`); raises StatementError, not the asserted error. Bind the value instead: "
        "text('… CAST(:val AS jsonb) …'), {'val': '{\"x\":1}'}).",
        _text_colon_digit,
    ),
    (
        "INSERT INTO workflow with a hardcoded name literal — violates uq_workflow_tenant_name "
        "(tenant_id + name unique) the moment the helper runs twice in one tenant (UniqueViolation, "
        "not the asserted result). Bind a unique name, e.g. VALUES (:id, :t, :n) with n=f'wf-{id}'.",
        _workflow_hardcoded_name,
    ),
]


def scan_text(text: str) -> list[str]:
    """Defect messages found in a test's source (empty = looks structurally sound)."""
    return [msg for msg, pred in DEFECT_PATTERNS if pred(text)]  # type: ignore[operator]


def scan_file(path: str | Path) -> list[str]:
    try:
        return scan_text(Path(path).read_text())
    except OSError:
        return []
