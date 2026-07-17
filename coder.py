"""CODE stage (design §8). The local model writes implementation to pass the pre-written test.
Backend-agnostic: talks to any OpenAI-compatible /v1 endpoint via the openai SDK.

The deterministic guards (don't touch test_file / out-of-scope, reject truncation) are the
load-bearing parts — the gate, never the model, is the judge.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Protocol

from gates import run_gates
from openai import APIError
from schemas import Executor, Task, TaskAttempt, TaskResult, TaskStatus


class ParseError(ValueError):
    """The model output could not be parsed into whole files (or looks truncated)."""


# A whole file is introduced by a `# file: <path>` marker. We accept it either just
# before the code fence or as the first line inside it — small models emit both.
_MARKER = re.compile(r"#\s*file:\s*(?P<path>\S+)")


def parse_files(text: str) -> dict[str, str]:
    """Extract whole files from path-tagged blocks (design §8 — never diffs).

    Tolerant of fence placement: ``# file: <path>`` may sit before the ```` ``` ```` fence
    or as the first line inside it. Fence lines are stripped; an unterminated fence is
    treated as truncation.
    """
    files: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    in_fence = False
    saw_marker = False

    def flush() -> None:
        if current is not None:
            content = "".join(buf)
            files[current] = content if content.endswith("\n") else content + "\n"

    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("```"):
            was_in_fence = in_fence
            in_fence = not in_fence
            if was_in_fence and current is not None:  # closing fence ends the block
                flush()
                current = None
                buf = []
            continue
        marker = _MARKER.match(stripped)
        if marker:
            flush()
            current = marker.group("path")
            buf = []
            saw_marker = True
            continue
        if current is not None:
            buf.append(line)

    if in_fence:
        raise ParseError("truncated output: a file block fence was not closed")
    flush()
    if not files:
        if saw_marker:
            raise ParseError("empty file block in model output")
        raise ParseError("no '# file:' blocks found in model output")
    return files


def check_scope(files: dict[str, str], task: Task, allow_test_edit: bool = False) -> str | None:
    """Reject edits to the test file or any path outside the task's target files.

    allow_test_edit=True on the holistic final Claude attempt so it can fix a broken test.
    """
    if not allow_test_edit and task.test_file in files:
        return f"refused: must not edit the test file {task.test_file}"
    allowed = set(task.target_files) | ({task.test_file} if allow_test_edit else set())
    out_of_scope = sorted(p for p in files if p not in allowed)
    if out_of_scope:
        return f"refused: out-of-scope files not in target_files: {out_of_scope}"
    return None


class ModelClient(Protocol):
    def complete(self, prompt: str) -> str: ...


def build_client(config: dict) -> ModelClient:
    """A thin OpenAI-compatible client reading config.backend (any /v1 endpoint)."""
    from openai import OpenAI

    backend = config["backend"]
    inner = OpenAI(
        base_url=backend["base_url"],
        api_key=backend["api_key"],
        timeout=backend.get("request_timeout_s", 300),
        # Default max_retries is 2, so a stalled/erroring request is retried SILENTLY by the SDK
        # up to 2 more times (each its own full timeout) → a hung backend blocks ~3x the timeout
        # with no log, looking dead. Fail fast into the coder's own visible retry loop instead
        # (which logs "attempt N: failed=api" and re-prompts). Configurable via backend.max_retries.
        max_retries=int(backend.get("max_retries", 0)),
    )
    model = backend["model"]
    temperature = backend.get("temperature", 0.1)
    extra_body = backend.get("extra_body") or {}

    class _Client:
        def complete(self, prompt: str) -> str:
            resp = inner.chat.completions.create(
                model=model,
                temperature=temperature,
                messages=[{"role": "user", "content": prompt}],
                extra_body=extra_body,
            )
            return resp.choices[0].message.content or ""

    return _Client()


def build_claude_client(
    config: dict, cwd: str | None = None, extra_args: list[str] | None = None
) -> ModelClient:
    """A client that drives the Claude Code CLI (config.claude) for executor=claude tasks.

    For mode 'cli' it runs ``config.claude.cli_cmd`` (default ``claude -p --output-format
    json``), feeds the prompt on stdin, and returns the ``result`` field of the JSON reply
    (falling back to raw stdout if it isn't JSON). The same whole-file/parse/guard/gate loop
    then applies — the gate, not Claude, is still the judge (design §8).

    `cwd` MUST be the item's worktree: `claude -p` is agentic and may write files via its own
    tools, so running it anywhere else leaks those writes into that directory (it polluted the
    `main` checkout with stray module dirs before this was threaded through).

    `extra_args` are appended to the CLI argv for THIS client only — used to scope a headless
    call's `--allowedTools` (e.g. the Figma-MCP fetch in plan_review) without touching the
    shared `cli_cmd` that every coder task inherits.
    """
    claude = config.get("claude", {})
    mode = claude.get("mode", "cli")
    if mode != "cli":
        raise NotImplementedError(f"claude client mode {mode!r} not supported (use 'cli')")
    cmd = [*claude.get("cli_cmd", "claude -p --output-format json").split(), *(extra_args or [])]
    # `claude -p` is agentic (reads files, edits, runs gates over many turns), so a real call on a
    # hard task legitimately runs 20-40 min. But with NO timeout a genuinely hung call (network
    # stall, API wedge) blocks the ENTIRE unattended night forever with no recovery. A generous
    # per-attempt ceiling lets legit long calls finish yet turns a truly stuck one into a failed
    # attempt the loop can retry (design §8 — bounded, visible failures, never a silent freeze).
    timeout_s = claude.get("cli_timeout_s", 2400)

    class _ClaudeClient:
        def complete(self, prompt: str) -> str:
            proc = subprocess.run(
                cmd, input=prompt, capture_output=True, text=True, cwd=cwd, timeout=timeout_s
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"claude CLI exited {proc.returncode}: {proc.stderr.strip()[:500]}"
                )
            out = proc.stdout.strip()
            try:
                data = json.loads(out)
            except json.JSONDecodeError:
                return out
            return data["result"] if isinstance(data, dict) and "result" in data else out

    return _ClaudeClient()


def select_client(task: Task, config: dict, cwd: str | None = None) -> ModelClient:
    """Pick the client by the task's executor: the Claude CLI for executor=claude, the
    local OpenAI-compatible backend otherwise (design §8). `cwd` (the worktree) is passed to
    the Claude CLI so its agentic file-writes stay in the worktree, not the main checkout."""
    if task.executor == Executor.CLAUDE:
        return build_claude_client(config, cwd=cwd)
    return build_client(config)


def _claude_usable(config: dict) -> bool:
    """True if the Claude CLI is invocable — the gate for auto-escalating a failed local task."""
    import shutil

    claude = config.get("claude", {})
    if claude.get("mode", "cli") != "cli":
        return True  # sdk mode validates its key at call time
    return shutil.which(claude.get("cli_cmd", "claude").split()[0]) is not None


def _claude_provenance(config: dict) -> tuple[str, str]:
    """(model, backend) stamped on a TaskResult that Claude completed via escalation."""
    claude = config.get("claude", {})
    return claude.get("model", "claude"), f"claude-{claude.get('mode', 'cli')}"


def _escalation_preamble(gate_log: str, local_attempts: int, config: dict) -> str:
    """Steering text prepended to the escalation feedback. Raw retries don't fix a repeatable
    blind spot — so tell the stronger model the local one already failed this exact gate, to make
    the MINIMAL change that satisfies the failing assertions, and surface any pattern-matched hint
    (config.coder.escalation_hints: [{match, hint}]) for known traps like FastAPI 422-vs-401."""
    lines = [
        f"NOTE: a weaker local model already failed this exact task {local_attempts} time(s) on the "
        "same gate. Read the failing test assertions literally and make the MINIMAL change to the "
        "target file(s) to satisfy them; do not restructure code that already passes.",
    ]
    log = (gate_log or "").lower()
    for h in config.get("coder", {}).get("escalation_hints", []):
        m = (h.get("match") or "").lower()
        if m and m in log and h.get("hint"):
            lines.append(f"HINT: {h['hint']}")
    return "\n".join(lines) + "\n\n"


def _final_review_preamble(history: list[TaskAttempt], config: dict) -> str:
    """Steering for the LAST Claude attempt before human escalation. Rather than another blind
    retry, hand over the ENTIRE failure history and demand a holistic review: diagnose why every
    prior attempt failed, decide whether the code or the *test* is at fault, and produce a
    definitive fix. Smarter than N identical retries — and it surfaces broken tests (like the
    stringized-Depends 422 trap) instead of silently escalating them to a human."""
    digest = []
    for a in history:
        tail = (a.gate_log or "").strip().splitlines()[-6:]
        digest.append(f"  attempt {a.n}: failed={a.gate_failed}\n    " + "\n    ".join(tail))
    hints = config.get("coder", {}).get("escalation_hints", [])
    hint_lines = [
        f"HINT: {h['hint']}"
        for h in hints
        if (h.get("match") or "").lower() in "\n".join(d.lower() for d in digest) and h.get("hint")
    ]
    return (
        "THIS IS THE FINAL ATTEMPT before this task is handed to a human. Every prior attempt "
        "(local model and Claude) has failed — full history below. STOP and REVIEW holistically:\n"
        "  1. Re-read the test's assertions and the target file(s) from scratch.\n"
        "  2. Look across ALL prior failures for the common root cause the retries kept missing.\n"
        "  3. Decide honestly whether the IMPLEMENTATION is wrong or the TEST is structurally "
        "broken/un-passable (e.g. a fixture/annotation bug that fails regardless of code). If the "
        "test is at fault, say so explicitly and precisely in a comment at the top of your output "
        "— do not fake a pass.\n"
        "  4. Otherwise produce the complete, correct implementation that satisfies every assertion.\n\n"
        + ("\n".join(hint_lines) + "\n\n" if hint_lines else "")
        + "FULL FAILURE HISTORY:\n" + "\n".join(digest) + "\n\n"
    )


def provenance(task: Task, config: dict) -> tuple[str, str]:
    """(model, backend) actually used for this task's executor — stamped on every TaskResult
    so metrics/audit can trace which model produced which commit (design §16)."""
    if task.executor == Executor.CLAUDE:
        claude = config.get("claude", {})
        return claude.get("model", "claude"), f"claude-{claude.get('mode', 'cli')}"
    backend = config.get("backend", {})
    return backend.get("model", "unknown"), backend.get("base_url", "unknown")


def _read(root: Path, rel: str | None) -> str:
    if not rel:
        return ""
    path = root / rel
    # Guard `is_file`, NOT `exists`: a plan sometimes lists a DIRECTORY (e.g. a `components/ui`
    # glob root) as a target/context file. `path.exists()` is True for a dir, and read_text() on a
    # dir raises IsADirectoryError — which once crashed a 19-item run dead on a single bad path.
    # A non-file path reads as empty (nothing to show the model), never a crash.
    try:
        return path.read_text() if path.is_file() else ""
    except (OSError, UnicodeDecodeError):
        return ""


def build_prompt(
    task: Task,
    targets: dict[str, str],
    contexts: dict[str, str],
    test_contents: str,
    last_error: str,
    allow_test_edit: bool = False,
) -> str:
    """Assemble the model prompt. The verbatim last gate error is the biggest quality
    lever for small models (design §8), so it is appended on every retry."""
    parts = [
        "Implement ONE task. Reply with WHOLE files only, each formatted exactly as:",
        "# file: <path>\n```\n<entire file contents>\n```",
        f"\nTask: {task.title}\nInstruction: {task.instruction}",
        f"\nYou may write ONLY these files: {task.target_files}",
    ]
    if allow_test_edit:
        parts.append(
            f"You MAY also edit the test file {task.test_file} if it has a structural defect"
            " (wrong fixture, broken helper, missing table dependency) — but only if that is"
            " the root cause. Prefer fixing the implementation first."
        )
    else:
        parts.append(f"You must NOT modify the test file: {task.test_file}")
    parts.append(f"\nThe test that must pass:\n# {task.test_file}\n{test_contents}")
    parts += [f"\nContext (read-only) {p}:\n{c}" for p, c in contexts.items()]
    parts += [f"\nCurrent {p}:\n{c}" for p, c in targets.items()]
    if last_error:
        parts.append(f"\nYour previous attempt failed — fix it:\n{last_error}")
    return "\n".join(parts)


def _autofix(root: Path, paths: list[str], config: dict) -> None:
    """Apply deterministic formatting (ruff --fix + format) to written Python files
    before gating. Formatting is mechanical, not a correctness judgment — small models
    routinely produce correct code with mis-sorted imports they can't self-fix, so the
    harness normalizes it rather than burning retries (learned from the first local run).

    Paths are repo-relative and passed as-is, run with cwd = the (absolute) worktree — the SAME
    convention the gate uses (`ruff check apps/api/…`). Previously this prepended `root` to each
    path *and* set cwd=root; with a relative root that doubled the path, so ruff never found the
    files and silently fixed NOTHING — every "lint failed: organize imports" was autofix being a
    no-op, rejecting correct code on a nit the harness was supposed to fix itself."""
    if not config.get("coder", {}).get("autofix", True):
        return
    py = [p for p in paths if p.endswith(".py")]
    if not py:
        return
    cwd = str(Path(root).resolve())
    for cmd in (["-m", "ruff", "check", "--fix"], ["-m", "ruff", "format"]):
        subprocess.run([sys.executable, *cmd, *py], cwd=cwd, capture_output=True)


# A gate that fails purely because a third-party module isn't installed is an *environment*
# gap, not a coding failure — the local model can't `pip install`, so without this it would
# escalate valid work forever (learned running the RBAC item: cryptography wasn't installed).
_MISSING_MODULE = re.compile(r"No module named ['\"]([\w.]+)['\"]")

# Import name → pip package, for the cases where they differ. Extend via config.coder.
_DEFAULT_PKG_MAP = {
    "jwt": "PyJWT[crypto]",
    "psycopg2": "psycopg2-binary",
    "yaml": "PyYAML",
    "dotenv": "python-dotenv",
    "dateutil": "python-dateutil",
    "bs4": "beautifulsoup4",
    "PIL": "Pillow",
    "cv2": "opencv-python",
    "sklearn": "scikit-learn",
}


def _missing_module(gate_log: str) -> str | None:
    """The top-level module name a gate failed to import, if the failure was a missing module."""
    m = _MISSING_MODULE.search(gate_log or "")
    return m.group(1).split(".")[0] if m else None


def _pip_install(module: str, config: dict) -> tuple[bool, str]:
    """Install the pip package for an import name into the running interpreter's env. Returns
    (ok, log). The command is a config template so uv/pip/index are swappable."""
    coder = config.get("coder", {})
    pkg = {**_DEFAULT_PKG_MAP, **(coder.get("module_package_map") or {})}.get(module, module)
    tmpl = coder.get("install_cmd", "{python} -m pip install {package}")
    argv = shlex.split(tmpl.format(python=sys.executable, package=pkg))
    proc = subprocess.run(argv, capture_output=True, text=True)
    return proc.returncode == 0, f"install {pkg}: {(proc.stdout + proc.stderr).strip()[-400:]}"


def _gate_with_autoinstall(task: Task, root: Path, config: dict):
    """Run the gate; if it fails only because a module is missing, install it and re-run. Bounded
    by config.coder.max_auto_installs per call so a genuinely-broken import can't loop. Each module
    is attempted once. Returns the final GateResult plus the list of module names installed."""
    coder = config.get("coder", {})
    gates_cfg = config.get("gates", {})
    roots = gates_cfg.get("pythonpath_roots", [])
    defer = gates_cfg.get("defer_whole_program", False)
    task_files = list(task.target_files) + ([task.test_file] if task.test_file else [])
    enabled = coder.get("auto_install_missing", True)
    cap = int(coder.get("max_auto_installs", 8))
    installed: list[str] = []
    lint_autofixed = False
    while True:
        result = run_gates(
            task.gate, cwd=str(root), pythonpath_roots=roots,
            task_files=task_files, skip_whole_program=defer,
        )
        if result.ok:
            return result, installed
        # Belt-and-suspenders for auto-fixable style: if the lint/format gate fails, run ruff --fix
        # on the gate's OWN files and retry once. Pre-gate autofix should have handled it, but a
        # path/config quirk let it through repeatedly (0008 T6 died 9x on ruff "organize imports"
        # that --fix trivially resolves). Targeting task.target_files here can't miss the file.
        if coder.get("autofix", True) and result.failed in ("lint", "format") and not lint_autofixed:
            _autofix(root, [p for p in task.target_files if (root / p).exists()], config)
            lint_autofixed = True
            continue
        if not enabled:
            return result, installed
        mod = _missing_module(result.log)
        if mod is None or mod in installed or len(installed) >= cap:
            return result, installed
        ok, _log = _pip_install(mod, config)
        installed.append(mod)
        if not ok:
            return result, installed  # install failed → report the original gate failure
        # module now present → loop re-runs the gate (before the test is judged)


def _commit(root: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    # Only commit if something is actually staged — a model that reproduces the existing
    # implementation (e.g. on a re-run) leaves nothing to commit, and `git commit` would
    # otherwise exit non-zero and crash the loop.
    has_changes = (
        subprocess.run(["git", "-C", str(root), "diff", "--cached", "--quiet"]).returncode != 0
    )
    if has_changes:
        subprocess.run(
            ["git", "-C", str(root), "commit", "-m", message], check=True, capture_output=True
        )
    head = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    )
    return head.stdout.strip()


def repair_whole_program_gate(
    whole_cmds: dict[str, str],
    files: list[str],
    config: dict,
    *,
    cwd: str,
    pythonpath_roots=(),
    gate_log: str,
):
    """Repair a failing deferred whole-program gate (frontend `tsc`) in-loop instead of blocking.

    The whole-program gate runs ONCE at item end, so a type error in a product file the coder owns
    never reaches the coder — it just dead-ends at a block (e.g. ITEM-0014: an `unknown` rendered in
    JSX). This feeds the compiler errors + current contents of the OWNED erroring files back to the
    model and lets it fix the types, re-running the gate after each attempt. Local-first, then Claude
    (types are Claude's strength on escalation). `files` are repo-relative and the only files the
    model may touch (scope guard). Returns (ok, GateResult, note).
    """
    import gates as _gates

    root = Path(cwd)
    allowed = set(files)

    def _prompt() -> str:
        parts = [
            "The project's whole-program type/lint check FAILS. Fix ONLY the files below so it "
            "passes. Do NOT change runtime behavior — correct the TYPES (add annotations, narrow, "
            "or coerce values, e.g. String(x) when rendering an unknown in JSX).",
            "\nCompiler errors:",
            gate_log.strip(),
            "\nReturn EVERY corrected file, each as:\n# file: <path>\n```\n<entire file contents>\n```",
        ]
        for f in files:
            parts.append(f"\n# current: {f}\n```\n{_read(root, f)}\n```")
        return "\n".join(parts)

    phases = [(build_client(config), int(config.get("coder", {}).get("max_attempts", 4)))]
    if _claude_usable(config):
        phases.append(
            (build_claude_client(config, cwd), int(config.get("coder", {}).get("claude_max_attempts", 6)))
        )

    last = _gates.run_whole_program_gates(whole_cmds, cwd=cwd, pythonpath_roots=pythonpath_roots)
    if last.ok:
        return True, last, "already green"
    for client, budget in phases:
        for _ in range(max(1, budget)):
            try:
                raw = client.complete(_prompt())
            except (APIError, subprocess.TimeoutExpired, RuntimeError):
                continue
            try:
                fixes = {f: c for f, c in parse_files(raw).items() if f in allowed}
            except ParseError:
                continue
            if not fixes:
                continue
            for rel, content in fixes.items():
                (root / rel).write_text(content)
            last = _gates.run_whole_program_gates(
                whole_cmds, cwd=cwd, pythonpath_roots=pythonpath_roots
            )
            if last.ok:
                return True, last, f"repaired {', '.join(sorted(fixes))}"
    return False, last, "repair exhausted"


def code_task(
    task: Task, config: dict, *, cwd: str | None = None, client: ModelClient | None = None
) -> TaskResult:
    """Drive the model to make task.test_file pass; the gate (not the model) is the judge.

    Whole-file output (design §8), guarded against test/scope/truncation violations,
    retried up to task.max_attempts with the verbatim gate log fed back, committed on
    green, escalated otherwise.
    """
    root = Path(cwd or ".")
    injected = client is not None  # a test/caller-supplied client — never auto-escalate past it
    if client is None:
        client = select_client(task, config, cwd=str(root))
    commit_each = config.get("git", {}).get("one_commit_per_task", True)
    model, backend = provenance(task, config)
    coder_cfg = config.get("coder", {})

    history: list[TaskAttempt] = []
    last_error = ""

    # Attempt phases: the task's own client first, then — for a LOCAL task that exhausts its
    # attempts — escalate to Claude (design M3) before giving up. The local model can't do every
    # task (auth logic, complex domain code); a hard one should be finished by a stronger model
    # rather than block the whole backlog. Skipped when a client was injected (tests).
    local_budget = int(coder_cfg.get("max_attempts", task.max_attempts))
    phases: list[tuple[ModelClient, int, Executor, tuple[str, str]]] = [
        (client, local_budget, task.executor, (model, backend))
    ]
    if (
        not injected
        and coder_cfg.get("escalate_to_claude", True)
        and task.executor == Executor.LOCAL
        and _claude_usable(config)
    ):
        phases.append((
            build_claude_client(config, cwd=str(root)),
            int(coder_cfg.get("claude_max_attempts", 2)),
            Executor.CLAUDE,
            _claude_provenance(config),
        ))

    n = 0
    for ph_client, budget, ph_executor, (ph_model, ph_backend) in phases:
        escalating = ph_executor == Executor.CLAUDE and task.executor == Executor.LOCAL
        if escalating:
            print(f"    escalating {task.id} to Claude ({budget} attempt(s)) — local exhausted")
            # Reflect the ACTUAL executor in the live status: the local model is idle now, the
            # work is on Claude — so `pipe status` shows [claude]/escalating, not a stale [local].
            _rd = config.get("paths", {}).get("runs_dir")
            if _rd:
                import status
                status.update(_rd, task=task.id, executor="claude", phase="escalating-to-claude")
        for attempt_i in range(budget):
            n += 1
            # On escalation, prepend a preamble to the error feedback: the local model already
            # failed this exact gate N times, so tell the stronger model to make the MINIMAL change
            # to satisfy the failing assertions, plus any pattern-matched hints for known blind
            # spots (e.g. FastAPI 422-vs-401 auth). Raw retries alone don't fix a repeatable bug.
            #
            # The FINAL Claude attempt is special: instead of another blind retry (or giving up to
            # a human), it's a holistic REVIEW pass — Claude gets the entire failure history and is
            # told to step back, diagnose the root cause (including "the test itself is broken"),
            # and produce a definitive fix. This is the last chance before human escalation.
            err = last_error
            final_review = escalating and attempt_i == budget - 1
            if escalating and last_error:
                if final_review:
                    print(f"    final Claude attempt for {task.id} — holistic review of all failures")
                    err = _final_review_preamble(history, config) + last_error
                else:
                    err = _escalation_preamble(last_error, len(history), config) + last_error
            prompt = build_prompt(
                task,
                {p: _read(root, p) for p in task.target_files},
                {p: _read(root, p) for p in task.context_files},
                _read(root, task.test_file),
                err,
                allow_test_edit=final_review,
            )
            try:
                raw = ph_client.complete(prompt)
            except (APIError, subprocess.TimeoutExpired, RuntimeError) as exc:
                # Retryable executor failures, NOT crashes: local backend API error / HTTP timeout
                # (APIError), a hung Claude CLI hitting its cli_timeout_s (TimeoutExpired), or a
                # non-zero `claude -p` exit (RuntimeError from the CLI client). Any of these must
                # cost ONE attempt and fall through to the next, never abort the whole night.
                if isinstance(exc, subprocess.TimeoutExpired):
                    last_error = f"executor timed out after {exc.timeout:.0f}s (no output)"
                else:
                    last_error = f"executor error: {type(exc).__name__}: {exc}"
                history.append(TaskAttempt(n=n, gate_failed="api", gate_log=last_error))
                continue
            try:
                files = parse_files(raw)
            except ParseError as exc:
                last_error = f"output parse error: {exc}"
                history.append(TaskAttempt(n=n, gate_failed="parse", gate_log=last_error))
                continue

            reason = check_scope(files, task, allow_test_edit=final_review)
            if reason is not None:
                last_error = reason
                history.append(TaskAttempt(n=n, gate_failed="scope", gate_log=reason))
                continue

            for rel, content in files.items():
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content)

            # Autofix ALL of the task's files that exist, not just the ones rewritten this attempt
            # — otherwise an unchanged target (e.g. main.py) keeps its unsorted imports and fails
            # the lint gate on an auto-fixable nit, blocking functionally-correct code (observed on
            # 0008 T6: Claude passed the test but 6 attempts died on ruff "organize imports").
            autofix_paths = list(dict.fromkeys(
                list(files) + [p for p in task.target_files if (root / p).exists()]
            ))
            _autofix(root, autofix_paths, config)
            result, auto_installed = _gate_with_autoinstall(task, root, config)
            if auto_installed:
                print(f"    auto-installed missing module(s): {', '.join(auto_installed)}")
            if result.ok:
                commit = _commit(root, f"{task.id}: {task.title}") if commit_each else None
                return TaskResult(
                    task_id=task.id,
                    status=TaskStatus.PASSED,
                    attempts=n,
                    commit=commit,
                    history=history,
                    executor=ph_executor,
                    model=ph_model,
                    backend=ph_backend,
                )
            last_error = f"gate '{result.failed}' failed:\n{result.log}"
            history.append(TaskAttempt(n=n, gate_failed=result.failed, gate_log=result.log))

    # Both the local model and (if tried) Claude exhausted their attempts → human decision.
    return TaskResult(
        task_id=task.id,
        status=TaskStatus.ESCALATED,
        attempts=n,
        gate_log=last_error,
        history=history,
        executor=task.executor,
        model=model,
        backend=backend,
    )
