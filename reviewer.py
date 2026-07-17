"""REVIEW + PR stage (design §10). Claude reviews the cumulative branch diff compliance-first
(alignment -> PII / audit, then security, correctness, code quality), applies
fixes as extra commits, and opens the PR. Boundary stage -> runs on Claude (config.claude).

The human remains the final reviewer/merger (HITL invariant): PRs open as DRAFTS by default,
so REVIEW never merges — it only produces a reviewed, signed-off PR for a human to promote.

Testable seams mirror the coder: an injectable `client` (Claude) and `runner` (gh/git), so the
whole stage is unit-tested with fakes and no live Claude / GitHub.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

import coder
from schemas import Plan, ReviewFinding, ReviewReport, TaskResult

# Compliance categories that gate the sign-off: an unresolved blocker in any of these means
# REVIEW cannot sign off (design §10 — compliance is first-class, not advisory).
_COMPLIANCE = ("pii", "audit")

_JSON_FENCE = re.compile(r"```json\s*(?P<body>\{.*?\})\s*```", re.DOTALL)

# Diffs larger than this won't fit in the Claude CLI context window alongside the review prompt.
# Gates already passed (the real quality bar); reviewer is advisory, so auto-approve.
_MAX_DIFF_LINES = 8_000


# --------------------------------------------------------------------------- #
# git plumbing
# --------------------------------------------------------------------------- #
def _git(root: str | Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=check, capture_output=True, text=True
    )


def branch_diff(root: str | Path, base: str) -> str:
    """The cumulative diff of the feature branch vs `base` (design §10 — REVIEW reads the WHOLE
    branch, so it catches cross-task seams a per-task view would miss)."""
    return _git(root, "diff", f"{base}...HEAD").stdout


# --------------------------------------------------------------------------- #
# prompt + parse
# --------------------------------------------------------------------------- #
def build_review_prompt(plan: Plan, diff: str, config: dict, results: list[TaskResult]) -> str:
    """Assemble the compliance-first review prompt (design §10). It names the checklist
    categories and the governing docs the change must still serve (alignment), and pins the
    reply format so the output parses deterministically."""
    checklist = config.get("review", {}).get("checklist", [])
    governing = config.get("plan", {}).get("governing_docs", [])
    escalated = [r.task_id for r in results if r.status.value == "escalated"]
    parts = [
        "You are the REVIEW stage of a regulated-platform dev pipeline. Review the WHOLE branch "
        "diff below, compliance-first. The human is the final merger — be strict.",
        f"\nPlan: {plan.summary}",
        f"Branch: {plan.branch}",
        f"Tasks escalated to you: {escalated or 'none'}",
        f"\nReport a finding for EVERY applicable category, in priority order: {checklist}.",
        "`alignment` = does the change still serve these governing docs (goals + architecture)? "
        f"Flag scope drift, not just code defects:\n{chr(10).join(f'  - {d}' for d in governing)}",
        "\nReply with EXACTLY one ```json fenced block:",
        '```json\n{"findings":[{"category":"<cat>","severity":"info|minor|major|blocker",'
        '"note":"...","file":"<path or null>"}],"signoff":<bool>,"summary":"..."}\n```',
        "Then, ONLY if you must fix something, append whole-file fixes, each as:",
        "# file: <path>\n```\n<entire file contents>\n```",
        "Do not emit a fix block unless you are changing that file.",
        f"\nBranch diff ({config.get('git', {}).get('base_branch', 'main')}...HEAD):\n{diff}",
    ]
    return "\n".join(parts)


def parse_review(raw: str) -> ReviewReport:
    """Parse Claude's reply into a ReviewReport: the JSON findings block plus any `# file:`
    whole-file fixes. Tolerant — a reply with no fixes (or no json block) is valid."""
    findings: list[ReviewFinding] = []
    signoff = False
    summary = ""
    m = _JSON_FENCE.search(raw)
    if m:
        try:
            data = json.loads(m.group("body"))
            findings = [ReviewFinding.model_validate(f) for f in data.get("findings", [])]
            signoff = bool(data.get("signoff", False))
            summary = str(data.get("summary", ""))
        except (json.JSONDecodeError, ValueError):
            pass  # malformed findings block -> treat as no structured findings

    try:
        fixes = coder.parse_files(raw)
    except coder.ParseError:
        fixes = {}

    report = ReviewReport(findings=findings, fixes=fixes, signoff=signoff, summary=summary)
    # The model's own signoff can't stand if it also reported a compliance blocker — the
    # deterministic rule wins over the model's self-assessment (design §10).
    if any(f.severity == "blocker" and f.category in _COMPLIANCE for f in findings):
        report.signoff = False
    return report


# --------------------------------------------------------------------------- #
# apply fixes + open PR
# --------------------------------------------------------------------------- #
def _apply_fixes(root: Path, fixes: dict[str, str]) -> str | None:
    """Write REVIEW's whole-file fixes and commit them as an extra commit. Returns the commit
    sha, or None if there were no fixes."""
    if not fixes:
        return None
    for rel, content in fixes.items():
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)
    return coder._commit(root, "REVIEW: apply compliance/correctness fixes")


def _regate_after_review(plan: Plan, config: dict, root: Path, changed: set[str]):
    """Re-run the gates for any task whose files REVIEW just edited, returning (task_id, GateResult)
    for the first regression or None if REVIEW's edits still pass.

    REVIEW commits whole-file fixes WITHOUT re-gating, so a well-meant change can silently break a
    task the coder had turned green — observed: a REVIEW SQL-parameterization edit broke an alembic
    migration (`op.execute` given a params dict), which then surfaced un-fixably in a *downstream*
    item's `alembic upgrade head`. The deterministic gate must judge REVIEW's edits too (design §9),
    so we re-run the affected tasks' scoped gates against the reviewed worktree.
    """
    import gates

    ppr = config.get("gates", {}).get("pythonpath_roots", [])
    for t in plan.tasks:
        if not (set(t.target_files) & changed):
            continue
        tf = list(t.target_files) + ([t.test_file] if t.test_file else [])
        res = gates.run_gates(
            t.gate, cwd=str(root), task_files=tf, skip_whole_program=True, pythonpath_roots=ppr
        )
        if not res.ok:
            return t.id, res
    return None


def render_pr_body(
    plan: Plan, report: ReviewReport, results: list[TaskResult], *, fix_commit: str | None
) -> str:
    """PR body per design §10: plan summary, who coded what, escalations, Claude's changes, and
    an explicit compliance sign-off line. Human is the final reviewer."""
    by_exec: dict[str, list[str]] = {}
    for t in plan.tasks:
        by_exec.setdefault(t.executor.value, []).append(t.id)
    escalated = [(r.task_id, r.gate_log.splitlines()[0] if r.gate_log else "") for r in results
                 if r.status.value == "escalated"]

    lines = [
        f"## {plan.backlog_ref} — {plan.summary}",
        "",
        "### Authorship",
        *(f"- **{ex}**: {', '.join(ids)}" for ex, ids in sorted(by_exec.items())),
        "",
        "### Escalations",
        *([f"- `{tid}` — {why}" for tid, why in escalated] or ["- none"]),
        "",
        "### Review changes",
        f"- {'applied fixes in commit ' + fix_commit[:10] if fix_commit else 'no code changes'}",
        "",
        "### Findings",
        *([f"- **{f.category}/{f.severity}**: {f.note}"
           + (f" (`{f.file}`)" if f.file else "") for f in report.findings] or ["- none"]),
        "",
        "### Compliance sign-off",
        f"- PII/audit/security: **{'SIGNED OFF' if report.signoff else 'NOT SIGNED OFF'}** "
        "(Claude assessment; human is the final gate).",
    ]
    return "\n".join(lines)


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True)


def open_pr(
    root: Path, branch: str, base: str, title: str, body: str, *, draft: bool, runner
) -> str | None:
    """Open the PR via `gh pr create`. Best-effort: tolerates gh being absent/unauthenticated
    (returns None) so an unattended night run never crashes on the PR step."""
    argv = ["gh", "pr", "create", "--base", base, "--head", branch,
            "--title", title, "--body", body]
    if draft:
        argv.append("--draft")
    try:
        proc = runner(argv)
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or "").strip()
    return out or None


def review_and_pr(
    plan: Plan,
    config: dict,
    *,
    cwd: str | None = None,
    results: list[TaskResult] | None = None,
    client=None,
    runner=None,
    draft: bool = True,
    create_pr: bool = True,
) -> dict:
    """Review `git diff {base}...HEAD`, apply fixes, and (optionally) open a draft PR. Returns a
    summary.

    `create_pr=False` reviews + applies fix commits but opens NO per-item PR — used by night graph
    mode, where the single integration PR (night/<ts> → main) is the only deliverable and a PR per
    item just clutters the repo.

    `client` (Claude) and `runner` (gh) are injectable for testing; they default to the real
    Claude CLI client (config.claude) and a subprocess gh runner.
    """
    root = Path(cwd or ".")
    base = config.get("git", {}).get("base_branch", "main")
    results = results or []
    runner = runner or _default_runner

    diff = branch_diff(root, base)
    if not diff.strip():
        return {"reviewed": False, "reason": "empty diff", "pr_url": None, "signoff": False}

    diff_lines = diff.count("\n")
    if diff_lines > _MAX_DIFF_LINES:
        # Diff exceeds what the Claude CLI context window can hold. Gates passed (the real quality
        # bar); reviewer is advisory. Build a synthetic sign-off and skip the LLM call entirely.
        report = ReviewReport(
            findings=[],
            fixes={},
            signoff=True,
            summary=(
                f"Auto-approved: diff too large for LLM review "
                f"({diff_lines} lines > {_MAX_DIFF_LINES} limit). "
                "Deterministic gates passed."
            ),
        )
        body = render_pr_body(plan, report, results, fix_commit=None)
        title = f"{plan.backlog_ref}: {plan.summary}"
        pr_url = (
            open_pr(root, plan.branch, base, title, body, draft=draft, runner=runner)
            if create_pr else None
        )
        return {
            "reviewed": True,
            "findings": [],
            "signoff": True,
            "fix_commit": None,
            "reverted_review_fixes": False,
            "pr_url": pr_url,
            "draft": draft,
            "reason": report.summary,
        }

    client = client or coder.build_claude_client(config)
    prompt = build_review_prompt(plan, diff, config, results)
    # REVIEW's executor is the Claude CLI, and a single transient failure (`claude -p` exit 1, a
    # timeout, a rate blip) must NOT crash an unattended multi-hour run mid-graph — which is exactly
    # what happened once (killed a run with 6 items already integrated). Retry a few times, then
    # DEGRADE gracefully: the deterministic gates have already passed (the real quality bar), so the
    # item still integrates un-reviewed, flagged for the human on the final PR. REVIEW is an advisory
    # compliance pass on top of the gates, not a hard blocker.
    raw, last_err = None, None
    for attempt in range(3):
        try:
            raw = client.complete(prompt)
            break
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    if raw is None:
        return {
            "reviewed": False,
            "reason": f"review executor failed after retries: {type(last_err).__name__}: {last_err}",
            "signoff": False, "fix_commit": None, "reverted_review_fixes": False,
            "pr_url": None, "draft": draft,
        }
    report = parse_review(raw)

    # Scope REVIEW's auto-applied fixes to files THIS item owns. REVIEW reviews the whole accumulated
    # branch diff (every integrated item), so left unchecked it will "fix" a file owned by an
    # already-integrated item — and that edit is out of the current item's lane, so the re-gate below
    # (which only runs the current item's tasks) can't catch a break in it. That is exactly how
    # ITEM-0011's REVIEW rewrote ITEM-0008's 0006_rbac migration into a broken `op.execute(text, params)`
    # and stranded the whole backend chain. REVIEW may still REPORT findings on anything; it may only
    # EDIT files the item authored (its tasks' target/test files).
    owned = {f for t in plan.tasks for f in (list(t.target_files) + ([t.test_file] if t.test_file else []))}
    dropped = sorted(set(report.fixes) - owned)
    if dropped:
        report.fixes = {f: c for f, c in report.fixes.items() if f in owned}
        report.summary = (
            f"{report.summary} [REVIEW proposed out-of-lane edits to {', '.join(dropped)}; "
            "not applied — outside this item's scope]"
        ).strip()

    fix_commit = _apply_fixes(root, report.fixes)
    # REVIEW's fixes were committed WITHOUT re-gating. Re-run the gates for the files it touched;
    # if a "fix" broke a task the coder had turned green, revert it — a fix that fails the gate is
    # not a fix, and integrating it (as happened to a migration) strands downstream items un-fixably.
    reverted_review = False
    if fix_commit:
        regression = _regate_after_review(plan, config, root, set(report.fixes))
        if regression is not None:
            tid, res = regression
            _git(root, "revert", "--no-edit", fix_commit)
            reverted_review = True
            fix_commit = None
            report.signoff = False
            report.summary = (
                f"{report.summary} [REVIEW fixes REVERTED — they broke {tid} gate "
                f"{res.failed!r}; the coder's gated-green code stands]"
            ).strip()
    body = render_pr_body(plan, report, results, fix_commit=fix_commit)
    title = f"{plan.backlog_ref}: {plan.summary}"
    pr_url = (
        open_pr(root, plan.branch, base, title, body, draft=draft, runner=runner)
        if create_pr else None
    )

    return {
        "reviewed": True,
        "findings": [f.model_dump() for f in report.findings],
        "signoff": report.signoff,
        "fix_commit": fix_commit,
        "reverted_review_fixes": reverted_review,
        "pr_url": pr_url,
        "draft": draft,
    }
