import json

from typer.testing import CliRunner

from ai_team.cli import app
from tests.helpers import make_repo

runner = CliRunner()


def invoke(*args):
    return runner.invoke(app, list(args), catch_exceptions=False)


def test_doctor_json(tmp_path):
    r = invoke("doctor", "--json", "--state-dir", str(tmp_path / "s"))
    data = json.loads(r.stdout)
    assert {c["check"] for c in data["checks"]} >= {"python", "claude-agent-sdk", "git", "docker"}


def test_config_check(tmp_path):
    repo = make_repo(tmp_path)
    assert json.loads(invoke("config-check", "--repo", str(repo), "--json").stdout)["valid"]
    (repo / ".ai-team/config.yaml").write_text("permissions:\n  automatic_merge: true\n")
    r = invoke("config-check", "--repo", str(repo), "--json")
    assert r.exit_code == 1 and not json.loads(r.stdout)["valid"]


def test_mock_run_interactive_flow_via_cli(tmp_path):
    repo = make_repo(tmp_path)
    ticket = tmp_path / "t.yaml"
    ticket.write_text("title: Add greeting\ndescription: say hi\nacceptance_criteria:\n  - says hi\n")
    st = str(tmp_path / "s")
    r = invoke(
        "run", "--repo", str(repo), "--ticket-file", str(ticket), "--provider", "mock", "--state-dir", st, "--json"
    )
    data = json.loads(r.stdout)
    assert data["status"] == "awaiting_requirements_approval" and data["mocked"]
    run_id = data["run_id"]
    for _ in range(2):
        pending = json.loads(invoke("pending", "--run", run_id, "--state-dir", st, "--json").stdout)
        assert len(pending) == 1
        invoke("approve", "--run", run_id, "--approval", pending[0]["approval_id"], "-m", "ok", "--state-dir", st)
        invoke("resume", "--run", run_id, "--state-dir", st)
    status = json.loads(invoke("status", "--run", run_id, "--state-dir", st, "--json").stdout)
    assert status["status"] == "ready_for_review" and status["readiness"]["ready"]
    assert status["pull_request_md"]
    listing = json.loads(invoke("list", "--state-dir", st, "--json").stdout)
    assert listing[0]["run_id"] == run_id
    detail = json.loads(invoke("inspect", "--run", run_id, "--state-dir", st, "--json").stdout)
    assert detail["attempts"] and detail["plan"]["assignments"]
    r = runner.invoke(app, ["publish", "--run", run_id, "--yes", "--state-dir", st])
    assert r.exit_code == 1 and "disabled by configuration" in r.output


def test_run_requires_exactly_one_ticket_source(tmp_path):
    repo = make_repo(tmp_path)
    r = runner.invoke(app, ["run", "--repo", str(repo), "--provider", "mock", "--state-dir", str(tmp_path / "s")])
    assert r.exit_code == 1


def test_claude_provider_refuses_without_credentials(tmp_path, monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    repo = make_repo(tmp_path)
    ticket = tmp_path / "t.yaml"
    ticket.write_text("title: x\n")
    r = runner.invoke(
        app,
        [
            "run",
            "--repo",
            str(repo),
            "--ticket-file",
            str(ticket),
            "--provider",
            "claude",
            "--state-dir",
            str(tmp_path / "s"),
        ],
    )
    assert r.exit_code == 1 and "no Claude credentials" in r.output
