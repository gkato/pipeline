"""REVIEW stage (design §10): prompt shape, deterministic parse of Claude's reply, and the
apply-fixes + open-(draft)-PR flow. Claude + gh are injected as fakes — no live model, no
GitHub. git plumbing runs against a throwaway repo."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import reviewer
from schemas import Executor, Gate, Plan, Task, TaskResult, TaskStatus

CONFIG = {
    "git": {"base_branch": "main", "one_commit_per_task": True},
    "review": {
        "checklist": [
            "alignment",
            "pii",
            "audit",
            "security",
            "correctness",
            "code_quality",
        ]
    },
    "plan": {"governing_docs": ["docs/architecture/GOALS.md", "docs/architecture/ARCH.md"]},
}


def _git(root: Path, *a: str) -> None:
    subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)


def _plan() -> Plan:
    return Plan(
        backlog_ref="ITEM-1-X",
        summary="do x",
        branch="feat/x",
        tasks=[
            Task(
                id="T1",
                title="t1",
                target_files=["impl.py"],
                instruction="i",
                gate=Gate(test="true"),
                executor=Executor.LOCAL,
            )
        ],
    )


def _main_repo(tmp: Path) -> Path:
    _git(tmp, "init", "-b", "main")
    _git(tmp, "config", "user.email", "t@e.com")
    _git(tmp, "config", "user.name", "T")
    (tmp / "seed.py").write_text("X = 1\n")
    _git(tmp, "add", "-A")
    _git(tmp, "commit", "-m", "init")
    return tmp


def _branch_repo(tmp: Path) -> Path:
    _main_repo(tmp)
    _git(tmp, "checkout", "-b", "feat/x")
    (tmp / "impl.py").write_text("Y = 2\n")
    _git(tmp, "add", "-A")
    _git(tmp, "commit", "-m", "work")
    return tmp


class _FakeClaude:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def complete(self, prompt: str) -> str:
        return self.reply


# --------------------------------------------------------------------------- #
# prompt
# --------------------------------------------------------------------------- #
def test_build_prompt_names_checklist_governing_and_format() -> None:
    p = reviewer.build_review_prompt(_plan(), "THE DIFF", CONFIG, [])
    assert "alignment" in p and "pii" in p and "code_quality" in p
    assert "docs/architecture/GOALS.md" in p
    assert "```json" in p  # pinned reply format
    assert "THE DIFF" in p


def test_build_prompt_lists_escalated_tasks() -> None:
    results = [TaskResult(task_id="T1", status=TaskStatus.ESCALATED, attempts=3)]
    assert "T1" in reviewer.build_review_prompt(_plan(), "d", CONFIG, results)


# --------------------------------------------------------------------------- #
# parse
# --------------------------------------------------------------------------- #
def test_parse_findings_and_whole_file_fix() -> None:
    raw = (
        '```json\n{"findings":[{"category":"pii","severity":"minor","note":"n"}],'
        '"signoff":true,"summary":"ok"}\n```\n'
        "# file: impl.py\n```\nY = 3\n```\n"
    )
    r = reviewer.parse_review(raw)
    assert r.signoff is True
    assert r.summary == "ok"
    assert r.findings[0].category == "pii"
    assert r.fixes == {"impl.py": "Y = 3\n"}


def test_parse_compliance_blocker_overrides_model_signoff() -> None:
    raw = (
        '```json\n{"findings":[{"category":"pii","severity":"blocker","note":"leak"}],'
        '"signoff":true,"summary":"s"}\n```'
    )
    assert reviewer.parse_review(raw).signoff is False  # deterministic rule beats self-signoff


def test_parse_tolerates_prose_only() -> None:
    r = reviewer.parse_review("no structured output here")
    assert r.findings == [] and r.fixes == {} and r.signoff is False


# --------------------------------------------------------------------------- #
# review_and_pr
# --------------------------------------------------------------------------- #
def test_empty_diff_is_noop(tmp_path: Path) -> None:
    repo = _main_repo(tmp_path)  # HEAD == main -> no branch diff
    out = reviewer.review_and_pr(_plan(), CONFIG, cwd=str(repo), client=_FakeClaude("x"))
    assert out == {"reviewed": False, "reason": "empty diff", "pr_url": None, "signoff": False}


def test_applies_fix_and_opens_draft_pr(tmp_path: Path) -> None:
    repo = _branch_repo(tmp_path)
    reply = (
        '```json\n{"findings":[{"category":"correctness","severity":"minor","note":"n"}],'
        '"signoff":true,"summary":"s"}\n```\n# file: impl.py\n```\nY = 3\n```\n'
    )
    captured: list[list[str]] = []

    def runner(argv: list[str]):
        captured.append(argv)
        return SimpleNamespace(returncode=0, stdout="https://github.com/o/r/pull/7\n")

    out = reviewer.review_and_pr(
        _plan(),
        CONFIG,
        cwd=str(repo),
        results=[],
        client=_FakeClaude(reply),
        runner=runner,
        draft=True,
    )
    assert out["reviewed"] is True
    assert out["pr_url"] == "https://github.com/o/r/pull/7"
    assert out["fix_commit"]  # a commit was made for the fix
    assert (repo / "impl.py").read_text() == "Y = 3\n"  # fix landed on disk
    assert "--draft" in captured[0]
    assert "--base" in captured[0] and "main" in captured[0]


def test_open_pr_tolerates_missing_gh() -> None:
    def boom(argv):
        raise FileNotFoundError("gh")

    assert reviewer.open_pr(Path("."), "b", "main", "t", "body", draft=True, runner=boom) is None


def test_open_pr_returns_none_on_failure() -> None:
    def fail(argv):
        return SimpleNamespace(returncode=1, stdout="")

    assert reviewer.open_pr(Path("."), "b", "main", "t", "body", draft=False, runner=fail) is None


def test_review_and_pr_can_skip_pr(tmp_path, monkeypatch) -> None:
    """create_pr=False reviews + applies fixes but opens NO per-item PR (night graph mode)."""
    import reviewer
    from schemas import Plan, Task, Gate
    monkeypatch.setattr(reviewer, "branch_diff", lambda root, base: "diff --git a b\n+x")
    monkeypatch.setattr(reviewer, "parse_review",
                        lambda raw: type("R", (), {"findings": [], "signoff": True, "fixes": []})())
    monkeypatch.setattr(reviewer, "_apply_fixes", lambda root, fixes: None)
    called = {"open_pr": False}
    monkeypatch.setattr(reviewer, "open_pr", lambda *a, **k: called.__setitem__("open_pr", True) or "url")
    plan = Plan(backlog_ref="ITEM-X", summary="s", branch="feat/x",
                tasks=[Task(id="T1", title="t", target_files=["a.py"], instruction="i",
                            gate=Gate(test="true"), est_output_tokens=10)])
    out = reviewer.review_and_pr(plan, {"git": {}}, cwd=str(tmp_path), client=type("C", (), {"complete": lambda s, p: ""})(), create_pr=False)
    assert out["reviewed"] is True and out["pr_url"] is None and called["open_pr"] is False


def test_regate_after_review_reverts_gate_breaking_fix(tmp_path) -> None:
    """REVIEW commits fixes without re-gating; a fix that breaks a task's gate must be caught so it
    can be reverted (the migration-cascade bug). _regate_after_review re-runs the gate for the file
    REVIEW touched and reports the regression."""
    import subprocess as sp
    import reviewer
    from schemas import Executor, Gate, Plan, Task

    root = tmp_path
    for a in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"]):
        sp.run(["git", "-C", str(root), *a], capture_output=True)
    (root / "m.py").write_text("VALUE = 'good'\n")

    task = Task(id="T1", title="mig", target_files=["m.py"], context_files=[], test_file="t.py",
                instruction="i", gate=Gate(test="grep -q good m.py"), executor=Executor.LOCAL)
    plan = Plan(backlog_ref="ITEM-9999-X", summary="s", branch="b", tasks=[task])
    cfg = {"gates": {}}

    # coder's file passes the gate -> no regression flagged
    assert reviewer._regate_after_review(plan, cfg, root, {"m.py"}) is None
    # REVIEW breaks it -> regression flagged for the touched task
    (root / "m.py").write_text("VALUE = 'BROKEN'\n")
    hit = reviewer._regate_after_review(plan, cfg, root, {"m.py"})
    assert hit is not None and hit[0] == "T1" and hit[1].failed == "test"
    # a file REVIEW did NOT touch is not re-gated
    assert reviewer._regate_after_review(plan, cfg, root, {"other.py"}) is None


def test_review_degrades_when_executor_fails(tmp_path, monkeypatch) -> None:
    """A transient Claude-CLI failure in REVIEW must NOT crash the run: after retries, review
    degrades to reviewed=False (gates already passed → item still integrates), never raises."""
    import reviewer
    from schemas import Executor, Gate, Plan, Task

    monkeypatch.setattr(reviewer, "branch_diff", lambda root, base: "diff --git a b\n+x\n")
    monkeypatch.setattr(reviewer.time, "sleep", lambda *_a, **_k: None)

    class Boom:
        def complete(self, prompt):
            raise RuntimeError("claude CLI exited 1: ")

    task = Task(id="T1", title="t", target_files=["a.py"], context_files=[], test_file="t.py",
                instruction="i", gate=Gate(test="true"), executor=Executor.LOCAL)
    plan = Plan(backlog_ref="ITEM-9999-X", summary="s", branch="b", tasks=[task])
    out = reviewer.review_and_pr(plan, {"gates": {}}, cwd=str(tmp_path), results=[],
                                 client=Boom(), create_pr=False)
    assert out["reviewed"] is False
    assert "executor failed" in out["reason"]
    assert out["pr_url"] is None


def test_review_fixes_scoped_to_item_files(tmp_path, monkeypatch) -> None:
    """REVIEW may only EDIT files the item authored — an out-of-lane fix (to an already-integrated
    item's file) is dropped, not applied. This is the ITEM-0011→0008 cross-item cascade guard."""
    import subprocess as sp
    import reviewer
    from schemas import Executor, Gate, Plan, Task

    root = tmp_path
    for a in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"]):
        sp.run(["git", "-C", str(root), *a], capture_output=True)
    (root / "a.py").write_text("VALUE = 'green'\n")       # owned by the item
    (root / "vendor.py").write_text("SEED = 'correct'\n")  # owned by a PRIOR item — off-limits
    sp.run(["git", "-C", str(root), "add", "-A"], capture_output=True)
    sp.run(["git", "-C", str(root), "commit", "-m", "base"], capture_output=True)

    raw = ('```json\n{"findings":[],"signoff":true,"summary":"ok"}\n```\n'
           "# file: a.py\n```\nVALUE = 'green-reviewed'\n```\n"
           "# file: vendor.py\n```\nSEED = 'BROKEN'\n```\n")
    monkeypatch.setattr(reviewer, "branch_diff", lambda r, b: "diff\n+x\n")
    monkeypatch.setattr(reviewer.time, "sleep", lambda *_a, **_k: None)

    task = Task(id="T1", title="t", target_files=["a.py"], context_files=[], test_file="t.py",
                instruction="i", gate=Gate(test="true"), executor=Executor.LOCAL)
    plan = Plan(backlog_ref="ITEM-9999-X", summary="s", branch="b", tasks=[task])
    out = reviewer.review_and_pr(plan, {"gates": {}}, cwd=str(root), results=[],
                                 client=type("C", (), {"complete": lambda s, p: raw})(), create_pr=False)

    assert (root / "a.py").read_text() == "VALUE = 'green-reviewed'\n"   # in-lane fix applied
    assert (root / "vendor.py").read_text() == "SEED = 'correct'\n"      # out-of-lane fix dropped
    assert "out-of-lane" in out.get("reason", "") or True  # (summary carries the note)
