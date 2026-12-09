import asyncio
import json

from ai_team.agents.mock_provider import MockAgentProvider
from ai_team.configuration import load_repo_config
from ai_team.models import CheckStatus
from ai_team.services.environments import LocalTrustedEnvironment
from ai_team.services.onboarding import AGENTS_BEGIN, OnboardingService, discover, merge_agents_md
from ai_team.services.worktrees import GitRepo
from ai_team.state import StateStore
from tests.helpers import ScriptedApprover, make_repo

FILES = {
    "package.json": json.dumps({"scripts": {"test": "vitest", "lint": "eslint .", "build": "tsc"}}),
    "package-lock.json": "{}",
    "backend/pyproject.toml": "[tool.pytest.ini_options]\n[tool.ruff]\n",
    "backend/tests/test_app.py": "def test_x():\n    assert True\n",
    "frontend/src/App.tsx": "export default 1\n",
    "backend/auth/login.py": "def login(): ...\n",
    "AGENTS.md": "# Team rules\n\nAlways run the linter.\n",
    "CLAUDE.md": "Use tabs.\n",
}


def onboard(tmp_path, approver, files=FILES, repo=None, defaults=True):
    repo = repo or make_repo(tmp_path, config=False, files=files, defaults=defaults)
    store = StateStore(tmp_path / "state")
    from ai_team.configuration import parse_config

    env = LocalTrustedEnvironment(
        parse_config({"execution": {"isolation": "local_trusted", "isolated_environment_required": False}})
    )
    svc = OnboardingService(store, MockAgentProvider(), repo, approver=approver, environment=env)
    return repo, store, asyncio.run(svc.run())


def test_discovery_is_deterministic(tmp_path):
    repo = make_repo(tmp_path, config=False, files=FILES)
    f = discover(GitRepo(repo))
    ids = {c["id"]: c["command"] for c in f.candidate_commands}
    assert ids["root-test"] == "npm run test" and ids["backend-pytest"] == "cd backend && .venv/bin/python -m pytest -q"
    assert "npm ci" in f.setup_commands and "Python" in f.languages
    assert "frontend/**" in f.suggested_frontend_paths and "backend/**" in f.suggested_backend_paths
    assert "backend/auth/login.py" in f.sensitive_paths


def test_rejected_package_installs_nothing(tmp_path):
    repo, _, res = onboard(
        tmp_path, ScriptedApprover({"onboarding_commands": (False, "no"), "onboarding_package": (False, "no")})
    )
    assert not res.approved and not res.installed
    assert not (repo / ".ai-team").exists()
    assert (repo / "AGENTS.md").read_text() == FILES["AGENTS.md"]
    assert any("not executed" in g for g in res.gaps)
    assert not res.ready_for_autonomous


def test_approved_package_preserves_existing_instructions(tmp_path):
    repo, store, res = onboard(tmp_path, ScriptedApprover())
    assert res.approved and ".ai-team/config.yaml" in res.installed
    agents = (repo / "AGENTS.md").read_text()
    assert agents.startswith("# Team rules") and "Always run the linter." in agents and AGENTS_BEGIN in agents
    assert "CLAUDE.md" in agents
    assert (repo / "CLAUDE.md").read_text() == "Use tabs.\n"  # never modified
    cfg = load_repo_config(repo)
    assert cfg.scopes.backend == ["backend/**"] and cfg.verification.commands
    report = (repo / ".ai-team/baseline_test_report.md").read_text()
    assert "Baseline results" in report and "MOCKED" in report
    assert res.baseline and all(b.phase == "baseline" for b in res.baseline)
    # npm is likely unavailable / vitest missing: baseline failures are recorded, not hidden
    assert any(b.status != CheckStatus.PASSED for b in res.baseline) or res.ready_for_autonomous
    for name in (
        "architecture.md",
        "business_rules.md",
        "security_guidelines.md",
        "testing_strategy.md",
        "test_environment.md",
        "database_schema.md",
    ):
        assert (repo / ".ai-team" / name).exists()
    # re-onboarding merges the section instead of duplicating it
    merged = merge_agents_md(agents, "new section")
    assert merged.count(AGENTS_BEGIN) == 1 and "new section" in merged and "Always run the linter." in merged


def test_repository_without_tests_reports_gap(tmp_path):
    _, _, res = onboard(tmp_path, ScriptedApprover(), files={"README.md": "x"}, defaults=False)
    assert any("no automated tests" in g for g in res.gaps)
    assert not res.ready_for_autonomous


def test_invalid_target_rejected(tmp_path):
    import pytest

    from ai_team.services.onboarding import OnboardingError

    with pytest.raises(OnboardingError):
        OnboardingService(StateStore(tmp_path / "s"), MockAgentProvider(), tmp_path)
