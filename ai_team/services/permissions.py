"""Permission enforcement.

Two layers:

1. **Tool-time guard** (`make_tool_guard`) – a PreToolUse hook for the Claude provider that
   denies file reads outside the agent's worktree and edits outside the assignment scope.
   This is fast feedback for the agent, *not* the security boundary.
2. **Change validation** (`validate_worktree_changes`) – after the agent finishes, the
   trusted application computes the real change set with git and rejects anything not
   permitted, regardless of how it was produced (tool, mediated command, container).
   Only accepted paths are committed, by the application.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ai_team.configuration import TeamConfig
from ai_team.models import Role
from ai_team.policies import PathDecision, classify_change, matches_any, normalize_repo_path
from ai_team.services.worktrees import ChangedPath, GitRepo


@dataclass
class ChangeValidation:
    accepted: list[ChangedPath] = field(default_factory=list)
    needs_approval: list[tuple[ChangedPath, PathDecision]] = field(default_factory=list)
    violations: list[tuple[ChangedPath | None, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def violation_messages(self) -> list[str]:
        return [f"{c.path if c else '<worktree>'}: {msg}" for c, msg in self.violations]


def _within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def filesystem_violation(root: Path, rel: str) -> str | None:
    """Detect symlink escapes for a changed path inside ``root``."""
    full = root / rel
    # Parent directories must not resolve outside the worktree.
    if not _within(full.parent.resolve(), root):
        return "parent directory resolves outside the worktree (symlink escape)"
    if full.is_symlink():
        target = os.readlink(full)
        resolved = (full.parent / target).resolve()
        if not _within(resolved, root):
            return f"symlink points outside the worktree ({target})"
        if _within(resolved, root / ".git") or resolved.name == ".git":
            return "symlink points into git metadata"
    return None


# --------------------------------------------------------------------------- embedded test config

_TEST_SCRIPT = re.compile(r"test", re.I)
_PACKAGE_RUNNER_KEYS = ("jest", "vitest", "mocha", "c8", "nyc", "ava", "playwright")
_PYPROJECT_RUNNER_PREFIXES = ("pytest", "coverage", "tox", "nox", "hatch")


def _runner_config(name: str, text: str | None) -> dict | None:
    """Extract the test-runner-relevant parts of a manifest. None means unparseable."""
    if text is None:
        return {}
    try:
        if name == "package.json":
            data = json.loads(text)
            if not isinstance(data, dict):
                return None
            scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
            found = {
                "scripts": {k: v for k, v in scripts.items() if _TEST_SCRIPT.search(k)},
                **{k: data[k] for k in _PACKAGE_RUNNER_KEYS if k in data},
            }
            return {k: v for k, v in found.items() if v}
        if name == "pyproject.toml":
            tool = tomllib.loads(text).get("tool", {})
            return {k: v for k, v in tool.items() if k.startswith(_PYPROJECT_RUNNER_PREFIXES)}
    except (ValueError, tomllib.TOMLDecodeError):
        return None
    return {}


def embedded_test_config_changed(repo: GitRepo, base_commit: str, rel: str) -> bool:
    """True if a manifest change touches embedded test runner configuration (or cannot be parsed)."""
    name = rel.rsplit("/", 1)[-1]
    before = _runner_config(name, repo.show_file(base_commit, rel))
    full = repo.path / rel
    after_text = full.read_text(encoding="utf-8", errors="replace") if full.is_file() else None
    after = _runner_config(name, after_text)
    if before is None or after is None:
        return True  # cannot prove the runner configuration is unchanged
    return before != after


def _digest(path: Path) -> str | None:
    import hashlib

    if path.is_symlink():
        return "symlink:" + os.readlink(path)
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot_changes(worktree: Path, base_commit: str) -> dict[str, str | None]:
    """Digest of every currently changed path (used to recognise setup-command output later)."""
    root = Path(worktree).resolve()
    return {ch.path: _digest(root / ch.path) for ch in GitRepo(root).working_changes(base_commit)}


def validate_worktree_changes(
    worktree: Path,
    base_commit: str,
    role: Role,
    allowed_paths: list[str],
    config: TeamConfig,
    *,
    expected_gitdir: str | None = None,
    preapproved: frozenset[str] = frozenset(),
    setup_baseline: dict[str, str | None] | None = None,
) -> ChangeValidation:
    """Validate every change in the worktree against ``base_commit``.

    ``setup_baseline`` (path -> content digest, from :func:`snapshot_changes`) lists changes the
    trusted application's setup commands made before the agent started (e.g. a lock file touched by
    an installer). Such a path is skipped only while it is byte-identical to that snapshot; skipped
    paths are never committed.
    """
    root = Path(worktree).resolve()
    repo = GitRepo(root)
    result = ChangeValidation()

    pointer = repo.gitdir_pointer()
    if expected_gitdir is not None and pointer != expected_gitdir:
        result.violations.append((None, "worktree .git file was modified or replaced"))
        return result
    head = repo.head()
    if head != base_commit:
        result.violations.append((None, f"worktree HEAD moved from {base_commit[:12]} to {head[:12]}"))
        return result

    for ch in repo.working_changes(base_commit):
        if setup_baseline and ch.path in setup_baseline and setup_baseline[ch.path] == _digest(root / ch.path):
            continue
        norm = normalize_repo_path(ch.path)
        if norm is None:
            result.violations.append((ch, "path escapes the repository"))
            continue
        if ch.status != "D":
            fs = filesystem_violation(root, norm)
            if fs:
                result.violations.append((ch, fs))
                continue
        embedded = None
        if matches_any(norm, config.tests.embedded_test_config_paths):
            embedded = embedded_test_config_changed(repo, base_commit, norm)
        decision = classify_change(
            norm, role, allowed_paths, config, preapproved=preapproved, embedded_test_config_changed=embedded
        )
        if decision.decision == "allowed":
            result.accepted.append(ch)
        elif decision.decision == "needs_approval":
            result.needs_approval.append((ch, decision))
        else:
            result.violations.append((ch, decision.reason))
    return result


# --------------------------------------------------------------------------- tool-time guard

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "NotebookRead"}
WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _tool_path(tool_name: str, tool_input: dict[str, Any]) -> str | None:
    for key in ("file_path", "path", "notebook_path"):
        v = tool_input.get(key)
        if isinstance(v, str) and v:
            return v
    return None


#: Inputs that are content or search expressions, never filesystem locations.
_NON_PATH_KEYS = {"content", "old_string", "new_string", "edits", "new_source", "pattern"}
#: Inputs that are glob patterns interpreted relative to a directory.
_GLOB_KEYS = {("Glob", "pattern"), ("Grep", "glob")}


def _looks_like_escape(value: str) -> bool:
    v = value.strip()
    return (
        v.startswith(("/", "~", "\\"))
        or re.match(r"^[A-Za-z]:", v) is not None
        or ".." in v.replace("\\", "/").split("/")
    )


def _escaping_input(tool_name: str, tool_input: dict[str, Any]) -> str | None:
    """Deny inputs that could address files outside the workspace without a recognised path key."""
    for key, value in tool_input.items():
        if not isinstance(value, str) or not value:
            continue
        if (tool_name, key) in _GLOB_KEYS:
            if _looks_like_escape(value):
                return f"{key} '{value}' must be relative to your workspace (no absolute, '~' or '..' patterns)"
            continue
        if key in _NON_PATH_KEYS:
            continue
        if value.strip().startswith("~"):
            return f"{key} '{value}': home-relative paths are not allowed"
        if key not in ("file_path", "path", "notebook_path") and _looks_like_escape(value):
            return f"{key} '{value}' looks like a path outside your workspace"
    return None


@dataclass
class ToolGuard:
    """Decide tool calls for one agent invocation; records denials for the attempt record."""

    root: Path
    role: Role
    allowed_paths: list[str]
    config: TeamConfig
    writable: bool
    allowed_tools: set[str]
    denials: list[str] = field(default_factory=list)

    def decide(self, tool_name: str, tool_input: dict[str, Any]) -> str | None:
        """Return None to allow, or a denial reason."""
        if tool_name not in self.allowed_tools:
            return f"tool {tool_name} is not available to {self.role.value}"
        if tool_name in READ_TOOLS or tool_name in WRITE_TOOLS:
            escape = _escaping_input(tool_name, tool_input)
            if escape:
                return escape
            raw = _tool_path(tool_name, tool_input)
            if raw is None:
                if tool_name in WRITE_TOOLS:
                    return "write tool without a path"
                return None  # Glob/Grep default to cwd (the worktree)
            p = Path(raw)
            full = (p if p.is_absolute() else self.root / p).resolve()
            if not _within(full, self.root):
                return f"path {raw} is outside your workspace"
            rel = full.relative_to(self.root).as_posix()
            if rel == ".git" or rel.startswith(".git/"):
                return "git metadata is not accessible"
            if tool_name in WRITE_TOOLS:
                if not self.writable:
                    return f"{self.role.value} may not modify files"
                d = classify_change(rel, self.role, self.allowed_paths, self.config)
                if d.decision == "denied":
                    return f"{rel}: {d.reason}"
        return None

    async def pre_tool_use_hook(self, input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict:
        reason = self.decide(input_data.get("tool_name", ""), input_data.get("tool_input") or {})
        if reason is None:
            return {}
        self.denials.append(f"{input_data.get('tool_name')}: {reason}")
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
