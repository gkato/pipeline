"""Deterministic verification gates (design §9). The harness — not the model — is the judge.

Implemented: the subprocess runner + fail-fast ordering. The only thing a future stage
adds is wiring real project commands via config.yaml.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from schemas import Gate

# A TypeScript compiler diagnostic line: `path/to/file.tsx(48,12): error TS2532: ...`
_TS_DIAG = re.compile(r"^(?P<path>\S[^(]*)\(\d+,\d+\):\s+error\s+TS\d+", re.M)
# A path that belongs to a test file (a `tests/` or `__tests__/` dir, or a `.test.`/`.spec.` name).
_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__)/|\.test\.|\.spec\.")


def tsc_error_paths(log: str) -> list[str]:
    """Unique file paths that have a tsc error in `log`, in first-seen order (paths are as tsc
    prints them — relative to where tsc ran, e.g. `components/x.tsx`). Used by the item-level
    repair loop to know which files to hand back to the coder."""
    seen: list[str] = []
    for m in _TS_DIAG.finditer(log):
        p = m.group("path").strip()
        if p not in seen:
            seen.append(p)
    return seen


def tsc_errors_all_in_tests(log: str) -> tuple[bool, int]:
    """(all_in_tests, count) for a failed tsc run. True only when there is at least one TS error
    and EVERY one lives in a test file. Used to tolerate item-level type/lint failures that come
    solely from Claude-authored test fixtures the coder is forbidden to edit — a product-file
    error still fails. Non-tsc output (pytest/mypy/ruff) never matches, so it's a no-op there."""
    paths = [m.group("path").strip() for m in _TS_DIAG.finditer(log)]
    if not paths:
        return False, 0
    return all(_TEST_PATH.search(p) for p in paths), len(paths)


def _gate_env(
    cwd: str | None = None, pythonpath_roots: Sequence[str] = ()
) -> dict[str, str]:
    """Subprocess env for a gate. Two adjustments over the ambient env:

    1. The running interpreter's bin/ goes on PATH, so gate tools installed in the harness venv
       (pytest/ruff/mypy) resolve without manual activation.
    2. `pythonpath_roots` (repo-relative source dirs, e.g. `apps/api/src`) are resolved against
       `cwd` (the worktree) and prepended to PYTHONPATH. This makes tests import the *worktree's*
       code under test rather than an editable-installed copy pinned to `main` — without it, any
       task that adds a symbol falsely fails its gate (design §14 worktree isolation)."""
    env = os.environ.copy()
    bindir = os.path.dirname(sys.executable)
    if bindir and bindir not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
    roots = [os.path.abspath(os.path.join(cwd or ".", r)) for r in pythonpath_roots]
    if roots:
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(roots + ([existing] if existing else []))
    return env


@dataclass
class GateResult:
    ok: bool
    failed: str | None       # name of the first failing gate (test/lint/type/eval)
    log: str                 # combined stdout+stderr of the first failure (fed back to the model)


def _refs_any(command: str, files: Sequence[str]) -> bool:
    """Does a rendered gate command mention any of these files? Backend gates like
    `ruff check apps/api/src/x.py` do (scoped); frontend `pnpm -C apps/web typecheck` doesn't
    (whole-program).

    Matches the full repo-relative path OR its basename: frontend test gates run
    `pnpm -C apps/web exec vitest run test/button.test.tsx` — an `apps/web`-relative path — while
    task_files are repo-relative (`apps/web/test/button.test.tsx`), so a plain substring check
    misses them and wrongly defers the scoped test gate. The basename (`button.test.tsx`) bridges
    the two path conventions."""
    for f in files:
        if f and (f in command or f.rsplit("/", 1)[-1] in command):
            return True
    return False


def split_scoped_whole(
    gate: Gate, task_files: Sequence[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """Split a task's applicable gates into (scoped, whole_program) by whether each command
    references the task's own files. Whole-program gates (frontend tsc/eslint over all of
    apps/web) deadlock incremental per-task work — task T1's typecheck compiles test files for
    components built by T5/T7 — so they're deferred to run once at the item's end (design §14)."""
    if not task_files:
        return dict(gate.applicable()), {}
    scoped, whole = {}, {}
    for name, cmd in gate.applicable().items():
        (scoped if _refs_any(cmd, task_files) else whole)[name] = cmd
    return scoped, whole


def run_command_map(
    commands: dict[str, str],
    *,
    cwd: str | None = None,
    timeout_s: int = 600,
    pythonpath_roots: Sequence[str] = (),
) -> GateResult:
    """Run named gate commands in fail-fast order; return the FIRST failure verbatim."""
    env = _gate_env(cwd, pythonpath_roots)
    for name, command in commands.items():
        try:
            proc = subprocess.run(
                shlex.split(command), cwd=cwd, capture_output=True, text=True,
                timeout=timeout_s, env=env,
            )
        except FileNotFoundError as exc:
            # Gate tool not on PATH — a failed gate, not a crash. Escalates the task (design §8/§11)
            # instead of killing an unattended batch run on the first missing binary.
            return GateResult(ok=False, failed=name, log=f"gate {name!r}: command not found: {exc}")
        except subprocess.TimeoutExpired:
            return GateResult(ok=False, failed=name, log=f"gate {name!r}: timed out after {timeout_s}s")
        if proc.returncode != 0:
            return GateResult(ok=False, failed=name, log=(proc.stdout + proc.stderr).strip())
    return GateResult(ok=True, failed=None, log="")


def run_whole_program_gates(
    commands: dict[str, str],
    *,
    cwd: str | None = None,
    timeout_s: int = 600,
    pythonpath_roots: Sequence[str] = (),
) -> GateResult:
    """Run the deferred item-level whole-program gates (frontend `tsc --noEmit` for both type and
    lint), with ONE tolerance: a gate whose tsc errors are ALL in test files is not a block.

    Those test files are Claude-authored fixtures the coder is forbidden to edit (`forbid_test_edits`)
    and they already run green under the per-task test gate — so failing the item's product
    integration on their strict-tsc nits is unwinnable from task scope (the anti-pattern the harness
    exists to avoid). A single error in a NON-test (product) file still fails the gate. Tolerated
    failures are summarized in the returned log rather than blocking. Non-tsc gates are unaffected.
    """
    env = _gate_env(cwd, pythonpath_roots)
    notes: list[str] = []
    for name, command in commands.items():
        try:
            proc = subprocess.run(
                shlex.split(command), cwd=cwd, capture_output=True, text=True,
                timeout=timeout_s, env=env,
            )
        except FileNotFoundError as exc:
            return GateResult(ok=False, failed=name, log=f"gate {name!r}: command not found: {exc}")
        except subprocess.TimeoutExpired:
            return GateResult(ok=False, failed=name, log=f"gate {name!r}: timed out after {timeout_s}s")
        if proc.returncode != 0:
            log = (proc.stdout + proc.stderr).strip()
            test_only, n = tsc_errors_all_in_tests(log)
            if test_only:
                notes.append(
                    f"gate {name!r}: {n} tsc error(s), all in test files — tolerated "
                    f"(coder-untouchable fixtures; they pass the runtime test gate)"
                )
                continue
            return GateResult(ok=False, failed=name, log=log)
    return GateResult(ok=True, failed=None, log="\n".join(notes))


def run_gates(
    gate: Gate,
    *,
    cwd: str | None = None,
    timeout_s: int = 600,
    pythonpath_roots: Sequence[str] = (),
    task_files: Sequence[str] = (),
    skip_whole_program: bool = False,
) -> GateResult:
    """Run applicable gates in fail-fast order; return the FIRST failure verbatim.

    The verbatim log is the single biggest quality lever for small models (design §8) —
    it is pasted back into the next coder attempt. `pythonpath_roots` (see `_gate_env`) ensure
    Python gates import the worktree's code, not the editable-installed `main` copy. When
    `skip_whole_program` is set, gates that don't reference `task_files` are deferred (run once
    at item level) rather than run per-task — see `split_scoped_whole`.
    """
    commands = gate.applicable()
    if skip_whole_program:
        commands, _ = split_scoped_whole(gate, task_files)
    return run_command_map(
        commands, cwd=cwd, timeout_s=timeout_s, pythonpath_roots=pythonpath_roots
    )


def render_gate(gate_template: dict[str, str], *, files: list[str], test_file: str | None) -> Gate:
    """Substitute {files}/{test_file} in the config gate templates into a concrete Gate."""
    files_arg = " ".join(files)

    def sub(cmd: str | None) -> str | None:
        if not cmd:
            return None
        if "{test_file}" in cmd and not test_file:
            return None
        return cmd.format(files=files_arg, test_file=test_file or "")

    return Gate(
        test=sub(gate_template.get("test")),
        lint=sub(gate_template.get("lint")),
        type=sub(gate_template.get("type")),
        eval=sub(gate_template.get("eval")),
    )
