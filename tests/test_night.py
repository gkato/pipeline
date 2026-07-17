"""`pipe night` (design §17): the plan-approval sentinel, the pure selection/ceiling policy,
and the cmd_night driver end-to-end with dispatch + review injected as fakes (no local model,
no Claude, no gh)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cli
import policy
import pytest
import reviewer
import store
from schemas import BacklogItem, Gate, ItemStatus, Plan, Task


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


# --------------------------------------------------------------------------- #
# Plan-approval sentinel (store)
# --------------------------------------------------------------------------- #
def test_plan_approval_roundtrip_and_hash_binding(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _write(runs / "run-ITEM-1-X" / "plan.json", '{"v": 1}')

    assert store.plan_approved("ITEM-1-X", runs) is False  # not approved yet
    store.approve_plan("ITEM-1-X", runs, "alice")
    assert store.plan_approved("ITEM-1-X", runs) is True

    # Re-planning changes the bytes -> the approval no longer matches.
    _write(runs / "run-ITEM-1-X" / "plan.json", '{"v": 2}')
    assert store.plan_approved("ITEM-1-X", runs) is False


def test_approve_without_plan_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        store.approve_plan("ITEM-NONE", tmp_path / "runs", "alice")


# --------------------------------------------------------------------------- #
# Selection + ceilings (pure policy)
# --------------------------------------------------------------------------- #
def test_night_limits_defaults_and_override() -> None:
    assert policy.night_limits({})["max_items"] == 10
    assert policy.night_limits({})["chain_review"] is True
    over = policy.night_limits({"night": {"max_items": 3, "chain_review": False}})
    assert over["max_items"] == 3 and over["chain_review"] is False


def test_select_dispatchable_planned_approved_deps_done() -> None:
    items = [
        BacklogItem(id="A", title="a", status=ItemStatus.DONE),
        BacklogItem(id="B", title="b", status=ItemStatus.PLANNED, depends_on=["A"]),  # dep done
        BacklogItem(id="C", title="c", status=ItemStatus.PLANNED, depends_on=["B"]),  # dep NOT done
        BacklogItem(id="D", title="d", status=ItemStatus.READY),  # not planned
    ]
    disp, deferred = policy.select_dispatchable(items, approved=lambda i: True)
    assert [i.id for i in disp] == ["B"]
    assert [i.id for i in deferred] == ["C"]  # same-night dependent, deferred


def test_select_dispatchable_approval_filter() -> None:
    items = [BacklogItem(id="B", title="b", status=ItemStatus.PLANNED)]
    disp, _ = policy.select_dispatchable(items, approved=lambda i: False)
    assert disp == []


def test_night_stop_reason() -> None:
    lim = policy.night_limits(
        {"night": {"max_items": 2, "max_blocked": 3, "max_consecutive_blocked": 2}}
    )
    assert (
        policy.night_stop_reason(dispatched=0, blocked=0, consecutive_blocked=0, limits=lim) is None
    )
    assert "max_items" in policy.night_stop_reason(
        dispatched=2, blocked=0, consecutive_blocked=0, limits=lim
    )
    assert "consecutive" in policy.night_stop_reason(
        dispatched=1, blocked=1, consecutive_blocked=2, limits=lim
    )


# --------------------------------------------------------------------------- #
# cmd_night driver
# --------------------------------------------------------------------------- #
def _night_config(tmp_path: Path, **night) -> dict:
    base = {
        "max_items": 10,
        "max_blocked": 3,
        "max_consecutive_blocked": 2,
        "token_budget": None,
        "require_approved": True,
        "chain_review": True,
    }
    base.update(night)
    return {
        "paths": {
            "backlog_dir": str(tmp_path / "backlog"),
            "runs_dir": str(tmp_path / "runs"),
            "reference_doc": str(tmp_path / "ref.md"),
        },
        "git": {"worktrees_dir": str(tmp_path / "wt")},
        "night": base,
    }


def _seed_backlog(tmp_path: Path, *ids: str) -> None:
    for iid in ids:
        _write(
            tmp_path / "backlog" / f"{iid}.md",
            f"---\nid: {iid}\ntitle: t\ntype: infra\nstatus: planned\n---\nbody\n",
        )


def _fake_plan() -> Plan:
    return Plan(
        backlog_ref="X",
        summary="s",
        branch="feat/x",
        tasks=[
            Task(
                id="T1",
                title="t",
                target_files=["a.py"],
                instruction="i",
                gate=Gate(test="true"),
                est_output_tokens=100,
            )
        ],
    )


def _patch_common(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(cli.store, "plan_approved", lambda iid, runs: True)
    monkeypatch.setattr(cli, "_load_plan", lambda iid, cfg: _fake_plan())
    monkeypatch.setattr(cli, "_night_preflight", lambda cfg, **k: None)


def test_cmd_night_dispatches_reviews_and_journals(tmp_path: Path, monkeypatch) -> None:
    config = _night_config(tmp_path)
    _seed_backlog(tmp_path, "ITEM-0001-A", "ITEM-0002-B")
    _patch_common(monkeypatch, tmp_path)

    dispatched: list[str] = []

    def fake_dispatch(iid, plan, cfg, **k):
        dispatched.append(iid)
        return {
            "rc": 0,
            "status": ItemStatus.REVIEW,
            "blocked": False,
            "all_done": True,
            "results": [],
            "worktree": str(tmp_path / "wt" / iid),
            "error": None,
        }

    reviewed: list[str] = []

    def fake_review(plan, cfg, **k):
        reviewed.append(k.get("cwd"))
        return {"reviewed": True, "signoff": True, "pr_url": "https://pr/1", "fix_commit": None}

    monkeypatch.setattr(cli, "_dispatch_item", fake_dispatch)
    monkeypatch.setattr(reviewer, "review_and_pr", fake_review)

    args = SimpleNamespace(
        dry_run=False, yes=True, max_items=None, token_budget=None, no_review=False, ready=False
    )
    rc = cli.cmd_night(args, config)

    assert rc == 0
    assert dispatched == ["ITEM-0001-A", "ITEM-0002-B"]
    assert len(reviewed) == 2  # review chained for each green item
    items = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}
    assert items["ITEM-0001-A"].status == ItemStatus.DONE  # promoted by review
    assert list((tmp_path / "runs").glob("night-*/summary.md"))  # journal written


def test_cmd_night_dry_run_does_not_dispatch(tmp_path: Path, monkeypatch) -> None:
    config = _night_config(tmp_path)
    _seed_backlog(tmp_path, "ITEM-0001-A")
    _patch_common(monkeypatch, tmp_path)

    def boom(*a, **k):
        raise AssertionError("dispatch must not run on --dry-run")

    monkeypatch.setattr(cli, "_dispatch_item", boom)
    args = SimpleNamespace(
        dry_run=True, yes=True, max_items=None, token_budget=None, no_review=False, ready=False
    )
    assert cli.cmd_night(args, config) == 0


def test_cmd_night_stops_on_consecutive_blocks(tmp_path: Path, monkeypatch) -> None:
    config = _night_config(tmp_path, max_consecutive_blocked=2, chain_review=False)
    _seed_backlog(tmp_path, "ITEM-0001-A", "ITEM-0002-B", "ITEM-0003-C")
    _patch_common(monkeypatch, tmp_path)

    dispatched: list[str] = []

    def blocking(iid, plan, cfg, **k):
        dispatched.append(iid)
        return {
            "rc": 1,
            "status": ItemStatus.BLOCKED,
            "blocked": True,
            "all_done": False,
            "results": [],
            "worktree": None,
            "error": None,
        }

    monkeypatch.setattr(cli, "_dispatch_item", blocking)
    args = SimpleNamespace(
        dry_run=False, yes=True, max_items=None, token_budget=None, no_review=True, ready=False
    )
    rc = cli.cmd_night(args, config)

    assert dispatched == ["ITEM-0001-A", "ITEM-0002-B"]  # 3rd never starts (breaker tripped)
    assert rc == 1


def test_cmd_night_nothing_approved_is_clean_noop(tmp_path: Path, monkeypatch) -> None:
    config = _night_config(tmp_path)
    _seed_backlog(tmp_path, "ITEM-0001-A")
    monkeypatch.setattr(cli.store, "plan_approved", lambda iid, runs: False)
    monkeypatch.setattr(cli, "_load_plan", lambda iid, cfg: _fake_plan())

    def boom(*a, **k):
        raise AssertionError("must not dispatch when nothing is approved")

    monkeypatch.setattr(cli, "_dispatch_item", boom)
    args = SimpleNamespace(
        dry_run=False, yes=True, max_items=None, token_budget=None, no_review=False, ready=False
    )
    assert cli.cmd_night(args, config) == 0  # clean no-op, not an error


# --------------------------------------------------------------------------- #
# graph mode (design §18): next_ready policy + relaxed breakers + topo walk
# --------------------------------------------------------------------------- #
def test_next_ready_recomputes_as_completions_grow() -> None:
    cands = [
        BacklogItem(id="A", title="a", status=ItemStatus.PLANNED),  # no deps → ready at start
        BacklogItem(id="B", title="b", status=ItemStatus.PLANNED, depends_on=["A"]),
        BacklogItem(id="C", title="c", status=ItemStatus.PLANNED, depends_on=["B"]),
    ]
    # nothing done, nothing attempted → only the root is ready
    assert [i.id for i in policy.next_ready(cands, set(), set())] == ["A"]
    # A completed (integrated) + attempted → B unlocks, A no longer offered
    assert [i.id for i in policy.next_ready(cands, {"A"}, {"A"})] == ["B"]
    # B completed too → C unlocks
    assert [i.id for i in policy.next_ready(cands, {"A", "B"}, {"A", "B"})] == ["C"]


def test_night_stop_reason_graph_relaxes_block_breakers() -> None:
    lim = policy.night_limits(
        {"night": {"max_items": 40, "max_blocked": 3, "max_consecutive_blocked": 2,
                   "graph_mode": True}}
    )
    # blocks that would trip the default breakers no longer stop a graph run …
    assert policy.night_stop_reason(
        dispatched=5, blocked=9, consecutive_blocked=9, limits=lim
    ) is None
    # … but max_items still caps it
    assert "max_items" in policy.night_stop_reason(
        dispatched=40, blocked=0, consecutive_blocked=0, limits=lim
    )


def _seed_backlog_deps(tmp_path: Path, specs: dict[str, list[str]]) -> None:
    for iid, deps in specs.items():
        dep_yaml = ("depends_on:\n" + "".join(f"- {d}\n" for d in deps)) if deps else ""
        _write(
            tmp_path / "backlog" / f"{iid}.md",
            f"---\nid: {iid}\ntitle: t\ntype: infra\nstatus: planned\n{dep_yaml}---\nbody\n",
        )


def _graph_args(**over) -> SimpleNamespace:
    base = dict(dry_run=False, yes=True, max_items=None, token_budget=None,
                no_review=False, ready=False, graph=True)
    base.update(over)
    return SimpleNamespace(**base)


def _patch_graph_worktree(monkeypatch, integrated: list[str], *, conflict_on=()):
    """Fake the git plumbing so the topo walk runs without a real repo."""
    monkeypatch.setattr(cli, "_night_preflight", lambda cfg, **k: None)
    import worktree as wtmod  # _night_graph imports this lazily; same module object

    monkeypatch.setattr(wtmod, "assert_on_clean_base", lambda *a, **k: None)
    monkeypatch.setattr(wtmod, "remove", lambda *a, **k: None)
    monkeypatch.setattr(wtmod, "ensure_integration_worktree", lambda *a, **k: "/int/wt")
    monkeypatch.setattr(wtmod, "push", lambda *a, **k: None)

    def fake_integrate(int_wt, branch):
        ok = branch not in conflict_on
        if ok:
            integrated.append(branch)
        return ok

    monkeypatch.setattr(wtmod, "integrate", fake_integrate)
    return wtmod


def test_cmd_night_graph_walks_whole_dependency_graph(tmp_path: Path, monkeypatch) -> None:
    """The payoff: A→B→C where NONE are done at start. One-shot night would build only A and
    defer B, C; graph mode builds all three in dependency order in a single run."""
    config = _night_config(tmp_path, graph_mode=True, max_items=40)
    _seed_backlog_deps(tmp_path, {"ITEM-A": [], "ITEM-B": ["ITEM-A"], "ITEM-C": ["ITEM-B"]})
    monkeypatch.setattr(cli.store, "plan_approved", lambda iid, runs: True)
    monkeypatch.setattr(cli, "_load_plan", lambda iid, cfg: _fake_plan())

    dispatched: list[str] = []
    bases: list[str] = []

    def fake_dispatch(iid, plan, cfg, **k):
        dispatched.append(iid)
        bases.append(k.get("base"))
        return {"rc": 0, "status": ItemStatus.REVIEW, "blocked": False, "all_done": True,
                "results": [], "worktree": str(tmp_path / "wt" / iid), "error": None}

    monkeypatch.setattr(cli, "_dispatch_item", fake_dispatch)
    monkeypatch.setattr(reviewer, "review_and_pr",
                        lambda plan, cfg, **k: {"reviewed": True, "signoff": True,
                                               "pr_url": "https://pr/x", "fix_commit": None})
    integrated: list[str] = []
    _patch_graph_worktree(monkeypatch, integrated)
    opened: list[tuple] = []
    monkeypatch.setattr(reviewer, "open_pr",
                        lambda *a, **k: opened.append(a) or "https://pr/integration")

    rc = cli.cmd_night(_graph_args(), config)

    assert rc == 0
    assert dispatched == ["ITEM-A", "ITEM-B", "ITEM-C"]  # topo order, all in one run
    assert integrated == ["feat/x", "feat/x", "feat/x"]  # each merged into the night branch
    assert all(b and b.startswith("night/") for b in bases)  # cut from the integration branch
    assert len(opened) == 1  # exactly one final draft PR into main (HITL gate)
    items = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}
    assert items["ITEM-C"].status == ItemStatus.DONE


def test_cmd_night_graph_defers_dependents_of_a_block(tmp_path: Path, monkeypatch) -> None:
    """A blocks → its dependent B is stranded (never integrated), but an independent C still
    builds. The run doesn't halt on the block (relaxed breakers)."""
    config = _night_config(tmp_path, graph_mode=True, max_items=40)
    _seed_backlog_deps(tmp_path, {"ITEM-A": [], "ITEM-B": ["ITEM-A"], "ITEM-C": []})
    monkeypatch.setattr(cli.store, "plan_approved", lambda iid, runs: True)
    monkeypatch.setattr(cli, "_load_plan", lambda iid, cfg: _fake_plan())

    dispatched: list[str] = []

    def fake_dispatch(iid, plan, cfg, **k):
        dispatched.append(iid)
        blocked = iid == "ITEM-A"
        return {"rc": 1 if blocked else 0,
                "status": ItemStatus.BLOCKED if blocked else ItemStatus.REVIEW,
                "blocked": blocked, "all_done": not blocked, "results": [],
                "worktree": str(tmp_path / "wt" / iid), "error": None}

    monkeypatch.setattr(cli, "_dispatch_item", fake_dispatch)
    monkeypatch.setattr(reviewer, "review_and_pr",
                        lambda plan, cfg, **k: {"reviewed": True, "signoff": True,
                                               "pr_url": None, "fix_commit": None})
    _patch_graph_worktree(monkeypatch, [])
    monkeypatch.setattr(reviewer, "open_pr", lambda *a, **k: None)

    rc = cli.cmd_night(_graph_args(), config)

    assert "ITEM-A" in dispatched and "ITEM-C" in dispatched  # independent C still ran
    assert "ITEM-B" not in dispatched  # dependent of the blocked A never became ready
    assert rc == 1  # blocked + stranded → non-zero for the human to notice


def test_cmd_night_graph_does_not_integrate_incomplete_item(tmp_path: Path, monkeypatch) -> None:
    """An item that isn't blocked but isn't all_done (a task escalated / was skipped) must NOT
    integrate — integrating a skeleton was the defect that shipped 4/13-task shells. It defers
    like a block, so its dependent never builds on the gap."""
    config = _night_config(tmp_path, graph_mode=True, max_items=40)
    _seed_backlog_deps(tmp_path, {"ITEM-A": [], "ITEM-B": ["ITEM-A"]})
    monkeypatch.setattr(cli.store, "plan_approved", lambda iid, runs: True)
    monkeypatch.setattr(cli, "_load_plan", lambda iid, cfg: _fake_plan())

    dispatched: list[str] = []

    def fake_dispatch(iid, plan, cfg, **k):
        dispatched.append(iid)
        # A: not blocked, but incomplete (a task escalated below threshold → all_done False)
        return {"rc": 1, "status": ItemStatus.CODING, "blocked": False, "all_done": False,
                "results": [], "worktree": str(tmp_path / "wt" / iid), "error": None}

    monkeypatch.setattr(cli, "_dispatch_item", fake_dispatch)
    monkeypatch.setattr(reviewer, "review_and_pr",
                        lambda plan, cfg, **k: (_ for _ in ()).throw(AssertionError("no review")))
    integrated: list[str] = []
    _patch_graph_worktree(monkeypatch, integrated)
    monkeypatch.setattr(reviewer, "open_pr", lambda *a, **k: None)

    rc = cli.cmd_night(_graph_args(), config)

    assert dispatched == ["ITEM-A"]      # A ran…
    assert integrated == []              # …but incomplete → NOT integrated
    assert "ITEM-B" not in dispatched    # dependent deferred (A never completed)
    assert rc == 1


def test_task_passed_requires_commit_reachable_in_worktree(tmp_path) -> None:
    """A stored PASSED result must only skip a task when its commit is actually present in the
    worktree. In graph mode the worktree is re-cut fresh every run, so a prior run's commit is
    absent — skipping on it would integrate the RED tests with NO implementation (the bug this
    guards). Reachable -> skip; unreachable -> re-run."""
    import subprocess as sp
    import cli
    from schemas import Executor, TaskResult, TaskStatus

    repo = tmp_path / "repo"
    repo.mkdir()
    for a in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"]):
        sp.run(["git", "-C", str(repo), *a], capture_output=True)
    (repo / "f.py").write_text("x=1\n")
    sp.run(["git", "-C", str(repo), "add", "-A"], capture_output=True)
    sp.run(["git", "-C", str(repo), "commit", "-m", "real work"], capture_output=True)
    good_sha = sp.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                      capture_output=True, text=True).stdout.strip()

    runs = tmp_path / "runs"
    rd = runs / "run-ITEM-0007"
    rd.mkdir(parents=True)
    config = {"paths": {"runs_dir": str(runs)}}

    def store_result(commit: str) -> None:
        (rd / "result-T1.json").write_text(
            TaskResult(task_id="T1", status=TaskStatus.PASSED, attempts=1,
                       commit=commit, executor=Executor.LOCAL).model_dump_json())

    # commit present in this worktree -> skip (same-worktree re-run case)
    store_result(good_sha)
    assert cli._task_passed("ITEM-0007", "T1", config, cwd=str(repo)) is True
    # commit NOT in this worktree (dangling from a pruned branch) -> must re-run
    store_result("0" * 40)
    assert cli._task_passed("ITEM-0007", "T1", config, cwd=str(repo)) is False
    # no worktree context -> backward-compatible (stored PASS trusted)
    assert cli._task_passed("ITEM-0007", "T1", config) is True
