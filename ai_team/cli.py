"""ai-team command line interface (Typer + Rich)."""

from __future__ import annotations

import asyncio
import getpass
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Annotated

import typer
import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from ai_team import __version__
from ai_team.agents.mock_provider import MockAgentProvider
from ai_team.configuration import ConfigError, load_repo_config
from ai_team.models import (
    WAITING_STATUSES,
    Approval,
    ApprovalKind,
    ApprovalStatus,
    AssignmentStatus,
    RunStatus,
    Ticket,
)
from ai_team.orchestrator import Orchestrator, RunError, compute_readiness, create_run
from ai_team.policies import finding_is_blocking
from ai_team.services.worktrees import GitRepo
from ai_team.state import RunLockedError, StateError, StateStore

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Coordinate a team of AI software engineering agents on an existing repository.",
)
console = Console(highlight=False)
err = Console(stderr=True, highlight=False)

StateDirOpt = Annotated[
    Path | None, typer.Option("--state-dir", help="State directory (default ~/.ai-team or $AI_TEAM_STATE_DIR)")
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable JSON output")]
RunOpt = Annotated[str, typer.Option("--run", help="Run ID")]


def _store(state_dir: Path | None) -> StateStore:
    return StateStore(state_dir)


def _fail(msg: str, code: int = 1) -> None:
    err.print(f"[bold red]error:[/] {msg}")
    raise typer.Exit(code)


def _print_json(data) -> None:
    sys.stdout.write(json.dumps(data, indent=2, default=str) + "\n")


def _has_provider_credentials() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY")) or any(
        os.environ.get(k)
        for k in (
            "CLAUDE_CODE_USE_BEDROCK",
            "CLAUDE_CODE_USE_VERTEX",
            "CLAUDE_CODE_USE_FOUNDRY",
            "CLAUDE_CODE_USE_ANTHROPIC_AWS",
            "ANTHROPIC_BASE_URL",
        )
    )


def make_provider(name: str, store: StateStore, mock_script: Path | None = None):
    if name == "mock":
        return MockAgentProvider.from_yaml(mock_script) if mock_script else MockAgentProvider()
    if not _has_provider_credentials():
        _fail(
            "no Claude credentials found. Set ANTHROPIC_API_KEY (see README 'Claude API authentication'), "
            "or use --provider mock for an offline, mocked run."
        )
    from ai_team.agents.claude_provider import ClaudeAgentProvider

    return ClaudeAgentProvider(store.root)


class CliApprover:
    """Interactive human approvals in the terminal. Never used when stdin is not a TTY."""

    def __init__(self, auto_yes: bool = False):
        self.auto_yes = auto_yes
        self.identity = f"human:cli:{getpass.getuser()}"

    def decide(self, approval: Approval):
        console.print(
            Panel(
                approval.summary,
                title=f"[bold yellow]Decision required[/] {approval.approval_id} ({approval.kind.value})",
            )
        )
        if approval.kind == ApprovalKind.TEST_CHANGE and approval.proposal.get("diff"):
            console.print(Panel(approval.proposal["diff"][:6000], title="Proposed change to independent tests"))
        if self.auto_yes and approval.kind in (ApprovalKind.ONBOARDING_COMMANDS, ApprovalKind.ONBOARDING_PACKAGE):
            console.print("[dim]--yes given: approved by the invoking human[/]")
            return True, "approved via --yes", self.identity + ":--yes"
        if not sys.stdin.isatty():
            return None
        if approval.kind == ApprovalKind.CLARIFICATION:
            answer = typer.prompt("Your answers (or type REJECT to stop the run)")
            if answer.strip().upper() == "REJECT":
                return False, "rejected", self.identity
            return True, answer, self.identity
        choice = typer.prompt("approve / reject / later", default="later").strip().lower()
        if choice.startswith("a"):
            comment = typer.prompt("Comment (optional)", default="", show_default=False)
            return True, comment or "approved", self.identity
        if choice.startswith("r"):
            reason = typer.prompt("Reason / feedback for the agents")
            return False, reason, self.identity
        return None


def _on_event(kind: str, message: str, *, stream: Console | None = None) -> None:
    style = {
        "status": "bold cyan",
        "agent": "magenta",
        "approval": "yellow",
        "unauthorized_changes": "bold red",
        "assignment_failed": "red",
        "agent_failed": "red",
        "verification": "green",
        "review": "blue",
        "warning": "yellow",
    }.get(kind, "white")
    (stream or console).print(f"[{style}]{kind:>14}[/] {message}")


def _drive(store: StateStore, run_id: str, provider, approver, *, quiet: bool = False) -> None:
    """Advance a run. With quiet=True (JSON mode) progress goes to stderr so stdout stays valid JSON."""
    sink = (lambda k, m: _on_event(k, m, stream=err)) if quiet else _on_event
    orch = Orchestrator(store, provider, run_id, approver=approver, on_event=sink)
    try:
        asyncio.run(orch.advance())
    except RunLockedError as exc:
        _fail(str(exc))
    except KeyboardInterrupt:
        err.print("[yellow]interrupted – state is saved; continue with[/] ai-team resume --run " + run_id)
        raise typer.Exit(130) from None


# --------------------------------------------------------------------------- commands


@app.command()
def doctor(state_dir: StateDirOpt = None, as_json: JsonOpt = False) -> None:
    """Check prerequisites: Python, SDK, Claude CLI, credentials, git, gh, Docker, state directory."""
    from ai_team.agents.claude_provider import SDK_VERSION, filter_env, find_real_cli
    from ai_team.services.environments import docker_available

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, required: bool = True) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "required": required})

    add("python", sys.version_info >= (3, 12), platform.python_version())
    try:
        import claude_agent_sdk

        add(
            "claude-agent-sdk",
            claude_agent_sdk.__version__ == SDK_VERSION,
            f"{claude_agent_sdk.__version__} (tested with {SDK_VERSION})",
        )
    except ImportError as exc:
        add("claude-agent-sdk", False, str(exc))
    try:
        add("claude CLI", True, find_real_cli())
    except FileNotFoundError as exc:
        add("claude CLI", False, str(exc))
    add(
        "provider credentials",
        _has_provider_credentials(),
        "found" if _has_provider_credentials() else "ANTHROPIC_API_KEY not set (only --provider mock will work)",
        required=False,
    )
    dropped = sorted(set(os.environ) - set(filter_env(dict(os.environ), [])))
    add("agent env scrubbing", True, f"{len(dropped)} host environment variables would be withheld from agents")
    git = shutil.which("git")
    add(
        "git",
        bool(git),
        subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip() if git else "not found",
    )
    gh = shutil.which("gh")
    if gh:
        auth = subprocess.run([gh, "auth", "status"], capture_output=True, text=True)
        add(
            "gh",
            auth.returncode == 0,
            "authenticated" if auth.returncode == 0 else "installed, not authenticated",
            required=False,
        )
    else:
        add("gh", False, "not installed (needed for --issue and publish)", required=False)
    ok, detail = docker_available()
    add("docker", ok, detail, required=False)
    try:
        store = _store(state_dir)
        add("state directory", True, str(store.root))
    except OSError as exc:
        add("state directory", False, str(exc))
    if as_json:
        _print_json({"version": __version__, "checks": checks})
        return
    t = Table(title=f"ai-team {__version__} doctor")
    t.add_column("Check")
    t.add_column("Status")
    t.add_column("Detail")
    for c in checks:
        status = "[green]ok[/]" if c["ok"] else ("[red]missing[/]" if c["required"] else "[yellow]warning[/]")
        t.add_row(c["check"], status, c["detail"])
    console.print(t)
    if not any(c["check"] == "docker" and c["ok"] for c in checks):
        console.print(
            "[yellow]Docker is unavailable: runs configured with isolation 'docker' will pause instead of "
            "executing commands (fail-closed).[/]"
        )
    if any(not c["ok"] and c["required"] for c in checks):
        raise typer.Exit(1)


@app.command()
def onboard(
    repo: Annotated[Path, typer.Option("--repo", help="Path to the target git repository")],
    provider: Annotated[str, typer.Option(help="claude | mock")] = "claude",
    security: Annotated[
        bool | None, typer.Option("--security/--no-security", help="Force security investigation on/off")
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Approve executing discovered commands and installing the package")
    ] = False,
    mock_script: Annotated[Path | None, typer.Option(help="YAML mock responses (with --provider mock)")] = None,
    state_dir: StateDirOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Investigate a repository and propose/install .ai-team documentation and configuration."""
    from ai_team.services.onboarding import OnboardingError, OnboardingService

    store = _store(state_dir)
    prov = make_provider(provider, store, mock_script)
    try:
        svc = OnboardingService(
            store,
            prov,
            repo.resolve(),
            approver=CliApprover(auto_yes=yes),
            on_event=_on_event if not as_json else (lambda k, m: _on_event(k, m, stream=err)),
            include_security=security,
        )
        result = asyncio.run(svc.run())
    except OnboardingError as exc:
        _fail(str(exc))
    data = {
        "onboarding_id": result.onboarding_id,
        "package_dir": str(result.package_dir),
        "approved": result.approved,
        "installed": result.installed,
        "skipped": result.skipped,
        "gaps": result.gaps,
        "ready_for_autonomous": result.ready_for_autonomous,
        "mocked": provider == "mock",
        "baseline": [b.model_dump() for b in result.baseline],
    }
    if as_json:
        _print_json(data)
        return
    console.print(
        Panel(
            f"Package: {result.package_dir}\nInstalled: {', '.join(result.installed) or 'nothing (not approved)'}\n"
            f"Ready for autonomous implementation: {'yes' if result.ready_for_autonomous else '[yellow]no[/]'}\n"
            + ("Gaps:\n" + "\n".join(f"  - {g}" for g in result.gaps) if result.gaps else "No gaps recorded."),
            title="Onboarding result" + (" [MOCKED]" if provider == "mock" else ""),
        )
    )
    if result.installed:
        console.print("Review the files, then commit them: [bold]git add AGENTS.md .ai-team && git commit[/]")


@app.command()
def run(
    repo: Annotated[Path, typer.Option("--repo", help="Path to the target git repository")],
    issue: Annotated[int | None, typer.Option("--issue", help="GitHub issue number")] = None,
    ticket_file: Annotated[Path | None, typer.Option("--ticket-file", help="Local YAML ticket")] = None,
    mode: Annotated[str | None, typer.Option(help="interactive | autonomous (default from config)")] = None,
    provider: Annotated[str | None, typer.Option(help="claude | mock (default from config)")] = None,
    mock_script: Annotated[Path | None, typer.Option(help="YAML mock responses (with --provider mock)")] = None,
    state_dir: StateDirOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Start an engineering run for a GitHub issue or a local ticket file."""
    if (issue is None) == (ticket_file is None):
        _fail("provide exactly one of --issue or --ticket-file")
    if mode not in (None, "interactive", "autonomous"):
        _fail("--mode must be interactive or autonomous")
    store = _store(state_dir)
    repo = repo.resolve()
    if not repo.is_dir():
        _fail(f"{repo} does not exist or is not a directory")
    if not GitRepo.is_repository(repo):
        _fail(f"{repo} is not a git repository")
    try:
        config = load_repo_config(repo)
    except ConfigError as exc:
        _fail(f"{exc}\nRun `ai-team onboard --repo {repo}` first.")
    if ticket_file is not None:
        try:
            ticket = Ticket.model_validate({"source": "local", **(yaml.safe_load(ticket_file.read_text()) or {})})
        except Exception as exc:
            _fail(f"invalid ticket file {ticket_file}: {exc}")
    else:
        from ai_team.services.github import GitHubClient, GitHubError

        try:
            ticket = GitHubClient(repo).fetch_issue(issue, config.github.repository)  # type: ignore[arg-type]
        except GitHubError as exc:
            _fail(str(exc))
        if (ticket.issue_state or "").upper() != "OPEN":
            err.print(f"[yellow]warning: issue #{issue} is {ticket.issue_state}[/]")
    try:
        run_rec = create_run(store, repo, ticket, mode=mode, provider_name=provider, config=config)
    except (RunError, ConfigError) as exc:
        _fail(str(exc))
    prov = make_provider(run_rec.provider, store, mock_script)
    if not as_json:
        console.print(
            Panel(
                f"Run [bold]{run_rec.run_id}[/]\nTicket: {ticket.title}\nMode: {run_rec.mode}  Provider: "
                f"{run_rec.provider}{' [MOCKED]' if run_rec.provider == 'mock' else ''}\n"
                f"Base: {run_rec.base_ref}@{run_rec.base_commit[:12]}",
                title="ai-team run",
            )
        )
    _drive(store, run_rec.run_id, prov, CliApprover() if not as_json else None, quiet=as_json)
    if as_json:
        _print_json(_status_data(store, run_rec.run_id))
    else:
        _show_status(store, run_rec.run_id)


@app.command()
def resume(
    run_id: RunOpt,
    mock_script: Annotated[Path | None, typer.Option(help="YAML mock responses for a mock run")] = None,
    state_dir: StateDirOpt = None,
) -> None:
    """Resume an interrupted or waiting run (after approvals/answers)."""
    store = _store(state_dir)
    try:
        run_rec = store.get_run(run_id)
    except StateError as exc:
        _fail(str(exc))
    if run_rec.status in (RunStatus.PUBLISHED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.READY_FOR_REVIEW):
        console.print(f"Run is {run_rec.status.value}; nothing to resume.")
        return
    _drive(store, run_id, make_provider(run_rec.provider, store, mock_script), CliApprover())
    _show_status(store, run_id)


@app.command()
def approve(
    run_id: RunOpt,
    approval_id: Annotated[str, typer.Option("--approval", help="Approval ID (see `ai-team pending`)")],
    reject: Annotated[bool, typer.Option("--reject", help="Reject instead of approve")] = False,
    message: Annotated[str, typer.Option("--message", "-m", help="Comment, feedback, or answers to questions")] = "",
    state_dir: StateDirOpt = None,
) -> None:
    """Record a human decision (approve/reject or answer clarification questions)."""
    store = _store(state_dir)
    try:
        ap = store.get_approval(approval_id)
        if ap.run_id != run_id:
            _fail(f"approval {approval_id} does not belong to run {run_id}")
        if ap.kind == ApprovalKind.CLARIFICATION and not reject and not message:
            _fail("answer the clarification questions with --message")
        ap = store.record_approval_response(
            approval_id,
            ApprovalStatus.REJECTED if reject else ApprovalStatus.APPROVED,
            message or ("rejected" if reject else "approved"),
            f"human:cli:{getpass.getuser()}",
        )
    except StateError as exc:
        _fail(str(exc))
    console.print(f"{ap.approval_id} → [bold]{ap.status.value}[/]. Continue with: ai-team resume --run {run_id}")


@app.command()
def pending(
    run_id: Annotated[str | None, typer.Option("--run")] = None, state_dir: StateDirOpt = None, as_json: JsonOpt = False
) -> None:
    """List pending human decisions."""
    store = _store(state_dir)
    items = store.list_approvals(run_id, ApprovalStatus.PENDING)
    if as_json:
        _print_json([a.model_dump() for a in items])
        return
    if not items:
        console.print("No pending decisions.")
    for a in items:
        console.print(Panel(a.summary, title=f"{a.approval_id} · run {a.run_id} · {a.kind.value}"))


@app.command()
def status(run_id: RunOpt, state_dir: StateDirOpt = None, as_json: JsonOpt = False) -> None:
    """Show the current state of a run."""
    store = _store(state_dir)
    try:
        if as_json:
            _print_json(_status_data(store, run_id))
        else:
            _show_status(store, run_id)
    except StateError as exc:
        _fail(str(exc))


@app.command()
def inspect(
    run_id: RunOpt,
    state_dir: StateDirOpt = None,
    as_json: JsonOpt = False,
    events: Annotated[int, typer.Option(help="Number of recent events")] = 40,
) -> None:
    """Show full run details: requirements, plan, assignments, checks, findings, approvals, attempts, events."""
    store = _store(state_dir)
    try:
        data = _status_data(store, run_id)
    except StateError as exc:
        _fail(str(exc))
    data["requirements"] = store.get_document(run_id, "requirements")
    data["plan"] = store.get_document(run_id, "plan")
    data["test_cases"] = store.list_test_cases(run_id)
    data["approvals"] = [a.model_dump() for a in store.list_approvals(run_id)]
    data["attempts"] = [a.model_dump() for a in store.list_attempts(run_id)]
    data["all_checks"] = [c.model_dump() for c in store.list_checks(run_id)]
    data["workspaces"] = store.list_workspaces(run_id)
    data["events"] = store.list_events(run_id, events)
    data["run_dir"] = str(store.run_dir(run_id))
    if as_json:
        _print_json(data)
        return
    _show_status(store, run_id)
    t = Table(title="Agent attempts (actual execution metadata)")
    for col in ("#", "role", "purpose", "assignment", "status", "turns", "cost $", "denials"):
        t.add_column(col)
    for a in data["attempts"]:
        t.add_row(
            str(a["attempt_id"]),
            a["role"],
            a["purpose"],
            a["assignment_id"] or "",
            a["status"],
            str(a["num_turns"] or ""),
            f"{a['cost_usd']:.4f}" if a["cost_usd"] is not None else "n/a",
            str(len(a["tool_denials"])),
        )
    console.print(t)
    t = Table(title="Approvals")
    for col in ("id", "kind", "version", "status", "responder"):
        t.add_column(col)
    for a in data["approvals"]:
        t.add_row(a["approval_id"], a["kind"], str(a["subject_version"]), a["status"], a["responder"] or "")
    console.print(t)
    console.print("[bold]Recent events[/]")
    for e in data["events"]:
        console.print(f"[dim]{e['ts']}[/] {e['type']:>18} {e['message']}")
    console.print(f"\nArtifacts and logs: {data['run_dir']}")


@app.command("list")
def list_runs(
    repo: Annotated[Path | None, typer.Option("--repo")] = None, state_dir: StateDirOpt = None, as_json: JsonOpt = False
) -> None:
    """List engineering runs."""
    store = _store(state_dir)
    runs = store.list_runs(str(repo.resolve()) if repo else None)
    if as_json:
        _print_json(
            [
                {
                    "run_id": r.run_id,
                    "status": r.status.value,
                    "title": r.ticket.title,
                    "repo": r.repo_path,
                    "mode": r.mode,
                    "provider": r.provider,
                    "created_at": r.created_at,
                    "pr_url": r.pr_url,
                }
                for r in runs
            ]
        )
        return
    t = Table(title="Engineering runs")
    for col in ("run", "status", "mode", "provider", "title", "created"):
        t.add_column(col)
    for r in runs:
        t.add_row(r.run_id, r.status.value, r.mode, r.provider, r.ticket.title[:50], r.created_at)
    console.print(t)


@app.command()
def publish(
    run_id: RunOpt,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm publication without an interactive prompt")] = False,
    accept_stale_base: Annotated[
        bool, typer.Option(help="Publish even if the target branch moved since verification")
    ] = False,
    state_dir: StateDirOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Push the verified integration branch and open a pull request (never merges)."""
    from ai_team.services.github import GitHubClient, GitHubError
    from ai_team.services.pull_requests import PublicationError, publish_run

    store = _store(state_dir)
    try:
        run_rec = store.get_run(run_id)
    except StateError as exc:
        _fail(str(exc))
    confirmed = None
    if yes:
        confirmed = f"human:cli:{getpass.getuser()}:--yes"
    elif sys.stdin.isatty() and typer.confirm(f"Publish run {run_id} ({run_rec.integrated_commit}) as a pull request?"):
        confirmed = f"human:cli:{getpass.getuser()}"
    try:
        with store.run_lock(run_id):
            result = publish_run(
                store,
                run_id,
                GitHubClient(Path(run_rec.repo_path)),
                human_confirmed_by=confirmed,
                accept_stale_base=accept_stale_base,
            )
    except (PublicationError, GitHubError, RunLockedError) as exc:
        _fail(str(exc))
    if as_json:
        _print_json({"url": result.url, "message": result.message, "reused": result.reused})
    else:
        console.print(
            f"[green]{result.message}[/]: {result.url}\nai-team never merges or deploys; review the PR on GitHub."
        )


@app.command()
def cancel(run_id: RunOpt, state_dir: StateDirOpt = None) -> None:
    """Cancel a run (worktrees are preserved for inspection)."""
    store = _store(state_dir)
    try:
        with store.run_lock(run_id):
            store.set_status(run_id, RunStatus.CANCELLED, "cancelled by human")
    except (StateError, RunLockedError) as exc:
        _fail(str(exc))
    console.print(f"Run {run_id} cancelled. Worktrees remain under {store.workspace_dir(run_id)}.")


@app.command("config-check")
def config_check(repo: Annotated[Path, typer.Option("--repo")], as_json: JsonOpt = False) -> None:
    """Validate .ai-team/config.yaml."""
    try:
        cfg = load_repo_config(repo.resolve())
    except ConfigError as exc:
        if as_json:
            _print_json({"valid": False, "errors": exc.messages})
            raise typer.Exit(1) from None
        _fail(str(exc))
    _, digest = cfg.snapshot()
    if as_json:
        _print_json({"valid": True, "sha256": digest})
    else:
        console.print(f"[green]valid[/] (sha256 {digest[:16]})")


# --------------------------------------------------------------------------- status rendering


def _status_data(store: StateStore, run_id: str) -> dict:
    run = store.get_run(run_id)
    assignments = store.list_assignments(run_id)
    from ai_team.configuration import config_from_snapshot

    cfg = config_from_snapshot(run.config_json)
    checks = store.list_checks(run_id, run.integrated_commit, phase="verification") if run.integrated_commit else []
    findings = store.list_findings(run_id)
    readiness = compute_readiness(store, run) if run.integrated_commit else None
    return {
        "run_id": run.run_id,
        "status": run.status.value,
        "mode": run.mode,
        "provider": run.provider,
        "mocked": run.provider == "mock",
        "ticket": run.ticket.title,
        "repo": run.repo_path,
        "base": {"ref": run.base_ref, "commit": run.base_commit},
        "integration_branch": run.integration_branch,
        "integrated_commit": run.integrated_commit,
        "correction_round": run.correction_round,
        "max_correction_rounds": cfg.verification.max_correction_rounds + run.extra_correction_rounds,
        "security_required": run.security_required,
        "security_reasons": run.security_reasons,
        "cost_usd": round(run.total_cost_usd, 4),
        "agent_invocations": run.agent_invocations,
        "escalation_reason": run.escalation_reason,
        "assignments": [
            {
                "id": a.assignment_id,
                "role": a.role.value,
                "kind": a.kind.value,
                "status": a.status.value,
                "attempts": a.attempts,
                "commit": a.result_commit,
                "files": a.modified_files,
                "blockers": a.blockers,
                "error": a.error,
            }
            for a in assignments
        ],
        "active_agents": [a.assignment_id for a in assignments if a.status == AssignmentStatus.IN_PROGRESS],
        "pending_decisions": [
            {"approval_id": a.approval_id, "kind": a.kind.value, "summary": a.summary}
            for a in store.list_approvals(run_id, ApprovalStatus.PENDING)
        ],
        "checks": [
            {
                "id": c.check_id,
                "status": c.status.value,
                "exit_code": c.exit_code,
                "commit": c.commit_sha,
                "detail": c.detail,
            }
            for c in checks
        ],
        "findings": [
            {
                "id": f.finding_id,
                "reviewer": f.reviewer.value,
                "severity": f.severity.value,
                "status": f.status.value,
                "blocking": finding_is_blocking(f, cfg),
                "description": f.description,
            }
            for f in findings
        ],
        "readiness": {"ready": readiness.ready, "blockers": readiness.blockers, "notes": readiness.notes}
        if readiness
        else None,
        "pull_request_md": str(store.run_dir(run_id) / "pull_request.md")
        if (store.run_dir(run_id) / "pull_request.md").exists()
        else None,
        "pr_url": run.pr_url,
    }


def _show_status(store: StateStore, run_id: str) -> None:
    d = _status_data(store, run_id)
    color = (
        "green"
        if d["status"] in ("ready_for_review", "published")
        else (
            "yellow"
            if RunStatus(d["status"]) in WAITING_STATUSES
            else "red"
            if d["status"] in ("failed", "cancelled")
            else "cyan"
        )
    )
    head = (
        f"Run [bold]{d['run_id']}[/] — [{color}]{d['status']}[/]{'  [MOCKED PROVIDER]' if d['mocked'] else ''}\n"
        f"Ticket: {d['ticket']}\nMode: {d['mode']}   Corrections: {d['correction_round']}/{d['max_correction_rounds']}   "
        f"Agent invocations: {d['agent_invocations']}   Reported cost: ${d['cost_usd']:.4f}\n"
        f"Security review: {'required – ' + '; '.join(d['security_reasons']) if d['security_required'] else 'not required'}"
    )
    if d["integration_branch"]:
        head += f"\nIntegration: {d['integration_branch']} @ {(d['integrated_commit'] or '')[:12]}"
    if d["escalation_reason"]:
        head += f"\n[red]Escalation:[/] {d['escalation_reason']}"
    if d["pr_url"]:
        head += f"\nPull request: {d['pr_url']}"
    elif d["pull_request_md"]:
        head += f"\nPR description: {d['pull_request_md']}"
    console.print(Panel(head, title="ai-team status"))
    if d["assignments"]:
        t = Table(title="Assignments")
        for col in ("id", "role", "kind", "status", "attempts", "commit", "files", "notes"):
            t.add_column(col)
        for a in d["assignments"]:
            st = a["status"]
            st = {
                "completed": "[green]completed[/]",
                "failed": "[red]failed[/]",
                "blocked": "[yellow]blocked[/]",
                "in_progress": "[cyan]in_progress[/]",
            }.get(st, st)
            t.add_row(
                a["id"],
                a["role"],
                a["kind"],
                st,
                str(a["attempts"]),
                (a["commit"] or "")[:10],
                str(len(a["files"])),
                (a["error"] or "; ".join(a["blockers"]))[:60],
            )
        console.print(t)
    if d["checks"]:
        t = Table(title="Verification (final integrated commit)")
        for col in ("check", "status", "exit", "detail"):
            t.add_column(col)
        for c in d["checks"]:
            t.add_row(c["id"], c["status"], str(c["exit_code"]), c["detail"][:70])
        console.print(t)
    if d["findings"]:
        t = Table(title="Review findings")
        for col in ("id", "reviewer", "severity", "status", "blocking", "description"):
            t.add_column(col)
        for f in d["findings"]:
            t.add_row(
                f["id"],
                f["reviewer"],
                f["severity"],
                f["status"],
                "yes" if f["blocking"] else "no",
                f["description"][:70],
            )
        console.print(t)
    for p in d["pending_decisions"]:
        console.print(Panel(p["summary"], title=f"[yellow]Pending decision {p['approval_id']} ({p['kind']})[/]"))
        console.print(f'  ai-team approve --run {run_id} --approval {p["approval_id"]} [--reject] -m "..."')
    if d["readiness"] and not d["readiness"]["ready"] and d["status"] not in ("intake", "planning"):
        console.print("[yellow]Not ready for review:[/] " + "; ".join(d["readiness"]["blockers"][:8]))


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
