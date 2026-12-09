"""AgentRunner: the single path through which the application invokes any agent.

Responsibilities enforced in software:

* role/purpose validity and tool selection (registry)
* invocation-count, deadline and spending limits (with conservative reservations)
* independent sessions: every invocation starts a fresh session
* attempt records with *actual* execution metadata, separate from agent-authored output
* untrusted inputs are wrapped and labelled as data
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ai_team.agents import registry
from ai_team.agents.provider import AgentRequest, AgentResult, CodingAgentProvider, CommandRunner
from ai_team.configuration import TeamConfig
from ai_team.models import OUTPUT_MODELS, AttemptRecord, Role
from ai_team.redaction import redact
from ai_team.state import StateStore


class LimitReachedError(RuntimeError):
    """A software-enforced execution limit has been reached."""


def untrusted(label: str, content: str) -> str:
    content = content.replace("</untrusted>", "</ untrusted>")
    return f'<untrusted source="{label}">\n{content}\n</untrusted>'


class AgentRunner:
    def __init__(self, store: StateStore, provider: CodingAgentProvider, config: TeamConfig, run_id: str | None = None):
        self.store = store
        self.provider = provider
        self.config = config
        self.run_id = run_id
        self._reserved = 0.0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ limits

    def _limits_state(self) -> tuple[float, int, str | None]:
        if self.run_id is None:
            return 0.0, 0, None
        run = self.store.get_run(self.run_id)
        return run.total_cost_usd, run.agent_invocations, run.deadline_at

    async def _reserve(self) -> tuple[float, float]:
        """Reserve budget for one invocation. Returns (budget_usd, timeout_seconds)."""
        cfg = self.config
        async with self._lock:
            spent, invocations, deadline = self._limits_state()
            if invocations >= cfg.limits.max_agent_invocations:
                raise LimitReachedError(f"maximum agent invocations reached ({cfg.limits.max_agent_invocations})")
            remaining = cfg.limits.max_total_cost_usd - spent - self._reserved
            if remaining < 0.05:
                raise LimitReachedError(
                    f"spending limit reached (spent ${spent:.2f} of ${cfg.limits.max_total_cost_usd:.2f}, "
                    f"${self._reserved:.2f} reserved by running agents)"
                )
            budget = min(cfg.agents.max_budget_usd_per_invocation, remaining)
            timeout = float(cfg.agents.invocation_timeout_seconds)
            if deadline:
                left = (datetime.fromisoformat(deadline) - datetime.now(UTC)).total_seconds()
                if left <= 0:
                    raise LimitReachedError("run deadline reached")
                timeout = min(timeout, left)
            self._reserved += budget
            if self.run_id:
                self.store.update_run(self.run_id, agent_invocations=invocations + 1)
            return budget, timeout

    # ------------------------------------------------------------------ invoke

    async def invoke(
        self,
        role: Role,
        purpose: str,
        prompt: str,
        cwd: Path,
        *,
        assignment_id: str | None = None,
        allowed_paths: list[str] | None = None,
        command_runner: CommandRunner | None = None,
        context: dict[str, Any] | None = None,
    ) -> AgentResult:
        tools = registry.tools_for(role, purpose)  # raises for invalid role/purpose
        writable = registry.can_write(role, purpose)
        if not registry.can_run_commands(role, purpose) or not self.config.execution.agent_commands_allowed():
            command_runner = None
        output_model = OUTPUT_MODELS[purpose]
        system_prompt = registry.load_instructions(role) + "\n" + registry.GUARDRAILS
        budget, timeout = await self._reserve()

        attempt = self.store.start_attempt(
            AttemptRecord(run_id=self.run_id, assignment_id=assignment_id, role=role, purpose=purpose)
        )
        log_dir = (self.store.run_dir(self.run_id) if self.run_id else self.store.root / "onboarding") / "session_logs"
        log_path = log_dir / f"attempt-{attempt.attempt_id:04d}-{role.value}-{purpose}.jsonl"
        req = AgentRequest(
            role=role,
            purpose=purpose,
            prompt=prompt,
            system_prompt=system_prompt,
            cwd=Path(cwd),
            output_model=output_model,
            config=self.config,
            run_id=self.run_id,
            assignment_id=assignment_id,
            tools=tools,
            writable=writable,
            allowed_paths=list(allowed_paths or []),
            command_runner=command_runner,
            model=self.config.model_for(role.value),
            timeout_seconds=timeout,
            max_turns=self.config.agents.max_turns_per_invocation,
            max_budget_usd=budget,
            log_path=log_path,
            context=context or {},
        )
        result: AgentResult | None = None
        try:
            result = await self.provider.run(req)
        except asyncio.CancelledError:
            attempt.status = "cancelled"
            attempt.error = "cancelled"
            if self.provider.name != "mock":
                attempt.cost_usd, attempt.cost_estimated = budget, True
            raise
        except Exception as exc:  # provider bug or unexpected failure – record, never crash silently
            result = AgentResult(status="failed", error=f"{type(exc).__name__}: {exc}")
        finally:
            async with self._lock:
                self._reserved -= budget
            if result is not None and result.cost_usd is None and self.provider.name != "mock":
                # The CLI ended without reporting spend (timeout, crash, cancellation). Charge the
                # full reservation so later invocations never see more budget than really remains.
                result.cost_usd = budget
                result.cost_estimated = True
            if result is not None:
                attempt.status = result.status
                attempt.session_id = result.session_id
                attempt.cost_usd = result.cost_usd
                attempt.cost_estimated = result.cost_estimated
                attempt.num_turns = result.num_turns
                attempt.duration_ms = result.duration_ms
                attempt.usage = result.usage
                attempt.error = redact(result.error) if result.error else None
                attempt.tool_denials = result.tool_denials
            attempt.log_path = str(log_path)
            self.store.finish_attempt(attempt)
            charged = result.cost_usd if result is not None else attempt.cost_usd
            if self.run_id and charged:
                with self.store.tx():
                    run = self.store.get_run(self.run_id)
                    self.store.update_run(self.run_id, total_cost_usd=round(run.total_cost_usd + charged, 6))
        if self.run_id:
            out_name = f"session_logs/attempt-{attempt.attempt_id:04d}-output.json"
            self.store.write_artifact(
                self.run_id,
                out_name,
                {
                    "mocked": self.provider.name == "mock",
                    "status": result.status,
                    "error": result.error,
                    "output": json.loads(redact(json.dumps(result.raw_output, default=str)))
                    if result.raw_output is not None
                    else None,
                },
            )
        return result
