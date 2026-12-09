"""Execution environments for untrusted commands (tests, builds, agent-requested commands).

* ``DockerEnvironment`` (default, fail-closed): each command runs in a fresh, hardened
  container: no capabilities, no-new-privileges, read-only root filesystem, tmpfs /tmp,
  resource limits, network disabled unless the command is explicitly allowed network,
  only the assignment worktree mounted (its ``.git`` pointer read-only), no credentials,
  no Docker socket, and a minimal environment.
* ``LocalTrustedEnvironment`` (explicit opt-in): runs commands on the host with a scrubbed
  environment. Not a security boundary; only for repositories you fully trust.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ai_team.configuration import TeamConfig
from ai_team.models import utcnow
from ai_team.redaction import redact


class IsolationUnavailableError(RuntimeError):
    """The configured isolation cannot be provided; execution must not proceed."""


@dataclass
class CommandResult:
    command: str
    exit_code: int | None
    status: str  # "completed" | "timeout" | "error"
    started_at: str
    finished_at: str
    duration_seconds: float
    output_path: Path
    output_tail: str
    error: str = ""


class ExecutionEnvironment(Protocol):
    name: str

    async def run(
        self, command: str, workdir: Path, *, output_path: Path, timeout: int, network: bool = False
    ) -> CommandResult: ...


def _write_output(path: Path, text: str) -> str:
    text = redact(text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", errors="replace")
    os.chmod(path, 0o600)
    return text[-4000:]


async def _communicate(proc: asyncio.subprocess.Process, timeout: int) -> tuple[bytes, bool]:
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return out or b"", False
    except TimeoutError:
        return b"", True


# --------------------------------------------------------------------------- docker


def docker_available() -> tuple[bool, str]:
    if shutil.which("docker") is None:
        return False, "docker CLI not found on PATH"
    proc = subprocess.run(
        ["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=20
    )
    if proc.returncode != 0:
        return False, (proc.stderr.strip() or "docker daemon not reachable")[:300]
    return True, proc.stdout.strip()


class DockerEnvironment:
    name = "docker"

    def __init__(self, config: TeamConfig):
        self.config = config
        self.docker = config.execution.docker

    def build_argv(self, command: str, workdir: Path, *, network: bool, container_name: str) -> list[str]:
        d = self.docker
        workdir = Path(workdir).resolve()
        argv = [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--label",
            "ai-team=1",
            "--network",
            d.setup_network if network else d.network,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(d.pids_limit),
            "--memory",
            d.memory,
            "--cpus",
            d.cpus,
            "--tmpfs",
            f"/tmp:rw,nosuid,nodev,size={d.tmpfs_size}",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--workdir",
            "/workspace",
            "-v",
            f"{workdir}:/workspace:rw",
        ]
        if (workdir / ".git").is_file():
            # The worktree's gitdir pointer must not be replaceable from inside the container.
            argv += ["-v", f"{workdir / '.git'}:/workspace/.git:ro"]
        if d.read_only_root:
            argv.append("--read-only")
        if d.runtime:
            argv += ["--runtime", d.runtime]
        env = {"HOME": "/tmp/home", "CI": "true", "AI_TEAM_SANDBOX": "1", **self.config.execution.env}
        for k, v in env.items():
            argv += ["-e", f"{k}={v}"]
        mounts = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("-v", "--volume", "--mount")]
        if any("docker.sock" in m for m in mounts):
            raise IsolationUnavailableError("refusing to mount a Docker socket into a sandbox")
        argv += ["--entrypoint", "/bin/sh", d.image, "-c", command]
        return argv

    def ensure_image(self) -> None:
        """Fail closed with a clear message when the sandbox image does not exist locally."""
        proc = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", self.docker.image],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise IsolationUnavailableError(
                f"sandbox image '{self.docker.image}' is not available to this process "
                f"(docker said: {detail or f'exit code {proc.returncode}'}). Build it with "
                "`docker build -t ai-team-sandbox:latest -f templates/sandbox.Dockerfile templates`, or check that "
                "DOCKER_HOST/DOCKER_CONTEXT in this shell point at the daemon that has the image"
            )

    async def run(
        self, command: str, workdir: Path, *, output_path: Path, timeout: int, network: bool = False
    ) -> CommandResult:
        ok, detail = docker_available()
        if not ok:
            raise IsolationUnavailableError(f"Docker isolation unavailable: {detail}")
        name = f"ai-team-{uuid.uuid4().hex[:12]}"
        argv = self.build_argv(command, workdir, network=network, container_name=name)
        started, t0 = utcnow(), time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")},
        )
        try:
            out, timed_out = await _communicate(proc, timeout)
        except asyncio.CancelledError:
            await _docker_kill(name)
            raise
        if timed_out:
            await _docker_kill(name)
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        text = out.decode(errors="replace")
        if timed_out:
            text += f"\n[ai-team] command timed out after {timeout}s\n"
        # `docker run` itself exits 125 when the container cannot be created or started
        # (missing image, daemon or option error): an infrastructure failure, not a test result.
        status = "timeout" if timed_out else ("error" if proc.returncode == 125 else "completed")
        if status == "error":
            text += "\n[ai-team] the sandbox container could not be started (docker exit 125)\n"
        tail = _write_output(output_path, f"$ {command}\n[docker image {self.docker.image}]\n{text}")
        return CommandResult(
            command,
            None if timed_out else proc.returncode,
            status,
            started,
            utcnow(),
            round(time.monotonic() - t0, 3),
            output_path,
            tail,
        )


async def _docker_kill(name: str) -> None:
    p = await asyncio.create_subprocess_exec(
        "docker", "kill", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    await p.wait()


# --------------------------------------------------------------------------- local trusted


SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TERM", "TZ")


def scrubbed_env(extra: dict[str, str], home: str) -> dict[str, str]:
    env = {k: os.environ[k] for k in SAFE_ENV_KEYS if k in os.environ}
    env.update({"HOME": home, "CI": "true", "AI_TEAM_SANDBOX": "0", "TMPDIR": home})
    env.update(extra)
    return env


class LocalTrustedEnvironment:
    """Runs commands directly on the host. NOT an isolation boundary."""

    name = "local_trusted"

    def __init__(self, config: TeamConfig):
        self.config = config

    async def run(
        self, command: str, workdir: Path, *, output_path: Path, timeout: int, network: bool = False
    ) -> CommandResult:
        started, t0 = utcnow(), time.monotonic()
        with tempfile.TemporaryDirectory(prefix="ai-team-home-") as home:
            proc = await asyncio.create_subprocess_exec(
                "/bin/sh",
                "-c",
                command,
                cwd=str(workdir),
                env=scrubbed_env(self.config.execution.env, home),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                out, timed_out = await _communicate(proc, timeout)
            except asyncio.CancelledError:
                _killpg(proc)
                raise
            if timed_out:
                _killpg(proc)
                await proc.wait()
        text = out.decode(errors="replace")
        if timed_out:
            text += f"\n[ai-team] command timed out after {timeout}s\n"
        tail = _write_output(output_path, f"$ {command}\n[local_trusted: NOT isolated]\n{text}")
        return CommandResult(
            command,
            None if timed_out else proc.returncode,
            "timeout" if timed_out else "completed",
            started,
            utcnow(),
            round(time.monotonic() - t0, 3),
            output_path,
            tail,
        )


def _killpg(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


# --------------------------------------------------------------------------- selection


def get_environment(config: TeamConfig, *, check: bool = True) -> ExecutionEnvironment:
    """Return the configured environment. Fails closed – never falls back silently."""
    ex = config.execution
    if ex.isolation == "docker":
        if check:
            ok, detail = docker_available()
            if not ok:
                raise IsolationUnavailableError(
                    f"execution.isolation is 'docker' but Docker is unavailable ({detail}). "
                    "Start Docker, or explicitly opt in to 'local_trusted' isolation for a trusted repository."
                )
            env = DockerEnvironment(config)
            env.ensure_image()
            return env
        return DockerEnvironment(config)
    if ex.isolated_environment_required:  # defensive; the config validator also rejects this
        raise IsolationUnavailableError("local_trusted cannot satisfy isolated_environment_required")
    return LocalTrustedEnvironment(config)


def describe_isolation(config: TeamConfig) -> str:
    if config.execution.isolation == "docker":
        return f"docker (image {config.execution.docker.image}, network {config.execution.docker.network})"
    return "local_trusted (NOT isolated: commands run on the host with a scrubbed environment)"
