"""Git-model worktree plumbing (design §14): guard, worktree create, staged-test
materialization, commit. Driven against throwaway git repos — no remote, no local model."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import worktree
from worktree import DispatchGuardError


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repo(tmp: Path) -> Path:
    _git(tmp, "init", "-b", "main")
    _git(tmp, "config", "user.email", "t@e.com")
    _git(tmp, "config", "user.name", "T")
    (tmp / "seed").write_text("x")
    _git(tmp, "add", "-A")
    _git(tmp, "commit", "-m", "init")
    return tmp


# --------------------------------------------------------------------------- #
# branch_ref / is_merged — re-plan base-branch resolution
# --------------------------------------------------------------------------- #
def test_branch_ref_prefers_local_then_none(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "branch", "feat/prev")
    assert worktree.branch_ref(repo, "feat/prev") == "feat/prev"
    assert worktree.branch_ref(repo, "feat/missing") is None


def test_is_merged_true_for_ancestor_false_for_divergent(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    # a branch at main's tip is an ancestor of main (nothing new) → "merged"
    _git(repo, "branch", "feat/at-main")
    assert worktree.is_merged(repo, "feat/at-main", "main") is True

    # a branch with its own commit is NOT contained in main → not merged
    _git(repo, "checkout", "-b", "feat/ahead")
    (repo / "new").write_text("x")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "ahead")
    _git(repo, "checkout", "main")
    assert worktree.is_merged(repo, "feat/ahead", "main") is False


# --------------------------------------------------------------------------- #
# guard
# --------------------------------------------------------------------------- #
def test_assert_on_clean_base_passes(tmp_path: Path) -> None:
    worktree.assert_on_clean_base(_repo(tmp_path), "main")  # no raise


def test_assert_on_clean_base_rejects_wrong_branch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-b", "feat/x")
    with pytest.raises(DispatchGuardError, match="must start on 'main'"):
        worktree.assert_on_clean_base(repo, "main")


def test_assert_on_clean_base_rejects_dirty_tree(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "seed").write_text("modified")  # a tracked file, uncommitted → real dirty work
    with pytest.raises(DispatchGuardError, match="dirty"):
        worktree.assert_on_clean_base(repo, "main")


def test_assert_on_clean_base_ignores_untracked_artifacts(tmp_path: Path) -> None:
    """A tool-generated untracked file (e.g. uv.lock regenerated during a run) must not trip the
    guard — it can't affect a worktree cut from a commit (regression: uv.lock blocked dispatch)."""
    repo = _repo(tmp_path)
    (repo / "uv.lock").write_text("version = 1\n")  # untracked
    worktree.assert_on_clean_base(repo, "main")  # no raise


def test_assert_on_clean_base_ignores_harness_metadata(tmp_path: Path) -> None:
    """Regression: dispatching an item dirties the backlog/refdoc on `main`; the next item's
    guard must not trip on that harness-owned churn (it killed multi-item night after item #1)."""
    repo = _repo(tmp_path)
    (repo / ".pipeline" / "backlog").mkdir(parents=True)
    (repo / ".pipeline" / "backlog" / "ITEM-1.md").write_text("status: planned\n")
    (repo / "refdoc.md").write_text("v1\n")
    (repo / "app.py").write_text("x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed")  # all tracked

    # harness churn during a run: rewrite the status + refdoc (modified, tracked)
    (repo / ".pipeline" / "backlog" / "ITEM-1.md").write_text("status: done\n")
    (repo / "refdoc.md").write_text("v2\n")
    ignore = (".pipeline/backlog", "refdoc.md")  # backlog_dir + reference_doc
    worktree.assert_on_clean_base(repo, "main", ignore=ignore)  # no raise

    # …but a real product change (modified tracked file) still trips it, even alongside churn
    (repo / "app.py").write_text("x = 1\n")
    with pytest.raises(DispatchGuardError, match="app.py"):
        worktree.assert_on_clean_base(repo, "main", ignore=ignore)


def test_prep_worktree_runs_commands_and_reports(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    cfg = {"git": {"prep_commands": ["sh -c 'echo hi > marker.txt'", "false"]}}
    results = worktree.prep_worktree(wt, cfg)
    # ran in the worktree cwd
    assert (wt / "marker.txt").read_text().strip() == "hi"
    # reports (cmd, ok, log) per command — including the failing one, without raising
    assert results[0][1] is True
    assert results[1][0] == "false" and results[1][1] is False


def test_prep_worktree_noop_without_config(tmp_path: Path) -> None:
    assert worktree.prep_worktree(tmp_path, {}) == []


def test_harness_paths_from_config() -> None:
    cfg = {"paths": {"backlog_dir": ".pipeline/backlog", "runs_dir": ".pipeline/runs",
                     "reference_doc": "docs/ref.md", "docs_dir": "docs"}}
    assert worktree.harness_paths(cfg) == (".pipeline/backlog", ".pipeline/runs", "docs/ref.md")


# --------------------------------------------------------------------------- #
# worktree + materialize + commit
# --------------------------------------------------------------------------- #
def test_ensure_worktree_creates_and_reuses(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wts = repo / ".pipeline" / "worktrees"

    wt = worktree.ensure_worktree(repo, wts, "ITEM-9-X", "feat/ITEM-9-X", "main")
    assert (wt / ".git").exists()
    branch = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert branch == "feat/ITEM-9-X"

    # idempotent: a second call reuses the same worktree
    assert worktree.ensure_worktree(repo, wts, "ITEM-9-X", "feat/ITEM-9-X", "main") == wt


def test_materialize_staged_tests_copies_to_real_paths(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    staged = worktree.staged_dir(runs, "ITEM-9-X") / "tests"
    staged.mkdir(parents=True)
    (staged / "test_thing.py").write_text("def test_thing():\n    assert False\n")

    wt = tmp_path / "wt"
    wt.mkdir()
    written = worktree.materialize_staged_tests(wt, runs, "ITEM-9-X")

    assert written == ["tests/test_thing.py"]
    assert (wt / "tests" / "test_thing.py").read_text().startswith("def test_thing")


def test_materialize_no_staged_dir_is_noop(tmp_path: Path) -> None:
    assert worktree.materialize_staged_tests(tmp_path / "wt", tmp_path / "runs", "ITEM-NONE") == []


def test_commit_commits_then_noops(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "a.py").write_text("A = 1\n")
    worktree.commit(repo, "add a")
    log = subprocess.run(
        ["git", "-C", str(repo), "log", "--oneline"], capture_output=True, text=True
    ).stdout
    assert "add a" in log

    # nothing staged -> no new commit, no error
    before = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout
    worktree.commit(repo, "empty")
    after = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout
    assert before == after


def test_prepare_composes_guard_worktree_and_materialize(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    staged = repo / "runs" / "run-ITEM-9-X" / "staged" / "tests"
    staged.mkdir(parents=True)
    (staged / "test_x.py").write_text("def test_x():\n    assert False\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "stage tests")  # main is clean (staged tests committed)

    config = {
        "git": {"base_branch": "main", "worktrees_dir": str(repo / ".pipeline" / "worktrees")},
        "paths": {"runs_dir": str(repo / "runs")},
    }
    wt = worktree.prepare(repo, config, "ITEM-9-X", "feat/ITEM-9-X")

    assert (wt / "tests" / "test_x.py").exists()  # materialized into its real path
    branch = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert branch == "feat/ITEM-9-X"
    log = subprocess.run(
        ["git", "-C", str(wt), "log", "--oneline"], capture_output=True, text=True
    ).stdout
    assert "plan tests (RED)" in log


# --------------------------------------------------------------------------- #
# graph mode (design §18): integration branch + integrate + reuse safety
# --------------------------------------------------------------------------- #
def _commit_file(root: Path, rel: str, text: str, branch: str, base: str) -> None:
    """Cut `branch` from `base`, add one file, commit — a throwaway feature branch."""
    _git(root, "branch", "-f", branch, base)
    wt = root / ".pipeline" / "wt-tmp"
    _git(root, "worktree", "add", "--force", str(wt), branch)
    (wt / rel).parent.mkdir(parents=True, exist_ok=True)
    (wt / rel).write_text(text)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", f"{branch}: {rel}")
    _git(root, "worktree", "remove", "--force", str(wt))


def test_integrate_merges_independent_branches(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wts = repo / ".pipeline" / "worktrees"
    int_wt = worktree.ensure_integration_worktree(repo, wts, "night/T", "main")

    _commit_file(repo, "a.py", "A = 1\n", "feat/a", "main")
    _commit_file(repo, "b.py", "B = 1\n", "feat/b", "main")

    assert worktree.integrate(int_wt, "feat/a") is True
    assert worktree.integrate(int_wt, "feat/b") is True
    # both independent items landed on the integration branch
    assert (int_wt / "a.py").exists() and (int_wt / "b.py").exists()


def test_integrate_conflict_aborts_and_returns_false(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wts = repo / ".pipeline" / "worktrees"
    int_wt = worktree.ensure_integration_worktree(repo, wts, "night/T", "main")

    _commit_file(repo, "clash.py", "X = 'a'\n", "feat/a", "main")
    _commit_file(repo, "clash.py", "X = 'b'\n", "feat/b", "main")

    assert worktree.integrate(int_wt, "feat/a") is True
    assert worktree.integrate(int_wt, "feat/b") is False  # same file, divergent → conflict
    # aborted cleanly: integration branch still holds feat/a's content, no merge state left
    assert (int_wt / "clash.py").read_text() == "X = 'a'\n"
    status = subprocess.run(
        ["git", "-C", str(int_wt), "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert status.strip() == ""


def test_dependent_worktree_sees_integrated_dep_code(tmp_path: Path) -> None:
    """The crux of graph mode: an item cut from the integration branch AFTER its dep integrated
    sees the dep's code — which is exactly what the one-shot §18 selection couldn't do."""
    repo = _repo(tmp_path)
    wts = repo / ".pipeline" / "worktrees"
    int_wt = worktree.ensure_integration_worktree(repo, wts, "night/T", "main")

    _commit_file(repo, "dep.py", "VALUE = 42\n", "feat/dep", "main")
    assert worktree.integrate(int_wt, "feat/dep") is True

    # dependent's worktree is cut from the integration branch tip, not main
    dep_wt = worktree.ensure_worktree(repo, wts, "ITEM-CHILD", "feat/child", "night/T")
    assert (dep_wt / "dep.py").read_text() == "VALUE = 42\n"


def test_remove_clears_worktree_for_refresh(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    wts = repo / ".pipeline" / "worktrees"
    wt = worktree.ensure_worktree(repo, wts, "ITEM-9-X", "feat/ITEM-9-X", "main")
    assert (wt / ".git").exists()

    worktree.remove(repo, wts, "ITEM-9-X")
    assert not (wt / ".git").exists()
    worktree.remove(repo, wts, "ITEM-9-X")  # idempotent — no raise when already gone


def test_prune_branches_deletes_feat_and_night_except_keep(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for b in ("feat/ITEM-0001-x", "feat/ITEM-0002-y", "night/20260101T0", "night/20260102T0", "main"):
        if b != "main":
            _git(repo, "branch", b)
    deleted = worktree.prune_branches(repo, keep=("night/20260102T0",))
    assert set(deleted) == {"feat/ITEM-0001-x", "feat/ITEM-0002-y", "night/20260101T0"}
    remaining = subprocess.run(
        ["git", "-C", str(repo), "branch", "--format=%(refname:short)"], capture_output=True, text=True
    ).stdout.split()
    assert "night/20260102T0" in remaining  # kept
    assert not any(b.startswith("feat/") for b in remaining)  # feat/* all gone
