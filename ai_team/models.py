"""Domain models.

Two families of models live here:

* **Agent output schemas** – what an AI agent must return. They are converted to JSON
  Schema and passed to the SDK's structured-output feature, then re-validated with Pydantic.
  Agent outputs are *claims*.
* **Records** – what the trusted application persists as *evidence* (commits, check results,
  approvals, attempts). Agents never write records directly.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- enums


class Role(StrEnum):
    ORGANIZER = "organizer"
    ARCHITECT = "architect"
    FRONTEND_ENGINEER = "frontend_engineer"
    BACKEND_ENGINEER = "backend_engineer"
    QA_REVIEWER = "qa_reviewer"
    SECURITY_ENGINEER = "security_engineer"


ENGINEER_ROLES = {Role.FRONTEND_ENGINEER, Role.BACKEND_ENGINEER}
#: Roles that may own a source-changing assignment in a technical plan.
ASSIGNABLE_ROLES = ENGINEER_ROLES | {Role.QA_REVIEWER, Role.SECURITY_ENGINEER}


class AssignmentStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    BLOCKED = "blocked"
    FAILED = "failed"
    COMPLETED = "completed"
    #: Belonged to a plan version that a later approved plan replaced; never integrated.
    SUPERSEDED = "superseded"


class AssignmentKind(StrEnum):
    IMPLEMENTATION = "implementation"
    QA_TESTS = "qa_tests"
    SECURITY_TESTS = "security_tests"
    CORRECTION = "correction"
    CONFLICT_RESOLUTION = "conflict_resolution"


class RunStatus(StrEnum):
    INTAKE = "intake"
    AWAITING_CLARIFICATION = "awaiting_clarification"
    AWAITING_REQUIREMENTS_APPROVAL = "awaiting_requirements_approval"
    PLANNING = "planning"
    AWAITING_PLAN_APPROVAL = "awaiting_plan_approval"
    TEST_PLANNING = "test_planning"
    IMPLEMENTING = "implementing"
    AWAITING_CHANGE_APPROVAL = "awaiting_change_approval"
    INTEGRATING = "integrating"
    VERIFYING = "verifying"
    REVIEWING = "reviewing"
    CORRECTING = "correcting"
    ESCALATED = "escalated"
    READY_FOR_REVIEW = "ready_for_review"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    FAILED = "failed"
    CANCELLED = "cancelled"


WAITING_STATUSES = {
    RunStatus.AWAITING_CLARIFICATION,
    RunStatus.AWAITING_REQUIREMENTS_APPROVAL,
    RunStatus.AWAITING_PLAN_APPROVAL,
    RunStatus.AWAITING_CHANGE_APPROVAL,
    RunStatus.ESCALATED,
}
TERMINAL_STATUSES = {RunStatus.PUBLISHED, RunStatus.FAILED, RunStatus.CANCELLED}


class CheckStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    NOT_RUN = "not_run"
    EXECUTION_ERROR = "execution_error"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FindingStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ApprovalKind(StrEnum):
    CLARIFICATION = "clarification"
    REQUIREMENTS = "requirements"
    PLAN = "plan"
    SENSITIVE_CHANGE = "sensitive_change"
    #: Independent QA/security tests changed after implementation started.
    TEST_CHANGE = "test_change"
    ESCALATION = "escalation"
    ONBOARDING_COMMANDS = "onboarding_commands"
    ONBOARDING_PACKAGE = "onboarding_package"
    PUBLICATION = "publication"


# --------------------------------------------------------------------------- tickets


class TicketComment(BaseModel):
    author: str = ""
    body: str = ""


class Ticket(BaseModel):
    """An engineering request. Everything in here is untrusted input."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["local", "github"] = "local"
    title: str = Field(min_length=1)
    description: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    comments: list[TicketComment] = Field(default_factory=list)
    notes: str = ""
    issue_number: int | None = None
    issue_url: str | None = None
    issue_state: str | None = None
    repository: str | None = None


# --------------------------------------------------------------------------- agent outputs

_STRICT = ConfigDict(extra="ignore")


class AcceptanceCriterion(BaseModel):
    model_config = _STRICT
    id: str = Field(description="Stable identifier such as AC-01")
    description: str


class ClarificationQuestion(BaseModel):
    model_config = _STRICT
    id: str = Field(description="Identifier such as Q-01")
    question: str
    why_it_matters: str = ""
    blocking: bool = Field(description="True if work cannot safely proceed without an answer")


class TicketAnalysis(BaseModel):
    """Organizer output for initial ticket processing."""

    model_config = _STRICT
    understanding: str
    missing_requirements: list[str] = Field(default_factory=list)
    clarification_questions: list[ClarificationQuestion] = Field(default_factory=list)
    proposed_acceptance_criteria: list[AcceptanceCriterion]
    assumptions: list[str] = Field(default_factory=list)
    requires_business_decision: bool = False
    sensitive_areas: list[str] = Field(
        default_factory=list,
        description="e.g. authentication, authorization, payments, customer data, exports",
    )
    recommended_next_action: Literal["proceed", "request_clarification", "reject"]


class ApiContract(BaseModel):
    model_config = _STRICT
    name: str
    description: str = ""
    definition: str = Field(description="Request/response shapes, signatures or schema")


class PlannedAssignment(BaseModel):
    model_config = _STRICT
    assignment_id: str = Field(description="Unique ID such as ENG-01")
    role: str = Field(description="frontend_engineer | backend_engineer | qa_reviewer | security_engineer")
    title: str
    description: str
    dependencies: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(description="Repository-relative glob patterns this assignment may modify")
    required_outputs: list[str] = Field(default_factory=list)


class TechnicalPlan(BaseModel):
    """Architect output."""

    model_config = _STRICT
    approach: str
    existing_functionality: list[str] = Field(default_factory=list)
    reuse: list[str] = Field(default_factory=list, description="Components/functions/services to reuse")
    api_contracts: list[ApiContract] = Field(default_factory=list)
    shared_interfaces: list[str] = Field(default_factory=list)
    database_changes: list[str] = Field(default_factory=list)
    new_dependencies: list[str] = Field(default_factory=list)
    security_considerations: list[str] = Field(default_factory=list)
    testing_considerations: list[str] = Field(default_factory=list)
    assignments: list[PlannedAssignment]
    risks: list[str] = Field(default_factory=list)
    security_review_recommended: bool = False


class TestCase(BaseModel):
    __test__ = False  # not a pytest class
    model_config = _STRICT
    test_case_id: str = Field(description="Identifier such as TC-01")
    acceptance_criteria: list[str]
    test_type: Literal["unit", "component", "integration", "end_to_end", "regression", "security", "manual"]
    scenario: str
    setup: str = ""
    expected_result: str
    file_path: str | None = Field(default=None, description="Where the test will live, if automated")


class TestPlan(BaseModel):
    """QA output, produced from approved requirements before seeing implementation work."""

    __test__ = False
    model_config = _STRICT
    test_cases: list[TestCase]
    coverage_gaps: list[str] = Field(default_factory=list)
    bug_reproduction: str = Field(default="", description="How the reported bug is reproduced, if a bug fix")


class WorkReport(BaseModel):
    """Output of any source-changing assignment (engineers, QA tests, security tests)."""

    model_config = _STRICT
    summary: str
    completed: bool
    files_intended: list[str] = Field(
        default_factory=list, description="Files the agent believes it changed (not trusted)"
    )
    tests_written: list[str] = Field(default_factory=list)
    commands_run: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    notes_for_reviewers: str = ""


class FindingDraft(BaseModel):
    model_config = _STRICT
    severity: Severity
    category: str
    file: str = ""
    line: int | None = None
    description: str
    expected_behavior: str = ""
    evidence: str
    recommended_action: str
    blocking: bool
    confidence: Literal["confirmed", "suspected"]


class PriorFindingAssessment(BaseModel):
    model_config = _STRICT
    finding_id: str
    status: Literal["resolved", "still_present"]
    evidence: str = ""


class CriterionAssessment(BaseModel):
    model_config = _STRICT
    acceptance_criterion: str
    status: Literal["met", "not_met", "uncertain"]
    evidence: str = ""


class ReviewReport(BaseModel):
    """QA reviewer or security engineer output."""

    model_config = _STRICT
    summary: str
    findings: list[FindingDraft] = Field(default_factory=list)
    prior_findings: list[PriorFindingAssessment] = Field(default_factory=list)
    criteria_assessment: list[CriterionAssessment] = Field(default_factory=list)
    remaining_uncertainty: list[str] = Field(default_factory=list)


class CorrectionGroup(BaseModel):
    model_config = _STRICT
    finding_ids: list[str] = Field(description="IDs of blocking review findings (e.g. REV-001) this group fixes")
    check_ids: list[str] = Field(
        default_factory=list, description="IDs of failing required checks (e.g. backend-ruff-format) this group fixes"
    )
    role: str
    title: str
    description: str
    allowed_paths: list[str]
    requires_architect: bool = False
    requires_human_decision: bool = False
    human_question: str = ""


class CorrectionPlan(BaseModel):
    """Organizer output when coordinating corrections."""

    model_config = _STRICT
    groups: list[CorrectionGroup]
    escalate: bool = False
    escalation_reason: str = ""


class PullRequestSummary(BaseModel):
    model_config = _STRICT
    title: str
    implementation_summary: str
    technical_changes: list[str] = Field(default_factory=list)
    deployment_considerations: list[str] = Field(default_factory=list)


class SecurityPlanReview(BaseModel):
    model_config = _STRICT
    summary: str
    considerations: list[str]
    required_security_tests: list[str] = Field(default_factory=list)
    blocking_concerns: list[str] = Field(default_factory=list)


class CommandProposal(BaseModel):
    model_config = _STRICT
    id: str
    kind: str = Field(description="build|typecheck|lint|unit|acceptance|regression|sast|sca|secrets|other")
    command: str
    required: bool = True
    rationale: str = ""


class ArchitectOnboarding(BaseModel):
    model_config = _STRICT
    technologies: list[str]
    architecture: str = Field(description="Markdown for .ai-team/architecture.md")
    business_rules: str
    frontend_guidelines: str
    backend_guidelines: str
    database_schema: str
    development_environment: str
    frontend_paths: list[str] = Field(default_factory=list)
    backend_paths: list[str] = Field(default_factory=list)
    shared_paths: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)


class QAOnboarding(BaseModel):
    model_config = _STRICT
    testing_guidelines: str
    testing_strategy: str
    test_environment: str
    commands: list[CommandProposal] = Field(default_factory=list)
    setup_commands: list[str] = Field(default_factory=list)
    qa_test_paths: list[str] = Field(default_factory=list)
    test_config_paths: list[str] = Field(default_factory=list)
    independent_test_command: str | None = Field(
        default=None, description="Command that runs ONLY the independent QA tests under qa_test_paths"
    )
    gaps: list[str] = Field(default_factory=list)


class SecurityOnboarding(BaseModel):
    model_config = _STRICT
    security_guidelines: str
    sensitive_paths: list[str] = Field(default_factory=list)
    commands: list[CommandProposal] = Field(default_factory=list)
    security_test_paths: list[str] = Field(default_factory=list)
    independent_security_test_command: str | None = Field(
        default=None, description="Command that runs ONLY the independent security tests under security_test_paths"
    )
    gaps: list[str] = Field(default_factory=list)


#: purpose -> output model; the registry and providers use this mapping.
OUTPUT_MODELS: dict[str, type[BaseModel]] = {
    "analyze_ticket": TicketAnalysis,
    "plan": TechnicalPlan,
    "security_plan_review": SecurityPlanReview,
    "test_plan": TestPlan,
    "work": WorkReport,
    "review": ReviewReport,
    "security_review": ReviewReport,
    "plan_corrections": CorrectionPlan,
    "pr_summary": PullRequestSummary,
    "onboard_architect": ArchitectOnboarding,
    "onboard_qa": QAOnboarding,
    "onboard_security": SecurityOnboarding,
}


# --------------------------------------------------------------------------- records


class Assignment(BaseModel):
    """Persisted engineering assignment (trusted record)."""

    run_id: str
    assignment_id: str
    role: Role
    kind: AssignmentKind = AssignmentKind.IMPLEMENTATION
    title: str
    description: str
    dependencies: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    plan_version: int
    allowed_paths: list[str] = Field(default_factory=list)
    required_outputs: list[str] = Field(default_factory=list)
    finding_ids: list[str] = Field(default_factory=list)
    status: AssignmentStatus = AssignmentStatus.PENDING
    attempts: int = 0
    start_commit: str | None = None
    branch: str | None = None
    worktree: str | None = None
    result_commit: str | None = None
    modified_files: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    error: str | None = None
    approval_id: str | None = None
    report: dict | None = None
    updated_at: str = Field(default_factory=utcnow)


class CheckResult(BaseModel):
    run_id: str | None
    check_id: str
    kind: str
    command: str
    commit_sha: str
    config_hash: str
    phase: Literal["baseline", "pre_implementation", "verification", "agent"] = "verification"
    required: bool = True
    status: CheckStatus
    exit_code: int | None = None
    started_at: str
    finished_at: str
    duration_seconds: float
    output_path: str | None = None
    tests_total: int | None = None
    tests_failed: int | None = None
    tests_errors: int | None = None
    tests_skipped: int | None = None
    failed_tests: list[str] = Field(default_factory=list)
    detail: str = ""


class Finding(BaseModel):
    run_id: str
    finding_id: str
    reviewer: Role
    reviewed_commit: str
    severity: Severity
    category: str
    file: str = ""
    line: int | None = None
    description: str
    expected_behavior: str = ""
    evidence: str
    recommended_action: str
    blocking: bool
    confidence: Literal["confirmed", "suspected"]
    status: FindingStatus = FindingStatus.OPEN
    correction_attempts: int = 0
    resolution: str = ""
    created_at: str = Field(default_factory=utcnow)


class Approval(BaseModel):
    approval_id: str
    run_id: str | None
    kind: ApprovalKind
    subject_version: int | None = None
    summary: str
    options: list[str] = Field(default_factory=lambda: ["approve", "reject"])
    proposal: dict = Field(default_factory=dict)
    requires_human: bool = True
    status: ApprovalStatus = ApprovalStatus.PENDING
    response: str | None = None
    responder: str | None = None
    created_at: str = Field(default_factory=utcnow)
    responded_at: str | None = None


class AttemptRecord(BaseModel):
    attempt_id: int | None = None
    run_id: str | None
    assignment_id: str | None
    role: Role
    purpose: str
    status: Literal["started", "succeeded", "failed", "invalid_output", "timeout", "cancelled", "interrupted"] = (
        "started"
    )
    session_id: str | None = None
    started_at: str = Field(default_factory=utcnow)
    finished_at: str | None = None
    cost_usd: float | None = None
    #: True when the provider reported no cost and the reserved budget was charged instead.
    cost_estimated: bool = False
    num_turns: int | None = None
    duration_ms: int | None = None
    usage: dict | None = None
    error: str | None = None
    log_path: str | None = None
    tool_denials: list[str] = Field(default_factory=list)


class RunRecord(BaseModel):
    """Top-level persisted state of one engineering run."""

    run_id: str
    repo_path: str
    status: RunStatus = RunStatus.INTAKE
    mode: Literal["interactive", "autonomous"] = "interactive"
    provider: str = "claude"
    ticket: Ticket
    config_json: str
    config_hash: str
    base_ref: str
    base_commit: str
    integration_branch: str | None = None
    integrated_commit: str | None = None
    integrated_assignments: list[str] = Field(default_factory=list)
    requirements_version: int = 0
    requirements_approved_version: int | None = None
    plan_version: int = 0
    plan_approved_version: int | None = None
    preapproved: list[str] = Field(default_factory=list)  # "dependencies", "database"
    scope_exceptions_approved: list[str] = Field(default_factory=list)
    correction_round: int = 0
    extra_correction_rounds: int = 0
    security_required: bool = False
    security_reasons: list[str] = Field(default_factory=list)
    reviews_done: dict[str, str] = Field(default_factory=dict)
    escalation_reason: str | None = None
    escalated_from: RunStatus | None = None
    clarification_rounds: int = 0
    plan_revisions: int = 0
    conflict_rounds: int = 0
    feedback: list[str] = Field(default_factory=list)
    pending_approval_id: str | None = None
    error: str | None = None
    total_cost_usd: float = 0.0
    agent_invocations: int = 0
    deadline_at: str | None = None
    pr_url: str | None = None
    publication: dict = Field(default_factory=dict)
    created_at: str = Field(default_factory=utcnow)
    updated_at: str = Field(default_factory=utcnow)
