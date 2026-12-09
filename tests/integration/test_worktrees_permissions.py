"""Real git repositories: worktree isolation, change validation, hardened git, integration."""

import os

from ai_team.configuration import parse_config
from ai_team.models import Assignment, AssignmentStatus, Role, RunRecord, Ticket
from ai_team.services.integration import IntegrationService
from ai_team.services.permissions import validate_worktree_changes
from ai_team.services.worktrees import GitRepo
from tests.helpers import BASE_CONFIG, sh

CFG = parse_config(BASE_CONFIG)


def wt(repo, tmp_path, name="w"):
    g = GitRepo(repo)
    base = g.head()
    path = g.add_worktree(tmp_path / name, f"ai/test/{name}", base)
    return path, base, GitRepo(path).gitdir_pointer()


def validate(path, base, gitdir, role=Role.BACKEND_ENGINEER, scope=("backend/**",)):
    return validate_worktree_changes(path, base, role, list(scope), CFG, expected_gitdir=gitdir)


def test_worktree_from_committed_base_preserves_user_changes(repo, tmp_path):
    (repo / "backend/app.py").write_text("USER WORK IN PROGRESS\n")  # uncommitted user change
    (repo / "notes.txt").write_text("untracked user file\n")
    path, base, _ = wt(repo, tmp_path)
    assert (path / "backend/app.py").read_text() == "def hello():\n    return 'hi'\n"
    assert not (path / "notes.txt").exists()
    (path / "backend/app.py").write_text("agent change\n")
    assert (repo / "backend/app.py").read_text() == "USER WORK IN PROGRESS\n"
    assert (repo / "notes.txt").exists()


def test_in_scope_changes_accepted(repo, tmp_path):
    path, base, gd = wt(repo, tmp_path)
    (path / "backend/new.py").write_text("x = 1\n")
    (path / "backend/app.py").write_text("changed\n")
    v = validate(path, base, gd)
    assert v.ok and sorted(c.path for c in v.accepted) == ["backend/app.py", "backend/new.py"]


def test_unauthorized_modifications_rejected(repo, tmp_path):
    path, base, gd = wt(repo, tmp_path)
    (path / "frontend/app.js").write_text("hack\n")  # outside scope
    (path / "tests/qa/run.sh").write_text("exit 0  # weakened\n")  # independent QA test
    (path / ".ai-team/config.yaml").write_text("{}\n")  # policy
    (path / "backend/conftest.py").write_text("\n")  # test config
    v = validate(path, base, gd)
    bad = {c.path for c, _ in v.violations}
    assert bad == {"frontend/app.js", "tests/qa/run.sh", ".ai-team/config.yaml", "backend/conftest.py"}


def test_symlink_escapes_rejected(repo, tmp_path):
    path, base, gd = wt(repo, tmp_path)
    os.symlink("/etc/passwd", path / "backend/passwd_link")
    os.symlink("../../../..", path / "backend/up")
    v = validate(path, base, gd)
    reasons = " ".join(m for _, m in v.violations)
    assert "symlink points outside" in reasons
    assert {c.path for c, _ in v.violations} == {"backend/passwd_link", "backend/up"}


def test_internal_symlink_allowed(repo, tmp_path):
    path, base, gd = wt(repo, tmp_path)
    os.symlink("app.py", path / "backend/alias.py")
    assert validate(path, base, gd).ok


def test_gitdir_tampering_and_head_movement_detected(repo, tmp_path):
    path, base, gd = wt(repo, tmp_path)
    (path / ".git").write_text("gitdir: /tmp/evil\n")
    assert "modified or replaced" in validate(path, base, gd).violation_messages()[0]
    path2, base2, gd2 = wt(repo, tmp_path, "w2")
    (path2 / "backend/a.py").write_text("x")
    sh(path2, "git", "add", "-A")
    sh(path2, "git", "-c", "user.name=x", "-c", "user.email=x@x", "commit", "-qm", "sneaky")
    assert "HEAD moved" in validate(path2, base2, gd2).violation_messages()[0]


def test_trusted_commits_do_not_run_repository_hooks(repo, tmp_path):
    marker = tmp_path / "hook_ran"
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    path, base, _ = wt(repo, tmp_path)
    (path / ".husky").mkdir()
    (path / ".husky/pre-commit").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (path / ".husky/pre-commit").chmod(0o755)
    sh(path, "git", "config", "core.hooksPath", ".husky")
    (path / "backend/a.py").write_text("x\n")
    sha = GitRepo(path).commit_paths(["backend/a.py"], "msg")
    assert len(sha) == 40 and not marker.exists()


def _assignment(aid, commit, status=AssignmentStatus.COMPLETED):
    return Assignment(
        run_id="r",
        assignment_id=aid,
        role=Role.BACKEND_ENGINEER,
        title=aid,
        description="",
        plan_version=1,
        status=status,
        result_commit=commit,
    )


def test_integration_uses_recorded_commits_not_moving_branches(repo, tmp_path):
    path, base, _ = wt(repo, tmp_path)
    (path / "backend/a.py").write_text("one\n")
    recorded = GitRepo(path).commit_paths(["backend/a.py"], "one")
    (path / "backend/b.py").write_text("later, unrecorded\n")
    GitRepo(path).commit_paths(["backend/b.py"], "two")  # branch moves on
    run = RunRecord(
        run_id="r",
        repo_path=str(repo),
        ticket=Ticket(title="t"),
        config_json="{}",
        config_hash="h",
        base_ref="main",
        base_commit=base,
        plan_version=1,
    )
    res = IntegrationService(GitRepo(repo), tmp_path / "ws").integrate(run, [_assignment("A", recorded)])
    files = GitRepo(repo).changed_files_between(base, res.commit)
    assert files == ["backend/a.py"]
    assert GitRepo(repo).resolve("main") == base  # default branch untouched


def test_merge_conflict_preserves_integration_state(repo, tmp_path):
    g = GitRepo(repo)
    p1, base, _ = wt(repo, tmp_path, "c1")
    p2, _, _ = wt(repo, tmp_path, "c2")
    (p1 / "backend/app.py").write_text("version one\n")
    (p2 / "backend/app.py").write_text("version two\n")
    c1 = GitRepo(p1).commit_paths(["backend/app.py"], "1")
    c2 = GitRepo(p2).commit_paths(["backend/app.py"], "2")
    run = RunRecord(
        run_id="r",
        repo_path=str(repo),
        ticket=Ticket(title="t"),
        config_json="{}",
        config_hash="h",
        base_ref="main",
        base_commit=base,
        plan_version=1,
    )
    svc = IntegrationService(g, tmp_path / "ws")
    res = svc.integrate(run, [_assignment("A", c1), _assignment("B", c2)])
    assert res.conflict_assignment == "B" and res.conflict_files == ["backend/app.py"]
    integ = GitRepo(tmp_path / "ws" / "integration")
    assert not integ.merge_in_progress() and not integ.dirty_files()
    assert integ.is_ancestor(c1, "HEAD") and not integ.is_ancestor(c2, "HEAD")
