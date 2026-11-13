# 084 Server logins

**Date:** 2026-11-13. **Roadmap:** 084 (followups README on `docs/084-085-server`, section "084 — Server logins"; infra spec §4.5 and §12, where it was "harness-app 059"). **Base:** `main` at `7ed3863a`. **Migration:** none.

## What

Switchboard is moving to a Hetzner Linux server. There, Claude logins must survive sudo and must fail loudly.

1. **Long-lived token.** `claude-worker` reads `<config_dir>/.oauth-token` and exports `CLAUDE_CODE_OAUTH_TOKEN`. `switchboard account login <alias> --long-lived` runs `claude setup-token` and stores the token there.
2. **`account check` sends a real request,** not only `claude auth status`.
3. **The orchestrator switches accounts on a login error,** not only on a usage limit.
4. **`account login` names the email that signed in** and refuses one other than the alias's configured `email`.

## Why

- sudo's `env_reset` strips `CLAUDE_CODE_OAUTH_TOKEN`, so the daemon cannot hand a token to the worker user's CLI.
- On 2026-11-05/06 claude-a's login expired. `claude auth status` still said "logged in", so `account check` passed. The orchestrator kept failing on that account instead of moving to claude-b, and was silent overnight.
- Infra's stage 50 pauses per account for a sign-in "as the email it names". A sign-in as the wrong account must be refused, with nothing saved.

## Decisions

- **D1. The wrapper reads the token file.** It is read on every call except `--version` and the helpers, after the account directory check. The file must be a regular file (no symlink), owned by the worker user, mode 0600, and hold one `sk-ant-…` line. Anything else refuses the call with exit 64 and a constant message. The wrapper never falls back to the stored login: a bad file is an error. No sudoers change.
- **D2. The probe "treats the file as logged in" through the wrapper.** On a server every probe goes through `claude-worker`, which exports the token, so `claude auth status` reports `loggedIn` (`oauth_token`). The daemon user cannot read the account directory anyway. On a laptop, `--long-lived` is refused (exit 2), because laptop runs never read the file.
- **D3. `--long-lived` makes two sign-ins.** First the normal `auth login`, which gives the email (`.claude.json` `oauthAccount.emailAddress`) and the fingerprint used for duplicate and drift detection. Then `claude setup-token`. Its token has inference scope only, so its own email cannot be read (`/api/oauth/profile` needs `user:profile`). The email check therefore covers the normal login. The operator is told to sign in as the same email again. This limitation is in the docs.
- **D4. The token is captured on a pseudo-terminal** (`capture_token`). `setup-token` is an Ink TUI that only prints the token, so Switchboard runs it on a pty 1000 columns wide (no wrap). The operator's keystrokes are relayed, and the screen is relayed with every `sk-ant-…` shown as `[token hidden]`. A partial token at a chunk end is held back until it is complete. The token goes to `claude-worker --sb-store-token` on stdin. That helper writes it 0600 through an O_EXCL temp file and a rename. The token never appears in argv, a log or the terminal. An empty line removes the file, and a plain server login does that, so the login just made is the one used.
- **D5. The email.** `AccountConfig.email` is optional and allowed on Claude accounts only (a Codex account with it is a config error). It is compared case-insensitively. When it differs, or cannot be read while one is configured, `auth logout` undoes the login. The monitor then records the truth (logged out, no fingerprint), and the command exits 1. With no `email` configured, the email is only named.
- **D6. The real request.** `AccountProber(live=True)`, used only by `account check` and `account login`, runs `claude -p "Reply with the single word OK." --output-format json --tools "" --strict-mcp-config --disable-slash-commands --no-session-persistence --model haiku`, with a 60 s limit, after `auth status` says logged in. It is read from the JSON result:
  - `is_error: false`, or a 429 or limit text: the login works.
  - 401/403, or the CLI's login texts: `auth` ("a real request was refused …"). The monitor then switches the account off as logged out and notifies once, as today.
  - Anything else: `error`.

  The detail never carries the CLI's output. The background tick and `account list` stay free. Codex keeps its `account/read` probe, because `codex-worker` refuses `exec` by design.
- **D7. The orchestrator.** `ClaudeBrain` sets `BrainReply.login_failed` when a turn's result is an error with 401/403 or the CLI's login text, and is not a usage limit. `_note_limit` then calls `_note_login`, which:
  - records health `auth` and switches the account off with reason `ORCH_LOGIN_REFUSED`. `capacity._off_reason` shows that reason in doctor and the dashboard, as it shows other reasons.
  - queues one notice, sent only when the account was usable before, that carries the `account login` fix.
  - sets `_limited`, so the existing failover loop runs the wake on the next ready account.

  The health monitor re-enables only a `LOGGED_OUT` switch-off, so a stale "logged in" status cannot bring the account back. `account login` does.

## Tests

`tests/test_server_logins.py`, 28 tests, written first and seen failing:
- `claude-worker` (a copy whose CLI is a fake): it exports the token and refuses a group- or world-readable file, a symlink, a non-token and two lines. Nothing is echoed. `--sb-store-token` writes 0600 with no temp left, an empty line removes the file, and bad input is refused. `--sb-email` prints only the email.
- The live probe: one minimal prompt in the account directory with no tools, and the tick probe sends none. The reply table (401 and "Not logged in" give auth, 429 gives ok, garbage and timeout give error).
- `account check` catches a dead login that `auth status` calls fine.
- Login names the email. A wrong email is refused, logged out and not recorded. `email` is for Claude accounts only.
- `--long-lived`:
  - it is in `--help`, and refused off a server.
  - the full server flow with a fake `worker-cli` stores the token, which is never in argv or output, and proves it with a real request.
  - a plain login removes an old token.
  - `capture_token` masks a token split across writes.
- The brain reads a login error. The orchestrator switches off claude-a, notifies once with the fix and runs the wake on claude-b.

The existing fakes in `test_account_cli`, `test_account_live` and `e2e/test_m3c_flow` answer `-p` now. The m3c artifact gained the "signed in" line.
