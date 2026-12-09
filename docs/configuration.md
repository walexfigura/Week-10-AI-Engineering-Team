# Configuration reference

File: `<repo>/.ai-team/config.yaml`. The schema is `ai_team/configuration.py` (`TeamConfig`).
The annotated template with every default is [`templates/config.yaml`](../templates/config.yaml).

## Validation

- **Strict.** Unknown keys are errors (`agents.provder: unknown setting …`).
- **Safety literals.** `permissions.production_access`, `automatic_merge` and `automatic_deploy`
  only accept `false`.
- **Explicit opt-in to host execution.** `execution.isolation: local_trusted` requires
  `isolated_environment_required: false`.
- **No secrets in `execution.env`.** Keys matching TOKEN, SECRET, PASSWORD, API_KEY or
  PRIVATE_KEY are rejected.
- **Repository-relative paths.** Scopes, test paths and protected paths cannot be absolute or
  contain `..`.
- **Check rules.** Verification command IDs must be unique and lowercase, and `junit` results
  require a `junit_path`.
- Check a file with `ai-team config-check --repo <path> [--json]`.

## Snapshot semantics

When a run starts, the validated config is serialised canonically and hashed (SHA-256). The
JSON is stored on the run and in `runs/<id>/config_snapshot.json`. Every later decision reads
the snapshot. Editing the file, or an agent editing it, cannot change an in-flight run, and
`.ai-team/**` is protected from agent edits anyway. Check results carry the hash. A result
produced under a different hash does not count towards readiness.

The CLI flags `--mode` and `--provider` are applied before the snapshot is taken and are part
of it.

## Sections

| Section | Key settings | Enforced by |
|---|---|---|
| `repository` | `default_branch`, `base_ref` | `create_run` (base commit), publication (stale-base check) |
| `agents` | provider, concurrency, models, turns, per-invocation budget, timeout, attempts, `passthrough_env`, `isolated_home` | scheduler, `AgentRunner`, Claude provider |
| `execution` | `approval_mode`, `isolation`, docker hardening, `setup_commands`, non-secret `env`, timeouts, `agent_commands_enabled` | orchestrator checkpoints, `environments.get_environment` (fail-closed) |
| `scopes` | `frontend`, `backend`, `shared` globs | plan validation (scope exceptions need human approval), change validation |
| `permissions` | dependency/DB policies (`allowed`/`approval_required`/`forbidden`), manifest and migration globs, extra protected paths | `policies.classify_change`, plan validation |
| `tests` | `qa_test_paths`, `security_test_paths`, `test_config_paths`, `independent_test_command` | path policy, verification (`independent-tests` required check) |
| `verification` | `commands`, `max_correction_rounds`, `max_retries_per_finding`, `human_approval_required`, `blocking_severities`, `block_on_suspected` | verification, corrections, readiness, publication |
| `security` | `always_review`, trigger keywords, paths, labels | `policies.security_review_reasons` |
| `limits` | `run_deadline_minutes`, `max_total_cost_usd`, `max_agent_invocations` | `AgentRunner._reserve`, scheduler deadline |
| `github` | `publish_pull_requests` (default false), remote, repository, draft, labels | `publish_run` |

## Glob semantics

Patterns are anchored at the repository root:

- `*` matches within one path segment.
- `**` crosses segments.
- `**/` may match nothing.
- A trailing `/` matches everything below that directory.

For example, `backend/**` matches `backend/a/b.py`, and `**/conftest.py` matches
`conftest.py` and `x/conftest.py`.

An assignment scope counts as within a configured scope only when containment can be proven
conservatively. For example, `backend/api/**` is within `backend/**`, but `**/*.py` is not.
Anything else needs human approval as a scope exception.

## Built-in protected paths (cannot be removed)

`.ai-team/**`, `AGENTS.md`, `CLAUDE.md`, `**/CLAUDE.md`, `.claude/**`, `.mcp.json`, `.git/**`,
`.gitmodules`, `.github/workflows/**`, `.gitlab-ci.yml`, `.husky/**`, `.pre-commit-config.yaml`.

## Verification command example (JUnit)

```yaml
verification:
  commands:
    - id: unit
      kind: unit
      command: npx vitest run --reporter=junit --outputFile=reports/unit.xml
      result_format: junit
      junit_path: reports/unit.xml
    - id: typecheck
      kind: typecheck
      command: npx tsc --noEmit
    - id: secrets
      kind: secrets
      command: gitleaks detect --no-git --source .
tests:
  qa_test_paths: ["tests/ai_team_qa/**"]
  independent_test_command: npx vitest run tests/ai_team_qa
```

With `result_format: junit`:

- zero executed tests is recorded as `skipped`, which blocks a required check
- a missing report is recorded as `execution_error`
- failures are listed by test name, which allows precise baseline comparison
