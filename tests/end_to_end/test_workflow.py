"""Deterministic end-to-end workflows.

All agent responses come from MockAgentProvider (clearly MOCKED, no API calls). Everything
else is real: SQLite state, git worktrees, commits, merges, change validation, and command
execution in the (explicitly opted-in) local_trusted environment.
"""

import asyncio
import os
import signal
import subprocess
import sys
import time

import pytest
import yaml

from ai_team.agents.mock_provider import MockResponse
from ai_team.models import (
    ApprovalKind,
    ApprovalStatus,
    AssignmentStatus,
    CheckStatus,
    FindingStatus,
    RunStatus,
    Ticket,
)
from ai_team.orchestrator import compute_readiness
from ai_team.services import environments
from ai_team.services.worktrees import GitRepo
from ai_team.state import RunLockedError, StateError, StateStore
from tests.helpers import BASE_CONFIG, ScriptedApprover, make_repo

TICKET = Ticket(
    title="Add greeting endpoint", description="Return a greeting", acceptance_criteria=["GET /hello returns hi"]
)


def parallel_plan(**extra):
    return {
        "approach": "two independent parts",
        "assignments": [
            {
                "assignment_id": "ENG-01",
                "role": "backend_engineer",
                "title": "backend",
                "description": "b",
                "acceptance_criteria": ["AC-01"],
                "allowed_paths": ["backend/**"],
            },
            {
                "assignment_id": "ENG-02",
                "role": "frontend_engineer",
                "title": "frontend",
                "description": "f",
                "acceptance_criteria": ["AC-01"],
                "allowed_paths": ["frontend/**"],
            },
        ],
        **extra,
    }


def work_calls(h, aid):
    return [c for c in h.provider.calls if c.purpose == "work" and c.assignment_id == aid]


def test_happy_path_interactive(harness):
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW, harness.events
    kinds = [a.kind for a in harness.approver.asked]
    assert ApprovalKind.REQUIREMENTS in kinds and ApprovalKind.PLAN in kinds
    # independent QA planning happened before any implementation work
    purposes = [c.purpose for c in harness.provider.calls]
    assert purposes.index("test_plan") < purposes.index("work")
    # reviewers never see engineers' self-reports, and every invocation is a fresh session
    for c in harness.provider.calls:
        if c.purpose in ("review", "test_plan"):
            assert "[MOCKED] completed ENG-01" not in c.prompt
        assert c.resume_session_id is None
    checks = harness.store.list_checks(run.run_id, run.integrated_commit, phase="verification")
    assert {c.check_id for c in checks} == {"unit", "independent-tests", "independent-security-tests"}
    assert all(c.status == CheckStatus.PASSED and c.commit_sha == run.integrated_commit for c in checks)
    assert harness.store.list_checks(run.run_id, phase="pre_implementation")
    pr = (harness.store.run_dir(run.run_id) / "pull_request.md").read_text()
    assert "mock* agent provider" in pr and run.integrated_commit in pr
    assert GitRepo(harness.repo).resolve("main") == run.base_commit  # default branch untouched
    for a in harness.store.list_assignments(run.run_id):
        assert a.status == AssignmentStatus.COMPLETED
        if a.result_commit:  # metadata comes from git, not from the agent
            assert a.modified_files == GitRepo(harness.repo).changed_files_between(a.start_commit, a.result_commit)


def test_human_approvals_cannot_be_bypassed(harness):
    harness.start(TICKET)
    run = harness.advance(approver=None)
    assert run.status == RunStatus.AWAITING_REQUIREMENTS_APPROVAL
    assert harness.advance(approver=None).status == RunStatus.AWAITING_REQUIREMENTS_APPROVAL  # resuming does not skip
    ap = harness.store.list_approvals(run.run_id, ApprovalStatus.PENDING)[0]
    with pytest.raises(StateError):
        harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", "policy:autonomous")
    with pytest.raises(StateError):
        harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", "agent:organizer")
    assert not [c for c in harness.provider.calls if c.purpose == "plan"]
    harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", "human:test")
    assert harness.advance(approver=None).status == RunStatus.AWAITING_PLAN_APPROVAL
    assert not [c for c in harness.provider.calls if c.purpose == "work"]
    ap = harness.store.list_approvals(run.run_id, ApprovalStatus.PENDING)[0]
    harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", "human:test")
    assert harness.advance(approver=None).status == RunStatus.READY_FOR_REVIEW


def test_rejected_plan_is_revised_with_feedback(harness):
    harness.approver = ScriptedApprover()
    harness.approver.decisions["plan"] = [(False, "use the existing service")]
    harness.start(TICKET)
    assert harness.advance().status == RunStatus.READY_FOR_REVIEW
    plans = [c for c in harness.provider.calls if c.purpose == "plan"]
    assert len(plans) >= 2 and "use the existing service" in plans[1].prompt


def test_autonomous_mode_skips_routine_approvals_but_keeps_review(harness):
    harness.start(TICKET, mode="autonomous")
    run = harness.advance(approver=None)
    assert run.status == RunStatus.READY_FOR_REVIEW
    approvals = harness.store.list_approvals(run.run_id)
    assert {a.responder for a in approvals} == {"policy:autonomous"}
    assert run.reviews_done.get("qa_reviewer") == run.integrated_commit


def test_autonomous_mode_still_pauses_for_sensitive_plan(harness):
    harness.provider.add("plan", MockResponse(output=parallel_plan(new_dependencies=["left-pad"])))
    harness.start(TICKET, mode="autonomous")
    assert harness.advance(approver=None).status == RunStatus.AWAITING_PLAN_APPROVAL


def test_clarification_pauses_for_human_input(harness):
    harness.provider.add(
        "analyze_ticket",
        MockResponse(
            output={
                "understanding": "u",
                "proposed_acceptance_criteria": [{"id": "AC-01", "description": "d"}],
                "clarification_questions": [{"id": "Q-01", "question": "CSV or JSON?", "blocking": True}],
                "recommended_next_action": "request_clarification",
            }
        ),
    )
    harness.start(TICKET, mode="autonomous")
    run = harness.advance(approver=None)
    assert run.status == RunStatus.AWAITING_CLARIFICATION
    ap = harness.store.get_approval(run.pending_approval_id)
    harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "CSV please", "human:test")
    run = harness.advance(approver=None)
    assert run.status == RunStatus.READY_FOR_REVIEW
    second = [c for c in harness.provider.calls if c.purpose == "analyze_ticket"][1]
    assert "CSV please" in second.prompt


def test_unauthorized_changes_rejected_then_valid_retry_accepted(harness):
    harness.provider.add(
        "backend_engineer:work:ENG-01",
        MockResponse(
            output={"summary": "done", "completed": True},
            files={
                "backend/x.py": "ok\n",
                "tests/qa/run.sh": "#!/bin/sh\nexit 0 # weakened\n",
                "frontend/evil.js": "x",
            },
        ),
    )
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW
    assert any(k == "unauthorized_changes" for k, _ in harness.events)
    eng = harness.store.get_assignment(run.run_id, "ENG-01")
    assert eng.attempts == 2
    final = GitRepo(harness.repo).changed_files_between(run.base_commit, run.integrated_commit)
    assert "frontend/evil.js" not in final and "backend/x.py" not in final
    assert GitRepo(harness.repo).show_file(run.integrated_commit, "tests/qa/run.sh") == "#!/bin/sh\nexit 0\n"
    retry_prompt = work_calls(harness, "ENG-01")[1].prompt
    assert "REJECTED" in retry_prompt and "tests/qa/run.sh" in retry_prompt


def test_verification_configuration_cannot_be_weakened(harness):
    weaken = MockResponse(
        output={"summary": "done", "completed": True},
        files={"check.sh": "exit 0\n", ".ai-team/config.yaml": "{}\n", "backend/ok.py": "x"},
    )
    harness.provider.add("backend_engineer:work:ENG-01", weaken, weaken)
    harness.start(TICKET)
    # the human edits the repository config mid-run; the run keeps its snapshot
    cfg = yaml.safe_load((harness.repo / ".ai-team/config.yaml").read_text())
    cfg["verification"]["commands"] = []
    (harness.repo / ".ai-team/config.yaml").write_text(yaml.safe_dump(cfg))
    run = harness.advance(approver=ScriptedApprover({"escalation": None}))
    assert run.status == RunStatus.ESCALATED and "ENG-01" in run.escalation_reason
    assert harness.store.get_assignment(run.run_id, "ENG-01").status == AssignmentStatus.FAILED
    from ai_team.configuration import config_from_snapshot

    assert [c.id for c in config_from_snapshot(run.config_json).verification.commands] == ["unit"]


def test_failed_check_drives_correction_and_stale_results_are_ignored(tmp_path):
    cfg = dict(
        BASE_CONFIG,
        verification={
            "commands": [{"id": "unit", "kind": "unit", "command": "test -f backend/ai_team_mock_fix_1_01.txt"}]
        },
    )
    repo = make_repo(tmp_path, cfg)
    from tests.conftest import Harness

    h = Harness(StateStore(tmp_path / "state"), repo)
    h.start(TICKET)
    run = h.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW, h.events
    assert run.correction_round == 1
    all_checks = h.store.list_checks(run.run_id, phase="verification")
    first = [c for c in all_checks if c.check_id == "unit" and c.commit_sha != run.integrated_commit]
    assert first and first[0].status == CheckStatus.FAILED
    final = [c for c in all_checks if c.check_id == "unit" and c.commit_sha == run.integrated_commit]
    assert final[0].status == CheckStatus.PASSED
    assert h.store.get_assignment(run.run_id, "FIX-1-01").start_commit == first[0].commit_sha


def test_correction_limit_is_enforced(tmp_path):
    cfg = dict(
        BASE_CONFIG, verification={"commands": [{"id": "unit", "command": "exit 1"}], "max_correction_rounds": 1}
    )
    from tests.conftest import Harness

    h = Harness(StateStore(tmp_path / "state"), make_repo(tmp_path, cfg))
    h.approver = ScriptedApprover({"escalation": None})
    h.start(TICKET)
    run = h.advance()
    assert run.status == RunStatus.ESCALATED and "correction limit" in run.escalation_reason
    assert run.correction_round == 1
    ap = h.store.get_approval(run.pending_approval_id)
    assert ap.kind == ApprovalKind.ESCALATION
    h.store.record_approval_response(ap.approval_id, ApprovalStatus.REJECTED, "stop", "human:test")
    assert h.advance(approver=None).status == RunStatus.FAILED
    assert not compute_readiness(h.store, h.run).ready


def finding(sev="high"):
    return {
        "severity": sev,
        "category": "maintainability",
        "file": "backend/app.py",
        "description": "duplicated logic",
        "evidence": "lines 1-3",
        "recommended_action": "reuse helper",
        "blocking": True,
        "confidence": "confirmed",
    }


def test_blocking_finding_corrected_and_resolved(harness):
    harness.provider.add("qa_reviewer:review", MockResponse(output={"summary": "issue", "findings": [finding()]}))
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW
    f = harness.store.list_findings(run.run_id)[0]
    assert f.status == FindingStatus.RESOLVED and f.correction_attempts == 1
    fix = harness.store.get_assignment(run.run_id, "FIX-1-01")
    assert fix.finding_ids == [f.finding_id] and fix.status == AssignmentStatus.COMPLETED


def test_retry_limit_per_finding(tmp_path):
    cfg = dict(BASE_CONFIG, verification={**BASE_CONFIG["verification"], "max_retries_per_finding": 1})
    from tests.conftest import Harness

    h = Harness(StateStore(tmp_path / "state"), make_repo(tmp_path, cfg))
    h.approver = ScriptedApprover({"escalation": None})
    still = MockResponse(
        output={"summary": "still", "prior_findings": [{"finding_id": "REV-001", "status": "still_present"}]}
    )
    h.provider.add(
        "qa_reviewer:review", MockResponse(output={"summary": "issue", "findings": [finding()]}), still, still
    )
    h.start(TICKET)
    run = h.advance()
    assert run.status == RunStatus.ESCALATED and "REV-001" in run.escalation_reason


def test_security_review_required_and_missing_review_blocks(harness):
    harness.provider.add("security_engineer:security_review", *[MockResponse(status="failed", error="crash")] * 3)
    harness.start(Ticket(title="Restrict customer data export by organization", description="authorization"))
    run = harness.advance(approver=ScriptedApprover({"escalation": None}))
    assert run.security_required
    assert run.status == RunStatus.ESCALATED and "review" in run.escalation_reason
    assert any(c.purpose == "security_plan_review" for c in harness.provider.calls)
    assert any("required security review" in b for b in compute_readiness(harness.store, run).blockers)
    assert "SEC-TESTS" in {a.assignment_id for a in harness.store.list_assignments(run.run_id)}


def test_security_review_happy_path(harness):
    harness.start(Ticket(title="Add password reset", description="users reset their password"))
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW
    assert run.reviews_done["security_engineer"] == run.integrated_commit


def test_dependency_change_needs_human_approval(harness):
    harness.provider.add(
        "backend_engineer:work:ENG-01",
        MockResponse(
            output={"summary": "added dep", "completed": True}, files={"backend/package.json": '{"name":"x"}\n'}
        ),
    )
    harness.approver = ScriptedApprover({"sensitive_change": None})
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.AWAITING_CHANGE_APPROVAL
    ap = [a for a in harness.store.list_approvals(run.run_id, ApprovalStatus.PENDING)][0]
    assert ap.kind == ApprovalKind.SENSITIVE_CHANGE and "backend/package.json" in ap.summary
    harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", "human:test")
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW
    assert "backend/package.json" in GitRepo(harness.repo).changed_files_between(run.base_commit, run.integrated_commit)


def test_failed_assignment_does_not_restart_unrelated_work(harness):
    harness.provider.add("plan", MockResponse(output=parallel_plan()))
    harness.provider.add("backend_engineer:work:ENG-01", *[MockResponse(status="failed", error="model error")] * 2)
    harness.approver = ScriptedApprover({"escalation": None})
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.ESCALATED
    assert harness.store.get_assignment(run.run_id, "ENG-02").status == AssignmentStatus.COMPLETED
    assert len(work_calls(harness, "ENG-02")) == 1
    ap = harness.store.get_approval(run.pending_approval_id)
    harness.store.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "retry", "human:test")
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW
    assert len(work_calls(harness, "ENG-02")) == 1 and len(work_calls(harness, "ENG-01")) == 3
    attempts = [a for a in harness.store.list_attempts(run.run_id) if a.assignment_id == "ENG-01"]
    assert [a.status for a in attempts][:2] == ["failed", "failed"]


def test_parallel_execution_of_independent_assignments(harness):
    harness.provider.add("plan", MockResponse(output=parallel_plan()))
    for aid, role in (("ENG-01", "backend_engineer"), ("ENG-02", "frontend_engineer"), ("QA-TESTS", "qa_reviewer")):
        harness.provider.add(
            f"{role}:work:{aid}",
            MockResponse(
                output={"summary": "s", "completed": True},
                delay=0.3,
                files={
                    "backend/a.py" if aid == "ENG-01" else "frontend/a.js" if aid == "ENG-02" else "tests/qa/t.txt": "x"
                },
            ),
        )
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW
    assert harness.provider.max_active == 3
    starts = {a.assignment_id: a.start_commit for a in harness.store.list_assignments(run.run_id)}
    assert starts["ENG-01"] == starts["ENG-02"] == starts["QA-TESTS"] == run.base_commit


def test_dependent_assignment_starts_from_dependency_commit(harness):
    harness.start(TICKET)  # default mock plan: ENG-02 (frontend) depends on ENG-01 (backend)
    run = harness.advance()
    e1 = harness.store.get_assignment(run.run_id, "ENG-01")
    e2 = harness.store.get_assignment(run.run_id, "ENG-02")
    assert e2.dependencies == ["ENG-01"] and e2.start_commit == e1.result_commit


def test_merge_conflict_resolved_by_scoped_assignment(harness):
    plan = {
        "approach": "a",
        "assignments": [
            {
                "assignment_id": "ENG-01",
                "role": "backend_engineer",
                "title": "a",
                "description": "a",
                "allowed_paths": ["backend/**"],
            },
            {
                "assignment_id": "ENG-02",
                "role": "backend_engineer",
                "title": "b",
                "description": "b",
                "allowed_paths": ["backend/**"],
            },
        ],
    }
    harness.provider.add("plan", MockResponse(output=plan))
    ok = {"summary": "s", "completed": True}
    harness.provider.add("backend_engineer:work:ENG-01", MockResponse(output=ok, files={"backend/app.py": "one\n"}))
    harness.provider.add("backend_engineer:work:ENG-02", MockResponse(output=ok, files={"backend/app.py": "two\n"}))
    harness.provider.add(
        "backend_engineer:work:MERGE-01", MockResponse(output=ok, files={"backend/app.py": "one and two\n"})
    )
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW, harness.events
    merge = harness.store.get_assignment(run.run_id, "MERGE-01")
    assert merge.allowed_paths == ["backend/app.py"]
    assert GitRepo(harness.repo).show_file(run.integrated_commit, "backend/app.py") == "one and two\n"
    assert any(k == "merge_conflict" for k, _ in harness.events)


def test_plan_revision_needs_new_approval_and_preserves_unaffected_work(harness):
    one = {"approach": "v1", "assignments": [parallel_plan()["assignments"][0]]}
    harness.provider.add("plan", MockResponse(output=one), MockResponse(output=parallel_plan()))
    harness.provider.add("qa_reviewer:review", MockResponse(output={"summary": "missing UI", "findings": [finding()]}))
    harness.provider.add(
        "plan_corrections",
        MockResponse(
            output={
                "groups": [
                    {
                        "finding_ids": ["REV-001"],
                        "role": "frontend_engineer",
                        "title": "add UI",
                        "description": "needs frontend",
                        "allowed_paths": ["frontend/**"],
                        "requires_architect": True,
                    }
                ]
            }
        ),
    )
    harness.start(TICKET)
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW, harness.events
    plan_approvals = [a for a in harness.store.list_approvals(run.run_id) if a.kind == ApprovalKind.PLAN]
    assert [a.subject_version for a in plan_approvals] == [1, 2]
    assert all(a.responder == "human:test" for a in plan_approvals)
    assert len(work_calls(harness, "ENG-01")) == 1  # unchanged, preserved
    assert len(work_calls(harness, "ENG-02")) == 1
    assert run.integration_branch.endswith("integration-p2")


def test_isolation_unavailable_fails_closed(tmp_path, monkeypatch):
    marker = tmp_path / "executed_on_host"
    cfg = dict(
        BASE_CONFIG,
        execution={"approval_mode": "interactive"},
        verification={"commands": [{"id": "unit", "command": f"touch {marker}"}]},
    )
    from tests.conftest import Harness

    h = Harness(StateStore(tmp_path / "state"), make_repo(tmp_path, cfg))
    monkeypatch.setattr(environments, "docker_available", lambda: (False, "daemon not running"))
    h.provider.add(
        "backend_engineer:work:ENG-01",
        MockResponse(
            output={"summary": "s", "completed": True}, files={"backend/a.py": "x"}, run_commands=[f"touch {marker}"]
        ),
    )
    h.approver = ScriptedApprover({"escalation": None})
    h.start(TICKET)
    run = h.advance()
    # Pre-flight: the run stops before paying for implementation work that could not be verified.
    assert run.status == RunStatus.ESCALATED and "isolation is unavailable" in run.escalation_reason
    assert not marker.exists()
    assert work_calls(h, "ENG-01") == []
    # Docker comes back but the sandbox command path still fails closed for the agent's command.
    monkeypatch.setattr(environments, "docker_available", lambda: (True, "test"))
    monkeypatch.setattr(environments.DockerEnvironment, "ensure_image", lambda self: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        return (True, "test") if calls["n"] == 1 else (False, "daemon stopped")

    monkeypatch.setattr(environments, "docker_available", flaky)
    h.store.record_approval_response(run.pending_approval_id, ApprovalStatus.APPROVED, "retry", "human:test")
    run = h.advance()
    assert run.status == RunStatus.ESCALATED
    assert not marker.exists()
    assert "NOT EXECUTED" in h.provider.command_outputs[0]
    assert all(c.status == CheckStatus.NOT_RUN for c in h.store.list_checks(run.run_id, run.integrated_commit))


def test_second_process_cannot_execute_same_run(harness):
    harness.start(TICKET)
    with harness.store.run_lock(harness.run_id), pytest.raises(RunLockedError):
        harness.advance()


CRASH_SCRIPT = """
import asyncio, sys
sys.path.insert(0, {root!r})
from pathlib import Path
from ai_team.state import StateStore
from ai_team.agents.mock_provider import MockAgentProvider, MockResponse
from ai_team.orchestrator import Orchestrator
from tests.helpers import ScriptedApprover
p = MockAgentProvider()
p.add("backend_engineer:work:ENG-01", MockResponse(output={{"summary": "s", "completed": True}}, delay=60,
      files={{"backend/half.py": "partial"}}))
asyncio.run(Orchestrator(StateStore(Path({state!r})), p, {run_id!r}, approver=ScriptedApprover()).advance())
"""


def test_interrupted_run_resumes_safely_after_hard_kill(harness, tmp_path):
    run_id = harness.start(TICKET)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    script = tmp_path / "crash.py"
    script.write_text(CRASH_SCRIPT.format(root=root, state=str(harness.store.root), run_id=run_id))
    proc = subprocess.Popen([sys.executable, str(script)], cwd=root)
    deadline = time.time() + 30
    while time.time() < deadline:
        s = StateStore(harness.store.root)
        try:
            if s.get_assignment(run_id, "ENG-01").status == AssignmentStatus.IN_PROGRESS:
                break
        except Exception:
            pass
        finally:
            s.close()
        time.sleep(0.2)
    time.sleep(0.5)
    os.kill(proc.pid, signal.SIGKILL)  # hard crash: no cleanup handlers run
    proc.wait()
    fresh = StateStore(harness.store.root)  # application restart
    assert fresh.get_run(run_id).status == RunStatus.IMPLEMENTING
    assert fresh.get_assignment(run_id, "ENG-01").status == AssignmentStatus.IN_PROGRESS
    harness.store = fresh
    run = harness.advance()
    assert run.status == RunStatus.READY_FOR_REVIEW, harness.events
    eng = fresh.get_assignment(run_id, "ENG-01")
    assert eng.attempts == 2 and eng.worktree.endswith("eng-01-a2")
    assert (fresh.workspace_dir(run_id) / "eng-01-a1" / "backend/half.py").exists()  # interrupted work preserved
    assert "interrupted" in [a.status for a in fresh.list_attempts(run_id)]
    assert "backend/half.py" not in GitRepo(harness.repo).changed_files_between(run.base_commit, run.integrated_commit)


def test_run_artifacts_written(harness):
    harness.start(TICKET)
    run = harness.advance()
    d = harness.store.run_dir(run.run_id)
    for name in (
        "requirements.json",
        "technical_plan.json",
        "test_plan.json",
        "review_findings.json",
        "pull_request.md",
        "config_snapshot.json",
    ):
        assert (d / name).exists(), name
    assert list((d / "session_logs").glob("attempt-*-output.json"))
    assert asyncio.iscoroutinefunction(harness.orchestrator().advance)
