"""Unit regressions for evaluation findings: tool guard, sandbox argv, check classification,
configuration defaults, budget accounting and CLI validation."""

import asyncio
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ai_team.agents.mock_provider import MockAgentProvider
from ai_team.agents.provider import AgentResult
from ai_team.agents.runner import AgentRunner
from ai_team.cli import app
from ai_team.configuration import TeamConfig, VerificationCommand, parse_config
from ai_team.models import CheckStatus, Role, Ticket
from ai_team.orchestrator import create_run
from ai_team.services.environments import DockerEnvironment, IsolationUnavailableError
from ai_team.services.onboarding import RepositoryFacts, independent_command
from ai_team.services.permissions import ToolGuard
from ai_team.services.verification import classify
from ai_team.state import StateStore
from tests.helpers import BASE_CONFIG, make_repo

CFG = parse_config(BASE_CONFIG)


# --------------------------------------------------------------------------- EVAL-011 tool guard


def guard(root: Path) -> ToolGuard:
    return ToolGuard(root.resolve(), Role.BACKEND_ENGINEER, ["backend/**"], CFG, True, {"Read", "Glob", "Grep", "Edit"})


@pytest.mark.parametrize(
    "tool,inp",
    [
        ("Glob", {"pattern": "/Users/*/.ssh/*"}),
        ("Glob", {"pattern": "../../**/state.db"}),
        ("Glob", {"pattern": "~/.aws/*"}),
        ("Read", {"file_path": "~/.ssh/id_rsa"}),
        ("Grep", {"pattern": "secret", "glob": "../**/*.env"}),
        ("Grep", {"pattern": "x", "path": "~"}),
        ("Read", {"file_path": "backend/a.py", "target": "/etc/passwd"}),
    ],
)
def test_guard_denies_escapes_without_a_path_key(tmp_path, tool, inp):
    assert guard(tmp_path).decide(tool, inp) is not None


@pytest.mark.parametrize(
    "tool,inp",
    [
        ("Glob", {"pattern": "backend/**/*.py"}),
        ("Grep", {"pattern": "/api/v1/..", "glob": "*.py"}),
        ("Read", {"file_path": "backend/a.py", "offset": 10}),
        ("Edit", {"file_path": "backend/a.py", "old_string": "../x", "new_string": "/abs"}),
    ],
)
def test_guard_allows_ordinary_inputs(tmp_path, tool, inp):
    assert guard(tmp_path).decide(tool, inp) is None


# --------------------------------------------------------------------------- EVAL-014 / EVAL-007 sandbox


def test_docker_socket_check_inspects_mounts_not_the_command(tmp_path):
    env = DockerEnvironment(parse_config({}))
    argv = env.build_argv("echo docker.sock", tmp_path, network=False, container_name="c")
    assert argv[-1] == "echo docker.sock"
    sock = parse_config({"execution": {"env": {"X": "1"}}})
    bad = DockerEnvironment(sock)
    bad_workdir = tmp_path / "var" / "run" / "docker.sock"
    bad_workdir.mkdir(parents=True)
    with pytest.raises(IsolationUnavailableError, match="Docker socket"):
        bad.build_argv("true", bad_workdir, network=False, container_name="c")


def test_container_start_failure_is_an_execution_error():
    cmd = VerificationCommand(id="unit", command="true")
    assert classify(cmd, 125, False, None, start_error=True)[0] == CheckStatus.EXECUTION_ERROR
    assert classify(cmd, 1, False, None)[0] == CheckStatus.FAILED


@pytest.mark.parametrize(
    "output",
    [
        "sh: 1: python: not found",
        "/bin/sh: ruff: command not found",
        "make: .venv/bin/python: No such file or directory\nmake: *** [test] Error 127",
        "/usr/bin/env: 'node': No such file or directory",
        "/usr/local/bin/python: No module named pytest",
        "browserType.launch: Executable doesn't exist at /tmp/home/.cache/ms-playwright/chromium-1187/chrome",
    ],
)
def test_missing_toolchain_is_an_environment_gap_not_a_failure(output):
    status, detail = classify(VerificationCommand(id="unit", command="make test"), 2, False, None, output=output)
    assert status == CheckStatus.EXECUTION_ERROR and "environment gap" in detail


def test_real_test_failure_output_stays_a_failure():
    out = "E   AssertionError: expected 'not found' page\nFAILED tests/test_x.py::test_404"
    assert (
        classify(VerificationCommand(id="unit", command="pytest"), 1, False, None, output=out)[0] == CheckStatus.FAILED
    )


# --------------------------------------------------------------------------- configuration


def test_agent_commands_on_host_need_explicit_opt_in():
    assert not CFG.execution.agent_commands_allowed()
    on = parse_config({**BASE_CONFIG, "execution": {**BASE_CONFIG["execution"], "allow_agent_commands_on_host": True}})
    assert on.execution.agent_commands_allowed()
    assert parse_config({}).execution.agent_commands_allowed()  # docker


def test_pytest_independent_tests_use_junit_results():
    cfg = parse_config({**BASE_CONFIG, "tests": {**BASE_CONFIG["tests"], "independent_test_command": "pytest -q t"}})
    ind = {c.id: c for c in cfg.effective_verification_commands()}["independent-tests"]
    assert ind.result_format == "junit" and ind.junit_path == ".ai-team-results/independent-tests.xml"
    assert "PYTEST_ADDOPTS" in ind.command and ind.command.rstrip().endswith("pytest -q t\n}")
    other = {c.id: c for c in CFG.effective_verification_commands()}["independent-tests"]
    assert other.result_format == "exit_code"  # not pytest: exit code (documented limitation)


def test_test_runner_config_defaults_cover_nested_files():
    paths = TeamConfig().tests.test_config_paths
    assert all(p.startswith("**/") for p in paths)
    assert "**/vite.config.*" in paths


def test_onboarding_proposes_independent_commands_for_nested_projects():
    facts = RepositoryFacts(python_projects={"backend": ".venv/bin/python"}, js_test_runners={"frontend": "vitest"})
    assert (
        independent_command(facts, ["backend/tests/ai_team_qa/**"])
        == "cd backend && .venv/bin/python -m pytest -q tests/ai_team_qa"
    )
    assert independent_command(facts, ["frontend/src/ai_team_qa/**"]) == "cd frontend && npx vitest run src/ai_team_qa"
    assert independent_command(facts, ["docs/qa/**"]) is None


# --------------------------------------------------------------------------- EVAL-012 budget


class _Provider:
    def __init__(self, name, result):
        self.name, self.result = name, result

    async def run(self, req):
        return self.result


def _runner(tmp_path, provider):
    store = StateStore(tmp_path / "state")
    run = create_run(store, make_repo(tmp_path), Ticket(title="t", description="d"))
    return store, run.run_id, AgentRunner(store, provider, CFG, run.run_id)


def test_unknown_cost_is_charged_at_the_reserved_budget(tmp_path):
    store, rid, runner = _runner(tmp_path, _Provider("claude", AgentResult(status="timeout", error="timed out")))
    asyncio.run(runner.invoke(Role.ORGANIZER, "analyze_ticket", "x", tmp_path))
    assert store.get_run(rid).total_cost_usd == CFG.agents.max_budget_usd_per_invocation
    att = store.list_attempts(rid)[-1]
    assert att.cost_estimated and att.cost_usd == CFG.agents.max_budget_usd_per_invocation


def test_mock_provider_costs_are_not_estimated(tmp_path):
    store, rid, runner = _runner(tmp_path, MockAgentProvider(use_defaults=False))
    asyncio.run(runner.invoke(Role.ORGANIZER, "analyze_ticket", "x", tmp_path))
    assert store.get_run(rid).total_cost_usd == 0.0


# --------------------------------------------------------------------------- EVAL-019 CLI


def test_run_reports_a_non_repository_clearly(tmp_path):
    ticket = tmp_path / "t.yaml"
    ticket.write_text("title: x\ndescription: y\n")
    (tmp_path / "plain").mkdir()
    r = CliRunner().invoke(
        app,
        ["run", "--repo", str(tmp_path / "plain"), "--ticket-file", str(ticket), "--state-dir", str(tmp_path / "s")],
    )
    assert r.exit_code != 0 and "not a git repository" in r.output
    assert "onboard" not in r.output


def test_injected_junit_with_a_failing_second_runner_is_a_failure():
    from ai_team.services.verification import JUnitSummary

    cfg = parse_config(
        {
            **BASE_CONFIG,
            "tests": {**BASE_CONFIG["tests"], "independent_test_command": "pytest -q a && npx vitest run b"},
        }
    )
    ind = {c.id: c for c in cfg.effective_verification_commands()}["independent-tests"]
    status, detail = classify(ind, 1, False, JUnitSummary(total=3))
    assert status == CheckStatus.FAILED and "another part" in detail
    own = VerificationCommand(id="u", command="x", result_format="junit", junit_path="r.xml")
    assert classify(own, 1, False, JUnitSummary(total=3))[0] == CheckStatus.EXECUTION_ERROR
