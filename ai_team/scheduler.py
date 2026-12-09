"""Asynchronous dependency-based scheduler.

Readiness is computed from persisted assignment state, never by an LLM. The scheduler is
event-driven (``asyncio.wait(FIRST_COMPLETED)``), so it does not poll.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ai_team.agents.runner import LimitReachedError
from ai_team.models import Assignment, AssignmentStatus
from ai_team.policies import dependencies_satisfied, dependency_failed
from ai_team.state import StateStore

Executor = Callable[[Assignment], Awaitable[None]]


@dataclass
class SchedulerOutcome:
    completed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)
    limit_reason: str | None = None
    deadline_reached: bool = False
    max_observed_concurrency: int = 0

    @property
    def all_completed(self) -> bool:
        return not (self.failed or self.blocked or self.pending)


class Scheduler:
    def __init__(
        self,
        store: StateStore,
        run_id: str,
        execute: Executor,
        *,
        max_concurrent: int,
        deadline: datetime | None = None,
        only: set[str] | None = None,
    ):
        self.store = store
        self.run_id = run_id
        self.execute = execute
        self.max_concurrent = max_concurrent
        self.deadline = deadline
        self.only = only

    def _load(self) -> dict[str, Assignment]:
        return {a.assignment_id: a for a in self.store.list_assignments(self.run_id)}

    def _promote(self, by_id: dict[str, Assignment]) -> None:
        for a in by_id.values():
            if self.only is not None and a.assignment_id not in self.only:
                continue
            if a.status in (AssignmentStatus.PENDING, AssignmentStatus.READY):
                reason = dependency_failed(a, by_id)
                if reason:
                    by_id[a.assignment_id] = self.store.update_assignment(
                        self.run_id, a.assignment_id, status=AssignmentStatus.BLOCKED, blockers=[reason]
                    )
                    self.store.add_event(self.run_id, "assignment_blocked", f"{a.assignment_id} blocked: {reason}")
                elif a.status == AssignmentStatus.PENDING and dependencies_satisfied(a, by_id):
                    by_id[a.assignment_id] = self.store.update_assignment(
                        self.run_id, a.assignment_id, status=AssignmentStatus.READY
                    )

    async def run(self) -> SchedulerOutcome:
        outcome = SchedulerOutcome()
        running: dict[asyncio.Task, str] = {}
        stop = False
        try:
            while True:
                by_id = self._load()
                self._promote(by_id)
                if not stop:
                    ready = [
                        a
                        for a in by_id.values()
                        if a.status == AssignmentStatus.READY
                        and a.assignment_id not in running.values()
                        and (self.only is None or a.assignment_id in self.only)
                    ]
                    for a in ready:
                        if len(running) >= self.max_concurrent:
                            break
                        a = self.store.update_assignment(
                            self.run_id, a.assignment_id, status=AssignmentStatus.IN_PROGRESS
                        )
                        self.store.add_event(
                            self.run_id, "assignment_started", f"{a.assignment_id} ({a.role.value}) started"
                        )
                        task = asyncio.create_task(self.execute(a), name=a.assignment_id)
                        running[task] = a.assignment_id
                    outcome.max_observed_concurrency = max(outcome.max_observed_concurrency, len(running))
                if not running:
                    break
                timeout = None
                if self.deadline is not None:
                    timeout = max(0.0, (self.deadline - datetime.now(UTC)).total_seconds())
                done, _ = await asyncio.wait(running, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:  # deadline
                    outcome.deadline_reached = True
                    outcome.limit_reason = "run deadline reached"
                    await self._cancel_all(running)
                    break
                for task in done:
                    aid = running.pop(task)
                    exc = task.exception() if not task.cancelled() else None
                    if isinstance(exc, LimitReachedError):
                        stop = True
                        outcome.limit_reason = str(exc)
                        self.store.update_assignment(
                            self.run_id, aid, status=AssignmentStatus.PENDING, error=f"not started: {exc}"
                        )
                    elif exc is not None:
                        self.store.update_assignment(
                            self.run_id, aid, status=AssignmentStatus.FAILED, error=f"{type(exc).__name__}: {exc}"
                        )
                        self.store.add_event(self.run_id, "assignment_failed", f"{aid} crashed: {exc}")
                    else:
                        cur = self.store.get_assignment(self.run_id, aid)
                        if cur.status == AssignmentStatus.IN_PROGRESS:  # executor forgot to finalise
                            self.store.update_assignment(
                                self.run_id,
                                aid,
                                status=AssignmentStatus.FAILED,
                                error="executor finished without a final status",
                            )
        except asyncio.CancelledError:
            await self._cancel_all(running)
            raise
        for a in self._load().values():
            if self.only is not None and a.assignment_id not in self.only:
                continue
            if a.status == AssignmentStatus.SUPERSEDED:
                continue  # retired by a later approved plan; never scheduled or integrated
            {
                AssignmentStatus.COMPLETED: outcome.completed,
                AssignmentStatus.FAILED: outcome.failed,
                AssignmentStatus.BLOCKED: outcome.blocked,
            }.get(a.status, outcome.pending).append(a.assignment_id)
        return outcome

    async def _cancel_all(self, running: dict[asyncio.Task, str]) -> None:
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        for aid in running.values():
            self.store.update_assignment(
                self.run_id, aid, status=AssignmentStatus.PENDING, error="cancelled; will restart on resume"
            )
            self.store.add_event(self.run_id, "assignment_cancelled", f"{aid} cancelled")
        running.clear()
