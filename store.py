"""Backlog + run persistence. This is deterministic plumbing (implemented), not an LLM stage.

Backlog items are markdown files with YAML frontmatter (design §14); runs are JSON
directories under runs/ (design §6). Keeping the on-disk format tracker-round-trippable
is what makes the Phase B cutover a migration rather than a rewrite.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import yaml
from schemas import BacklogItem, Plan, TaskResult

_FRONTMATTER_DELIM = "---"


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_config(path: str | Path | None = None) -> dict:
    # Resolve order: explicit arg -> $PIPELINE_CONFIG -> ./config.yaml (repo root) ->
    # config.yaml next to this module (works when vendored into a target repo as .pipeline/).
    import os

    candidates = [
        path,
        os.environ.get("PIPELINE_CONFIG"),
        "config.yaml",
        Path(__file__).with_name("config.yaml"),
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return yaml.safe_load(Path(cand).read_text())
    raise FileNotFoundError(
        "config.yaml not found (set $PIPELINE_CONFIG or run from the repo root)"
    )


# --------------------------------------------------------------------------- #
# Backlog items  (markdown + YAML frontmatter)
# --------------------------------------------------------------------------- #
def parse_item(text: str) -> BacklogItem:
    """Parse a `---\\n<yaml>\\n---\\n<body>` backlog file into a BacklogItem."""
    if not text.lstrip().startswith(_FRONTMATTER_DELIM):
        raise ValueError("backlog file must start with a YAML frontmatter block")
    _, fm, body = text.split(_FRONTMATTER_DELIM, 2)
    data = yaml.safe_load(fm) or {}
    data["description"] = body.strip()
    return BacklogItem.model_validate(data)


def dump_item(item: BacklogItem) -> str:
    """Serialize back to frontmatter + body (round-trips for tracker export)."""
    data = item.model_dump(mode="json", exclude={"description"}, exclude_none=True)
    fm = yaml.safe_dump(data, sort_keys=False).strip()
    return f"{_FRONTMATTER_DELIM}\n{fm}\n{_FRONTMATTER_DELIM}\n\n{item.description}\n"


def load_backlog(backlog_dir: str | Path) -> list[BacklogItem]:
    items = [parse_item(p.read_text()) for p in sorted(Path(backlog_dir).glob("*.md"))]
    return items


def save_item(item: BacklogItem, backlog_dir: str | Path) -> Path:
    path = Path(backlog_dir) / f"{item.id}.md"
    path.write_text(dump_item(item))
    return path


def delete_item(item_id: str, backlog_dir: str | Path) -> bool:
    """Hard-delete the item's markdown file. Returns True if a file was removed."""
    path = Path(backlog_dir) / f"{item_id}.md"
    if path.exists():
        path.unlink()
        return True
    return False


def ready_items(items: list[BacklogItem]) -> list[BacklogItem]:
    """Items whose dependencies are all `done` — candidates for PLAN/dispatch (design §14)."""
    done = {i.id for i in items if i.status.value == "done"}
    return [i for i in items if all(d in done for d in i.depends_on)]


# --------------------------------------------------------------------------- #
# Runs  (JSON artifacts -> resumable + auditable, feed §16 metrics)
# --------------------------------------------------------------------------- #
def save_plan(plan: Plan, runs_dir: str | Path) -> Path:
    run = Path(runs_dir) / f"run-{plan.backlog_ref}"
    run.mkdir(parents=True, exist_ok=True)
    path = run / "plan.json"
    path.write_text(plan.model_dump_json(indent=2))
    return path


def save_result(result: TaskResult, run_id: str, runs_dir: str | Path) -> Path:
    run = Path(runs_dir) / f"run-{run_id}"
    run.mkdir(parents=True, exist_ok=True)
    path = run / f"result-{result.task_id}.json"
    path.write_text(result.model_dump_json(indent=2))
    return path


def append_event(event_dict: dict, run_id: str, runs_dir: str | Path) -> None:
    run = Path(runs_dir) / f"run-{run_id}"
    run.mkdir(parents=True, exist_ok=True)
    with (run / "events.jsonl").open("a") as f:
        f.write(json.dumps(event_dict, default=str) + "\n")


# --------------------------------------------------------------------------- #
# Plan approval (the "planned AND reviewed" gate that `pipe night` dispatches on)
# --------------------------------------------------------------------------- #
def plan_sha(item_id: str, runs_dir: str | Path) -> str | None:
    """SHA-256 of the item's plan.json, or None if there is no plan. Binds an approval to the
    EXACT plan bytes — re-planning changes the hash and silently invalidates the approval."""
    p = Path(runs_dir) / f"run-{item_id}" / "plan.json"
    if not p.exists():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def approve_plan(item_id: str, runs_dir: str | Path, approver: str) -> Path:
    """Record human approval of the current plan as `runs/<id>/plan.approved` (design §10/§14).
    This is the deliberate act that makes an item eligible for unattended `pipe night` dispatch."""
    sha = plan_sha(item_id, runs_dir)
    if sha is None:
        raise FileNotFoundError(f"no plan.json for {item_id} to approve")
    path = Path(runs_dir) / f"run-{item_id}" / "plan.approved"
    path.write_text(
        json.dumps(
            {"approver": approver, "date": date.today().isoformat(), "plan_sha": sha}, indent=2
        )
    )
    return path


def plan_approved(item_id: str, runs_dir: str | Path) -> bool:
    """True only if an approval sentinel exists AND still matches the current plan.json hash."""
    path = Path(runs_dir) / f"run-{item_id}" / "plan.approved"
    if not path.exists():
        return False
    try:
        recorded = json.loads(path.read_text()).get("plan_sha")
    except (json.JSONDecodeError, OSError):
        return False
    return recorded is not None and recorded == plan_sha(item_id, runs_dir)
