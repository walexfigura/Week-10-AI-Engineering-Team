# Agent roles

Instructions live in `ai_team/prompts/<role>.md` and can be edited freely. **Permissions do not
come from the prompts.** They come from `agents/registry.py` (tools, purposes) and
`policies.classify_change` (paths).

| Role | Purposes (structured output) | Built-in tools | `run_command` | May write |
|---|---|---|---|---|
| Organizer | `analyze_ticket` (TicketAnalysis), `plan_corrections` (CorrectionPlan), `pr_summary` (PullRequestSummary) | Read, Glob, Grep | no | nothing |
| Architect | `plan` (TechnicalPlan), `onboard_architect` | Read, Glob, Grep | no | nothing |
| Frontend Engineer | `work` (WorkReport) | Read, Glob, Grep, Edit, Write | yes | assignment scope ∖ (independent tests, test config, protected) |
| Backend Engineer | `work` (WorkReport) | Read, Glob, Grep, Edit, Write | yes | assignment scope ∖ (independent tests, test config, protected) |
| QA / Reviewer | `test_plan` (TestPlan), `work` (QA tests), `review` (ReviewReport), `onboard_qa` | read-only, or +Edit/Write for `work` | `work`, `review` | `tests.qa_test_paths` only |
| Security Engineer | `security_plan_review`, `work` (security tests), `security_review` (ReviewReport), `onboard_security` | read-only, or +Edit/Write for `work` | `work`, `security_review` | `tests.security_test_paths` only |

No role ever receives: Bash, WebFetch, WebSearch, Task/Agent (sub-agents), Skill, or
NotebookEdit.

## Which roles participate

- Every ticket uses the Organizer, Architect, QA (test plan, tests, review), and the engineers
  the plan assigns. A frontend-only plan runs no Backend Engineer.
- The Security Engineer joins only when `policies.security_review_reasons` returns reasons:
  - ticket keywords or labels (authentication, authorization, payments, exports, customer data…)
  - sensitive areas flagged by the Organizer
  - the Architect's recommendation
  - security-sensitive changed paths
  - `security.always_review`

## Independence

- Every invocation is a fresh session; nothing resumes another agent's session.
- QA builds its test plan before any implementation exists, from approved requirements and
  contracts only.
- Reviewers receive the diff and the recorded check results. They never receive the engineers'
  self-reports or reasoning.
- Reviewers' expected behaviour is anchored to approved acceptance criteria.
