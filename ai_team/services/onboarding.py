"""Repository onboarding (Day 1).

1. Validate the repository; deterministic discovery of technologies, docs, tests, commands.
2. Architect, QA and (when appropriate) Security agents investigate a read-only checkout.
3. Propose documentation and configuration (written to the state directory, not the repo).
4. Human approval before executing newly discovered setup/verification commands.
5. Run approved baseline checks in the configured execution environment.
6. Record baseline results and verification gaps.
7. Human approval of the package; install without overwriting files that were not approved.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import yaml

from ai_team.agents.provider import CodingAgentProvider
from ai_team.agents.runner import AgentRunner, untrusted
from ai_team.configuration import (
    CONFIG_RELATIVE_PATH,
    ConfigError,
    TeamConfig,
    dump_config_yaml,
    load_repo_config,
    parse_config,
)
from ai_team.models import (
    Approval,
    ApprovalKind,
    ApprovalStatus,
    ArchitectOnboarding,
    CheckResult,
    CheckStatus,
    QAOnboarding,
    Role,
    SecurityOnboarding,
)
from ai_team.policies import matches_any
from ai_team.services.environments import IsolationUnavailableError, get_environment
from ai_team.services.verification import run_checks
from ai_team.services.worktrees import GitRepo
from ai_team.state import StateStore

AGENTS_BEGIN = "<!-- ai-team:begin -->"
AGENTS_END = "<!-- ai-team:end -->"
DOC_FILES = [
    "architecture.md",
    "business_rules.md",
    "frontend_guidelines.md",
    "backend_guidelines.md",
    "database_schema.md",
    "development_environment.md",
    "security_guidelines.md",
    "testing_guidelines.md",
    "testing_strategy.md",
    "test_environment.md",
    "baseline_test_report.md",
]
LANG_EXT = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".go": "Go",
    ".rs": "Rust",
    ".rb": "Ruby",
    ".java": "Java",
    ".kt": "Kotlin",
    ".cs": "C#",
    ".php": "PHP",
    ".swift": "Swift",
    ".vue": "Vue",
    ".svelte": "Svelte",
    ".sql": "SQL",
    ".scala": "Scala",
    ".ex": "Elixir",
}
FRONTEND_DIRS = {"frontend", "web", "client", "ui", "webapp", "app-frontend"}
BACKEND_DIRS = {"backend", "server", "api", "service", "services"}


class OnboardingError(RuntimeError):
    pass


@dataclass
class RepositoryFacts:
    languages: list[str] = field(default_factory=list)
    file_count: int = 0
    manifests: list[str] = field(default_factory=list)
    existing_docs: list[str] = field(default_factory=list)
    test_files: int = 0
    test_dirs: list[str] = field(default_factory=list)
    ci_files: list[str] = field(default_factory=list)
    candidate_commands: list[dict] = field(default_factory=list)
    setup_commands: list[str] = field(default_factory=list)
    suggested_frontend_paths: list[str] = field(default_factory=list)
    suggested_backend_paths: list[str] = field(default_factory=list)
    sensitive_paths: list[str] = field(default_factory=list)
    top_level: list[str] = field(default_factory=list)


def _cmd(id_: str, kind: str, command: str, rationale: str) -> dict:
    return {"id": id_, "kind": kind, "command": command, "required": True, "rationale": rationale}


def discover(repo: GitRepo, config: TeamConfig | None = None) -> RepositoryFacts:
    """Deterministic, read-only discovery from tracked files at HEAD."""
    files = repo.tracked_files("HEAD")
    facts = RepositoryFacts(file_count=len(files))
    exts = Counter(Path(f).suffix for f in files)
    facts.languages = [LANG_EXT[e] for e, _ in exts.most_common() if e in LANG_EXT][:8]
    facts.languages = list(dict.fromkeys(facts.languages))
    facts.top_level = sorted({f.split("/")[0] for f in files})[:60]
    manifest_names = {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "go.mod",
        "Cargo.toml",
        "Gemfile",
        "pom.xml",
        "build.gradle",
        "composer.json",
        "Makefile",
        "docker-compose.yml",
        "compose.yaml",
        "Dockerfile",
    }
    facts.manifests = [f for f in files if Path(f).name in manifest_names and f.count("/") <= 2]
    facts.existing_docs = [
        f
        for f in files
        if Path(f).name in ("README.md", "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md")
        or f.startswith("docs/")
        and f.endswith(".md")
    ][:40]
    test_re = re.compile(
        r"(^|/)(tests?|__tests__|spec)(/|$)|(_test\.(py|go)|\.test\.[jt]sx?|\.spec\.[jt]sx?|test_[^/]*\.py)$"
    )
    tests = [f for f in files if test_re.search(f)]
    facts.test_files = len(tests)
    facts.test_dirs = sorted({str(Path(t).parent) for t in tests})[:20]
    facts.ci_files = [
        f for f in files if f.startswith(".github/workflows/") or f in (".gitlab-ci.yml", ".circleci/config.yml")
    ]
    for top in facts.top_level:
        if top.lower() in FRONTEND_DIRS:
            facts.suggested_frontend_paths.append(f"{top}/**")
        if top.lower() in BACKEND_DIRS:
            facts.suggested_backend_paths.append(f"{top}/**")
    cfg = config or TeamConfig()
    facts.sensitive_paths = [f for f in files if matches_any(f, cfg.security.triggers.paths)][:30]

    for m in facts.manifests:
        d = str(Path(m).parent)
        prefix = "" if d == "." else f"cd {d} && "
        name = Path(m).name
        text = repo.show_file("HEAD", m) or ""
        if name == "package.json":
            try:
                scripts = (json.loads(text) or {}).get("scripts", {})
            except json.JSONDecodeError:
                scripts = {}
            runner = (
                "pnpm"
                if f"{'' if d == '.' else d + '/'}pnpm-lock.yaml" in files
                else "yarn"
                if f"{'' if d == '.' else d + '/'}yarn.lock" in files
                else "npm"
            )
            install = {
                "pnpm": "pnpm install --frozen-lockfile",
                "yarn": "yarn install --frozen-lockfile",
                "npm": "npm ci",
            }[runner]
            facts.setup_commands.append(prefix + install)
            tag = re.sub(r"[^a-z0-9]+", "-", d.lower()).strip("-") or "root"
            for script, kind in (
                ("build", "build"),
                ("typecheck", "typecheck"),
                ("type-check", "typecheck"),
                ("lint", "lint"),
                ("test", "unit"),
            ):
                if script in scripts:
                    facts.candidate_commands.append(
                        _cmd(f"{tag}-{script}", kind, f"{prefix}{runner} run {script}", f"script '{script}' in {m}")
                    )
        elif name in ("pyproject.toml", "requirements.txt"):
            low = text.lower()
            has_tests = any(t.endswith(".py") for t in tests)
            tag = re.sub(r"[^a-z0-9]+", "-", d.lower()).strip("-") or "py"
            if "pytest" in low or has_tests:
                facts.candidate_commands.append(
                    _cmd(
                        f"{tag}-pytest",
                        "unit",
                        f"{prefix}python -m pytest -q",
                        f"pytest referenced in {m} or Python tests present",
                    )
                )
            if "ruff" in low:
                facts.candidate_commands.append(_cmd(f"{tag}-ruff", "lint", f"{prefix}ruff check .", f"ruff in {m}"))
            if "mypy" in low:
                facts.candidate_commands.append(_cmd(f"{tag}-mypy", "typecheck", f"{prefix}mypy .", f"mypy in {m}"))
        elif name == "go.mod":
            facts.candidate_commands += [
                _cmd("go-test", "unit", f"{prefix}go test ./...", "go module"),
                _cmd("go-vet", "lint", f"{prefix}go vet ./...", "go module"),
            ]
        elif name == "Cargo.toml":
            facts.candidate_commands.append(_cmd("cargo-test", "unit", f"{prefix}cargo test", "cargo manifest"))
        elif name == "Makefile":
            for target in ("test", "lint", "check"):
                if re.search(rf"^{target}\s*:", text, re.M):
                    facts.candidate_commands.append(
                        _cmd(
                            f"make-{target}",
                            "unit" if target == "test" else "lint",
                            f"{prefix}make {target}",
                            f"Makefile target {target}",
                        )
                    )
    if ".gitleaks.toml" in files:
        facts.candidate_commands.append(
            _cmd("gitleaks", "secrets", "gitleaks detect --no-git --source .", ".gitleaks.toml present")
        )
    if any(f in files for f in (".semgrep.yml", ".semgrep.yaml")):
        facts.candidate_commands.append(
            _cmd("semgrep", "sast", "semgrep scan --error --config .semgrep.yml", "semgrep config present")
        )
    seen = set()
    unique = []
    for c in facts.candidate_commands:
        if c["id"] not in seen:
            seen.add(c["id"])
            unique.append(c)
    facts.candidate_commands = unique
    facts.setup_commands = list(dict.fromkeys(facts.setup_commands))
    return facts


@dataclass
class OnboardingResult:
    onboarding_id: str
    package_dir: Path
    installed: list[str]
    skipped: list[str]
    baseline: list[CheckResult]
    gaps: list[str]
    ready_for_autonomous: bool
    approved: bool


def _header(title: str, source: str) -> str:
    date = datetime.now(UTC).date().isoformat()
    return (
        f"# {title}\n\n> Proposed by `ai-team onboard` on {date} ({source}). Review and correct before relying on it. "
        "Unknown or inapplicable information is marked explicitly.\n\n"
    )


def merge_agents_md(existing: str | None, section: str) -> str:
    block = f"{AGENTS_BEGIN}\n{section.strip()}\n{AGENTS_END}\n"
    if not existing:
        return "# AGENTS.md\n\n" + block
    if AGENTS_BEGIN in existing and AGENTS_END in existing:
        pre, rest = existing.split(AGENTS_BEGIN, 1)
        _, post = rest.split(AGENTS_END, 1)
        return pre + block + post.lstrip("\n")
    return existing.rstrip() + "\n\n" + block


def agents_section(config: TeamConfig, has_claude_md: bool) -> str:
    lines = [
        "## AI engineering team (ai-team)",
        "",
        "This section is a map. Details live in `.ai-team/`:",
        "",
        "| Topic | File |",
        "|---|---|",
    ]
    for f in DOC_FILES:
        lines.append(f"| {f.removesuffix('.md').replace('_', ' ')} | `.ai-team/{f}` |")
    lines += ["| enforced configuration | `.ai-team/config.yaml` |", ""]
    if has_claude_md:
        lines += ["Existing instructions in `CLAUDE.md` remain authoritative for coding conventions.", ""]
    lines += [
        "Rules enforced by the ai-team application (not by this file):",
        f"- Independent QA tests live in {', '.join(f'`{p}`' for p in config.tests.qa_test_paths)}; only the QA agent may change them.",
        "- Agents never merge, deploy, or publish; humans review every pull request.",
        "- `.ai-team/`, `AGENTS.md`, `CLAUDE.md` and CI configuration are protected from agent edits.",
    ]
    return "\n".join(lines)


class OnboardingService:
    def __init__(
        self,
        store: StateStore,
        provider: CodingAgentProvider,
        repo_path: Path,
        *,
        approver=None,
        on_event=None,
        include_security: bool | None = None,
        environment=None,
    ):
        if not GitRepo.is_repository(repo_path):
            raise OnboardingError(f"{repo_path} is not a git repository")
        self.repo = GitRepo(GitRepo(repo_path).toplevel())
        self.store = store
        self.provider = provider
        self.approver = approver
        self.on_event = on_event or (lambda k, m: None)
        self.include_security = include_security
        self._env = environment
        self.onboarding_id = datetime.now(UTC).strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        self.dir = store.root / "onboarding" / self.onboarding_id
        self.dir.mkdir(parents=True, exist_ok=True)

    def _approval(self, kind: ApprovalKind, summary: str, proposal: dict) -> bool:
        ap = self.store.create_approval(
            Approval(
                approval_id=self.store.new_approval_id(None, kind.value),
                run_id=None,
                kind=kind,
                summary=summary,
                proposal=proposal,
                requires_human=True,
            )
        )
        decision = self.approver.decide(ap) if self.approver else None
        if decision is None:
            self.on_event("approval", f"approval {ap.approval_id} left pending (no interactive approver)")
            return False
        ap = self.store.record_approval_response(
            ap.approval_id,
            ApprovalStatus.APPROVED if decision[0] else ApprovalStatus.REJECTED,
            decision[1],
            decision[2],
        )
        return ap.status == ApprovalStatus.APPROVED

    async def run(self) -> OnboardingResult:
        repo = self.repo
        try:
            base_config = load_repo_config(repo.path) if (repo.path / CONFIG_RELATIVE_PATH).exists() else TeamConfig()
        except ConfigError as exc:
            self.on_event(
                "warning", f"existing configuration is invalid and will be replaced by a proposal: {exc.messages}"
            )
            base_config = TeamConfig()
        head = (
            repo.resolve(base_config.repository.default_branch)
            if repo.try_resolve(base_config.repository.default_branch)
            else repo.head()
        )
        facts = discover(repo, base_config)
        self.on_event(
            "discovery",
            f"{facts.file_count} tracked files; languages: {', '.join(facts.languages) or 'unknown'}; "
            f"{facts.test_files} test files; {len(facts.candidate_commands)} candidate commands",
        )
        (self.dir / "facts.json").write_text(json.dumps(facts.__dict__, indent=2))

        checkout = self.dir / "checkout"
        repo.add_worktree(checkout, None, head)
        try:
            return await self._run(base_config, facts, checkout, head)
        finally:
            repo.remove_worktree(checkout, force=True)

    async def _run(
        self, base_config: TeamConfig, facts: RepositoryFacts, checkout: Path, head: str
    ) -> OnboardingResult:
        runner = AgentRunner(self.store, self.provider, base_config, None)
        docs = []
        for d in facts.existing_docs[:8]:
            text = self.repo.show_file(head, d) or ""
            docs.append(untrusted(f"repository-doc:{d}", text[:6000]))
        common = (
            f"Repository facts discovered deterministically:\n{json.dumps(facts.__dict__, indent=2)[:8000]}\n\n"
            + "\n\n".join(docs)
        )
        ctx = {"facts": facts.__dict__}

        self.on_event("agent", "architect → onboard_architect")
        arch_res = await runner.invoke(
            Role.ARCHITECT,
            "onboard_architect",
            "Investigate this repository's architecture, entry points, business rules, conventions, database and "
            "development environment WITHOUT modifying anything. Identify frontend/backend/shared source paths as "
            "glob patterns. Mark unknown information explicitly as 'Unknown'.\n\n" + common,
            checkout,
            context=ctx,
        )
        self.on_event("agent", "qa_reviewer → onboard_qa")
        qa_res = await runner.invoke(
            Role.QA_REVIEWER,
            "onboard_qa",
            "Investigate the testing infrastructure and testability: frameworks, test/build/typecheck/lint commands, "
            "required test databases/services, setup commands and known failures. Propose verification commands only "
            "if they exist in the repository. Recommend where independent QA tests should live.\n\n" + common,
            checkout,
            context=ctx,
        )
        include_sec = self.include_security if self.include_security is not None else bool(facts.sensitive_paths)
        sec_res = None
        if include_sec:
            self.on_event("agent", "security_engineer → onboard_security")
            sec_res = await runner.invoke(
                Role.SECURITY_ENGINEER,
                "onboard_security",
                "Investigate authentication, authorization, data isolation, sensitive data handling, secret management, "
                "and existing security scanning. Propose security guidelines and existing security commands.\n\n"
                + common,
                checkout,
                context=ctx,
            )
        arch = arch_res.output if arch_res.ok else None
        qa = qa_res.output if qa_res.ok else None
        sec = sec_res.output if (sec_res and sec_res.ok) else None
        gaps: list[str] = []
        for name, res in (("architect", arch_res), ("qa", qa_res), ("security", sec_res)):
            if res is not None and not res.ok:
                gaps.append(f"{name} investigation failed: {res.status} {res.error or ''}"[:300])
        assert arch is None or isinstance(arch, ArchitectOnboarding)
        assert qa is None or isinstance(qa, QAOnboarding)
        assert sec is None or isinstance(sec, SecurityOnboarding)

        config = self._propose_config(base_config, facts, arch, qa, sec, gaps)
        commands = config.effective_verification_commands()
        if not commands:
            gaps.append(
                "no verification commands could be identified; autonomous implementation is not safe until "
                "testing infrastructure is established (recommend a separate engineering ticket)"
            )
        if facts.test_files == 0:
            gaps.append("no automated tests were found in the repository")

        # ---- approval to execute newly discovered commands
        baseline: list[CheckResult] = []
        cmd_list = [f"setup: {c}" for c in config.execution.setup_commands] + [f"{c.id}: {c.command}" for c in commands]
        if cmd_list:
            approved = self._approval(
                ApprovalKind.ONBOARDING_COMMANDS,
                "Execute these discovered commands to establish a baseline?\n" + "\n".join(cmd_list),
                {"commands": cmd_list},
            )
            if approved:
                baseline = await self._baseline(config, checkout, head, gaps)
            else:
                gaps.append("baseline checks were not executed (not approved)")
        _, config_hash = config.snapshot()

        package = self.dir / "proposed"
        files = self._write_package(package, config, facts, arch, qa, sec, baseline, gaps)
        existing = [f for f in files if (self.repo.path / f).exists()]
        summary = (
            f"Install onboarding package ({len(files)} files) into {self.repo.path}?\n"
            f"New: {', '.join(f for f in files if f not in existing) or 'none'}\n"
            f"Existing files that will be updated: {', '.join(existing) or 'none'} "
            "(AGENTS.md is merged, never replaced)\n"
            f"Review at: {package}"
        )
        approved = self._approval(
            ApprovalKind.ONBOARDING_PACKAGE,
            summary,
            {"files": files, "package": str(package), "config_hash": config_hash},
        )
        installed, skipped = [], []
        if approved:
            installed, skipped = self._install(package, files)
        ready = (
            bool(commands)
            and bool(baseline)
            and all(b.status == CheckStatus.PASSED or not b.required for b in baseline)
            and approved
        )
        self.store.put_repository(
            str(self.repo.path),
            {
                "onboarding_id": self.onboarding_id,
                "installed": approved,
                "config_hash": config_hash,
                "ready_for_autonomous": ready,
                "gaps": gaps,
                "head": head,
            },
        )
        return OnboardingResult(self.onboarding_id, package, installed, skipped, baseline, gaps, ready, approved)

    def _propose_config(self, base: TeamConfig, facts: RepositoryFacts, arch, qa, sec, gaps: list[str]) -> TeamConfig:
        data = base.model_dump(mode="json")
        if self.repo.current_branch() and not self.repo.try_resolve(base.repository.default_branch):
            data["repository"]["default_branch"] = self.repo.current_branch()
        scopes = data["scopes"]
        if not (scopes["frontend"] or scopes["backend"] or scopes["shared"]):
            if arch is not None:
                scopes["frontend"] = arch.frontend_paths or facts.suggested_frontend_paths
                scopes["backend"] = arch.backend_paths or facts.suggested_backend_paths
                scopes["shared"] = arch.shared_paths
            else:
                scopes["frontend"], scopes["backend"] = facts.suggested_frontend_paths, facts.suggested_backend_paths
        if not (scopes["frontend"] or scopes["backend"]):
            gaps.append("frontend/backend modification scopes are unknown; every plan will need scope approval")
        if qa is not None:
            if qa.qa_test_paths:
                data["tests"]["qa_test_paths"] = qa.qa_test_paths
            if qa.test_config_paths:
                data["tests"]["test_config_paths"] = sorted(
                    set(data["tests"]["test_config_paths"]) | set(qa.test_config_paths)
                )
            if qa.setup_commands and not data["execution"]["setup_commands"]:
                data["execution"]["setup_commands"] = qa.setup_commands
            gaps += qa.gaps
        if not data["execution"]["setup_commands"]:
            data["execution"]["setup_commands"] = facts.setup_commands
        if sec is not None:
            if sec.security_test_paths:
                data["tests"]["security_test_paths"] = sec.security_test_paths
            gaps += sec.gaps
        if not data["verification"]["commands"]:
            proposals = [c.model_dump() for c in (qa.commands if qa else [])] + [
                c.model_dump() for c in (sec.commands if sec else [])
            ]
            if not proposals:
                proposals = facts.candidate_commands
            cmds, seen = [], set()
            for p in proposals:
                cid = re.sub(r"[^a-z0-9_-]+", "-", str(p.get("id", "")).lower()).strip("-") or f"check-{len(cmds) + 1}"
                if cid in seen or not p.get("command"):
                    continue
                seen.add(cid)
                kind = (
                    p.get("kind")
                    if p.get("kind")
                    in (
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
                    else "other"
                )
                cmds.append(
                    {"id": cid, "kind": kind, "command": p["command"], "required": bool(p.get("required", True))}
                )
            data["verification"]["commands"] = cmds
        try:
            return parse_config(data)
        except ConfigError as exc:
            gaps.append(f"proposed configuration was invalid ({'; '.join(exc.messages)}); defaults kept")
            return base

    async def _baseline(self, config: TeamConfig, checkout: Path, head: str, gaps: list[str]) -> list[CheckResult]:
        try:
            env = self._env or get_environment(config)
            unavailable = ""
        except IsolationUnavailableError as exc:
            env, unavailable = None, str(exc)
            gaps.append(f"baseline checks not run: {exc}")
        out_dir = self.dir / "baseline"
        if env is not None:
            for i, setup in enumerate(config.execution.setup_commands, 1):
                res = await env.run(
                    setup,
                    checkout,
                    output_path=out_dir / f"setup-{i}.log",
                    timeout=config.execution.command_timeout_seconds,
                    network=True,
                )
                self.on_event("setup", f"setup '{setup}' exit={res.exit_code}")
                if res.exit_code != 0:
                    gaps.append(f"setup command failed: {setup} (exit {res.exit_code})")
        _, h = config.snapshot()
        results = await run_checks(
            env,
            config.effective_verification_commands(),
            workdir=checkout,
            commit_sha=head,
            config=config,
            config_hash=h,
            output_dir=out_dir,
            run_id=None,
            phase="baseline",
            unavailable_reason=unavailable,
        )
        for r in results:
            self.store.add_check(r)
            self.on_event("baseline", f"{r.check_id}: {r.status.value} ({r.detail})")
            if r.status == CheckStatus.FAILED:
                gaps.append(f"baseline check '{r.check_id}' fails before any change (pre-existing): {r.detail}")
            elif r.status != CheckStatus.PASSED:
                gaps.append(f"baseline check '{r.check_id}' is {r.status.value}")
        return results

    def _write_package(
        self,
        package: Path,
        config: TeamConfig,
        facts: RepositoryFacts,
        arch,
        qa,
        sec,
        baseline: list[CheckResult],
        gaps: list[str],
    ) -> list[str]:
        if package.exists():
            shutil.rmtree(package)
        (package / ".ai-team").mkdir(parents=True)
        unknown = "Unknown – not determined during onboarding."
        src = f"provider: {self.provider.name}" + (
            " — MOCKED content, not a real investigation" if self.provider.name == "mock" else ""
        )

        def put(name: str, title: str, body: str | None) -> None:
            (package / ".ai-team" / name).write_text(_header(title, src) + ((body or "").strip() or unknown) + "\n")

        put(
            "architecture.md",
            "Architecture",
            (
                f"Technologies: {', '.join(arch.technologies)}\n\n{arch.architecture}"
                + ("\n\n## Unknowns\n" + "\n".join(f"- {u}" for u in arch.unknowns) if arch.unknowns else "")
            )
            if arch
            else None,
        )
        put("business_rules.md", "Business rules", arch.business_rules if arch else None)
        put("frontend_guidelines.md", "Frontend guidelines", arch.frontend_guidelines if arch else None)
        put("backend_guidelines.md", "Backend guidelines", arch.backend_guidelines if arch else None)
        put("database_schema.md", "Database schema", arch.database_schema if arch else None)
        put("development_environment.md", "Development environment", arch.development_environment if arch else None)
        put(
            "security_guidelines.md",
            "Security guidelines",
            sec.security_guidelines
            if sec
            else "Not investigated during onboarding (no sensitive indicators found or security agent not run).",
        )
        put("testing_guidelines.md", "Testing guidelines", qa.testing_guidelines if qa else None)
        put("testing_strategy.md", "Testing strategy", qa.testing_strategy if qa else None)
        put(
            "test_environment.md",
            "Test environment",
            (qa.test_environment if qa else unknown)
            + f"\n\n## Execution environment\n\nIsolation: `{config.execution.isolation}`. Services: {config.execution.services or 'none declared'}.",
        )
        rows = ["| Check | Command | Status | Exit | Detail |", "|---|---|---|---|---|"]
        rows += [f"| {b.check_id} | `{b.command}` | {b.status.value} | {b.exit_code} | {b.detail} |" for b in baseline]
        report = (
            "## Baseline results\n\n"
            + ("\n".join(rows) if baseline else "No baseline checks were executed.")
            + "\n\n## Verification gaps\n\n"
            + ("\n".join(f"- {g}" for g in gaps) or "None identified.")
            + f"\n\n## Discovery\n\n- Languages: {', '.join(facts.languages) or 'unknown'}\n- Test files: {facts.test_files}"
            + f"\n- CI files: {', '.join(facts.ci_files) or 'none'}\n"
        )
        put("baseline_test_report.md", "Baseline test report", report)
        (package / ".ai-team" / "config.yaml").write_text(
            "# ai-team configuration – enforced by the application. See docs/configuration.md.\n"
            + dump_config_yaml(config)
        )
        existing_agents = (
            (self.repo.path / "AGENTS.md").read_text() if (self.repo.path / "AGENTS.md").exists() else None
        )
        (package / "AGENTS.md").write_text(
            merge_agents_md(existing_agents, agents_section(config, (self.repo.path / "CLAUDE.md").exists()))
        )
        return ["AGENTS.md", ".ai-team/config.yaml"] + [f".ai-team/{f}" for f in DOC_FILES]

    def _install(self, package: Path, files: list[str]) -> tuple[list[str], list[str]]:
        installed, skipped = [], []
        for rel in files:
            src, dst = package / rel, self.repo.path / rel
            if dst.is_symlink():
                skipped.append(f"{rel} (is a symlink; not overwritten)")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            installed.append(rel)
        if any(f.endswith("config.yaml") for f in installed):
            yaml.safe_load((self.repo.path / CONFIG_RELATIVE_PATH).read_text())  # sanity check
            load_repo_config(self.repo.path)
        return installed, skipped
