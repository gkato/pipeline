"""Deterministic acceptance check for a planning campaign: are the target backlog
items night-dispatchable (design §18)?

For every item in the range this verifies, without any LLM involvement:
  - backlog status is `planned` and size_tasks matches the plan
  - plan.json exists, validates against schemas.Plan, and topo_order() holds
  - every task has target_files, at least one gate, and a test_file whose staged
    RED copy exists under runs/<id>/staged/<test_file>
  - every LOCAL task fits the envelope (est_output_tokens <= output_tokens_min)
  - a plan.approved sentinel exists and still matches the plan.json hash

Usage: .pipeline/.venv/bin/python .pipeline/check_night_ready.py [first last]
       (defaults to items 8..35)
Exit 0 only when every item passes.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import store  # noqa: E402
from schemas import ItemStatus, Plan  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def check_item(item, runs_dir: Path, output_cap: int) -> list[str]:
    probs: list[str] = []
    if item.status != ItemStatus.PLANNED:
        probs.append(f"status={item.status.value} (want planned)")

    plan_path = runs_dir / f"run-{item.id}" / "plan.json"
    if not plan_path.exists():
        probs.append("plan.json missing")
        return probs

    try:
        plan = Plan.model_validate_json(plan_path.read_text())
    except Exception as e:  # pydantic ValidationError or bad JSON
        probs.append(f"plan.json invalid: {e}")
        return probs

    if plan.backlog_ref != item.id:
        probs.append(f"backlog_ref={plan.backlog_ref!r} != {item.id!r}")
    if not plan.summary.strip():
        probs.append("empty plan summary")
    if not plan.tasks:
        probs.append("plan has no tasks")
    try:
        plan.topo_order()
    except ValueError as e:
        probs.append(str(e))

    for t in plan.tasks:
        if not t.target_files:
            probs.append(f"{t.id}: no target_files")
        if not t.gate.applicable():
            probs.append(f"{t.id}: no applicable gates")
        if t.envelope_applies() and not t.fits_envelope(output_cap):
            probs.append(f"{t.id}: est_output_tokens={t.est_output_tokens} > {output_cap}")
        if not t.test_file:
            probs.append(f"{t.id}: no test_file")
        else:
            staged = runs_dir / f"run-{item.id}" / "staged" / t.test_file
            if not staged.is_file() or not staged.read_text().strip():
                probs.append(f"{t.id}: staged test missing/empty ({t.test_file})")

    if item.size_tasks != len(plan.tasks):
        probs.append(f"size_tasks={item.size_tasks} != {len(plan.tasks)} tasks")
    if not store.plan_approved(item.id, runs_dir):
        probs.append("plan.approved missing or stale (re-approve after any plan edit)")
    return probs


def main() -> int:
    first, last = (int(sys.argv[1]), int(sys.argv[2])) if len(sys.argv) == 3 else (8, 35)
    config = store.load_config(ROOT / ".pipeline" / "config.yaml")
    runs_dir = ROOT / config["paths"]["runs_dir"]
    backlog = store.load_backlog(ROOT / config["paths"]["backlog_dir"])
    output_cap = int(config["envelope"]["output_tokens_min"])

    failures: list[tuple[str, list[str]]] = []
    for n in range(first, last + 1):
        prefix = f"ITEM-{n:04d}"
        item = next((i for i in backlog if i.id.startswith(prefix)), None)
        if item is None:
            failures.append((prefix, ["backlog item missing"]))
            continue
        probs = check_item(item, runs_dir, output_cap)
        if probs:
            failures.append((item.id, probs))
        else:
            print(f"PASS {item.id}")

    if failures:
        print()
        for iid, probs in failures:
            print(f"FAIL {iid}")
            for p in probs:
                print(f"  - {p}")
        print(f"\n{len(failures)} of {last - first + 1} items NOT night-ready")
        return 1
    print(f"\nALL {last - first + 1} ITEMS NIGHT-READY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
