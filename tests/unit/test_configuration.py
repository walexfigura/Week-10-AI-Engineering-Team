import pytest

from ai_team.configuration import ConfigError, TeamConfig, load_config_file, parse_config


def test_defaults_are_valid_and_safe():
    cfg = parse_config({})
    assert cfg.permissions.production_access is False
    assert cfg.permissions.automatic_merge is False
    assert cfg.permissions.automatic_deploy is False
    assert cfg.github.publish_pull_requests is False
    assert cfg.execution.isolation == "docker" and cfg.execution.isolated_environment_required


@pytest.mark.parametrize(
    "data, fragment",
    [
        ({"agents": {"provder": "claude"}}, "agents.provder: unknown setting"),
        ({"permissions": {"production_access": True}}, "cannot be enabled"),
        ({"permissions": {"automatic_merge": True}}, "permissions.automatic_merge"),
        ({"permissions": {"automatic_deploy": True}}, "permissions.automatic_deploy"),
        ({"execution": {"isolation": "local_trusted"}}, "isolated_environment_required"),
        ({"agents": {"max_concurrent_agents": 0}}, "agents.max_concurrent_agents"),
        ({"verification": {"commands": [{"id": "a", "command": "x"}, {"id": "a", "command": "y"}]}}, "duplicate"),
        ({"verification": {"commands": [{"id": "t", "command": "x", "result_format": "junit"}]}}, "junit_path"),
        ({"execution": {"env": {"API_TOKEN": "x"}}}, "must not contain secrets"),
        ({"scopes": {"backend": ["/etc/**"]}}, "repository-relative"),
        ({"scopes": {"backend": ["../other/**"]}}, "repository-relative"),
        ({"agents": {"role_models": {"wizard": "x"}}}, "unknown roles"),
        ({"verification": {"commands": [{"id": "Bad Id", "command": "x"}]}}, "verification.commands.0.id"),
        (["not", "a", "mapping"], "mapping"),
    ],
)
def test_invalid_configurations_are_rejected(data, fragment):
    with pytest.raises(ConfigError) as exc:
        parse_config(data)
    assert fragment in str(exc.value)


def test_yaml_syntax_error_reported(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("agents: [unclosed\n")
    with pytest.raises(ConfigError, match="YAML syntax error"):
        load_config_file(p)


def test_local_trusted_requires_explicit_opt_in():
    cfg = parse_config({"execution": {"isolation": "local_trusted", "isolated_environment_required": False}})
    assert cfg.execution.isolation == "local_trusted"


def test_snapshot_hash_is_stable_and_sensitive_to_changes():
    a = TeamConfig()
    b = TeamConfig()
    assert a.snapshot()[1] == b.snapshot()[1]
    c = parse_config({"verification": {"max_correction_rounds": 1}})
    assert c.snapshot()[1] != a.snapshot()[1]


def test_independent_test_command_becomes_required_check():
    cfg = parse_config({"tests": {"independent_test_command": "pytest tests/qa"}})
    cmds = {c.id: c for c in cfg.effective_verification_commands()}
    assert cmds["independent-tests"].required
