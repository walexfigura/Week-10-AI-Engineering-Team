# Known limitations and incomplete functionality

## Validation status

| Capability | Status |
|---|---|
| Orchestration, policies, state, scheduler, git, verification, publication | Implemented. Exercised by deterministic tests with real git, real processes, and a fake `gh` |
| Claude provider | Implemented against `claude-agent-sdk==0.2.190`. **Wiring verified against the real Claude Code CLI 2.1.337 with a black-holed API (zero cost)**: options accepted; tools, MCP server and permission mode confirmed. **Live use so far: one complete run** on the demo repository (34 invocations, $16.22, reached `ready_for_review`). That is a single data point, not a benchmark: agent quality, reliability and cost on other repositories and tickets are unmeasured |
| Docker isolation | Implemented. Argument hardening is unit-tested; the Docker tests (`pytest -m docker`) ran against a live daemon with the image built from `templates/sandbox.Dockerfile` (see README for the recorded result) |
| GitHub publication | Tested against a bare git remote and a fake `gh`. Not yet run against github.com |

## Functional limitations

- **No hard monetary cap.** The SDK's `max_budget_usd` is checked between turns. The
  application reserves each invocation's full budget against `limits.max_total_cost_usd`,
  which keeps spend conservative but not exact. A human cannot raise the total budget of an
  existing run. Start a new run instead.
- **Provider credential exposure.** See [security-model.md](security-model.md), known gaps 1
  and 2. The credential-injecting proxy pattern is not shipped.
- **Agents can only run commands in the sandbox image.** The image must contain the
  repository's toolchains. `templates/sandbox.Dockerfile` is generic.
- **Dependency installation** happens through `execution.setup_commands` with network access.
  Caching across containers relies on dependencies being installed into the worktree, for
  example `node_modules` or `.venv`.
- **Services such as databases** are only documented (`execution.services`). The application
  does not start them. Use setup commands or a pre-started test service reachable from the
  configured Docker network.
- **Conflict resolution** is limited to conflicts within one engineer role's scope. Conflicts
  that cross roles escalate to a human.
- **Plan revisions** rebuild integration on a new branch (`integration-p<N>`). Completed
  assignments whose definition did not change are preserved. Verification and reviews always
  re-run.
- **Pre-implementation tests** are run and recorded. The application distinguishes
  "failing as expected", "already passing" and environment errors as events, but it does not
  block on them.
- **The QA agent's coverage judgement** is semantic. The application records traceability from
  acceptance criteria to test cases, plus uncovered criteria, but cannot prove completeness.
- **Spending is reported as `total_cost_usd` from the SDK.** The mock provider reports
  synthetic costs, which are labelled as mocked.
- **Human waivers of findings are not implemented.** A blocking finding can only be resolved by
  a correction round, or the run is stopped. (The unused "approved exception" status was removed.)
- **`local_trusted` execution** runs repository code as your user; it can alter run state and
  verification evidence. See security-model.md, known gap 4.
- **Windows** is not supported.
- **Prompt injection** is mitigated, not prevented. The guarantees come from enforcement
  (validation, approvals, sandbox), not from prompts.
