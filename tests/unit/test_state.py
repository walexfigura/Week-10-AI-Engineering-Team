import subprocess
import sys

import pytest

from ai_team.models import Approval, ApprovalKind, ApprovalStatus, RunRecord, RunStatus, Ticket
from ai_team.state import RunLockedError, StateError, StateStore


def _run(store, run_id="r1"):
    rec = RunRecord(
        run_id=run_id,
        repo_path="/x",
        ticket=Ticket(title="t"),
        config_json="{}",
        config_hash="h",
        base_ref="main",
        base_commit="a" * 40,
    )
    store.create_run(rec)
    return rec


def test_state_survives_restart(tmp_path):
    s1 = StateStore(tmp_path)
    _run(s1)
    s1.set_status("r1", RunStatus.PLANNING, "planning")
    s1.close()
    s2 = StateStore(tmp_path)
    assert s2.get_run("r1").status == RunStatus.PLANNING
    assert any(e["type"] == "status" for e in s2.list_events("r1"))


def test_transactions_roll_back(tmp_path):
    s = StateStore(tmp_path)
    _run(s)
    with pytest.raises(RuntimeError), s.tx():
        s.update_run("r1", status=RunStatus.FAILED)
        raise RuntimeError("boom")
    assert s.get_run("r1").status == RunStatus.INTAKE


def test_run_lock_is_exclusive_within_and_across_processes(tmp_path):
    s = StateStore(tmp_path)
    _run(s)
    with s.run_lock("r1"):
        with pytest.raises(RunLockedError), s.run_lock("r1"):
            pass
        code = (
            "import sys; from ai_team.state import StateStore, RunLockedError\n"
            f"s = StateStore(__import__('pathlib').Path({str(tmp_path)!r}))\n"
            "try:\n    s.run_lock('r1').__enter__()\nexcept RunLockedError:\n    sys.exit(3)\n"
        )
        assert subprocess.run([sys.executable, "-c", code]).returncode == 3
    with s.run_lock("r1"):  # released
        pass


def test_human_checkpoints_cannot_be_resolved_by_agents_or_policy(tmp_path):
    s = StateStore(tmp_path)
    _run(s)
    ap = s.create_approval(Approval(approval_id="A1", run_id="r1", kind=ApprovalKind.PLAN, summary="s"))
    for responder in ("policy:autonomous", "agent:organizer", "organizer"):
        with pytest.raises(StateError, match="requires a human"):
            s.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", responder)
    s.record_approval_response(ap.approval_id, ApprovalStatus.APPROVED, "ok", "human:test")
    with pytest.raises(StateError, match="already"):
        s.record_approval_response(ap.approval_id, ApprovalStatus.REJECTED, "no", "human:test")
    got = s.get_approval("A1")
    assert got.responder == "human:test" and got.responded_at


def test_state_files_are_private(tmp_path):
    s = StateStore(tmp_path / "st")
    assert oct(s.root.stat().st_mode & 0o777) == "0o700"
    assert oct(s.db_path.stat().st_mode & 0o777) == "0o600"


def test_attempts_outside_a_run_can_be_listed(tmp_path):
    from ai_team.models import AttemptRecord, Role

    s = StateStore(tmp_path / "state")
    s.start_attempt(AttemptRecord(run_id=None, assignment_id=None, role=Role.ORGANIZER, purpose="analyze_ticket"))
    assert [a.purpose for a in s.list_attempts(None)] == ["analyze_ticket"]
