# Harness prompts and agent roles (reference)

These are the prompts, agent role definitions, review checklists and role/policy configs from **Harness**, the project Switchboard replaced. The Harness code was removed in the cleanup (PR #28). These files are kept on purpose as **reference material**: they hold prompt and role work worth reusing in Switchboard's personas, task modes and review prompts. No Switchboard code loads them.

| folder | what it is |
| --- | --- |
| `prompts/agents/` | per-model agent roles: critic (Opus), implementer (Opus, Sonnet), inspector (Haiku), planner (Fable) |
| `prompts/` | lead, coordinator, merger, harness and orchestrator prompts for Claude and Codex, and the review contract |
| `config/` | `roles.yaml`, `policies.yaml`, `playbooks.yaml`, `model-tiers.yaml`, the role topology example and the review checklists |
| `skills/` | the Hermes intake skill |
| `review-contract-doc.md`, `hermes-control-PROTOCOL.md` | the review contract doc and the old control channel's protocol |

Which of these to port into Switchboard, and how, is tracked in follow-up 015 (`../../followups/README.md#015--port-the-useful-harness-prompts-and-agent-roles`). Everything else the cleanup removed (code, docs, tests, configs, tools) is mapped in follow-up 016 (`../../followups/README.md#016--harness-salvage-the-rest`). The originals, with their full history, are in git before PR #28.

## Harness docs (restored, follow-up 016)

The cleanup also deleted about 320 Harness docs (runbooks, diagnoses, incident notes, measurements). A light audit (follow-up 016) kept the ones with something Switchboard can use, in `docs/` here, grouped by subject. Each is a Harness-era document, unedited except for the redactions below, so names like Builder, Reviewer, Sol, Fable and seat refer to Harness. They are reference for planning, not instructions for Switchboard.

| folder (under `docs/`) | docs | what is in it |
| --- | --- | --- |
| `accounts-and-usage/` | 8 | the Claude usage census (usage meters over HTTP), setup-token grants, credential renewal and login expiry, credentials as a first-class system, provider limit families, the stored-logins runbook |
| `token-cost/` | 4 | what a session's context is made of, cost attribution from transcripts, the per-task census, the subagent model mix baseline |
| `evals-and-baselines/` | 1 | the controlled baseline design: matched arms, held-out split, config fingerprints |
| `operations-and-recovery/` | 8 | reboot recovery, atomic transitions, system wind-down and resume, daemon startup, host pressure, the daemon-owned job table, self-activation with rollback |
| `merge-and-ci/` | 2 | merge with an unknown outcome, CI custody after a merge |
| `worktrees/` | 3 | reclaim rules: live-process check, deferral reasons, naming the holder |
| `testing-and-docs/` | 3 | impact-driven test selection, generated reference docs with a stale check, a test that pinned the schema |
| `cli-and-operator-surface/` | 6 | the CLI redesign, `explain` and `board`, the refusal registry and `stuck`, command cards, `--help` lookup measurement, decision dedupe |
| `design-lessons/` | 5 | derived readiness and the duplicated-fact inventory, durable identifiers, current intent, architecture |
| `dashboard-and-graph/` | 2 | the work-graph Mermaid export, a dashboard acceptance checklist |
| `tools-and-secrets/` | 2 | standard MCP connectors with secrets by reference, scoping an MCP server to one role |
| `remote-and-approvals/` | 1 | a phone console's trust model: closed intents, two-step confirm, expiry, idempotency |

What each one is worth and where it could go is in follow-up 016 (`../../followups/README.md#016--harness-salvage-the-rest`). The code and the other docs stay in git at `f93f54b^`.

**Redactions.** Private strings in these docs were replaced, and nothing else was changed: the operator's username in paths and launchd labels (`<operator>`), the Linear workspace slug (`<workspace>`), a customer repo and its integration branch (`<project-repo>`, `<integration-branch>`), and two UUIDs (`<uuid>`). No tokens, hostnames or account ids were found.
