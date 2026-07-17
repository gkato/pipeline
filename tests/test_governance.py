"""Governance controls: plan-budget cap (§12), escalation blocking (§11), and TaskResult
provenance stamping (§16). Pure-policy unit tests plus the two integration seams (cmd_run
blocking, plan_batch budget) driven with fakes — no live backend."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import cli
import coder
import policy
import worktree
from orchestrator import plan_batch
from schemas import (
    BacklogItem,
    Executor,
    Gate,
    ItemStatus,
    Plan,
    Task,
    TaskResult,
    TaskStatus,
)


# --------------------------------------------------------------------------- #
# Pure policy
# --------------------------------------------------------------------------- #
def test_within_plan_budget_splits_at_limit() -> None:
    items = ["a", "b", "c", "d"]
    assert policy.within_plan_budget(items, 2) == (["a", "b"], ["c", "d"])
    assert policy.within_plan_budget(items, None) == (items, [])  # unlimited
    assert policy.within_plan_budget(items, 0) == ([], items)     # nothing planned
    assert policy.within_plan_budget(items, 10) == (items, [])    # limit above count


def test_plan_budget_limit_and_threshold_read_config() -> None:
    assert policy.plan_budget_limit({"plan": {"budget": {"max_items_per_run": 7}}}) == 7
    assert policy.plan_budget_limit({}) is None
    assert policy.escalation_threshold({}) == (3, 0.3)  # defaults
    assert policy.escalation_threshold({"escalation": {"max_absolute": 5, "max_ratio": 0.5}}) == (
        5,
        0.5,
    )


def _results(*statuses: TaskStatus) -> list[TaskResult]:
    return [TaskResult(task_id=f"T{i}", status=s, attempts=1) for i, s in enumerate(statuses)]


def test_should_block_item() -> None:
    P, E = TaskStatus.PASSED, TaskStatus.ESCALATED
    # zero escalations never blocks
    assert policy.should_block_item(_results(P, P, P), 3) is False
    # absolute threshold: 3 escalated tasks
    assert policy.should_block_item(_results(E, E, E, P, P), 5) is True
    # ratio threshold: 1 of 2 = 50% >= 30%
    assert policy.should_block_item(_results(E, P), 2) is True
    # under both bounds: 1 of 10 = 10% < 30% and < 3 absolute
    assert policy.should_block_item(_results(E, P, P, P, P, P, P, P, P, P), 10) is False


# --------------------------------------------------------------------------- #
# Provenance stamping (every result, not just escalated/Claude)
# --------------------------------------------------------------------------- #
class _FakeClient:
    def __init__(self, response: str) -> None:
        self.response = response

    def complete(self, prompt: str) -> str:
        return self.response


def _repo(tmp: Path) -> Path:
    subprocess.run(["git", "-C", str(tmp), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp), "config", "user.email", "t@e.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp), "config", "user.name", "T"], check=True, capture_output=True)
    (tmp / "seed").write_text("x")
    subprocess.run(["git", "-C", str(tmp), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(tmp), "commit", "-m", "init"], check=True, capture_output=True)
    return tmp


def test_code_task_stamps_provenance_on_passed_result(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    config = {
        "coder": {"max_attempts": 2},
        "git": {"one_commit_per_task": True},
        "backend": {"model": "qwen-coder-27b", "base_url": "http://localhost:8000/v1"},
    }
    task = Task(
        id="T1",
        title="demo",
        target_files=["a.py"],
        test_file="t.py",
        instruction="make DONE",
        gate=Gate(test="grep -q DONE a.py"),
        executor=Executor.LOCAL,
    )
    good = "# file: a.py\n```python\nVALUE = 'DONE'\n```\n"
    result = coder.code_task(task, config, cwd=str(repo), client=_FakeClient(good))

    assert result.status == TaskStatus.PASSED
    assert result.executor == Executor.LOCAL
    assert result.model == "qwen-coder-27b"
    assert result.backend == "http://localhost:8000/v1"


# --------------------------------------------------------------------------- #
# cmd_run blocks the item once escalations exceed the threshold
# --------------------------------------------------------------------------- #
def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def test_cmd_run_blocks_when_escalations_exceed_threshold(tmp_path, monkeypatch) -> None:
    config = {
        "paths": {
            "backlog_dir": str(tmp_path / "backlog"),
            "runs_dir": str(tmp_path / "runs"),
            "reference_doc": str(tmp_path / "ref.md"),
        },
        "git": {"one_commit_per_task": True},
    }
    plan = {
        "backlog_ref": "ITEM-9998-B",
        "summary": "s",
        "branch": "b",
        "tasks": [
            {"id": "T1", "title": "t1", "target_files": ["a.py"], "instruction": "i",
             "gate": {"test": "true"}, "executor": "local"},
            {"id": "T2", "title": "t2", "target_files": ["b.py"], "instruction": "i",
             "gate": {"test": "true"}, "executor": "local"},
        ],
    }
    _write(tmp_path / "runs" / "run-ITEM-9998-B" / "plan.json", json.dumps(plan))
    _write(
        tmp_path / "backlog" / "ITEM-9998-B.md",
        "---\nid: ITEM-9998-B\ntitle: t\ntype: code\nstatus: coding\n---\nbody\n",
    )

    def escalate(task, cfg, **kw):
        return TaskResult(task_id=task.id, status=TaskStatus.ESCALATED, attempts=3)

    monkeypatch.setattr(coder, "code_task", escalate)
    monkeypatch.setattr(cli.refdoc, "upsert", lambda *a, **k: Path("x"))
    monkeypatch.setattr(worktree, "prepare", lambda *a, **k: tmp_path)
    monkeypatch.setattr(worktree, "push", lambda *a, **k: None)

    args = SimpleNamespace(id="ITEM-9998-B", task=None, force=False)
    monkeypatch.setattr(worktree, "prepare", lambda *a, **k: tmp_path)
    monkeypatch.setattr(worktree, "push", lambda *a, **k: None)
    rc = cli.cmd_run(args, config)

    assert rc == 1
    item = {i.id: i for i in cli.store.load_backlog(config["paths"]["backlog_dir"])}["ITEM-9998-B"]
    assert item.status == ItemStatus.BLOCKED  # 2/2 escalated = 100% >= 30%


def test_cmd_run_codes_in_worktree_cwd_and_pushes(tmp_path, monkeypatch) -> None:
    config = {
        "paths": {
            "backlog_dir": str(tmp_path / "backlog"),
            "runs_dir": str(tmp_path / "runs"),
            "reference_doc": str(tmp_path / "ref.md"),
        },
        "git": {"one_commit_per_task": True},
    }
    plan = {
        "backlog_ref": "ITEM-9997-W", "summary": "s", "branch": "feat/w",
        "tasks": [{"id": "T1", "title": "t1", "target_files": ["a.py"], "instruction": "i",
                   "gate": {"test": "true"}, "executor": "local"}],
    }
    _write(tmp_path / "runs" / "run-ITEM-9997-W" / "plan.json", json.dumps(plan))
    _write(tmp_path / "backlog" / "ITEM-9997-W.md",
           "---\nid: ITEM-9997-W\ntitle: t\ntype: infra\nstatus: coding\n---\nb\n")

    wt = tmp_path / "wt"
    wt.mkdir()
    monkeypatch.setattr(worktree, "prepare", lambda root, cfg, item_id, branch, base=None: wt)
    pushed: list[tuple[str, str]] = []
    monkeypatch.setattr(worktree, "push", lambda w, b: pushed.append((str(w), b)))
    monkeypatch.setattr(cli.refdoc, "upsert", lambda *a, **k: Path("x"))

    seen_cwd: list[str | None] = []

    def spy(task, cfg, *, cwd=None, **k):
        seen_cwd.append(cwd)
        return TaskResult(task_id=task.id, status=TaskStatus.PASSED, attempts=1, commit="abc")

    monkeypatch.setattr(coder, "code_task", spy)

    cli.cmd_run(SimpleNamespace(id="ITEM-9997-W", task=None, force=False), config)

    assert seen_cwd == [str(wt)]          # coded in the worktree, not "."
    assert pushed == [(str(wt), "feat/w")]  # branch pushed after the loop


# --------------------------------------------------------------------------- #
# plan_batch stops launching PLAN calls at the budget
# --------------------------------------------------------------------------- #
def test_plan_batch_stops_at_budget(tmp_path, capsys) -> None:
    config = {
        "paths": {
            "backlog_dir": str(tmp_path / "backlog"),
            "runs_dir": str(tmp_path / "runs"),
            "reference_doc": str(tmp_path / "ref.md"),
        },
        "plan": {"budget": {"max_items_per_run": 2}},
    }
    (tmp_path / "backlog").mkdir(parents=True)
    items = [
        BacklogItem(id=f"ITEM-000{n}-X", title=f"item {n}", status=ItemStatus.READY)
        for n in range(3)
    ]
    calls: list[str] = []

    def fake_plan(item, cfg):
        calls.append(item.id)
        return Plan(
            backlog_ref=item.id,
            summary="s",
            branch="b",
            tasks=[Task(id="T1", title="t", target_files=["a.py"], instruction="i", gate=Gate())],
        )

    planned, deferred = plan_batch(config, plan_fn=fake_plan, items=items)

    assert calls == ["ITEM-0000-X", "ITEM-0001-X"]  # PLAN launched only twice
    assert planned == ["ITEM-0000-X", "ITEM-0001-X"]
    assert [i.id for i in deferred] == ["ITEM-0002-X"]
    assert "budget exhausted" in capsys.readouterr().out
