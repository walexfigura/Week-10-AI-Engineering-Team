# Implementation Plan

This plan was written before implementation began. It records the verified technical
facts the design relies on, the key design decisions, and the staged delivery with
acceptance criteria. Status notes at the end of each stage were added as stages completed.

## 1. Verified technical facts (2026-12-09)

All facts below were verified by reading the installed package source
(`claude_agent_sdk/types.py`, `query.py`, `client.py`, `_internal/transport/subprocess_cli.py`)
and the official documentation pages listed in the brief.

| Item | Verified value |
|---|---|
| `claude-agent-sdk` | **0.2.190** (bundles Claude Code CLI **2.1.337**) |
| Python requirement of SDK | `>=3.10`; this project targets **3.12** |
| Entry points | `query(prompt=..., options=...)`, `ClaudeSDKClient` (async context manager; `query()` + `receive_response()`) |
| Structured output | `ClaudeAgentOptions.output_format={"type": "json_schema", "schema": {...}}`; result in `ResultMessage.structured_output`; schema-retry exhaustion reported as result subtype `error_max_structured_output_retries` |
| Limits | `max_turns`, `max_budget_usd` (result subtype `error_max_budget_usd`); `ResultMessage.total_cost_usd`, `usage`, `num_turns`, `duration_ms` |
| Errors | `ResultError(ProcessError)` raised after an `is_error` result (has `.subtype`), `CLINotFoundError`, `CLIConnectionError`, `ProcessError` |
| Tool set | `tools=[...]` defines the built-in tools that exist at all; `disallowed_tools` removes/denies; `allowed_tools` only auto-approves |
| Permission modes | `default`, `acceptEdits`, `plan`, `bypassPermissions`, `dontAsk` (deny anything not pre-approved), `auto` |
| Evaluation order (docs) | hooks → deny rules → ask rules → permission mode → allow rules → `can_use_tool` |
| Hooks | `hooks={"PreToolUse": [HookMatcher(matcher=..., hooks=[cb])]}`, callback returns `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": ...}}` |
| Settings isolation | `setting_sources=[]` disables loading user/project/local settings ("project settings can run hooks") |
| MCP | `create_sdk_mcp_server(name, version, tools)` + `@tool(name, description, schema)` – in-process tools; `strict_mcp_config=True` ignores `.mcp.json` |
| Sandbox | `SandboxSettings` (macOS seatbelt / Linux bubblewrap) applies to the Bash tool only |
| Environment | the CLI subprocess env is `os.environ` **merged** with `options.env` – it inherits the host environment |
| CLI override | `cli_path` selects the executable launched by the SDK |
| Auth | `ANTHROPIC_API_KEY` (or Bedrock/Vertex/Foundry env flags). The SDK does not load `.env` |
| Secure deployment guidance | run agents inside a boundary (sandbox-runtime, hardened Docker: `--cap-drop ALL --security-opt no-new-privileges --read-only --network none --pids-limit --memory --user`), keep credentials out of the agent environment (proxy pattern), never mount `~/.ssh`, `~/.aws`, `~/.config` |
| Git | git 2.33+ worktrees (`git worktree add -b <branch> <path> <commit>`) |
| GitHub CLI | `gh issue view --json`, `gh pr list --head --json`, `gh pr create --body-file` |

## 2. Key design decisions

1. **Plain Python orchestration.** The lifecycle is a persisted state machine
   (`orchestrator.py`) plus an asyncio DAG scheduler (`scheduler.py`). No agent framework.
2. **Agents never get a shell on the host.** The SDK's CLI process inherits the host
   environment, which contains the provider API key. A Bash tool would let agent-chosen
   commands read that key. Therefore:
   - `Bash` is removed from every agent (`tools=[...]` without Bash, plus `disallowed_tools`).
   - Agents that need to run tests get one mediated MCP tool, `run_command`, executed by the
     trusted app inside the configured execution environment (hardened Docker container
     with no credentials, network off by default).
   - The CLI process is launched through an env-scrubbing shim (`cli_path`) so only an
     allowlist of variables (provider auth, locale, PATH) reaches it; `SSH_AUTH_SOCK`,
     `GH_TOKEN`, cloud credentials, etc. are dropped.
   - `setting_sources=[]` and `strict_mcp_config=True`, so a worktree cannot inject hooks,
     settings, or MCP servers.
   - A PreToolUse hook confines Read/Glob/Grep to the agent's worktree and Edit/Write to the
     assignment's scope (fast feedback only).
3. **The real boundary is post-hoc validation.** Whatever the agent did, the trusted app
   computes the actual change set with git, rejects path traversal, symlink escapes, and
   writes outside the assignment scope or into protected paths (independent tests, test
   config, policies, CI), and only then creates the commit itself.
4. **Fail closed.** If `execution.isolation: docker` is configured and Docker is unavailable,
   commands are not run and the run pauses. `local_trusted` is an explicit opt-in that runs
   commands on the host with a scrubbed environment, and is labelled as not a security boundary.
5. **Config snapshot.** Config and repository docs are snapshotted (with a SHA-256 hash) when a
   run starts; every later decision uses the snapshot. Verification results are bound to
   `(commit_sha, config_hash)`.
6. **Evidence over claims.** Changed files, commit SHAs, check results, and costs are recorded
   from git, process exit codes, JUnit XML, and SDK `ResultMessage` fields – never from agent prose.
7. **Human checkpoints in the DB.** Approvals are rows with `responder`. Only the CLI (a human)
   can answer them. In autonomous mode, checkpoints that the policy allows to skip are recorded
   as `policy:autonomous`. Checkpoints that need a human cannot be auto-resolved.
8. **Trusted git operations are hardened**: `-c core.hooksPath=/dev/null`,
   `-c core.fsmonitor=false`, `--no-verify`, worktree `.git` file integrity checked, and the
   `.git` file mounted read-only into containers.

## 3. Stages and acceptance criteria

| # | Stage | Acceptance criteria |
|---|---|---|
| 1 | Project skeleton, models, configuration schema | `pip install -e .` provides `ai-team`; invalid configs are rejected with field paths; production/merge/deploy cannot be enabled |
| 2 | SQLite state store, events, run lock | transactional writes; state survives process restart; second process cannot lock the same run |
| 3 | Policies + DAG validation | cycles, unknown deps, duplicate IDs, invalid roles, unapproved scopes rejected; path policy unit tests |
| 4 | Git worktree service + change validation | worktrees from recorded commits; user's uncommitted changes untouched; traversal/symlink/protected path violations rejected in a real temp repo |
| 5 | Execution environments | Docker argv hardened and unit-tested; fail-closed when Docker is missing; local_trusted does not leak host secrets |
| 6 | Provider interface, mock provider, Claude provider | mock provider deterministic; Claude provider builds options from verified SDK fields; invalid structured output → not successful |
| 7 | Scheduler | concurrency limit respected, independent assignments overlap, failures block only dependents, cancellation and deadline handled |
| 8 | Orchestrator lifecycle (intake → plan → tests → implement → integrate → verify → review → correct → ready) | end-to-end with mock provider on a temp repo; approvals cannot be bypassed; correction limits enforced; stale verification ignored |
| 9 | Verification + readiness | failed/skipped/not-run required checks block; missing security review blocks; open blocking findings block |
| 10 | Onboarding | discovery + agents + approvals + baseline + install without overwriting existing files |
| 11 | GitHub + publication | issue retrieval; publication disabled by default; retry-safe; existing PR reused |
| 12 | CLI + docs | all commands documented; `--json` output; README, docs/ |

## 4. Out of scope for this version

- Web dashboard; a second real provider; automatic merge/deploy (never).
- Credential-injecting egress proxy (documented as the recommended hardening step).

## 5. Stage status (recorded at completion, 2026-12-09)

| # | Status | Evidence |
|---|---|---|
| 1 | Done | `tests/unit/test_configuration.py` |
| 2 | Done | `tests/unit/test_state.py` (incl. cross-process lock) |
| 3 | Done | `tests/unit/test_policies.py` |
| 4 | Done | `tests/integration/test_worktrees_permissions.py` |
| 5 | Done; Docker tests executed after the evaluation (initially skipped: no daemon) | `tests/unit/test_environments.py`, `tests/integration/test_docker_isolation.py` |
| 6 | Done; wiring verified against the real CLI with a black-holed API, then one complete live run on the demo repository | `tests/unit/test_claude_provider.py`, `tests/integration/test_claude_cli_wiring.py` |
| 7 | Done | `tests/unit/test_scheduler.py` |
| 8–9 | Done | `tests/end_to_end/test_workflow.py` (24 scenarios) |
| 10 | Done | `tests/integration/test_onboarding.py` |
| 11 | Done against a bare remote + fake `gh`; not run against github.com | `tests/integration/test_publication.py` |
| 12 | Done | `tests/unit/test_cli.py`, README, docs/ |

First run: 133 passed, 4 skipped (Docker), 1 deselected (live).

After the independent evaluation's corrections (EVAL-001 … EVAL-019) and the fixes from the first live run: 209 passed, 1 deselected
(live), with the Docker tests executed against a running daemon. The evaluator's 73 regression tests pass.
