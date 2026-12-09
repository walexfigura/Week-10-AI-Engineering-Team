import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

from ai_team.agents.runner import LimitReachedError
from ai_team.models import Assignment, AssignmentStatus, Role, RunRecord, Ticket
from ai_team.scheduler import Scheduler
from ai_team.state import StateStore


def setup(tmp_path, graph: dict[str, list[str]]):
    s = StateStore(tmp_path)
    s.create_run(
        RunRecord(
            run_id="r",
            repo_path="/x",
            ticket=Ticket(title="t"),
            config_json="{}",
            config_hash="h",
            base_ref="main",
            base_commit="a" * 40,
        )
    )
    for aid, deps in graph.items():
        s.put_assignment(
            Assignment(
                run_id="r",
                assignment_id=aid,
                role=Role.BACKEND_ENGINEER,
                title=aid,
                description="",
                dependencies=deps,
                plan_version=1,
            )
        )
    return s


class Exec:
    def __init__(self, store, fail=(), delay=0.05, raise_limit=()):
        self.store, self.fail, self.delay, self.raise_limit = store, set(fail), delay, set(raise_limit)
        self.active = self.max_active = 0
        self.order: list[str] = []
        self.calls: list[str] = []

    async def __call__(self, a: Assignment):
        self.calls.append(a.assignment_id)
        if a.assignment_id in self.raise_limit:
            raise LimitReachedError("budget")
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.active -= 1
        self.order.append(a.assignment_id)
        st = AssignmentStatus.FAILED if a.assignment_id in self.fail else AssignmentStatus.COMPLETED
        self.store.update_assignment("r", a.assignment_id, status=st)


def test_independent_assignments_run_concurrently_within_limit(tmp_path):
    s = setup(tmp_path, {f"A{i}": [] for i in range(5)})
    ex = Exec(s)
    out = asyncio.run(Scheduler(s, "r", ex, max_concurrent=2).run())
    assert ex.max_active == 2 and out.max_observed_concurrency == 2
    assert sorted(out.completed) == [f"A{i}" for i in range(5)]


def test_dependencies_respected(tmp_path):
    s = setup(tmp_path, {"A": [], "B": ["A"], "C": ["B"], "D": []})
    ex = Exec(s)
    asyncio.run(Scheduler(s, "r", ex, max_concurrent=4).run())
    assert ex.order.index("A") < ex.order.index("B") < ex.order.index("C")


def test_failure_blocks_only_dependents(tmp_path):
    s = setup(tmp_path, {"A": [], "B": ["A"], "C": []})
    ex = Exec(s, fail={"A"})
    out = asyncio.run(Scheduler(s, "r", ex, max_concurrent=2).run())
    assert out.failed == ["A"] and out.blocked == ["B"] and out.completed == ["C"]
    assert "B" not in ex.calls
    # a later scheduling pass does not restart completed or failed work
    ex2 = Exec(s)
    asyncio.run(Scheduler(s, "r", ex2, max_concurrent=2).run())
    assert ex2.calls == []


def test_deadline_cancels_running_work(tmp_path):
    s = setup(tmp_path, {"A": []})
    ex = Exec(s, delay=5)
    out = asyncio.run(
        Scheduler(s, "r", ex, max_concurrent=1, deadline=datetime.now(UTC) + timedelta(seconds=0.2)).run()
    )
    assert out.deadline_reached and s.get_assignment("r", "A").status == AssignmentStatus.PENDING


def test_limit_stops_new_launches(tmp_path):
    s = setup(tmp_path, {"A": [], "B": ["A"]})
    ex = Exec(s, raise_limit={"A"})
    out = asyncio.run(Scheduler(s, "r", ex, max_concurrent=1).run())
    assert out.limit_reason == "budget" and "B" not in ex.calls


def test_cancellation_marks_running_pending(tmp_path):
    s = setup(tmp_path, {"A": []})
    ex = Exec(s, delay=5)

    async def main():
        t = asyncio.create_task(Scheduler(s, "r", ex, max_concurrent=1).run())
        await asyncio.sleep(0.1)
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t

    asyncio.run(main())
    assert s.get_assignment("r", "A").status == AssignmentStatus.PENDING
