"""ITEM-0005 / T2 (RED until cmd_run skips already-passed tasks).

Re-running an item must not re-invoke the model on tasks already PASSED (with a
commit), so escalate -> fix -> re-run is safe wholesale. --force overrides.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import cli
import coder
import worktree
from schemas import TaskResult, TaskStatus


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def _config(tmp: Path) -> dict:
    return {
        "paths": {
            "backlog_dir": str(tmp / "backlog"),
            "runs_dir": str(tmp / "runs"),
            "reference_doc": str(tmp / "ref.md"),
        },
        "git": {"one_commit_per_task": True},
    }


PLAN = {
    "backlog_ref": "ITEM-9999-T",
    "summary": "s",
    "branch": "b",
    "tasks": [
        {
            "id": "T1",
            "title": "t1",
            "target_files": ["a.py"],
            "instruction": "i",
            "gate": {"test": "true"},
            "executor": "claude",
        },
        {
            "id": "T2",
            "title": "t2",
            "target_files": ["b.py"],
            "instruction": "i",
            "gate": {"test": "true"},
            "executor": "claude",
        },
    ],
}

ITEM_MD = "---\nid: ITEM-9999-T\ntitle: t\ntype: infra\nstatus: coding\n---\nbody\n"


def test_task_passed_helper(tmp_path) -> None:
    config = _config(tmp_path)
    run = tmp_path / "runs" / "run-ITEM-9999-T"
    _write(
        run / "result-T1.json",
        TaskResult(task_id="T1", status=TaskStatus.PASSED, attempts=1, commit="abc").model_dump_json(),
    )
    _write(
        run / "result-T2.json",
        TaskResult(task_id="T2", status=TaskStatus.ESCALATED, attempts=3).model_dump_json(),
    )

    assert cli._task_passed("ITEM-9999-T", "T1", config) is True  # passed + commit
    assert cli._task_passed("ITEM-9999-T", "T2", config) is False  # escalated
    assert cli._task_passed("ITEM-9999-T", "T3", config) is False  # no result yet


def test_cmd_run_skips_passed_tasks(tmp_path, monkeypatch) -> None:
    import subprocess as sp

    config = _config(tmp_path)
    _write(tmp_path / "runs" / "run-ITEM-9999-T" / "plan.json", json.dumps(PLAN))
    _write(tmp_path / "backlog" / "ITEM-9999-T.md", ITEM_MD)

    # A real worktree with T1's work committed — the same-worktree re-run case, where the stored
    # PASS is legitimately reusable because the commit is present in the checkout. (A skip is only
    # sound when the code is actually there; the reachability guard enforces that.)
    wt = tmp_path / "wt"
    wt.mkdir()
    for a in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"]):
        sp.run(["git", "-C", str(wt), *a], capture_output=True)
    (wt / "a.py").write_text("done=1\n")
    sp.run(["git", "-C", str(wt), "add", "-A"], capture_output=True)
    sp.run(["git", "-C", str(wt), "commit", "-m", "T1 work"], capture_output=True)
    t1_sha = sp.run(["git", "-C", str(wt), "rev-parse", "HEAD"],
                    capture_output=True, text=True).stdout.strip()

    # T1 already passed (with a commit reachable in wt); T2 has no result yet.
    _write(
        tmp_path / "runs" / "run-ITEM-9999-T" / "result-T1.json",
        TaskResult(task_id="T1", status=TaskStatus.PASSED, attempts=1,
                   commit=t1_sha).model_dump_json(),
    )

    calls: list[str] = []

    def spy_code_task(task, cfg, **kw):
        calls.append(task.id)
        return TaskResult(task_id=task.id, status=TaskStatus.PASSED, attempts=1, commit="def")

    monkeypatch.setattr(coder, "code_task", spy_code_task)
    monkeypatch.setattr(cli.refdoc, "upsert", lambda *a, **k: Path("x"))
    # Bypass the git-model worktree layer, but hand back the REAL worktree so the reachability
    # check sees T1's commit.
    monkeypatch.setattr(worktree, "prepare", lambda *a, **k: wt)
    monkeypatch.setattr(worktree, "push", lambda *a, **k: None)

    args = SimpleNamespace(id="ITEM-9999-T", task=None, force=False)
    rc = cli.cmd_run(args, config)

    assert calls == ["T2"]  # T1 skipped (commit present); only T2 is coded
    assert rc == 0
