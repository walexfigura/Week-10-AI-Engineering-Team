# Execution lifecycle

Each stage is a handler in `orchestrator.py` keyed by `RunStatus`. Handlers are idempotent.
`Orchestrator.advance()` holds the run lock and loops until the run waits for a human or
finishes.

| Status | What happens | Leaves to |
|---|---|---|
| `intake` | Organizer `analyze_ticket` (ticket wrapped as untrusted). Requirements vN persisted | `awaiting_clarification` if a blocking question or business decision exists; else `awaiting_requirements_approval` |
| `awaiting_clarification` | Human answers via prompt or `approve -m` (both modes) | `intake` (re-analysis with answers; max 3 rounds) |
| `awaiting_requirements_approval` | Human approval (interactive) or `policy:autonomous` approval. Security triggers evaluated | `planning`; rejection → `intake` with feedback |
| `planning` | Architect `plan`. DAG/scope/policy validation; invalid plans go back to the Architect (max 3). Security engineer `security_plan_review` if required | `awaiting_plan_approval` |
| `awaiting_plan_approval` | Human approval in interactive mode, **and in autonomous mode** when there are scope exceptions, dependency or DB changes requiring approval, or security blocking concerns | `test_planning`; rejection → `planning` |
| `test_planning` | QA `test_plan` from approved requirements and contracts only. Test cases persisted. `QA-TESTS` (and `SEC-TESTS` when security review is required **and** `independent_security_test_command` can run them) assignments created. On an approved plan revision, assignments absent from the new plan, plus earlier corrections and conflict resolutions, become `superseded` and are never integrated | `implementing` |
| `implementing` | Scheduler runs ready assignments concurrently. Each runs in a new worktree (`<id>-a<n>`, the attempt number persisted first; an existing unrecorded path is preserved as an orphan and skipped) from a recorded revision. When agent commands are enabled, `execution.setup_commands` first install dependencies into the worktree in the execution environment (with network); files they create are never committed and are excluded from validation only while unchanged. Then agent → validation → trusted commit. Before any implementation work starts, the run checks that the execution environment is available and escalates immediately if it is not. QA tests are run once against the pre-implementation code | `awaiting_change_approval`, `integrating`, or `escalated` |
| `awaiting_change_approval` | Dependency manifests, migrations and manifests that can carry test runner configuration wait for a human (plan-level dependency/DB pre-approval covers only the plan's own assignments, not corrections). A correction that changes independent QA/security tests waits for a human `test_change` decision | `implementing` |
| `integrating` | Merge recorded commits in topological order onto the integration branch. A conflict creates a `MERGE-nn` assignment scoped to the conflicted files | `verifying` or `implementing` |
| `verifying` | Setup commands, baseline at base commit (once), required checks at the integrated commit, all in the execution environment | `reviewing`, or `escalated` if checks could not run |
| `reviewing` | QA `review` (+ Security `security_review` if required) in a fresh session with ticket, requirements, plan, docs, diff and recorded check results. Prior findings re-assessed | `correcting` or `ready_for_review` |
| `correcting` | Limits checked (`max_correction_rounds`, `max_retries_per_finding`). Organizer `plan_corrections`. Scopes validated against approved scopes. `FIX-r-nn` assignments start from the integrated commit; `requires_architect` → `planning` (plan v+1, renewed approval) | `implementing`, `planning`, `escalated` |
| `escalated` | Human decides: retry (one more correction round, failed work reset, counters reset, deadline extended) or stop | previous stage, or `failed` |
| `ready_for_review` | Readiness proven; `pull_request.md` written | `publishing`/`published` via `ai-team publish` |

## Readiness (all must hold, from persisted evidence)

- The run's config snapshot still matches its recorded SHA-256 (otherwise: "run state tampered").
- Every assignment is `completed` (superseded ones excepted), and every integrated assignment
  belongs to the approved plan version.
- `tests.independent_test_command` is configured (its check is required), and security tests
  that were written are executed by `tests.independent_security_test_command`.
- Every required check has a `passed` result for **the integrated commit and the run's config
  hash**. A failure is tolerated only when `allow_baseline_failures` is set and JUnit results
  show the same tests failed at the base commit.
- The QA review was performed on the final commit, and so was the security review when it is
  required.
- No open blocking findings remain.
- Requirements and plan approvals exist for the **current** versions, and nothing is pending.
- Integrated changes stay within the union of approved assignment scopes and touch no
  protected paths.

## Recovery

On every `advance()`:

- Attempts still marked `started` become `interrupted`; their outcome is unknown and not trusted.
- `in_progress` assignments adopt a commit only if git shows a trusted-app commit carrying
  their `Run:`/`Assignment:` trailers. Otherwise they restart in a new worktree. The old
  worktree, including any partial files, is kept.
- If the integration branch moved unexpectedly, integration is redone.

External actions with unknown outcomes are never blindly repeated. Publication re-checks the
remote branch and lists existing PRs before creating one.
