"""Run the REAL bundled Claude Code CLI with our exact options against a black-holed API endpoint.

No request can leave the machine (ANTHROPIC_BASE_URL=http://127.0.0.1:9, dummy key, isolated
HOME), so this costs nothing. It verifies that the CLI accepts the options and that the
session it starts exposes exactly the intended tools – no Bash – with the in-process MCP
command tool connected and permission mode dontAsk. It does NOT verify model behaviour.
"""

import asyncio
import json

import pytest

from ai_team.agents.claude_provider import ClaudeAgentProvider, find_real_cli
from ai_team.agents.runner import AgentRunner
from ai_team.configuration import parse_config
from ai_team.models import Role
from ai_team.state import StateStore
from tests.helpers import BASE_CONFIG, make_repo


@pytest.fixture
def blackholed(monkeypatch):
    try:
        find_real_cli()
    except FileNotFoundError:
        pytest.skip("Claude Code CLI not available")
    import os

    for k in list(os.environ):
        if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE", "AWS_", "GOOGLE_")):
            monkeypatch.delenv(k)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-dummy-not-a-real-key")
    monkeypatch.setenv("GH_TOKEN", "ghp_must_not_reach_agent_0000000000000000")


def test_real_cli_session_exposes_only_intended_tools(tmp_path, blackholed):
    repo = make_repo(tmp_path)
    cfg = parse_config(
        {
            **BASE_CONFIG,
            "agents": {"provider": "claude", "max_turns_per_invocation": 2, "invocation_timeout_seconds": 30},
            # local_trusted disables agent commands unless explicitly allowed; this test checks the wiring.
            "execution": {**BASE_CONFIG["execution"], "allow_agent_commands_on_host": True},
        }
    )
    store = StateStore(tmp_path / "state")

    async def cmd(c: str) -> str:
        return "unused"

    res = asyncio.run(
        AgentRunner(store, ClaudeAgentProvider(store.root), cfg, None).invoke(
            Role.BACKEND_ENGINEER, "work", "say hi", repo, allowed_paths=["backend/**"], command_runner=cmd
        )
    )
    assert res.status in ("timeout", "failed")  # the API is unreachable by design
    log = next((store.root / "onboarding" / "session_logs").glob("*.jsonl"))
    events = [json.loads(line) for line in log.read_text().splitlines()]
    init = next(e for e in events if e["kind"] == "system" and e["subtype"] == "init")
    assert set(init["tools"]) == {
        "Read",
        "Glob",
        "Grep",
        "Edit",
        "Write",
        "StructuredOutput",
        "mcp__ai_team__run_command",
    }
    assert init["permission_mode"] == "dontAsk"
    assert init["mcp_servers"] == [{"name": "ai_team", "status": "connected", "source": "sdk"}]
    assert "ghp_must_not_reach_agent" not in log.read_text()
