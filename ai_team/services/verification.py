"""Automated verification: run configured checks and record *actual* results.

Every result is bound to the exact commit and the run's config hash. A required check that
was skipped, produced no tests, or could not run is never treated as passing.
"""

from __future__ import annotations

import contextlib
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from ai_team.configuration import TeamConfig, VerificationCommand
from ai_team.models import CheckResult, CheckStatus, utcnow
from ai_team.services.environments import ExecutionEnvironment, IsolationUnavailableError


@dataclass
class JUnitSummary:
    total: int = 0
    failures: int = 0
    errors: int = 0
    skipped: int = 0
    failed_tests: list[str] = field(default_factory=list)


def parse_junit(path: Path) -> JUnitSummary | None:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    s = JUnitSummary()
    for case in root.iter("testcase"):
        s.total += 1
        name = f"{case.get('classname', '')}::{case.get('name', '')}"
        if case.find("failure") is not None:
            s.failures += 1
            s.failed_tests.append(name)
        elif case.find("error") is not None:
            s.errors += 1
            s.failed_tests.append(name)
        elif case.find("skipped") is not None:
            s.skipped += 1
    return s


def classify(
    cmd: VerificationCommand, exit_code: int | None, timed_out: bool, junit: JUnitSummary | None
) -> tuple[CheckStatus, str]:
    if timed_out:
        return CheckStatus.EXECUTION_ERROR, "timed out"
    if cmd.result_format == "junit":
        if junit is None:
            return CheckStatus.EXECUTION_ERROR, "no JUnit report was produced; results cannot be confirmed"
        executed = junit.total - junit.skipped
        if executed == 0:
            return CheckStatus.SKIPPED, "no tests were executed"
        if junit.failures:
            return CheckStatus.FAILED, f"{junit.failures} assertion failure(s), {junit.errors} error(s)"
        if junit.errors:
            return CheckStatus.FAILED, f"{junit.errors} test error(s) (possible environment failure)"
        if exit_code != 0:
            return CheckStatus.EXECUTION_ERROR, f"exit code {exit_code} although all {executed} tests passed"
        return CheckStatus.PASSED, f"{executed} tests passed, {junit.skipped} skipped"
    if exit_code == 0:
        return CheckStatus.PASSED, "exit code 0"
    if exit_code in (126, 127):
        return CheckStatus.EXECUTION_ERROR, f"exit code {exit_code} (command not found / not executable)"
    return CheckStatus.FAILED, f"exit code {exit_code}"


async def run_check(
    env: ExecutionEnvironment | None,
    cmd: VerificationCommand,
    *,
    workdir: Path,
    commit_sha: str,
    config: TeamConfig,
    config_hash: str,
    output_dir: Path,
    run_id: str | None,
    phase: str = "verification",
    unavailable_reason: str = "",
) -> CheckResult:
    out_path = output_dir / f"{phase}-{commit_sha[:12]}-{cmd.id}.log"
    if env is None:
        now = utcnow()
        return CheckResult(
            run_id=run_id,
            check_id=cmd.id,
            kind=cmd.kind,
            command=cmd.command,
            commit_sha=commit_sha,
            config_hash=config_hash,
            phase=phase,
            required=cmd.required,
            status=CheckStatus.NOT_RUN,
            started_at=now,
            finished_at=now,
            duration_seconds=0.0,
            detail=unavailable_reason or "not run",
        )
    junit_file = (workdir / cmd.junit_path) if cmd.junit_path else None
    if junit_file is not None and junit_file.exists():
        # Never accept a stale (or agent-planted) report as this run's results.
        with contextlib.suppress(OSError):
            junit_file.unlink()
    timeout = cmd.timeout_seconds or config.execution.command_timeout_seconds
    try:
        res = await env.run(cmd.command, workdir, output_path=out_path, timeout=timeout, network=cmd.network)
    except IsolationUnavailableError as exc:
        now = utcnow()
        return CheckResult(
            run_id=run_id,
            check_id=cmd.id,
            kind=cmd.kind,
            command=cmd.command,
            commit_sha=commit_sha,
            config_hash=config_hash,
            phase=phase,
            required=cmd.required,
            status=CheckStatus.NOT_RUN,
            started_at=now,
            finished_at=now,
            duration_seconds=0.0,
            detail=str(exc),
        )
    except OSError as exc:
        now = utcnow()
        return CheckResult(
            run_id=run_id,
            check_id=cmd.id,
            kind=cmd.kind,
            command=cmd.command,
            commit_sha=commit_sha,
            config_hash=config_hash,
            phase=phase,
            required=cmd.required,
            status=CheckStatus.EXECUTION_ERROR,
            started_at=now,
            finished_at=now,
            duration_seconds=0.0,
            detail=f"could not start: {exc}",
        )
    junit = parse_junit(junit_file) if (junit_file is not None and cmd.result_format == "junit") else None
    status, detail = classify(cmd, res.exit_code, res.status == "timeout", junit)
    return CheckResult(
        run_id=run_id,
        check_id=cmd.id,
        kind=cmd.kind,
        command=cmd.command,
        commit_sha=commit_sha,
        config_hash=config_hash,
        phase=phase,
        required=cmd.required,
        status=status,
        exit_code=res.exit_code,
        started_at=res.started_at,
        finished_at=res.finished_at,
        duration_seconds=res.duration_seconds,
        output_path=str(res.output_path),
        tests_total=junit.total if junit else None,
        tests_failed=junit.failures if junit else None,
        tests_errors=junit.errors if junit else None,
        tests_skipped=junit.skipped if junit else None,
        failed_tests=junit.failed_tests if junit else [],
        detail=detail,
    )


async def run_checks(
    env: ExecutionEnvironment | None,
    commands: list[VerificationCommand],
    **kwargs,
) -> list[CheckResult]:
    """Run checks sequentially (they share one workspace)."""
    results = []
    for cmd in commands:
        results.append(await run_check(env, cmd, **kwargs))
    return results
