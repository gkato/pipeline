"""ITEM-0005 / T1 (RED until the Claude client + executor routing land).

`executor: claude` tasks must be driven by a Claude CLI client; `executor: local`
must still use the local OpenAI-compatible client. The gate, not the model, judges.
"""

from __future__ import annotations

import json
import subprocess

import coder
from schemas import Executor, Gate, Task

CLAUDE_CONFIG = {
    "claude": {
        "mode": "cli",
        "cli_cmd": "claude -p --output-format json",
        "model": "claude-opus-4-8",
    },
    "backend": {"base_url": "http://x/v1", "api_key": "sk-x", "model": "m"},
}


def _task(executor: Executor) -> Task:
    return Task(
        id="T1",
        title="x",
        target_files=[".pipeline/coder.py"],
        test_file=".pipeline/tests/test_x.py",
        instruction="x",
        gate=Gate(test="pytest -q"),
        executor=executor,
    )


def test_build_claude_client_parses_cli_json(monkeypatch) -> None:
    captured: dict = {}

    def fake_run(cmd, input=None, capture_output=False, text=False, **kw):
        captured["cmd"] = cmd
        captured["input"] = input
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"result": "# file: a.py\nx = 1\n"}), stderr=""
        )

    monkeypatch.setattr(coder.subprocess, "run", fake_run)

    client = coder.build_claude_client(CLAUDE_CONFIG)
    out = client.complete("PROMPT")

    assert out == "# file: a.py\nx = 1\n"
    assert captured["cmd"][:2] == ["claude", "-p"]  # uses config.claude.cli_cmd
    assert captured["input"] == "PROMPT"  # prompt fed on stdin


def test_select_client_routes_by_executor(monkeypatch) -> None:
    monkeypatch.setattr(coder, "build_client", lambda config: "LOCAL_CLIENT")
    monkeypatch.setattr(coder, "build_claude_client", lambda config, cwd=None: "CLAUDE_CLIENT")

    assert coder.select_client(_task(Executor.LOCAL), CLAUDE_CONFIG) == "LOCAL_CLIENT"
    assert coder.select_client(_task(Executor.CLAUDE), CLAUDE_CONFIG) == "CLAUDE_CLIENT"
