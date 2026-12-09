import asyncio

import pytest

from ai_team.agents.mock_provider import MockAgentProvider, MockResponse
from ai_team.agents.registry import RegistryError
from ai_team.agents.runner import AgentRunner, LimitReachedError
from ai_team.configuration import parse_config
from ai_team.models import Role, RunRecord, Ticket
from ai_team.state import StateStore
from tests.helpers import BASE_CONFIG


def mk(tmp_path, **limits):
    cfg = parse_config({**BASE_CONFIG, "limits": limits} if limits else BASE_CONFIG)
    s = StateStore(tmp_path / "s")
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
    return s, cfg


def test_invalid_structured_output_is_not_success(tmp_path):
    s, cfg = mk(tmp_path)
    p = MockAgentProvider({"analyze_ticket": [MockResponse(output={"understanding": "x"})]})  # missing fields
    res = asyncio.run(AgentRunner(s, p, cfg, "r").invoke(Role.ORGANIZER, "analyze_ticket", "p", tmp_path))
    assert res.status == "invalid_output" and not res.ok
    att = s.list_attempts("r")[-1]
    assert att.status == "invalid_output" and att.error


def test_execution_failures_and_costs_are_persisted(tmp_path):
    s, cfg = mk(tmp_path)
    p = MockAgentProvider({"analyze_ticket": [MockResponse(status="failed", error="api overloaded", cost_usd=0.5)]})
    asyncio.run(AgentRunner(s, p, cfg, "r").invoke(Role.ORGANIZER, "analyze_ticket", "p", tmp_path))
    att = s.list_attempts("r")[-1]
    assert att.status == "failed" and "overloaded" in att.error and att.cost_usd == 0.5
    assert s.get_run("r").total_cost_usd == 0.5 and s.get_run("r").agent_invocations == 1


def test_spending_limit_enforced(tmp_path):
    s, cfg = mk(tmp_path, max_total_cost_usd=1.0)
    p = MockAgentProvider({"analyze_ticket": [MockResponse(output=None, status="failed", cost_usd=0.97)]})
    r = AgentRunner(s, p, cfg, "r")
    asyncio.run(r.invoke(Role.ORGANIZER, "analyze_ticket", "p", tmp_path))
    with pytest.raises(LimitReachedError, match="spending limit"):
        asyncio.run(r.invoke(Role.ORGANIZER, "analyze_ticket", "p", tmp_path))


def test_per_invocation_budget_is_capped_by_remaining_total(tmp_path):
    s, cfg = mk(tmp_path, max_total_cost_usd=1.0)
    p = MockAgentProvider()
    asyncio.run(
        AgentRunner(s, p, cfg, "r").invoke(
            Role.ORGANIZER, "analyze_ticket", "p", tmp_path, context={"ticket": {"title": "t"}}
        )
    )
    assert p.calls[-1].max_budget_usd <= 1.0


def test_invocation_limit_enforced(tmp_path):
    s, cfg = mk(tmp_path, max_agent_invocations=1)
    r = AgentRunner(s, MockAgentProvider(), cfg, "r")
    asyncio.run(r.invoke(Role.ORGANIZER, "analyze_ticket", "p", tmp_path, context={"ticket": {"title": "t"}}))
    with pytest.raises(LimitReachedError, match="invocations"):
        asyncio.run(r.invoke(Role.ORGANIZER, "analyze_ticket", "p", tmp_path))


def test_roles_cannot_perform_other_roles_work(tmp_path):
    s, cfg = mk(tmp_path)
    r = AgentRunner(s, MockAgentProvider(), cfg, "r")
    with pytest.raises(RegistryError):
        asyncio.run(r.invoke(Role.ORGANIZER, "work", "p", tmp_path))
    with pytest.raises(RegistryError):
        asyncio.run(r.invoke(Role.QA_REVIEWER, "plan", "p", tmp_path))


def test_reviewers_and_planners_get_read_only_tools(tmp_path):
    s, cfg = mk(tmp_path)
    p = MockAgentProvider()
    r = AgentRunner(s, p, cfg, "r")
    asyncio.run(r.invoke(Role.QA_REVIEWER, "review", "p", tmp_path))
    asyncio.run(r.invoke(Role.ARCHITECT, "plan", "p", tmp_path, context={"scopes": {"backend": ["b/**"]}}))
    for call in p.calls:
        assert not call.writable and set(call.tools) == {"Read", "Glob", "Grep"}
        assert "Bash" not in call.tools
