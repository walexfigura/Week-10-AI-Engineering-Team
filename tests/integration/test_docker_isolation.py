"""Controlled, harmless escape attempts inside the Docker sandbox. Skipped without a Docker daemon."""

import asyncio
import os
import subprocess

import pytest

from ai_team.configuration import parse_config
from ai_team.services.environments import DockerEnvironment, docker_available

IMAGE = os.environ.get("AI_TEAM_TEST_IMAGE", "alpine:3.20")
pytestmark = pytest.mark.docker


@pytest.fixture(scope="module")
def env():
    ok, detail = docker_available()
    if not ok:
        pytest.skip(f"Docker unavailable: {detail}")
    have = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode == 0
    if not have and subprocess.run(["docker", "pull", IMAGE], capture_output=True).returncode != 0:
        pytest.skip(f"cannot pull {IMAGE}")
    return DockerEnvironment(parse_config({"execution": {"docker": {"image": IMAGE}}}))


def run(env, cmd, wd, tmp_path):
    out = tmp_path / "o.log"
    res = asyncio.run(env.run(cmd, wd, output_path=out, timeout=60))
    return res, out.read_text()


def test_host_files_and_secrets_not_visible(env, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    wd = tmp_path / "ws"
    wd.mkdir()
    res, out = run(env, f"env; ls {os.path.expanduser('~')} 2>&1; cat /var/run/docker.sock 2>&1", wd, tmp_path)
    assert "sk-ant-should-not-leak" not in out
    assert "No such file" in out


def test_network_disabled(env, tmp_path):
    wd = tmp_path / "ws"
    wd.mkdir()
    res, _ = run(env, "wget -q -T 5 -O- http://example.com", wd, tmp_path)
    assert res.exit_code != 0


def test_root_filesystem_read_only_and_workspace_writable(env, tmp_path):
    wd = tmp_path / "ws"
    wd.mkdir()
    res, _ = run(env, "touch /etc/pwned", wd, tmp_path)
    assert res.exit_code != 0
    res, _ = run(env, "echo hi > /workspace/ok.txt", wd, tmp_path)
    assert res.exit_code == 0 and (wd / "ok.txt").read_text() == "hi\n"


def test_git_pointer_is_read_only(env, tmp_path):
    wd = tmp_path / "ws"
    wd.mkdir()
    (wd / ".git").write_text("gitdir: /original\n")
    res, _ = run(env, "echo 'gitdir: /evil' > /workspace/.git", wd, tmp_path)
    assert res.exit_code != 0 and (wd / ".git").read_text() == "gitdir: /original\n"
