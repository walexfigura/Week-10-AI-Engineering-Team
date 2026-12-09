"""Repository configuration (``.ai-team/config.yaml``).

The schema is strict (`extra="forbid"`): typos are errors, not silently ignored settings.
Configuration is *enforced by the application*; it is never just pasted into a prompt.
A validated configuration is snapshotted (JSON + SHA-256) when a run starts.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

CONFIG_RELATIVE_PATH = Path(".ai-team") / "config.yaml"

CHECK_KINDS = (
    "build",
    "typecheck",
    "lint",
    "unit",
    "acceptance",
    "regression",
    "sast",
    "sca",
    "secrets",
    "other",
)

#: Paths no implementation agent may ever modify, regardless of configuration.
ALWAYS_PROTECTED = [
    ".ai-team/**",
    "AGENTS.md",
    "CLAUDE.md",
    "**/CLAUDE.md",
    ".claude/**",
    ".mcp.json",
    ".git",
    ".git/**",
    ".gitmodules",
    ".github/workflows/**",
    ".gitlab-ci.yml",
    ".husky/**",
    ".pre-commit-config.yaml",
    ".ai-team-results/**",
]


#: Verification checks generated from ``tests.*`` settings (field name -> check id).
INDEPENDENT_CHECKS = {
    "independent_test_command": "independent-tests",
    "independent_security_test_command": "independent-security-tests",
}

#: Directory (relative to a workspace) where the application asks runners to write reports.
RESULTS_DIR = ".ai-team-results"


class ConfigError(Exception):
    """Raised for an invalid configuration with human-readable messages."""

    def __init__(self, messages: list[str], path: Path | None = None):
        self.messages = messages
        self.path = path
        where = f" in {path}" if path else ""
        super().__init__(f"Invalid ai-team configuration{where}:\n" + "\n".join(f"  - {m}" for m in messages))


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RepositorySection(_Section):
    default_branch: str = "main"
    #: Optional explicit base ref; defaults to ``default_branch``.
    base_ref: str | None = None


class AgentsSection(_Section):
    provider: Literal["claude", "mock"] = "claude"
    max_concurrent_agents: int = Field(default=3, ge=1, le=16)
    model: str | None = Field(default=None, description="Default model; None = SDK/CLI default")
    role_models: dict[str, str] = Field(default_factory=dict)
    max_turns_per_invocation: int = Field(default=60, ge=1, le=500)
    max_budget_usd_per_invocation: float = Field(default=3.0, gt=0)
    invocation_timeout_seconds: int = Field(default=1800, ge=30)
    max_attempts_per_assignment: int = Field(default=2, ge=1, le=10)
    #: Extra environment variable names allowed through to the agent CLI process
    #: (e.g. CLAUDE_CODE_USE_BEDROCK, AWS_REGION). Never put secrets you do not need here.
    passthrough_env: list[str] = Field(default_factory=list)
    #: Give the agent CLI an isolated HOME under the state directory (recommended).
    isolated_home: bool = True

    @field_validator("role_models")
    @classmethod
    def _known_roles(cls, v: dict[str, str]) -> dict[str, str]:
        from ai_team.models import Role

        unknown = set(v) - {r.value for r in Role}
        if unknown:
            raise ValueError(f"unknown roles in role_models: {sorted(unknown)}")
        return v


class DockerSection(_Section):
    image: str = "ai-team-sandbox:latest"
    network: Literal["none", "bridge"] = "none"
    setup_network: Literal["none", "bridge"] = "bridge"
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: int = Field(default=1024, ge=64)
    read_only_root: bool = True
    tmpfs_size: str = "1g"
    #: Runtime such as "runsc" (gVisor). None = default runtime.
    runtime: str | None = None


class ExecutionSection(_Section):
    approval_mode: Literal["interactive", "autonomous"] = "interactive"
    isolation: Literal["docker", "local_trusted"] = "docker"
    #: When true, any configuration that cannot provide isolation fails closed.
    isolated_environment_required: bool = True
    docker: DockerSection = Field(default_factory=DockerSection)
    #: Commands that prepare a workspace (dependency install). Run with setup_network.
    setup_commands: list[str] = Field(default_factory=list)
    #: Non-secret environment variables for commands (ports, test DB URLs, NODE_ENV...).
    env: dict[str, str] = Field(default_factory=dict)
    #: Informational: services the test environment expects (documented in test_environment.md).
    services: list[str] = Field(default_factory=list)
    application_ports: list[int] = Field(default_factory=list)
    command_timeout_seconds: int = Field(default=900, ge=10)
    #: Allow agents to call the mediated run_command tool.
    agent_commands_enabled: bool = True
    #: Under ``isolation: local_trusted`` agent-requested commands would run on the host as
    #: your user, where they can read and rewrite anything you can (including the run
    #: state). They are therefore disabled unless this is explicitly set to true.
    allow_agent_commands_on_host: bool = False

    def agent_commands_allowed(self) -> bool:
        if not self.agent_commands_enabled:
            return False
        return self.isolation == "docker" or self.allow_agent_commands_on_host

    @field_validator("env")
    @classmethod
    def _no_secret_looking_env(cls, v: dict[str, str]) -> dict[str, str]:
        bad = [k for k in v if re.search(r"(TOKEN|SECRET|PASSWORD|API_KEY|PRIVATE_KEY)", k, re.I)]
        if bad:
            raise ValueError(
                f"execution.env must not contain secrets (found {bad}); "
                "test environments should use throwaway, non-production values"
            )
        return v

    @model_validator(mode="after")
    def _isolation_consistency(self) -> ExecutionSection:
        if self.isolation == "local_trusted" and self.isolated_environment_required:
            raise ValueError(
                "execution.isolation 'local_trusted' runs commands directly on the host and "
                "cannot satisfy isolated_environment_required=true. Set "
                "isolated_environment_required: false to explicitly opt in."
            )
        return self


class ScopesSection(_Section):
    frontend: list[str] = Field(default_factory=list)
    backend: list[str] = Field(default_factory=list)
    shared: list[str] = Field(default_factory=list)


ChangePolicy = Literal["allowed", "approval_required", "forbidden"]


class PermissionsSection(_Section):
    production_access: Literal[False] = False
    automatic_merge: Literal[False] = False
    automatic_deploy: Literal[False] = False
    new_dependencies: ChangePolicy = "approval_required"
    database_changes: ChangePolicy = "approval_required"
    dependency_manifests: list[str] = Field(
        default_factory=lambda: [
            "**/package.json",
            "**/package-lock.json",
            "**/pnpm-lock.yaml",
            "**/yarn.lock",
            "**/pyproject.toml",
            "**/requirements*.txt",
            "**/poetry.lock",
            "**/uv.lock",
            "**/go.mod",
            "**/go.sum",
            "**/Cargo.toml",
            "**/Cargo.lock",
            "**/Gemfile",
            "**/Gemfile.lock",
            "**/pom.xml",
            "**/build.gradle*",
        ]
    )
    migration_paths: list[str] = Field(
        default_factory=lambda: ["**/migrations/**", "**/migrate/**", "**/*.sql", "**/schema.prisma"]
    )
    protected_paths: list[str] = Field(default_factory=lambda: [".env", ".env.*", "**/.env", "**/.env.*"])


class TestsSection(_Section):
    __test__ = False
    qa_test_paths: list[str] = Field(default_factory=lambda: ["tests/ai_team_qa/**"])
    security_test_paths: list[str] = Field(default_factory=lambda: ["tests/ai_team_security/**"])
    #: Test runner configuration engineers may not modify (anywhere in the repository).
    test_config_paths: list[str] = Field(
        default_factory=lambda: [
            "**/pytest.ini",
            "**/conftest.py",
            "**/tox.ini",
            "**/setup.cfg",
            "**/noxfile.py",
            "**/.coveragerc",
            "**/jest.config.*",
            "**/jest.setup.*",
            "**/vitest.config.*",
            "**/vitest.setup.*",
            "**/vitest.workspace.*",
            "**/vite.config.*",
            "**/setupTests.*",
            "**/playwright.config.*",
            "**/karma.conf.*",
            "**/.mocharc*",
            "**/phpunit.xml*",
        ]
    )
    #: Files that may *embed* test runner configuration next to other content
    #: (pyproject.toml [tool.pytest*]/[tool.coverage*], package.json scripts.test*/jest/vitest).
    #: Engineers may not change the embedded runner configuration; any other change to these
    #: files needs a human decision that is labelled as touching test configuration.
    embedded_test_config_paths: list[str] = Field(default_factory=lambda: ["**/pyproject.toml", "**/package.json"])
    #: Command that runs the independent QA tests (verification check ``independent-tests``).
    #: Required: readiness is refused while it is not configured.
    independent_test_command: str | None = None
    #: Command that runs the independent security tests (check ``independent-security-tests``).
    #: Required when a security review writes security tests.
    independent_security_test_command: str | None = None
    #: How independent test results are read. "auto" uses a JUnit report for pytest commands
    #: (so code under test cannot fake success by exiting 0) and the exit code otherwise.
    independent_test_result_format: Literal["auto", "exit_code", "junit"] = "auto"
    #: JUnit report written by the independent test commands when result format is "junit".
    independent_test_junit_path: str | None = None


class VerificationCommand(_Section):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    kind: Literal[CHECK_KINDS] = "other"  # type: ignore[valid-type]
    command: str = Field(min_length=1)
    required: bool = True
    timeout_seconds: int | None = Field(default=None, ge=10)
    network: bool = False
    #: "junit" lets the app count executed/skipped tests from a JUnit XML report.
    result_format: Literal["exit_code", "junit"] = "exit_code"
    junit_path: str | None = None
    #: A human-approved policy that pre-existing (baseline) failures of this check are
    #: tolerated. With JUnit results only the same failing tests are tolerated.
    allow_baseline_failures: bool = False
    #: Set by the application when it injected a JUnit report into a command that may run more
    #: than one test runner (e.g. pytest && vitest): the report then covers only part of it.
    junit_covers_part: bool = False

    @model_validator(mode="after")
    def _junit_path(self) -> VerificationCommand:
        if self.result_format == "junit" and not self.junit_path:
            raise ValueError(f"verification command '{self.id}': result_format junit requires junit_path")
        return self


class VerificationSection(_Section):
    commands: list[VerificationCommand] = Field(default_factory=list)
    max_correction_rounds: int = Field(default=3, ge=0, le=10)
    max_retries_per_finding: int = Field(default=2, ge=1, le=10)
    human_approval_required: bool = True
    blocking_severities: list[Literal["critical", "high", "medium", "low"]] = Field(
        default_factory=lambda: ["critical", "high"]
    )
    #: Treat "suspected" findings at blocking severity as blocking too.
    block_on_suspected: bool = False

    @model_validator(mode="after")
    def _unique_ids(self) -> VerificationSection:
        ids = [c.id for c in self.commands]
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        if dupes:
            raise ValueError(f"duplicate verification command ids: {dupes}")
        return self


class SecurityTriggers(_Section):
    keywords: list[str] = Field(
        default_factory=lambda: [
            "auth",
            "login",
            "password",
            "permission",
            "role",
            "token",
            "session",
            "payment",
            "billing",
            "credit card",
            "export",
            "personal data",
            "pii",
            "customer data",
            "encryption",
            "secret",
            "sso",
            "oauth",
            "tenant",
            "organization",
        ]
    )
    paths: list[str] = Field(
        default_factory=lambda: [
            "**/auth/**",
            "**/*auth*",
            "**/permission*",
            "**/payment*/**",
            "**/billing/**",
            "**/export*",
            "**/security/**",
        ]
    )
    labels: list[str] = Field(default_factory=lambda: ["security", "auth", "payments", "privacy"])


class SecuritySection(_Section):
    always_review: bool = False
    triggers: SecurityTriggers = Field(default_factory=SecurityTriggers)


class LimitsSection(_Section):
    run_deadline_minutes: int = Field(default=240, ge=5)
    max_total_cost_usd: float = Field(default=40.0, gt=0)
    max_agent_invocations: int = Field(default=60, ge=1)


class GithubSection(_Section):
    publish_pull_requests: bool = False
    remote: str = "origin"
    repository: str | None = Field(default=None, description="owner/name; detected with gh if omitted")
    draft: bool = True
    labels: list[str] = Field(default_factory=list)


class TeamConfig(_Section):
    version: Literal[1] = 1
    repository: RepositorySection = Field(default_factory=RepositorySection)
    agents: AgentsSection = Field(default_factory=AgentsSection)
    execution: ExecutionSection = Field(default_factory=ExecutionSection)
    scopes: ScopesSection = Field(default_factory=ScopesSection)
    permissions: PermissionsSection = Field(default_factory=PermissionsSection)
    tests: TestsSection = Field(default_factory=TestsSection)
    verification: VerificationSection = Field(default_factory=VerificationSection)
    security: SecuritySection = Field(default_factory=SecuritySection)
    limits: LimitsSection = Field(default_factory=LimitsSection)
    github: GithubSection = Field(default_factory=GithubSection)

    @model_validator(mode="after")
    def _cross_checks(self) -> TeamConfig:
        # Independent test paths stay protected by policy even when an engineering scope
        # overlaps them; we only reject scopes that are literally the independent paths.
        independent = set(self.tests.qa_test_paths + self.tests.security_test_paths)
        all_patterns = {
            "scopes.frontend": self.scopes.frontend,
            "scopes.backend": self.scopes.backend,
            "scopes.shared": self.scopes.shared,
            "tests.qa_test_paths": self.tests.qa_test_paths,
            "tests.security_test_paths": self.tests.security_test_paths,
            "permissions.protected_paths": self.permissions.protected_paths,
        }
        for name, patterns in all_patterns.items():
            for pattern in patterns:
                if pattern.startswith("/") or ".." in Path(pattern).parts:
                    raise ValueError(f"{name}: '{pattern}' must be a repository-relative pattern")
                if name.startswith("scopes.") and pattern in independent:
                    raise ValueError(f"{name} pattern '{pattern}' equals an independent test path")
        ids = {c.id for c in self.verification.commands}
        for field_name, check_id in INDEPENDENT_CHECKS.items():
            if getattr(self.tests, field_name) is not None and check_id in ids:
                raise ValueError(f"tests.{field_name} conflicts with a verification command named '{check_id}'")
        if self.tests.independent_test_result_format == "junit" and not self.tests.independent_test_junit_path:
            raise ValueError("tests.independent_test_result_format 'junit' requires tests.independent_test_junit_path")
        return self

    # ------------------------------------------------------------------ helpers

    def effective_verification_commands(self) -> list[VerificationCommand]:
        cmds = list(self.verification.commands)
        for field_name, check_id in INDEPENDENT_CHECKS.items():
            command = getattr(self.tests, field_name)
            if command:
                cmds.append(self._independent_check(check_id, command))
        return cmds

    def _independent_check(self, check_id: str, command: str) -> VerificationCommand:
        fmt = self.tests.independent_test_result_format
        if fmt == "junit":
            return VerificationCommand(
                id=check_id,
                kind="acceptance",
                command=command,
                result_format="junit",
                junit_path=self.tests.independent_test_junit_path,
            )
        if fmt == "auto" and re.search(r"\bpytest\b", command):
            # pytest reads PYTEST_ADDOPTS; $PWD is the workspace root in every environment.
            report = f"{RESULTS_DIR}/{check_id}.xml"
            wrapped = (
                f'mkdir -p "$PWD/{RESULTS_DIR}" && '
                f'export PYTEST_ADDOPTS="${{PYTEST_ADDOPTS:+$PYTEST_ADDOPTS }}--junitxml=$PWD/{report}" && '
                f"{{ {command}\n}}"
            )
            return VerificationCommand(
                id=check_id,
                kind="acceptance",
                command=wrapped,
                result_format="junit",
                junit_path=report,
                junit_covers_part=True,
            )
        return VerificationCommand(id=check_id, kind="acceptance", command=command)

    def model_for(self, role: str) -> str | None:
        return self.agents.role_models.get(role, self.agents.model)

    def snapshot(self) -> tuple[str, str]:
        """Return (canonical JSON, sha256) for persisting with a run."""
        data = self.model_dump(mode="json")
        text = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return text, hashlib.sha256(text.encode()).hexdigest()


def _format_validation_error(err: ValidationError) -> list[str]:
    out = []
    for e in err.errors():
        loc = ".".join(str(p) for p in e["loc"]) or "<root>"
        msg = e["msg"]
        if e["type"] == "extra_forbidden":
            msg = "unknown setting (check spelling; see docs/configuration.md)"
        elif e["type"] == "literal_error" and loc.startswith("permissions."):
            msg = f"{msg}. Production access, automatic merge and automatic deploy cannot be enabled"
        out.append(f"{loc}: {msg}")
    return out


def parse_config(data: dict | None, path: Path | None = None) -> TeamConfig:
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(["top-level YAML value must be a mapping"], path)
    try:
        return TeamConfig.model_validate(data)
    except ValidationError as err:
        raise ConfigError(_format_validation_error(err), path) from None


def load_config_file(path: Path) -> TeamConfig:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError([f"configuration file not found: {path}"], path) from None
    except yaml.YAMLError as exc:
        raise ConfigError([f"YAML syntax error: {exc}"], path) from None
    return parse_config(data, path)


def load_repo_config(repo: Path) -> TeamConfig:
    return load_config_file(repo / CONFIG_RELATIVE_PATH)


def config_from_snapshot(text: str) -> TeamConfig:
    return TeamConfig.model_validate(json.loads(text))


def dump_config_yaml(config: TeamConfig) -> str:
    data = config.model_dump(mode="json", exclude_none=True)
    return yaml.safe_dump(data, sort_keys=False, width=100)
