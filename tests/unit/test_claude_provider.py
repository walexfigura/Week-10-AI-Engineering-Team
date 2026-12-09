"""Tests for the Claude provider's configuration and guards. No API calls are made."""

import asyncio
import os
import subprocess

from ai_team.agents.claude_provider import ClaudeAgentProvider, ensure_shim, filter_env
from ai_team.agents.provider import AgentRequest, inline_schema
from ai_team.configuration import parse_config
from ai_team.models import ReviewReport, Role, TechnicalPlan, WorkReport
from ai_team.services.permissions import ToolGuard
from tests.helpers import BASE_CONFIG

CFG = parse_config(BASE_CONFIG)


def _req(tmp_path, **kw):
    base = dict(
        role=Role.BACKEND_ENGINEER,
        purpose="work",
        prompt="p",
        system_prompt="s",
        cwd=tmp_path,
        output_model=WorkReport,
        config=CFG,
        tools=["Read", "Glob", "Grep", "Edit", "Write", "Bash"],
        writable=True,
        allowed_paths=["backend/**"],
        max_turns=5,
        max_budget_usd=1.0,
    )
    return AgentRequest(**(base | kw))


def test_options_use_verified_sdk_fields_and_remove_shell(tmp_path):
    async def runner(cmd: str) -> str:
        return "ok"

    provider = ClaudeAgentProvider(tmp_path / "state")
    req = _req(tmp_path, command_runner=runner)
    guard = ToolGuard(tmp_path, req.role, req.allowed_paths, CFG, True, set())
    opts = provider.build_options(req, guard)
    assert "Bash" not in opts.tools and "Bash" in opts.disallowed_tools
    assert "WebFetch" in opts.disallowed_tools and "Task" in opts.disallowed_tools
    assert opts.permission_mode == "dontAsk"
    assert opts.setting_sources == [] and opts.strict_mcp_config is True
    assert opts.output_format["type"] == "json_schema" and "properties" in opts.output_format["schema"]
    assert opts.max_turns == 5 and opts.max_budget_usd == 1.0
    assert "mcp__ai_team__run_command" in opts.allowed_tools and "ai_team" in opts.mcp_servers
    assert opts.cwd == str(tmp_path)
    assert os.path.basename(str(opts.cli_path)).startswith("claude-shim-")
    assert opts.env["HOME"].endswith("agent-home")
    assert "PreToolUse" in opts.hooks


def test_schemas_are_inlined():
    for model in (TechnicalPlan, ReviewReport, WorkReport):
        text = str(inline_schema(model))
        assert "$ref" not in text and "$defs" not in text


def test_env_filter_withholds_host_credentials():
    env = {
        "ANTHROPIC_API_KEY": "k",
        "PATH": "/bin",
        "GH_TOKEN": "g",
        "GITHUB_TOKEN": "g",
        "SSH_AUTH_SOCK": "/s",
        "AWS_SECRET_ACCESS_KEY": "a",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "DATABASE_URL": "postgres://prod",
    }
    out = filter_env(env, passthrough=[])
    assert set(out) == {"ANTHROPIC_API_KEY", "PATH", "CLAUDE_CODE_USE_BEDROCK"}
    assert "AWS_REGION" in filter_env({"AWS_REGION": "x"}, ["AWS_REGION"])


def test_shim_scrubs_environment_when_executed(tmp_path):
    fake_cli = tmp_path / "fake-claude"
    fake_cli.write_text("#!/bin/sh\nenv\n")
    fake_cli.chmod(0o755)
    shim = ensure_shim(tmp_path / "state", [], real_cli=str(fake_cli))
    env = {
        "PATH": os.environ["PATH"],
        "ANTHROPIC_API_KEY": "sk-ant-test",
        "GH_TOKEN": "ghp_secret",
        "SSH_AUTH_SOCK": "/tmp/s",
        "HOME": str(tmp_path),
    }
    out = subprocess.run([str(shim), "--version"], env=env, capture_output=True, text=True, check=True).stdout
    assert "ANTHROPIC_API_KEY=sk-ant-test" in out
    assert "GH_TOKEN" not in out and "SSH_AUTH_SOCK" not in out


def _decide(tmp_path, tool, inp, role=Role.BACKEND_ENGINEER, writable=True):
    g = ToolGuard(tmp_path.resolve(), role, ["backend/**"], CFG, writable, {"Read", "Glob", "Grep", "Edit", "Write"})
    return g.decide(tool, inp)


def test_tool_guard(tmp_path):
    (tmp_path / "backend").mkdir()
    assert _decide(tmp_path, "Read", {"file_path": str(tmp_path / "backend/a.py")}) is None
    assert "outside" in _decide(tmp_path, "Read", {"file_path": "/etc/passwd"})
    assert "outside" in _decide(tmp_path, "Read", {"file_path": "../../etc/passwd"})
    assert "outside" in _decide(tmp_path, "Read", {"file_path": os.path.expanduser("~/.ssh/id_rsa")})
    assert "git metadata" in _decide(tmp_path, "Read", {"file_path": ".git/config"})
    assert _decide(tmp_path, "Edit", {"file_path": "backend/a.py"}) is None
    assert "outside the assignment" in _decide(tmp_path, "Edit", {"file_path": "frontend/a.js"})
    assert "independent" in _decide(tmp_path, "Write", {"file_path": "tests/qa/test_x.py"})
    assert "not available" in _decide(tmp_path, "Bash", {"command": "cat ~/.ssh/id_rsa"})
    assert "may not modify" in _decide(
        tmp_path, "Edit", {"file_path": "backend/a.py"}, role=Role.ARCHITECT, writable=False
    )
    os.symlink("/etc", tmp_path / "backend" / "escape")
    assert "outside" in _decide(tmp_path, "Read", {"file_path": "backend/escape/passwd"})


def test_guard_hook_returns_sdk_deny_shape(tmp_path):
    g = ToolGuard(tmp_path, Role.BACKEND_ENGINEER, ["backend/**"], CFG, True, {"Read"})
    out = asyncio.run(g.pre_tool_use_hook({"tool_name": "Read", "tool_input": {"file_path": "/etc/hosts"}}, "id", None))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert g.denials
    assert asyncio.run(g.pre_tool_use_hook({"tool_name": "Read", "tool_input": {"file_path": "x"}}, "id", None)) == {}


def test_guard_lets_the_structured_output_tool_through(tmp_path):
    """Regression (first live call): the guard denied StructuredOutput, so no invocation could succeed."""
    provider = ClaudeAgentProvider(tmp_path / "state")
    req = _req(tmp_path, role=Role.ORGANIZER, purpose="analyze_ticket", tools=["Read", "Glob", "Grep"], writable=False)
    guard = ToolGuard(tmp_path, req.role, [], CFG, False, set())
    opts = provider.build_options(req, guard)
    assert "StructuredOutput" in opts.allowed_tools
    assert guard.decide("StructuredOutput", {"understanding": "x", "proposed_acceptance_criteria": []}) is None
    assert guard.decide("Write", {"file_path": "a.py", "content": "x"}) is not None
    assert guard.decide("Bash", {"command": "env"}) is not None
