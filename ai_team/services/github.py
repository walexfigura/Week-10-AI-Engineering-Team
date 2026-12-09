"""GitHub integration through the GitHub CLI (``gh``), used only by the trusted application.

Agents never receive GitHub credentials; ``gh`` runs here with the user's own auth.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from ai_team.models import Ticket, TicketComment


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, repo_path: Path, gh: str | None = None):
        self.repo_path = Path(repo_path)
        self.gh = gh or os.environ.get("AI_TEAM_GH") or shutil.which("gh") or "gh"

    def _run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        try:
            proc = subprocess.run(
                [self.gh, *args],
                cwd=self.repo_path,
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"},
            )
        except FileNotFoundError:
            raise GitHubError("GitHub CLI 'gh' is not installed (https://cli.github.com/)") from None
        if check and proc.returncode != 0:
            raise GitHubError(f"gh {' '.join(args[:3])} failed: {proc.stderr.strip()[:500]}")
        return proc

    def _json(self, *args: str):
        out = self._run(*args).stdout
        try:
            return json.loads(out)
        except json.JSONDecodeError as exc:
            raise GitHubError(f"unexpected non-JSON output from gh: {exc}") from None

    def available(self) -> tuple[bool, str]:
        try:
            proc = self._run("auth", "status", check=False)
        except GitHubError as exc:
            return False, str(exc)
        return proc.returncode == 0, (proc.stdout + proc.stderr).strip().splitlines()[0] if (
            proc.stdout + proc.stderr
        ).strip() else ""

    def repository(self, explicit: str | None = None) -> str:
        if explicit:
            return explicit
        data = self._json("repo", "view", "--json", "nameWithOwner")
        return data["nameWithOwner"]

    def fetch_issue(self, number: int, repository: str | None = None) -> Ticket:
        repo = self.repository(repository)
        data = self._json(
            "issue",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "number,title,body,comments,labels,state,url",
        )
        return Ticket(
            source="github",
            title=data.get("title") or f"Issue #{number}",
            description=data.get("body") or "",
            labels=[lbl.get("name", "") for lbl in data.get("labels", [])],
            comments=[
                TicketComment(author=(c.get("author") or {}).get("login", ""), body=c.get("body", ""))
                for c in data.get("comments", [])
            ],
            issue_number=data.get("number", number),
            issue_url=data.get("url"),
            issue_state=data.get("state"),
            repository=repo,
        )

    def find_pull_request(self, repository: str, head: str, base: str) -> dict | None:
        items = self._json(
            "pr",
            "list",
            "--repo",
            repository,
            "--head",
            head,
            "--base",
            base,
            "--state",
            "all",
            "--json",
            "number,url,state,headRefOid",
        )
        open_items = [i for i in items if i.get("state") == "OPEN"]
        return (open_items or items or [None])[0]

    def create_pull_request(
        self, repository: str, *, head: str, base: str, title: str, body_file: Path, draft: bool, labels: list[str]
    ) -> str:
        args = [
            "pr",
            "create",
            "--repo",
            repository,
            "--head",
            head,
            "--base",
            base,
            "--title",
            title,
            "--body-file",
            str(body_file),
        ]
        if draft:
            args.append("--draft")
        for lbl in labels:
            args += ["--label", lbl]
        out = self._run(*args).stdout.strip()
        return out.splitlines()[-1] if out else ""
