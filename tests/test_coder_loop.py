"""ITEM-0004 / T2 (RED until coder.py implements the retry loop).

Drives code_task with a fake model client (no live backend) through the real gate
runner in a throwaway git repo.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from coder import code_task
from schemas import Executor, Gate, Task, TaskStatus

CONFIG = {
    "coder": {"max_attempts": 3, "forbid_test_edits": True, "forbid_out_of_scope": True},
    "git": {"one_commit_per_task": True},
    "envelope": {"output_tokens_min": 4000, "max_loc_per_task": 600},
}

GOOD = "# file: a.py\n```python\nVALUE = 'DONE'\n```\n"
BAD = "# file: a.py\n```python\nVALUE = 'nope'\n```\n"
TEST_EDIT = "# file: t.py\n```python\nassert True\n```\n"


class FakeClient:
    def __init__(self, *responses: str) -> None:
        self.responses = list(responses)
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.responses.pop(0)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "seed").write_text("x")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


def _task(**kw: object) -> Task:
    base: dict[str, object] = dict(
        id="T9",
        title="demo",
        depends_on=[],
        target_files=["a.py"],
        context_files=[],
        test_file="t.py",
        instruction="make a.py contain DONE",
        gate=Gate(test="grep -q DONE a.py"),
        executor=Executor.LOCAL,
    )
    base.update(kw)
    return Task(**base)  # type: ignore[arg-type]


def test_happy_path_writes_commits_and_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = code_task(_task(), CONFIG, cwd=str(repo), client=FakeClient(GOOD))

    assert result.status == TaskStatus.PASSED
    assert "DONE" in (repo / "a.py").read_text()
    assert result.commit
    log = subprocess.run(
        ["git", "-C", str(repo), "log", "--oneline"], capture_output=True, text=True
    ).stdout
    assert "T9: demo" in log


def test_retries_then_passes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    client = FakeClient(BAD, GOOD)
    result = code_task(_task(), CONFIG, cwd=str(repo), client=client)

    assert result.status == TaskStatus.PASSED
    assert result.attempts == 2
    # The failing gate output is fed back, so the second prompt differs from the first.
    assert client.prompts[1] != client.prompts[0]


def test_rejects_test_file_edits_and_escalates(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    client = FakeClient(TEST_EDIT, TEST_EDIT, TEST_EDIT)
    result = code_task(_task(), CONFIG, cwd=str(repo), client=client)

    assert result.status == TaskStatus.ESCALATED
    assert not (repo / "t.py").exists()


# --------------------------------------------------------------------------- #
# auto-install of missing modules (env gap, not a coding failure)
# --------------------------------------------------------------------------- #
import coder  # noqa: E402
from gates import GateResult  # noqa: E402


def test_missing_module_parsing() -> None:
    assert coder._missing_module("E   ModuleNotFoundError: No module named 'cryptography'") == "cryptography"
    assert coder._missing_module("No module named 'sqlalchemy.orm'") == "sqlalchemy"  # top-level
    assert coder._missing_module("some other failure") is None


def test_pip_install_maps_import_name_to_package(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(coder.subprocess, "run", fake_run)
    ok, _ = coder._pip_install("psycopg2", CONFIG)
    assert ok and "psycopg2-binary" in calls[0]  # mapped, not the import name


def test_gate_autoinstall_installs_missing_then_passes(monkeypatch) -> None:
    # gate fails once on a missing module, then passes after the (faked) install
    results = iter([
        GateResult(ok=False, failed="test", log="ModuleNotFoundError: No module named 'cryptography'"),
        GateResult(ok=True, failed=None, log=""),
    ])
    monkeypatch.setattr(coder, "run_gates", lambda *a, **k: next(results))
    installs: list[str] = []
    monkeypatch.setattr(coder, "_pip_install", lambda mod, cfg: (installs.append(mod), (True, "ok"))[1])

    result, installed = coder._gate_with_autoinstall(_task(), Path("."), CONFIG)
    assert result.ok and installed == ["cryptography"] and installs == ["cryptography"]


def test_gate_autoinstall_does_not_loop_on_persistent_missing(monkeypatch) -> None:
    # install "succeeds" but the module is still reported missing → must stop after one try
    monkeypatch.setattr(coder, "run_gates", lambda *a, **k:
                        GateResult(ok=False, failed="test", log="No module named 'ghost'"))
    n = {"installs": 0}
    monkeypatch.setattr(coder, "_pip_install", lambda mod, cfg: (n.__setitem__("installs", n["installs"] + 1), (True, "ok"))[1])

    result, installed = coder._gate_with_autoinstall(_task(), Path("."), CONFIG)
    assert not result.ok and n["installs"] == 1  # attempted the module exactly once, no infinite loop


# --------------------------------------------------------------------------- #
# escalate-to-Claude when the local model exhausts its attempts (design M3)
# --------------------------------------------------------------------------- #
from schemas import Executor  # noqa: E402


def test_local_failure_escalates_to_claude_then_passes(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    # local client always writes BAD (never passes the grep-DONE gate)
    local = FakeClient(BAD, BAD, BAD)
    monkeypatch.setattr(coder, "build_client", lambda cfg: local)
    # Claude is "usable" and, when escalated to, writes GOOD
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: True)
    monkeypatch.setattr(coder, "build_claude_client", lambda cfg, cwd=None: FakeClient(GOOD))

    cfg = {**CONFIG, "coder": {**CONFIG["coder"], "escalate_to_claude": True, "claude_max_attempts": 2}}
    # client=None so the phased path (local → claude) runs, not an injected client
    result = code_task(_task(), cfg, cwd=str(repo), client=None)

    assert result.status == TaskStatus.PASSED
    assert result.executor == Executor.CLAUDE          # Claude finished it
    assert result.attempts == 4                        # 3 local + 1 claude
    assert "DONE" in (repo / "a.py").read_text()


def test_no_escalation_when_disabled(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(coder, "build_client", lambda cfg: FakeClient(BAD, BAD, BAD))
    # if escalation is off, build_claude_client must never be called
    monkeypatch.setattr(coder, "build_claude_client",
                        lambda cfg, cwd=None: (_ for _ in ()).throw(AssertionError("must not escalate")))
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: True)

    cfg = {**CONFIG, "coder": {**CONFIG["coder"], "escalate_to_claude": False}}
    result = code_task(_task(), cfg, cwd=str(repo), client=None)
    assert result.status == TaskStatus.ESCALATED and result.attempts == 3


def test_injected_client_never_auto_escalates(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(coder, "build_claude_client",
                        lambda cfg, cwd=None: (_ for _ in ()).throw(AssertionError("must not escalate")))
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: True)
    # an injected (test) client escalates normally, without reaching for Claude
    result = code_task(_task(), CONFIG, cwd=str(repo), client=FakeClient(BAD, BAD, BAD))
    assert result.status == TaskStatus.ESCALATED


def test_claude_client_runs_in_given_cwd(monkeypatch) -> None:
    """`claude -p` is agentic and writes files via tools; it must run in the worktree, not main
    (regression: escalations leaked module dirs into the main checkout)."""
    seen = {}

    def fake_run(cmd, **kw):
        seen["cwd"] = kw.get("cwd")
        return subprocess.CompletedProcess(cmd, 0, '{"result": "# file: a.py\\n```python\\nX=1\\n```"}', "")

    monkeypatch.setattr(coder.subprocess, "run", fake_run)
    client = coder.build_claude_client({"claude": {"mode": "cli"}}, cwd="/wt/ITEM-X")
    client.complete("do it")
    assert seen["cwd"] == "/wt/ITEM-X"


def test_escalation_preamble_includes_matched_hint() -> None:
    cfg = {"coder": {"escalation_hints": [
        {"match": "422", "hint": "raise HTTPException(401) from a dependency"},
        {"match": "segfault", "hint": "should not appear"},
    ]}}
    pre = coder._escalation_preamble("assert 422 == 401\nFAILED test_auth", 3, cfg)
    assert "already failed this exact task 3 time(s)" in pre
    assert "raise HTTPException(401)" in pre          # matched hint included
    assert "should not appear" not in pre             # non-matching hint excluded
    # no hints configured → just the minimal-change steering, no HINT lines
    assert "HINT:" not in coder._escalation_preamble("some other failure", 3, {})
def test_build_client_disables_silent_sdk_retries(monkeypatch) -> None:
    """A hung backend must fail fast into the coder's own retry loop, not be retried silently by
    the SDK (which multiplies the timeout and looks like a freeze)."""
    import coder
    captured = {}

    class FakeOpenAI:
        def __init__(self, **kw):
            captured.update(kw)

    import openai
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    coder.build_client({"backend": {"base_url": "http://x/v1", "api_key": "k",
                                    "model": "m", "request_timeout_s": 120}})
    assert captured["max_retries"] == 0
    assert captured["timeout"] == 120


def test_local_budget_follows_config_max_attempts(tmp_path, monkeypatch) -> None:
    """Local attempts come from config.coder.max_attempts (raised to 4), not a plan-baked value."""
    repo = _repo(tmp_path)
    monkeypatch.setattr(coder, "build_client", lambda cfg: FakeClient(BAD, BAD, BAD, BAD))
    cfg = {**CONFIG, "coder": {**CONFIG["coder"], "max_attempts": 4, "escalate_to_claude": False}}
    result = code_task(_task(), cfg, cwd=str(repo), client=None)
    assert result.status == TaskStatus.ESCALATED and result.attempts == 4  # 4 local, no claude


def test_final_review_preamble_is_holistic() -> None:
    from schemas import TaskAttempt
    hist = [
        TaskAttempt(n=1, gate_failed="test", gate_log="assert 422 == 401"),
        TaskAttempt(n=2, gate_failed="lint", gate_log="organize imports"),
    ]
    pre = coder._final_review_preamble(hist, {"coder": {"escalation_hints": [
        {"match": "422", "hint": "raise HTTPException(401)"}]}})
    assert "FINAL ATTEMPT" in pre
    assert "TEST is structurally broken" in pre          # invites diagnosing a broken test
    assert "attempt 1: failed=test" in pre and "attempt 2: failed=lint" in pre  # full history
    assert "raise HTTPException(401)" in pre             # matched hint carried in


def test_final_claude_attempt_uses_review(tmp_path, monkeypatch) -> None:
    """The last Claude attempt gets the holistic-review preamble, not the per-retry one."""
    repo = _repo(tmp_path)
    monkeypatch.setattr(coder, "build_client", lambda cfg: FakeClient(BAD, BAD))
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: True)
    seen = []

    class Recorder:
        def complete(self, prompt):
            seen.append(prompt)
            return BAD  # never passes → exhausts, so we can inspect the final prompt
    monkeypatch.setattr(coder, "build_claude_client", lambda cfg, cwd=None: Recorder())
    cfg = {**CONFIG, "coder": {**CONFIG["coder"], "max_attempts": 2,
                               "escalate_to_claude": True, "claude_max_attempts": 2}}
    code_task(_task(), cfg, cwd=str(repo), client=None)
    # last prompt sent to Claude is the final-review one
    assert "FINAL ATTEMPT" in seen[-1]
    assert "FINAL ATTEMPT" not in seen[-2]  # the earlier Claude attempt used the normal preamble


def test_gate_lint_failure_triggers_autofix_retry(tmp_path, monkeypatch) -> None:
    """A lint/format gate failure runs ruff --fix on the gate's files and retries once, so an
    auto-fixable nit (import sort) can't block a functionally-correct task (regression: 0008 T6)."""
    import coder
    from gates import GateResult
    results = iter([
        GateResult(ok=False, failed="lint", log="I001 organize imports\n1 fixable with --fix"),
        GateResult(ok=True, failed=None, log=""),  # passes after autofix
    ])
    monkeypatch.setattr(coder, "run_gates", lambda *a, **k: next(results))
    fixed = {"called": False}
    monkeypatch.setattr(coder, "_autofix", lambda root, paths, cfg: fixed.__setitem__("called", True))
    t = _task(target_files=["a.py"])
    # create the target so the existence filter includes it
    (tmp_path / "a.py").write_text("x=1\n")
    result, _ = coder._gate_with_autoinstall(t, tmp_path, CONFIG)
    assert fixed["called"] is True and result.ok  # autofix ran, gate passed on retry


def test_autofix_does_not_double_the_path(monkeypatch) -> None:
    """Regression for the silent no-op: _autofix must pass repo-relative paths AS-IS (they resolve
    against cwd=worktree), NOT prepend `root`. Prepending root to a cwd-relative path doubled it,
    so ruff never found the file and fixed nothing — every 'lint: organize imports' was autofix
    silently doing nothing, rejecting correct code on a nit the harness owns."""
    import coder
    from pathlib import Path
    calls = []
    monkeypatch.setattr(coder.subprocess, "run",
                        lambda argv, **k: calls.append((argv, k.get("cwd"))) or None)
    coder._autofix(Path("wt/ITEM-X"), ["apps/api/main.py"], {"coder": {"autofix": True}})
    argv, cwd = calls[0]
    assert "apps/api/main.py" in argv                       # passed as-is
    assert not any("wt/ITEM-X/apps/api/main.py" in a for a in argv)  # NOT doubled with root
    assert cwd.endswith("wt/ITEM-X")                        # runs inside the worktree


def test_claude_cli_timeout_becomes_retryable_attempt(tmp_path, monkeypatch) -> None:
    """A hung `claude -p` (TimeoutExpired) or a non-zero CLI exit (RuntimeError) must cost ONE
    attempt and fall through to the next executor phase — never crash the unattended night."""
    import subprocess as sp
    import coder
    repo = tmp_path
    (repo / "a.py").write_text("X='no'\n")
    for a in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "T"],
              ["add", "-A"], ["commit", "-m", "i"]):
        sp.run(["git", "-C", str(repo), *a], capture_output=True)
    # local phase: always TimeoutExpired; claude phase: succeeds. The run must survive the timeout
    # (not raise) and reach Claude, which fixes it.
    class _Hang:
        def complete(self, p):
            raise sp.TimeoutExpired(cmd="local", timeout=300)
    monkeypatch.setattr(coder, "build_client", lambda cfg: _Hang())
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: True)
    monkeypatch.setattr(coder, "build_claude_client",
                        lambda cfg, cwd=None: type("C", (), {"complete": lambda s, p: "# file: a.py\n```\nVALUE='DONE'\n```"})())
    from schemas import Executor, Gate, Task
    task = Task(id="TT", title="d", target_files=["a.py"], context_files=[], test_file="t.py",
                instruction="i", gate=Gate(test="grep -q DONE a.py"), executor=Executor.LOCAL)
    cfg = {"coder": {"max_attempts": 2, "escalate_to_claude": True, "claude_max_attempts": 1,
                     "forbid_test_edits": True, "forbid_out_of_scope": True},
           "git": {"one_commit_per_task": True},
           "envelope": {"output_tokens_min": 4000, "max_loc_per_task": 600}}
    res = coder.code_task(task, cfg, cwd=str(repo), client=None)
    assert res.status.value == "passed"
    assert any(a.gate_failed == "api" and "timed out" in a.gate_log for a in res.history)


def test_repair_whole_program_gate_fixes_and_regates(tmp_path, monkeypatch) -> None:
    """A whole-program (tsc) failure on an owned product file is repaired in-loop: the coder gets
    the errors, rewrites the file, and the gate re-runs green — instead of dead-ending at a block
    (the ITEM-0014 class). Scope-guarded to the listed files."""
    import coder
    root = tmp_path
    (root / "a.tsx").write_text("const x: unknown = 1;  // BROKEN\n")
    (root / "off.tsx").write_text("keep\n")
    whole = {"type": "grep -q FIXED a.tsx"}  # passes only once the file is repaired

    def fake_local(cfg):
        return type("C", (), {"complete": lambda s, p:
            "# file: a.tsx\n```\nconst x = 1;  // FIXED\n```\n"
            "# file: off.tsx\n```\nMALICIOUS\n```"})()  # off.tsx must be rejected by scope guard
    monkeypatch.setattr(coder, "build_client", fake_local)
    monkeypatch.setattr(coder, "_claude_usable", lambda cfg: False)

    ok, res, note = coder.repair_whole_program_gate(
        whole, ["a.tsx"], {"coder": {"max_attempts": 2}}, cwd=str(root),
        gate_log="a.tsx(1,1): error TS2322: Type 'unknown' is not assignable to type 'ReactNode'.")
    assert ok is True and "FIXED" in (root / "a.tsx").read_text()
    assert (root / "off.tsx").read_text() == "keep\n"  # scope guard held

    # unrepairable (model never emits FIXED) -> returns not-ok, no crash
    monkeypatch.setattr(coder, "build_client",
                        lambda cfg: type("C", (), {"complete": lambda s, p: "# file: a.tsx\n```\nstill broken\n```"})())
    (root / "a.tsx").write_text("const x: unknown = 1;\n")
    ok2, _res2, _n = coder.repair_whole_program_gate(
        whole, ["a.tsx"], {"coder": {"max_attempts": 2}}, cwd=str(root), gate_log="err")
    assert ok2 is False


def test_read_handles_directory_and_missing(tmp_path) -> None:
    """_read must never crash on a non-file path — a plan can list a directory (e.g. a component
    glob root) as a target/context file. A directory or missing path reads as empty, not a raise."""
    import coder
    (tmp_path / "components" / "ui").mkdir(parents=True)
    (tmp_path / "real.py").write_text("x=1\n")
    assert coder._read(tmp_path, "components/ui") == ""   # directory -> "" (was IsADirectoryError)
    assert coder._read(tmp_path, "missing.py") == ""      # absent  -> ""
    assert coder._read(tmp_path, "real.py") == "x=1\n"    # file    -> contents
    assert coder._read(tmp_path, None) == ""
