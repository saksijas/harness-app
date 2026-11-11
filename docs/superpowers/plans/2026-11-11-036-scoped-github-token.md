# 036 Scoped GitHub token: plan

**Spec:** [036 scoped GitHub token](../specs/2026-11-11-036-scoped-github-token-design.md). One task: the credential, its config, the guard's secret paths and doctor share `core/agent_gh.py` and are tested by one world.

## Task 1: the App installation token behind `GhCredential`

- **E2E first:** `tests/e2e/test_agents_gh_app.py` (spec, Tests 1–7), artifact `agents_gh_app.e2e.json`. GitHub's token API is an `httpx.MockTransport` (`agent_gh.TRANSPORT`).
- `config.py`: `GitHubAppSettings` (`app_id`, `installation_id`, absolute `private_key_path`), `Settings.github_app`, the key in `sandbox_deny_read`, the server refusal naming 036b (fenced `# 036 Task 1`).
- `core/agent_gh.py`: `AppTokenCredential` (env `GH_TOKEN`, no allowRead, `github_app`), `AppTokens` (JWT, mint, identity checks, cache, 60 s failure backoff), `access_for` picks the credential, narrows `registered_slugs`, adds the key to `secret_paths`; `to_json`/`from_json` carry `secret_paths`; `app_status` for doctor.
- `doctor.py`: the App line without `AGENTS_GH_RISK`, key checks, the key in the Codex risk line.
- Docs: HOW-IT-WORKS agents gh line, the 036 follow-up entry and row, CHANGELOG.
- **Checks:** `test_agents_gh_app`, `test_agents_gh_access`, ruff on the changed files.

**Risks:** spec Risks (a synchronous mint; one repo only).
