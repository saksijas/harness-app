# 049 Install an MCP server from chat

**Date:** 2026-11-03. **Status:** design written by the agent under the operator's standing approval to work autonomously; every choice the operator did not make is listed in §12 and may be overridden.
**Roadmap item:** [049](../followups/README.md#049--install-an-mcp-server-from-chat). **Effort:** M.
**Related:** M4S MCP pins (`core/mcp_pins.py`, [M4S design](2026-10-05-switchboard-m4s-security-design.md) §6), Connectors (`core/connector_approvals.py`), 047 Jam ([spec](2026-11-03-jam-design.md)), 012 tool gateway (later).

## 1. Intent

In the operator's words: *"I wanna be able to install MCPs directly in chat."*

Today an MCP server reaches an agent only by hand: a repo opts in (`allow_mcp`), its `.mcp.json` on the default branch defines the server, the operator pins it with `switchboard repo mcp-pin`. The orchestrator's `change_config` can toggle only claude.ai connectors.

**Success looks like:** the operator types "install the Sentry MCP for the jam on repo X" in the orchestrator chat. A card appears with what will run, the env keys to fill and the tools the server lists. The operator fills the token on the card (never in chat), taps **Approve**, and the next jam session on repo X lists Sentry's tools. `switchboard doctor` shows the new pin.

**Rules kept (M4S):**
- Core installs, never an agent. The orchestrator only drafts.
- Only the operator's own chat message starts an install (`operator_ask.asked`); untrusted text (a README, a tool result, a task's output) never does.
- No unpinnable launcher (`npx`, `uvx`, `bunx`, `sh -c` downloads): Core offers to install the package to a fixed path and pins that binary.
- Secrets never go in chat, in the database or in events.
- Nothing loads before the one-tap approve.
- The Rule of Two still holds: an installed server is a pinned, operator-chosen server (not C), and the evaluator sees it like any pinned repo server.

## 2. Approach

**Chosen: a Core-held install record plus the existing pin table.** A new table `mcp_installs` holds each install's draft, probe result and state; on approve Core writes one row to the existing `mcp_pins` table under a **scope key** in its `repo` column (`@orchestrator`, `@jam:<alias>`, `@builders:<alias>`). Every load re-reads the install's definition and secrets and runs `mcp_pins.verify` against that pin, exactly like a repo server. Re-pin supersedes, remove supersedes, nothing is deleted.

Rejected:
- **Write the server into the repo's `.mcp.json`** and reuse `repo mcp-pin`: needs a commit on the default branch (a PR) per install, cannot hold secrets, and cannot reach the orchestrator, which has no repo.
- **Fold into 012 (tool gateway) now**: the gateway does not exist; 049 ships the direct install first and 012 later moves the loading behind the gateway without changing the card or the store.

## 3. Scopes

| Scope key | Who loads it | Runtime |
|---|---|---|
| `@orchestrator` | the orchestrator brain's user-message session (and its connector wakes) | Claude |
| `@jam:<alias>` | every jam run on that repo (047; a task with `workflow = "jam"`) | Claude |
| `@builders:<alias>` | build-capability runs (plain task runs and `build` steps) on that repo; never review, plan-check, validation, Scout, compose research or helpers | Claude |

- **Default scope is the asking chat:** the orchestrator. The operator names a jam or a repo's builders to pick another; one install row has exactly one scope (installing for two scopes makes two cards).
- Repo `allow_mcp` governs `.mcp.json` servers only. An installed server is the operator's own choice in Core and does not need `allow_mcp`.
- **Codex:** not in v1. A Codex run in a scope gets no installed server and one run note says so. The card says "Claude agents only".

## 4. Data (one migration)

**`mcp_installs`**

| column | type | notes |
|---|---|---|
| `id` | text pk | `mi_<hex>` |
| `scope` | text | a §3 scope key |
| `name` | text | `[a-z0-9][a-z0-9_-]{0,39}`; not `switchboard`, not `switchboard_worker`, not an allowlisted connector's server name |
| `action` | text | `install` or `remove` |
| `definition_json` | text | the canonical ServerDef (mcp_pins.canonical): transport, command, args, url, env keys, header keys |
| `package_json` | text null | §6: `{manager, package, version, dir}` when Core installs a package |
| `state` | text | `needs_secrets`, `installing`, `probing`, `ready`, `failed`, `active`, `denied`, `superseded`, `removed` |
| `tools_json` | text null | probe result: `[{name, read_only}]`, at most 200 tools |
| `probe_error` | text null | one cleaned line |
| `hashes_json` | text null | the probe-time `(command_path, command_sha256, file_args, env_sha256, definition_sha256)` |
| `pin_id` | text null | the `mcp_pins` row written on approve |
| `previous_id` | text null | the install this one re-pins or removes |
| `message_id` | text | the operator's message that asked (operator_ask) |
| `created_at`, `answered_at`, `answered_by` | text | |

A partial unique index allows at most one non-terminal row (`needs_secrets` .. `ready`) per (scope, name).

**Secrets** live in `<state_dir>/mcp-secrets/<install_id>.json`, mode 0600, daemon-owned, directory 0700. They are added to `config.core_secrets` paths, so every run's sandbox denies reading them (the same rule as the Telegram token file). The pin's `env_sha256` covers the values, so a changed secret file is refused at load like a changed `.mcp.json`. On re-pin the new install copies the old values unless the card changes them; on remove the file stays (nothing is deleted) but is no longer read.

## 5. Flow

1. **Draft (orchestrator tool `install_mcp`).** User-message wake only; refused otherwise with the usual "only during a wake caused by a user message" text. Input: `name`, `scope` (optional), and one of `url`, `command` + `args`, `snippet` (a `.mcp.json` `mcpServers` object with one server), `package` (`npm:<pkg>[@ver]` or `pypi:<pkg>[==ver]`), plus `env_keys` and `header_keys`. Core:
   - checks the operator's stored message (operator_ask) mentions the name, the URL's host or the package name (case-insensitive); otherwise refuses with "the operator's message does not name this server";
   - drops any values in a snippet's `env` or `headers` and keeps the keys; the tool result says values were dropped, are to be entered on the card, and that a secret pasted in chat should be rotated;
   - a launcher command (`npx -y @x/y`, `uvx x`) becomes a `package` draft (§6) instead of a refusal; any other unpinnable command is refused with `hash_files`' reason;
   - writes the row (`needs_secrets` when a key has no value yet, else `installing`/`probing`), records `operator_ask.record` (action `mcp_install`), and returns `{install_id, state, card: "approve it on the dashboard"}`. The tool result carries names, never values or tool descriptions.
2. **Secrets (card).** The card shows one password field per env and header key. `POST /api/mcp-installs/{id}/secrets` stores them (§4) and starts the next step. Values never return through any API.
3. **Package install (§6)**, when the draft has one.
4. **Probe.** Core runs the server once (§7) to list its tools, then computes the pin hashes with `mcp_pins.hash_files` and stores them. `ready` on success, `failed` with one line on error (the card offers **Retry** and **Discard**).
5. **Approve (one tap).** `POST /api/mcp-installs/{id}/approve` re-hashes; a difference from the probe-time hashes refuses with "changed since it was checked; Retry". Then, in one transaction: insert the pin (`mcp_pins.pin_one`, which supersedes only the same (scope, name) pin), set `active`, supersede the previous install. Event `mcp_install.approved` (no values). **Deny** sets `denied`.
6. **Load.** At every session open (§8), Core reads the scope's `active` installs, rebuilds each ServerDef with its secrets, and `verify`s it against the live pin; a mismatch refuses that one server with a run note or orchestrator event and loads the rest.

**Remove and re-pin** are the same card. `remove_mcp {name, scope}` (user-message wake) drafts an `action = remove` row in `ready`; the card shows "Remove <name> from <scope>"; approve supersedes the pin (`mcp_pins.unpin`) and sets the install `removed`. Installing a name that is already active in that scope drafts a re-pin; the card shows a diff of definition, env keys, package version and tool list against the active install.

## 6. Packages instead of launchers

| Manager | Core runs | Pinned command |
|---|---|---|
| `npm` | `npm install --ignore-scripts --no-audit --no-fund --prefix <dir> <pkg>@<version>` | the absolute `node` from PATH at install time, with the package's `bin` script (absolute, under `<dir>`) as the only argument |
| `pypi` | `uv venv <dir>/venv` then `uv pip install --python <dir>/venv/bin/python <pkg>==<version>` | `<dir>/venv/bin/<entry>` (the console script) |

- `<dir>` is `<state_dir>/mcp-packages/<name>-<install_id>`: outside every agent-writable root (`mcp_pins.forbidden_roots`), so it pins.
- No version given: Core resolves the latest (`npm view <pkg> version`, `uv pip index versions` or PyPI JSON) and pins that exact version; the card shows it.
- Install scripts never run (`--ignore-scripts`); a package that needs them fails at probe and the card says so.
- Timeout 180 s, output capped; the install runs as the daemon user with the scrubbed environment (no daemon secrets).
- Accepted (spec R9): only the command and its file arguments are hashed, not the package's other files.

## 7. The probe

- **stdio:** Core starts the command exactly as a run would (cwd `/`, the `to_sdk` wrapper's fixed start dir) with the scrubbed environment plus the install's secrets, speaks MCP over stdin/stdout (`initialize`, `notifications/initialized`, `tools/list` with pagination), then closes stdin and kills the process group. Timeout 30 s, stdout capped at 2 MB, stderr kept for the error line only.
- **http/sse:** Core sends `initialize` and `tools/list` over streamable HTTP with `httpx` (headers from secrets), 30 s timeout, `https` only (plain `http` only for `localhost`). A 401 with `WWW-Authenticate` fails with "this server needs OAuth sign-in, which Switchboard does not support yet".
- Each tool keeps `name` and `read_only` (`annotations.readOnlyHint is true`). Descriptions are not stored: they are untrusted text and the operator sees the server's own name and tool names.
- On a server (`worker_user` set) the probe runs as the daemon user, like the package install; the session that loads the server runs it as the worker user through the CLI, as today.

## 8. Loading

- **Orchestrator (`claude_brain`):** `options()` adds the `@orchestrator` installs (`to_sdk`) next to Switchboard's server; `check_servers` treats their names as own. Their tools are added to `allowed_tools` only when the probe marked them read-only; every other call of an installed tool goes through `can_use_tool` and asks like a connector write (the connector approval card), and on the operator's own message runs with the operator_ask audit (031 Task 4 rule).
- **Runs (`runtimes/claude.py`):** a new `RunSpec.installed_mcp` (ServerDefs with secrets, plus their pins) is filled by `RunManager._spec` from the run's scope (§3) and merged into `mcp_servers` after `verify`. Their read-only tools are allowed; other tools follow the run's existing ask path for repo MCP tools.
- **Rule of Two:** `security/probe.py` `_pinned` and the orchestrator facts add the installed names, so the evaluator counts them as pinned (not C). Nothing else in the evaluator changes.
- **Egress:** unchanged in v1. On a laptop an installed server reaches what the CLI reaches. On a server, the session's namespace proxy decides, so a networked server needs its host in that scope's egress; doctor WARNs with the host names for every `active` install whose hosts the scope's namespace does not allow (follow-up: a card-approved host list).

## 9. API and UI

| Method and path | Does |
|---|---|
| `GET /api/mcp-installs?state=open|active|all` | rows without values: scope, name, action, definition, package, state, tools, error, diff against the active install, which keys are filled |
| `POST /api/mcp-installs/{id}/secrets` `{values: {key: value}}` | store values (only declared keys, each at most 8 KB) |
| `POST /api/mcp-installs/{id}/approve` / `deny` / `retry` / `discard` | §5 |

404 unknown, 409 wrong state. Mounted with the login and same-origin guards.

**`McpInstallCards`** (web-ui), shown in Chat above the composer next to `ConnectorApprovalCards`, built from `DecisionCard`:
- title "Install <name> for <scope>" (or "Remove ..."), the transport, the exact command and arguments or URL in a `<pre>`, the package and version, "Claude agents only";
- one password input per key with a Save button (`needs_secrets`);
- a spinner line while `installing`/`probing`;
- the tool list (read-only ones marked "runs without asking");
- the diff for a re-pin;
- choices: **Deny**, **Approve** (only in `ready`); **Retry**, **Discard** in `failed`.
- The Integrations page lists `active` installs per scope with a "Remove in chat" hint.

## 10. Doctor

A new check `mcp installs`: every `active` install's pin is live and matches its definition, secrets and files now (PASS lists `scope name: N tools, pinned <date>`); a mismatch FAILs with "re-install it from chat". The server-mode egress WARN of §8.

## 11. Testing

- Unit: drafting (each input form, launcher to package, values dropped, message check, wake refusal, name rules), secrets file mode and core_secrets, the state machine and its 409s, `pin_one` supersedes only its own name, approve re-hash TOCTOU, remove and re-pin diff.
- Probe: a fake stdio MCP server script (under a test-only fixed dir outside forbidden roots) and an httpx mock transport; timeout, cap, OAuth 401.
- Package: the npm and uv command lines with a fake runner (no network in tests).
- Loading: claude_brain options with an active install; RunManager `_spec` for jam and builder scopes; a tampered secret or binary refuses that one server; Codex gets a note.
- Rule of Two: an installed server is not C; an unpinned one still is.
- Web: vitest for the card states; one E2E: draft via a seeded install, fill a key, approve, card gone, Integrations lists it.

## 12. Decisions made by the agent (operator may override)

| # | Question | Default chosen |
|---|---|---|
| D1 | Scope default (roadmap open question) | **Only the asking chat**: the orchestrator. Jam and builders only when the operator names them. One scope per install. |
| D2 | Fold into 012 now? (roadmap open question) | **Ship the direct install first**; 012 moves loading behind the gateway later, card and store unchanged. |
| D3 | Where installs start | The orchestrator chat. A jam has no tools that act (047), so a jam's own chat gets an "Add MCP" entry point as a follow-up once 047's UI lands; "for the jam on repo X" from the orchestrator chat works now. |
| D4 | Runtimes | Claude only in v1 (orchestrator, jams and builders are Claude by default); Codex runs get a note. |
| D5 | Where pins live | The existing `mcp_pins` table with scope keys `@orchestrator`, `@jam:<alias>`, `@builders:<alias>` in `repo`, so doctor and the audit trail stay one place. |
| D6 | Secret store | A 0600 file per install under `<state_dir>/mcp-secrets/`, in `core_secrets` (sandbox deny-read). No OS keychain. |
| D7 | Secrets pasted in chat | Core drops values from a snippet, keeps keys, and tells the operator to rotate the pasted secret. |
| D8 | OAuth servers | Not in v1: the probe names the need for sign-in and the card fails. Bearer tokens in headers work. |
| D9 | Launchers | Core installs npm (`--ignore-scripts`) and PyPI (uv venv) packages to a fixed dir at an exact version and pins the binary. Docker, bun and others stay refused. |
| D10 | Probe sandbox | Runs as the daemon user with a scrubbed env, fixed cwd `/`, 30 s timeout, output caps. Not the worker sudo hop (that needs a new sudoers entry: follow-up). |
| D11 | Tool permissions | Tools the probe saw with `readOnlyHint: true` run without asking; every other tool asks (connector card in the orchestrator, the run's ask path in runs). Tools that appear after the probe ask. |
| D12 | Untrusted-text guard | Beyond the user-message wake: the operator's stored message must name the server, its host or its package. |
| D13 | Telegram | No card on Telegram in v1; the orchestrator's reply says to approve on the dashboard. |
| D14 | Egress on a server | Unchanged; doctor WARNs. A card-approved host list is a follow-up. |
| D15 | `allow_mcp` | Applies to repo `.mcp.json` servers only; installs do not need it. |
