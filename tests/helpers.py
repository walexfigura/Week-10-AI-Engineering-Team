"""Shared test helpers: temporary git repositories and approvers (no network, no paid calls)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

from ai_team.models import Approval

BASE_CONFIG = {
    "repository": {"default_branch": "main"},
    "agents": {"provider": "mock", "max_concurrent_agents": 3},
    "execution": {"approval_mode": "interactive", "isolation": "local_trusted", "isolated_environment_required": False},
    "scopes": {"backend": ["backend/**"], "frontend": ["frontend/**"]},
    "tests": {
        "qa_test_paths": ["tests/qa/**"],
        "security_test_paths": ["tests/security/**"],
        "independent_test_command": "sh tests/qa/run.sh",
        "independent_security_test_command": "sh tests/security/run.sh",
    },
    "verification": {"commands": [{"id": "unit", "kind": "unit", "command": "sh check.sh"}]},
}


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def make_repo(
    root: Path, config: dict | None = None, files: dict[str, str] | None = None, defaults: bool = True
) -> Path:
    repo = root / "target"
    repo.mkdir()
    sh(repo, "git", "init", "-q", "-b", "main")
    sh(repo, "git", "config", "user.email", "t@example.com")
    sh(repo, "git", "config", "user.name", "Test")
    default_files = {
        "README.md": "# demo\n",
        "backend/app.py": "def hello():\n    return 'hi'\n",
        "frontend/app.js": "export const hi = () => 'hi';\n",
        "check.sh": "#!/bin/sh\nexit 0\n",
        "tests/qa/run.sh": "#!/bin/sh\nexit 0\n",
        "tests/security/run.sh": "#!/bin/sh\nexit 0\n",
    }
    for rel, content in {**(default_files if defaults else {}), **(files or {})}.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    if config is not False:
        cfg = repo / ".ai-team" / "config.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(yaml.safe_dump(config or BASE_CONFIG))
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "initial")
    return repo


class ScriptedApprover:
    """Simulates a human at the terminal. Records every checkpoint it was asked about."""

    def __init__(self, decisions: dict[str, tuple[bool, str] | None] | None = None, default: bool | None = True):
        self.decisions = decisions or {}
        self.default = default
        self.asked: list[Approval] = []

    def decide(self, approval: Approval):
        self.asked.append(approval)
        if approval.kind.value in self.decisions:
            decision = self.decisions[approval.kind.value]
            if isinstance(decision, list):  # a sequence of answers, then the default
                decision = (
                    decision.pop(0) if decision else (None if self.default is None else (self.default, "default"))
                )
            if decision is None:
                return None  # the human is not available right now
            ok, msg = decision
            return ok, msg, "human:test"
        if self.default is None:
            return None
        return self.default, "approved in test", "human:test"
