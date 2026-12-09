# ai-software-engineering-team

A reusable CLI, `ai-team`, that coordinates a team of specialized AI software engineering
agents on an **existing** repository. It takes a ticket and turns it into a verified,
human-reviewable pull request:

ticket → requirements → technical plan → independent tests → parallel implementation in
isolated worktrees → integration → automated verification → independent code and security
review → bounded corrections → pull request.

This is the companion repository for the final article of a 10-week AI Agents series. It is a
working application, not a demo of six chained prompts. Every decision that matters is made by
deterministic Python: approvals, scopes, dependency readiness, check results, readiness for
review, and publication. AI agents only make contextual recommendations.

> **Status:** v0.1.0. The orchestration, the Claude provider (`claude-agent-sdk==0.2.190`), the
> mock provider and all safety mechanisms are implemented and covered by 209 automated tests
> (see [Running tests](#running-tests)). See [docs/limitations.md](docs/limitations.md).

## What it does / does not do

| Does | Does not |
|---|---|
| Onboards a repository: discovery, agent investigation, docs and config proposal, baseline checks | Merge, approve, or deploy anything. There is no code path for it |
| Runs six roles: Organizer, Architect, Frontend, Backend, QA/Reviewer, Security | Involve all six roles on every ticket. Security is triggered by policy |
| Enforces scopes, protected paths and independent tests **in software** | Trust an agent's claims about files, commits, or test results |
| Runs engineers in parallel, each in its own git worktree, under a DAG scheduler | Treat git worktrees as a security boundary |
| Executes commands in a hardened, credential-free Docker container. Fails closed if Docker is unavailable | Fall back silently to running commands on the host |
| Persists everything in SQLite, so runs can be resumed after a crash | Build a web dashboard (JSON output is provided for that) |
| Publishes a PR only on explicit `ai-team publish` | Publish by default (`github.publish_pull_requests: false`) |

## Architecture

```mermaid
flowchart LR
    Human((Human)) -->|tickets, approvals, publish| CLI[ai-team CLI]
    CLI --> Orch[Orchestrator<br/>persisted state machine]
    Orch <--> DB[(SQLite state<br/>~/.ai-team)]
    Orch --> Sched[DAG scheduler<br/>asyncio, concurrency limit]
    Orch --> Pol[Policies<br/>scopes, readiness, triggers]
    Sched --> Runner[AgentRunner<br/>budgets, attempts, sessions]
    Runner --> Prov{CodingAgentProvider}
    Prov --> Claude[ClaudeAgentProvider<br/>claude-agent-sdk 0.2.190]
    Prov --> Mock[MockAgentProvider]
    Claude -->|env-scrubbing shim| CLIproc[Claude Code CLI<br/>Read/Glob/Grep/Edit/Write only]
    CLIproc -->|run_command MCP tool| Env[Execution environment<br/>hardened Docker, no creds]
    Orch --> Git[Git service<br/>worktrees, validation, commits, merges]
    Orch --> Ver[Verification<br/>actual exit codes, JUnit]
    Ver --> Env
    Orch --> GH[GitHub service<br/>gh CLI, trusted side only]
```

The engineering lifecycle (each box is a persisted `RunStatus`):

```mermaid
stateDiagram-v2
    [*] --> intake
    intake --> awaiting_clarification: blocking product question
    awaiting_clarification --> intake: human answers
    intake --> awaiting_requirements_approval
    awaiting_requirements_approval --> planning: approved (human, or autonomous policy)
    planning --> awaiting_plan_approval: DAG + scopes validated
    awaiting_plan_approval --> test_planning: approved
    test_planning --> implementing: QA test plan from requirements only
    implementing --> awaiting_change_approval: dependency/migration change
    implementing --> integrating
    integrating --> implementing: merge conflict → scoped resolution
    integrating --> verifying
    verifying --> reviewing
    reviewing --> correcting: blocking findings / failed checks
    correcting --> implementing: FIX assignments
    correcting --> planning: architect must revise
    correcting --> escalated: limits reached
    reviewing --> ready_for_review: readiness proven from evidence
    ready_for_review --> published: ai-team publish
    escalated --> failed: human stops
```

More detail: [docs/architecture.md](docs/architecture.md), [docs/execution-lifecycle.md](docs/execution-lifecycle.md),
[docs/agent-roles.md](docs/agent-roles.md), [docs/security-model.md](docs/security-model.md),
[docs/configuration.md](docs/configuration.md), [docs/limitations.md](docs/limitations.md).

## Installation

**Supported:** macOS, Linux, and Windows through WSL2 (see below). Native Windows (PowerShell or
cmd) is not supported, because the run lock uses `fcntl`, the agent launcher is a POSIX shell
script, and private state files rely on POSIX permissions.

**Prerequisites:**

- Python 3.12+
- git ≥ 2.25
- Docker (for the default isolated execution)
- GitHub CLI `gh` (only for `--issue` and `publish`)

```bash
git clone <this repo> ai-software-engineering-team && cd ai-software-engineering-team
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"          # or: uv pip install -e ".[dev]"
ai-team doctor
```

### Windows (WSL2)

Run `ai-team` inside WSL2, which is a full Linux environment:

1. Install WSL2 with Ubuntu (`wsl --install` in an administrator PowerShell, then restart).
2. Install Docker Desktop and enable **Settings → Resources → WSL integration** for your Ubuntu
   distribution, so `docker` works inside WSL.
3. In the Ubuntu shell, install the prerequisites and `ai-team`:

   ```bash
   sudo apt update && sudo apt install -y git python3.12 python3.12-venv
   # GitHub CLI: https://github.com/cli/cli/blob/trunk/docs/install_linux.md
   git clone <this repo> ~/code/ai-software-engineering-team && cd ~/code/ai-software-engineering-team
   python3.12 -m venv .venv && source .venv/bin/activate
   pip install -e ".[dev]"
   ai-team doctor
   ```

Keep both `ai-team` and the repositories it works on inside the Linux filesystem (for example
`~/code/...`), not under `/mnt/c/...`. Git worktrees and Docker bind mounts are much slower on
the Windows drive, and file permissions there do not behave like Linux permissions. Set
`ANTHROPIC_API_KEY` in the WSL shell (for example in `~/.bashrc`), not in Windows.

The pinned dependencies are `claude-agent-sdk==0.2.190`, which bundles Claude Code CLI 2.1.337,
and pydantic 2.14, typer 0.29, rich 15, and PyYAML 6 within compatible ranges.

### Claude API authentication

Set `ANTHROPIC_API_KEY` in the shell that runs `ai-team`. The SDK does not read `.env` files.
`.env.example` shows how to load one yourself. Bedrock, Vertex and Foundry are also supported
through the CLI's own variables (`CLAUDE_CODE_USE_BEDROCK=1` and so on). Add any extra
variables they need to `agents.passthrough_env`.

Agents never see your other environment variables. The agent CLI process is started through
an env-scrubbing shim that only passes `ANTHROPIC_*`, `CLAUDE_CODE_*`, locale, `PATH` and proxy
variables. It also gets an isolated `HOME`, so your `~/.claude` settings, hooks and credentials
are not loaded.

### GitHub authentication

Run `gh auth login`. Only the trusted application uses `gh`, to fetch issues and to push and
open PRs. Agents never receive GitHub credentials.

### Isolation (Docker)

```bash
docker build -t ai-team-sandbox:latest -f templates/sandbox.Dockerfile .   # extend for your stack
```

Each command runs in a fresh container with these protections:

- `--network none`, except for setup commands
- `--cap-drop ALL` and `no-new-privileges`
- a read-only root filesystem
- PID, memory and CPU limits
- only the worktree mounted, with its `.git` pointer read-only
- no credentials and no Docker socket

If Docker or the sandbox image is unavailable, commands are **not run**, checks are recorded
as `not_run`, and the run pauses. Build the image once (Python 3.12, Node 20.19, git):

```bash
docker build -t ai-team-sandbox:latest -f templates/sandbox.Dockerfile templates
```

For a repository you fully trust you may opt in to host execution, which is **not isolated**:

```yaml
execution:
  isolation: local_trusted
  isolated_environment_required: false
```

`local_trusted` voids more than isolation: tests and builds run as your user and can rewrite
the run state itself (approvals, findings, check results). The application detects a changed
config snapshot, and keeps **agent** commands off the host unless you also set
`allow_agent_commands_on_host: true`, but the approval and verification guarantees in this README
only hold in Docker mode.

Independent tests only count when they are executed. A run is never ready for review unless
`tests.independent_test_command` runs the QA tests (onboarding proposes it). Security tests
are written only when `tests.independent_security_test_command` can run them; otherwise the
pull request says that none were written.

## Usage

### 1. Onboard a repository (Day 1)

```bash
ai-team onboard --repo /path/to/repository           # interactive approvals
ai-team onboard --repo /path/to/repository --yes     # pre-approve running discovered commands + install
```

Onboarding takes these steps:

1. Discovers technologies, docs, tests and candidate commands deterministically.
2. Has the Architect, QA and, when sensitive code is detected, the Security agents investigate a
   read-only checkout.
3. Writes a proposed package to the state directory.
4. Asks before executing any newly discovered setup or verification command.
5. Records baseline results and gaps.
6. Asks before installing `AGENTS.md` and the `.ai-team/` files into the repository.

An existing `AGENTS.md` is merged between `<!-- ai-team:begin/end -->` markers. `CLAUDE.md` is
never modified. Review the files, edit `.ai-team/config.yaml` (scopes, verification commands),
then **commit** them.

### 2. Run a ticket

```bash
ai-team run --repo /path/to/repository --ticket-file examples/sample-ticket.yaml
ai-team run --repo /path/to/repository --issue 156
ai-team run --repo ... --ticket-file ... --mode autonomous     # skip routine planning approvals
ai-team run --repo ... --ticket-file ... --provider mock       # offline, deterministic, MOCKED
```

**Interactive** mode (the default) asks you to approve the requirements and the technical plan.

**Autonomous** mode skips those routine approvals. It still pauses for:

- ambiguous requirements and business decisions
- dependency or migration changes
- scope exceptions
- unavailable isolation
- exhausted limits

Both modes stop at `ready_for_review`. Neither mode ever merges.

### 3. Monitor, answer questions, approve

```bash
ai-team list
ai-team status  --run <run-id>            # add --json for machine-readable output
ai-team inspect --run <run-id>            # attempts, approvals, checks, events, artifact paths
ai-team pending --run <run-id>
ai-team approve --run <run-id> --approval <APR-id> -m "comment or answers"
ai-team approve --run <run-id> --approval <APR-id> --reject -m "use the existing export service"
ai-team resume  --run <run-id>
ai-team cancel  --run <run-id>
```

When a terminal is attached, decisions are prompted inline. Otherwise, or if you choose
"later", the run stops in an `awaiting_*` status and continues after `approve` + `resume`.

### 4. Resume an interrupted run

`ai-team resume --run <id>` reconciles the stored state with what actually exists:

- Attempts that were still `started` become `interrupted`. Their outcome is unknown and is not
  trusted.
- An in-progress assignment adopts its commit if the trusted app had already created one.
  Otherwise it restarts in a **new** worktree, and the old one is preserved.

A second process cannot drive the same run, because of the per-run `flock`.

### 5. Review the integrated implementation

```bash
ai-team status --run <id>       # shows integration branch and final verified commit
git -C /path/to/repository log --oneline main..ai/<run-id>/integration
git -C /path/to/repository diff main...ai/<run-id>/integration
cat ~/.ai-team/runs/<run-id>/pull_request.md
```

### 6. Publish a pull request

Enable `github.publish_pull_requests: true`, then run:

```bash
ai-team publish --run <run-id>          # asks for confirmation; --yes to confirm non-interactively
```

Before publishing, the application:

- re-proves readiness from recorded evidence
- checks that the integration branch still points at the verified commit
- refuses if `main` moved since verification (`--accept-stale-base` to override)

It then pushes only that commit to `ai/<run-id>/integration` and reuses an existing open PR
before creating a draft one. Publication is safe to retry. It never merges or approves.

### Example interaction

This is real output from a mock-provider run on a small temporary repository, trimmed. It is
**MOCKED**: no AI model produced these changes.

```text
$ ai-team run --repo . --ticket-file ticket.yaml --provider mock --mode autonomous
         agent organizer → analyze_ticket
  requirements requirements v1: 3 acceptance criteria
      approval requirements v1 auto-approved by autonomous policy
         agent architect → plan
         agent security_engineer → security_plan_review
          plan technical plan v1: 2 assignment(s)
      approval plan v1 auto-approved by autonomous policy
         agent qa_reviewer → test_plan
        status test plan with 3 case(s); starting implementation
assignment_done ENG-01: commit fa40a68857d2 (1 file(s)) → completed
assignment_done SEC-TESTS: commit 150185bb109f (1 file(s)) → completed
assignment_done QA-TESTS: commit 374516fb9304 (1 file(s)) → completed
assignment_done ENG-02: commit 643f5dd78fbf (1 file(s)) → completed
     scheduler completed=['ENG-01', 'SEC-TESTS', 'QA-TESTS', 'ENG-02'] ... max_concurrency=3
        status integrated 4 assignment(s) at 8fa359a08957
  verification checks at 8fa359a08957: unit=passed
        review qa_reviewer: 0 new finding(s); [MOCKED] no issues found
        review security_engineer: 0 new finding(s); [MOCKED] no issues found
        status ready for human review; PR description at ~/.ai-team/runs/20261209-160004-ee46/pull_request.md
```

## Configuration

`.ai-team/config.yaml` is validated strictly, snapshotted with a SHA-256 hash when a run
starts, and enforced by the application. The annotated template is
[templates/config.yaml](templates/config.yaml). The reference is
[docs/configuration.md](docs/configuration.md). Validate it with
`ai-team config-check --repo <path>`.

## Security boundaries (summary)

- **No host shell for agents.** `Bash` is removed. Commands go through a mediated
  `run_command` tool that executes in the sandbox. The real CLI session reports exactly
  `Read, Glob, Grep, Edit, Write, StructuredOutput, mcp__ai_team__run_command`, and this is
  verified by `tests/integration/test_claude_cli_wiring.py`.
- **Post-hoc validation is the boundary.** The trusted app diffs every worktree against its
  start commit. It rejects out-of-scope paths, protected paths (policies, `AGENTS.md`, CI,
  `.env`), independent QA and security tests, test-runner config, path traversal, symlink
  escapes, `.git` tampering, and moved HEADs. It then commits only accepted files itself, with
  hooks disabled.
- **Evidence over claims.** Changed files, SHAs, exit codes, JUnit counts and costs come from
  git, processes and SDK result messages.
- **Humans own decisions.** Approvals that require a human can only be recorded with a
  `human:*` responder. Agents have no approve, merge or deploy capability.

Full model and known gaps: [docs/security-model.md](docs/security-model.md).

## Where each lesson lives

| Lesson | Implementation |
|---|---|
| 1. Repository onboarding | `ai_team/services/onboarding.py` (discovery, agent investigation, approvals, baseline, install), `ai_team/prompts/architect.md`, `qa_reviewer.md` |
| 2. Organizer, Architect, planning | `ai_team/orchestrator.py` (`_intake`, `_requirements_approval`, `_planning`, `_plan_approval`, `_materialise_assignments`), `ai_team/policies.py` (`validate_assignment_graph`, `pattern_within`) |
| 3. Independent QA and testing | `orchestrator.py` (`_test_planning`, `QA-TESTS` assignment, `_pre_implementation_tests`), `policies.classify_change` (QA-owned paths), `services/verification.py` |
| 4. Parallel development, isolated environments | `ai_team/scheduler.py`, `services/worktrees.py`, `services/permissions.py`, `services/environments.py`, `agents/claude_provider.py` (shim, tool set, hook) |
| 5. Reviews, security verification, corrections | `orchestrator.py` (`_reviewing`, `_review`, `_correcting`, `_escalated`), `policies.evaluate_readiness`, `services/pull_requests.py` |

## Running tests

```bash
pytest -q                 # deterministic; no API key, no network, no paid calls
pytest -m docker -q       # sandbox escape attempts (requires a Docker daemon)
ANTHROPIC_API_KEY=... pytest -m live tests/live -q   # ONE real, paid call capped at $0.50. Opt-in only
ruff check . && ruff format --check .
```

Most recent local result (macOS, Python 3.12.11, Docker daemon running with the image built
from `templates/sandbox.Dockerfile`): **209 passed, 1 deselected** in 4m02s. That is 130 unit,
28 integration (including the 4 Docker sandbox tests) and 51 end-to-end tests. The deselected
test is the opt-in live test (one real Claude call). The independent evaluation's 73
regression tests also pass against this revision.

## Repository layout

```text
ai_team/            cli, orchestrator, scheduler, models, state, configuration, policies, redaction
ai_team/agents/     provider interface, claude_provider, mock_provider, runner, registry
ai_team/services/   onboarding, github, worktrees, environments, permissions, verification,
                    integration, pull_requests
ai_team/prompts/    one editable Markdown instruction file per role
templates/          annotated config.yaml, sandbox.Dockerfile
docs/               architecture, implementation plan, configuration, security model, roles,
                    lifecycle, limitations
examples/           sample ticket, mock script
tests/              unit/, integration/ (real git, publication, real CLI wiring, docker), end_to_end/, live/
```

## License

MIT, see [LICENSE](LICENSE).
