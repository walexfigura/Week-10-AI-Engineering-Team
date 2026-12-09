# Architecture

## Principle: agents recommend, software decides

| Decision | Made by |
|---|---|
| What the ticket means; questions; proposed acceptance criteria | Organizer (agent) → **approved by a human** (interactive) or by autonomous policy |
| How to implement; assignments, dependencies, scopes | Architect (agent) → **validated** by `policies.validate_assignment_graph` → approved |
| Whether a dependency is satisfied and which assignment runs next | `scheduler.py`, from persisted state |
| Whether a change is allowed | `policies.classify_change` + `services/permissions.validate_worktree_changes` |
| Which files changed and which commit was created | git, read by the trusted app |
| Whether a check passed | process exit code and JUnit XML (`services/verification.py`) |
| Whether security review is required | `policies.security_review_reasons` (ticket text, labels, organizer flags, plan, changed paths) |
| Whether findings block | `policies.finding_is_blocking` (repository policy: severities, confidence) |
| Whether the run is ready for review | `policies.evaluate_readiness`, from DB evidence only |
| Whether to publish | the human (`ai-team publish`) |

## Modules

| Module | Responsibility |
|---|---|
| `cli.py` | Typer commands, Rich rendering, interactive approver, `--json` output |
| `orchestrator.py` | Run creation (config and docs snapshot), the lifecycle state machine, reconciliation, readiness computation |
| `scheduler.py` | Event-driven DAG scheduler (`asyncio.wait(FIRST_COMPLETED)`), concurrency, deadline, cancellation |
| `models.py` | Pydantic agent-output schemas (claims) and persisted records (evidence) |
| `state.py` | SQLite (WAL, `BEGIN IMMEDIATE` transactions), per-run `flock`, artifacts |
| `configuration.py` | Strict config schema, validation messages, snapshot and hash |
| `policies.py` | Glob semantics, path policy, DAG validation, security triggers, readiness |
| `agents/provider.py` | `CodingAgentProvider` protocol, `AgentRequest`/`AgentResult`, output validation |
| `agents/claude_provider.py` | Claude Agent SDK integration, env shim, tool guard hook, session logs |
| `agents/mock_provider.py` | Deterministic scripted provider. Writes files directly, so post-hoc validation is exercised |
| `agents/runner.py` | Single invocation path: limits, budget reservation, attempt records |
| `agents/registry.py` | Role → instructions, allowed purposes, tools |
| `services/worktrees.py` | Hardened git: worktrees, change sets, commits, merges, push |
| `services/permissions.py` | Post-hoc change validation and `ToolGuard` |
| `services/environments.py` | `DockerEnvironment` (default, fail-closed), `LocalTrustedEnvironment` (opt-in) |
| `services/verification.py` | Run checks, parse JUnit, classify statuses |
| `services/integration.py` | Integration branch; merges recorded SHAs |
| `services/onboarding.py` | Discovery, agent investigation, package proposal, baseline, install |
| `services/github.py` | `gh` wrapper (issues, PR list/create). No merge or approve |
| `services/pull_requests.py` | PR body rendering; retry-safe publication |

## Data and file layout

```text
~/.ai-team/                         (AI_TEAM_STATE_DIR or --state-dir; mode 0700)
├── state.db                        runs, documents (versioned requirements/plans/test plans/reviews),
│                                   assignments, attempts, approvals, checks, findings, test_cases,
│                                   workspaces, events, repositories
├── runs/<run-id>/
│   ├── config_snapshot.json  ticket.json  requirements.json  technical_plan.json  test_plan.json
│   ├── review_findings.json  pull_request.md  run.lock
│   ├── context/                    repository docs snapshotted at the base commit
│   ├── verification_results/       one log per check per commit, agent command logs
│   └── session_logs/               per-attempt JSONL transcripts (redacted) and outputs
├── workspaces/<run-id>/            base/, <assignment>-a<n>/, integration/, verify-<sha>/
│                                   (or $AI_TEAM_WORKSPACES_DIR/<run-id>/)
├── onboarding/<id>/                facts.json, proposed/, baseline/
├── bin/                            generated CLI shim
└── agent-home/                     isolated HOME for the agent CLI
```

Branches in the target repository: `ai/<run-id>/<assignment>-a<attempt>`,
`ai/<run-id>/integration` (`integration-p<N>` after a plan revision). The default branch is
never modified.

## Why no orchestration framework

The workflow is known in advance and has fewer than 20 states. A persisted state machine with
one handler per status is easy to read, resume and test. The only concurrency is the
assignment DAG, which takes about 100 lines on top of `asyncio`. A framework would add
abstraction without removing any of the checks above.
