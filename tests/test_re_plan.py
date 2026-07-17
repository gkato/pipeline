"""`pipe re-plan <ID>`: forks a missed item into a new `<root>-replan-NN` item seeded with the
original's context + a corrective note, PLANs it, and stops at the review gate (unless --run).
The Claude-driven PLAN/RUN stages are stubbed — this pins the deterministic fork/lineage logic."""

from __future__ import annotations

import argparse
import json

import cli
import plan_review
import planner
import pytest
import store
from schemas import BacklogItem, ItemStatus, ItemType


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(
        id=kw.pop("id"), note=kw.pop("note", None), run=kw.pop("run", False),
        autonomous=kw.pop("autonomous", False), fresh=kw.pop("fresh", False), **kw
    )


def _config(tmp_path) -> dict:
    return {"paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs")}}


_PRIOR_PLAN = {
    "backlog_ref": "ITEM-0017-HomeCommandCenter",
    "summary": "s",
    "branch": "feat/home",
    "tasks": [
        {"id": "T1", "title": "sidebar", "target_files": ["apps/web/Sidebar.tsx"],
         "instruction": "i", "gate": {"test": "true"}, "executor": "local"},
        {"id": "T2", "title": "versions panel", "target_files": ["apps/web/Versions.tsx"],
         "instruction": "i", "gate": {"test": "true"}, "executor": "claude"},
    ],
}


def _seed_prior_plan(tmp_path, item_id="ITEM-0017-HomeCommandCenter") -> None:
    run = tmp_path / "runs" / f"run-{item_id}"
    run.mkdir(parents=True, exist_ok=True)
    (run / "plan.json").write_text(json.dumps(_PRIOR_PLAN))


def _seed(tmp_path, **over) -> BacklogItem:
    (tmp_path / "backlog").mkdir(parents=True, exist_ok=True)
    item = BacklogItem(
        id=over.pop("id", "ITEM-0017-HomeCommandCenter"),
        title=over.pop("title", "Home Command Center"),
        type=ItemType.CODE,
        priority="P1",
        tracker_ref="JIRA-42",
        depends_on=over.pop("depends_on", ["ITEM-0009-CoreDomainModel"]),
        figma_refs=over.pop("figma_refs", ["https://figma.com/design/abc/x?node-id=1-2"]),
        description=over.pop("description", "Build the home command center."),
        **over,
    )
    store.save_item(item, tmp_path / "backlog")
    return item


# --------------------------------------------------------------------------- #
# lineage helpers
# --------------------------------------------------------------------------- #
def test_next_replan_id_counts_globally_off_the_root() -> None:
    mk = lambda i: BacklogItem(id=i, title="t")
    items = [mk("ITEM-0017-X")]
    assert cli._next_replan_id(items, "ITEM-0017-X") == ("ITEM-0017-X-replan-01", 1)

    items.append(mk("ITEM-0017-X-replan-01"))
    # From either the root or the replan, the next attempt is 02 (never nested).
    assert cli._next_replan_id(items, "ITEM-0017-X") == ("ITEM-0017-X-replan-02", 2)
    assert cli._next_replan_id(items, "ITEM-0017-X-replan-01") == ("ITEM-0017-X-replan-02", 2)


def test_replan_root_strips_only_a_trailing_suffix() -> None:
    assert cli._replan_root("ITEM-0017-X-replan-03") == "ITEM-0017-X"
    assert cli._replan_root("ITEM-0017-X") == "ITEM-0017-X"


# --------------------------------------------------------------------------- #
# cmd_re_plan
# --------------------------------------------------------------------------- #
def test_re_plan_forks_item_with_guidance_and_stops_for_review(tmp_path, monkeypatch, capsys) -> None:
    _seed(tmp_path)
    config = _config(tmp_path)
    planned: list[str] = []
    ran: list[str] = []
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: planned.append(a.id) or 0)
    monkeypatch.setattr(cli, "cmd_run", lambda a, c: ran.append(a.id) or 0)

    rc = cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="sidebar collapse ignored"), config)
    assert rc == 0

    new = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}["ITEM-0017-HomeCommandCenter-replan-01"]
    # context carried from the source item
    assert new.type == ItemType.CODE and new.priority == "P1" and new.tracker_ref == "JIRA-42"
    assert new.depends_on == ["ITEM-0009-CoreDomainModel"]
    assert new.figma_refs == ["https://figma.com/design/abc/x?node-id=1-2"]
    assert new.status == ItemStatus.DRAFT
    assert new.title == "Home Command Center (re-plan 01)"
    # original description preserved + corrective guidance appended
    assert "Build the home command center." in new.description
    assert "Re-plan guidance (attempt 01)" in new.description
    assert "sidebar collapse ignored" in new.description
    assert "Supersedes `ITEM-0017-HomeCommandCenter`" in new.description

    # PLAN ran autonomously on the new item; default stops before RUN.
    assert planned == ["ITEM-0017-HomeCommandCenter-replan-01"] and ran == []
    # original item is untouched (audit trail preserved)
    orig = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}["ITEM-0017-HomeCommandCenter"]
    assert "Re-plan guidance" not in orig.description


def test_re_plan_interviews_by_default_autonomous_opt_out(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    config = _config(tmp_path)
    seen: list[bool] = []
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: seen.append(a.autonomous) or 0)

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="x"), config)
    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="x", autonomous=True), config)
    assert seen == [False, True]  # interview by default (like `pipe plan`); --autonomous opts out


def test_re_plan_records_replan_of_lineage(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    _seed_prior_plan(tmp_path)
    config = _config(tmp_path)

    def fake_cmd_plan(a, c):
        p = tmp_path / "runs" / f"run-{a.id}"
        p.mkdir(parents=True, exist_ok=True)
        (p / "plan.json").write_text(json.dumps(
            {"backlog_ref": a.id, "summary": "s", "branch": "feat/new", "tasks": []}))
        return 0

    monkeypatch.setattr(cli, "cmd_plan", fake_cmd_plan)
    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="x"), config)
    new_plan = cli._load_plan("ITEM-0017-HomeCommandCenter-replan-01", config)
    assert new_plan is not None and new_plan.replan_of == "ITEM-0017-HomeCommandCenter"


def test_re_plan_run_flag_dispatches_through(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    config = _config(tmp_path)
    ran: list[str] = []
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: 0)
    monkeypatch.setattr(cli, "cmd_run", lambda a, c: ran.append(a.id) or 0)

    rc = cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="x", run=True), config)
    assert rc == 0 and ran == ["ITEM-0017-HomeCommandCenter-replan-01"]


def test_re_plan_second_attempt_chains_off_root(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    _seed(tmp_path, id="ITEM-0017-HomeCommandCenter-replan-01",
          title="Home Command Center (re-plan 01)")
    config = _config(tmp_path)
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: 0)

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter-replan-01", note="still wrong"), config)
    new = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}["ITEM-0017-HomeCommandCenter-replan-02"]
    assert new.title == "Home Command Center (re-plan 02)"  # not doubly-suffixed
    assert "Re-plan guidance (attempt 02)" in new.description


def test_re_plan_prompts_for_note_when_omitted(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    config = _config(tmp_path)
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: 0)
    monkeypatch.setattr("builtins.input", lambda *a: "the missing feedback")

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter"), config)
    new = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}["ITEM-0017-HomeCommandCenter-replan-01"]
    assert "the missing feedback" in new.description


def test_re_plan_unknown_item(tmp_path) -> None:
    (tmp_path / "backlog").mkdir(parents=True)
    assert cli.cmd_re_plan(_args(id="ITEM-NOPE", note="x"), _config(tmp_path)) == 1


# --------------------------------------------------------------------------- #
# incremental re-plan (build on the previous attempt, don't rebuild it)
# --------------------------------------------------------------------------- #
def test_re_plan_incremental_by_default_passes_prior_plan(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    _seed_prior_plan(tmp_path)
    config = _config(tmp_path)
    seen: list[object] = []
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: seen.append(getattr(a, "prior_plan", None)) or 0)

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="fix sidebar"), config)
    assert seen and seen[0] is not None
    assert [t.id for t in seen[0].tasks] == ["T1", "T2"]  # the previous plan, threaded in


def test_re_plan_fresh_flag_skips_prior_plan(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    _seed_prior_plan(tmp_path)
    config = _config(tmp_path)
    seen: list[object] = []
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: seen.append(getattr(a, "prior_plan", None)) or 0)

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="rebuild", fresh=True), config)
    assert seen == [None]


def test_re_plan_without_prior_plan_falls_back(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)  # no plan.json seeded
    config = _config(tmp_path)
    seen: list[object] = []
    monkeypatch.setattr(cli, "cmd_plan", lambda a, c: seen.append(getattr(a, "prior_plan", None)) or 0)

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="x"), config)
    assert seen == [None]


def test_build_plan_prompt_incremental_section(tmp_path) -> None:
    from schemas import Plan

    prior = Plan(**_PRIOR_PLAN)
    item = BacklogItem(id="ITEM-0017-X-replan-01", title="t", description="d")
    prompt = planner.build_plan_prompt(item, {"envelope": {}}, None, prior_plan=prior)
    assert "Incremental re-plan" in prompt
    assert "Plan ONLY the incremental tasks" in prompt
    assert "T1 · sidebar" in prompt and "T2 · versions panel" in prompt

    # No prior plan → no incremental section (unchanged full-plan behaviour).
    assert "Incremental re-plan" not in planner.build_plan_prompt(item, {"envelope": {}}, None)


# --------------------------------------------------------------------------- #
# base branch — build the re-plan on the previous attempt's unmerged work
# --------------------------------------------------------------------------- #
def test_replan_base_picks_unmerged_branch_else_none(monkeypatch) -> None:
    import worktree

    cfg = {"git": {"base_branch": "main"}}
    monkeypatch.setattr(worktree, "branch_ref", lambda root, b: b)  # branch exists

    monkeypatch.setattr(worktree, "is_merged", lambda root, ref, into: False)
    assert cli._replan_base("feat/home", cfg) == "feat/home"  # unmerged → build on it

    monkeypatch.setattr(worktree, "is_merged", lambda root, ref, into: True)
    assert cli._replan_base("feat/home", cfg) is None  # already in main → cut from main

    monkeypatch.setattr(worktree, "branch_ref", lambda root, b: None)  # branch gone
    assert cli._replan_base("feat/home", cfg) is None
    assert cli._replan_base(None, cfg) is None


def test_re_plan_persists_unmerged_base_on_new_plan(tmp_path, monkeypatch) -> None:
    _seed(tmp_path)
    _seed_prior_plan(tmp_path)  # prior plan's branch is 'feat/home'
    config = _config(tmp_path)

    # Stub PLAN to actually write a plan.json for the new item (so base can be persisted onto it).
    def fake_cmd_plan(a, c):
        p = tmp_path / "runs" / f"run-{a.id}"
        p.mkdir(parents=True, exist_ok=True)
        (p / "plan.json").write_text(json.dumps(
            {"backlog_ref": a.id, "summary": "s", "branch": "feat/new", "tasks": []}))
        return 0

    monkeypatch.setattr(cli, "cmd_plan", fake_cmd_plan)
    monkeypatch.setattr(cli, "_replan_base", lambda branch, cfg: "feat/home")  # source is unmerged

    cli.cmd_re_plan(_args(id="ITEM-0017-HomeCommandCenter", note="fix"), config)
    new_plan = cli._load_plan("ITEM-0017-HomeCommandCenter-replan-01", config)
    assert new_plan is not None and new_plan.base_branch == "feat/home"


# --------------------------------------------------------------------------- #
# re-plan-aware interview + "show everything" plan-review
# --------------------------------------------------------------------------- #
def test_interview_banner_shows_prior_plan_and_figma(capsys) -> None:
    from schemas import Plan

    prior = Plan(**_PRIOR_PLAN)
    item = BacklogItem(id="ITEM-0017-X-replan-01", title="t", description="d",
                       figma_refs=["https://figma.com/design/abc/x?node-id=1-2"])
    planner._replan_context_banner(item, prior)
    out = capsys.readouterr().out
    assert "RE-PLAN" in out
    assert "T1" in out and "T2" in out          # previously planned tasks surfaced
    assert "figma.com/design/abc" in out        # intended design surfaced


def test_run_interview_receives_prior_plan(monkeypatch) -> None:
    from schemas import Plan

    seen: list = []
    monkeypatch.setattr(planner, "run_interview", lambda item, cfg, prior_plan=None: seen.append(prior_plan) or {})
    monkeypatch.setattr(planner, "_call_claude", lambda p, c: "```json\n{}\n```")
    monkeypatch.setattr(planner, "_parse_plan", lambda raw, iid: Plan(**_PRIOR_PLAN))
    monkeypatch.setattr(planner, "_write_test_files", lambda raw: [])

    prior = Plan(**_PRIOR_PLAN)
    item = BacklogItem(id="ITEM-0017-X-replan-01", title="t", description="d")
    planner.plan_feature(item, {"envelope": {}, "plan": {}}, autonomous=False, prior_plan=prior)
    assert seen == [prior]  # interview is re-plan-aware


def test_render_plan_html_shows_prior_and_delta(tmp_path) -> None:
    from schemas import Plan

    prior = Plan(**_PRIOR_PLAN)
    delta = Plan(backlog_ref="ITEM-0017-X-replan-01", summary="fix", branch="feat/new",
                 replan_of="ITEM-0017-HomeCommandCenter", tasks=prior.tasks[:1])
    out = plan_review.render_plan_html(delta, None, {}, prior_plan=prior)
    assert "Re-plan — building on" in out
    assert "ITEM-0017-HomeCommandCenter" in out
    assert "Corrective tasks" in out            # delta section relabeled
    assert "versions panel" in out              # prior task shown even though not in the delta


def test_cmd_plan_review_replan_shows_prior_plan(tmp_path, monkeypatch) -> None:
    config = {
        "paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs")},
        "plan_review": {"tool": "lavish", "version": "0.1.36"},
    }
    (tmp_path / "backlog").mkdir(parents=True)
    # source (prior) plan
    _seed_prior_plan(tmp_path, "ITEM-0017-HomeCommandCenter")
    # the re-plan's own plan.json, pointing back at the source, no frontend tasks (skip prototype)
    replan = tmp_path / "runs" / "run-ITEM-0017-HomeCommandCenter-replan-01"
    replan.mkdir(parents=True, exist_ok=True)
    (replan / "plan.json").write_text(json.dumps({
        "backlog_ref": "ITEM-0017-HomeCommandCenter-replan-01", "summary": "fix",
        "branch": "feat/new", "replan_of": "ITEM-0017-HomeCommandCenter",
        "tasks": [{"id": "D1", "title": "delta", "target_files": ["x.py"], "instruction": "i",
                   "gate": {"test": "true"}, "executor": "claude"}],
    }))

    args = argparse.Namespace(id="ITEM-0017-HomeCommandCenter-replan-01", render_only=True,
                              stop=False, no_prototype=True)
    rc = cli.cmd_plan_review(args, config)
    assert rc == 0
    out = (replan / "plan-review.html").read_text()
    assert "Re-plan — building on" in out
    assert "sidebar" in out and "versions panel" in out  # prior tasks rendered


def test_cmd_run_cuts_worktree_from_plan_base_branch(tmp_path, monkeypatch) -> None:
    import coder
    import worktree
    from schemas import Executor, Gate, Plan, Task, TaskResult, TaskStatus

    config = {"paths": {"backlog_dir": str(tmp_path / "backlog"), "runs_dir": str(tmp_path / "runs"),
                        "reference_doc": str(tmp_path / "ref.md")}, "git": {}}
    (tmp_path / "backlog").mkdir(parents=True)
    store.save_item(
        BacklogItem(id="ITEM-0017-X-replan-01", title="t", type=ItemType.CODE,
                    status=ItemStatus.PLANNED),
        config["paths"]["backlog_dir"],
    )
    plan = Plan(backlog_ref="ITEM-0017-X-replan-01", summary="s", branch="feat/new",
                base_branch="feat/prev",
                tasks=[Task(id="T1", title="t", target_files=["a.py"], instruction="i",
                            gate=Gate(test="true"), executor=Executor.CLAUDE)])
    store.save_plan(plan, config["paths"]["runs_dir"])

    captured: dict = {}
    monkeypatch.setattr(worktree, "prepare",
                        lambda *a, **k: captured.setdefault("base", k.get("base")) or tmp_path)
    monkeypatch.setattr(worktree, "push", lambda *a, **k: None)
    monkeypatch.setattr(worktree, "prep_worktree", lambda *a, **k: [])
    monkeypatch.setattr(coder, "code_task",
                        lambda task, cfg, **k: TaskResult(task_id=task.id,
                                                          status=TaskStatus.PASSED, attempts=1,
                                                          commit="abc"))
    monkeypatch.setattr(cli.refdoc, "upsert", lambda *a, **k: __import__("pathlib").Path("x"))

    cli.cmd_run(argparse.Namespace(id="ITEM-0017-X-replan-01", task=None, force=False), config)
    assert captured["base"] == "feat/prev"  # worktree cut from the previous attempt's branch
