"""Data contracts for the dev orchestration pipeline.

These models are the contract between every stage (PLAN -> CODE -> GATE -> REVIEW -> PR)
and are persisted as JSON/YAML so runs are resumable and auditable. See
DESIGN.md sections 5-6, 14-16.

pydantic v2.  `pip install -r requirements.txt`
"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #
class ItemType(str, Enum):
    """Selects the executor + gate for a backlog item (design §14)."""

    CODE = "code"    # local model implements; Claude writes tests; test/lint/type/eval gate
    SPEC = "spec"    # Claude drafts doc/ADR; human sign-off gate; no coder loop
    SPIKE = "spike"  # research; output = findings + spawned follow-up items
    INFRA = "infra"  # IaC/config; code-track shell with a swapped gate
    EVAL = "eval"    # new/updated agent eval set; eval-suite gate


class ItemStatus(str, Enum):
    DRAFT = "draft"        # raw capture; PLAN elicits the detail (never hand-authored up front)
    READY = "ready"        # PLAN has run >=1 interaction (the planning interview); now specifiable
    PLANNED = "planned"    # PLAN ran: tasks + tests + estimate exist, nothing dispatched
    CODING = "coding"
    REVIEW = "review"
    DONE = "done"
    BLOCKED = "blocked"    # dependency / file-conflict / escalation


class TaskStatus(str, Enum):
    PENDING = "pending"
    PASSED = "passed"
    ESCALATED = "escalated"  # local model failed max_attempts -> Claude/human
    FAILED = "failed"


class EffortBucket(str, Enum):
    """Light sizing for non-code items, which have no task count (design §15)."""

    S = "S"
    M = "M"
    L = "L"


class Executor(str, Enum):
    """Who writes the code for a task (design §8). Same gates apply regardless."""

    LOCAL = "local"    # the local model — default for repetitive, envelope-sized tasks
    CLAUDE = "claude"  # deliberate choice for base architecture / reference / cross-cutting tasks


# --------------------------------------------------------------------------- #
# Task-level models (design §6-§9)
# --------------------------------------------------------------------------- #
class Gate(BaseModel):
    """Deterministic verification commands. The harness, not the model, is the judge.

    `type_` carries the YAML/JSON key `type` via alias to avoid shadowing the builtin.
    A None field means that gate does not apply to this task.
    """

    model_config = ConfigDict(populate_by_name=True)

    test: str | None = None                       # pytest on the Claude-authored test (objective target)
    lint: str | None = None                       # ruff check
    type_: str | None = Field(default=None, alias="type")  # mypy / pyright
    eval: str | None = None                       # agent/skill eval suite (platform invariant)

    def applicable(self) -> dict[str, str]:
        """Ordered {name: command} of the gates that apply, fail-fast order:
        test -> type -> eval -> lint.

        Correctness gates (test/type/eval) come BEFORE style (lint) deliberately: fail-fast stops
        at the first failure, so if a cosmetic, auto-fixable lint nit (e.g. import order) ran first
        it would mask a real test/type failure in the feedback — the model would keep 'fixing'
        imports and never see the actual bug. Style is auto-fixed pre-gate and evaluated last."""
        ordered = [("test", self.test), ("type", self.type_), ("eval", self.eval), ("lint", self.lint)]
        return {name: cmd for name, cmd in ordered if cmd}


class Task(BaseModel):
    """The unit the local model codes. MUST be self-contained AND fit the capability envelope."""

    id: str
    title: str
    depends_on: list[str] = Field(default_factory=list)
    target_files: list[str]                       # ideally ONE; rewriteable within the output cap
    context_files: list[str] = Field(default_factory=list)  # read-only, injected as context
    test_file: str | None = None                  # AUTHORED BY CLAUDE, committed before coding (code/eval tracks)
    instruction: str
    gate: Gate
    executor: Executor = Executor.LOCAL           # planner assigns; human may override (design §8)
    max_attempts: int = 3
    est_output_tokens: int | None = None          # planner self-check vs the envelope output cap

    def envelope_applies(self) -> bool:
        """Envelope size limits only bind LOCAL tasks; Claude-coded tasks aren't capped (design §8)."""
        return self.executor == Executor.LOCAL

    def fits_envelope(self, output_token_cap: int) -> bool:
        """True if the planner's estimate is within the output budget (design §2)."""
        if self.est_output_tokens is None:
            return True  # unknown -> let the runtime truncation check catch it
        return self.est_output_tokens <= output_token_cap


class Plan(BaseModel):
    """Claude's output from PLAN, covering the WHOLE feature (design §6)."""

    backlog_ref: str                              # BacklogItem.id
    summary: str
    branch: str
    base_branch: str | None = None                # committish the run's worktree is cut from
    #                                               (default main; `pipe re-plan` sets it to the
    #                                               previous attempt's unmerged branch so the
    #                                               incremental re-plan builds on that work)
    replan_of: str | None = None                  # source item id when this plan is a re-plan;
    #                                               plan-review loads that plan to show prior work
    tasks: list[Task] = Field(default_factory=list)

    def topo_order(self) -> list[Task]:
        """Tasks in dependency order (stable). Raises on a cycle."""
        by_id = {t.id: t for t in self.tasks}
        visited: dict[str, int] = {}  # 0=visiting, 1=done
        out: list[Task] = []

        def visit(tid: str) -> None:
            state = visited.get(tid)
            if state == 1:
                return
            if state == 0:
                raise ValueError(f"dependency cycle at task {tid!r}")
            visited[tid] = 0
            for dep in by_id[tid].depends_on:
                if dep in by_id:
                    visit(dep)
            visited[tid] = 1
            out.append(by_id[tid])

        for t in self.tasks:
            visit(t.id)
        return out

    def critical_path_depth(self) -> int:
        """Longest dependency chain = minimum serial coding rounds (design §15)."""
        by_id = {t.id: t for t in self.tasks}
        memo: dict[str, int] = {}

        def depth(tid: str) -> int:
            if tid in memo:
                return memo[tid]
            deps = [d for d in by_id[tid].depends_on if d in by_id]
            memo[tid] = 1 + max((depth(d) for d in deps), default=0)
            return memo[tid]

        return max((depth(t.id) for t in self.tasks), default=0)


# --------------------------------------------------------------------------- #
# Result / audit models (design §6, §16)
# --------------------------------------------------------------------------- #
class TaskAttempt(BaseModel):
    n: int
    gate_failed: str | None = None  # which gate failed (test/lint/type/eval), None if passed
    gate_log: str = ""


class TaskResult(BaseModel):
    task_id: str
    status: TaskStatus
    attempts: int
    commit: str | None = None
    gate_log: str = ""
    duration_s: float | None = None  # wall-clock this task took this execution (all attempts)
    history: list[TaskAttempt] = Field(default_factory=list)
    # Provenance — stamped on EVERY result (not just escalated/Claude ones), so the §16
    # "by executor" metrics and any post-merge defect trace know exactly what produced the code.
    executor: Executor | None = None  # local | claude
    model: str | None = None          # exact model id used (backend.model or claude.model)
    backend: str | None = None        # endpoint / provider the model ran behind


class StageEvent(BaseModel):
    """One stage transition, appended to runs/<id>/events.jsonl -> feeds §16 metrics."""

    item_id: str
    task_id: str | None = None
    stage: str                 # plan | dispatch | code | gate | review | pr
    status: str                # started | passed | failed | escalated | done
    at: datetime
    detail: str = ""


# --------------------------------------------------------------------------- #
# Review models (design §10 — Claude's compliance-first review output)
# --------------------------------------------------------------------------- #
class ReviewFinding(BaseModel):
    """One finding from REVIEW, tagged with the checklist category it belongs to."""

    category: str                 # one of config.review.checklist (alignment/pii/.../code_quality)
    severity: str = "minor"       # info | minor | major | blocker
    note: str
    file: str | None = None       # repo-relative path the finding anchors to, if any


class ReviewReport(BaseModel):
    """Structured output of the REVIEW stage: the findings Claude reports, any whole-file fixes
    it applies as extra commits, and the compliance sign-off. The human is still the final gate
    (HITL invariant) — a `signoff` here is Claude's assessment, not an approval to merge."""

    findings: list[ReviewFinding] = Field(default_factory=list)
    fixes: dict[str, str] = Field(default_factory=dict)  # repo-relative path -> whole-file content
    signoff: bool = False          # no unresolved blocker in the compliance categories
    summary: str = ""

    def blockers(self) -> list[ReviewFinding]:
        return [f for f in self.findings if f.severity == "blocker"]


# --------------------------------------------------------------------------- #
# Backlog item (design §14)
# --------------------------------------------------------------------------- #
class BacklogItem(BaseModel):
    """One backlog entry. Schema is kept tracker-round-trippable for the Phase B cutover."""

    id: str
    title: str
    type: ItemType = ItemType.CODE
    tracker_ref: str | None = None                # link back to Jira/Linear/GitHub
    priority: str = "P2"                           # P0-P3 or a WSJF score string
    status: ItemStatus = ItemStatus.DRAFT
    depends_on: list[str] = Field(default_factory=list)  # item-level deps (e.g. code depends on a spec)
    size_tasks: int | None = None                  # filled by PLAN for code items
    effort_bucket: EffortBucket | None = None      # for non-code items (no task count)
    file_globs: list[str] = Field(default_factory=list)  # aggregated touched paths -> conflict serialization
    figma_refs: list[str] | None = None            # Figma frame URLs (intended design) for plan-review comparison
    created: date | None = None
    updated: date | None = None
    description: str = ""                          # free-text body Claude reads during PLAN

    def is_code_track(self) -> bool:
        """code + infra + eval run a coder/gate loop; spec + spike are doc/human tracks (design §14)."""
        return self.type in (ItemType.CODE, ItemType.INFRA, ItemType.EVAL)
