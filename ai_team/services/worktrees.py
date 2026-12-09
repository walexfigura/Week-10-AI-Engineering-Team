"""Git operations performed by the trusted application.

Agents never run git. All git metadata (start commits, changed files, result commits) is
read directly from git here. Git commands are hardened so that content written by an
agent into a worktree cannot execute code in the trusted process:

* ``core.hooksPath=/dev/null`` and ``--no-verify`` – repository hooks (e.g. husky) never run
* ``core.fsmonitor=false`` – no fsmonitor hook
* a minimal environment (no inherited GIT_DIR/GIT_WORK_TREE etc.)
* worktree ``.git`` file integrity is checked before use
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

AUTHOR_NAME = "ai-team"
AUTHOR_EMAIL = "ai-team@localhost"

HARDENING = [
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "protocol.ext.allow=never",
    "-c",
    f"user.name={AUTHOR_NAME}",
    "-c",
    f"user.email={AUTHOR_EMAIL}",
]


class GitError(RuntimeError):
    def __init__(self, args: list[str], code: int, stderr: str):
        self.args_ = args
        self.code = code
        self.stderr = stderr
        super().__init__(f"git {' '.join(args)} failed ({code}): {stderr.strip()[:500]}")


def _git_env(inherit: bool = False) -> dict[str, str]:
    if inherit:
        env = dict(os.environ)
    else:
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER")}
    for k in list(env):
        if k.startswith("GIT_"):
            env.pop(k)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def git(cwd: Path | str, *args: str, check: bool = True, inherit_env: bool = False, input_: str | None = None) -> str:
    cmd = ["git", *HARDENING, *args]
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, env=_git_env(inherit_env), input=input_)
    if check and proc.returncode != 0:
        raise GitError(list(args), proc.returncode, proc.stderr)
    return proc.stdout


def git_ok(cwd: Path | str, *args: str) -> bool:
    proc = subprocess.run(["git", *HARDENING, *args], cwd=str(cwd), capture_output=True, text=True, env=_git_env())
    return proc.returncode == 0


@dataclass
class ChangedPath:
    status: str  # A, M, D, R, T, ?
    path: str
    old_path: str | None = None


class GitRepo:
    def __init__(self, path: Path | str):
        self.path = Path(path).resolve()

    # ------------------------------------------------------------------ inspection

    @staticmethod
    def is_repository(path: Path | str) -> bool:
        p = Path(path)
        return p.is_dir() and git_ok(p, "rev-parse", "--is-inside-work-tree")

    def toplevel(self) -> Path:
        return Path(git(self.path, "rev-parse", "--show-toplevel").strip()).resolve()

    def resolve(self, ref: str) -> str:
        return git(self.path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()

    def try_resolve(self, ref: str) -> str | None:
        try:
            return self.resolve(ref)
        except GitError:
            return None

    def head(self) -> str:
        return self.resolve("HEAD")

    def current_branch(self) -> str | None:
        out = git(self.path, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
        return out or None

    def dirty_files(self) -> list[str]:
        out = git(self.path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        files = []
        for entry in out.split("\0"):
            if len(entry) > 3:
                files.append(entry[3:])
        return files

    def branch_exists(self, branch: str) -> bool:
        return git_ok(self.path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return git_ok(self.path, "merge-base", "--is-ancestor", ancestor, descendant)

    def remote_url(self, remote: str) -> str | None:
        out = git(self.path, "remote", "get-url", remote, check=False).strip()
        return out or None

    def tracked_files(self, commit: str = "HEAD") -> list[str]:
        out = git(self.path, "ls-tree", "-r", "--name-only", "-z", commit)
        return [f for f in out.split("\0") if f]

    def show_file(self, commit: str, path: str) -> str | None:
        proc = subprocess.run(
            ["git", *HARDENING, "show", f"{commit}:{path}"],
            cwd=self.path,
            capture_output=True,
            text=True,
            env=_git_env(),
        )
        return proc.stdout if proc.returncode == 0 else None

    def diff(self, base: str, head: str, *, stat: bool = False, max_chars: int = 120_000) -> str:
        args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv"]
        if stat:
            args.append("--stat")
        out = git(self.path, *args, base, head)
        if len(out) > max_chars:
            out = out[:max_chars] + f"\n... [diff truncated at {max_chars} characters]\n"
        return out

    def changed_files_between(self, base: str, head: str) -> list[str]:
        out = git(self.path, "diff", "--name-only", "-z", "--no-renames", base, head)
        return [f for f in out.split("\0") if f]

    def commit_message(self, sha: str) -> str:
        return git(self.path, "log", "-1", "--format=%B", sha)

    # ------------------------------------------------------------------ worktrees

    def add_worktree(self, path: Path, branch: str | None, commit: str) -> Path:
        path = Path(path)
        if path.exists():
            raise GitError(["worktree", "add", str(path)], 1, "target path already exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        if branch:
            git(self.path, "worktree", "add", "--quiet", "-b", branch, str(path), commit)
        else:
            git(self.path, "worktree", "add", "--quiet", "--detach", str(path), commit)
        return path.resolve()

    def list_worktrees(self) -> list[dict]:
        out = git(self.path, "worktree", "list", "--porcelain")
        items, cur = [], {}
        for line in out.splitlines():
            if not line:
                if cur:
                    items.append(cur)
                cur = {}
                continue
            key, _, val = line.partition(" ")
            cur[key] = val
        if cur:
            items.append(cur)
        return items

    def remove_worktree(self, path: Path, *, force: bool = False) -> bool:
        """Remove a worktree. Refuses when it has uncommitted work unless ``force``."""
        path = Path(path)
        if not path.exists():
            git(self.path, "worktree", "prune", check=False)
            return True
        wt = GitRepo(path)
        if wt.dirty_files() and not force:
            return False
        git(self.path, "worktree", "remove", "--force", str(path))
        return True

    def gitdir_pointer(self) -> str | None:
        """Content of a linked worktree's ``.git`` file (None if it is not a regular file)."""
        p = self.path / ".git"
        if p.is_symlink() or not p.is_file():
            return None
        return p.read_text(encoding="utf-8", errors="replace").strip()

    # ------------------------------------------------------------------ change sets

    def working_changes(self, base_commit: str) -> list[ChangedPath]:
        """All differences between ``base_commit`` and the working tree, incl. untracked files."""
        changes: list[ChangedPath] = []
        out = git(self.path, "diff", "--name-status", "-z", "--no-renames", base_commit)
        parts = [p for p in out.split("\0") if p != ""]
        i = 0
        while i + 1 < len(parts):
            changes.append(ChangedPath(parts[i][0], parts[i + 1]))
            i += 2
        untracked = git(self.path, "ls-files", "--others", "--exclude-standard", "-z")
        for f in untracked.split("\0"):
            if f:
                changes.append(ChangedPath("?", f))
        return changes

    def restore_paths(self, base_commit: str, changes: list[ChangedPath]) -> None:
        """Revert specific paths back to ``base_commit`` (used to drop rejected changes)."""
        for ch in changes:
            target = self.path / ch.path
            if ch.status in ("?", "A"):
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir():
                    shutil.rmtree(target)
            else:
                git(self.path, "checkout", base_commit, "--", ch.path)

    def commit_paths(self, paths: list[str], message: str) -> str:
        """Stage exactly ``paths`` and commit. Returns the new commit SHA."""
        if not paths:
            raise GitError(["commit"], 1, "nothing to commit")
        git(self.path, "add", "-A", "--", *paths)
        git(self.path, "commit", "--no-verify", "--quiet", "-m", message)
        return self.head()

    def merge(self, commit: str, message: str, *, no_commit: bool = False) -> tuple[bool, list[str]]:
        args = ["merge", "--no-ff", "--no-edit", "-m", message]
        if no_commit:
            args.append("--no-commit")
        proc = subprocess.run(
            ["git", *HARDENING, *args, commit], cwd=self.path, capture_output=True, text=True, env=_git_env()
        )
        if proc.returncode == 0:
            return True, []
        conflicts = git(self.path, "diff", "--name-only", "--diff-filter=U", check=False).split()
        return False, conflicts

    def abort_merge(self) -> None:
        git(self.path, "merge", "--abort", check=False)

    def merge_in_progress(self) -> bool:
        return git_ok(self.path, "rev-parse", "-q", "--verify", "MERGE_HEAD")

    def push(self, remote: str, commit: str, branch: str) -> None:
        git(self.path, "push", remote, f"{commit}:refs/heads/{branch}", inherit_env=True)

    def ls_remote(self, remote: str, branch: str) -> str | None:
        out = git(self.path, "ls-remote", remote, f"refs/heads/{branch}", check=False, inherit_env=True)
        return out.split()[0] if out.strip() else None
