"""plan-review: deterministic HTML render (Mermaid DAG + task table + sizing) and the thin,
pinned annotator invocation. No live lavish/Node — the subprocess call is driven with a fake
runner. The command is exercised in --render-only mode so it never launches a browser."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import cli
import plan_review
import pytest
import worktree
from schemas import Executor, Gate, Plan, Task, TaskResult, TaskStatus

CONFIG = {"envelope": {"output_tokens_min": 4000}, "plan_review": {"version": "0.1.36"}}


def _plan(*tasks: Task) -> Plan:
    return Plan(backlog_ref="ITEM-1234-X", summary="do a thing", branch="feat/x", tasks=list(tasks))


def _task(tid: str, *, executor=Executor.LOCAL, deps=None, tokens=1200) -> Task:
    return Task(
        id=tid,
        title=f"task {tid}",
        depends_on=deps or [],
        target_files=[f"{tid}.py"],
        instruction="do it",
        gate=Gate(test="true"),
        executor=executor,
        est_output_tokens=tokens,
    )


# --------------------------------------------------------------------------- #
# render (the substantive, deterministic part)
# --------------------------------------------------------------------------- #
def test_render_contains_dag_tasks_and_pinned_mermaid() -> None:
    plan = _plan(_task("T1"), _task("T2", executor=Executor.CLAUDE, deps=["T1"]))
    out = plan_review.render_plan_html(plan, None, CONFIG)

    assert out.startswith("<!doctype html>")
    assert "flowchart TD" in out
    assert "T1 --> T2" in out          # dependency edge rendered
    assert "task T1" in out and "task T2" in out
    assert "local" in out and "claude" in out
    assert "mermaid@11" in out         # pinned CDN major
    assert ">2<" in out                # critical-path depth = 2


def test_render_flags_tasks_over_envelope() -> None:
    plan = _plan(_task("T1", tokens=9000))  # local task well over the 4000 cap
    out = plan_review.render_plan_html(plan, None, CONFIG)
    assert "⚠" in out
    assert "over" in out

    # a claude task is not bound by the envelope, so no warning even when large
    plan2 = _plan(_task("T1", executor=Executor.CLAUDE, tokens=9000))
    assert "⚠" not in plan_review.render_plan_html(plan2, None, CONFIG)


# --------------------------------------------------------------------------- #
# open_review (thin, pinned subprocess wrapper)
# --------------------------------------------------------------------------- #
def test_open_review_uses_pinned_version() -> None:
    calls: list[list[str]] = []
    plan_review.open_review("/tmp/x.html", CONFIG, runner=lambda argv, **k: calls.append(argv))

    assert calls == [["npx", "--yes", "lavish-axi@0.1.36", "/tmp/x.html"]]


def test_open_review_rejects_unknown_tool() -> None:
    with pytest.raises(NotImplementedError):
        plan_review.open_review("/tmp/x.html", {"plan_review": {"tool": "figma"}})


# --------------------------------------------------------------------------- #
# stop_review (teardown — never leave the lavish server running)
# --------------------------------------------------------------------------- #
def test_stop_review_ends_session_then_stops_server() -> None:
    calls: list[list[str]] = []
    plan_review.stop_review("/tmp/x.html", CONFIG, runner=lambda argv, **k: calls.append(argv))

    assert calls == [
        ["npx", "--yes", "lavish-axi@0.1.36", "end", "/tmp/x.html"],
        ["npx", "--yes", "lavish-axi@0.1.36", "stop"],
    ]


def test_stop_review_noop_for_unknown_tool() -> None:
    calls: list[list[str]] = []
    plan_review.stop_review("/tmp/x.html", {"plan_review": {"tool": "figma"}},
                            runner=lambda argv, **k: calls.append(argv))
    assert calls == []


def test_stop_review_tolerates_missing_npx() -> None:
    def boom(argv, **k):
        raise FileNotFoundError("npx")

    plan_review.stop_review("/tmp/x.html", CONFIG, runner=boom)  # must not raise


# --------------------------------------------------------------------------- #
# cmd_plan_review
# --------------------------------------------------------------------------- #
def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


PLAN_JSON = {
    "backlog_ref": "ITEM-1234-X",
    "summary": "s",
    "branch": "b",
    "tasks": [
        {"id": "T1", "title": "t1", "target_files": ["a.py"], "instruction": "i",
         "gate": {"test": "true"}, "executor": "local"}
    ],
}


def test_cmd_plan_review_render_only_does_not_launch(tmp_path, monkeypatch) -> None:
    config = {
        "paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs")},
        "envelope": {"output_tokens_min": 4000},
        "plan_review": {"tool": "lavish", "version": "0.1.36"},
    }
    _write(tmp_path / "runs" / "run-ITEM-1234-X" / "plan.json", json.dumps(PLAN_JSON))
    (tmp_path / "backlog").mkdir(parents=True)

    launched: list[str] = []
    monkeypatch.setattr(plan_review, "open_review", lambda *a, **k: launched.append("x"))

    args = SimpleNamespace(id="ITEM-1234-X", render_only=True, stop=False)
    rc = cli.cmd_plan_review(args, config)

    assert rc == 0
    assert (tmp_path / "runs" / "run-ITEM-1234-X" / "plan-review.html").exists()
    assert launched == []  # --render-only must not open the annotator


def test_cmd_plan_review_launches_annotator_by_default(tmp_path, monkeypatch) -> None:
    config = {
        "paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs")},
        "plan_review": {"tool": "lavish", "version": "0.1.36"},
    }
    _write(tmp_path / "runs" / "run-ITEM-1234-X" / "plan.json", json.dumps(PLAN_JSON))
    (tmp_path / "backlog").mkdir(parents=True)

    launched: list[str] = []
    monkeypatch.setattr(plan_review, "open_review", lambda path, cfg, **k: launched.append(path))

    args = SimpleNamespace(id="ITEM-1234-X", render_only=False, stop=False)
    rc = cli.cmd_plan_review(args, config)

    assert rc == 0
    assert launched and launched[0].endswith("plan-review.html")


def test_cmd_plan_review_no_plan(tmp_path) -> None:
    config = {"paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs")}}
    (tmp_path / "backlog").mkdir(parents=True)
    args = SimpleNamespace(id="ITEM-NONE", render_only=True, stop=False)
    assert cli.cmd_plan_review(args, config) == 1


def test_cmd_plan_review_stop_flag_tears_down_without_rendering(tmp_path, monkeypatch) -> None:
    config = {"paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs")}}
    stopped: list[str] = []
    monkeypatch.setattr(plan_review, "stop_review", lambda path, cfg, **k: stopped.append(path))

    args = SimpleNamespace(id="ITEM-1234-X", render_only=False, stop=True)
    rc = cli.cmd_plan_review(args, config)

    assert rc == 0
    assert stopped and stopped[0].endswith("plan-review.html")
    # no plan needed and no HTML written on --stop
    assert not (tmp_path / "runs" / "run-ITEM-1234-X" / "plan-review.html").exists()


def _run_config(tmp_path) -> dict:
    return {
        "paths": {
            "backlog_dir": str(tmp_path / "backlog"),
            "runs_dir": str(tmp_path / "runs"),
            "reference_doc": str(tmp_path / "ref.md"),
        },
        "git": {"one_commit_per_task": True},
    }


def _setup_run(tmp_path):
    run = tmp_path / "runs" / "run-ITEM-1234-X"
    _write(run / "plan.json", json.dumps(PLAN_JSON))
    _write(
        tmp_path / "backlog" / "ITEM-1234-X.md",
        "---\nid: ITEM-1234-X\ntitle: t\ntype: infra\nstatus: coding\n---\nbody\n",
    )
    return run


def test_cmd_run_tears_down_review_when_html_exists(tmp_path, monkeypatch) -> None:
    import coder

    run = _setup_run(tmp_path)
    _write(run / "plan-review.html", "<html></html>")  # a review was opened
    monkeypatch.setattr(
        coder, "code_task",
        lambda task, cfg, **k: TaskResult(task_id=task.id, status=TaskStatus.PASSED, attempts=1, commit="abc"),
    )
    monkeypatch.setattr(cli.refdoc, "upsert", lambda *a, **k: __import__("pathlib").Path("x"))
    monkeypatch.setattr(worktree, "prepare", lambda *a, **k: tmp_path)
    monkeypatch.setattr(worktree, "push", lambda *a, **k: None)
    stopped: list[str] = []
    monkeypatch.setattr(plan_review, "stop_review", lambda path, cfg, **k: stopped.append(path))

    cli.cmd_run(SimpleNamespace(id="ITEM-1234-X", task=None, force=False), _run_config(tmp_path))
    assert stopped and stopped[0].endswith("plan-review.html")


def test_cmd_run_skips_teardown_when_no_review(tmp_path, monkeypatch) -> None:
    import coder

    _setup_run(tmp_path)  # no plan-review.html written
    monkeypatch.setattr(
        coder, "code_task",
        lambda task, cfg, **k: TaskResult(task_id=task.id, status=TaskStatus.PASSED, attempts=1, commit="abc"),
    )
    monkeypatch.setattr(cli.refdoc, "upsert", lambda *a, **k: __import__("pathlib").Path("x"))
    monkeypatch.setattr(worktree, "prepare", lambda *a, **k: tmp_path)
    monkeypatch.setattr(worktree, "push", lambda *a, **k: None)
    stopped: list[str] = []
    monkeypatch.setattr(plan_review, "stop_review", lambda path, cfg, **k: stopped.append(path))

    cli.cmd_run(SimpleNamespace(id="ITEM-1234-X", task=None, force=False), _run_config(tmp_path))
    assert stopped == []  # nothing to tear down
