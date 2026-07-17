"""Governance policies for the scheduler: plan-budget caps + escalation blocking.

Pure decision functions — no I/O, no LLM — so they are deterministic and unit-testable.
The tool that builds a regulated platform must respect the same controls it enforces:
hard cost caps (design §12) and a human gate on consequential outcomes (design §11).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

from schemas import BacklogItem, ItemStatus, TaskResult, TaskStatus

T = TypeVar("T")


# --------------------------------------------------------------------------- #
# Plan budget (design §12 — bound Claude spend per batch run)
# --------------------------------------------------------------------------- #
def plan_budget_limit(config: dict) -> int | None:
    """Max items the scheduler may PLAN in one batch run (None = unlimited)."""
    budget = config.get("plan", {}).get("budget") or {}
    return budget.get("max_items_per_run")


def within_plan_budget(candidates: Sequence[T], limit: int | None) -> tuple[list[T], list[T]]:
    """Split ordered PLAN candidates into (to_plan, deferred) at the budget limit.

    limit None (or negative) = unlimited -> everything is planned, nothing deferred. The
    scheduler stops launching PLAN calls after `to_plan` and surfaces `deferred` instead of
    continuing silently.
    """
    if limit is None or limit < 0:
        return list(candidates), []
    return list(candidates[:limit]), list(candidates[limit:])


# --------------------------------------------------------------------------- #
# Escalation blocking (design §11 — route to a human instead of grinding)
# --------------------------------------------------------------------------- #
def escalation_count(results: Sequence[TaskResult]) -> int:
    """Number of distinct tasks currently in ESCALATED state (results are one-per-task)."""
    return sum(1 for r in results if r.status == TaskStatus.ESCALATED)


def escalation_threshold(config: dict) -> tuple[int, float]:
    """(max_absolute, max_ratio) from config.escalation, with design §11 defaults."""
    esc = config.get("escalation") or {}
    return int(esc.get("max_absolute", 3)), float(esc.get("max_ratio", 0.3))


def should_block_item(
    results: Sequence[TaskResult],
    total_tasks: int,
    *,
    max_absolute: int = 3,
    max_ratio: float = 0.3,
) -> bool:
    """True when an item has escalated enough tasks to warrant a human decision rather than
    continuing task-by-task escalation (design §11).

    Trips when escalated tasks reach `max_absolute` (absolute) OR `max_ratio` of the plan's
    total tasks — whichever comes first. Never trips on zero escalations.
    """
    n = escalation_count(results)
    if n == 0:
        return False
    if n >= max_absolute:
        return True
    return total_tasks > 0 and (n / total_tasks) >= max_ratio


# --------------------------------------------------------------------------- #
# Night batch dispatch (design §18 — "good night, have fun": unattended dispatch
# of an approved, planned backlog, bounded by hard ceilings and a circuit breaker)
# --------------------------------------------------------------------------- #
def night_limits(config: dict) -> dict:
    """Read config.night with design defaults. All ceilings bound one `pipe night` run."""
    n = config.get("night") or {}
    return {
        "max_items": int(n.get("max_items", 10)),
        "max_blocked": int(n.get("max_blocked", 3)),
        "max_consecutive_blocked": int(n.get("max_consecutive_blocked", 2)),
        "token_budget": n.get("token_budget"),  # None = unmetered
        "chain_review": bool(n.get("chain_review", True)),
        "require_approved": bool(n.get("require_approved", True)),
        "graph_mode": bool(n.get("graph_mode", False)),
    }


def select_dispatchable(
    items: Sequence[BacklogItem],
    approved: Callable[[BacklogItem], bool],
) -> tuple[list[BacklogItem], list[BacklogItem]]:
    """Split PLANNED+approved items into (dispatchable, deferred) for a night run.

    Dispatchable = PLANNED, approved, and every dependency already `done` AT NIGHT START.
    Night doesn't merge, so an item whose dependency is only completed later the same night
    can't see that code (it lives on an unmerged branch) — those land in `deferred` and wait
    for the human to merge, or for the next night. Order is backlog (id) order, kept stable.
    """
    done = {i.id for i in items if i.status == ItemStatus.DONE}
    candidates = [i for i in items if i.status == ItemStatus.PLANNED and approved(i)]
    dispatchable = [i for i in candidates if all(d in done for d in i.depends_on)]
    deferred = [i for i in candidates if i not in dispatchable]
    return dispatchable, deferred


def next_ready(
    candidates: Sequence[BacklogItem],
    completed: set[str],
    attempted: set[str],
) -> list[BacklogItem]:
    """Graph-mode readiness (design §18): candidates not yet attempted whose every dependency is
    in `completed`, in stable backlog order.

    Unlike `select_dispatchable` (one-shot, deps done *at night start*), this is recomputed after
    each item integrates. `completed` grows to include items merged into the integration branch
    *this night*, so a dependent unlocks the moment its deps' code lands — a topological walk of
    the whole graph in one run. A blocked/conflicted item is never added to `completed`, so its
    dependents never become ready and fall out as deferred.
    """
    return [
        i for i in candidates
        if i.id not in attempted and all(d in completed for d in i.depends_on)
    ]


def night_stop_reason(
    *, dispatched: int, blocked: int, consecutive_blocked: int, limits: dict
) -> str | None:
    """The circuit breaker: which ceiling (if any) says stop launching more items. Checked
    BEFORE dispatching the next item. Token budget is enforced separately (it needs the next
    item's estimate). None = keep going.

    In graph mode (§18) the block breakers are relaxed: a blocked item simply strands its
    dependents (they never become ready), so a few blocks don't warrant killing the whole run —
    the user opted for max coverage. Only `max_items` still caps a graph run.
    """
    if dispatched >= limits["max_items"]:
        return f"max_items ({limits['max_items']}) reached"
    if limits.get("graph_mode"):
        return None
    if blocked >= limits["max_blocked"]:
        return f"max_blocked ({limits['max_blocked']}) reached"
    if consecutive_blocked >= limits["max_consecutive_blocked"]:
        return f"{consecutive_blocked} consecutive blocks — systemic failure suspected"
    return None
