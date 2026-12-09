"""Deterministic policy decisions.

Everything in this module is plain, side-effect-free Python. These are the rules the
application enforces regardless of what any agent says: path permissions, assignment
graph validity, security-review triggers, and pull-request readiness.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

from ai_team.configuration import ALWAYS_PROTECTED, TeamConfig
from ai_team.models import (
    ASSIGNABLE_ROLES,
    ENGINEER_ROLES,
    Approval,
    ApprovalStatus,
    Assignment,
    AssignmentKind,
    AssignmentStatus,
    CheckResult,
    CheckStatus,
    Finding,
    FindingStatus,
    PlannedAssignment,
    Role,
    Ticket,
)

# --------------------------------------------------------------------------- globs


@lru_cache(maxsize=2048)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    i, out = 0, []
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(path: str, pattern: str) -> bool:
    """Match a repository-relative POSIX path against a glob anchored at the repo root.

    ``*`` stays within one path segment, ``**`` crosses segments, ``**/`` may match nothing.
    A pattern ending in ``/`` matches everything below that directory, and so does a literal
    pattern without wildcards (``backend/tests/qa`` covers ``backend/tests/qa/test_x.py``).
    """
    if pattern.endswith("/"):
        pattern += "**"
    elif not _WILDCARDS.search(pattern) and path.startswith(pattern + "/"):
        return True  # a literal path names that file or everything beneath that directory
    return bool(_glob_regex(pattern).match(path))


def matches_any(path: str, patterns: list[str]) -> bool:
    return any(glob_match(path, p) for p in patterns)


_WILDCARDS = re.compile(r"[*?\[]")


def static_prefix(pattern: str) -> str:
    m = _WILDCARDS.search(pattern)
    return pattern if m is None else pattern[: m.start()]


def pattern_within(inner: str, outer_patterns: list[str]) -> bool:
    """Conservatively decide whether every path matched by ``inner`` is matched by an outer pattern.

    Returns False when containment cannot be established; callers then require a human
    approval instead of guessing.
    """
    if not _WILDCARDS.search(inner):
        # A literal pattern may be a directory: everything beneath it must be covered too.
        if inner.rstrip("/") in [o.rstrip("/") for o in outer_patterns]:
            return True
        deep = inner.rstrip("/") + "/__probe__/__probe__"
        return matches_any(inner.rstrip("/"), outer_patterns) and matches_any(deep, outer_patterns)
    prefix = static_prefix(inner)
    for outer in outer_patterns:
        if outer in ("**", "**/*"):
            return True
        if outer.endswith("/**") or outer.endswith("/"):
            base = outer.rstrip("*").rstrip("/") + "/"
            if prefix.startswith(base) and not _WILDCARDS.search(base):
                return True
        if inner == outer:
            return True
    return False


# --------------------------------------------------------------------------- path policy


def normalize_repo_path(path: str) -> str | None:
    """Return a normalized repository-relative path, or None if it escapes the repository."""
    if not path or "\x00" in path:
        return None
    p = path.replace("\\", "/")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        return None
    norm = posixpath.normpath(p)
    if norm == "." or norm.startswith("../") or norm == "..":
        return None
    return norm


Decision = Literal["allowed", "needs_approval", "denied"]


@dataclass(frozen=True)
class PathDecision:
    path: str
    decision: Decision
    reason: str
    category: str = "scope"


def protected_patterns(config: TeamConfig) -> list[str]:
    return ALWAYS_PROTECTED + list(config.permissions.protected_paths)


def classify_change(
    path: str,
    role: Role,
    allowed_paths: list[str],
    config: TeamConfig,
    *,
    preapproved: frozenset[str] = frozenset(),
    embedded_test_config_changed: bool | None = None,
) -> PathDecision:
    """Decide whether ``role`` may change ``path`` within an assignment scope.

    ``preapproved`` may contain "dependencies" and/or "database" when a human approved a plan
    that declared such changes.

    ``embedded_test_config_changed`` describes a change to a file that can embed test runner
    configuration (``tests.embedded_test_config_paths``): True if the runner configuration
    inside it changed, False if it provably did not, None if unknown (path-only decision).
    """
    norm = normalize_repo_path(path)
    if norm is None:
        return PathDecision(path, "denied", "path escapes the repository", "traversal")
    if matches_any(norm, protected_patterns(config)):
        return PathDecision(norm, "denied", "protected path (policy/agent instructions/CI/secrets)", "protected")
    if role in (Role.ORGANIZER, Role.ARCHITECT):
        return PathDecision(norm, "denied", f"{role.value} has read-only access", "read_only_role")

    tests = config.tests
    if role == Role.QA_REVIEWER:
        if not matches_any(norm, tests.qa_test_paths):
            return PathDecision(norm, "denied", "QA may only write within tests.qa_test_paths", "independent_tests")
    elif role == Role.SECURITY_ENGINEER:
        if not matches_any(norm, tests.security_test_paths):
            return PathDecision(
                norm,
                "denied",
                "security engineer may only write within tests.security_test_paths",
                "independent_tests",
            )
    elif role in ENGINEER_ROLES:
        if matches_any(norm, tests.qa_test_paths + tests.security_test_paths):
            return PathDecision(
                norm, "denied", "independent QA/security tests are owned by reviewers", "independent_tests"
            )
        if matches_any(norm, tests.test_config_paths):
            return PathDecision(norm, "denied", "test runner configuration is protected", "test_config")
        if matches_any(norm, tests.embedded_test_config_paths):
            if embedded_test_config_changed is None:
                return PathDecision(
                    norm,
                    "needs_approval",
                    "file can carry test runner configuration (and dependencies); a human must review the change",
                    "test_config",
                )
            if embedded_test_config_changed:
                return PathDecision(
                    norm, "denied", "changes test runner configuration embedded in this file", "test_config"
                )

    if not matches_any(norm, allowed_paths):
        return PathDecision(norm, "denied", "outside the assignment's allowed modification scope", "scope")

    perms = config.permissions
    if matches_any(norm, perms.dependency_manifests):
        if perms.new_dependencies == "forbidden":
            return PathDecision(norm, "denied", "dependency changes are forbidden by policy", "dependencies")
        if perms.new_dependencies == "approval_required" and "dependencies" not in preapproved:
            return PathDecision(norm, "needs_approval", "dependency manifest change requires approval", "dependencies")
    if matches_any(norm, perms.migration_paths):
        if perms.database_changes == "forbidden":
            return PathDecision(norm, "denied", "database changes are forbidden by policy", "database")
        if perms.database_changes == "approval_required" and "database" not in preapproved:
            return PathDecision(norm, "needs_approval", "database change requires approval", "database")
    return PathDecision(norm, "allowed", "within scope")


def role_scope(role: Role, config: TeamConfig) -> list[str]:
    s = config.scopes
    if role == Role.FRONTEND_ENGINEER:
        return s.frontend + s.shared
    if role == Role.BACKEND_ENGINEER:
        return s.backend + s.shared
    if role == Role.QA_REVIEWER:
        return list(config.tests.qa_test_paths)
    if role == Role.SECURITY_ENGINEER:
        return list(config.tests.security_test_paths)
    return []


# --------------------------------------------------------------------------- DAG


@dataclass
class PlanValidation:
    errors: list[str] = field(default_factory=list)
    scope_exceptions: list[str] = field(default_factory=list)  # need human approval
    order: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def topological_order(nodes: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """Kahn's algorithm. Returns (order, nodes_in_cycles)."""
    indeg = {n: 0 for n in nodes}
    for n, deps in nodes.items():
        for d in deps:
            if d in indeg:
                indeg[n] += 1
    ready = sorted(n for n, k in indeg.items() if k == 0)
    order: list[str] = []
    dependents: dict[str, list[str]] = {n: [] for n in nodes}
    for n, deps in nodes.items():
        for d in deps:
            if d in dependents:
                dependents[d].append(n)
    while ready:
        n = ready.pop(0)
        order.append(n)
        for m in sorted(dependents[n]):
            indeg[m] -= 1
            if indeg[m] == 0:
                ready.append(m)
    cyclic = sorted(n for n in nodes if n not in order)
    return order, cyclic


def validate_assignment_graph(
    assignments: list[PlannedAssignment],
    config: TeamConfig,
    *,
    known_criteria: set[str] | None = None,
    existing_ids: set[str] | None = None,
) -> PlanValidation:
    """Validate a proposed assignment DAG. Deterministic; never consults an LLM."""
    result = PlanValidation()
    ids = [a.assignment_id for a in assignments]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        result.errors.append(f"duplicate assignment id {dup}")
    id_set = set(ids) | (existing_ids or set())
    valid_roles = {r.value for r in ASSIGNABLE_ROLES}
    for a in assignments:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", a.assignment_id):
            result.errors.append(f"invalid assignment id '{a.assignment_id}'")
        if a.role not in valid_roles:
            result.errors.append(f"{a.assignment_id}: invalid role '{a.role}' (must be one of {sorted(valid_roles)})")
            continue
        for d in a.dependencies:
            if d == a.assignment_id:
                result.errors.append(f"{a.assignment_id}: depends on itself")
            elif d not in id_set:
                result.errors.append(f"{a.assignment_id}: depends on nonexistent assignment {d}")
        if known_criteria is not None:
            for ac in a.acceptance_criteria:
                if ac not in known_criteria:
                    result.errors.append(f"{a.assignment_id}: references unknown acceptance criterion {ac}")
        if not a.allowed_paths:
            result.errors.append(f"{a.assignment_id}: no allowed_paths (modification scope) given")
        role = Role(a.role)
        for p in a.allowed_paths:
            if normalize_repo_path(p.rstrip("*").rstrip("/") or "x") is None or p.startswith("/"):
                result.errors.append(f"{a.assignment_id}: scope '{p}' escapes the repository")
                continue
            probe = p if not _WILDCARDS.search(p) else static_prefix(p) + "__probe__"
            if matches_any(probe, protected_patterns(config)):
                result.errors.append(f"{a.assignment_id}: scope '{p}' targets a protected path")
                continue
            if not pattern_within(p, role_scope(role, config)):
                if role in (Role.QA_REVIEWER, Role.SECURITY_ENGINEER):
                    result.errors.append(
                        f"{a.assignment_id}: scope '{p}' is outside the configured independent test paths"
                    )
                else:
                    result.scope_exceptions.append(
                        f"{a.assignment_id} ({a.role}): '{p}' is outside configured scopes.{role.value.split('_')[0]}"
                    )
    graph = {a.assignment_id: [d for d in a.dependencies if d in ids] for a in assignments}
    order, cyclic = topological_order(graph)
    if cyclic:
        result.errors.append(f"circular dependencies among: {', '.join(cyclic)}")
    result.order = order
    return result


def dependencies_satisfied(assignment: Assignment, by_id: dict[str, Assignment]) -> bool:
    return all(d in by_id and by_id[d].status == AssignmentStatus.COMPLETED for d in assignment.dependencies)


def dependency_failed(assignment: Assignment, by_id: dict[str, Assignment]) -> str | None:
    for d in assignment.dependencies:
        dep = by_id.get(d)
        if dep is None:
            return f"dependency {d} does not exist"
        if dep.status in (AssignmentStatus.FAILED, AssignmentStatus.BLOCKED):
            return f"dependency {d} is {dep.status.value}"
    return None


# --------------------------------------------------------------------------- security triggers


def security_review_reasons(
    config: TeamConfig,
    *,
    ticket: Ticket | None = None,
    sensitive_areas: list[str] | None = None,
    plan_recommended: bool = False,
    changed_files: list[str] | None = None,
) -> list[str]:
    """Return the reasons a dedicated security review is required (empty list = not required)."""
    reasons: list[str] = []
    sec = config.security
    if sec.always_review:
        reasons.append("security.always_review is enabled")
    if ticket is not None:
        text = f"{ticket.title}\n{ticket.description}\n" + "\n".join(ticket.acceptance_criteria)
        low = text.lower()
        hits = sorted({k for k in sec.triggers.keywords if re.search(r"\b" + re.escape(k.lower()), low)})
        if hits:
            reasons.append(f"ticket mentions: {', '.join(hits)}")
        labels = sorted({lbl for lbl in ticket.labels if lbl.lower() in {x.lower() for x in sec.triggers.labels}})
        if labels:
            reasons.append(f"ticket labels: {', '.join(labels)}")
    if sensitive_areas:
        reasons.append(f"organizer identified sensitive areas: {', '.join(sensitive_areas)}")
    if plan_recommended:
        reasons.append("architect recommended a security review")
    if changed_files:
        hits = sorted({f for f in changed_files if matches_any(f, sec.triggers.paths)})
        if hits:
            reasons.append(f"changed security-sensitive paths: {', '.join(hits[:10])}")
    return reasons


# --------------------------------------------------------------------------- findings


def finding_is_blocking(finding: Finding, config: TeamConfig) -> bool:
    if finding.status != FindingStatus.OPEN:
        return False
    if not finding.evidence.strip():
        return False  # a claim without evidence never drives correction work
    severe = finding.severity.value in config.verification.blocking_severities
    if finding.confidence == "suspected" and not config.verification.block_on_suspected:
        return False
    return finding.blocking or severe


# --------------------------------------------------------------------------- readiness


@dataclass
class ReadinessInput:
    config: TeamConfig
    config_hash: str
    integrated_commit: str | None
    base_commit: str
    assignments: list[Assignment]
    checks: list[CheckResult]
    baseline_checks: list[CheckResult]
    findings: list[Finding]
    approvals: list[Approval]
    required_approval_kinds: list[str]
    security_required: bool
    reviews_done: dict[str, str]  # reviewer role -> reviewed commit
    integrated_files: list[str] = field(default_factory=list)
    integrated_scope: list[str] = field(default_factory=list)
    requirements_approved_version: int | None = None
    requirements_current_version: int | None = None
    plan_approved_version: int | None = None
    plan_current_version: int | None = None
    #: Problems found when re-checking the persisted run state (e.g. config hash mismatch).
    integrity_errors: list[str] = field(default_factory=list)
    #: Assignment ids merged into the integrated commit.
    integrated_assignments: list[str] = field(default_factory=list)
    #: Number of test cases in the QA test plan.
    planned_test_cases: int = 0


@dataclass
class ReadinessReport:
    ready: bool
    blockers: list[str]
    notes: list[str]


def _baseline_tolerates(check: CheckResult, baseline: list[CheckResult], cmd_allow: bool) -> bool:
    if not cmd_allow:
        return False
    base = next((b for b in baseline if b.check_id == check.check_id), None)
    if base is None or base.status != CheckStatus.FAILED:
        return False
    # Only structured (JUnit) results can show that the failures are the *same* pre-existing
    # ones; with an exit code a new regression is indistinguishable from the old failure.
    if check.tests_total is None or base.tests_total is None or not check.failed_tests or not base.failed_tests:
        return False
    return set(check.failed_tests) <= set(base.failed_tests)


def evaluate_readiness(inp: ReadinessInput) -> ReadinessReport:
    """Decide pull-request readiness from persisted evidence only."""
    blockers: list[str] = []
    notes: list[str] = []
    cfg = inp.config
    commit = inp.integrated_commit
    if inp.integrity_errors:
        return ReadinessReport(False, [f"run state tampered: {e}" for e in inp.integrity_errors], notes)
    if not commit:
        return ReadinessReport(False, ["no integrated commit"], notes)

    by_aid = {a.assignment_id: a for a in inp.assignments}
    for aid in inp.integrated_assignments:
        a = by_aid.get(aid)
        if a is None:
            blockers.append(f"integrated assignment {aid} is unknown")
        elif a.status == AssignmentStatus.SUPERSEDED:
            blockers.append(f"integrated assignment {aid} belongs to a superseded plan")
        elif (
            a.kind == AssignmentKind.IMPLEMENTATION
            and inp.plan_approved_version is not None
            and a.plan_version != inp.plan_approved_version
        ):
            blockers.append(
                f"integrated assignment {aid} belongs to plan v{a.plan_version}, not the approved v{inp.plan_approved_version}"
            )

    for a in inp.assignments:
        if a.status == AssignmentStatus.SUPERSEDED:
            continue
        if a.status != AssignmentStatus.COMPLETED:
            blockers.append(f"assignment {a.assignment_id} is {a.status.value}")
        elif not a.result_commit and a.modified_files:
            blockers.append(f"assignment {a.assignment_id} has no recorded commit")

    current = [c for c in inp.checks if c.commit_sha == commit and c.config_hash == inp.config_hash]
    by_id = {c.check_id: c for c in current}  # latest wins (caller passes in time order)
    for cmd in cfg.effective_verification_commands():
        res = by_id.get(cmd.id)
        if res is None:
            if cmd.required:
                blockers.append(f"required check '{cmd.id}' has no result for commit {commit[:12]}")
            continue
        if res.status == CheckStatus.PASSED:
            continue
        if not cmd.required:
            notes.append(f"optional check '{cmd.id}' {res.status.value}")
            continue
        if res.status == CheckStatus.FAILED and _baseline_tolerates(
            res, inp.baseline_checks, cmd.allow_baseline_failures
        ):
            notes.append(f"check '{cmd.id}' failed but only with approved pre-existing baseline failures")
            continue
        blockers.append(f"required check '{cmd.id}' {res.status.value}")
    if not cfg.effective_verification_commands():
        notes.append("no verification commands are configured; automated verification is absent")

    # Independent tests must actually be executed, not just planned or written.
    if not cfg.tests.independent_test_command:
        blockers.append("independent QA tests are never executed: tests.independent_test_command is not configured")
    else:
        ind = by_id.get("independent-tests")
        if ind is not None and ind.tests_total is not None and inp.planned_test_cases:
            ran = ind.tests_total - (ind.tests_skipped or 0)
            if ran < inp.planned_test_cases:
                notes.append(
                    f"independent tests executed {ran} test(s) but the QA test plan has "
                    f"{inp.planned_test_cases} case(s)"
                )
    wrote_security_tests = any(
        a.kind == AssignmentKind.SECURITY_TESTS and a.status == AssignmentStatus.COMPLETED and a.modified_files
        for a in inp.assignments
    )
    if wrote_security_tests and not cfg.tests.independent_security_test_command:
        blockers.append(
            "independent security tests were written but are never executed: "
            "tests.independent_security_test_command is not configured"
        )
    elif inp.security_required and not cfg.tests.independent_security_test_command:
        notes.append(
            "security review required, but no independent security tests were written or executed "
            "(tests.independent_security_test_command is not configured)"
        )

    if inp.reviews_done.get(Role.QA_REVIEWER.value) != commit:
        blockers.append("independent QA review has not been completed for the final commit")
    if inp.security_required and inp.reviews_done.get(Role.SECURITY_ENGINEER.value) != commit:
        blockers.append("required security review has not been completed for the final commit")

    for f in inp.findings:
        if finding_is_blocking(f, cfg):
            blockers.append(f"unresolved blocking finding {f.finding_id} ({f.severity.value}: {f.category})")
        elif f.status == FindingStatus.OPEN:
            notes.append(f"open non-blocking finding {f.finding_id} ({f.severity.value}, {f.confidence})")

    approved = {(a.kind.value, a.subject_version) for a in inp.approvals if a.status == ApprovalStatus.APPROVED}
    approved_kinds = {k for k, _ in approved}
    for kind in inp.required_approval_kinds:
        if kind not in approved_kinds:
            blockers.append(f"required approval '{kind}' has not been granted")
    for a in inp.approvals:
        if a.status == ApprovalStatus.PENDING:
            blockers.append(f"approval {a.approval_id} ({a.kind.value}) is still pending")
    if inp.requirements_approved_version != inp.requirements_current_version:
        blockers.append("current requirements version has not been approved")
    if inp.plan_approved_version != inp.plan_current_version:
        blockers.append("current technical plan version has not been approved")

    if inp.integrated_scope:
        outside = [f for f in inp.integrated_files if not matches_any(f, inp.integrated_scope)]
        if outside:
            blockers.append(f"integrated changes outside approved scopes: {', '.join(outside[:10])}")
    protected = [f for f in inp.integrated_files if matches_any(f, protected_patterns(cfg))]
    if protected:
        blockers.append(f"integrated changes touch protected paths: {', '.join(protected[:10])}")

    return ReadinessReport(not blockers, blockers, notes)
