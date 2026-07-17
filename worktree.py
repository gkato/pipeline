"""Git worktree management for dispatch — the "git model" (design §14).

`pipe run` is the only stage that leaves `main`. It runs CODE in a per-item **worktree** so the
`main` checkout is never disturbed and RED tests never touch `main`'s suite. PLAN stages each
failing test under `runs/<id>/staged/<real-path>` (on `main`, outside the collected `tests/`
path); dispatch materializes it into the worktree at its real path, commits it RED, and the
coder turns it green there. The now-green branch is what merges.

Pure git plumbing (subprocess) — deterministic and unit-testable against a throwaway repo.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
from pathlib import Path


class DispatchGuardError(RuntimeError):
    """The working tree isn't safe to dispatch from (wrong branch or dirty)."""


def _git(root: str | Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=check, capture_output=True, text=True
    )


def harness_paths(config: dict) -> tuple[str, ...]:
    """Repo-relative paths the harness itself mutates during a run — backlog item status, run
    telemetry, and the living reference doc. The dispatch guard ignores churn here: it protects
    uncommitted *product* code, not the harness's own bookkeeping. Without this, dispatching item
    N dirties the backlog/refdoc on `main`, so item N+1's clean-base guard falsely trips (the bug
    that made a multi-item night die after the first item)."""
    p = config.get("paths", {})
    return tuple(p[k] for k in ("backlog_dir", "runs_dir", "reference_doc") if p.get(k))


def _dirty_paths(repo_root: str | Path, ignore: tuple[str, ...]) -> list[str]:
    """Tracked-file modifications git reports on the base checkout, minus anything under an
    `ignore` prefix.

    Untracked files (status `??`) are deliberately excluded: the guard runs on the `main`
    checkout, where the harness never writes product code (all coding happens in worktrees), so
    an untracked file there is always external noise — a tool-generated lockfile (uv.lock),
    cache, or editor scratch — that can't affect a worktree cut from a commit. Only uncommitted
    changes to *tracked* files represent real work that dispatch must not clobber.
    """
    ig = [i.rstrip("/") for i in ignore]
    dirty: list[str] = []
    for line in _git(repo_root, "status", "--porcelain").stdout.splitlines():
        if not line.strip() or line.startswith("??"):
            continue
        path = line[3:].split(" -> ")[-1].strip().strip('"')  # handle rename `old -> new`
        if any(path == i or path.startswith(i + "/") for i in ig):
            continue
        dirty.append(path)
    return dirty


def assert_on_clean_base(
    repo_root: str | Path, base_branch: str = "main", *, ignore: tuple[str, ...] = ()
) -> None:
    """Guard: dispatch must start from a clean `base_branch`, so the pipe flow stays on `main`.

    Raises DispatchGuardError if HEAD is not `base_branch` or the working tree has uncommitted
    changes outside `ignore` (the harness-owned metadata paths — see `harness_paths`).
    """
    head = _git(repo_root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if head != base_branch:
        raise DispatchGuardError(f"pipe run must start on {base_branch!r} (currently on {head!r})")
    dirty = _dirty_paths(repo_root, ignore)
    if dirty:
        shown = ", ".join(dirty[:5]) + (" …" if len(dirty) > 5 else "")
        raise DispatchGuardError(f"working tree is dirty; commit or stash before dispatch ({shown})")


def staged_dir(runs_dir: str | Path, item_id: str) -> Path:
    """Where PLAN stages an item's failing tests (mirrors their real repo-relative paths)."""
    return Path(runs_dir) / f"run-{item_id}" / "staged"


def ensure_worktree(
    repo_root: str | Path,
    worktrees_dir: str | Path,
    item_id: str,
    branch: str,
    base_branch: str = "main",
) -> Path:
    """Create (or reuse) the per-item worktree on `branch`, cut from `base_branch`.

    `base_branch` is any committish the worktree should branch from. In default night/run it's
    `main`; in night graph mode (§18) it's the evolving integration branch tip, so an item cut
    later in the run already contains its dependencies' merged code.
    """
    wt = Path(worktrees_dir) / item_id
    if (wt / ".git").exists():  # a worktree's .git is a gitdir-pointer file
        return wt
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "worktree", "add", "-B", branch, str(wt), base_branch)
    return wt


def ensure_integration_worktree(
    repo_root: str | Path,
    worktrees_dir: str | Path,
    branch: str,
    base_branch: str = "main",
) -> Path:
    """Create (or reuse) the night integration worktree checked out on `branch`, cut from
    `base_branch` (design §18 graph mode).

    Night merges each green item into this branch *here* — in its own worktree — so the `main`
    working copy is never checked out or moved, keeping the dispatch guard (`assert_on_clean_base`)
    valid for the whole run. The branch tip advancing as items integrate is what makes a later
    item's worktree (cut from this same branch) see earlier items' code.
    """
    return ensure_worktree(repo_root, worktrees_dir, "__integration__", branch, base_branch)


def branch_ref(repo_root: str | Path, branch: str) -> str | None:
    """Resolve `branch` to a checkoutable ref, preferring the local branch, then `origin/<branch>`.

    A previous attempt's branch may survive only locally (its worktree removed but the ref kept)
    or only on the remote (local pruned by `prune_branches`). Returns None if neither exists.
    """
    if _git(repo_root, "rev-parse", "--verify", "--quiet", branch, check=False).returncode == 0:
        return branch
    remote = f"origin/{branch}"
    if _git(repo_root, "rev-parse", "--verify", "--quiet", remote, check=False).returncode == 0:
        return remote
    return None


def is_merged(repo_root: str | Path, ref: str, into: str = "main") -> bool:
    """True if `ref`'s commits are already contained in `into` (ref is an ancestor of into).

    Used to decide whether a re-plan must build on the previous attempt's branch: if that work
    already landed in the base, cutting from the base suffices; if not, cut from the branch.
    """
    return _git(repo_root, "merge-base", "--is-ancestor", ref, into, check=False).returncode == 0


def remove(repo_root: str | Path, worktrees_dir: str | Path, name: str) -> None:
    """Best-effort remove a worktree by dir name (`worktrees_dir/name`). Force, so it drops even
    a dirty tree — night graph mode calls this at start so item worktrees (keyed by item id, not
    the timestamped run) are re-cut fresh from the current integration tip, never reused stale."""
    wt = Path(worktrees_dir) / name
    if (wt / ".git").exists():
        _git(repo_root, "worktree", "remove", "--force", str(wt), check=False)
    _git(repo_root, "worktree", "prune", check=False)


def prune_branches(repo_root: str | Path, keep: tuple[str, ...] = ()) -> list[str]:
    """Delete local `feat/*` and `night/*` branches (except `keep`) — the per-item and prior-run
    integration branches a night run leaves behind. Best-effort (skips checked-out/unmergeable ones
    with -D); returns the branches deleted. Called at run start so the repo doesn't accumulate refs.
    """
    keepset = set(keep)
    out = _git(repo_root, "branch", "--format=%(refname:short)", check=False).stdout
    deleted: list[str] = []
    for b in (ln.strip() for ln in out.splitlines() if ln.strip()):
        if b in keepset or not (b.startswith("feat/") or b.startswith("night/")):
            continue
        if _git(repo_root, "branch", "-D", b, check=False).returncode == 0:
            deleted.append(b)
    return deleted


def delete_remote_branch(repo_root: str | Path, branch: str) -> bool:
    """Best-effort delete of a remote branch (`git push origin --delete`). Never blocks/raises."""
    return _git(repo_root, "push", "origin", "--delete", branch, check=False).returncode == 0


def integrate(integration_wt: str | Path, branch: str) -> bool:
    """Merge `branch` into the branch checked out in `integration_wt` (design §18 graph mode).

    Serial, no-ff merge so each item lands as a discrete commit. Returns True on a clean merge;
    on conflict, aborts the merge (leaving the integration branch untouched) and returns False —
    the caller treats that item as blocked and defers its dependents. Never raises on conflict,
    so one collision can't crash an unattended night.
    """
    res = _git(integration_wt, "merge", "--no-ff", "-m", f"integrate {branch}", branch, check=False)
    if res.returncode != 0:
        _git(integration_wt, "merge", "--abort", check=False)
        return False
    return True


def materialize_staged_tests(
    worktree: str | Path, runs_dir: str | Path, item_id: str
) -> list[str]:
    """Copy `runs/<id>/staged/<rel>` -> `<rel>` inside the worktree (RED tests into real paths).

    Returns the repo-relative paths written, in sorted order.
    """
    src = staged_dir(runs_dir, item_id)
    if not Path(src).exists():
        return []
    written: list[str] = []
    for f in sorted(Path(src).rglob("*")):
        if f.is_file():
            rel = f.relative_to(src)
            dest = Path(worktree) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dest)
            written.append(str(rel))
    return written


def commit(worktree: str | Path, message: str) -> None:
    """Commit everything staged in the worktree; a no-op if there's nothing to commit."""
    _git(worktree, "add", "-A")
    if _git(worktree, "diff", "--cached", "--quiet", check=False).returncode != 0:
        _git(worktree, "commit", "-m", message)


def push(worktree: str | Path, branch: str) -> None:
    """Push the branch (best-effort — never blocks dispatch if the remote is absent)."""
    _git(worktree, "push", "-u", "origin", branch, check=False)


def prep_worktree(worktree: str | Path, config: dict) -> list[tuple[str, bool, str]]:
    """Provision the dependency environment a bare git checkout lacks (design §14). Runs each
    `git.prep_commands` entry inside the worktree — typically `pnpm install` so the workspace's
    node_modules exists there and vitest gates can run (node_modules is gitignored, so a fresh
    worktree has none). Best-effort: a prep failure is reported, not raised — the gate would fail
    downstream and escalate anyway, and one flaky install shouldn't crash an unattended night.

    Returns [(command, ok, log), …] for the caller to surface.
    """
    cmds = config.get("git", {}).get("prep_commands") or []
    results: list[tuple[str, bool, str]] = []
    for cmd in cmds:
        rendered = cmd.format(worktree=str(worktree))
        proc = subprocess.run(
            shlex.split(rendered), cwd=str(worktree), capture_output=True, text=True, check=False
        )
        ok = proc.returncode == 0
        results.append((rendered, ok, (proc.stdout + proc.stderr).strip()))
    return results


def prepare(
    repo_root: str | Path, config: dict, item_id: str, branch: str, base: str | None = None
) -> Path:
    """Enter dispatch under the git model (design §14): guard `main`, create the per-item
    worktree, and materialize + commit the staged RED tests there. Returns the worktree path
    — the cwd the coder loop runs in, so CODE never touches `main`.

    `base` overrides the branch the worktree is cut from (default: config `git.base_branch`,
    normally `main`). Night graph mode (§18) passes the integration branch so dependents see
    their deps' code. The clean-base guard always checks the config base (`main`) — the invariant
    is "the pipe working copy stays clean on main", independent of what a worktree branches from.

    Raises DispatchGuardError if the base checkout isn't clean.
    """
    git_cfg = config.get("git", {})
    guard_base = git_cfg.get("base_branch", "main")
    cut_from = base or guard_base
    worktrees_dir = git_cfg.get("worktrees_dir", "worktrees")
    runs_dir = config["paths"]["runs_dir"]

    assert_on_clean_base(repo_root, guard_base, ignore=harness_paths(config))
    wt = ensure_worktree(repo_root, worktrees_dir, item_id, branch, cut_from)
    if materialize_staged_tests(wt, runs_dir, item_id):
        commit(wt, f"{item_id}: plan tests (RED)")
    return wt
