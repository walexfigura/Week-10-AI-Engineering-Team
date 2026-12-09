"""SQLite-backed persistent state, kept outside the target repository.

Layout (default ``~/.ai-team``, override with ``AI_TEAM_STATE_DIR`` or ``--state-dir``)::

    state.db
    runs/<run-id>/            requirements.json, technical_plan.json, test_plan.json,
                              review_findings.json, verification_results/, session_logs/,
                              pull_request.md, config_snapshot.json, context/
    workspaces/<run-id>/      git worktrees (override with AI_TEAM_WORKSPACES_DIR to keep them
                              outside the state directory)
    agent-home/               isolated HOME for the agent CLI process

Records are stored as validated Pydantic JSON in a ``data`` column, with the columns
needed for querying and for safe concurrent updates broken out.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ai_team.models import (
    Approval,
    ApprovalStatus,
    Assignment,
    AttemptRecord,
    CheckResult,
    Finding,
    RunRecord,
    RunStatus,
    utcnow,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS repositories (path TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, repo_path TEXT NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    run_id TEXT NOT NULL, kind TEXT NOT NULL, version INTEGER NOT NULL,
    created_at TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (run_id, kind, version));
CREATE TABLE IF NOT EXISTS assignments (
    run_id TEXT NOT NULL, assignment_id TEXT NOT NULL, status TEXT NOT NULL,
    data TEXT NOT NULL, PRIMARY KEY (run_id, assignment_id));
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, assignment_id TEXT,
    status TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY, run_id TEXT, kind TEXT NOT NULL, status TEXT NOT NULL,
    data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, check_id TEXT NOT NULL,
    commit_sha TEXT NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS findings (
    run_id TEXT NOT NULL, finding_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY (run_id, finding_id));
CREATE TABLE IF NOT EXISTS test_cases (
    run_id TEXT NOT NULL, test_case_id TEXT NOT NULL, plan_version INTEGER NOT NULL,
    data TEXT NOT NULL, PRIMARY KEY (run_id, test_case_id));
CREATE TABLE IF NOT EXISTS workspaces (
    run_id TEXT NOT NULL, name TEXT NOT NULL, path TEXT NOT NULL, branch TEXT,
    base_commit TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, name));
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts TEXT NOT NULL, type TEXT NOT NULL,
    message TEXT NOT NULL, data TEXT);
CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_checks_run ON checks(run_id, commit_sha);
"""


class RunLockedError(RuntimeError):
    pass


class StateError(RuntimeError):
    pass


def default_state_dir() -> Path:
    env = os.environ.get("AI_TEAM_STATE_DIR")
    return Path(env).expanduser() if env else Path.home() / ".ai-team"


def new_run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)


class StateStore:
    def __init__(self, state_dir: Path | None = None, workspaces_dir: Path | None = None):
        self.root = (state_dir or default_state_dir()).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        for sub in ("runs", "workspaces", "onboarding"):
            (self.root / sub).mkdir(exist_ok=True)
        self.db_path = self.root / "state.db"
        override = workspaces_dir or os.environ.get("AI_TEAM_WORKSPACES_DIR")
        #: Where git worktrees are created. Keeping them outside the state directory means code
        #: running in a worktree cannot find the database by walking up from its working
        #: directory. Defence in depth only: under local_trusted a host process can still reach
        #: any file your user can (see docs/security-model.md).
        self.workspaces_root = Path(override).expanduser().resolve() if override else self.root / "workspaces"
        self.workspaces_root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.workspaces_root, 0o700)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        os.chmod(self.db_path, 0o600)
        self._depth = 0

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------ transactions

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Transaction (re-entrant). BEGIN IMMEDIATE serialises writers across processes."""
        if self._depth:
            self._depth += 1
            try:
                yield self._conn
            finally:
                self._depth -= 1
            return
        self._conn.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")
        finally:
            self._depth = 0

    # ------------------------------------------------------------------ paths

    def run_dir(self, run_id: str) -> Path:
        d = self.root / "runs" / run_id
        for sub in ("", "verification_results", "session_logs", "context"):
            (d / sub).mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        return d

    def workspace_dir(self, run_id: str) -> Path:
        d = self.workspaces_root / run_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def write_artifact(self, run_id: str, name: str, content: str | dict | list) -> Path:
        path = self.run_dir(run_id) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content, indent=2, default=str)
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    # ------------------------------------------------------------------ locking

    @contextlib.contextmanager
    def run_lock(self, run_id: str) -> Iterator[None]:
        """Exclusive per-run lock; released automatically if the process dies."""
        path = self.run_dir(run_id) / "run.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RunLockedError(f"run {run_id} is already being executed by another ai-team process") from None
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # ------------------------------------------------------------------ runs

    def create_run(self, run: RunRecord) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO runs(run_id, repo_path, status, created_at, updated_at, data) VALUES (?,?,?,?,?,?)",
                (run.run_id, run.repo_path, run.status.value, run.created_at, run.updated_at, run.model_dump_json()),
            )
        self.run_dir(run.run_id)

    def get_run(self, run_id: str) -> RunRecord:
        row = self._conn.execute("SELECT data FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise StateError(f"unknown run {run_id}")
        return RunRecord.model_validate_json(row["data"])

    def save_run(self, run: RunRecord) -> RunRecord:
        run.updated_at = utcnow()
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET status=?, updated_at=?, data=? WHERE run_id=?",
                (run.status.value, run.updated_at, run.model_dump_json(), run.run_id),
            )
        return run

    def update_run(self, run_id: str, **changes: Any) -> RunRecord:
        with self.tx():
            run = self.get_run(run_id)
            run = run.model_copy(update=changes)
            RunRecord.model_validate(run.model_dump())  # re-validate
            return self.save_run(run)

    def set_status(self, run_id: str, status: RunStatus, message: str = "", **changes: Any) -> RunRecord:
        with self.tx():
            run = self.update_run(run_id, status=status, **changes)
            self.add_event(run_id, "status", message or f"run status → {status.value}", {"status": status.value})
        return run

    def list_runs(self, repo_path: str | None = None) -> list[RunRecord]:
        q, args = "SELECT data FROM runs", ()
        if repo_path:
            q, args = q + " WHERE repo_path=?", (repo_path,)
        rows = self._conn.execute(q + " ORDER BY created_at DESC", args).fetchall()
        return [RunRecord.model_validate_json(r["data"]) for r in rows]

    # ------------------------------------------------------------------ documents (versioned)

    def put_document(self, run_id: str, kind: str, version: int, data: dict) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO documents(run_id, kind, version, created_at, data) VALUES (?,?,?,?,?)",
                (run_id, kind, version, utcnow(), json.dumps(data)),
            )

    def get_document(self, run_id: str, kind: str, version: int | None = None) -> dict | None:
        if version is None:
            row = self._conn.execute(
                "SELECT data FROM documents WHERE run_id=? AND kind=? ORDER BY version DESC LIMIT 1",
                (run_id, kind),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT data FROM documents WHERE run_id=? AND kind=? AND version=?", (run_id, kind, version)
            ).fetchone()
        return json.loads(row["data"]) if row else None

    def latest_version(self, run_id: str, kind: str) -> int:
        row = self._conn.execute(
            "SELECT MAX(version) AS v FROM documents WHERE run_id=? AND kind=?", (run_id, kind)
        ).fetchone()
        return int(row["v"] or 0)

    # ------------------------------------------------------------------ assignments

    def put_assignment(self, a: Assignment) -> Assignment:
        a.updated_at = utcnow()
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO assignments(run_id, assignment_id, status, data) VALUES (?,?,?,?)",
                (a.run_id, a.assignment_id, a.status.value, a.model_dump_json()),
            )
        return a

    def get_assignment(self, run_id: str, assignment_id: str) -> Assignment:
        row = self._conn.execute(
            "SELECT data FROM assignments WHERE run_id=? AND assignment_id=?", (run_id, assignment_id)
        ).fetchone()
        if row is None:
            raise StateError(f"unknown assignment {assignment_id} in run {run_id}")
        return Assignment.model_validate_json(row["data"])

    def update_assignment(self, run_id: str, assignment_id: str, **changes: Any) -> Assignment:
        with self.tx():
            a = self.get_assignment(run_id, assignment_id).model_copy(update=changes)
            return self.put_assignment(Assignment.model_validate(a.model_dump()))

    def list_assignments(self, run_id: str) -> list[Assignment]:
        rows = self._conn.execute("SELECT data FROM assignments WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
        return [Assignment.model_validate_json(r["data"]) for r in rows]

    # ------------------------------------------------------------------ attempts

    def start_attempt(self, rec: AttemptRecord) -> AttemptRecord:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO attempts(run_id, assignment_id, status, data) VALUES (?,?,?,?)",
                (rec.run_id, rec.assignment_id, rec.status, rec.model_dump_json()),
            )
            rec.attempt_id = cur.lastrowid
            c.execute("UPDATE attempts SET data=? WHERE attempt_id=?", (rec.model_dump_json(), rec.attempt_id))
        return rec

    def finish_attempt(self, rec: AttemptRecord) -> None:
        rec.finished_at = rec.finished_at or utcnow()
        with self.tx() as c:
            c.execute(
                "UPDATE attempts SET status=?, data=? WHERE attempt_id=?",
                (rec.status, rec.model_dump_json(), rec.attempt_id),
            )

    def list_attempts(self, run_id: str | None) -> list[AttemptRecord]:
        """Attempts of a run; ``None`` lists invocations made outside a run (e.g. onboarding)."""
        rows = self._conn.execute(
            "SELECT data FROM attempts WHERE run_id IS ? ORDER BY attempt_id", (run_id,)
        ).fetchall()
        return [AttemptRecord.model_validate_json(r["data"]) for r in rows]

    # ------------------------------------------------------------------ approvals

    def create_approval(self, ap: Approval) -> Approval:
        with self.tx() as c:
            c.execute(
                "INSERT INTO approvals(approval_id, run_id, kind, status, data) VALUES (?,?,?,?,?)",
                (ap.approval_id, ap.run_id, ap.kind.value, ap.status.value, ap.model_dump_json()),
            )
            self.add_event(
                ap.run_id, "approval_requested", f"{ap.kind.value}: {ap.summary}", {"approval_id": ap.approval_id}
            )
        return ap

    def get_approval(self, approval_id: str) -> Approval:
        row = self._conn.execute("SELECT data FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if row is None:
            raise StateError(f"unknown approval {approval_id}")
        return Approval.model_validate_json(row["data"])

    def record_approval_response(
        self, approval_id: str, status: ApprovalStatus, response: str, responder: str
    ) -> Approval:
        """Persist a decision. Only `human:*` responders may resolve human checkpoints."""
        if status == ApprovalStatus.PENDING:
            raise StateError("a response must approve or reject")
        with self.tx() as c:
            ap = self.get_approval(approval_id)
            if ap.status != ApprovalStatus.PENDING:
                raise StateError(f"approval {approval_id} was already {ap.status.value}")
            if ap.requires_human and not responder.startswith("human:"):
                raise StateError(f"approval {approval_id} requires a human decision")
            ap.status, ap.response, ap.responder, ap.responded_at = status, response, responder, utcnow()
            c.execute(
                "UPDATE approvals SET status=?, data=? WHERE approval_id=?",
                (ap.status.value, ap.model_dump_json(), approval_id),
            )
            self.add_event(
                ap.run_id,
                "approval_resolved",
                f"{ap.kind.value} {status.value} by {responder}",
                {"approval_id": approval_id},
            )
        return ap

    def list_approvals(self, run_id: str | None = None, status: ApprovalStatus | None = None) -> list[Approval]:
        q, args = "SELECT data FROM approvals WHERE 1=1", []
        if run_id is not None:
            q += " AND run_id=?"
            args.append(run_id)
        if status is not None:
            q += " AND status=?"
            args.append(status.value)
        rows = self._conn.execute(q + " ORDER BY rowid", args).fetchall()
        return [Approval.model_validate_json(r["data"]) for r in rows]

    def new_approval_id(self, run_id: str | None, kind: str) -> str:
        prefix = (run_id or "onb")[-6:]
        return f"APR-{prefix}-{kind[:4].upper()}-{secrets.token_hex(4)}"

    # ------------------------------------------------------------------ checks

    def add_check(self, res: CheckResult) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO checks(run_id, check_id, commit_sha, phase, status, data) VALUES (?,?,?,?,?,?)",
                (res.run_id, res.check_id, res.commit_sha, res.phase, res.status.value, res.model_dump_json()),
            )

    def list_checks(
        self, run_id: str | None, commit_sha: str | None = None, phase: str | None = None
    ) -> list[CheckResult]:
        q, args = "SELECT data FROM checks WHERE run_id IS ?", [run_id]
        if commit_sha:
            q += " AND commit_sha=?"
            args.append(commit_sha)
        if phase:
            q += " AND phase=?"
            args.append(phase)
        rows = self._conn.execute(q + " ORDER BY id", args).fetchall()
        return [CheckResult.model_validate_json(r["data"]) for r in rows]

    # ------------------------------------------------------------------ findings

    def put_finding(self, f: Finding) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO findings(run_id, finding_id, status, data) VALUES (?,?,?,?)",
                (f.run_id, f.finding_id, f.status.value, f.model_dump_json()),
            )

    def list_findings(self, run_id: str) -> list[Finding]:
        rows = self._conn.execute("SELECT data FROM findings WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
        return [Finding.model_validate_json(r["data"]) for r in rows]

    def next_finding_id(self, run_id: str) -> str:
        row = self._conn.execute("SELECT COUNT(*) AS n FROM findings WHERE run_id=?", (run_id,)).fetchone()
        return f"REV-{int(row['n']) + 1:03d}"

    # ------------------------------------------------------------------ test cases

    def put_test_case(self, run_id: str, plan_version: int, data: dict) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO test_cases(run_id, test_case_id, plan_version, data) VALUES (?,?,?,?)",
                (run_id, data["test_case_id"], plan_version, json.dumps(data)),
            )

    def list_test_cases(self, run_id: str) -> list[dict]:
        rows = self._conn.execute("SELECT data FROM test_cases WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    # ------------------------------------------------------------------ workspaces

    def put_workspace(
        self, run_id: str, name: str, path: str, branch: str | None, base_commit: str | None, status: str
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO workspaces(run_id, name, path, branch, base_commit, status, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, name, path, branch, base_commit, status, utcnow()),
            )

    def list_workspaces(self, run_id: str) -> list[dict]:
        rows = self._conn.execute("SELECT * FROM workspaces WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ events

    def add_event(self, run_id: str | None, type_: str, message: str, data: dict | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO events(run_id, ts, type, message, data) VALUES (?,?,?,?,?)",
                (run_id, utcnow(), type_, message, json.dumps(data or {}, default=str)),
            )

    def list_events(self, run_id: str, limit: int = 200) -> list[dict]:
        rows = self._conn.execute(
            "SELECT ts, type, message, data FROM events WHERE run_id=? ORDER BY id DESC LIMIT ?", (run_id, limit)
        ).fetchall()
        return [dict(r) | {"data": json.loads(r["data"] or "{}")} for r in reversed(rows)]

    # ------------------------------------------------------------------ repositories

    def put_repository(self, path: str, data: dict) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO repositories(path, data, updated_at) VALUES (?,?,?)",
                (path, json.dumps(data), utcnow()),
            )

    def get_repository(self, path: str) -> dict | None:
        row = self._conn.execute("SELECT data FROM repositories WHERE path=?", (path,)).fetchone()
        return json.loads(row["data"]) if row else None
