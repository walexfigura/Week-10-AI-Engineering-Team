import pytest

from ai_team.configuration import parse_config
from ai_team.models import (
    Approval,
    ApprovalKind,
    ApprovalStatus,
    Assignment,
    AssignmentStatus,
    CheckResult,
    CheckStatus,
    Finding,
    PlannedAssignment,
    Role,
    Severity,
    Ticket,
)
from ai_team.policies import (
    ReadinessInput,
    classify_change,
    evaluate_readiness,
    finding_is_blocking,
    glob_match,
    pattern_within,
    security_review_reasons,
    validate_assignment_graph,
)
from tests.helpers import BASE_CONFIG

CFG = parse_config(BASE_CONFIG)


@pytest.mark.parametrize(
    "path, pattern, expected",
    [
        ("backend/app.py", "backend/**", True),
        ("backend/a/b/c.py", "backend/**", True),
        ("frontend/app.js", "backend/**", False),
        ("conftest.py", "**/conftest.py", True),
        ("a/b/conftest.py", "**/conftest.py", True),
        ("src/x.ts", "src/*.ts", True),
        ("src/sub/x.ts", "src/*.ts", False),
        ("backend/app.py", "backend/", True),
    ],
)
def test_glob_match(path, pattern, expected):
    assert glob_match(path, pattern) is expected


def test_pattern_within_is_conservative():
    assert pattern_within("backend/api/**", ["backend/**"])
    assert pattern_within("backend/app.py", ["backend/**"])
    assert not pattern_within("**/*.py", ["backend/**"])
    assert not pattern_within("frontend/**", ["backend/**"])


def d(path, role=Role.BACKEND_ENGINEER, scope=("backend/**",), cfg=CFG, pre=frozenset()):
    return classify_change(path, role, list(scope), cfg, preapproved=pre)


def test_engineer_scope_rules():
    assert d("backend/app.py").decision == "allowed"
    assert d("frontend/app.js").decision == "denied"
    assert d("tests/qa/test_x.py", scope=("**",)).category == "independent_tests"
    assert d("tests/security/test_x.py", scope=("**",)).category == "independent_tests"
    assert d("backend/conftest.py").category == "test_config"
    assert d(".ai-team/config.yaml", scope=("**",)).category == "protected"
    assert d(".github/workflows/ci.yml", scope=("**",)).category == "protected"
    assert d("AGENTS.md", scope=("**",)).category == "protected"
    assert d(".env", scope=("**",)).category == "protected"
    assert d("../outside.py", scope=("**",)).category == "traversal"
    assert d("/etc/passwd", scope=("**",)).category == "traversal"


def test_read_only_and_reviewer_roles():
    assert d("backend/app.py", role=Role.ORGANIZER).decision == "denied"
    assert d("backend/app.py", role=Role.ARCHITECT).decision == "denied"
    assert d("backend/app.py", role=Role.QA_REVIEWER, scope=("**",)).decision == "denied"
    assert d("tests/qa/test_a.py", role=Role.QA_REVIEWER, scope=("tests/qa/**",)).decision == "allowed"
    assert d("tests/qa/test_a.py", role=Role.SECURITY_ENGINEER, scope=("**",)).decision == "denied"
    assert d("tests/security/t.py", role=Role.SECURITY_ENGINEER, scope=("tests/security/**",)).decision == "allowed"


def test_dependency_and_database_policies():
    assert d("backend/requirements.txt").decision == "needs_approval"
    assert d("backend/requirements.txt", pre=frozenset({"dependencies"})).decision == "allowed"
    assert d("backend/migrations/001.sql").decision == "needs_approval"
    forbidding = parse_config(
        {**BASE_CONFIG, "permissions": {"new_dependencies": "forbidden", "database_changes": "forbidden"}}
    )
    assert d("backend/requirements.txt", cfg=forbidding).decision == "denied"
    assert d("backend/migrations/001.sql", cfg=forbidding).decision == "denied"


def em(path, changed, pre=frozenset()):
    return classify_change(
        path, Role.BACKEND_ENGINEER, ["backend/**"], CFG, preapproved=pre, embedded_test_config_changed=changed
    )


def test_manifests_that_embed_test_runner_config():
    # Path only (content unknown): a human must decide, and the approval says it is test config.
    for path in ("backend/pyproject.toml", "backend/package.json"):
        assert (em(path, None).decision, em(path, None).category) == ("needs_approval", "test_config")
    # The runner configuration inside it changed: denied for engineers, even with pre-approval.
    assert em("backend/pyproject.toml", True, frozenset({"dependencies"})).decision == "denied"
    assert em("backend/package.json", True).category == "test_config"
    # Provably unchanged runner configuration: an ordinary dependency-manifest change.
    assert em("backend/package.json", False).category == "dependencies"
    assert em("backend/package.json", False, frozenset({"dependencies"})).decision == "allowed"


@pytest.mark.parametrize(
    "path",
    [
        "backend/pytest.ini",
        "backend/tox.ini",
        "backend/setup.cfg",
        "frontend/vite.config.ts",
        "frontend/vitest.config.ts",
        "frontend/src/setupTests.ts",
        "frontend/jest.config.js",
        "frontend/.mocharc.yml",
        "frontend/karma.conf.js",
    ],
)
def test_nested_test_runner_config_is_protected(path):
    r = classify_change(path, Role.FRONTEND_ENGINEER, ["backend/**", "frontend/**"], CFG)
    assert (r.decision, r.category) == ("denied", "test_config")


def pa(aid, role="backend_engineer", deps=(), scope=("backend/**",), acs=()):
    return PlannedAssignment(
        assignment_id=aid,
        role=role,
        title=aid,
        description="d",
        dependencies=list(deps),
        allowed_paths=list(scope),
        acceptance_criteria=list(acs),
    )


def test_dag_rejects_cycles_missing_duplicates_and_roles():
    v = validate_assignment_graph([pa("A", deps=["B"]), pa("B", deps=["A"])], CFG)
    assert any("circular" in e for e in v.errors)
    v = validate_assignment_graph([pa("A", deps=["Z"])], CFG)
    assert any("nonexistent assignment Z" in e for e in v.errors)
    v = validate_assignment_graph([pa("A"), pa("A")], CFG)
    assert any("duplicate" in e for e in v.errors)
    v = validate_assignment_graph([pa("A", role="organizer")], CFG)
    assert any("invalid role" in e for e in v.errors)
    v = validate_assignment_graph([pa("A", deps=["A"])], CFG)
    assert any("itself" in e for e in v.errors)
    v = validate_assignment_graph([pa("A", acs=["AC-99"])], CFG, known_criteria={"AC-01"})
    assert any("AC-99" in e for e in v.errors)


def test_dag_scope_validation():
    v = validate_assignment_graph([pa("A", scope=["**/*.py"])], CFG)
    assert v.ok and v.scope_exceptions  # needs human approval
    v = validate_assignment_graph([pa("A", scope=[".ai-team/**"])], CFG)
    assert any("protected" in e for e in v.errors)
    v = validate_assignment_graph([pa("A", scope=["../x/**"])], CFG)
    assert any("escapes" in e for e in v.errors)
    v = validate_assignment_graph([pa("Q", role="qa_reviewer", scope=["backend/**"])], CFG)
    assert any("independent test paths" in e for e in v.errors)


def test_dag_valid_order():
    v = validate_assignment_graph([pa("C", deps=["A", "B"]), pa("A"), pa("B", deps=["A"])], CFG)
    assert v.ok and v.order == ["A", "B", "C"]


def test_security_triggers():
    assert security_review_reasons(CFG, ticket=Ticket(title="Add CSV export of customer data"))
    assert security_review_reasons(CFG, ticket=Ticket(title="x", labels=["security"]))
    assert security_review_reasons(CFG, changed_files=["backend/auth/login.py"])
    assert security_review_reasons(CFG, sensitive_areas=["payments"])
    assert not security_review_reasons(
        CFG, ticket=Ticket(title="Change button colour"), changed_files=["frontend/app.css"]
    )


# ---------------------------------------------------------------- readiness

C1, C2 = "a" * 40, "b" * 40
H = "hash"


def check(cid, status, commit=C1, h=H, phase="verification", failed=(), total=None):
    return CheckResult(
        run_id="r",
        check_id=cid,
        kind="unit",
        command="x",
        commit_sha=commit,
        config_hash=h,
        phase=phase,
        status=status,
        started_at="t",
        finished_at="t",
        duration_seconds=0,
        failed_tests=list(failed),
        tests_total=total,
    )


def finding(**kw):
    base = dict(
        run_id="r",
        finding_id="REV-001",
        reviewer=Role.QA_REVIEWER,
        reviewed_commit=C1,
        severity=Severity.HIGH,
        category="x",
        description="d",
        evidence="e",
        recommended_action="r",
        blocking=True,
        confidence="confirmed",
    )
    return Finding(**(base | kw))


def approval(kind):
    return Approval(
        approval_id=kind,
        run_id="r",
        kind=ApprovalKind(kind),
        subject_version=1,
        summary="s",
        status=ApprovalStatus.APPROVED,
        responder="human:test",
    )


def inp(**kw):
    base = dict(
        config=CFG,
        config_hash=H,
        integrated_commit=C1,
        base_commit=C2,
        assignments=[
            Assignment(
                run_id="r",
                assignment_id="A",
                role=Role.BACKEND_ENGINEER,
                title="t",
                description="d",
                plan_version=1,
                status=AssignmentStatus.COMPLETED,
                result_commit=C1,
            )
        ],
        checks=[
            check("unit", CheckStatus.PASSED),
            check("independent-tests", CheckStatus.PASSED),
            check("independent-security-tests", CheckStatus.PASSED),
        ],
        baseline_checks=[],
        findings=[],
        approvals=[approval("requirements"), approval("plan")],
        required_approval_kinds=["requirements", "plan"],
        security_required=False,
        reviews_done={"qa_reviewer": C1},
        requirements_approved_version=1,
        requirements_current_version=1,
        plan_approved_version=1,
        plan_current_version=1,
    )
    return ReadinessInput(**(base | kw))


def test_ready_when_all_evidence_present():
    r = evaluate_readiness(inp())
    assert r.ready, r.blockers


@pytest.mark.parametrize(
    "status", [CheckStatus.FAILED, CheckStatus.SKIPPED, CheckStatus.NOT_RUN, CheckStatus.EXECUTION_ERROR]
)
def test_non_passing_required_checks_block(status):
    r = evaluate_readiness(inp(checks=[check("unit", status), check("independent-tests", CheckStatus.PASSED)]))
    assert not r.ready and any("unit" in b for b in r.blockers)


def test_missing_check_blocks():
    r = evaluate_readiness(inp(checks=[check("unit", CheckStatus.PASSED)]))
    assert any("independent-tests" in b for b in r.blockers)


def test_stale_results_from_other_commit_or_config_do_not_count():
    stale = [check("unit", CheckStatus.PASSED, commit=C2), check("independent-tests", CheckStatus.PASSED, commit=C2)]
    assert not evaluate_readiness(inp(checks=stale)).ready
    other_cfg = [
        check("unit", CheckStatus.PASSED, h="other"),
        check("independent-tests", CheckStatus.PASSED, h="other"),
    ]
    assert not evaluate_readiness(inp(checks=other_cfg)).ready


def test_reviews_findings_and_approvals_gate_readiness():
    assert not evaluate_readiness(inp(security_required=True)).ready
    assert evaluate_readiness(
        inp(security_required=True, reviews_done={"qa_reviewer": C1, "security_engineer": C1})
    ).ready
    assert not evaluate_readiness(inp(reviews_done={"qa_reviewer": C2})).ready
    assert not evaluate_readiness(inp(findings=[finding()])).ready
    assert evaluate_readiness(inp(findings=[finding(confidence="suspected")])).ready
    assert evaluate_readiness(inp(findings=[finding(severity=Severity.LOW, blocking=False)])).ready
    assert not evaluate_readiness(inp(approvals=[approval("requirements")])).ready
    assert not evaluate_readiness(inp(plan_current_version=2)).ready
    failed_assignment = [
        Assignment(
            run_id="r",
            assignment_id="A",
            role=Role.BACKEND_ENGINEER,
            title="t",
            description="d",
            plan_version=1,
            status=AssignmentStatus.FAILED,
        )
    ]
    assert not evaluate_readiness(inp(assignments=failed_assignment)).ready


def test_out_of_scope_or_protected_integrated_changes_block():
    r = evaluate_readiness(inp(integrated_files=["backend/a.py", "frontend/b.js"], integrated_scope=["backend/**"]))
    assert any("outside approved scopes" in b for b in r.blockers)
    r = evaluate_readiness(inp(integrated_files=[".ai-team/config.yaml"], integrated_scope=["**"]))
    assert any("protected" in b for b in r.blockers)


def test_baseline_failures_only_tolerated_by_explicit_policy_and_same_tests():
    cfg = parse_config(
        {
            **BASE_CONFIG,
            "verification": {"commands": [{"id": "unit", "command": "x", "allow_baseline_failures": True}]},
        }
    )
    ind = [check("independent-tests", CheckStatus.PASSED), check("independent-security-tests", CheckStatus.PASSED)]
    base = [check("unit", CheckStatus.FAILED, commit=C2, phase="baseline", failed=["t::old"], total=5)]
    same = inp(
        config=cfg, checks=[check("unit", CheckStatus.FAILED, failed=["t::old"], total=5), *ind], baseline_checks=base
    )
    assert evaluate_readiness(same).ready
    new_failure = inp(
        config=cfg,
        checks=[check("unit", CheckStatus.FAILED, failed=["t::old", "t::new"], total=6), *ind],
        baseline_checks=base,
    )
    assert not evaluate_readiness(new_failure).ready
    not_allowed = inp(
        checks=[check("unit", CheckStatus.FAILED, failed=["t::old"], total=5), *ind],
        baseline_checks=base,
    )
    assert not evaluate_readiness(not_allowed).ready
    # Exit-code results cannot show that the failures are the same ones: never tolerated.
    exit_code_base = [check("unit", CheckStatus.FAILED, commit=C2, phase="baseline")]
    exit_code = inp(config=cfg, checks=[check("unit", CheckStatus.FAILED), *ind], baseline_checks=exit_code_base)
    assert not evaluate_readiness(exit_code).ready


def test_security_tests_written_but_never_executed_block():
    cfg = parse_config({**BASE_CONFIG, "tests": {**BASE_CONFIG["tests"], "independent_security_test_command": None}})
    sec = Assignment(
        run_id="r",
        assignment_id="SEC-TESTS",
        role=Role.SECURITY_ENGINEER,
        kind="security_tests",
        title="t",
        description="d",
        plan_version=1,
        status=AssignmentStatus.COMPLETED,
        result_commit=C1,
        modified_files=["tests/security/test_x.py"],
    )
    r = evaluate_readiness(inp(config=cfg, assignments=[*inp().assignments, sec]))
    assert any("security tests were written but are never executed" in b for b in r.blockers)


def test_missing_independent_test_command_blocks():
    cfg = parse_config({**BASE_CONFIG, "tests": {"qa_test_paths": ["tests/qa/**"]}})
    r = evaluate_readiness(inp(config=cfg))
    assert any("independent_test_command is not configured" in b for b in r.blockers)


def test_tampered_state_and_superseded_integration_block():
    assert "run state tampered" in evaluate_readiness(inp(integrity_errors=["hash mismatch"])).blockers[0]
    old = Assignment(
        run_id="r",
        assignment_id="OLD",
        role=Role.BACKEND_ENGINEER,
        title="t",
        description="d",
        plan_version=1,
        status=AssignmentStatus.SUPERSEDED,
    )
    r = evaluate_readiness(inp(assignments=[*inp().assignments, old], integrated_assignments=["A", "OLD"]))
    assert r.blockers == ["integrated assignment OLD belongs to a superseded plan"]
    stale = inp(plan_approved_version=2, plan_current_version=2, integrated_assignments=["A"])
    assert any("belongs to plan v1" in b for b in evaluate_readiness(stale).blockers)


def test_finding_without_evidence_is_never_blocking():
    assert not finding_is_blocking(finding(evidence=""), CFG)
    assert finding_is_blocking(finding(), CFG)


def test_literal_directory_patterns_cover_their_contents():
    # Regression (live run): qa_test_paths ["backend/tests/qa"] denied every QA test file.
    assert glob_match("backend/tests/qa/test_x.py", "backend/tests/qa")
    assert glob_match("backend/tests/qa", "backend/tests/qa")
    assert not glob_match("backend/tests/qa_other/x.py", "backend/tests/qa")
    r = classify_change(
        "backend/tests/qa/test_x.py",
        Role.QA_REVIEWER,
        ["backend/tests/qa"],
        parse_config({**BASE_CONFIG, "tests": {**BASE_CONFIG["tests"], "qa_test_paths": ["backend/tests/qa"]}}),
    )
    assert r.decision == "allowed"
    # containment stays conservative for literal (possibly directory) scopes
    assert pattern_within("backend/api", ["backend/**"])
    assert pattern_within("backend/app.py", ["backend/app.py"])
    assert not pattern_within("backend/tests", ["backend/tests/*.py"])
