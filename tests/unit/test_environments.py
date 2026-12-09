import asyncio
import os

import pytest

from ai_team.configuration import parse_config
from ai_team.services import environments
from ai_team.services.environments import (
    DockerEnvironment,
    IsolationUnavailableError,
    LocalTrustedEnvironment,
    get_environment,
)
from tests.helpers import BASE_CONFIG


def test_docker_argv_is_hardened(tmp_path):
    (tmp_path / ".git").write_text("gitdir: /somewhere")
    env = DockerEnvironment(parse_config({}))
    argv = env.build_argv("npm test", tmp_path, network=False, container_name="c1")
    joined = " ".join(argv)
    for flag in (
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--network none",
        "--read-only",
        "--pids-limit",
        "--memory",
        "--user",
    ):
        assert flag in joined
    assert f"{tmp_path.resolve()}/.git:/workspace/.git:ro" in joined
    assert "docker.sock" not in joined
    assert not any(a.startswith("ANTHROPIC") or "API_KEY" in a for a in argv)
    assert argv[-3:] == ["/bin/sh", "-c", "npm test"][-3:] or argv[-2:] == ["-c", "npm test"]


def test_setup_commands_get_network_only_when_requested(tmp_path):
    env = DockerEnvironment(parse_config({}))
    assert "--network bridge" in " ".join(env.build_argv("npm ci", tmp_path, network=True, container_name="c"))


def test_fails_closed_when_docker_missing(monkeypatch):
    monkeypatch.setattr(environments, "docker_available", lambda: (False, "daemon not running"))
    with pytest.raises(IsolationUnavailableError, match="daemon not running"):
        get_environment(parse_config({}))


def test_local_trusted_only_when_selected():
    assert isinstance(get_environment(parse_config(BASE_CONFIG)), LocalTrustedEnvironment)


def test_local_trusted_does_not_leak_host_secrets(tmp_path, monkeypatch):
    """Controlled, harmless attempt: a command tries to read secrets from its environment."""
    monkeypatch.setenv("FAKE_GITHUB_TOKEN", "ghp_shouldneverleak000000000000000000")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-shouldneverleak")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    env = LocalTrustedEnvironment(parse_config(BASE_CONFIG))
    res = asyncio.run(env.run("env", tmp_path, output_path=tmp_path / "o.log", timeout=30))
    out = (tmp_path / "o.log").read_text()
    assert res.exit_code == 0
    assert "shouldneverleak" not in out and "SSH_AUTH_SOCK" not in out and "FAKE_GITHUB_TOKEN" not in out
    assert f"HOME={os.environ['HOME']}" not in out


def test_timeout_kills_process_group(tmp_path):
    env = LocalTrustedEnvironment(parse_config(BASE_CONFIG))
    res = asyncio.run(env.run("sleep 30", tmp_path, output_path=tmp_path / "o.log", timeout=1))
    assert res.status == "timeout" and res.exit_code is None
