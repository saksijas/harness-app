# Harness prompts and agent roles (reference)

These are the prompts, agent role definitions, review checklists and role/policy configs from **Harness**, the project Switchboard replaced. The Harness code was removed in the cleanup (PR #28). These files are kept on purpose as **reference material**: they hold prompt and role work worth reusing in Switchboard's personas, task modes and review prompts. No Switchboard code loads them.

| folder | what it is |
| --- | --- |
| `prompts/agents/` | per-model agent roles: critic (Opus), implementer (Opus, Sonnet), inspector (Haiku), planner (Fable) |
| `prompts/` | lead, coordinator, merger, harness and orchestrator prompts for Claude and Codex, and the review contract |
| `config/` | `roles.yaml`, `policies.yaml`, `playbooks.yaml`, `model-tiers.yaml`, the role topology example and the review checklists |
| `skills/` | the Hermes intake skill |
| `review-contract-doc.md`, `hermes-control-PROTOCOL.md` | the review contract doc and the old control channel's protocol |

Which of these to port into Switchboard, and how, is tracked in follow-up 015 (`../../followups/015-port-harness-prompts.md`). The originals, with their full history, are in git before PR #28.
