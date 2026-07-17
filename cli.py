"""Command-line surface for the pipeline (design §5).

    python cli.py <command> [args]

Deterministic commands (list / show / gate) work today; run / review / night drive the
local coder + Claude review; plan is stubbed until M2 and degrades to printed M0 guidance
instead of crashing, so the command surface is stable now.

Requires deps:  pip install -r requirements.txt
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

import policy
import refdoc
import store
from schemas import BacklogItem, ItemStatus, ItemType, Plan, Task, TaskResult, TaskStatus


def _runs_dir(config: dict) -> Path:
    return Path(config["paths"]["runs_dir"])


def _load_plan(item_id: str, config: dict) -> Plan | None:
    p = _runs_dir(config) / f"run-{item_id}" / "plan.json"
    return Plan.model_validate_json(p.read_text()) if p.exists() else None


def _load_results(item_id: str, config: dict) -> list[TaskResult]:
    run = _runs_dir(config) / f"run-{item_id}"
    if not run.exists():
        return []
    return [
        TaskResult.model_validate_json(p.read_text()) for p in sorted(run.glob("result-*.json"))
    ]


def _task_passed(
    item_id: str, task_id: str, config: dict, cwd: str | Path | None = None
) -> bool:
    """True if this task already has a stored PASSED result with a commit AND that commit's code is
    actually present in the worktree at `cwd` — so a re-run can skip it instead of re-invoking the
    model (which would clobber the committed work).

    The worktree-reachability check is essential in night GRAPH mode, which re-cuts each item's
    worktree fresh from the integration tip on every run. A PRIOR run's commit is then absent (its
    feat branch was pruned), so a stored PASS is stale: skipping on it would integrate the item's
    RED tests with NO implementation (the empty-integration bug). When the stored commit isn't an
    ancestor of the worktree HEAD, the code isn't there — so we DON'T skip, we re-run. In the
    same-worktree `pipe run` re-run case the commit IS an ancestor, so the skip still applies.
    """
    import subprocess

    p = _runs_dir(config) / f"run-{item_id}" / f"result-{task_id}.json"
    if not p.exists():
        return False
    result = TaskResult.model_validate_json(p.read_text())
    if not (result.status == TaskStatus.PASSED and result.commit):
        return False
    if cwd is not None:
        reachable = subprocess.run(
            ["git", "-C", str(cwd), "merge-base", "--is-ancestor", result.commit, "HEAD"],
            capture_output=True,
        )
        if reachable.returncode != 0:
            return False  # commit not in this worktree -> stored PASS is stale, must re-run
    return True


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_check_tests(args, config) -> int:
    """Scan staged RED tests for structural defects — tests no implementation can pass (so the
    coder would burn every attempt on them). Reports per item/test; exit 1 if any found."""
    import test_sanity

    runs_dir = _runs_dir(config)
    items = store.load_backlog(config["paths"]["backlog_dir"])
    ids = [args.id] if getattr(args, "id", None) else [i.id for i in items]
    found = 0
    for iid in ids:
        for tf in sorted((runs_dir / f"run-{iid}" / "staged").rglob("test_*.py")):
            defects = test_sanity.scan_file(tf)
            for d in defects:
                found += 1
                print(f"DEFECT  {iid}  {tf.name}\n    {d}")
    if not found:
        print(f"no defective staged tests found ({len(ids)} item(s) scanned)")
    return 1 if found else 0


_STALE_MINUTES = 30  # non-done run not updated in this long → likely dead (reboot / crash)


def _stale_check(st: dict) -> tuple[bool, str]:
    """Return (is_stale, age_str). Stale = non-done and last update > _STALE_MINUTES ago."""
    from datetime import datetime, timezone

    phase = st.get("phase", "?")
    if phase == "done":
        return False, ""
    updated_raw = st.get("updated", "")
    if not updated_raw:
        return False, ""
    try:
        updated = datetime.fromisoformat(updated_raw)
        # status.py writes naive local time; compare against local now
        now = datetime.now()
        if updated.tzinfo is not None:
            now = datetime.now(tz=timezone.utc)
        age_minutes = (now - updated).total_seconds() / 60
        if age_minutes >= _STALE_MINUTES:
            h, m = divmod(int(age_minutes), 60)
            age_str = f"{h}h {m}m" if h else f"{m}m"
            return True, age_str
    except (ValueError, TypeError):
        pass
    return False, ""


def _resume_command(st: dict) -> str:
    """Best-guess re-invocation command for a stale run based on its last known state."""
    # Night graph runs always have 'total' written by _night_graph; single pipe-run items don't.
    if "total" in st:
        return "pipe night --graph --yes"
    item = st.get("item", "")
    if item:
        task = st.get("task", "")
        cmd = f"pipe run {item}"
        if task:
            cmd += f" --task {task}"
        return cmd
    return "pipe night --graph --yes"


def cmd_status(args, config) -> int:
    """Show what the harness is doing right now (the live run status) + last-run timings."""
    import status

    runs_dir = config["paths"]["runs_dir"]
    st = status.read(runs_dir)
    if not st:
        print("no run status yet — nothing has dispatched")
        return 0
    phase = st.get("phase", "?")
    live = phase not in ("done",)
    stale, age = _stale_check(st)

    label = "STALE" if stale else ("RUNNING" if live else "finished")
    print(f"run {st.get('run', '?')} — {label} (phase: {phase})")
    print(f"  updated: {st.get('updated', '?')}")
    if st.get("item"):
        line = f"  current: {st['item']}"
        if st.get("task"):
            line += f" / {st['task']} [{st.get('executor', '?')}]"
        print(line)
    if st.get("last_task_result"):
        print(f"  last task: {st['last_task_result']}")
    prog = [f"{k}={st[k]}" for k in ("integrated", "blocked", "attempted", "total", "never_ready")
            if k in st]
    if prog:
        print(f"  progress: {', '.join(prog)}")
    if phase == "done":
        print(f"  result: {st.get('integrated', '?')} integrated, {st.get('blocked', '?')} blocked, "
              f"{st.get('never_ready', '?')} never-ready in {st.get('duration_s', '?')}s "
              f"— {st.get('stop_reason', '')}")
        if st.get("integration_pr"):
            print(f"  PR: {st['integration_pr']}")
    if stale:
        cmd = _resume_command(st)
        print(f"\n  *** SESSION APPEARS DEAD (last update {age} ago — reboot or crash?) ***")
        print(f"  To resume:  {cmd}")
    return 0


def cmd_list(args, config) -> int:
    items = store.load_backlog(config["paths"]["backlog_dir"])
    if not items:
        print("backlog is empty")
        return 0
    w = max(len("ID"), *(len(i.id) for i in items))
    print(f"{'ID':<{w}} {'TYPE':<6} {'STATUS':<8} {'SIZE':<6} TITLE")
    for i in items:
        size = (
            str(i.size_tasks)
            if i.size_tasks is not None
            else (i.effort_bucket.value if i.effort_bucket else "-")
        )
        print(f"{i.id:<{w}} {i.type.value:<6} {i.status.value:<8} {size:<6} {i.title}")
    return 0


def cmd_show(args, config) -> int:
    items = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}
    item = items.get(args.id)
    if not item:
        print(f"no such item: {args.id}")
        return 1
    print(f"{item.id}  [{item.type.value}/{item.status.value}]  {item.title}")
    if item.depends_on:
        print(f"  depends_on: {', '.join(item.depends_on)}")
    plan = _load_plan(args.id, config)
    if not plan:
        print("  no plan yet — run: plan", args.id)
        return 0
    print(f"  plan: {len(plan.tasks)} task(s), critical-path depth {plan.critical_path_depth()}")
    for t in plan.topo_order():
        res = _runs_dir(config) / f"run-{args.id}" / f"result-{t.id}.json"
        status = "done" if res.exists() else "pending"
        print(f"    {t.id:<6} [{t.executor.value:<6}] {status:<8} {t.title}")
    return 0


def cmd_rm(args, config) -> int:
    backlog_dir = config["paths"]["backlog_dir"]
    items = {i.id: i for i in store.load_backlog(backlog_dir)}
    item = items.get(args.id)
    if not item:
        print(f"no such item: {args.id}")
        return 1
    if not args.yes:
        print(f"about to DELETE {item.id}  [{item.type.value}/{item.status.value}]  {item.title}")
        print(f"this removes {item.id}.md from disk (recoverable via git until committed).")
        if input("delete? [y/N] ").strip().lower() not in ("y", "yes"):
            print("aborted")
            return 1
    store.delete_item(args.id, backlog_dir)
    run = _runs_dir(config) / f"run-{args.id}"
    note = f"  (run artifacts remain at {run} — remove by hand if desired)" if run.exists() else ""
    print(f"deleted {args.id}{note}")
    return 0


def _slug_from_title(title: str) -> str:
    """CamelCase alnum slug from a title: 'Add de-ID pre-check' -> 'AddDeIDPrecheck'."""
    words = re.findall(r"[A-Za-z0-9]+", title)
    return "".join(w[:1].upper() + w[1:] for w in words) or "Item"


def _next_item_id(items: list[BacklogItem], slug: str) -> str:
    """Next ITEM-NNNN-<slug> id: max existing NNNN + 1, zero-padded to 4 (design §14)."""
    nums = [int(m.group(1)) for i in items if (m := re.match(r"ITEM-(\d+)", i.id))]
    return f"ITEM-{max(nums, default=-1) + 1:04d}-{slug}"


_REPLAN_SUFFIX = re.compile(r"-replan-\d+$")


def _replan_root(item_id: str) -> str:
    """The base id with any trailing ``-replan-NN`` stripped, so re-plans always chain off the
    original item: re-planning ``ITEM-17-X-replan-01`` yields ``…-replan-02``, never a nested id."""
    return _REPLAN_SUFFIX.sub("", item_id)


def _next_replan_id(items: list[BacklogItem], source_id: str) -> tuple[str, int]:
    """(new_id, attempt) for re-planning ``source_id``. The counter is global per root — the
    next ``-replan-NN`` spans every existing attempt of that root — and keeps the root's ITEM
    number so lineage is obvious (number uniqueness is traded for a readable attempt chain)."""
    root = _replan_root(source_id)
    pat = re.compile(re.escape(root) + r"-replan-(\d+)$")
    used = [int(m.group(1)) for i in items if (m := pat.fullmatch(i.id))]
    n = max(used, default=0) + 1
    return f"{root}-replan-{n:02d}", n


def _replan_base(source_branch: str | None, config: dict) -> str | None:
    """The committish a re-plan's run should build on: the source attempt's branch if it exists
    and is NOT yet merged into the guard base (so the incremental plan builds on the unmerged
    work); otherwise None (→ cut from main, which already contains the merged work)."""
    import worktree

    if not source_branch:
        return None
    guard_base = config.get("git", {}).get("base_branch", "main")
    ref = worktree.branch_ref(".", source_branch)
    if ref and not worktree.is_merged(".", ref, guard_base):
        return ref
    return None


def cmd_new(args, config) -> int:
    backlog_dir = config["paths"]["backlog_dir"]
    items = store.load_backlog(backlog_dir)
    slug = _slug_from_title(args.slug or args.title)
    item = BacklogItem(
        id=_next_item_id(items, slug),
        title=args.title,
        type=ItemType(args.type),
        status=ItemStatus(args.status),
        priority=args.priority,
        tracker_ref=args.tracker_ref,
        depends_on=[d.strip() for d in args.depends_on.split(",") if d.strip()],
        created=date.today(),
        updated=date.today(),
        description=args.description or "TODO: describe scope / acceptance criteria.",
    )
    path = store.save_item(item, backlog_dir)
    print(f"created {item.id}  [{item.type.value}/{item.status.value}]  {item.title}")
    print(f"  {path}")
    return 0


def cmd_plan(args, config) -> int:
    backlog_dir = config["paths"]["backlog_dir"]
    items = {i.id: i for i in store.load_backlog(backlog_dir)}
    item = items.get(args.id)
    if not item:
        print(f"no such item: {args.id}")
        return 1

    plan: Plan | None = None
    try:
        import planner

        plan = planner.plan_feature(
            item, config,
            autonomous=getattr(args, "autonomous", False),
            prior_plan=getattr(args, "prior_plan", None),
        )
        store.save_plan(plan, config["paths"]["runs_dir"])
        print(f"planned {args.id}: {len(plan.tasks)} task(s)")
    except NotImplementedError:
        # M0: Claude does PLAN by hand and saves plan.json — pick it up if it's there.
        plan = _load_plan(args.id, config)
        if plan is None:
            print(f"PLAN is not automated yet (M2). Do M0 by hand for {args.id}:")
            print(
                "  1. Ask Claude to break this item into envelope-sized tasks + a FAILING test each."
            )
            print(
                f"  2. Save the Plan JSON to {config['paths']['runs_dir']}/run-{args.id}/plan.json"
            )
            print(
                "  3. Commit the test files, then re-run `plan` to record it, and run / gate the tasks."
            )

    if plan is None:
        # Stubbed PLAN with no hand-written plan.json: nothing was produced, so leave the
        # item and the living reference doc untouched (guidance was already printed above).
        return 0

    item.size_tasks = len(plan.tasks)
    item.status = ItemStatus.PLANNED
    item.updated = date.today()
    store.save_item(item, backlog_dir)

    # Documented side-effect (design §14): keep the living reference doc in sync.
    path = refdoc.upsert(item, plan, config)
    print(f"reference doc updated: {path}")
    return 0


def cmd_re_plan(args, config) -> int:
    """Re-plan an item that didn't come out as expected, keeping the overall behaviour.

    Creates a NEW backlog item ``<root>-replan-NN`` — the original item, its run and its PR are
    left intact for the audit trail — seeded with the source item's full context PLUS a
    corrective note that steers PLAN away from the previous miss (identical inputs would just
    reproduce the same plan). It then PLANs the new item and STOPS at the human plan-review gate;
    pass ``--run`` to dispatch straight through to code/review/PR.
    """
    backlog_dir = config["paths"]["backlog_dir"]
    items = store.load_backlog(backlog_dir)
    src = {i.id: i for i in items}.get(args.id)
    if not src:
        print(f"no such item: {args.id}")
        return 1

    new_id, attempt = _next_replan_id(items, args.id)

    # The corrective feedback is the whole point — never silently skip it. Prefer --note; if
    # absent, prompt. Under cron/no-tty the prompt EOFs and we proceed with a visible warning.
    note = (getattr(args, "note", None) or "").strip()
    if not note:
        try:
            note = input(
                "What did the previous attempt get wrong? (the re-plan is steered by this)\n> "
            ).strip()
        except EOFError:
            note = ""
    if not note:
        print("  ⚠ no re-plan guidance given — the new plan may reproduce the same result")

    base_title = re.sub(r"\s*\(re-plan \d+\)$", "", src.title)
    guidance = (
        f"\n\n## Re-plan guidance (attempt {attempt:02d})\n"
        f"Supersedes `{src.id}` — the previous attempt did not meet expectations. Keep the "
        f"overall behaviour and scope; correct the plan per this feedback:\n\n"
        f"{note or '(none provided)'}\n"
    )
    new_item = BacklogItem(
        id=new_id,
        title=f"{base_title} (re-plan {attempt:02d})",
        type=src.type,
        tracker_ref=src.tracker_ref,
        priority=src.priority,
        status=ItemStatus.DRAFT,
        depends_on=list(src.depends_on),
        figma_refs=list(src.figma_refs) if src.figma_refs else None,
        created=date.today(),
        updated=date.today(),
        description=src.description + guidance,
    )
    path = store.save_item(new_item, backlog_dir)
    print(f"created {new_id}  (re-plan {attempt:02d} of {_replan_root(args.id)})")
    print(f"  {path}")

    # Incremental by default: feed the source item's previous plan to PLAN so it produces only
    # the corrective delta (modify/add), not the whole feature again. --fresh forces a full
    # rebuild; if there's no prior plan to build on, incremental isn't possible so we fall back.
    prior_plan = None if getattr(args, "fresh", False) else _load_plan(args.id, config)
    if getattr(args, "fresh", False):
        print("  --fresh: planning from scratch (ignoring the previous plan)")
    elif prior_plan is not None:
        print(f"  incremental: building on {len(prior_plan.tasks)} task(s) from {args.id}'s plan")
    else:
        print(f"  no prior plan for {args.id} — planning from scratch")

    # PLAN the new item — INTERACTIVE like `pipe plan`, and re-plan-aware: the interview shows the
    # previous plan + figma + the note as context so answers steer the corrective delta. --autonomous
    # skips the interview (Claude infers from description + governing docs + prior plan + note).
    rc = cmd_plan(
        argparse.Namespace(
            id=new_id,
            autonomous=getattr(args, "autonomous", False),
            prior_plan=prior_plan,
        ),
        config,
    )
    if rc != 0:
        return rc

    # Record lineage + base on the new plan so the review gate and a later `pipe run` (the default
    # flow) both see them. `replan_of` lets plan-review load the previous plan to show prior work.
    # base: if the previous attempt's branch exists and is NOT yet merged into the guard base, cut
    # the new worktree from it (incremental tasks build on the unmerged code); else cut from main.
    new_plan = _load_plan(new_id, config)
    if new_plan is not None:
        new_plan.replan_of = args.id
        base = _replan_base(prior_plan.branch, config) if prior_plan is not None else None
        new_plan.base_branch = base
        store.save_plan(new_plan, config["paths"]["runs_dir"])
        if base:
            print(f"  base: run will build on unmerged branch {base!r}")
        else:
            print("  base: previous work is in main (or its branch is gone) — cutting from main")

    if getattr(args, "run", False):
        print(f"\n--run: dispatching {new_id} …")
        return cmd_run(argparse.Namespace(id=new_id, task=None, force=False), config)

    # Default (chosen gate): stop after PLAN so the human reviews before coding cycles are spent.
    print("\nnext: review the plan, then dispatch it:")
    print(f"  pipe plan-review {new_id}     # inspect (frontend plans embed a UI prototype)")
    print(f"  pipe run {new_id}             # dispatch once you're happy")
    return 0


def cmd_plan_review(args, config) -> int:
    import plan_review

    run = _runs_dir(config) / f"run-{args.id}"
    html_path = run / "plan-review.html"

    if args.stop:
        plan_review.stop_review(str(html_path), config)
        print(f"stopped plan-review annotator for {args.id}")
        return 0

    if getattr(args, "approve", False):
        # The deliberate "planned AND reviewed" act that makes the item eligible for
        # unattended `pipe night` dispatch. Bound to the exact plan.json (design §10/§18).
        try:
            path = store.approve_plan(args.id, config["paths"]["runs_dir"],
                                      getattr(args, "approver", "human"))
        except FileNotFoundError:
            print(f"no plan for {args.id} — run `plan {args.id}` (or do M0) first")
            return 1
        print(f"approved plan for {args.id} (recorded {path.name}); eligible for `pipe night`")
        return 0

    plan = _load_plan(args.id, config)
    if not plan:
        print(f"no plan for {args.id} — run `plan {args.id}` (or do M0) first")
        return 1
    item = {i.id: i for i in store.load_backlog(config["paths"]["backlog_dir"])}.get(args.id)

    run.mkdir(parents=True, exist_ok=True)

    # Frontend plans get a Claude-generated UI prototype embedded in the review page, so the
    # human can judge whether the plan UNDERSTOOD the screens before any coding happens.
    # Cached per plan: regenerated only when plan.json is newer than the stored prototype.
    prototype_html: str | None = None
    if not getattr(args, "no_prototype", False) and plan_review.plan_touches_frontend(plan):
        proto_path = run / "prototype.html"
        plan_path = run / "plan.json"
        stale = (not proto_path.is_file()
                 or plan_path.stat().st_mtime > proto_path.stat().st_mtime)
        if stale:
            print("frontend plan — generating UI prototype (Claude) …", flush=True)
            prototype_html = plan_review.generate_prototype(plan, item, config)
            if prototype_html:
                proto_path.write_text(prototype_html)
                print(f"  prototype saved: {proto_path}")
            else:
                print("  prototype generation failed — review continues without it")
        else:
            prototype_html = proto_path.read_text()
            print(f"  reusing cached prototype: {proto_path} (plan unchanged)")

    # Intended-design side of the comparison: Figma frames referenced by the backlog item,
    # rendered to PNG via the Figma MCP. The harness runs inside Claude Code (its "operating
    # system"), so the MCP session is reachable — no personal access token / REST call needed.
    figma_frames: list[tuple[str, str]] = []
    if item and item.figma_refs:
        print(f"  fetching {len(item.figma_refs)} figma frame(s) via MCP …", flush=True)
        figma_frames = plan_review.fetch_figma_frames(item.figma_refs, run, config=config)
        print(f"  figma frames: {len(figma_frames)}/{len(item.figma_refs)} rendered")

    # Re-plan reviews show the full picture: load the previous attempt's plan so the review page
    # renders what was already built beside the corrective delta (see render_plan_html).
    prior_plan = _load_plan(plan.replan_of, config) if plan.replan_of else None
    if plan.replan_of:
        print(f"  re-plan of {plan.replan_of} — showing prior plan "
              f"({len(prior_plan.tasks) if prior_plan else 0} task(s)) in the review")

    html_path.write_text(
        plan_review.render_plan_html(
            plan, item, config, prototype_html, figma_frames, prior_plan=prior_plan
        )
    )
    print(f"rendered plan review: {html_path}")

    if args.render_only:
        return 0
    # Opens the pinned annotator (lavish) locally for element/text/DAG-node feedback.
    plan_review.open_review(str(html_path), config)
    return 0


def _dispatch_item(
    item_id: str, plan: Plan, config: dict, *, only_task: str | None = None,
    force: bool = False, verbose: bool = True, base: str | None = None, push: bool = True,
) -> dict:
    """Shared CODE-stage core for `pipe run` and `pipe night` (design §14): tear down the
    plan-review annotator, prepare the per-item worktree, code the tasks (gated, escalating),
    push the branch, and set the item status (REVIEW / CODING / BLOCKED).

    Returns an outcome dict: rc, status, blocked, all_done, results, worktree, error.
    """
    import time

    import coder
    import plan_review
    import status
    import test_sanity
    import worktree

    backlog_dir = config["paths"]["backlog_dir"]
    runs_dir = config["paths"]["runs_dir"]
    item_t0 = time.monotonic()

    def say(*a, **k):
        if verbose:
            print(*a, **k)

    # Moving to dispatch concludes the plan-review gate — tear down the annotator so its
    # lavish server never lingers (design §5). No-op if plan-review was never opened.
    review_html = _runs_dir(config) / f"run-{item_id}" / "plan-review.html"
    if review_html.exists():
        plan_review.stop_review(str(review_html), config)

    # Git model (design §14): dispatch runs in a per-item worktree cut from `main` — unless a base
    # is given (night graph mode: the integration tip) or the plan pins one (`pipe re-plan` sets
    # plan.base_branch to the previous attempt's unmerged branch so the re-plan builds on it).
    effective_base = base if base is not None else plan.base_branch
    if effective_base:
        say(f"  base: cutting worktree from {effective_base!r}")
    try:
        wt = worktree.prepare(".", config, item_id, plan.branch, base=effective_base)
    except worktree.DispatchGuardError as exc:
        say(f"cannot dispatch {item_id}: {exc}")
        return {"rc": 1, "status": None, "blocked": False, "all_done": False,
                "results": [], "worktree": None, "error": str(exc)}
    cwd = str(wt)

    # Provision the worktree's dependency env (e.g. pnpm install) before coding, so gates run
    # against real deps rather than falsely escalating on a bare checkout (design §14).
    for cmd, ok, log in worktree.prep_worktree(wt, config):
        say(f"  prep: {cmd} … {'ok' if ok else 'FAILED'}")
        if not ok:
            say(log[-500:])

    item = {i.id: i for i in store.load_backlog(backlog_dir)}.get(item_id)
    tasks = [t for t in plan.topo_order() if (only_task is None or t.id == only_task)]
    whole_item = only_task is None

    if item is not None and whole_item:
        item.status = ItemStatus.CODING
        item.updated = date.today()
        store.save_item(item, backlog_dir)

    # Tasks that already have a committed PASSED result satisfy downstream dependencies.
    passed_ids = {t.id for t in plan.tasks if _task_passed(item_id, t.id, config, cwd=cwd)}
    run_ok = True  # did every task we actually attempted this invocation pass? (return code)
    for t in tasks:
        if not force and t.id in passed_ids:
            say(f"skip {t.id} [{t.executor.value}] … already PASSED")
            continue
        unmet = [d for d in t.depends_on if d not in passed_ids]
        if unmet:
            # Don't burn a model call on a task whose upstream isn't in place — that would
            # just produce a spurious escalation. Leave it pending for a later re-run.
            say(f"skip {t.id} [{t.executor.value}] … waiting on {', '.join(unmet)}")
            run_ok = False
            continue
        # A structurally-defective test can't be passed by any code — escalate it straight to a
        # human instead of burning 4 local + N Claude attempts on the impossible (learned: the
        # T5 422-trap and the ':1' jsonb/bind-param class both wasted 10 attempts each).
        defects = test_sanity.scan_file(Path(cwd) / t.test_file) if t.test_file else []
        if defects:
            say(f"skip {t.id} [{t.executor.value}] … DEFECTIVE TEST (human fix): {defects[0][:80]}")
            store.save_result(
                TaskResult(task_id=t.id, status=TaskStatus.ESCALATED, attempts=0,
                           gate_log="defective test: " + " | ".join(defects), executor=t.executor),
                item_id, runs_dir,
            )
            run_ok = False
            continue
        say(f"coding {t.id} [{t.executor.value}] … ", end="", flush=True)
        status.update(runs_dir, item=item_id, task=t.id, phase="coding",
                      executor=t.executor.value)
        task_t0 = time.monotonic()
        result = coder.code_task(t, config, cwd=cwd)
        result.duration_s = round(time.monotonic() - task_t0, 1)  # timing per task, per execution
        store.save_result(result, item_id, runs_dir)
        suffix = f" commit={result.commit[:10]}" if result.commit else ""
        say(f"{result.status.value.upper()} (attempts={result.attempts}) "
            f"[{result.duration_s}s]{suffix}")
        status.update(runs_dir, task=t.id, phase="gated",
                      last_task_result=f"{t.id}:{result.status.value}:{result.duration_s}s")
        for attempt in result.history:
            say(f"    attempt {attempt.n}: failed={attempt.gate_failed}")
        if result.status == TaskStatus.PASSED and result.commit:
            passed_ids.add(t.id)
        else:
            run_ok = False
            if result.gate_log:
                say(result.gate_log[:800])
            # Keep going — independent tasks still run, so escalations accumulate and the
            # threshold below can route the whole item to a human (design §11).
            say(f"escalated {t.id} — hand this task to Claude/human, then re-run")

    # Push the branch (no PR — that opens at REVIEW). Best-effort; won't block on no remote.
    # Skipped in night graph mode (push=False): the item integrates into the night branch locally,
    # so pushing per-item feat branches would just litter the remote with obsolete refs.
    if push:
        worktree.push(wt, plan.branch)

    final_results = _load_results(item_id, config)
    max_abs, max_ratio = policy.escalation_threshold(config)
    blocked = policy.should_block_item(
        final_results, len(plan.tasks), max_absolute=max_abs, max_ratio=max_ratio
    )
    all_done = all(t.id in passed_ids for t in plan.tasks)

    # Item-level gates: whole-program checks (frontend tsc/eslint) deferred from per-task now that
    # every task's files exist — no more forward-refs to unbuilt components (design §14). A failure
    # here blocks the item (don't integrate broken types) rather than escalating one task.
    item_gate_fail = None
    if whole_item and all_done and config.get("gates", {}).get("defer_whole_program", False):
        import gates

        whole: dict[str, str] = {}
        for t in plan.tasks:
            tf = list(t.target_files) + ([t.test_file] if t.test_file else [])
            _, w = gates.split_scoped_whole(t.gate, tf)
            whole.update(w)
        if whole:
            say(f"  item-level gates ({', '.join(whole)}) …")
            res = gates.run_whole_program_gates(
                whole, cwd=cwd, pythonpath_roots=config.get("gates", {}).get("pythonpath_roots", [])
            )
            if not res.ok:
                # The whole-program gate never reached the coder (it's deferred, run once here) —
                # so a fixable product type error would just dead-end at a block. Route it back:
                # map each erroring, non-test path to the owned repo-relative file and let the coder
                # repair it in-loop (local-first, then Claude) before giving up.
                import os
                import shlex

                owned = {f for t in plan.tasks for f in t.target_files}
                bases = [""]
                for c in whole.values():
                    toks = shlex.split(c)
                    if "-C" in toks:
                        bases.append(toks[toks.index("-C") + 1])

                def _resolve(ep: str) -> str | None:
                    for b in bases:
                        cand = os.path.normpath(os.path.join(b, ep)) if b else ep
                        if (Path(cwd) / cand).is_file():
                            return cand
                    return None

                to_fix: list[str] = []
                for ep in gates.tsc_error_paths(res.log):
                    if gates._TEST_PATH.search(ep):
                        continue  # test-file errors are tolerated, not the coder's to fix
                    rel = _resolve(ep)
                    if rel and (rel in owned or not owned):
                        to_fix.append(rel)
                to_fix = sorted(set(to_fix))

                repaired = False
                if to_fix and config.get("gates", {}).get("repair_whole_program", True):
                    say(f"  item-level {res.failed!r} failed — repairing {len(to_fix)} owned "
                        f"file(s) in-loop (local→Claude) …")
                    ok2, res2, note = coder.repair_whole_program_gate(
                        whole, to_fix, config, cwd=cwd,
                        pythonpath_roots=config.get("gates", {}).get("pythonpath_roots", []),
                        gate_log=res.log,
                    )
                    if ok2:
                        coder._commit(Path(cwd), f"{item_id}: repair whole-program {res.failed} — {note}")
                        say(f"  item-level gate {res.failed!r} REPAIRED: {note}")
                        repaired = True
                    else:
                        res = res2
                if not repaired:
                    item_gate_fail = res
                    all_done = False
                    say(f"  item-level gate {res.failed!r} FAILED:\n{res.log[:800]}")
            elif res.log:
                say(f"  item-level gates passed (tolerated: {res.log})")

    blocked = blocked or item_gate_fail is not None
    item_status: ItemStatus | None = None

    if item is not None and whole_item:
        if blocked:
            if item_gate_fail is not None:
                item.status = ItemStatus.BLOCKED
                say(f"BLOCKED {item.id}: item-level gate {item_gate_fail.failed!r} failed — human")
            else:
                n = policy.escalation_count(final_results)
                item.status = ItemStatus.BLOCKED
                say(
                    f"BLOCKED {item.id}: {n}/{len(plan.tasks)} task(s) escalated "
                    f"(threshold {max_abs} abs / {int(max_ratio * 100)}%) — human decision required"
                )
        else:
            item.status = ItemStatus.REVIEW if all_done else ItemStatus.CODING
        item.updated = date.today()
        store.save_item(item, backlog_dir)
        refdoc.upsert(item, plan, config, results=final_results)
        item_status = item.status

    # Whole-item runs succeed only when the whole plan is done and unblocked; a scoped
    # --task run reports just whether the task(s) it attempted passed.
    ok = (all_done and not blocked) if whole_item else run_ok
    item_duration = round(time.monotonic() - item_t0, 1)  # timing per item, per execution
    return {"rc": 0 if ok else 1, "status": item_status, "blocked": blocked, "all_done": all_done,
            "results": final_results, "worktree": cwd, "error": None,
            "duration_s": item_duration}


def cmd_run(args, config) -> int:
    plan = _load_plan(args.id, config)
    if not plan:
        print(f"no plan for {args.id} — run `plan {args.id}` (or do M0) first")
        return 1
    outcome = _dispatch_item(args.id, plan, config, only_task=args.task, force=args.force)
    return outcome["rc"]


def cmd_gate(args, config) -> int:
    import gates

    plan = _load_plan(args.id, config)
    if not plan:
        print(f"no plan for {args.id} — nothing to gate")
        return 1
    task: Task | None = next((t for t in plan.tasks if t.id == args.task), None)
    if not task:
        print(f"no task {args.task} in plan {args.id}")
        return 1
    result = gates.run_gates(task.gate)
    if result.ok:
        print(f"PASS  {args.id}/{task.id}  ({', '.join(task.gate.applicable())})")
        return 0
    print(f"FAIL  {args.id}/{task.id}  gate={result.failed}")
    print(result.log)
    return 1


def cmd_review(args, config) -> int:
    backlog_dir = config["paths"]["backlog_dir"]
    plan = _load_plan(args.id, config)
    if not plan:
        print(f"no plan for {args.id}")
        return 1
    item = {i.id: i for i in store.load_backlog(backlog_dir)}.get(args.id)
    results = _load_results(args.id, config)

    import reviewer

    # REVIEW reads the branch diff, so it must run in the item's worktree (design §14).
    wt = Path(config.get("git", {}).get("worktrees_dir", "worktrees")) / args.id
    cwd = str(wt) if wt.exists() else "."
    summary = reviewer.review_and_pr(plan, config, cwd=cwd, results=results)
    reviewed = summary.get("reviewed", False)
    if reviewed:
        print(f"reviewed {args.id}: sign-off={summary['signoff']}, "
              f"PR={summary.get('pr_url') or '(not opened — gh unavailable)'}")
    else:
        print(f"nothing to review for {args.id}: {summary.get('reason')}")

    if item is not None:
        item.status = ItemStatus.DONE if reviewed else ItemStatus.REVIEW
        item.updated = date.today()
        store.save_item(item, backlog_dir)
        path = refdoc.upsert(item, plan, config, results=results)
        print(f"reference doc updated: {path}")
    return 0


# --------------------------------------------------------------------------- #
# night — unattended batch dispatch of an approved backlog (design §18)
# --------------------------------------------------------------------------- #
def _backend_reachable(config: dict) -> bool:
    """True if the local-model backend answers on /models — the concrete "the backend is up"
    check (a machine with no local model server running fails here)."""
    import urllib.request

    backend = config.get("backend", {})
    url = backend.get("base_url", "").rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {backend.get('api_key', '')}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310 (fixed local endpoint)
            return 200 <= r.status < 300
    except Exception:
        return False


def _claude_available(config: dict) -> bool:
    """True if the REVIEW engine (Claude CLI) is on PATH. SDK mode validates its key at call time."""
    import shutil

    claude = config.get("claude", {})
    if claude.get("mode", "cli") != "cli":
        return True
    return shutil.which(claude.get("cli_cmd", "claude").split()[0]) is not None


def _supersede_night_prs(config: dict, keep_branch: str) -> None:
    """Close open `night/*` draft PRs (except keep_branch's) and delete their remote branches — a
    fresh run rebuilds from main, so prior night integration PRs are obsolete. Best-effort via gh;
    silently no-ops if gh is absent/unauthenticated so an unattended run never breaks on cleanup."""
    import json
    import subprocess

    try:
        proc = subprocess.run(
            ["gh", "pr", "list", "--state", "open", "--json", "number,headRefName", "--limit", "100"],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            return
        prs = json.loads(proc.stdout or "[]")
    except (FileNotFoundError, json.JSONDecodeError):
        return
    for pr in prs:
        ref = pr.get("headRefName", "")
        if ref.startswith("night/") and ref != keep_branch:
            subprocess.run(
                ["gh", "pr", "close", str(pr["number"]), "--delete-branch",
                 "--comment", "Superseded by a newer night run (harness auto-prune)."],
                capture_output=True, text=True,
            )


def _night_preflight(config: dict, *, chain_review: bool) -> str | None:
    """Refuse to start a night run unless it can actually complete: clean `main`, a reachable
    local backend, and — if chaining review — an available Claude CLI. Fail
    early with a message, never mid-run."""
    import worktree

    base = config.get("git", {}).get("base_branch", "main")
    try:
        worktree.assert_on_clean_base(".", base, ignore=worktree.harness_paths(config))
    except worktree.DispatchGuardError as exc:
        return str(exc)
    if not _backend_reachable(config):
        return (
            f"local model backend unreachable at {config.get('backend', {}).get('base_url')!r} — "
            "start your local model server (or point backend.base_url at it) before dispatching"
        )
    if chain_review and not _claude_available(config):
        return "chain_review is on but the Claude CLI is not on PATH — REVIEW needs it"
    return None


def _plan_est_tokens(plan: Plan) -> int:
    """Summed planner output-token estimate for an item — the v1 night token meter."""
    return sum(t.est_output_tokens or 0 for t in plan.tasks)


def _write_night_journal(runs_dir: Path, summary: dict) -> Path:
    import json

    run = runs_dir / f"night-{summary['started']}"
    run.mkdir(parents=True, exist_ok=True)
    (run / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    total = summary.get("duration_s")
    lines = [
        f"# Night run {summary['started']}",
        f"\nstop reason: **{summary['stop_reason'] or 'queue drained'}**",
        f"\ndispatched: {len(summary['items'])} | blocked: {summary['blocked']} | "
        f"est. tokens: {summary['tokens']}"
        + (f" | total wall-clock: **{total}s**" if total is not None else ""),
        "\n| item | status | duration | PR |",
        "| --- | --- | --- | --- |",
        *(
            f"| {e['id']} | {e['status']} | "
            f"{(str(e['duration_s']) + 's') if e.get('duration_s') is not None else '-'} | "
            f"{e.get('pr_url') or '-'} |"
            for e in summary["items"]
        ),
    ]
    if summary["deferred"]:
        lines.append("\ndeferred (deps not yet merged): " + ", ".join(summary["deferred"]))
    (run / "summary.md").write_text("\n".join(lines) + "\n")
    return run


def cmd_night(args, config) -> int:
    from datetime import datetime

    backlog_dir = config["paths"]["backlog_dir"]
    runs_dir = _runs_dir(config)

    limits = policy.night_limits(config)
    if args.max_items is not None:
        limits["max_items"] = args.max_items
    if args.token_budget is not None:
        limits["token_budget"] = args.token_budget
    if args.no_review:
        limits["chain_review"] = False
    if getattr(args, "graph", False):
        limits["graph_mode"] = True
    draft = not args.ready

    # Selection: PLANNED + approved, deps already done. Approval is required unless configured off.
    items = store.load_backlog(backlog_dir)
    if limits["require_approved"]:
        approved = lambda i: store.plan_approved(i.id, runs_dir)  # noqa: E731
    else:
        approved = lambda i: _load_plan(i.id, config) is not None  # noqa: E731

    # Graph mode (design §18): walk the whole dependency graph in one run via an integration
    # branch, rather than the one-shot "deps done at night start" selection below.
    if limits["graph_mode"]:
        return _night_graph(args, config, items, approved, limits, draft, runs_dir, backlog_dir)

    dispatchable, deferred = policy.select_dispatchable(items, approved)
    dispatchable = dispatchable[: limits["max_items"]]

    print(f"night: {len(dispatchable)} item(s) dispatchable, {len(deferred)} deferred")
    for i in dispatchable:
        plan = _load_plan(i.id, config)
        est = _plan_est_tokens(plan) if plan else 0
        print(f"  → {i.id}  [{i.type.value}]  ~{est} tok  {i.title}")
    for i in deferred:
        unmet = [d for d in i.depends_on if d]
        print(f"  · {i.id} deferred (deps not yet merged: {', '.join(unmet) or 'n/a'})")
    if not dispatchable:
        print("nothing to dispatch — plan + approve items first (`pipe plan-review <ID> --approve`)")
        return 0

    if args.dry_run:
        print("dry-run: no dispatch")
        return 0

    err = _night_preflight(config, chain_review=limits["chain_review"])
    if err:
        print(f"preflight failed: {err}")
        return 1

    if not args.yes:
        total = sum(_plan_est_tokens(p) for i in dispatchable if (p := _load_plan(i.id, config)))
        print(
            f"about to dispatch {len(dispatchable)} item(s) UNATTENDED, ~{total} est. tokens, "
            f"{'review + draft PR' if limits['chain_review'] else 'no review'} per item."
        )
        if input("proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            print("aborted")
            return 1

    started = datetime.now().strftime("%Y%m%dT%H%M%S")
    entries: list[dict] = []
    blocked_ids: list[str] = []
    consecutive = 0
    spent = 0
    stop_reason: str | None = None

    for item in dispatchable:
        stop_reason = policy.night_stop_reason(
            dispatched=len(entries), blocked=len(blocked_ids),
            consecutive_blocked=consecutive, limits=limits,
        )
        if stop_reason:
            break
        plan = _load_plan(item.id, config)
        if plan is None:
            continue  # PLANNED implies a plan.json; skip defensively if it vanished
        est = _plan_est_tokens(plan)
        if limits["token_budget"] is not None and spent + est > limits["token_budget"]:
            stop_reason = f"token budget ({limits['token_budget']}) would be exceeded"
            break

        print(f"\n=== {item.id} — {item.title} ===")
        outcome = _dispatch_item(item.id, plan, config)
        spent += est
        entry = {"id": item.id, "status": outcome["status"].value if outcome["status"] else "error",
                 "tokens": est, "pr_url": None}

        if outcome["blocked"]:
            blocked_ids.append(item.id)
            consecutive += 1
        elif outcome["error"]:
            consecutive += 1  # a guard/dispatch error is a systemic signal, like a block
        else:
            consecutive = 0
            if outcome["all_done"] and limits["chain_review"]:
                import reviewer

                print(f"reviewing {item.id} …")
                summary = reviewer.review_and_pr(
                    plan, config, cwd=outcome["worktree"], results=outcome["results"], draft=draft
                )
                entry["pr_url"] = summary.get("pr_url")
                if summary.get("reviewed"):
                    obj = {i.id: i for i in store.load_backlog(backlog_dir)}.get(item.id)
                    if obj is not None:
                        obj.status = ItemStatus.DONE
                        obj.updated = date.today()
                        store.save_item(obj, backlog_dir)
                        refdoc.upsert(obj, plan, config, results=outcome["results"])
                    entry["status"] = ItemStatus.DONE.value
                    print(f"  PR: {summary.get('pr_url') or '(not opened — gh unavailable)'}")
        entries.append(entry)

    summary = {
        "started": started, "stop_reason": stop_reason, "tokens": spent,
        "blocked": len(blocked_ids), "items": entries,
        "deferred": [i.id for i in deferred],
    }
    run = _write_night_journal(runs_dir, summary)
    done = sum(1 for e in entries if e["status"] == "done")
    print(
        f"\nnight complete: {done} done, {len(blocked_ids)} blocked, {len(entries)} dispatched. "
        f"stop: {stop_reason or 'queue drained'}. journal: {run}/summary.md"
    )
    return 0 if not blocked_ids and stop_reason is None else 1


def _graph_buildable(items, candidates, start_completed: set[str]) -> set[str]:
    """Fixpoint of ids that can *eventually* build this night: already-done ids plus every
    candidate all of whose deps are themselves buildable. A candidate outside this set is
    unreachable — it depends on something that is neither done nor an approved candidate (e.g.
    an un-approved item), so night can never satisfy it. Used only for the up-front report."""
    buildable = set(start_completed)
    changed = True
    while changed:
        changed = False
        for i in candidates:
            if i.id not in buildable and all(d in buildable for d in i.depends_on):
                buildable.add(i.id)
                changed = True
    return buildable


def _night_graph(args, config, items, approved, limits, draft, runs_dir, backlog_dir) -> int:
    """Graph-mode night (design §18): build the whole approved dependency graph in ONE unattended
    run by cutting each item's worktree from an evolving integration branch. As each item goes
    green it's merged into the integration branch, unlocking its dependents on the next pass. The
    HITL invariant holds: night merges only into the throwaway `night/<ts>` branch, never `main` —
    it ends by opening a single DRAFT PR into `main` for a human to promote."""
    import time
    from datetime import datetime

    import status
    import worktree

    run_t0 = time.monotonic()

    git_cfg = config.get("git", {})
    base = git_cfg.get("base_branch", "main")
    worktrees_dir = git_cfg.get("worktrees_dir", "worktrees")

    candidates = [i for i in items if i.status == ItemStatus.PLANNED and approved(i)]
    start_completed = {i.id for i in items if i.status == ItemStatus.DONE}
    ready_now = policy.next_ready(candidates, start_completed, set())
    buildable = _graph_buildable(items, candidates, start_completed)

    print(
        f"night (graph): {len(candidates)} approved item(s) — {len(ready_now)} ready now, "
        f"the rest unlock as deps integrate"
    )
    for i in candidates:
        plan = _load_plan(i.id, config)
        est = _plan_est_tokens(plan) if plan else 0
        if i in ready_now:
            tag = "ready"
        elif i.id in buildable:
            tag = "unlocks as deps integrate"
        else:
            unmet = [d for d in i.depends_on if d not in buildable]
            tag = f"UNREACHABLE — deps never built: {', '.join(unmet)}"
        print(f"  → {i.id}  [{i.type.value}]  ~{est} tok  ({tag})")

    if not ready_now:
        print("nothing ready — approve the root items first (`pipe plan-review <ID> --approve`)")
        return 0
    if args.dry_run:
        print("dry-run: no dispatch")
        return 0

    err = _night_preflight(config, chain_review=limits["chain_review"])
    if err:
        print(f"preflight failed: {err}")
        return 1

    if not args.yes:
        total = sum(_plan_est_tokens(p) for i in candidates if (p := _load_plan(i.id, config)))
        cap = min(len(candidates), limits["max_items"])
        print(
            f"about to GRAPH-dispatch up to {cap} item(s) UNATTENDED into one integration branch, "
            f"~{total} est. tokens, {'review + draft PR' if limits['chain_review'] else 'no review'}"
            f" per item, then one draft PR into {base}."
        )
        if input("proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            print("aborted")
            return 1

    started = datetime.now().strftime("%Y%m%dT%H%M%S")
    int_branch = f"night/{started}"

    # Stand up the integration branch in its own worktree cut from `main`; merges happen there,
    # so the pipe working copy never leaves a clean `main`. Clear stale item worktrees first.
    try:
        worktree.assert_on_clean_base(".", base, ignore=worktree.harness_paths(config))
    except worktree.DispatchGuardError as exc:
        print(f"preflight failed: {exc}")
        return 1
    worktree.remove(".", worktrees_dir, "__integration__")
    for i in candidates:
        worktree.remove(".", worktrees_dir, i.id)
    # Branch hygiene (design §14): a fresh run rebuilds from main, so prior per-item feat/* and
    # superseded night/* branches (and their draft PRs) are obsolete. Prune them so the repo
    # doesn't accumulate refs run-over-run. Keeps this run's integration branch. Opt-out via config.
    if config.get("git", {}).get("auto_prune_branches", True):
        pruned = worktree.prune_branches(".", keep=(int_branch,))
        if pruned:
            print(f"pruned {len(pruned)} stale local branch(es)")
        _supersede_night_prs(config, keep_branch=int_branch)
    int_wt = worktree.ensure_integration_worktree(".", worktrees_dir, int_branch, base)

    completed = set(start_completed)
    attempted: set[str] = set()
    entries: list[dict] = []
    blocked_ids: list[str] = []
    spent = 0
    stop_reason = "graph drained"

    while True:
        if len(attempted) >= limits["max_items"]:
            stop_reason = f"max_items ({limits['max_items']}) reached"
            break
        ready = policy.next_ready(candidates, completed, attempted)
        if not ready:
            break
        item = ready[0]  # stable backlog order; serial so overlapping-file items can't collide
        attempted.add(item.id)
        plan = _load_plan(item.id, config)
        if plan is None:
            continue  # PLANNED implies a plan.json; skip defensively if it vanished

        print(f"\n=== {item.id} — {item.title} ===")
        import status as _status

        _status.update(runs_dir, run=started, phase="dispatch", item=item.id, task=None,
                       integrated=len([e for e in entries if e.get("integrated")]),
                       blocked=len(blocked_ids), attempted=len(attempted),
                       total=len(candidates))
        outcome = _dispatch_item(item.id, plan, config, base=int_branch, push=False)
        spent += _plan_est_tokens(plan)
        entry = {
            "id": item.id, "tokens": _plan_est_tokens(plan), "pr_url": None, "integrated": False,
            "status": outcome["status"].value if outcome["status"] else "error",
            "duration_s": outcome.get("duration_s"),  # timing per item, per execution
        }

        # Integrate ONLY complete items. `not all_done` means a task escalated (or was skipped
        # for an unmet dep) — integrating that would ship a skeleton with missing tables/code and
        # let its dependents build on a gap. An incomplete item defers, like a block, so its
        # dependents wait rather than compound the hole (learned the hard way: below-threshold
        # escalations were integrating 4/13-task shells that didn't even compose).
        if outcome["blocked"] or outcome["error"] or not outcome["all_done"]:
            blocked_ids.append(item.id)
            if not outcome["all_done"] and not (outcome["blocked"] or outcome["error"]):
                entry["status"] = "incomplete"
                print(f"  {item.id} incomplete (not all tasks passed) — not integrated, deferred")
            entries.append(entry)
            continue

        # Green → REVIEW (fix commits land on the item branch first) → integrate into night branch.
        if limits["chain_review"]:
            import reviewer

            print(f"reviewing {item.id} …")
            summary = reviewer.review_and_pr(
                plan, config, cwd=outcome["worktree"], results=outcome["results"], draft=draft,
                create_pr=False,  # graph mode: only the final integration PR, no per-item PRs
            )
            entry["pr_url"] = summary.get("pr_url")
            if summary.get("reviewed"):
                obj = {x.id: x for x in store.load_backlog(backlog_dir)}.get(item.id)
                if obj is not None:
                    obj.status = ItemStatus.DONE
                    obj.updated = date.today()
                    store.save_item(obj, backlog_dir)
                    refdoc.upsert(obj, plan, config, results=outcome["results"])
                entry["status"] = ItemStatus.DONE.value

        if worktree.integrate(int_wt, plan.branch):
            entry["integrated"] = True
            completed.add(item.id)  # unlocks dependents on the next pass
            print(f"  integrated {plan.branch} → {int_branch}")
        else:
            entry["status"] = "conflict"
            blocked_ids.append(item.id)
            print(f"  MERGE CONFLICT integrating {plan.branch} — dependents deferred")
        entries.append(entry)

    # Push integration branch + one DRAFT PR into `main` (HITL final gate — night never merges).
    worktree.push(int_wt, int_branch)
    integrated = [e["id"] for e in entries if e.get("integrated")]
    pr_url = None
    if integrated:
        import reviewer

        body = (
            "Unattended night graph run (design §18).\n\nIntegrated in dependency order:\n"
            + "\n".join(f"- {iid}" for iid in integrated)
            + "\n\nHuman is the final merger (HITL invariant)."
        )
        pr_url = reviewer.open_pr(
            Path("."), int_branch, base, f"night {started}: {len(integrated)} item(s)", body,
            draft=True, runner=reviewer._default_runner,
        )

    stranded = [i.id for i in candidates if i.id not in attempted]
    total_duration = round(time.monotonic() - run_t0, 1)
    summary = {
        "started": started, "mode": "graph", "stop_reason": stop_reason, "tokens": spent,
        "integration_branch": int_branch, "integration_pr": pr_url,
        "blocked": len(blocked_ids), "items": entries, "deferred": stranded,
        "duration_s": total_duration,  # total wall-clock this run
    }
    run = _write_night_journal(runs_dir, summary)
    status.update(runs_dir, run=started, phase="done", item=None, task=None,
                  integrated=len(integrated), blocked=len(blocked_ids),
                  never_ready=len(stranded), duration_s=total_duration,
                  stop_reason=stop_reason, integration_pr=pr_url)
    print(
        f"\nnight (graph) complete: {len(integrated)} integrated, {len(blocked_ids)} blocked, "
        f"{len(stranded)} never-ready in {total_duration}s. stop: {stop_reason}. "
        f"integration PR: {pr_url or '(not opened — gh unavailable)'}. journal: {run}/summary.md"
    )
    return 0 if not blocked_ids and not stranded else 1


# --------------------------------------------------------------------------- #
# Dispatch
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pipeline", description="dev orchestration pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list backlog items + status")
    sub.add_parser("status", help="show what the harness is doing right now (live run status)")
    sp = sub.add_parser("check-tests", help="scan staged RED tests for structural defects")
    sp.add_argument("id", nargs="?", help="one item id (default: all)")

    sp = sub.add_parser("new", help="create a backlog item (auto-assigns the next ITEM-NNNN id)")
    sp.add_argument("title")
    sp.add_argument(
        "--type", choices=[t.value for t in ItemType], default=ItemType.CODE.value
    )
    sp.add_argument(
        "--status", choices=[s.value for s in ItemStatus], default=ItemStatus.DRAFT.value
    )
    sp.add_argument("--priority", default="P2", help="P0-P3 or a WSJF score")
    sp.add_argument("--slug", help="short CamelCase name for the id (default: from title)")
    sp.add_argument("--tracker-ref", help="link back to Jira/Linear/GitHub (e.g. JIRA-1234)")
    sp.add_argument("--depends-on", default="", help="comma-separated item ids")
    sp.add_argument("--description", help="acceptance criteria / body Claude reads during PLAN")

    sp = sub.add_parser("show", help="show one item + its run state")
    sp.add_argument("id")

    sp = sub.add_parser("rm", help="delete a backlog item (permanent)")
    sp.add_argument("id")
    sp.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")

    sp = sub.add_parser("plan", help="PLAN an item: intensive interview + Claude plan generation")
    sp.add_argument("id")
    sp.add_argument(
        "--autonomous",
        action="store_true",
        help="skip interview; Claude infers everything from item description + governing docs",
    )

    sp = sub.add_parser(
        "re-plan",
        help="re-plan an item that missed: new <root>-replan-NN item + PLAN (add --run to dispatch)",
    )
    sp.add_argument("id", help="the item to re-plan (its run/PR are preserved)")
    sp.add_argument(
        "-m", "--note", help="what the previous attempt got wrong (steers PLAN); prompted if omitted"
    )
    sp.add_argument(
        "--run", action="store_true", help="dispatch straight through to code/review/PR after PLAN"
    )
    sp.add_argument(
        "--autonomous", action="store_true",
        help="skip the re-plan interview; Claude infers from description + docs + prior plan + note",
    )
    sp.add_argument(
        "--fresh", action="store_true",
        help="plan from scratch instead of incrementally on the previous attempt's plan",
    )

    sp = sub.add_parser(
        "plan-review", help="render a plan to HTML + open it in the annotator (optional gate)"
    )
    sp.add_argument("id")
    sp.add_argument(
        "--render-only", action="store_true", help="write the HTML but do not launch the annotator"
    )
    sp.add_argument(
        "--stop", action="store_true", help="end the session + stop the lavish server, then exit"
    )
    sp.add_argument(
        "--approve", action="store_true",
        help="record human approval of the current plan (makes it eligible for `pipe night`)",
    )
    sp.add_argument("--approver", default="human", help="approver name recorded in plan.approved")
    sp.add_argument(
        "--no-prototype", action="store_true",
        help="skip the Claude-generated UI prototype for frontend plans",
    )

    sp = sub.add_parser("run", help="CODE the tasks — local/Claude coder loop, gated per task")
    sp.add_argument("id")
    sp.add_argument("--task", help="only this task id")
    sp.add_argument(
        "--force", action="store_true", help="re-run tasks even if already passed"
    )

    sp = sub.add_parser("gate", help="run deterministic gates for a task")
    sp.add_argument("id")
    sp.add_argument("--task", required=True)

    sp = sub.add_parser("review", help="REVIEW + PR (Claude): compliance review, fixes, draft PR")
    sp.add_argument("id")

    sp = sub.add_parser(
        "night", help="unattended batch dispatch of the approved backlog (design §18)"
    )
    sp.add_argument("--dry-run", action="store_true", help="print the dispatch plan and exit")
    sp.add_argument("--yes", action="store_true", help="skip the confirmation (cron / fire-and-forget)")
    sp.add_argument("--max-items", type=int, help="override night.max_items for this run")
    sp.add_argument("--token-budget", type=int, help="override night.token_budget for this run")
    sp.add_argument("--no-review", action="store_true", help="dispatch only; do not chain REVIEW + PR")
    sp.add_argument("--ready", action="store_true", help="open PRs ready-for-review instead of draft")
    sp.add_argument(
        "--graph", action="store_true",
        help="walk the whole dependency graph in one run via an integration branch (design §18)",
    )
    return p


def _load_dotenv(path: str | Path = ".env") -> None:
    """Load KEY=VALUE lines from the gitignored .env into the environment.

    Secrets must never live in config.yaml — it is committed. This file is the local,
    uncommitted home for them, so pipe commands work from any shell without per-session
    exports. Already-set env vars win (the file is a fallback, not an override). (Figma is
    NOT a secret here — it renders through the Figma MCP, no token; see plan_review.py.)
    """
    import os

    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def main(argv: list[str] | None = None) -> int:
    # Line-buffer stdout so per-task/escalation progress flushes live even when piped to a file
    # or monitor. Block buffering made long unattended runs look frozen during slow steps
    # (e.g. a multi-attempt Claude escalation) when the next line hadn't flushed yet.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    _load_dotenv()
    args = build_parser().parse_args(argv)
    config = store.load_config()
    dispatch = {
        "list": cmd_list,
        "status": cmd_status,
        "check-tests": cmd_check_tests,
        "new": cmd_new,
        "show": cmd_show,
        "rm": cmd_rm,
        "plan": cmd_plan,
        "re-plan": cmd_re_plan,
        "plan-review": cmd_plan_review,
        "run": cmd_run,
        "gate": cmd_gate,
        "review": cmd_review,
        "night": cmd_night,
    }
    return dispatch[args.cmd](args, config)


if __name__ == "__main__":
    sys.exit(main())
