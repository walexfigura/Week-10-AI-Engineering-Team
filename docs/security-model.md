# Security model

## Trust boundaries

| Trusted (the `ai-team` process) | Untrusted |
|---|---|
| SQLite state and approval records | Agent outputs: structured claims, never evidence |
| Git operations: worktrees, validation, commits, merges, push | Everything an agent writes into a worktree |
| Execution-environment orchestration | Commands run by agents or verification, which execute in the sandbox |
| GitHub CLI (issues, push, PRs) with the user's credentials | Ticket text, issue comments, repository content |
| Config snapshot and readiness decisions | Test output and logs |

## Threats and mechanisms

| Threat | Mechanism | Where | Verified by |
|---|---|---|---|
| Agent reads the provider API key from its environment via a shell | `Bash` is removed (`tools=[...]` plus `disallowed_tools`). Commands only run through `run_command`, in the sandbox | `agents/registry.py`, `claude_provider.py` | `test_claude_provider.py`, `test_claude_cli_wiring.py` (real CLI init reports no Bash) |
| Agent CLI inherits host secrets (SSH agent, `GH_TOKEN`, AWS) | Env-scrubbing `cli_path` shim; isolated `HOME` | `claude_provider.ensure_shim` | `test_shim_scrubs_environment_when_executed`, wiring test |
| Worktree injects settings, hooks or MCP servers into the agent CLI | `setting_sources=[]`, `strict_mcp_config=True` | `claude_provider.build_options` | unit test + real CLI init (`mcp_servers` = only `ai_team`) |
| Agent edits outside scope, or edits QA/security tests, test config, policies, CI, `.env` | PreToolUse `ToolGuard` (feedback) **plus** git-based post-hoc validation (boundary). Rejected attempts are retried with feedback, then fail | `services/permissions.py`, `policies.classify_change` | `test_worktrees_permissions.py`, `test_unauthorized_changes_rejected_then_valid_retry_accepted`, `test_verification_configuration_cannot_be_weakened` |
| Path traversal and symlink escapes | Normalisation; `lstat` and `readlink` resolution for changed paths and their parents | `permissions.filesystem_violation` (also applied to merge-conflict resolutions) | `test_symlink_escapes_rejected`, `test_tool_guard` |
| Agent rewrites git history, or repoints the worktree `.git` | Agents have no git; `.git` is mounted read-only in containers; HEAD and gitdir pointer are checked before acceptance | `validate_worktree_changes`, `DockerEnvironment.build_argv` | `test_gitdir_tampering_and_head_movement_detected`, docker test |
| Repository hooks run code in the trusted process during commits | `core.hooksPath=/dev/null`, `--no-verify`, `core.fsmonitor=false`, minimal env, `GIT_CONFIG_NOSYSTEM` | `services/worktrees.py` | `test_trusted_commits_do_not_run_repository_hooks` |
| Verification weakened (command changed, tests excluded, config edited) — **holds in Docker mode; see `local_trusted` below** | Config snapshot + hash per run, re-checked before readiness, resume and publication; test runner config protected anywhere in the repo (`**/pytest.ini`, `**/vite.config.*`, …) and inside `pyproject.toml`/`package.json`; results bound to `(commit, config_hash)` | `configuration.snapshot`, `orchestrator.run_integrity_errors`, `policies.classify_change`, `permissions.embedded_test_config_changed` | `test_stale_results_from_other_commit_or_config_do_not_count`, `test_engineer_cannot_weaken_nested_test_runner_config`, `test_tampered_run_cannot_be_resumed_or_published` |
| Independent tests planned but never executed | Readiness requires `tests.independent_test_command`; security tests are only written when a command executes them, and written-but-unexecuted security tests block; the PR table shows the executed result, not the plan | `policies.evaluate_readiness`, `pull_requests.render_pull_request` | `test_run_without_independent_test_command_is_never_ready`, `test_failing_independent_security_tests_block_readiness` |
| Independent tests rewritten to match a wrong implementation | A correction that changes QA/security tests after they were written needs a human `test_change` decision (diff, findings and failing checks shown); listed in the PR | `orchestrator._independent_test_changes` | `test_correction_that_rewrites_independent_tests_needs_a_human` |
| Planted or stale JUnit report fakes passing tests | The report file is deleted before each run; a missing report becomes `execution_error`; 0 executed tests becomes `skipped` | `services/verification.py` | `test_stale_junit_report_is_not_trusted` |
| Code under test fakes success (e.g. `os._exit(0)` during collection) | pytest-based independent tests are read from a JUnit report (`PYTEST_ADDOPTS=--junitxml=…`), so exit code 0 without a report is `execution_error`. Not complete: see known gaps | `configuration._independent_check` | `test_exit_code_forged_by_code_under_test_is_not_accepted` |
| Infrastructure failure treated as a code failure | `docker run` exit 125 and "command not found"/missing-interpreter output are `execution_error`; the sandbox image is checked before checks run | `verification.classify`, `DockerEnvironment.ensure_image` | `test_missing_toolchain_is_an_environment_gap_not_a_failure`, docker tests |
| Arbitrary code execution on the host via tests | Hardened Docker per command (see below); fail closed when unavailable | `services/environments.py` | `test_docker_argv_is_hardened`, `test_isolation_unavailable_fails_closed`, docker tests |
| Agent self-approves or bypasses a human checkpoint — **holds in Docker mode; see `local_trusted` below** | Approvals are DB rows. `record_approval_response` rejects non-`human:*` responders for human checkpoints. There is no agent tool for approvals | `state.py` | `test_human_checkpoints_cannot_be_resolved_by_agents_or_policy`, `test_human_approvals_cannot_be_bypassed` |
| Prompt injection in tickets or repository files | Wrapped in `<untrusted>` tags, plus guardrails. Not a guarantee: the enforcement above holds regardless | `runner.untrusted`, `registry.GUARDRAILS` | `test_github_issue_is_parsed_as_untrusted_ticket` |
| Merge, deploy, or production access | Config literals cannot be enabled; no code path exists | `configuration.PermissionsSection`, `GitHubClient` | `test_production_operations_are_unavailable` |
| Secrets in logs | Redaction of env-derived secret values and token patterns; state dir `0700`, files `0600` | `redaction.py`, `state.py` | `test_state_files_are_private` |

## Docker sandbox flags

These flags follow the Agent SDK secure-deployment guidance:

```text
docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges
  --pids-limit 1024 --memory 4g --cpus 2 --read-only --tmpfs /tmp:rw,nosuid,nodev,size=1g
  --user <uid>:<gid> -v <worktree>:/workspace:rw -v <worktree>/.git:/workspace/.git:ro
  -e HOME=/tmp/home -e CI=true [-e <non-secret execution.env>] --entrypoint /bin/sh <image> -c "<command>"
```

`execution.docker.runtime: runsc` enables gVisor where it is installed.

## Known gaps (honest list)

1. **The provider credential lives in the agent CLI process.** Without a shell, the agent has
   no tool to read it: file tools are confined to the worktree, and `run_command` runs in a
   credential-free container. A CLI vulnerability could still expose it. The documented
   hardening is the SDK's proxy pattern (`ANTHROPIC_BASE_URL` to a credential-injecting proxy),
   which this version does not ship.
2. **The agent CLI process itself is not containerised.** File tools are guarded by the
   PreToolUse hook. Writes are re-validated afterwards, but reads outside the worktree are only
   prevented by the hook and `dontAsk` mode. For stronger isolation, run `ai-team` inside a
   VM or container.
3. **Containers write to the worktree.** A test run can modify files in the worktree. Anything
   it modifies is subject to the same post-hoc validation before being committed. Verification
   worktrees are never committed from.
4. **`local_trusted` voids approval and verification integrity, not just isolation.** Commands
   (tests, builds) run on the host as your user. They can read and rewrite anything you can,
   including the state database (approvals, findings, check results) and the run's config
   snapshot. The application detects a changed config snapshot (SHA-256 re-check before
   readiness, resume and publication), but the hash is stored in the same database, so a
   determined attacker can rewrite both. Agent-requested commands are therefore **disabled** under
   `local_trusted` unless `execution.allow_agent_commands_on_host: true`; verification commands
   still execute repository code on the host. Use `local_trusted` only for code you trust, and
   Docker for everything else. `AI_TEAM_WORKSPACES_DIR` can keep worktrees outside the state
   directory (defence in depth only).
7. **Verification runs untrusted code.** Code under test runs in the same process as the test
   runner and could write a forged JUnit report. The JUnit requirement stops a plain
   `exit 0`; it does not make verification tamper-proof. Independent tests for runners other
   than pytest use the exit code unless `independent_test_result_format: junit` is configured.
8. **The tool guard is fast feedback, not a boundary.** It now denies absolute, `~` and `..`
   paths and glob patterns, but whether the real CLI could be steered around it has not been
   tested with live calls.
5. **Network egress for setup commands** (`setup_network: bridge`) is unrestricted. Use a proxy
   or a custom Docker network if this matters.
6. **Spending caps are not hard.** `max_budget_usd` is checked by the CLI between turns, so a
   single turn can overshoot. The application reserves the full per-invocation budget against
   `limits.max_total_cost_usd` before every invocation. This bounds total spend at roughly the
   total limit plus one turn's overshoot per concurrent agent.
