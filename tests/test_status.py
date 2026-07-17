"""Live run status + per-task/item timing (the two harness features)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cli
import status
from schemas import Executor, Gate, Task, TaskResult, TaskStatus


def test_status_update_merges_and_reads(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    status.update(runs, run="R1", phase="dispatch", item="ITEM-A")
    status.update(runs, task="T1", phase="coding")  # merge, not overwrite
    st = status.read(runs)
    assert st["run"] == "R1" and st["item"] == "ITEM-A"  # preserved from first call
    assert st["task"] == "T1" and st["phase"] == "coding"  # updated
    assert "updated" in st  # timestamped


def test_status_read_empty_when_none(tmp_path: Path) -> None:
    assert status.read(tmp_path / "runs") == {}


def test_status_update_never_raises(tmp_path: Path) -> None:
    # a status write must never break dispatch — even on a bad path it swallows the error
    status.update("/nonexistent/\x00/dir", phase="x")  # no exception


def test_cmd_status_prints_live(tmp_path: Path, capsys) -> None:
    runs = tmp_path / "runs"
    status.update(runs, run="20260707T1", phase="coding", item="ITEM-0008", task="T3",
                  executor="local", integrated=1, blocked=0, attempted=2, total=29)
    cli.cmd_status(SimpleNamespace(), {"paths": {"runs_dir": str(runs)}})
    out = capsys.readouterr().out
    assert "RUNNING" in out and "ITEM-0008" in out and "T3" in out and "integrated=1" in out


def test_taskresult_carries_duration() -> None:
    r = TaskResult(task_id="T1", status=TaskStatus.PASSED, attempts=1, duration_s=12.3)
    assert r.duration_s == 12.3
    # round-trips through JSON persistence
    assert TaskResult.model_validate_json(r.model_dump_json()).duration_s == 12.3


def test_night_journal_shows_durations(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    summary = {
        "started": "20260707T2", "mode": "graph", "stop_reason": "graph drained", "tokens": 100,
        "integration_branch": "night/x", "integration_pr": None, "blocked": 0,
        "duration_s": 942.5,
        "items": [{"id": "ITEM-0007", "status": "done", "duration_s": 61.2, "pr_url": None}],
        "deferred": [],
    }
    run = cli._write_night_journal(runs, summary)
    md = (run / "summary.md").read_text()
    assert "total wall-clock: **942.5s**" in md and "61.2s" in md and "duration" in md


def test_status_reflects_claude_escalation(tmp_path, monkeypatch) -> None:
    """When a local task escalates, status must show the ACTUAL executor (claude), not a stale
    [local] — otherwise `pipe status` says [local] while the local model sits idle."""
    import coder
    repo = tmp_path
    (repo / "seed").write_text("x")
    import subprocess as sp
    for a in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"],
              ["add", "-A"], ["commit", "-m", "i"]):
        sp.run(["git", "-C", str(repo), *a], capture_output=True)
    runs = tmp_path / "runs"
    monkeypatch.setattr(coder, "build_client",
                        lambda cfg: type("C", (), {"complete": lambda s, p: "# file: a.py\n```\nX='no'\n```"})())
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: True)
    monkeypatch.setattr(coder, "build_claude_client",
                        lambda cfg, cwd=None: type("C", (), {"complete": lambda s, p: "# file: a.py\n```\nVALUE='DONE'\n```"})())
    from schemas import Executor, Gate, Task
    task = Task(id="T9", title="d", target_files=["a.py"], context_files=[], test_file="t.py",
                instruction="i", gate=Gate(test="grep -q DONE a.py"), executor=Executor.LOCAL)
    cfg = {"coder": {"max_attempts": 1, "escalate_to_claude": True, "claude_max_attempts": 1,
                     "forbid_test_edits": True, "forbid_out_of_scope": True},
           "git": {"one_commit_per_task": True}, "envelope": {"output_tokens_min": 4000, "max_loc_per_task": 600},
           "paths": {"runs_dir": str(runs)}}
    coder.code_task(task, cfg, cwd=str(repo), client=None)
    st = status.read(runs)
    assert st.get("executor") == "claude" and "escalat" in st.get("phase", "")
