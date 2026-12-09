"""LIVE test – makes a real, paid Claude call. Never runs by default.

Run explicitly:  ANTHROPIC_API_KEY=... pytest -m live tests/live -q
It performs one read-only Organizer analysis on a tiny temporary repository with a $0.50 cap.
"""

import asyncio
import os

import pytest

from ai_team.agents.claude_provider import ClaudeAgentProvider
from ai_team.agents.runner import AgentRunner
from ai_team.configuration import parse_config
from ai_team.models import Role, TicketAnalysis
from ai_team.state import StateStore
from tests.helpers import BASE_CONFIG, make_repo

pytestmark = pytest.mark.live


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY not set")
def test_live_organizer_structured_output(tmp_path):
    repo = make_repo(tmp_path)
    cfg = parse_config(
        {
            **BASE_CONFIG,
            "agents": {"provider": "claude", "max_budget_usd_per_invocation": 0.5, "max_turns_per_invocation": 8},
            "limits": {"max_total_cost_usd": 0.5},
        }
    )
    store = StateStore(tmp_path / "state")
    runner = AgentRunner(store, ClaudeAgentProvider(store.root), cfg, None)
    res = asyncio.run(
        runner.invoke(
            Role.ORGANIZER,
            "analyze_ticket",
            "Ticket: add a /hello endpoint to backend/app.py that returns 'hi'. Return the TicketAnalysis output.",
            repo,
        )
    )
    assert res.status == "succeeded", res.error
    assert isinstance(res.output, TicketAnalysis) and res.output.proposed_acceptance_criteria
    att = store.list_attempts(None)[-1]
    print("cost_usd", res.cost_usd, "turns", res.num_turns, "denials", res.tool_denials)
    assert att.status == "succeeded" and not att.cost_estimated
    assert att.cost_usd is not None and 0 < att.cost_usd <= 0.5
    assert not res.tool_denials, res.tool_denials
