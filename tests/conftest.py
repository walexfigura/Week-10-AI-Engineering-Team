from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from ai_team.agents.mock_provider import MockAgentProvider
from ai_team.models import Ticket
from ai_team.orchestrator import Orchestrator, create_run
from ai_team.state import StateStore
from tests.helpers import BASE_CONFIG, ScriptedApprover, make_repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_repo(tmp_path)


@pytest.fixture
def store(tmp_path: Path) -> StateStore:
    s = StateStore(tmp_path / "state")
    yield s
    s.close()


@pytest.fixture
def ticket() -> Ticket:
    return Ticket(
        title="Add greeting endpoint", description="Return a greeting", acceptance_criteria=["GET /hello returns hi"]
    )


class Harness:
    def __init__(self, store: StateStore, repo: Path):
        self.store = store
        self.repo = repo
        self.provider = MockAgentProvider()
        self.approver = ScriptedApprover()
        self.events: list[tuple[str, str]] = []
        self.run_id: str | None = None

    def start(self, ticket: Ticket, **kw) -> str:
        self.run_id = create_run(self.store, self.repo, ticket, **kw).run_id
        return self.run_id

    def orchestrator(self, **kw) -> Orchestrator:
        kw.setdefault("approver", self.approver)
        return Orchestrator(
            self.store, self.provider, self.run_id, on_event=lambda k, m: self.events.append((k, m)), **kw
        )

    def advance(self, **kw):
        return asyncio.run(self.orchestrator(**kw).advance())

    @property
    def run(self):
        return self.store.get_run(self.run_id)


@pytest.fixture
def harness(store: StateStore, repo: Path) -> Harness:
    return Harness(store, repo)


__all__ = ["BASE_CONFIG"]
