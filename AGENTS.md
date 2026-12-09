# AGENTS.md — working on this repository

This file is a map. The details live in `docs/`.

- What this is and how to use it: `README.md`
- Architecture and module responsibilities: `docs/architecture.md`
- Lifecycle and recovery: `docs/execution-lifecycle.md`
- Security model and known gaps: `docs/security-model.md` (read before changing `services/permissions.py`, `services/environments.py`, `agents/claude_provider.py`, `state.py` approvals)
- Configuration schema: `docs/configuration.md`, `ai_team/configuration.py`
- Role instructions: `ai_team/prompts/*.md`

## Commands

```bash
pip install -e ".[dev]"
pytest -q                  # must pass; no network, no API key needed
ruff check . && ruff format --check .
```

## Rules

- Decisions with consequences belong in deterministic code (`policies.py`, `orchestrator.py`), not in prompts.
- Never add a code path that merges, approves, deploys, or gives agents a host shell.
- Agent output is a claim. Read files, commits and results from git and processes.
- Every new safety property needs a test that attempts the forbidden action and shows it is rejected.
- Keep `docs/` accurate when behaviour changes; do not document unimplemented features.
