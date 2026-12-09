"""The engineering-run lifecycle: a persisted state machine in plain Python.

Each ``RunStatus`` has a handler. Handlers are idempotent and resumable: they read state from
SQLite, do one stage of work, persist the result, and move the run to the next status. When
a human decision is required, the run stops in an ``awaiting_*`` status and `ai-team resume`
continues from there.

Agents make contextual recommendations; every decision with consequences (dependency
readiness, scope, approvals, check results, readiness for review) is made here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

from ai_team.agents.provider import AgentResult, CodingAgentProvider
from ai_team.agents.runner import AgentRunner, LimitReachedError, untrusted
from ai_team.configuration import TeamConfig, config_from_snapshot, load_repo_config
from ai_team.models import (
    ENGINEER_ROLES,
    Approval,
    ApprovalKind,
    ApprovalStatus,
    Assignment,
    AssignmentKind,
    AssignmentStatus,
    CheckStatus,
    CorrectionPlan,
    Finding,
    FindingStatus,
    PlannedAssignment,
    ReviewReport,
    Role,
    RunRecord,
    RunStatus,
    TechnicalPlan,
    TestPlan,
    Ticket,
    TicketAnalysis,
    WorkReport,
)
from ai_team.policies import (
    ReadinessInput,
    ReadinessReport,
    classify_change,
    evaluate_readiness,
    finding_is_blocking,
    matches_any,
    normalize_repo_path,
    pattern_within,
    role_scope,
    security_review_reasons,
    topological_order,
    validate_assignment_graph,
)
from ai_team.services.environments import (
    ExecutionEnvironment,
    IsolationUnavailableError,
    get_environment,
)
from ai_team.services.integration import IntegrationService, integration_branch
from ai_team.services.permissions import filesystem_violation, snapshot_changes, validate_worktree_changes
from ai_team.services.pull_requests import render_pull_request
from ai_team.services.verification import run_checks
from ai_team.services.worktrees import GitError, GitRepo, git
from ai_team.state import StateStore, new_run_id

MAX_CLARIFICATION_ROUNDS = 3
MAX_PLAN_REVISIONS = 3
MAX_CONFLICT_ROUNDS = 2
CONTEXT_DOCS = [
    "AGENTS.md",
    "CLAUDE.md",
    ".ai-team/architecture.md",
    ".ai-team/business_rules.md",
    ".ai-team/frontend_guidelines.md",
    ".ai-team/backend_guidelines.md",
    ".ai-team/database_schema.md",
    ".ai-team/development_environment.md",
    ".ai-team/security_guidelines.md",
    ".ai-team/testing_guidelines.md",
    ".ai-team/testing_strategy.md",
    ".ai-team/test_environment.md",
    ".ai-team/baseline_test_report.md",
]


class RunError(RuntimeError):
    pass


class Approver(Protocol):
    """Asks a human. Returns (approved?, response, responder) or None if nobody can answer now."""

    def decide(self, approval: Approval) -> tuple[bool, str, str] | None: ...


EventSink = Callable[[str, str], None]


# --------------------------------------------------------------------------- run creation


def create_run(
    store: StateStore,
    repo_path: Path,
    ticket: Ticket,
    *,
    mode: str | None = None,
    provider_name: str | None = None,
    config: TeamConfig | None = None,
) -> RunRecord:
    """Validate inputs, snapshot configuration and documentation, record the base commit."""
    if not GitRepo.is_repository(repo_path):
        raise RunError(f"{repo_path} is not a git repository")
    repo = GitRepo(GitRepo(repo_path).toplevel())
    cfg = config or load_repo_config(repo.path)
    if mode:
        cfg = cfg.model_copy(update={"execution": cfg.execution.model_copy(update={"approval_mode": mode})})
    if provider_name:
        cfg = cfg.model_copy(update={"agents": cfg.agents.model_copy(update={"provider": provider_name})})
    base_ref = cfg.repository.base_ref or cfg.repository.default_branch
    base_commit = repo.try_resolve(base_ref)
    if base_commit is None:
        raise RunError(f"base revision '{base_ref}' does not exist in {repo.path}")
    config_json, config_hash = cfg.snapshot()
    run_id = new_run_id()
    now = datetime.now(UTC)
    run = RunRecord(
        run_id=run_id,
        repo_path=str(repo.path),
        mode=cfg.execution.approval_mode,
        provider=cfg.agents.provider,
        ticket=ticket,
        config_json=config_json,
        config_hash=config_hash,
        base_ref=base_ref,
        base_commit=base_commit,
        deadline_at=(now + timedelta(minutes=cfg.limits.run_deadline_minutes)).isoformat(timespec="seconds"),
    )
    store.create_run(run)
    store.write_artifact(run_id, "config_snapshot.json", json.loads(config_json))
    store.write_artifact(run_id, "ticket.json", ticket.model_dump())
    # Snapshot repository documentation as of the base commit (agents cannot change it mid-run).
    for doc in CONTEXT_DOCS:
        content = repo.show_file(base_commit, doc)
        if content is None and (repo.path / doc).is_file():
            content = (repo.path / doc).read_text(encoding="utf-8", errors="replace")
        if content is not None:
            store.write_artifact(run_id, f"context/{doc.replace('/', '__')}", content)
    dirty = repo.dirty_files()
    store.add_event(
        run_id,
        "created",
        f"run created at base {base_ref}@{base_commit[:12]} ({run.mode} mode, provider {run.provider})",
    )
    if dirty:
        store.add_event(
            run_id,
            "warning",
            f"target repository has {len(dirty)} uncommitted change(s); they are NOT included and will not be modified",
        )
    return run


# --------------------------------------------------------------------------- readiness


def run_integrity_errors(run: RunRecord, expected_config_hash: str | None = None) -> list[str]:
    """Re-check persisted run state that later decisions depend on."""
    errors = []
    actual = hashlib.sha256(run.config_json.encode()).hexdigest()
    if actual != run.config_hash:
        errors.append("the configuration snapshot no longer matches its recorded SHA-256")
    if expected_config_hash is not None and run.config_hash != expected_config_hash:
        errors.append("the recorded configuration hash changed while the run was in progress")
    return errors


def compute_readiness(store: StateStore, run: RunRecord, *, expected_config_hash: str | None = None) -> ReadinessReport:
    integrity = run_integrity_errors(run, expected_config_hash)
    if integrity:
        return evaluate_readiness(
            ReadinessInput(
                config=TeamConfig(),
                config_hash=run.config_hash,
                integrated_commit=run.integrated_commit,
                base_commit=run.base_commit,
                assignments=[],
                checks=[],
                baseline_checks=[],
                findings=[],
                approvals=[],
                required_approval_kinds=[],
                security_required=run.security_required,
                reviews_done=run.reviews_done,
                integrity_errors=integrity,
            )
        )
    config = config_from_snapshot(run.config_json)
    assignments = store.list_assignments(run.run_id)
    scope: list[str] = []
    for a in assignments:
        if a.status != AssignmentStatus.SUPERSEDED:
            scope += a.allowed_paths
    integrated_files: list[str] = []
    if run.integrated_commit:
        integrated_files = GitRepo(run.repo_path).changed_files_between(run.base_commit, run.integrated_commit)
    return evaluate_readiness(
        ReadinessInput(
            config=config,
            config_hash=run.config_hash,
            integrated_commit=run.integrated_commit,
            base_commit=run.base_commit,
            assignments=assignments,
            checks=store.list_checks(run.run_id, run.integrated_commit, phase="verification"),
            baseline_checks=store.list_checks(run.run_id, run.base_commit, phase="baseline"),
            findings=store.list_findings(run.run_id),
            approvals=store.list_approvals(run.run_id),
            required_approval_kinds=[ApprovalKind.REQUIREMENTS.value, ApprovalKind.PLAN.value],
            security_required=run.security_required,
            reviews_done=run.reviews_done,
            integrated_files=integrated_files,
            integrated_scope=scope,
            requirements_approved_version=run.requirements_approved_version,
            requirements_current_version=run.requirements_version,
            plan_approved_version=run.plan_approved_version,
            plan_current_version=run.plan_version,
            integrated_assignments=list(run.integrated_assignments),
            planned_test_cases=len(store.list_test_cases(run.run_id)),
        )
    )


# --------------------------------------------------------------------------- orchestrator


class Orchestrator:
    def __init__(
        self,
        store: StateStore,
        provider: CodingAgentProvider,
        run_id: str,
        *,
        approver: Approver | None = None,
        on_event: EventSink | None = None,
        environment: ExecutionEnvironment | None = None,
    ):
        self.store = store
        self.provider = provider
        self.run_id = run_id
        run = store.get_run(run_id)
        integrity = run_integrity_errors(run)
        if integrity:
            raise RunError(f"run state tampered: {'; '.join(integrity)}; refusing to continue run {run_id}")
        self.config: TeamConfig = config_from_snapshot(run.config_json)
        self.config_hash = run.config_hash
        self.repo = GitRepo(run.repo_path)
        self.runner = AgentRunner(store, provider, self.config, run_id)
        self.approver = approver
        self.on_event = on_event or (lambda kind, msg: None)
        self._env_override = environment
        self.ws = store.workspace_dir(run_id)
        self.run_dir = store.run_dir(run_id)

    # ------------------------------------------------------------------ helpers

    @property
    def run(self) -> RunRecord:
        return self.store.get_run(self.run_id)

    def event(self, kind: str, message: str, data: dict | None = None) -> None:
        self.store.add_event(self.run_id, kind, message, data)
        self.on_event(kind, message)

    def status(self, status: RunStatus, message: str = "", **changes) -> RunRecord:
        run = self.store.set_status(self.run_id, status, message, **changes)
        self.on_event("status", message or f"→ {status.value}")
        return run

    def escalate(self, reason: str) -> bool:
        run = self.run
        self.status(
            RunStatus.ESCALATED,
            f"escalated: {reason}",
            escalation_reason=reason,
            escalated_from=run.status if run.status != RunStatus.ESCALATED else run.escalated_from,
        )
        return True  # continue the loop: the ESCALATED handler raises the human checkpoint

    def environment(self) -> ExecutionEnvironment:
        if self._env_override is not None:
            return self._env_override
        return get_environment(self.config)

    def context_docs(self, names: list[str] | None = None, limit: int = 12_000) -> str:
        parts = []
        ctx_dir = self.run_dir / "context"
        for doc in names or CONTEXT_DOCS:
            p = ctx_dir / doc.replace("/", "__")
            if p.exists():
                text = p.read_text(encoding="utf-8", errors="replace")
                if len(text) > limit:
                    text = text[:limit] + "\n…[truncated]"
                parts.append(untrusted(f"repository-doc:{doc}", text))
        return "\n\n".join(parts) or "(no repository documentation has been installed; run `ai-team onboard`)"

    def ticket_block(self) -> str:
        t = self.run.ticket
        body = f"Title: {t.title}\n\n{t.description}\n"
        if t.acceptance_criteria:
            body += "\nRequested acceptance criteria:\n" + "\n".join(f"- {a}" for a in t.acceptance_criteria)
        if t.labels:
            body += f"\nLabels: {', '.join(t.labels)}"
        if t.notes:
            body += f"\nNotes: {t.notes}"
        for c in t.comments[:30]:
            body += f"\n\nComment by {c.author}:\n{c.body}"
        return untrusted("engineering-ticket", body)

    def requirements(self, version: int | None = None) -> dict:
        run = self.run
        return self.store.get_document(self.run_id, "requirements", version or run.requirements_version) or {}

    def plan(self, version: int | None = None) -> dict:
        run = self.run
        return self.store.get_document(self.run_id, "plan", version or run.plan_version) or {}

    def base_worktree(self) -> Path:
        """Read-only (by policy) checkout of the base commit for planning agents."""
        path = self.ws / "base"
        if not path.exists():
            self.repo.add_worktree(path, None, self.run.base_commit)
            self.store.put_workspace(self.run_id, "base", str(path), None, self.run.base_commit, "active")
        return path

    def checkpoint(
        self,
        kind: ApprovalKind,
        summary: str,
        proposal: dict,
        version: int | None,
        *,
        requires_human: bool,
        wait_status: RunStatus,
        options: list[str] | None = None,
    ) -> ApprovalStatus | None:
        existing = [
            a for a in self.store.list_approvals(self.run_id) if a.kind == kind and a.subject_version == version
        ]
        ap = existing[-1] if existing else None
        if ap is None or (ap.status == ApprovalStatus.REJECTED and ap.proposal != proposal):
            ap = self.store.create_approval(
                Approval(
                    approval_id=self.store.new_approval_id(self.run_id, kind.value),
                    run_id=self.run_id,
                    kind=kind,
                    subject_version=version,
                    summary=summary,
                    proposal=proposal,
                    requires_human=requires_human,
                    options=options or ["approve", "reject"],
                )
            )
        if ap.status != ApprovalStatus.PENDING:
            return ap.status
        if not requires_human:
            ap = self.store.record_approval_response(
                ap.approval_id, ApprovalStatus.APPROVED, "auto-approved: autonomous mode policy", "policy:autonomous"
            )
            self.event("approval", f"{kind.value} v{version} auto-approved by autonomous policy")
            return ap.status
        if self.approver is not None:
            decision = self.approver.decide(ap)
            if decision is not None:
                approved, response, responder = decision
                ap = self.store.record_approval_response(
                    ap.approval_id,
                    ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED,
                    response,
                    responder,
                )
                return ap.status
        self.status(
            wait_status,
            f"waiting for human decision {ap.approval_id} ({kind.value})",
            pending_approval_id=ap.approval_id,
        )
        return None

    async def invoke(
        self, role: Role, purpose: str, prompt: str, cwd: Path, *, attempts: int | None = None, **kw
    ) -> AgentResult:
        """Invoke an agent, retrying invalid/failed outputs a bounded number of times."""
        attempts = attempts or self.config.agents.max_attempts_per_assignment
        last: AgentResult | None = None
        for i in range(attempts):
            self.on_event(
                "agent",
                f"{role.value} → {purpose}"
                + (f" [{kw.get('assignment_id')}]" if kw.get("assignment_id") else "")
                + (f" (retry {i})" if i else ""),
            )
            last = await self.runner.invoke(role, purpose, prompt, cwd, **kw)
            if last.ok:
                return last
            self.event(
                "agent_failed", f"{role.value}/{purpose} attempt {i + 1}: {last.status}: {(last.error or '')[:300]}"
            )
            prompt = (
                prompt
                + f"\n\nYour previous attempt failed: {last.status}: {(last.error or '')[:800]}. Return valid structured output."
            )
        assert last is not None
        return last

    # ------------------------------------------------------------------ main loop

    async def advance(self) -> RunRecord:
        handlers = {
            RunStatus.INTAKE: self._intake,
            RunStatus.AWAITING_CLARIFICATION: self._intake,
            RunStatus.AWAITING_REQUIREMENTS_APPROVAL: self._requirements_approval,
            RunStatus.PLANNING: self._planning,
            RunStatus.AWAITING_PLAN_APPROVAL: self._plan_approval,
            RunStatus.TEST_PLANNING: self._test_planning,
            RunStatus.IMPLEMENTING: self._implementing,
            RunStatus.AWAITING_CHANGE_APPROVAL: self._implementing,
            RunStatus.INTEGRATING: self._integrating,
            RunStatus.VERIFYING: self._verifying,
            RunStatus.REVIEWING: self._reviewing,
            RunStatus.CORRECTING: self._correcting,
            RunStatus.ESCALATED: self._escalated,
        }
        with self.store.run_lock(self.run_id):
            self._reconcile_on_start()
            for _ in range(500):  # hard stop against runaway loops; stages have their own bounds
                run = self.run
                handler = handlers.get(run.status)
                if handler is None:
                    return run
                try:
                    keep_going = await handler()
                except LimitReachedError as exc:
                    keep_going = self.escalate(str(exc))
                except IsolationUnavailableError as exc:
                    keep_going = self.escalate(f"required execution isolation is unavailable: {exc}")
                if not keep_going:
                    return self.run
            return self.run

    def _reconcile_on_start(self) -> None:
        """Reconcile persisted state with reality after an interruption."""
        for att in self.store.list_attempts(self.run_id):
            if att.status == "started":
                att.status = "interrupted"
                att.error = "process ended before the attempt finished; outcome unknown, not trusted"
                self.store.finish_attempt(att)
                self.event("reconcile", f"attempt {att.attempt_id} ({att.role.value}/{att.purpose}) marked interrupted")
        for a in self.store.list_assignments(self.run_id):
            if a.status == AssignmentStatus.IN_PROGRESS:
                self._reconcile_assignment(a)
        run = self.run
        if run.integration_branch and run.integrated_commit:
            head = self.repo.try_resolve(run.integration_branch)
            if head and head != run.integrated_commit and run.status in (RunStatus.VERIFYING, RunStatus.REVIEWING):
                self.event("reconcile", "integration branch moved since it was recorded; re-integrating")
                self.status(RunStatus.INTEGRATING, "re-integrating after reconciliation")

    def _reconcile_assignment(self, a: Assignment) -> None:
        if a.worktree and a.start_commit and Path(a.worktree).exists():
            wt = GitRepo(a.worktree)
            head = wt.head()
            if head != a.start_commit and wt.is_ancestor(a.start_commit, head):
                msg = wt.commit_message(head)
                if f"Assignment: {a.assignment_id}" in msg and f"Run: {self.run_id}" in msg:
                    files = wt.changed_files_between(a.start_commit, head)
                    self.store.update_assignment(
                        self.run_id,
                        a.assignment_id,
                        status=AssignmentStatus.COMPLETED,
                        result_commit=head,
                        modified_files=files,
                    )
                    self.event(
                        "reconcile", f"{a.assignment_id}: adopted commit {head[:12]} created before interruption"
                    )
                    return
        self.store.update_assignment(
            self.run_id,
            a.assignment_id,
            status=AssignmentStatus.PENDING,
            error="interrupted; previous worktree preserved, will restart in a new worktree",
        )
        self.event("reconcile", f"{a.assignment_id} was interrupted; it will restart in a fresh worktree")

    # ------------------------------------------------------------------ intake & requirements

    async def _intake(self) -> bool:
        run = self.run
        if run.status == RunStatus.AWAITING_CLARIFICATION:
            ap = self.store.get_approval(run.pending_approval_id) if run.pending_approval_id else None
            if ap is None or ap.status == ApprovalStatus.PENDING:
                if ap is not None and self.approver is not None:
                    st = self.checkpoint(
                        ap.kind,
                        ap.summary,
                        ap.proposal,
                        ap.subject_version,
                        requires_human=True,
                        wait_status=RunStatus.AWAITING_CLARIFICATION,
                    )
                    if st is None:
                        return False
                    ap = self.store.get_approval(ap.approval_id)
                else:
                    return False
            if ap.status == ApprovalStatus.REJECTED:
                self.status(RunStatus.CANCELLED, f"human declined to clarify: {ap.response}")
                return False
            self.store.update_run(
                self.run_id,
                feedback=[*run.feedback, f"Human answers to clarification questions: {ap.response}"],
                pending_approval_id=None,
            )
            self.status(RunStatus.INTAKE, "clarification answered; re-analysing ticket")
            return True

        run = self.run
        if run.clarification_rounds >= MAX_CLARIFICATION_ROUNDS:
            return self.escalate("too many clarification rounds")
        feedback = "\n".join(f"- {f}" for f in run.feedback) or "(none)"
        prompt = f"""Analyse this engineering ticket for the repository.

{self.ticket_block()}

Human feedback and answers so far (trusted, from the human operator):
{feedback}

Repository documentation:
{self.context_docs([".ai-team/business_rules.md", "AGENTS.md", ".ai-team/architecture.md"])}

Return the TicketAnalysis structured output. Use acceptance criteria IDs AC-01, AC-02, ...
Mark a clarification question as blocking only if a product decision is genuinely required."""
        result = await self.invoke(
            Role.ORGANIZER, "analyze_ticket", prompt, self.base_worktree(), context={"ticket": run.ticket.model_dump()}
        )
        if not result.ok:
            return self.escalate(f"organizer could not analyse the ticket: {result.error}")
        analysis: TicketAnalysis = result.output  # type: ignore[assignment]
        version = self.store.latest_version(self.run_id, "requirements") + 1
        ids = [ac.id for ac in analysis.proposed_acceptance_criteria]
        if len(set(ids)) != len(ids) or not ids:
            return self.escalate("organizer produced missing or duplicate acceptance criteria IDs")
        doc = {
            "version": version,
            "understanding": analysis.understanding,
            "acceptance_criteria": [ac.model_dump() for ac in analysis.proposed_acceptance_criteria],
            "assumptions": analysis.assumptions,
            "missing_requirements": analysis.missing_requirements,
            "clarification_questions": [q.model_dump() for q in analysis.clarification_questions],
            "sensitive_areas": analysis.sensitive_areas,
            "human_feedback": run.feedback,
        }
        self.store.put_document(self.run_id, "requirements", version, doc)
        self.store.write_artifact(self.run_id, "requirements.json", doc)
        self.store.update_run(
            self.run_id, requirements_version=version, clarification_rounds=run.clarification_rounds + 1
        )
        self.event("requirements", f"requirements v{version}: {len(ids)} acceptance criteria")

        if analysis.recommended_next_action == "reject":
            return self.escalate("organizer recommends rejecting the ticket: " + analysis.understanding[:300])
        blocking = [q for q in analysis.clarification_questions if q.blocking]
        if (
            blocking
            or analysis.requires_business_decision
            or analysis.recommended_next_action == "request_clarification"
        ):
            questions = "\n".join(f"{q.id}: {q.question}" for q in (blocking or analysis.clarification_questions))
            st = self.checkpoint(
                ApprovalKind.CLARIFICATION,
                "Product questions need answers:\n" + (questions or "business decision required"),
                {"questions": [q.model_dump() for q in analysis.clarification_questions]},
                version,
                requires_human=True,
                wait_status=RunStatus.AWAITING_CLARIFICATION,
                options=["answer", "reject"],
            )
            if st is None:
                return False
            ap = [a for a in self.store.list_approvals(self.run_id) if a.kind == ApprovalKind.CLARIFICATION][-1]
            self.store.update_run(self.run_id, pending_approval_id=ap.approval_id)
            self.status(RunStatus.AWAITING_CLARIFICATION, "clarification answered")
            return True
        self.status(RunStatus.AWAITING_REQUIREMENTS_APPROVAL, f"requirements v{version} ready for approval")
        return True

    async def _requirements_approval(self) -> bool:
        run = self.run
        req = self.requirements()
        summary = "Approve requirements v{}:\n{}".format(
            run.requirements_version, "\n".join(f"{a['id']}: {a['description']}" for a in req["acceptance_criteria"])
        )
        nonblocking_q = [q for q in req.get("clarification_questions", []) if not q.get("blocking")]
        requires_human = run.mode == "interactive"
        st = self.checkpoint(
            ApprovalKind.REQUIREMENTS,
            summary,
            {"requirements": req},
            run.requirements_version,
            requires_human=requires_human,
            wait_status=RunStatus.AWAITING_REQUIREMENTS_APPROVAL,
        )
        if st is None:
            return False
        if st == ApprovalStatus.REJECTED:
            ap = [a for a in self.store.list_approvals(self.run_id) if a.kind == ApprovalKind.REQUIREMENTS][-1]
            self.store.update_run(
                self.run_id,
                feedback=[*run.feedback, f"Requirements v{run.requirements_version} rejected: {ap.response}"],
            )
            self.status(RunStatus.INTAKE, "requirements rejected; revising with human feedback")
            return True
        reasons = security_review_reasons(self.config, ticket=run.ticket, sensitive_areas=req.get("sensitive_areas"))
        if nonblocking_q:
            self.event("note", f"{len(nonblocking_q)} non-blocking question(s) recorded as assumptions")
        self.status(
            RunStatus.PLANNING,
            f"requirements v{run.requirements_version} approved",
            requirements_approved_version=run.requirements_version,
            pending_approval_id=None,
            security_required=bool(reasons),
            security_reasons=reasons,
        )
        return True

    # ------------------------------------------------------------------ planning

    async def _planning(self) -> bool:
        run = self.run
        if run.plan_revisions >= MAX_PLAN_REVISIONS:
            return self.escalate("technical plan could not be established within the revision limit")
        req = self.requirements(run.requirements_approved_version)
        prev = self.plan() if run.plan_version else None
        cfg = self.config
        feedback = "\n".join(f"- {f}" for f in run.feedback[-5:]) or "(none)"
        prompt = f"""Create the technical implementation plan for the approved requirements.

Approved requirements (version {run.requirements_approved_version}, trusted):
{json.dumps(req.get("acceptance_criteria"), indent=2)}
Assumptions: {json.dumps(req.get("assumptions", []))}

{self.ticket_block()}

Repository documentation:
{self.context_docs()}

Configured modification scopes (assignments outside these need human approval):
frontend: {cfg.scopes.frontend}
backend: {cfg.scopes.backend}
shared: {cfg.scopes.shared}
Independent QA test paths (only qa_reviewer may write): {cfg.tests.qa_test_paths}
Independent security test paths (only security_engineer may write): {cfg.tests.security_test_paths}
Policies: new dependencies = {cfg.permissions.new_dependencies}; database changes = {cfg.permissions.database_changes}.

{"Previous plan (revise it): " + json.dumps(prev, indent=2)[:8000] if prev else ""}
Human/reviewer feedback: {feedback}

Investigate the repository first and prefer reusing existing components, services and functions.
Assignment roles must be frontend_engineer, backend_engineer, qa_reviewer or security_engineer.
Do NOT create assignments for writing the independent QA tests; the application schedules those."""
        result = await self.invoke(
            Role.ARCHITECT,
            "plan",
            prompt,
            self.base_worktree(),
            context={"acceptance_criteria": req.get("acceptance_criteria", []), "scopes": cfg.scopes.model_dump()},
        )
        if not result.ok:
            return self.escalate(f"architect could not produce a plan: {result.error}")
        plan: TechnicalPlan = result.output  # type: ignore[assignment]
        known = {a["id"] for a in req.get("acceptance_criteria", [])}
        validation = validate_assignment_graph(plan.assignments, cfg, known_criteria=known)
        policy_errors = []
        if plan.new_dependencies and cfg.permissions.new_dependencies == "forbidden":
            policy_errors.append("plan adds dependencies but dependency changes are forbidden")
        if plan.database_changes and cfg.permissions.database_changes == "forbidden":
            policy_errors.append("plan changes the database but database changes are forbidden")
        errors = validation.errors + policy_errors
        if errors:
            self.store.update_run(
                self.run_id,
                plan_revisions=run.plan_revisions + 1,
                feedback=[*run.feedback, "Plan rejected by validation: " + "; ".join(errors)],
            )
            self.event("plan_invalid", "; ".join(errors))
            return True  # stays in PLANNING; loop re-invokes architect
        version = run.plan_version + 1
        doc = plan.model_dump() | {
            "version": version,
            "requirements_version": run.requirements_approved_version,
            "scope_exceptions": validation.scope_exceptions,
            "order": validation.order,
        }
        reasons = list(run.security_reasons)
        more = security_review_reasons(
            cfg,
            plan_recommended=plan.security_review_recommended,
            changed_files=[p for a in plan.assignments for p in a.allowed_paths],
        )
        reasons += [r for r in more if r not in reasons]
        sec_review = None
        if reasons:
            sp = f"""Review this technical plan for security implications before implementation.

Requirements: {json.dumps(req.get("acceptance_criteria"))}
{self.ticket_block()}
Plan: {json.dumps(plan.model_dump(), indent=2)[:12000]}
Security guidelines:
{self.context_docs([".ai-team/security_guidelines.md"])}"""
            sr = await self.invoke(Role.SECURITY_ENGINEER, "security_plan_review", sp, self.base_worktree())
            if not sr.ok:
                return self.escalate(f"security engineer could not review the plan: {sr.error}")
            sec_review = sr.output.model_dump()  # type: ignore[union-attr]
            doc["security_plan_review"] = sec_review
        self.store.put_document(self.run_id, "plan", version, doc)
        self.store.write_artifact(self.run_id, "technical_plan.json", doc)
        self.event(
            "plan",
            f"technical plan v{version}: {len(plan.assignments)} assignment(s)"
            + (f", {len(validation.scope_exceptions)} scope exception(s)" if validation.scope_exceptions else ""),
        )
        self.status(
            RunStatus.AWAITING_PLAN_APPROVAL,
            f"plan v{version} ready for approval",
            plan_version=version,
            security_required=bool(reasons),
            security_reasons=reasons,
        )
        return True

    async def _plan_approval(self) -> bool:
        run = self.run
        plan = self.plan()
        cfg = self.config
        sensitive = []
        if plan.get("scope_exceptions"):
            sensitive.append("scope exceptions: " + "; ".join(plan["scope_exceptions"]))
        if plan.get("new_dependencies") and cfg.permissions.new_dependencies == "approval_required":
            sensitive.append("new dependencies: " + ", ".join(plan["new_dependencies"]))
        if plan.get("database_changes") and cfg.permissions.database_changes == "approval_required":
            sensitive.append("database changes: " + ", ".join(plan["database_changes"]))
        sec = plan.get("security_plan_review") or {}
        if sec.get("blocking_concerns"):
            sensitive.append("security concerns: " + "; ".join(sec["blocking_concerns"]))
        requires_human = run.mode == "interactive" or bool(sensitive)
        lines = [f"Approve technical plan v{run.plan_version}: {plan.get('approach', '')[:400]}"]
        for a in plan.get("assignments", []):
            lines.append(
                f"  {a['assignment_id']} [{a['role']}] {a['title']} deps={a.get('dependencies', [])} scope={a['allowed_paths']}"
            )
        lines += [f"  ! {s}" for s in sensitive]
        st = self.checkpoint(
            ApprovalKind.PLAN,
            "\n".join(lines),
            {"plan_version": run.plan_version, "sensitive": sensitive},
            run.plan_version,
            requires_human=requires_human,
            wait_status=RunStatus.AWAITING_PLAN_APPROVAL,
        )
        if st is None:
            return False
        if st == ApprovalStatus.REJECTED:
            ap = [a for a in self.store.list_approvals(self.run_id) if a.kind == ApprovalKind.PLAN][-1]
            self.store.update_run(
                self.run_id,
                plan_revisions=run.plan_revisions + 1,
                feedback=[*run.feedback, f"Plan v{run.plan_version} rejected: {ap.response}"],
            )
            self.status(RunStatus.PLANNING, "plan rejected; revising")
            return True
        pre = set(run.preapproved)
        if plan.get("new_dependencies"):
            pre.add("dependencies")
        if plan.get("database_changes"):
            pre.add("database")
        self._materialise_assignments(plan)
        self.status(
            RunStatus.TEST_PLANNING,
            f"plan v{run.plan_version} approved",
            plan_approved_version=run.plan_version,
            preapproved=sorted(pre),
            scope_exceptions_approved=plan.get("scope_exceptions", []),
            pending_approval_id=None,
        )
        return True

    def _materialise_assignments(self, plan: dict) -> None:
        run = self.run
        existing = {a.assignment_id: a for a in self.store.list_assignments(self.run_id)}
        planned = [PlannedAssignment.model_validate(a) for a in plan["assignments"]]
        planned_ids = {p.assignment_id for p in planned}
        # Work that is not part of the newly approved plan is retired: it is never integrated.
        # Corrections and conflict resolutions were built on the previous integration (which may
        # contain retired work), so they are retired as well; reviews re-raise anything still open.
        superseded = []
        for old in existing.values():
            if old.status == AssignmentStatus.SUPERSEDED:
                continue
            retire = (
                old.kind == AssignmentKind.IMPLEMENTATION and old.assignment_id not in planned_ids
            ) or old.kind in (
                AssignmentKind.CORRECTION,
                AssignmentKind.CONFLICT_RESOLUTION,
            )
            if retire:
                self.store.update_assignment(
                    self.run_id,
                    old.assignment_id,
                    status=AssignmentStatus.SUPERSEDED,
                    error=f"superseded by approved plan v{run.plan_version}",
                )
                superseded.append(old.assignment_id)
        affected = []
        kept: set[str] = set()
        for p in _planned_in_dependency_order(planned):
            old = existing.get(p.assignment_id)
            unchanged = (
                old is not None
                and old.status == AssignmentStatus.COMPLETED
                and (old.role.value, old.title, old.description, old.dependencies, old.allowed_paths)
                == (p.role, p.title, p.description, p.dependencies, p.allowed_paths)
                # its commit contains its dependencies' work, so they must be unchanged too
                and all(d in kept for d in p.dependencies)
            )
            if unchanged:
                self.store.update_assignment(self.run_id, p.assignment_id, plan_version=run.plan_version)
                kept.add(p.assignment_id)
                continue
            affected.append(p.assignment_id)
            self.store.put_assignment(
                Assignment(
                    run_id=self.run_id,
                    assignment_id=p.assignment_id,
                    role=Role(p.role),
                    title=p.title,
                    description=p.description,
                    dependencies=p.dependencies,
                    acceptance_criteria=p.acceptance_criteria,
                    plan_version=run.plan_version,
                    allowed_paths=p.allowed_paths,
                    required_outputs=p.required_outputs,
                )
            )
        if "QA-TESTS" not in existing:
            self.store.put_assignment(
                Assignment(
                    run_id=self.run_id,
                    assignment_id="QA-TESTS",
                    role=Role.QA_REVIEWER,
                    kind=AssignmentKind.QA_TESTS,
                    title="Write independent acceptance tests",
                    description="Implement the approved test plan as automated tests.",
                    plan_version=run.plan_version,
                    allowed_paths=list(self.config.tests.qa_test_paths),
                    acceptance_criteria=[
                        a["id"]
                        for a in self.requirements(run.requirements_approved_version).get("acceptance_criteria", [])
                    ],
                )
            )
        tests = self.config.tests
        wants_security_tests = run.security_required and "SEC-TESTS" not in existing and tests.security_test_paths
        if wants_security_tests and not tests.independent_security_test_command:
            # Tests nothing would execute are not evidence; say so instead of writing them.
            self.event(
                "coverage_gap",
                "independent security tests are not written: tests.independent_security_test_command is not "
                "configured, so nothing could execute them (the security review still runs)",
            )
        if (
            run.security_required
            and "SEC-TESTS" not in existing
            and tests.security_test_paths
            and tests.independent_security_test_command
        ):
            self.store.put_assignment(
                Assignment(
                    run_id=self.run_id,
                    assignment_id="SEC-TESTS",
                    role=Role.SECURITY_ENGINEER,
                    kind=AssignmentKind.SECURITY_TESTS,
                    title="Write independent security tests",
                    description="Create security tests for the identified risks.",
                    plan_version=run.plan_version,
                    allowed_paths=list(self.config.tests.security_test_paths),
                )
            )
        if existing and (affected or superseded):
            self.event(
                "plan_revision",
                f"plan v{run.plan_version} affects assignments: {', '.join(affected) or 'none'}; "
                f"superseded (never integrated): {', '.join(superseded) or 'none'}; "
                "unchanged completed assignments are preserved; integration is rebuilt from the base commit "
                "and all verification will be re-run",
            )

    async def _test_planning(self) -> bool:
        run = self.run
        req = self.requirements(run.requirements_approved_version)
        plan = self.plan(run.plan_approved_version)
        prompt = f"""Establish the independent test plan from the APPROVED REQUIREMENTS (not from any
implementation). You have not seen and must not rely on engineers' explanations.

Approved acceptance criteria: {json.dumps(req.get("acceptance_criteria"), indent=2)}
Assumptions: {json.dumps(req.get("assumptions", []))}
{self.ticket_block()}
API contracts: {json.dumps(plan.get("api_contracts", []), indent=2)}
Shared interfaces: {json.dumps(plan.get("shared_interfaces", []))}
Testing considerations: {json.dumps(plan.get("testing_considerations", []))}
Independent QA tests must be written under: {self.config.tests.qa_test_paths}
Repository testing documentation:
{self.context_docs([".ai-team/testing_guidelines.md", ".ai-team/testing_strategy.md", ".ai-team/test_environment.md", ".ai-team/business_rules.md"])}

Map every acceptance criterion to at least one test case. For a bug fix, describe how to reproduce the bug."""
        result = await self.invoke(
            Role.QA_REVIEWER,
            "test_plan",
            prompt,
            self.base_worktree(),
            context={"acceptance_criteria": req.get("acceptance_criteria", [])},
        )
        if not result.ok:
            return self.escalate(f"QA could not produce a test plan: {result.error}")
        tp: TestPlan = result.output  # type: ignore[assignment]
        known = {a["id"] for a in req.get("acceptance_criteria", [])}
        uncovered = sorted(known - {ac for tc in tp.test_cases for ac in tc.acceptance_criteria})
        for tc in tp.test_cases:
            self.store.put_test_case(
                self.run_id, run.plan_approved_version or 0, tc.model_dump() | {"status": "planned"}
            )
        doc = tp.model_dump() | {"uncovered_criteria": uncovered}
        self.store.put_document(self.run_id, "test_plan", run.plan_approved_version or 0, doc)
        self.store.write_artifact(self.run_id, "test_plan.json", doc)
        self.store.update_assignment(
            self.run_id,
            "QA-TESTS",
            description=(
                "Implement these independent test cases as automated tests:\n"
                + json.dumps([tc.model_dump() for tc in tp.test_cases], indent=2)
                + (f"\nBug reproduction: {tp.bug_reproduction}" if tp.bug_reproduction else "")
            ),
        )
        if uncovered:
            self.event("coverage_gap", f"acceptance criteria without test cases: {', '.join(uncovered)}")
        self.status(RunStatus.IMPLEMENTING, f"test plan with {len(tp.test_cases)} case(s); starting implementation")
        return True

    # ------------------------------------------------------------------ implementation

    def _start_commit(self, a: Assignment, by_id: dict[str, Assignment], path: Path, branch: str) -> str:
        """Create the assignment worktree at a recorded revision containing its dependencies."""
        run = self.run
        if a.kind in (AssignmentKind.CORRECTION, AssignmentKind.CONFLICT_RESOLUTION) and a.start_commit:
            self.repo.add_worktree(path, branch, a.start_commit)
            return a.start_commit
        dep_commits = []
        for d in a.dependencies:
            dep = by_id[d]
            dep_commits.append(dep.result_commit or dep.start_commit or run.base_commit)
        if not dep_commits:
            self.repo.add_worktree(path, branch, run.base_commit)
            return run.base_commit
        self.repo.add_worktree(path, branch, dep_commits[0])
        wt = GitRepo(path)
        for c in dep_commits[1:]:
            if wt.is_ancestor(c, "HEAD"):
                continue
            ok, conflicts = wt.merge(c, f"ai-team: combine dependencies for {a.assignment_id}\n\nRun: {self.run_id}")
            if not ok:
                wt.abort_merge()
                raise GitError(["merge"], 1, f"dependencies of {a.assignment_id} conflict: {conflicts}")
        return wt.head()

    def _command_runner(self, assignment_id: str, workdir: Path):
        counter = {"n": 0}

        async def run_command(command: str) -> str:
            counter["n"] += 1
            out = self.run_dir / "verification_results" / f"agent-{assignment_id}-{counter['n']:03d}.log"
            try:
                env = self.environment()
                res = await env.run(
                    command, workdir, output_path=out, timeout=self.config.execution.command_timeout_seconds
                )
            except IsolationUnavailableError as exc:
                text = f"NOT EXECUTED: isolation unavailable ({exc}). Commands are never run outside the sandbox."
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(f"$ {command}\n{text}\n", encoding="utf-8")
                self.event("isolation_unavailable", f"{assignment_id}: command not executed: {exc}")
                return text
            return f"exit_code: {res.exit_code} ({res.status})\n--- output (tail) ---\n{res.output_tail}"

        return run_command

    async def _prepare_workspace(
        self, a: Assignment, path: Path, start: str, name: str
    ) -> tuple[str, dict[str, str | None]]:
        """Run execution.setup_commands in an agent worktree so the agent can run tests.

        Runs in the configured execution environment (network allowed, as for verification).
        Returns a prompt note and a snapshot of what setup changed (excluded from the agent's
        change set while untouched, never committed).
        """
        ex = self.config.execution
        if not ex.setup_commands or not ex.agent_commands_allowed() or a.kind == AssignmentKind.CONFLICT_RESOLUTION:
            return "", {}
        env = self.environment()  # IsolationUnavailableError -> escalation, never host fallback
        lines = []
        for i, setup in enumerate(ex.setup_commands, 1):
            res = await env.run(
                setup,
                path,
                output_path=self.run_dir / "verification_results" / f"setup-{name}-{i}.log",
                timeout=ex.command_timeout_seconds,
                network=True,
            )
            lines.append(f"- `{setup}` → exit {res.exit_code}")
            self.event("setup", f"{a.assignment_id}: setup command {i} exit={res.exit_code}")
        note = (
            "\n\nThe application prepared your workspace with the repository's setup commands before you started "
            "(dependencies are installed in the workspace; commands you run have no network):\n" + "\n".join(lines)
        )
        baseline = snapshot_changes(path, start)
        self.store.write_artifact(self.run_id, f"setup_baselines/{name}.json", baseline)
        return note, baseline

    def _next_worktree(self, a: Assignment, last_attempt: int) -> tuple[int, str, Path, str]:
        """Choose the next unused ``<id>-a<n>`` worktree path and branch.

        A path or branch that exists without a recorded attempt is an orphan from an interrupted
        process: it is preserved for inspection and skipped.
        """
        n = last_attempt
        while True:
            n += 1
            name = f"{a.assignment_id.lower()}-a{n}"
            path = self.ws / name
            branch = f"ai/{self.run_id}/{name}"
            if path.exists() or self.repo.try_resolve(branch) is not None:
                self.event("reconcile", f"{a.assignment_id}: {name} already exists (orphaned); preserved and skipped")
                continue
            return n, name, path, branch

    def _independent_test_changes(self, a: Assignment, files: list[str]) -> list[str]:
        """Independent test files a correction changes after the tests were written."""
        if a.kind != AssignmentKind.CORRECTION:
            return []
        tests = self.config.tests
        written = {
            x.kind
            for x in self.store.list_assignments(self.run_id)
            if x.kind in (AssignmentKind.QA_TESTS, AssignmentKind.SECURITY_TESTS)
            and x.status == AssignmentStatus.COMPLETED
        }
        paths: list[str] = []
        if AssignmentKind.QA_TESTS in written:
            paths += tests.qa_test_paths
        if AssignmentKind.SECURITY_TESTS in written:
            paths += tests.security_test_paths
        return sorted(f for f in files if matches_any(f, paths))

    def _request_test_change_approval(
        self, a: Assignment, files: list[str], path: Path, report: WorkReport
    ) -> Approval:
        run = self.run
        findings = [f for f in self.store.list_findings(self.run_id) if f.finding_id in a.finding_ids]
        failing = [
            f"{c.check_id}: {c.status.value} ({c.detail})"
            for c in self.store.list_checks(self.run_id, run.integrated_commit, phase="verification")
            if c.status != CheckStatus.PASSED
        ]
        tracked = set(git(path, "ls-files", "--", *files).split("\n"))
        diff = git(path, "diff", "--no-color", "HEAD", "--", *files)
        for f in files:
            if f not in tracked and (path / f).is_file():
                diff += f"\n--- new file {f}\n" + (path / f).read_text(errors="replace")[:5000]
        diff = diff[:20_000]
        return self.store.create_approval(
            Approval(
                approval_id=self.store.new_approval_id(self.run_id, "test_change"),
                run_id=self.run_id,
                kind=ApprovalKind.TEST_CHANGE,
                subject_version=a.plan_version,
                summary=(
                    f"{a.assignment_id} ({a.role.value}) changes independent tests AFTER the implementation exists: "
                    f"{', '.join(files)}. Approve only if the test itself was wrong, not to make the implementation pass."
                    f"\nReason given: {a.description[:500]}\nFailing checks: {'; '.join(failing) or 'none'}"
                ),
                proposal={
                    "assignment_id": a.assignment_id,
                    "files": files,
                    "worktree": str(path),
                    "findings": [f.model_dump(include={"finding_id", "description", "evidence"}) for f in findings],
                    "failing_checks": failing,
                    "diff": diff,
                    "agent_summary": report.summary[:1000],
                },
                requires_human=True,
            )
        )

    def _work_prompt(self, a: Assignment, violations: list[str]) -> str:
        run = self.run
        req = self.requirements(run.requirements_approved_version)
        plan = self.plan(run.plan_approved_version)
        parts = [
            f"""Assignment {a.assignment_id} ({a.kind.value}) for role {a.role.value}.
Title: {a.title}
Description:
{a.description}

Acceptance criteria references: {a.acceptance_criteria}
Approved acceptance criteria: {json.dumps(req.get("acceptance_criteria"), indent=2)}
Approved plan version: {a.plan_version}
API contracts (follow exactly): {json.dumps(plan.get("api_contracts", []), indent=2)}
Shared interfaces: {json.dumps(plan.get("shared_interfaces", []))}
Reuse: {json.dumps(plan.get("reuse", []))}
You may ONLY modify files matching: {a.allowed_paths}
Required outputs: {a.required_outputs or "(see description)"}
"""
        ]
        if a.role in ENGINEER_ROLES:
            guide = (
                ".ai-team/frontend_guidelines.md"
                if a.role == Role.FRONTEND_ENGINEER
                else ".ai-team/backend_guidelines.md"
            )
            parts.append(self.context_docs([guide, ".ai-team/architecture.md", ".ai-team/testing_guidelines.md"]))
            parts.append(
                f"Independent QA/security tests ({self.config.tests.qa_test_paths + self.config.tests.security_test_paths}) "
                "and test runner configuration are owned by reviewers; you cannot change them."
            )
        else:
            parts.append(
                self.context_docs(
                    [
                        ".ai-team/testing_guidelines.md",
                        ".ai-team/test_environment.md",
                        ".ai-team/security_guidelines.md",
                    ]
                )
            )
            parts.append("Write tests from the approved requirements. Do not modify application code.")
        if a.finding_ids:
            fs = [f for f in self.store.list_findings(self.run_id) if f.finding_id in a.finding_ids]
            parts.append(
                "Findings to correct:\n"
                + json.dumps(
                    [
                        f.model_dump(
                            include={
                                "finding_id",
                                "severity",
                                "category",
                                "file",
                                "description",
                                "expected_behavior",
                                "evidence",
                                "recommended_action",
                            }
                        )
                        for f in fs
                    ],
                    indent=2,
                )
            )
        if violations:
            parts.append(
                "Your previous attempt was REJECTED by the application because of these unauthorized changes:\n"
                + "\n".join(f"- {v}" for v in violations)
                + "\nStay within your allowed scope."
            )
        if self.config.execution.agent_commands_allowed():
            parts.append(
                "Use the run_command tool to run tests inside the sandbox. Write tests for your change and run them. "
                "Inside run_command your workspace is mounted at /workspace; file tools (Read, Glob, Grep, Edit, "
                "Write) use paths relative to your current directory, never /workspace."
            )
        return "\n\n".join(parts)

    async def _execute_assignment(self, a: Assignment) -> None:
        cfg = self.config
        violations: list[str] = []
        attempt_no = a.attempts
        for _ in range(cfg.agents.max_attempts_per_assignment):
            by_id = {x.assignment_id: x for x in self.store.list_assignments(self.run_id)}
            attempt_no, name, path, branch = self._next_worktree(a, attempt_no)
            # Persist the attempt number before creating anything, so a crash during
            # `git worktree add` can never make a resumed run reuse the same path.
            a = self.store.update_assignment(self.run_id, a.assignment_id, attempts=attempt_no)
            try:
                start = self._start_commit(a, by_id, path, branch)
            except GitError as exc:
                self.store.update_assignment(
                    self.run_id, a.assignment_id, status=AssignmentStatus.FAILED, error=str(exc), attempts=attempt_no
                )
                self.event("assignment_failed", f"{a.assignment_id}: {exc}")
                return
            wt = GitRepo(path)
            if a.kind == AssignmentKind.CONFLICT_RESOLUTION and a.report and a.report.get("merge_commit"):
                wt.merge(a.report["merge_commit"], "conflict", no_commit=True)
            gitdir = wt.gitdir_pointer()
            self.store.put_workspace(self.run_id, name, str(path), branch, start, "active")
            a = self.store.update_assignment(
                self.run_id, a.assignment_id, attempts=attempt_no, start_commit=start, branch=branch, worktree=str(path)
            )
            setup_note, setup_baseline = await self._prepare_workspace(a, path, start, name)
            result = await self.runner.invoke(
                a.role,
                "work",
                self._work_prompt(a, violations) + setup_note,
                path,
                assignment_id=a.assignment_id,
                allowed_paths=a.allowed_paths,
                command_runner=self._command_runner(a.assignment_id, path),
                context={"assignment": a.model_dump()},
            )
            self.on_event("agent", f"{a.role.value} finished {a.assignment_id}: {result.status}")
            if not result.ok:
                self.event(
                    "attempt_failed",
                    f"{a.assignment_id} attempt {attempt_no}: {result.status} {(result.error or '')[:200]}",
                )
                violations = []
                continue
            report: WorkReport = result.output  # type: ignore[assignment]
            if a.kind == AssignmentKind.CONFLICT_RESOLUTION:
                ok = self._finish_conflict_resolution(a, wt, report, expected_gitdir=gitdir)
                if ok:
                    return
                continue
            # Plan-level pre-approval (dependencies/database) covers only the assignments of the
            # approved plan; corrections and conflict resolutions need their own approval.
            preapproved = frozenset(self.run.preapproved) if a.kind == AssignmentKind.IMPLEMENTATION else frozenset()
            check = validate_worktree_changes(
                path,
                start,
                a.role,
                a.allowed_paths,
                cfg,
                expected_gitdir=gitdir,
                preapproved=preapproved,
                setup_baseline=setup_baseline,
            )
            if not check.ok:
                violations = check.violation_messages()
                self.event(
                    "unauthorized_changes",
                    f"{a.assignment_id} attempt {attempt_no} rejected: {'; '.join(violations[:5])}",
                )
                self.store.put_workspace(self.run_id, name, str(path), branch, start, "rejected")
                continue
            changed_tests = self._independent_test_changes(a, [c.path for c in check.accepted])
            if changed_tests:
                ap = self._request_test_change_approval(a, changed_tests, path, report)
                self.store.update_assignment(
                    self.run_id,
                    a.assignment_id,
                    status=AssignmentStatus.BLOCKED,
                    approval_id=ap.approval_id,
                    report=report.model_dump(),
                    blockers=[f"awaiting human decision {ap.approval_id} on independent test changes"],
                )
                self.event(
                    "test_change",
                    f"{a.assignment_id} changes independent tests after implementation ({', '.join(changed_tests)}); "
                    f"human decision {ap.approval_id} required",
                )
                return
            if check.needs_approval:
                files = [c.path for c, _ in check.needs_approval]
                ap = self.store.create_approval(
                    Approval(
                        approval_id=self.store.new_approval_id(self.run_id, "sensitive"),
                        run_id=self.run_id,
                        kind=ApprovalKind.SENSITIVE_CHANGE,
                        subject_version=a.plan_version,
                        summary=f"{a.assignment_id} wants to change sensitive files: "
                        + ", ".join(
                            f"{c.path} ({d.reason}{'; TEST RUNNER CONFIGURATION' if d.category == 'test_config' else ''})"
                            for c, d in check.needs_approval
                        ),
                        proposal={
                            "assignment_id": a.assignment_id,
                            "files": files,
                            "worktree": str(path),
                            "categories": sorted({d.category for _, d in check.needs_approval}),
                        },
                    )
                )
                self.store.update_assignment(
                    self.run_id,
                    a.assignment_id,
                    status=AssignmentStatus.BLOCKED,
                    approval_id=ap.approval_id,
                    report=report.model_dump(),
                    blockers=[f"awaiting approval {ap.approval_id}"],
                )
                return
            self._commit_assignment(a, wt, start, [c.path for c in check.accepted], report)
            if a.kind == AssignmentKind.QA_TESTS:
                await self._pre_implementation_tests(a)
            return
        self.store.update_assignment(
            self.run_id,
            a.assignment_id,
            status=AssignmentStatus.FAILED,
            error="attempt limit reached" + (f"; last violations: {violations[:3]}" if violations else ""),
        )
        self.event(
            "assignment_failed", f"{a.assignment_id} failed after {cfg.agents.max_attempts_per_assignment} attempt(s)"
        )

    def _commit_assignment(self, a: Assignment, wt: GitRepo, start: str, paths: list[str], report: WorkReport) -> None:
        if not paths:
            status = AssignmentStatus.COMPLETED if report.completed else AssignmentStatus.FAILED
            self.store.update_assignment(
                self.run_id,
                a.assignment_id,
                status=status,
                result_commit=None,
                modified_files=[],
                report=report.model_dump(),
                blockers=report.blockers,
                error=None if report.completed else "no changes and not completed",
            )
            self.event("assignment_done", f"{a.assignment_id}: no file changes ({status.value})")
            return
        msg = (
            f"ai-team: {a.assignment_id} {a.title}\n\n{report.summary[:2000]}\n\nRun: {self.run_id}\n"
            f"Assignment: {a.assignment_id}\nRole: {a.role.value}\nPlan-Version: {a.plan_version}\n"
        )
        sha = wt.commit_paths(paths, msg)
        files = wt.changed_files_between(start, sha)  # trusted, from git
        status = AssignmentStatus.COMPLETED if report.completed else AssignmentStatus.BLOCKED
        self.store.update_assignment(
            self.run_id,
            a.assignment_id,
            status=status,
            result_commit=sha,
            modified_files=files,
            report=report.model_dump(),
            blockers=report.blockers,
            error=None,
        )
        self.event("assignment_done", f"{a.assignment_id}: commit {sha[:12]} ({len(files)} file(s)) → {status.value}")

    async def _pre_implementation_tests(self, a: Assignment) -> None:
        """Run the independent tests before implementation to record expected failures."""
        cmd = next((c for c in self.config.effective_verification_commands() if c.id == "independent-tests"), None)
        a = self.store.get_assignment(self.run_id, a.assignment_id)
        if cmd is None or not a.worktree or not a.result_commit:
            return
        try:
            env = self.environment()
            unavailable = ""
        except IsolationUnavailableError as exc:
            env, unavailable = None, str(exc)
        res = (
            await run_checks(
                env,
                [cmd],
                workdir=Path(a.worktree),
                commit_sha=a.result_commit,
                config=self.config,
                config_hash=self.run.config_hash,
                output_dir=self.run_dir / "verification_results",
                run_id=self.run_id,
                phase="pre_implementation",
                unavailable_reason=unavailable,
            )
        )[0]
        self.store.add_check(res)
        kind = {
            CheckStatus.FAILED: "failing as expected before implementation",
            CheckStatus.PASSED: "already PASSING before implementation (tests may not exercise the change)",
        }.get(res.status, f"{res.status.value} – possible test environment problem")
        self.event("pre_implementation_tests", f"independent tests at {a.result_commit[:12]}: {kind}")

    def _finish_conflict_resolution(
        self, a: Assignment, wt: GitRepo, report: WorkReport, *, expected_gitdir: str | None = None
    ) -> bool:
        allowed = set(a.allowed_paths)
        unstaged = set(git(wt.path, "diff", "--name-only").split()) | set(
            git(wt.path, "ls-files", "--others", "--exclude-standard").split()
        )
        bad = sorted(p for p in unstaged if p not in allowed)
        markers = [
            p
            for p in allowed
            if (wt.path / p).is_file()
            and any(m in (wt.path / p).read_text(errors="replace") for m in ("<<<<<<< ", ">>>>>>> "))
        ]
        # The same post-hoc checks as any other agent change: git metadata, symlinks, path policy.
        problems: list[str] = []
        if expected_gitdir is not None and wt.gitdir_pointer() != expected_gitdir:
            problems.append("worktree .git file was modified or replaced")
        root = wt.path.resolve()
        for rel in sorted(allowed | unstaged):
            norm = normalize_repo_path(rel)
            if norm is None:
                problems.append(f"{rel}: path escapes the repository")
                continue
            if (root / norm).exists() or (root / norm).is_symlink():
                fs = filesystem_violation(root, norm)
                if fs:
                    problems.append(f"{norm}: {fs}")
                    continue
            d = classify_change(norm, a.role, a.allowed_paths, self.config)
            if d.decision != "allowed":
                problems.append(f"{norm}: {d.reason}")
        if bad or markers or problems:
            self.event(
                "unauthorized_changes",
                f"{a.assignment_id}: conflict resolution rejected (outside scope: {bad}, "
                f"unresolved markers: {markers}, violations: {problems[:5]})",
            )
            wt.abort_merge()
            return False
        git(wt.path, "add", "--", *sorted(allowed))
        git(wt.path, "commit", "--no-verify", "--quiet", "--no-edit")
        sha = wt.head()
        msg_files = wt.changed_files_between(a.start_commit or sha, sha)
        self.store.update_assignment(
            self.run_id,
            a.assignment_id,
            status=AssignmentStatus.COMPLETED,
            result_commit=sha,
            modified_files=msg_files,
            report=(a.report or {}) | report.model_dump(),
        )
        self.event("assignment_done", f"{a.assignment_id}: conflict resolved in {sha[:12]}")
        return True

    async def _implementing(self) -> bool:
        run = self.run
        # Resolve sensitive-change approvals.
        for a in self.store.list_assignments(self.run_id):
            if a.status == AssignmentStatus.BLOCKED and a.approval_id:
                ap = self.store.get_approval(a.approval_id)
                if ap.status == ApprovalStatus.PENDING and self.approver is not None:
                    decision = self.approver.decide(ap)
                    if decision is not None:
                        ap = self.store.record_approval_response(
                            ap.approval_id,
                            ApprovalStatus.APPROVED if decision[0] else ApprovalStatus.REJECTED,
                            decision[1],
                            decision[2],
                        )
                if ap.status == ApprovalStatus.APPROVED:
                    self._commit_approved_sensitive(a, ap)
                elif ap.status == ApprovalStatus.REJECTED:
                    self.store.update_assignment(
                        self.run_id,
                        a.assignment_id,
                        status=AssignmentStatus.FAILED,
                        error=f"sensitive change rejected by human: {ap.response}",
                        approval_id=None,
                    )
        # Unblock assignments whose dependency problems were resolved.
        by_id = {x.assignment_id: x for x in self.store.list_assignments(self.run_id)}
        for a in by_id.values():
            dep_blocked = (
                a.status == AssignmentStatus.BLOCKED
                and not a.approval_id
                and any(b.startswith("dependency") for b in a.blockers)
            )
            if dep_blocked and all(
                by_id[d].status not in (AssignmentStatus.FAILED, AssignmentStatus.BLOCKED)
                for d in a.dependencies
                if d in by_id
            ):
                self.store.update_assignment(self.run_id, a.assignment_id, status=AssignmentStatus.PENDING, blockers=[])
        runnable = [
            a
            for a in self.store.list_assignments(self.run_id)
            if a.status in (AssignmentStatus.PENDING, AssignmentStatus.READY)
        ]
        if runnable and (
            self.config.execution.agent_commands_allowed() or self.config.effective_verification_commands()
        ):
            # Pre-flight: agents and checks need the sandbox. Find out before paying for agent work
            # that could not be verified (raises IsolationUnavailableError -> escalation).
            self.environment()
        deadline = datetime.fromisoformat(run.deadline_at) if run.deadline_at else None
        outcome = await _scheduler(self, deadline).run()
        self.event(
            "scheduler",
            f"completed={outcome.completed} failed={outcome.failed} blocked={outcome.blocked} "
            f"pending={outcome.pending} max_concurrency={outcome.max_observed_concurrency}",
        )
        if outcome.limit_reason:
            return self.escalate(outcome.limit_reason)
        pending_sensitive = [
            a
            for a in self.store.list_assignments(self.run_id)
            if a.status == AssignmentStatus.BLOCKED and a.approval_id
        ]
        if pending_sensitive:
            self.status(
                RunStatus.AWAITING_CHANGE_APPROVAL,
                "sensitive changes await approval: "
                + ", ".join(f"{a.assignment_id} ({a.approval_id})" for a in pending_sensitive),
            )
            return False
        if outcome.failed or outcome.blocked:
            details = []
            for a in self.store.list_assignments(self.run_id):
                if a.status in (AssignmentStatus.FAILED, AssignmentStatus.BLOCKED):
                    details.append(f"{a.assignment_id}: {a.status.value} ({a.error or '; '.join(a.blockers)})")
            return self.escalate("assignments did not complete: " + " | ".join(details))
        if outcome.pending:
            return self.escalate(f"assignments could not be scheduled: {outcome.pending}")
        self.status(RunStatus.INTEGRATING, "all assignments completed")
        return True

    def _commit_approved_sensitive(self, a: Assignment, ap: Approval) -> None:
        wt = GitRepo(a.worktree or "")
        baseline_file = self.run_dir / "setup_baselines" / f"{Path(a.worktree or '').name}.json"
        baseline = json.loads(baseline_file.read_text()) if baseline_file.exists() else None
        check = validate_worktree_changes(
            Path(a.worktree or ""),
            a.start_commit or "",
            a.role,
            a.allowed_paths,
            self.config,
            preapproved=frozenset({"dependencies", "database"}),
            setup_baseline=baseline,
        )
        approved_files = set(ap.proposal.get("files", []))
        extra = [c.path for c in check.accepted if c.path not in approved_files]
        current_sensitive = {c.path for c, _ in check.needs_approval}
        if not check.ok or current_sensitive - approved_files:
            self.store.update_assignment(
                self.run_id,
                a.assignment_id,
                status=AssignmentStatus.FAILED,
                error="worktree changed after the approval was requested",
                approval_id=None,
            )
            return
        report = WorkReport.model_validate(a.report or {"summary": "", "completed": True})
        self._commit_assignment(a, wt, a.start_commit or "", sorted(approved_files | set(extra)), report)
        self.store.update_assignment(self.run_id, a.assignment_id, approval_id=None)

    # ------------------------------------------------------------------ integration

    def _integration_order(self) -> list[Assignment]:
        assignments = [a for a in self.store.list_assignments(self.run_id) if a.status != AssignmentStatus.SUPERSEDED]
        by_id = {a.assignment_id: a for a in assignments}
        planned = [
            a for a in assignments if a.kind not in (AssignmentKind.CORRECTION, AssignmentKind.CONFLICT_RESOLUTION)
        ]
        order, _ = topological_order({a.assignment_id: [d for d in a.dependencies if d in by_id] for a in planned})
        # A completed conflict resolution contains (and replaces) the commit it resolved.
        resolutions = {
            (a.report or {}).get("merge_commit"): a.assignment_id
            for a in assignments
            if a.kind == AssignmentKind.CONFLICT_RESOLUTION and a.status == AssignmentStatus.COMPLETED
        }
        order = [resolutions.get(by_id[i].result_commit, i) if by_id[i].result_commit else i for i in order]
        rest = [
            a.assignment_id
            for a in assignments
            if a.assignment_id not in order and a.kind != AssignmentKind.CONFLICT_RESOLUTION
        ]  # corrections in creation order
        return [by_id[i] for i in order + rest]

    async def _integrating(self) -> bool:
        run = self.run
        svc = IntegrationService(self.repo, self.ws)
        ordered = self._integration_order()
        result = svc.integrate(run, ordered)
        branch = integration_branch(run)
        self.store.put_workspace(
            self.run_id, branch.split("/")[-1], str(self.ws / branch.split("/")[-1]), branch, run.base_commit, "active"
        )
        if result.conflict_assignment:
            if run.conflict_rounds >= MAX_CONFLICT_ROUNDS:
                return self.escalate(
                    f"merge conflict integrating {result.conflict_assignment}: {result.conflict_files}"
                )
            self.event("merge_conflict", f"{result.conflict_assignment} conflicts on {result.conflict_files}")
            conflicting = self.store.get_assignment(self.run_id, result.conflict_assignment)
            # Only a role that may actually write every conflicted file can resolve the conflict
            # (independent QA/security tests belong to their reviewers, never to engineers).
            candidates = [*sorted(ENGINEER_ROLES, key=lambda r: r.value), Role.QA_REVIEWER, Role.SECURITY_ENGINEER]
            roles = {
                r
                for r in candidates
                if all(
                    classify_change(f, r, role_scope(r, self.config), self.config).decision == "allowed"
                    for f in result.conflict_files
                )
            }
            role = conflicting.role if conflicting.role in roles else (next(iter(roles)) if len(roles) == 1 else None)
            if role is None:
                return self.escalate(
                    f"merge conflict on {result.conflict_files} spans multiple roles; human resolution required"
                )
            aid = f"MERGE-{run.conflict_rounds + 1:02d}"
            self.store.put_assignment(
                Assignment(
                    run_id=self.run_id,
                    assignment_id=aid,
                    role=role,
                    kind=AssignmentKind.CONFLICT_RESOLUTION,
                    title=f"Resolve merge conflict integrating {result.conflict_assignment}",
                    description=f"The integration branch conflicts with {result.conflict_assignment}. Resolve the conflict "
                    f"markers in {result.conflict_files} preserving the intent of both changes.",
                    plan_version=run.plan_version,
                    allowed_paths=result.conflict_files,
                    start_commit=result.commit,
                    report={"merge_commit": conflicting.result_commit},
                )
            )
            # The conflict-resolution commit supersedes the conflicting assignment in integration order.
            self.store.update_run(self.run_id, conflict_rounds=run.conflict_rounds + 1)
            self.status(RunStatus.IMPLEMENTING, f"scheduled {aid} to resolve the merge conflict")
            return True
        integrated_files = self.repo.changed_files_between(run.base_commit, result.commit)
        reasons = list(run.security_reasons)
        more = security_review_reasons(self.config, changed_files=integrated_files)
        reasons += [r for r in more if r not in reasons]
        self.status(
            RunStatus.VERIFYING,
            f"integrated {len(result.merged)} assignment(s) at {result.commit[:12]}",
            integration_branch=branch,
            integrated_commit=result.commit,
            integrated_assignments=result.merged,
            security_required=bool(reasons),
            security_reasons=reasons,
        )
        return True

    # ------------------------------------------------------------------ verification & review

    def verification_worktree(self, commit: str) -> Path:
        path = self.ws / f"verify-{commit[:12]}"
        if not path.exists():
            self.repo.add_worktree(path, None, commit)
            self.store.put_workspace(self.run_id, path.name, str(path), None, commit, "verification")
        return path

    async def _verifying(self) -> bool:
        run = self.run
        commit = run.integrated_commit
        assert commit
        path = self.verification_worktree(commit)
        try:
            env = self.environment()
            unavailable = ""
        except IsolationUnavailableError as exc:
            env, unavailable = None, str(exc)
        out_dir = self.run_dir / "verification_results"

        async def setup(worktree: Path, sha: str) -> None:
            if env is None:
                return
            for i, command in enumerate(self.config.execution.setup_commands, 1):
                res = await env.run(
                    command,
                    worktree,
                    output_path=out_dir / f"setup-{sha[:12]}-{i}.log",
                    timeout=self.config.execution.command_timeout_seconds,
                    network=True,
                )
                self.event("setup", f"setup command {i} at {sha[:12]} exit={res.exit_code}")

        await setup(path, commit)
        if run.status == RunStatus.VERIFYING and not self.store.list_checks(
            self.run_id, run.base_commit, phase="baseline"
        ):
            base_path = self.verification_worktree(run.base_commit)
            await setup(base_path, run.base_commit)  # the baseline needs the same dependencies
            baseline = await run_checks(
                env,
                self.config.effective_verification_commands(),
                workdir=base_path,
                commit_sha=run.base_commit,
                config=self.config,
                config_hash=run.config_hash,
                output_dir=out_dir,
                run_id=self.run_id,
                phase="baseline",
                unavailable_reason=unavailable,
            )
            for r in baseline:
                self.store.add_check(r)
        results = await run_checks(
            env,
            self.config.effective_verification_commands(),
            workdir=path,
            commit_sha=commit,
            config=self.config,
            config_hash=run.config_hash,
            output_dir=out_dir,
            run_id=self.run_id,
            phase="verification",
            unavailable_reason=unavailable,
        )
        for r in results:
            self.store.add_check(r)
        self.store.write_artifact(
            self.run_id, f"verification_results/{commit[:12]}.json", [r.model_dump() for r in results]
        )
        summary = ", ".join(f"{r.check_id}={r.status.value}" for r in results) or "no checks configured"
        self.event("verification", f"checks at {commit[:12]}: {summary}")
        if env is None and any(c.required for c in self.config.effective_verification_commands()):
            return self.escalate(f"required checks could not run: {unavailable}")
        self.status(RunStatus.REVIEWING, "automated checks recorded")
        return True

    def _review_prompt(self, reviewer: Role) -> str:
        run = self.run
        req = self.requirements(run.requirements_approved_version)
        plan = self.plan(run.plan_approved_version)
        checks = self.store.list_checks(self.run_id, run.integrated_commit, phase="verification")
        open_prior = [
            f
            for f in self.store.list_findings(self.run_id)
            if f.status == FindingStatus.OPEN and f.reviewer == reviewer
        ]
        diff = self.repo.diff(run.base_commit, run.integrated_commit or "HEAD")
        focus = (
            "Investigate approved functionality, architecture, reuse of existing code, unnecessary complexity, "
            "maintainability, conventions, test quality, regressions and unrelated changes."
            if reviewer == Role.QA_REVIEWER
            else "Investigate authentication, authorization, organizational data isolation, sensitive data exposure, "
            "injection, secrets, and dependency risks relevant to this change."
        )
        return f"""Independently review the integrated implementation. {focus}

{self.ticket_block()}
Approved requirements: {json.dumps(req.get("acceptance_criteria"), indent=2)}
Technical plan: {json.dumps({k: plan.get(k) for k in ("approach", "api_contracts", "database_changes", "security_considerations", "security_plan_review")}, indent=2)[:10000]}
Base commit: {run.base_commit}
Integrated commit: {run.integrated_commit}
Security review reasons: {run.security_reasons}
Actual verification results (recorded by the application):
{json.dumps([{k: c.model_dump()[k] for k in ("check_id", "command", "status", "exit_code", "detail", "tests_total", "tests_failed")} for c in checks], indent=2)}
Previously reported open findings (assess each as resolved or still_present):
{json.dumps([f.model_dump(include={"finding_id", "severity", "category", "file", "description"}) for f in open_prior], indent=2)}
Repository documentation:
{self.context_docs([".ai-team/architecture.md", ".ai-team/security_guidelines.md" if reviewer == Role.SECURITY_ENGINEER else ".ai-team/testing_guidelines.md"])}

Git diff (base..integrated):
{untrusted("git-diff", diff)}

Only report confirmed findings with concrete evidence; label uncertain issues as suspected."""

    async def _review(self, reviewer: Role) -> bool:
        run = self.run
        purpose = "review" if reviewer == Role.QA_REVIEWER else "security_review"
        open_ids = [
            f.finding_id
            for f in self.store.list_findings(self.run_id)
            if f.status == FindingStatus.OPEN and f.reviewer == reviewer
        ]
        req = self.requirements(run.requirements_approved_version)
        path = self.verification_worktree(run.integrated_commit or run.base_commit)
        result = await self.invoke(
            reviewer,
            purpose,
            self._review_prompt(reviewer),
            path,
            command_runner=self._command_runner(f"{reviewer.value}-review", path),
            context={"open_finding_ids": open_ids, "acceptance_criteria": req.get("acceptance_criteria", [])},
        )
        if not result.ok:
            self.event("review_failed", f"{reviewer.value} review failed: {result.error}")
            return False
        report: ReviewReport = result.output  # type: ignore[assignment]
        commit = run.integrated_commit or ""
        existing = {f.finding_id: f for f in self.store.list_findings(self.run_id)}
        for pa in report.prior_findings:
            f = existing.get(pa.finding_id)
            if f and f.reviewer == reviewer and f.status == FindingStatus.OPEN and pa.status == "resolved":
                f.status = FindingStatus.RESOLVED
                f.resolution = f"resolved at {commit[:12]}: {pa.evidence}"[:500]
                self.store.put_finding(f)
        for d in report.findings:
            fid = self.store.next_finding_id(self.run_id)
            data = d.model_dump()
            if not data["evidence"].strip():
                # Findings require supporting evidence; a bare claim is recorded but cannot block.
                data |= {"blocking": False, "confidence": "suspected"}
                data["description"] = "[no evidence provided] " + data["description"]
                self.event(
                    "finding_downgraded", f"{fid}: reported without evidence; recorded as suspected/non-blocking"
                )
            self.store.put_finding(
                Finding(run_id=self.run_id, finding_id=fid, reviewer=reviewer, reviewed_commit=commit, **data)
            )
        self.store.write_artifact(
            self.run_id, "review_findings.json", [f.model_dump() for f in self.store.list_findings(self.run_id)]
        )
        self.store.put_document(
            self.run_id,
            f"review_{reviewer.value}",
            self.store.latest_version(self.run_id, f"review_{reviewer.value}") + 1,
            report.model_dump() | {"commit": commit},
        )
        reviews = dict(self.run.reviews_done)
        reviews[reviewer.value] = commit
        self.store.update_run(self.run_id, reviews_done=reviews)
        self.event("review", f"{reviewer.value}: {len(report.findings)} new finding(s); {report.summary[:200]}")
        return True

    async def _reviewing(self) -> bool:
        run = self.run
        reviewers = [Role.QA_REVIEWER] + ([Role.SECURITY_ENGINEER] if run.security_required else [])
        pending = [r for r in reviewers if run.reviews_done.get(r.value) != run.integrated_commit]
        oks = await asyncio.gather(*(self._review(r) for r in pending))
        if not all(oks):
            return self.escalate("an independent review could not be completed")
        findings = self.store.list_findings(self.run_id)
        blocking = [f for f in findings if finding_is_blocking(f, self.config)]
        readiness = compute_readiness(self.store, self.run, expected_config_hash=self.config_hash)
        failed_checks = [b for b in readiness.blockers if b.startswith("required check")]
        if blocking or failed_checks:
            self.status(
                RunStatus.CORRECTING,
                f"{len(blocking)} blocking finding(s), {len(failed_checks)} failing required check(s)",
            )
            return True
        if not readiness.ready:
            return self.escalate("not ready for review: " + "; ".join(readiness.blockers))
        await self._prepare_pull_request(readiness)
        return False

    async def _prepare_pull_request(self, readiness: ReadinessReport) -> None:
        run = self.run
        summary = None
        try:
            prompt = f"""Prepare a pull request summary for the human reviewer.
{self.ticket_block()}
Plan approach: {self.plan(run.plan_approved_version).get("approach", "")[:3000]}
Diff stat:
{self.repo.diff(run.base_commit, run.integrated_commit or "HEAD", stat=True)[:6000]}"""
            res = await self.invoke(
                Role.ORGANIZER,
                "pr_summary",
                prompt,
                self.base_worktree(),
                context={"ticket": run.ticket.model_dump()},
                attempts=1,
            )
            if res.ok:
                summary = res.output.model_dump()  # type: ignore[union-attr]
        except LimitReachedError as exc:
            self.event("note", f"PR summary agent skipped: {exc}")
        body = render_pull_request(self.store, self.run, readiness, summary)
        path = self.store.write_artifact(self.run_id, "pull_request.md", body)
        self.status(RunStatus.READY_FOR_REVIEW, f"ready for human review; PR description at {path}")

    # ------------------------------------------------------------------ corrections

    async def _correcting(self) -> bool:
        run = self.run
        cfg = self.config
        limit = cfg.verification.max_correction_rounds + run.extra_correction_rounds
        if run.correction_round >= limit:
            return self.escalate(
                f"correction limit reached ({run.correction_round}/{limit}) with blocking issues remaining"
            )
        findings = [f for f in self.store.list_findings(self.run_id) if finding_is_blocking(f, cfg)]
        exhausted = [
            f.finding_id for f in findings if f.correction_attempts >= cfg.verification.max_retries_per_finding
        ]
        if exhausted:
            return self.escalate(f"retry limit reached for findings {exhausted}")
        readiness = compute_readiness(self.store, run, expected_config_hash=self.config_hash)
        failed_checks = [
            c
            for c in self.store.list_checks(self.run_id, run.integrated_commit, phase="verification")
            if c.required and c.status != CheckStatus.PASSED and any(c.check_id in b for b in readiness.blockers)
        ]
        check_info = []
        for c in failed_checks:
            tail = (
                Path(c.output_path).read_text(errors="replace")[-3000:]
                if c.output_path and Path(c.output_path).exists()
                else ""
            )
            check_info.append(
                {
                    "check_id": c.check_id,
                    "command": c.command,
                    "status": c.status.value,
                    "detail": c.detail,
                    "output_tail": tail,
                }
            )
        assignments = self.store.list_assignments(self.run_id)
        default_role = next((a.role for a in assignments if a.role in ENGINEER_ROLES), Role.BACKEND_ENGINEER)
        default_scope = next(
            (a.allowed_paths for a in assignments if a.role == default_role), role_scope(default_role, cfg)
        )
        prompt = f"""Coordinate corrections for the blocking problems below. Group related findings. For each group
choose the responsible role and a minimal allowed modification scope. Set requires_architect if the technical
solution must change, requires_human_decision if approved business requirements would need to change.

Reference blocking findings in finding_ids and failing checks (by check_id) in check_ids.

Blocking findings: {json.dumps([f.model_dump(include={"finding_id", "reviewer", "severity", "category", "file", "description", "recommended_action"}) for f in findings], indent=2)}
Failing required checks: {json.dumps(check_info, indent=2)[:12000]}
Assignments and scopes: {json.dumps([{"id": a.assignment_id, "role": a.role.value, "scope": a.allowed_paths} for a in assignments], indent=2)}"""
        res = await self.invoke(
            Role.ORGANIZER,
            "plan_corrections",
            prompt,
            self.base_worktree(),
            context={
                "findings": [f.model_dump(mode="json") for f in findings],
                "failed_checks": [c["check_id"] for c in check_info],
                "default_role": default_role.value,
                "default_scope": default_scope,
            },
        )
        if not res.ok:
            return self.escalate(f"organizer could not plan corrections: {res.error}")
        cp: CorrectionPlan = res.output  # type: ignore[assignment]
        if cp.escalate:
            return self.escalate(f"organizer escalated: {cp.escalation_reason}")
        if not cp.groups:
            return self.escalate("blocking issues remain but no correction was proposed")
        known_ids = {f.finding_id for f in findings}
        new_round = run.correction_round + 1
        approved_by_role: dict[str, list[str]] = {}
        for a in assignments:
            approved_by_role.setdefault(a.role.value, []).extend(a.allowed_paths)
        created = []
        for i, g in enumerate(cp.groups, 1):
            if g.requires_human_decision:
                return self.escalate(f"correction needs a human decision: {g.human_question or g.description}")
            if g.requires_architect:
                self.store.update_run(
                    self.run_id,
                    feedback=[*run.feedback, f"Revise the plan to address: {g.description}"],
                    correction_round=new_round,
                )
                self.status(RunStatus.PLANNING, "corrections require a revised technical plan")
                return True
            try:
                role = Role(g.role)
            except ValueError:
                return self.escalate(f"correction assigned to invalid role {g.role}")
            if role not in ENGINEER_ROLES | {Role.QA_REVIEWER, Role.SECURITY_ENGINEER}:
                return self.escalate(f"correction assigned to non-implementing role {g.role}")
            failing_ids = {c["check_id"] for c in check_info}
            # Agents sometimes list a failing check under finding_ids; it is a known problem, not an error.
            g.check_ids = sorted(set(g.check_ids) | {x for x in g.finding_ids if x in failing_ids})
            g.finding_ids = [x for x in g.finding_ids if x not in failing_ids]
            unknown = [x for x in g.finding_ids if x not in known_ids] + [
                x for x in g.check_ids if x not in failing_ids
            ]
            if unknown:
                return self.escalate(f"correction references unknown findings or checks {unknown}")
            approved_scope = approved_by_role.get(role.value, []) + role_scope(role, cfg)
            outside = [p for p in g.allowed_paths if not pattern_within(p, approved_scope)]
            if outside or not g.allowed_paths:
                return self.escalate(
                    f"correction for {g.finding_ids} exceeds approved scope: {outside or 'empty scope'}"
                )
            aid = f"FIX-{new_round}-{i:02d}"
            self.store.put_assignment(
                Assignment(
                    run_id=self.run_id,
                    assignment_id=aid,
                    role=role,
                    kind=AssignmentKind.CORRECTION,
                    title=g.title,
                    description=g.description
                    + "".join(
                        f"\n\nFailing check `{c['check_id']}` ({c['status']}): `{c['command']}`\n"
                        f"Output (tail):\n{c['output_tail'][-2500:]}"
                        for c in check_info
                        if c["check_id"] in g.check_ids
                    ),
                    plan_version=run.plan_approved_version or run.plan_version,
                    allowed_paths=g.allowed_paths,
                    finding_ids=g.finding_ids,
                    start_commit=run.integrated_commit,
                )
            )
            for f in findings:
                if f.finding_id in g.finding_ids:
                    f.correction_attempts += 1
                    self.store.put_finding(f)
            created.append(aid)
        self.status(
            RunStatus.IMPLEMENTING, f"correction round {new_round}: {', '.join(created)}", correction_round=new_round
        )
        return True

    # ------------------------------------------------------------------ escalation

    async def _escalated(self) -> bool:
        run = self.run
        ap = self.store.get_approval(run.pending_approval_id) if run.pending_approval_id else None
        if ap is None or ap.kind != ApprovalKind.ESCALATION:
            ap = self.store.create_approval(
                Approval(
                    approval_id=self.store.new_approval_id(self.run_id, "escalation"),
                    run_id=self.run_id,
                    kind=ApprovalKind.ESCALATION,
                    summary=f"Run escalated: {run.escalation_reason}\nApprove to retry (grants one more correction "
                    "round, resets failed work and revision counters, extends an expired deadline); reject to stop.",
                    proposal={"reason": run.escalation_reason},
                    options=["retry", "stop"],
                )
            )
            self.store.update_run(self.run_id, pending_approval_id=ap.approval_id)
            self.on_event(
                "status", f"escalated – human intervention required ({ap.approval_id}): {run.escalation_reason}"
            )
        if ap.status == ApprovalStatus.PENDING:
            decision = self.approver.decide(ap) if self.approver is not None else None
            if decision is None:
                return False
            ap = self.store.record_approval_response(
                ap.approval_id,
                ApprovalStatus.APPROVED if decision[0] else ApprovalStatus.REJECTED,
                decision[1],
                decision[2],
            )
        return self.apply_escalation_decision(ap)

    def apply_escalation_decision(self, ap: Approval) -> bool:
        run = self.run
        if ap.status == ApprovalStatus.REJECTED:
            self.status(RunStatus.FAILED, f"stopped by human after escalation: {ap.response}")
            return False
        for a in self.store.list_assignments(self.run_id):
            if a.kind == AssignmentKind.CONFLICT_RESOLUTION and a.status == AssignmentStatus.FAILED:
                # Retire it: integration runs again and creates a fresh resolution assignment.
                self.store.update_assignment(
                    self.run_id,
                    a.assignment_id,
                    status=AssignmentStatus.SUPERSEDED,
                    error="failed conflict resolution retired on human retry",
                )
                continue
            if a.status in (AssignmentStatus.FAILED, AssignmentStatus.BLOCKED) and not a.approval_id:
                self.store.update_assignment(
                    self.run_id,
                    a.assignment_id,
                    status=AssignmentStatus.PENDING,
                    error=None,
                    blockers=[],
                    attempts=a.attempts,
                )
        for f in self.store.list_findings(self.run_id):
            if (
                f.status == FindingStatus.OPEN
                and f.correction_attempts >= self.config.verification.max_retries_per_finding
            ):
                f.correction_attempts = self.config.verification.max_retries_per_finding - 1
                self.store.put_finding(f)
        target = run.escalated_from or RunStatus.INTAKE
        if target == RunStatus.ESCALATED:
            target = RunStatus.INTAKE
        if target == RunStatus.AWAITING_CLARIFICATION:
            target = RunStatus.INTAKE
        deadline = run.deadline_at
        if deadline and datetime.fromisoformat(deadline) < datetime.now(UTC):
            deadline = (datetime.now(UTC) + timedelta(minutes=self.config.limits.run_deadline_minutes)).isoformat(
                timespec="seconds"
            )
        self.status(
            target,
            f"human approved retry; resuming at {target.value}",
            extra_correction_rounds=run.extra_correction_rounds + 1,
            escalation_reason=None,
            pending_approval_id=None,
            deadline_at=deadline,
            plan_revisions=0,
            clarification_rounds=0,
            conflict_rounds=0,
        )
        return True


def _planned_in_dependency_order(planned: list[PlannedAssignment]) -> list[PlannedAssignment]:
    by_id = {p.assignment_id: p for p in planned}
    order, cyclic = topological_order({p.assignment_id: [d for d in p.dependencies if d in by_id] for p in planned})
    return [by_id[i] for i in order + [c for c in cyclic if c not in order]]


def _scheduler(orch: Orchestrator, deadline):
    from ai_team.scheduler import Scheduler

    return Scheduler(
        orch.store,
        orch.run_id,
        orch._execute_assignment,
        max_concurrent=orch.config.agents.max_concurrent_agents,
        deadline=deadline,
    )
