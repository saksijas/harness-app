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

## Fix round 1 (review)

- **R1. The token cannot be tied to the checked email.** A `setup-token` token has inference scope only. With the token, `claude auth status --json` shows no `email`, `orgId` or account id. The real request's JSON result (checked against CLI 2.1.323) has no account or organization id either. So there is nothing to compare, and a token made for another account can't be detected. Instead, `--long-lived` prints a warning block before `setup-token`: "sign in as <email> again, same browser profile".
- **R2. One incident never switches off every account.**
  - `login_refused(status, text)` (core/account_health.py) is shared by the orchestrator and the live probe. It treats as a login failure a 401, a 403 whose body is an authentication error, or, with no status, the CLI's login text. Any other 403 or 5xx is not a login failure.
  - When a second, different account is refused in the same wake, that is an API incident:
    - the account switched off earlier in the wake is put back as it was, and the orchestrator goes back to its first account.
    - its notice is dropped, and the account switch line is not sent while a login error is handled in that wake.
    - the wake stops.
    - `API_REFUSING` is sent once (event `orchestrator.api_refusing`) until a wake succeeds.
- **R3. `ORCH_LOGIN_REFUSED` clears only on proof.** The reason now lives in `core/account_state.py`. `ProbeResult.live` marks an `ok` proven by a real request. The health monitor re-enables an `ORCH_LOGIN_REFUSED` switch-off only for such a result, never for the cheap tick probe.
- **R4. The wrapper never blocks a re-login.** `auth login`, `auth logout` and `setup-token` run without checking or exporting `.oauth-token`. A refusal now prints the exact removal command (`sudo -u <worker> rm -f -- <validated dir>/.oauth-token`). This is the one refusal that names a path: the account dir the daemon itself passed.
- **R5. Exposure.** The exported token is inherited by every tool subprocess an agent starts. The pinned CLI has `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1`, which would strip it. But that setting also forces the permission mode to `default` and starts its own subprocess sandbox, which would change how every Switchboard run is gated. So the wrapper does not set it. This is documented in deploy/README and left for the operator to decide.
- **R6. Colour codes.** CSI and OSC sequences are removed before `TOKEN_SHAPE` is matched; they are still relayed, and the token's characters become one `[token hidden]`. A partial escape sequence at a chunk end is held back like a partial token.
- **R7. The wrong-email message.** It is written after the state is re-checked: logged out now, or still working through the earlier `.oauth-token`, which is left alone.
- **R8. The temp file.** `--sb-store-token` removes its temp file on any failure, including a failed write or fsync.
- **Tests** (10 added; 38 in the file):
  - a bad token file doesn't block `auth login`, `auth logout` or `setup-token`, and the end-to-end re-login works.
  - the temp file is gone after a write that fails (`ulimit -f 0`).
  - 403 with a permission error, and 500: not login errors.
  - every account refused: bounded, nothing switched off, one notice over two wakes.
  - a second wake: no repeated notice.
  - recovery: the tick doesn't clear the switch-off, `account check` does.
  - both wrong-email messages.
  - the warning comes before `setup-token`.
  - ANSI codes inside the token in both fakes.
