# 036 Scoped GitHub token: a per-task App installation token for agents

**Date:** 2026-11-11. **Roadmap:** [036](../followups/README.md#036--pay-down-the-laptop-accepted-risks-a-per-task-scoped-github-token-pair-on-servers). **Base:** `main` at 053b1dec. **Approval:** auto-approved by the operator (no approval round).

## The requirement

Agents on full-access repos use gh with the daemon's own login (`core/agent_gh.ConfigDirCredential`: `GH_CONFIG_DIR` plus the sandbox's `allowRead` of that dir). Doctor lists the cost as an accepted risk: "agents' sandboxes can read the daemon's gh login file". A prompt-injected shell can read a token that is the operator's whole GitHub account. That is fine while the operator watches. It is not fine unattended, and 032 and 033 lead there.

036 swaps the credential behind the seam (`GhCredential`) for a GitHub App installation token that Core mints for each task. The token is scoped to the task's repo and expires within the hour. It is never the operator's login. Who gets gh (`access_for`), the levels and the guard (`runtimes/gh_guard.py`) do not change.

## Decisions

**D1. Config.** `github_app` in `switchboard.yaml`, off when absent:

```yaml
github_app:
  app_id: 123456
  installation_id: 7890123
  private_key_path: /Users/me/.switchboard/github-app.pem   # absolute; 0600
```

Absent means today's `ConfigDirCredential`: nothing changes. Present means every agent that `access_for` gives gh gets an `AppTokenCredential`. `gh_config_dir` is still required. It stays the daemon's own login, which Core uses for `own_pr`, `verify_write`, publishing and doctor's `github auth`; agents no longer get it. The key path is added to `Config.sandbox_deny_read`, next to the gh dir, so no sandboxed command can read it.

**D2. The mint.** `agent_gh.AppTokens` signs an RS256 JWT (`iss` = app id, `iat` 60 s back, `exp` 9 min ahead; pyjwt[crypto] is already pinned). It then calls `POST /app/installations/{id}/access_tokens` with:

- `repositories: [<the task's repo name>]`;
- `permissions` by level:
  - `read`: `contents`, `pull_requests`, `issues`, `actions`, `checks` and `metadata`, all `read`;
  - `act`: the same, but `pull_requests`, `issues` and `actions` are `write` (comments, title/body/labels, thread replies and resolves, CI re-runs: what `act` allows).

`contents` is never `write`: agents never push (Core publishes, `runtimes/policy.CORE_PUBLISHES`). That is stricter than the roadmap's "`sb/<task>-*` pushes", and installation tokens cannot scope to branches anyway.

**D3. Identity checks on the answer.** The mint is accepted only when GitHub answers 201 and the token starts with `ghs_`. The answer's `repositories` must be exactly the task's repo (`full_name`, compared case-insensitively). Its `permissions` must be no wider than the ones asked for. `expires_at` must parse and lie in the future. Any other answer, an HTTP error, a timeout or a key that cannot sign means the run gets **no gh**. Core never falls back to the daemon's login: falling back would put back the very risk 036 removes. The reason (an HTTP status or an exception class, never a body or the token) goes to the daemon log. The run's timeline then has no `run.runtime.gh_access` row, as for any run without gh.

**D4. Per task, cached, refreshed.** The cache key is (task id, level, repo slug). Every run open asks again (`access_for` already runs at every open and resume). A cached token is reused while more than 10 minutes of it are left; otherwise Core mints a new one. A failed mint is not retried for 60 s, so a GitHub outage costs one blocked call per minute and not one per open. The call is synchronous with an 8 s timeout, because `access_for` is synchronous where `RunManager._spec` builds the spec. A run that lives longer than its token sees gh answer 401 after the hour; its next open (a resume, a restart) gets a fresh token. Refreshing mid-session is follow-up 036b.

**D5. Where the token goes.** It goes into the run's env as `GH_TOKEN`, the same place `ConfigDirCredential.env()` goes today (the Claude options, the Codex shell env). The other token names are blanked, `GH_PROMPT_DISABLED=1` is set, and `GH_CONFIG_DIR` is left out. `allow_read()` is empty, so the gh dir stays in the sandbox's denyRead. Nothing is written to disk, the worktree or the log. Runtime events are already redacted (`activity._TOKEN_SHAPES` covers `ghs_`). `repr` hides the token.

**D6. One repo.** With the App credential, `GhAccess.registered_slugs` is the task's repo only. The token can read nothing else, so the guard denies `-R octo/lib` up front with its usual "not a registered repo" reason rather than letting GitHub answer 404. This is the one capability that narrows: reads of other registered repos. Doctor's line says so.

**D7. Guard secrets.** `GhAccess.secret_paths` becomes the gh dir (as given and resolved) followed by the private key (as given and resolved). The guard's token-read check (`reads_secret`, `tool_reads_secret`) then refuses a command that names either. `to_json`/`from_json` carry `secret_paths` for the hook process. Codex hooks stay unproven (`CODEX_HOOKS_PROVEN = False`, C0): L-GH-5 is the operator's live check, and this build does not flip it.

**D8. Doctor.** `agents gh`, with `github_app` set:

- the key cannot sign (missing, unreadable, not an RSA PEM): WARN `github_app private key at <path> cannot sign: agents get no gh; fix: …`;
- the key is readable by group or others: WARN with `fix: chmod 600 <path>`;
- otherwise OK: `agents use a per-task GitHub App token (app <id>, installation <n>; the task's repo only, at most 1 h) on full-access repos: …; Core checks writes and publishes as <login>`, **without** the `accepted risk: agents' sandboxes can read the daemon's gh login file` line.

Doctor does not mint a token: that would be a network write on every doctor run. The Codex read-isolation risk line names the key path next to the gh dir, because Codex has no read-deny list on a laptop.

**D9. Pair on servers: still refused, and the refusal says why.** Allowing `compose.enabled: true` with `worker_user` also needs:

- the Pair author's credential to be the scoped token (today the author gets `GH_CONFIG_DIR` directly in `runtimes/claude.py`, and on a server that dir is 0700 and owned by the daemon user);
- GitHub hosts in the server's per-run egress namespaces;
- the admission path (`compose/admit.OFF_SERVER`) and the security probe's server rows.

None of that is a config switch, and opening compose on a server without it would hand a worker either the daemon's login or no gh at all. So this build keeps the refusal. It points the message at follow-up 036b and keeps the default off. `access_for` still gives no gh on a server (`worker_user`): full access is laptop only.

## Not here (follow-up 036b)

- Refreshing a token in the middle of a session (gh credential helper or a rotated per-run file).
- The Pair author on the App token, then Pair (compose) on servers: D9's three parts, with the server egress and probe rows.
- Revoking a task's token when its run ends (`DELETE /installation/token`); today it expires within the hour.
- The reviewer posting as the App (HOW-IT-WORKS "036's GitHub App gives the reviewer its own identity").
- A doctor `--mint` probe that mints and revokes once.

## Tests

End-to-end first: `tests/e2e/test_agents_gh_app.py` runs a `GhWorld` with `github_app` set, the real ClaudeRuntime, and an `httpx.MockTransport` for GitHub's token API (no network). It proves:

1. the planner's and the builder's env carry the minted `GH_TOKEN`, no `GH_CONFIG_DIR`, and no allowRead of the gh dir; the gh dir and the key are in denyRead;
2. the mint request is right: the JWT verifies with the App's public key (`iss`, `exp`), the path names the installation, the body names the repo and the level's permissions;
3. the cache works: a second open reuses the token, and an open near expiry mints again;
4. it fails closed: a 500, an answer for the wrong repo, or wider permissions mean no gh and never the daemon's login;
5. the guard refuses a Bash line that names the key;
6. doctor's line names the App and drops the accepted risk, and warns on a group-readable key;
7. the artifact `agents_gh_app.e2e.json`.

The existing `test_agents_gh_access.py` stays green unchanged: no `github_app` means `ConfigDirCredential`.

## Risks

- The mint blocks the event loop for up to 8 s when GitHub is slow (D4). It happens once an hour per task and level, and once a minute while GitHub is down.
- A wrong `installation_id` (the App installed on another owner) fails every mint: agents get no gh, and nothing else breaks. Doctor cannot tell before a mint (D8).
- Reads of other registered repos are lost with the App credential (D6), on purpose.
