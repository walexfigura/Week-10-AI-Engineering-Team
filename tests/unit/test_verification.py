import asyncio

from ai_team.configuration import VerificationCommand, parse_config
from ai_team.models import CheckStatus
from ai_team.services.environments import LocalTrustedEnvironment
from ai_team.services.verification import classify, parse_junit, run_check
from tests.helpers import BASE_CONFIG

CFG = parse_config(BASE_CONFIG)
JUNIT = """<testsuites><testsuite>
<testcase classname="a" name="ok"/>
<testcase classname="a" name="bad"><failure message="x"/></testcase>
<testcase classname="a" name="env"><error message="db down"/></testcase>
<testcase classname="a" name="skip"><skipped/></testcase>
</testsuite></testsuites>"""


def test_parse_junit(tmp_path):
    p = tmp_path / "r.xml"
    p.write_text(JUNIT)
    s = parse_junit(p)
    assert (s.total, s.failures, s.errors, s.skipped) == (4, 1, 1, 1)
    assert "a::bad" in s.failed_tests and "a::env" in s.failed_tests


def test_classification():
    exit_cmd = VerificationCommand(id="u", command="x")
    junit_cmd = VerificationCommand(id="u", command="x", result_format="junit", junit_path="r.xml")
    assert classify(exit_cmd, 0, False, None)[0] == CheckStatus.PASSED
    assert classify(exit_cmd, 1, False, None)[0] == CheckStatus.FAILED
    assert classify(exit_cmd, 127, False, None)[0] == CheckStatus.EXECUTION_ERROR
    assert classify(exit_cmd, None, True, None)[0] == CheckStatus.EXECUTION_ERROR
    assert classify(junit_cmd, 0, False, None)[0] == CheckStatus.EXECUTION_ERROR  # no report
    from ai_team.services.verification import JUnitSummary

    assert classify(junit_cmd, 0, False, JUnitSummary(total=2, skipped=2))[0] == CheckStatus.SKIPPED
    assert classify(junit_cmd, 0, False, JUnitSummary(total=0))[0] == CheckStatus.SKIPPED


def _run(cmd, tmp_path, env=None):
    return asyncio.run(
        run_check(
            env if env is not None else LocalTrustedEnvironment(CFG),
            cmd,
            workdir=tmp_path,
            commit_sha="c" * 40,
            config=CFG,
            config_hash="h",
            output_dir=tmp_path / "out",
            run_id="r",
        )
    )


def test_actual_exit_codes_are_recorded(tmp_path):
    ok = _run(VerificationCommand(id="ok", command="echo fine"), tmp_path)
    bad = _run(VerificationCommand(id="bad", command="echo nope; exit 3"), tmp_path)
    assert ok.status == CheckStatus.PASSED and ok.exit_code == 0 and ok.commit_sha == "c" * 40
    assert bad.status == CheckStatus.FAILED and bad.exit_code == 3
    assert "nope" in (tmp_path / "out").joinpath(bad.output_path.split("/")[-1]).read_text()


def test_stale_junit_report_is_not_trusted(tmp_path):
    (tmp_path / "r.xml").write_text('<testsuite><testcase classname="a" name="ok"/></testsuite>')
    cmd = VerificationCommand(id="j", command="true", result_format="junit", junit_path="r.xml")
    res = _run(cmd, tmp_path)
    assert res.status == CheckStatus.EXECUTION_ERROR  # stale file deleted; command produced none


def test_unavailable_environment_records_not_run(tmp_path):
    res = asyncio.run(
        run_check(
            None,
            VerificationCommand(id="u", command="true"),
            workdir=tmp_path,
            commit_sha="c" * 40,
            config=CFG,
            config_hash="h",
            output_dir=tmp_path,
            run_id="r",
            unavailable_reason="docker missing",
        )
    )
    assert res.status == CheckStatus.NOT_RUN and "docker missing" in res.detail
