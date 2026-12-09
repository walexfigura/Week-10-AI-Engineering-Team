"""Provider-neutral interface for coding agents."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from ai_team.configuration import TeamConfig
from ai_team.models import Role

CommandRunner = Callable[[str], Awaitable[str]]

ResultStatus = Literal["succeeded", "failed", "invalid_output", "timeout", "cancelled"]


@dataclass
class AgentRequest:
    role: Role
    purpose: str
    prompt: str
    system_prompt: str
    cwd: Path
    output_model: type[BaseModel]
    config: TeamConfig
    run_id: str | None = None
    assignment_id: str | None = None
    #: Built-in tools available to the agent (never includes a host shell).
    tools: list[str] = field(default_factory=lambda: ["Read", "Glob", "Grep"])
    writable: bool = False
    allowed_paths: list[str] = field(default_factory=list)
    #: Mediated command execution inside the configured execution environment.
    command_runner: CommandRunner | None = None
    model: str | None = None
    timeout_seconds: float = 1800
    max_turns: int | None = None
    max_budget_usd: float | None = None
    resume_session_id: str | None = None
    log_path: Path | None = None
    #: Structured context. Real providers see it only through ``prompt``; the mock provider
    #: uses it to produce deterministic responses.
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentResult:
    status: ResultStatus
    output: BaseModel | None = None
    raw_output: Any = None
    session_id: str | None = None
    cost_usd: float | None = None
    num_turns: int | None = None
    duration_ms: int | None = None
    usage: dict | None = None
    error: str | None = None
    subtype: str | None = None
    tool_denials: list[str] = field(default_factory=list)
    #: True when ``cost_usd`` is the reserved budget rather than spend reported by the provider.
    cost_estimated: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "succeeded" and self.output is not None


class CodingAgentProvider(Protocol):
    name: str

    async def run(self, request: AgentRequest) -> AgentResult: ...


def validate_output(model: type[BaseModel], raw: Any) -> tuple[BaseModel | None, str | None]:
    """Validate structured output. Invalid or missing output is never a success."""
    if raw is None:
        return None, "agent returned no structured output"
    try:
        return model.model_validate(raw), None
    except Exception as exc:  # pydantic.ValidationError or type errors
        return None, f"structured output failed validation: {str(exc)[:1500]}"


def inline_schema(model: type[BaseModel]) -> dict:
    """JSON Schema with ``$defs`` references inlined (portable for structured output)."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                return resolve(dict(defs[name]))
            return {k: resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)
