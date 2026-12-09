"""Integration of recorded assignment commits onto a ticket-specific integration branch.

Only recorded commit SHAs are merged (never moving branch names). The target repository's
default branch is never touched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ai_team.models import Assignment, AssignmentStatus, RunRecord
from ai_team.services.worktrees import GitError, GitRepo, git


@dataclass
class IntegrationResult:
    commit: str
    merged: list[str] = field(default_factory=list)
    conflict_assignment: str | None = None
    conflict_files: list[str] = field(default_factory=list)


def integration_branch(run: RunRecord) -> str:
    suffix = "" if run.plan_version <= 1 else f"-p{run.plan_version}"
    return f"ai/{run.run_id}/integration{suffix}"


class IntegrationService:
    def __init__(self, repo: GitRepo, workspace_root: Path):
        self.repo = repo
        self.workspace_root = Path(workspace_root)

    def ensure_worktree(self, run: RunRecord) -> tuple[Path, str]:
        branch = integration_branch(run)
        path = self.workspace_root / branch.split("/")[-1]
        if path.exists():
            wt = GitRepo(path)
            if wt.merge_in_progress():
                wt.abort_merge()
            return path, branch
        if self.repo.branch_exists(branch):
            path.parent.mkdir(parents=True, exist_ok=True)
            git(self.repo.path, "worktree", "add", "--quiet", str(path), branch)
        else:
            self.repo.add_worktree(path, branch, run.base_commit)
        return path, branch

    def integrate(self, run: RunRecord, ordered: list[Assignment]) -> IntegrationResult:
        path, branch = self.ensure_worktree(run)
        wt = GitRepo(path)
        if wt.dirty_files():
            raise GitError(["integrate"], 1, f"integration worktree {path} has unexpected uncommitted changes")
        merged: list[str] = []
        for a in ordered:
            if a.status != AssignmentStatus.COMPLETED:
                raise GitError(["integrate"], 1, f"assignment {a.assignment_id} is not completed")
            if not a.result_commit:
                merged.append(a.assignment_id)  # completed without changes
                continue
            if wt.is_ancestor(a.result_commit, "HEAD"):
                merged.append(a.assignment_id)
                continue
            ok, conflicts = wt.merge(
                a.result_commit,
                f"ai-team: integrate {a.assignment_id} ({a.result_commit[:12]})\n\nRun: {run.run_id}\nAssignment: {a.assignment_id}",
            )
            if not ok:
                wt.abort_merge()  # preserve the last good integration state
                return IntegrationResult(wt.head(), merged, a.assignment_id, conflicts)
            merged.append(a.assignment_id)
        return IntegrationResult(wt.head(), merged)
