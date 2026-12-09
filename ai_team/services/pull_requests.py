"""Pull request description rendering and explicit, retry-safe publication."""

from __future__ import annotations

from dataclasses import dataclass

from ai_team.configuration import config_from_snapshot
from ai_team.models import (
    Approval,
    ApprovalKind,
    ApprovalStatus,
    AssignmentKind,
    CheckStatus,
    FindingStatus,
    Role,
    RunRecord,
    RunStatus,
    utcnow,
)
from ai_team.policies import ReadinessReport, matches_any
from ai_team.services.github import GitHubClient, GitHubError
from ai_team.services.worktrees import GitRepo
from ai_team.state import StateStore


def independent_tests_changed_after_implementation(
    store: StateStore, run: RunRecord
) -> list[tuple[str, list[str], str | None]]:
    """Correction assignments that modified independent QA/security tests: (id, files, approval id)."""
    config = config_from_snapshot(run.config_json)
    paths = config.tests.qa_test_paths + config.tests.security_test_paths
    approvals = {
        a.proposal.get("assignment_id"): a.approval_id
        for a in store.list_approvals(run.run_id)
        if a.kind == ApprovalKind.TEST_CHANGE and a.status == ApprovalStatus.APPROVED
    }
    out = []
    for a in store.list_assignments(run.run_id):
        if a.kind != AssignmentKind.CORRECTION:
            continue
        files = [f for f in a.modified_files if matches_any(f, paths)]
        if files:
            out.append((a.assignment_id, files, approvals.get(a.assignment_id)))
    return out


def render_pull_request(store: StateStore, run: RunRecord, readiness: ReadinessReport, summary: dict | None) -> str:
    req = store.get_document(run.run_id, "requirements", run.requirements_approved_version) or {}
    plan = store.get_document(run.run_id, "plan", run.plan_approved_version) or {}
    checks = [c for c in store.list_checks(run.run_id, run.integrated_commit) if c.phase == "verification"]
    latest = {c.check_id: c for c in checks}
    findings = store.list_findings(run.run_id)
    assignments = store.list_assignments(run.run_id)
    test_cases = store.list_test_cases(run.run_id)
    t = run.ticket
    mocked = run.provider == "mock"
    s = summary or {}
    lines: list[str] = []
    title = s.get("title") or t.title
    lines += [f"# {title}", ""]
    if mocked:
        lines += [
            "> **Note:** this run used the deterministic *mock* agent provider. No live AI agent produced these changes.",
            "",
        ]
    lines += ["## Original engineering request", ""]
    if t.issue_number:
        lines.append(f"Closes #{t.issue_number}" if t.source == "github" else f"Issue {t.issue_number}")
    lines += [f"**{t.title}**", "", (t.description or "_(no description)_").strip(), ""]
    lines += ["## Implementation summary", "", s.get("implementation_summary") or plan.get("approach", "_n/a_"), ""]
    independent = latest.get("independent-tests")
    executed = (
        f"{independent.status.value} (`independent-tests` at `{(run.integrated_commit or '')[:12]}`)"
        if independent is not None and independent.status != CheckStatus.NOT_RUN
        else "**not executed**"
    )
    lines += [
        "## Acceptance criteria and verification",
        "",
        "Planned test cases come from the QA test plan; the execution column is the recorded result of the "
        "independent test command, not the plan.",
        "",
        "| ID | Criterion | Planned test cases | Independent test execution |",
        "|---|---|---|---|",
    ]
    for ac in req.get("acceptance_criteria", []):
        tcs = [tc["test_case_id"] for tc in test_cases if ac["id"] in tc.get("acceptance_criteria", [])]
        lines.append(f"| {ac['id']} | {ac['description']} | {', '.join(tcs) or '—'} | {executed if tcs else '—'} |")
    lines += [
        "",
        "## Automated check results",
        "",
        f"Verified commit: `{run.integrated_commit}`",
        "",
        "| Check | Command | Status | Exit | Duration |",
        "|---|---|---|---|---|",
    ]
    for c in latest.values():
        lines.append(f"| {c.check_id} | `{c.command}` | {c.status.value} | {c.exit_code} | {c.duration_seconds:.1f}s |")
    if not latest:
        lines.append("| — | — | no checks recorded | — | — |")

    def finding_section(reviewer: Role, heading: str) -> None:
        nonlocal lines
        fs = [f for f in findings if f.reviewer == reviewer]
        lines += ["", f"## {heading}", ""]
        if not fs:
            done = run.reviews_done.get(reviewer.value) == run.integrated_commit
            lines.append("No findings." if done else "_Review not performed._")
            return
        lines += ["| ID | Severity | Category | Status | Description | Resolution |", "|---|---|---|---|---|---|"]
        for f in fs:
            lines.append(
                f"| {f.finding_id} | {f.severity.value}{' (blocking)' if f.blocking else ''} | {f.category} | "
                f"{f.status.value} | {f.description[:160]} | {f.resolution[:120] or '—'} |"
            )

    finding_section(Role.QA_REVIEWER, "Code review findings and resolutions")
    finding_section(Role.SECURITY_ENGINEER, "Security review findings and resolutions")
    if run.security_required:
        lines += ["", "Security review was required because: " + "; ".join(run.security_reasons)]
    lines += ["", "## Outstanding issues", ""]
    outstanding = [f for f in findings if f.status == FindingStatus.OPEN]
    for f in outstanding:
        lines.append(f"- {f.finding_id} ({f.severity.value}, {f.confidence}): {f.description[:200]}")
    for b in readiness.blockers:
        lines.append(f"- BLOCKER: {b}")
    for n in readiness.notes:
        lines.append(f"- {n}")
    if not (outstanding or readiness.blockers or readiness.notes):
        lines.append("None.")
    changed_tests = independent_tests_changed_after_implementation(store, run)
    if changed_tests:
        lines += ["", "## Independent tests changed after implementation", ""]
        lines.append("These QA/security tests were modified by a correction, after the implementation existed:")
        for aid, files, approval in changed_tests:
            lines.append(f"- `{aid}`: {', '.join(files)} (human approval {approval or 'missing'})")
    lines += ["", "## Technical changes", ""]
    for tc in s.get("technical_changes") or []:
        lines.append(f"- {tc}")
    for a in assignments:
        lines.append(
            f"- `{a.assignment_id}` ({a.role.value}, {a.kind.value}): {a.title} — "
            f"{len(a.modified_files)} file(s), commit `{(a.result_commit or 'none')[:12]}`"
        )
    lines += ["", "## Deployment considerations", ""]
    deploy = list(s.get("deployment_considerations") or [])
    deploy += [f"Database change: {d}" for d in plan.get("database_changes", [])]
    deploy += [f"New dependency: {d}" for d in plan.get("new_dependencies", [])]
    lines += [f"- {d}" for d in deploy] or ["None identified."]
    lines += [
        "",
        "## Final verified commit",
        "",
        f"`{run.integrated_commit}` on branch `{run.integration_branch}` "
        f"(base `{run.base_commit[:12]}` of `{run.base_ref}`)",
        "",
        "_Prepared by ai-team. Agents cannot approve, merge, or deploy; a human must review this pull request._",
    ]
    return "\n".join(lines) + "\n"


@dataclass
class PublicationResult:
    url: str | None
    message: str
    reused: bool = False


class PublicationError(RuntimeError):
    pass


def publish_run(
    store: StateStore,
    run_id: str,
    github: GitHubClient,
    *,
    human_confirmed_by: str | None,
    accept_stale_base: bool = False,
) -> PublicationResult:
    """Push the verified integration commit and open a PR. Safe to retry."""
    from ai_team.orchestrator import compute_readiness

    run = store.get_run(run_id)
    config = config_from_snapshot(run.config_json)
    if run.status == RunStatus.PUBLISHED and run.pr_url:
        return PublicationResult(run.pr_url, "already published", reused=True)
    if not config.github.publish_pull_requests:
        raise PublicationError(
            "publication is disabled by configuration (github.publish_pull_requests: false). "
            f"The PR description is at {store.run_dir(run_id) / 'pull_request.md'}"
        )
    if run.status not in (RunStatus.READY_FOR_REVIEW, RunStatus.PUBLISHING):
        raise PublicationError(f"run is {run.status.value}, not ready for review")
    readiness = compute_readiness(store, run)
    if not readiness.ready:
        raise PublicationError("run is no longer ready: " + "; ".join(readiness.blockers))
    repo = GitRepo(run.repo_path)
    branch = run.integration_branch
    if not branch or repo.try_resolve(branch) != run.integrated_commit:
        raise PublicationError(
            f"integration branch {branch} does not point at the verified commit {run.integrated_commit}"
        )
    if config.verification.human_approval_required and not human_confirmed_by:
        raise PublicationError("publication requires explicit human confirmation")

    approval = Approval(
        approval_id=store.new_approval_id(run_id, "publication"),
        run_id=run_id,
        kind=ApprovalKind.PUBLICATION,
        summary=f"Publish {run.integrated_commit[:12]} as a pull request",
        requires_human=True,
        proposal={"commit": run.integrated_commit, "branch": branch},
    )
    store.create_approval(approval)
    store.record_approval_response(
        approval.approval_id, ApprovalStatus.APPROVED, "publish", human_confirmed_by or "human:unknown"
    )

    remote = config.github.remote
    repository = github.repository(config.github.repository)
    base_branch = config.repository.default_branch
    remote_base = repo.ls_remote(remote, base_branch)
    if remote_base and remote_base != run.base_commit and not accept_stale_base:
        raise PublicationError(
            f"target branch {base_branch} moved since verification ({run.base_commit[:12]} → {remote_base[:12]}). "
            "Reintegrate and reverify (start a new run), or pass --accept-stale-base to publish against the old base."
        )
    pub = dict(run.publication)
    pub.update({"repository": repository, "branch": branch, "commit": run.integrated_commit, "base": base_branch})
    store.set_status(run_id, RunStatus.PUBLISHING, "publishing pull request", publication=pub)

    remote_head = repo.ls_remote(remote, branch)
    if remote_head is None:
        pub["state"] = "pushing"
        store.update_run(run_id, publication=pub)
        repo.push(remote, run.integrated_commit, branch)
    elif remote_head != run.integrated_commit:
        raise PublicationError(
            f"remote branch {branch} exists at a different commit {remote_head[:12]}; refusing to overwrite"
        )
    pub["state"] = "pushed"
    store.update_run(run_id, publication=pub)

    existing = github.find_pull_request(repository, branch, base_branch)
    if existing and existing.get("state") == "OPEN":
        url, reused = existing["url"], True
    else:
        body = store.run_dir(run_id) / "pull_request.md"
        if not body.exists():
            raise PublicationError("pull_request.md is missing; resume the run to regenerate it")
        title = body.read_text().splitlines()[0].lstrip("# ").strip() or run.ticket.title
        pub["state"] = "creating_pr"
        store.update_run(run_id, publication=pub)
        try:
            url = github.create_pull_request(
                repository,
                head=branch,
                base=base_branch,
                title=title,
                body_file=body,
                draft=config.github.draft,
                labels=config.github.labels,
            )
        except GitHubError:
            pub["state"] = "create_failed_or_unknown"
            store.update_run(run_id, publication=pub)
            raise
        reused = False
    pub.update({"state": "published", "url": url, "published_at": utcnow()})
    store.set_status(
        run_id,
        RunStatus.PUBLISHED,
        f"pull request {'reused' if reused else 'created'}: {url}",
        pr_url=url,
        publication=pub,
    )
    return PublicationResult(url, "reused existing pull request" if reused else "created pull request", reused)
