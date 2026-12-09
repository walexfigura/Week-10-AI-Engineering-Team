"""Deterministic mock provider for tests and offline demonstrations.

Responses are scripted per ``role:purpose[:assignment_id]`` key (consumed in order) and fall
back to a built-in default behaviour that produces plausible, schema-valid outputs.

The mock writes files **directly to disk** (not through tool calls). This deliberately
simulates an agent that bypasses tool-level restrictions, so the trusted application's
post-hoc change validation is exercised by every mocked run.

Everything produced here is labelled as mocked; it is not evidence that a live agent works.
"""

from __future__ import annotations

import asyncio
import os
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ai_team.agents.provider import AgentRequest, AgentResult, validate_output
from ai_team.policies import static_prefix


@dataclass
class MockResponse:
    output: dict | Callable[[AgentRequest], dict] | None = None
    files: dict[str, str | None] = field(default_factory=dict)  # None deletes
    symlinks: dict[str, str] = field(default_factory=dict)
    status: str = "succeeded"
    error: str | None = None
    delay: float = 0.0
    cost_usd: float = 0.01
    run_commands: list[str] = field(default_factory=list)
    raise_cancel: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> MockResponse:
        return cls(**d)


class MockAgentProvider:
    name = "mock"

    def __init__(self, script: dict[str, list[MockResponse]] | None = None, *, use_defaults: bool = True):
        self.script: dict[str, list[MockResponse]] = defaultdict(list)
        for k, v in (script or {}).items():
            self.script[k].extend(v)
        self.use_defaults = use_defaults
        self.calls: list[AgentRequest] = []
        self.active = 0
        self.max_active = 0
        self.command_outputs: list[str] = []

    @classmethod
    def from_yaml(cls, path: Path) -> MockAgentProvider:
        data = yaml.safe_load(Path(path).read_text()) or {}
        return cls({k: [MockResponse.from_dict(x) for x in v] for k, v in data.items()})

    def add(self, key: str, *responses: MockResponse) -> None:
        self.script[key].extend(responses)

    def _next(self, req: AgentRequest) -> MockResponse | None:
        keys = [f"{req.role.value}:{req.purpose}:{req.assignment_id}", f"{req.role.value}:{req.purpose}", req.purpose]
        for k in keys:
            if self.script.get(k):
                return self.script[k].pop(0)
        return None

    async def run(self, req: AgentRequest) -> AgentResult:
        self.calls.append(req)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            resp = self._next(req)
            if resp is None:
                if not self.use_defaults:
                    return AgentResult(
                        status="failed", error=f"no mock response scripted for {req.role.value}:{req.purpose}"
                    )
                resp = MockResponse(output=default_output(req), files=default_files(req))
            if resp.raise_cancel:
                raise asyncio.CancelledError()
            root = Path(req.cwd)
            for rel, content in resp.files.items():
                target = root / rel
                if content is None:
                    if target.exists():
                        target.unlink()
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            for rel, dest in resp.symlinks.items():
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(dest, target)
            if resp.delay:  # files are written first, like an agent that is still "working"
                await asyncio.sleep(resp.delay)
            for cmd in resp.run_commands:
                if req.command_runner is None:
                    self.command_outputs.append("[no command runner]")
                else:
                    self.command_outputs.append(await req.command_runner(cmd))
            if resp.status != "succeeded":
                return AgentResult(
                    status=resp.status,
                    error=resp.error or "mock failure",
                    cost_usd=resp.cost_usd,
                    session_id=f"mock-{len(self.calls)}",
                )
            raw = resp.output(req) if callable(resp.output) else resp.output
            output, err = validate_output(req.output_model, raw)
            if err:
                return AgentResult(
                    status="invalid_output",
                    raw_output=raw,
                    error=err,
                    cost_usd=resp.cost_usd,
                    session_id=f"mock-{len(self.calls)}",
                )
            return AgentResult(
                status="succeeded",
                output=output,
                raw_output=raw,
                cost_usd=resp.cost_usd,
                num_turns=1,
                duration_ms=int(resp.delay * 1000),
                session_id=f"mock-{len(self.calls)}",
            )
        finally:
            self.active -= 1


# --------------------------------------------------------------------------- defaults


def _scope_file(patterns: list[str], name: str) -> str:
    for p in patterns:
        prefix = static_prefix(p)
        if prefix.endswith("/") or prefix == "":
            return f"{prefix}{name}"
    return name


def default_files(req: AgentRequest) -> dict[str, str]:
    if req.purpose != "work":
        return {}
    aid = req.assignment_id or "work"
    if req.role.value in ("qa_reviewer", "security_engineer"):
        name = f"test_ai_team_mock_{aid.lower().replace('-', '_')}.txt"
    else:
        name = f"ai_team_mock_{aid.lower().replace('-', '_')}.txt"
    path = _scope_file(req.allowed_paths, name)
    return {path: f"[MOCKED] change for {aid} by {req.role.value}\n"}


def default_output(req: AgentRequest) -> dict[str, Any]:
    ctx = req.context
    p = req.purpose
    if p == "analyze_ticket":
        ticket = ctx.get("ticket", {})
        acs = ticket.get("acceptance_criteria") or [ticket.get("title", "The requested change works")]
        return {
            "understanding": f"[MOCKED] {ticket.get('title', '')}",
            "proposed_acceptance_criteria": [{"id": f"AC-{i + 1:02d}", "description": a} for i, a in enumerate(acs)],
            "recommended_next_action": "proceed",
        }
    if p == "plan":
        scopes = ctx.get("scopes", {})
        acs = [a["id"] for a in ctx.get("acceptance_criteria", [])]
        assignments = []
        if scopes.get("backend"):
            assignments.append(
                {
                    "assignment_id": "ENG-01",
                    "role": "backend_engineer",
                    "title": "[MOCKED] backend",
                    "description": "Implement backend part",
                    "acceptance_criteria": acs,
                    "allowed_paths": scopes["backend"],
                }
            )
        if scopes.get("frontend"):
            assignments.append(
                {
                    "assignment_id": f"ENG-{len(assignments) + 1:02d}",
                    "role": "frontend_engineer",
                    "title": "[MOCKED] frontend",
                    "description": "Implement frontend part",
                    "dependencies": [a["assignment_id"] for a in assignments],
                    "acceptance_criteria": acs,
                    "allowed_paths": scopes["frontend"],
                }
            )
        if not assignments:
            assignments.append(
                {
                    "assignment_id": "ENG-01",
                    "role": "backend_engineer",
                    "title": "[MOCKED] change",
                    "description": "Implement change",
                    "acceptance_criteria": acs,
                    "allowed_paths": ["src/**"],
                }
            )
        return {"approach": "[MOCKED] plan", "assignments": assignments}
    if p == "test_plan":
        acs = ctx.get("acceptance_criteria", [])
        return {
            "test_cases": [
                {
                    "test_case_id": f"TC-{i + 1:02d}",
                    "acceptance_criteria": [a["id"]],
                    "test_type": "integration",
                    "scenario": f"Verify {a['description']}",
                    "expected_result": a["description"],
                }
                for i, a in enumerate(acs)
            ]
        }
    if p == "security_plan_review":
        return {"summary": "[MOCKED] security plan review", "considerations": ["Validate authorization on new paths"]}
    if p == "work":
        return {"summary": f"[MOCKED] completed {req.assignment_id}", "completed": True}
    if p in ("review", "security_review"):
        return {
            "summary": "[MOCKED] no issues found",
            "prior_findings": [{"finding_id": f, "status": "resolved"} for f in ctx.get("open_finding_ids", [])],
            "criteria_assessment": [
                {"acceptance_criterion": a["id"], "status": "met"} for a in ctx.get("acceptance_criteria", [])
            ],
        }
    if p == "plan_corrections":
        groups = []
        for f in ctx.get("findings", []):
            groups.append(
                {
                    "finding_ids": [f["finding_id"]],
                    "role": ctx.get("default_role", "backend_engineer"),
                    "title": f"[MOCKED] fix {f['finding_id']}",
                    "description": f.get("recommended_action", ""),
                    "allowed_paths": ctx.get("default_scope", ["src/**"]),
                }
            )
        for c in ctx.get("failed_checks", []):
            groups.append(
                {
                    "finding_ids": [],
                    "role": ctx.get("default_role", "backend_engineer"),
                    "title": f"[MOCKED] fix check {c}",
                    "description": f"Make {c} pass",
                    "allowed_paths": ctx.get("default_scope", ["src/**"]),
                }
            )
        return {"groups": groups}
    if p == "pr_summary":
        return {
            "title": f"[MOCKED] {ctx.get('ticket', {}).get('title', 'Change')}",
            "implementation_summary": "[MOCKED] summary generated by the mock provider",
        }
    if p == "onboard_architect":
        facts = ctx.get("facts", {})
        return {
            "technologies": facts.get("languages", []),
            "architecture": "[MOCKED] Unknown – requires a live Architect investigation.",
            "business_rules": "Unknown.",
            "frontend_guidelines": "Unknown.",
            "backend_guidelines": "Unknown.",
            "database_schema": "Unknown.",
            "development_environment": "Unknown.",
            "backend_paths": facts.get("suggested_backend_paths", []),
            "frontend_paths": facts.get("suggested_frontend_paths", []),
        }
    if p == "onboard_qa":
        facts = ctx.get("facts", {})
        return {
            "testing_guidelines": "[MOCKED] Unknown.",
            "testing_strategy": "Unknown.",
            "test_environment": "Unknown.",
            "commands": facts.get("candidate_commands", []),
        }
    if p == "onboard_security":
        return {"security_guidelines": "[MOCKED] Unknown."}
    raise ValueError(f"mock provider has no default for purpose {p}")
