"""Tests for the living reference-doc upsert (refdoc.py)."""

from __future__ import annotations

from datetime import date

import refdoc
from schemas import (
    BacklogItem,
    Executor,
    Gate,
    ItemStatus,
    ItemType,
    Plan,
    Task,
    TaskResult,
    TaskStatus,
)

ITEM_ID = "ITEM-0009-Example"


def _cfg(tmp_path) -> dict:
    return {
        "paths": {"reference_doc": str(tmp_path / "ref.md")},
        "claude": {"model": "claude-test"},
        "backend": {"model": "local-test"},
    }


def _item(status: ItemStatus = ItemStatus.PLANNED, desc: str = "Body prose.") -> BacklogItem:
    return BacklogItem(
        id=ITEM_ID,
        title="Example item",
        type=ItemType.CODE,
        status=status,
        description=desc,
        updated=date(2026, 6, 21),
    )


def _plan() -> Plan:
    return Plan(
        backlog_ref=ITEM_ID,
        summary="s",
        branch="b",
        tasks=[
            Task(id="T1", title="first", target_files=["a.py"], instruction="i", gate=Gate(test="pytest")),
            Task(
                id="T2",
                title="second",
                depends_on=["T1"],
                target_files=["b.py"],
                instruction="i",
                gate=Gate(test="pytest"),
                executor=Executor.CLAUDE,
            ),
        ],
    )


def test_upsert_creates_file_with_index_row_and_section(tmp_path):
    cfg = _cfg(tmp_path)
    path = refdoc.upsert(_item(), _plan(), cfg)
    text = path.read_text()
    assert f"| {ITEM_ID} |" in text                       # index row
    assert f"<!-- item:{ITEM_ID}:start -->" in text       # section markers
    assert f"<!-- item:{ITEM_ID}:end -->" in text
    assert "### Tasks (2)" in text                          # task table rendered
    assert "Body prose." in text                            # description embedded


def test_upsert_is_idempotent(tmp_path):
    cfg = _cfg(tmp_path)
    first = refdoc.upsert(_item(), _plan(), cfg).read_text()
    second = refdoc.upsert(_item(), _plan(), cfg).read_text()
    assert first == second
    assert first.count(f"<!-- item:{ITEM_ID}:start -->") == 1  # no duplicate section


def test_replace_block_preserves_sibling_content(tmp_path):
    cfg = _cfg(tmp_path)
    path = refdoc.upsert(_item(), _plan(), cfg)
    path.write_text(path.read_text() + "\n<!-- HAND-WRITTEN -->\n")
    refdoc.upsert(_item(desc="Updated body."), _plan(), cfg)
    text = path.read_text()
    assert "<!-- HAND-WRITTEN -->" in text                  # surrounding prose survives
    assert "Updated body." in text                          # block was regenerated
    assert text.count(f"<!-- item:{ITEM_ID}:start -->") == 1


def test_index_row_updates_in_place(tmp_path):
    cfg = _cfg(tmp_path)
    refdoc.upsert(_item(status=ItemStatus.PLANNED), _plan(), cfg)
    results = [TaskResult(task_id="T1", status=TaskStatus.PASSED, attempts=1, commit="abc1234")]
    path = refdoc.upsert(_item(status=ItemStatus.DONE), _plan(), cfg, results=results)
    text = path.read_text()
    rows = [ln for ln in text.splitlines() if ln.startswith(f"| {ITEM_ID} |")]
    assert len(rows) == 1                                   # one row, updated not appended
    assert "done" in rows[0]
    assert "passed" in text                                 # result status reflected in task table


def test_index_row_only_when_no_plan(tmp_path):
    cfg = _cfg(tmp_path)
    path = refdoc.upsert(_item(status=ItemStatus.READY), None, cfg)
    text = path.read_text()
    assert f"| {ITEM_ID} |" in text                         # index row present
    assert f"<!-- item:{ITEM_ID}:start -->" not in text     # but no full section
