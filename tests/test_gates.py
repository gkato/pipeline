"""Deterministic gate runner (design §9): fail-fast ordering + resilience. A gate that can't
even spawn (missing tool) or hangs (timeout) must be a *failed gate*, not an exception that
kills an unattended `pipe night` run — the coder then escalates the task (§8/§11)."""

from __future__ import annotations

import gates
from schemas import Gate


def test_run_gates_passes_when_command_succeeds() -> None:
    assert gates.run_gates(Gate(test="true")).ok


def test_run_gates_reports_first_failure_verbatim() -> None:
    res = gates.run_gates(Gate(test="sh -c 'echo boom; exit 1'"))
    assert not res.ok and res.failed == "test" and "boom" in res.log


def test_run_gates_missing_tool_is_a_failure_not_a_crash() -> None:
    res = gates.run_gates(Gate(test="definitely-not-a-real-binary-xyz --run"))
    assert not res.ok and res.failed == "test"
    assert "not found" in res.log  # graceful: escalates the task, doesn't raise


def test_run_gates_timeout_is_a_failure_not_a_crash() -> None:
    res = gates.run_gates(Gate(test="sleep 5"), timeout_s=1)
    assert not res.ok and res.failed == "test" and "timed out" in res.log


def test_gate_env_prepends_worktree_src_to_pythonpath(tmp_path) -> None:
    """The §14 isolation fix: worktree source roots go on PYTHONPATH ahead of any inherited one,
    so tests import the code under test rather than an editable install pinned to main."""
    import os
    env = gates._gate_env(cwd=str(tmp_path), pythonpath_roots=["apps/api/src"])
    first = env["PYTHONPATH"].split(os.pathsep)[0]
    assert first == str(tmp_path / "apps" / "api" / "src")  # absolute, resolved against the worktree


def test_gate_env_no_roots_leaves_pythonpath_untouched(monkeypatch) -> None:
    monkeypatch.delenv("PYTHONPATH", raising=False)
    assert "PYTHONPATH" not in gates._gate_env()


def test_split_scoped_whole_by_file_reference() -> None:
    # backend: command names the file → scoped; frontend: whole-program (no file ref)
    g = Gate(
        test="pnpm -C apps/web exec vitest run test/button.test.tsx",  # scoped (names test file)
        lint="pnpm -C apps/web lint",                                  # whole-program
        type_="pnpm -C apps/web typecheck",                            # whole-program
    )
    # task_files are REPO-relative; the vitest command uses an apps/web-relative path — the
    # scoped test gate must still be recognised (basename bridge), not deferred as whole-program.
    scoped, whole = gates.split_scoped_whole(
        g, ["apps/web/components/ui/button.tsx", "apps/web/test/button.test.tsx"]
    )
    assert set(scoped) == {"test"} and set(whole) == {"lint", "type"}


def test_run_gates_skips_whole_program_when_deferred() -> None:
    # only the whole-program 'lint' (would fail); skipping it leaves nothing to run → ok
    g = Gate(lint="false")  # whole-program: doesn't reference the task file
    res = gates.run_gates(g, task_files=["apps/web/x.tsx"], skip_whole_program=True)
    assert res.ok  # deferred, not run
    assert not gates.run_gates(g, task_files=["apps/web/x.tsx"], skip_whole_program=False).ok


def test_tsc_errors_all_in_tests_classifier() -> None:
    import gates
    test_only = (
        "test/data-display.test.tsx(48,12): error TS2532: Object is possibly 'undefined'.\n"
        "test/design-tokens.test.ts(41,19): error TS18048: 'x' is possibly 'undefined'."
    )
    ok, n = gates.tsc_errors_all_in_tests(test_only)
    assert ok is True and n == 2
    # a single PRODUCT-file error means it must still block
    mixed = test_only + "\ncomponents/ui/icon.tsx(10,3): error TS2322: bad."
    ok, n = gates.tsc_errors_all_in_tests(mixed)
    assert ok is False and n == 3
    # non-tsc output (pytest/mypy) never matches -> no tolerance
    assert gates.tsc_errors_all_in_tests("E   TypeError: execute() takes 2 args") == (False, 0)


def test_run_whole_program_gates_tolerates_test_only_tsc(tmp_path) -> None:
    import sys
    import gates
    py = sys.executable
    # type gate: emit test-only tsc errors, exit 1 -> tolerated (pass); lint gate: clean
    type_cmd = (
        f"{py} -c "
        "\"import sys; print('test/a.test.ts(1,1): error TS2532: x'); sys.exit(1)\""
    )
    res = gates.run_whole_program_gates({"type": type_cmd, "lint": f"{py} -c \"pass\""})
    assert res.ok is True and "tolerated" in res.log
    # a product-file tsc error still blocks
    bad = f"{py} -c \"import sys; print('src/x.ts(1,1): error TS2532: x'); sys.exit(1)\""
    assert gates.run_whole_program_gates({"type": bad}).ok is False
