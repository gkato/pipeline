"""State machine that ties the stages together (design §5, §14).

STUB (per-item): planner/coder/reviewer are stubs until M1/M2, so `run_item` raises
NotImplementedError at the first LLM stage — expected; M0 is performed by hand. The batch
scheduler (`plan_batch`) and its governance controls (plan budget §12, escalation blocking
§11) are real and enforced regardless of whether the LLM stages are wired.
"""

from __future__ import annotations

import coder
import planner
import policy
import refdoc
import reviewer
import store
from schemas import BacklogItem, ItemStatus, Plan, TaskResult


def run_item(item: BacklogItem, config: dict) -> None:
    """Drive one backlog item through PLAN -> CODE -> GATE -> REVIEW -> PR.

    Non-code items (spec/spike) are routed to the doc/human track and never enter the
    coder loop (design §14). Code/infra/eval items run the full loop below.
    """
    runs_dir = config["paths"]["runs_dir"]

    if not item.is_code_track():
        # spec/spike: Claude drafts an artifact, human signs off. No local-model loop.
        raise NotImplementedError("M2: doc/human track for non-code items (design §14).")

    # 1. PLAN (+ write failing tests) — Claude
    plan = planner.plan_feature(item, config)
    store.save_plan(plan, runs_dir)
    item.size_tasks = len(plan.tasks)
    item.status = ItemStatus.PLANNED
    refdoc.upsert(item, plan, config)  # documented side-effect (design §14)
    item.status = ItemStatus.CODING

    # 2-4. DISPATCH -> CODE -> GATE, per task in dependency order
    results: list[TaskResult] = []
    max_abs, max_ratio = policy.escalation_threshold(config)
    for task in plan.topo_order():
        result = coder.code_task(task, config)
        store.save_result(result, item.id, runs_dir)
        results.append(result)
        refdoc.upsert(item, plan, config, results=results)
        # Route to a human once escalations cross the threshold, instead of grinding
        # task-by-task (design §11 — the platform HITL gate applied to the tool itself).
        if policy.should_block_item(
            results, len(plan.tasks), max_absolute=max_abs, max_ratio=max_ratio
        ):
            item.status = ItemStatus.BLOCKED
            refdoc.upsert(item, plan, config, results=results)
            return

    # 5-6. REVIEW + PR — Claude (compliance-first), human is final gate
    item.status = ItemStatus.REVIEW
    reviewer.review_and_pr(plan, config)
    item.status = ItemStatus.DONE
    refdoc.upsert(item, plan, config, results=results)


def plan_batch(
    config: dict,
    *,
    plan_fn=None,
    items: list[BacklogItem] | None = None,
) -> tuple[list[str], list[BacklogItem]]:
    """PLAN the READY queue up to the plan budget, then stop (design §12).

    Returns (planned_ids, deferred_items). `deferred_items` are READY items the budget cut
    off — surfaced so the caller reports "budget exhausted" rather than continuing silently.
    `plan_fn`/`items` are injectable for testing; they default to the real planner + backlog.
    """
    plan_fn = plan_fn or planner.plan_feature
    if items is None:
        items = store.load_backlog(config["paths"]["backlog_dir"])

    candidates = [i for i in store.ready_items(items) if i.status == ItemStatus.READY]
    limit = policy.plan_budget_limit(config)
    to_plan, deferred = policy.within_plan_budget(candidates, limit)

    planned: list[str] = []
    for item in to_plan:
        try:
            plan: Plan = plan_fn(item, config)
        except NotImplementedError:
            print("PLAN is stubbed (M2) — do M0 by hand; the budget selection still applies.")
            break
        store.save_plan(plan, config["paths"]["runs_dir"])
        item.size_tasks = len(plan.tasks)
        item.status = ItemStatus.PLANNED
        store.save_item(item, config["paths"]["backlog_dir"])
        planned.append(item.id)
        print(f"planned {item.id}: {len(plan.tasks)} task(s)")

    if deferred:
        ids = ", ".join(i.id for i in deferred)
        print(
            f"budget exhausted (max {limit} PLAN/run): {len(deferred)} ready item(s) "
            f"still awaiting PLAN: {ids}"
        )
    return planned, deferred


def main() -> None:
    config = store.load_config()
    planned, deferred = plan_batch(config)
    if not planned and not deferred:
        print("No READY items with satisfied dependencies. Nothing to do.")


if __name__ == "__main__":
    main()
