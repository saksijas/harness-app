# INFRA-511 candidate notes: standard MCP connectors (Notion first)

## Outcome

`config/mcp.yaml` (optional and local, gitignored like
`projects.yaml`/`accounts.yaml`; example at `config/mcp.example.yaml`)
declares a `standard_mcp_servers` list. `ChannelLauncher.generate`
merges every entry into each generated `channels/<session>.mcp.json`
beside `harness-control`, so every harness-launched Claude session
(Coordinator, Builders, Reviewers, and the helpers they run, which
inherit the session's MCP servers) gets them with no per-seat setup and
no `/mcp` browser sign-in. The first entry is the stdio Notion MCP
server (`@notionhq/notion-mcp-server@2.5.2`, pinned) authenticated by one Notion
internal-integration token held in the macOS Keychain.

## Secret delivery (the token is never on disk, argv, or in a log)

The config names the credential by Keychain reference only:

```yaml
keychain_env:
  NOTION_TOKEN: {service: harness-mcp-notion, account: integration-token}
```

`StandardMcpServer` has no `env` field (`extra="forbid"`), so a value
cannot be written inline. For such a server the generated entry is

```
command: <state-dir>/bin/hermes-orchestrator      (the stable launcher hooks use)
args:    mcp-keychain-exec --server notion
         --secret-env NOTION_TOKEN=harness-mcp-notion:integration-token
         -- /opt/homebrew/bin/npx -y @notionhq/notion-mcp-server@2.5.2
```

Two guard rails apply both when `config/mcp.yaml` is loaded and again
inside `mcp-keychain-exec` (`standard_mcp.secret_ref_problem`):

- The Keychain service must start with `harness-mcp-`, so the wrapper
  can't be pointed at an unrelated item (the cmux socket password, a
  Claude login) and hand it to a server.
- A secret may not be delivered as `PATH`, `NODE_OPTIONS`, `LD_*`,
  `DYLD_*` or `PYTHON*`, because any of those would change what the
  exec'd server loads or runs.

When Claude Code starts that server, `mcp-keychain-exec`
(`standard_mcp.keychain_exec`) reads the item through the existing
`keychain.Keychain.read_classified` (INFRA-434 S1 helper:
`security find-generic-password -w`, value returned on the stdout
pipe, never on an argv, errors carry fixed value-free messages), puts it
into a copy of its environment, and `execvpe`s the real server. So the
token exists only in the Keychain and in that one server process's
environment. It never appears in:

- `channels/<session>.mcp.json` (Keychain references only),
- any launch record, `managed_launches` command, or trust anchor (those
  hold the config PATH, not its content),
- any role package snapshot (packages don't include the MCP config),
- any event payload or log line (the launcher reads no secret; the
  wrapper's only output is a fixed refusal line naming the server,
  variable, and service/account),
- any exception text (exec failure reports `argv[0]` and the error
  class name only, never `str(error)`),
- any process argv (`security` gets service/account; the server gets its
  configured argv).

Residual exposure: a process's environment can be read by the same uid
(for example `ps eww`) and by root. That's the same trust boundary as the
Claude process that talks to the server, and the same way the Notion
server documents taking its token. Delivering it at seat launch instead
would have put it in the env of the whole Claude process tree, which is a
bigger surface, and would have meant reading the Keychain inside the
launch path.

The wrapper runs through the stable launcher
(`hook_install.stable_launcher_path`), not a runtime-specific Python, so
a config written before a runtime activation still starts the server
after it. The launcher script exports a full PATH (the seats' stripped
PATH is not a problem for `npx`).

## Missing Keychain item

The launch path reads no Keychain item, so a missing or unreadable item
can't fail a seat launch or touch `harness-control`. When Claude Code
starts the Notion server, the wrapper writes one stderr line and exits 78
(`EX_CONFIG`) without starting the server:

```
harness mcp notion: keychain item service=harness-mcp-notion account=integration-token for NOTION_TOKEN is missing; server not started
```

Claude Code shows only `notion` as failed. Its MCP log records that
line, which contains no value.

## Review contract (docs/review-contract.md)

- **Entry point.** `ChannelLauncher.generate`, composed with
  `settings.standard_mcp_servers` at all three production construction
  sites: `runtime.build_channel_collaborators` (daemon and
  `rotate-lead`), `cli.py` `restore-channel`/`rehome-lead`, and the
  `cli.py` channel-launch collaborator. At server start, the
  `mcp-keychain-exec` CLI subcommand (dispatched before any settings
  load or database open).
- **State change.** Only the mode-0600 config file's content gains
  entries. No rows, events, or intents change. The capability issue and
  file write are unchanged.
- **Identity.** The control-channel verifiers (`config_matches`,
  `read_managed_channel_identity`, restore's INFRA-394 pair check) find
  the control server via `channel_names.sole_control_server`. This now
  takes the one key with an accepted control spelling and ignores the
  others. It still refuses no control key or both spellings.
  `StandardMcpServer` refuses either control spelling as a name, so a
  standard server can't shadow or duplicate it. The control entry is
  still proved field by field.
- **Replay / recovery.** Generation is idempotent for a given config.
  Adoption and restore of a surviving seat work whether its config was
  written before INFRA-511, after it, or under a different standard
  list, because the extras are ignored by the verifiers. Restore
  regenerates with the current list.
- **Refusal.** An invalid `config/mcp.yaml` doesn't stop the harness.
  `load_settings` records a value-free diagnostic on
  `Settings.standard_mcp_error` and uses an empty standard list, the same
  pattern as `topology_error`, so the daemon, hooks and restore keep
  working and seats launch with `harness-control` alone. The error is
  surfaced in three places: `roles status` (a text line, plus
  `standard_mcp_error` in `--json`), one stderr line when the daemon
  composes its channel launcher, and a refusal from config adoption for
  a merged config. The diagnostic names locations and reasons only. It
  never quotes the offending input or YAML line, so a token pasted into
  the file by mistake isn't echoed. A malformed or disallowed
  `--secret-env` refuses (exit 2) before any Keychain read. A missing
  item exits 78 as above.
- **Cases.** Normal success, replay (empty list gives byte-identical
  output; pre/post configs both verify), and the follow-on transitions
  (adoption and restore proofs through the extras) are tested. Stale
  input, interrupted external action, and competing mutation don't apply:
  no durable CAS or external effect is added.

## Launch identity, anchors, and package hashes: no forced relaunch

- INFRA-491 argv proof (`channel_trust._argv_matches_template`): the
  `--mcp-config` token is a template slot matched by path shape
  (`/…/<session>.mcp.json`). The argv doesn't change. The trust anchor
  measures the sidecar entry's sha256, not the config content.
- `managed_launches` commands and cmux resume commands carry the config
  path only, so they're unchanged.
- Role package snapshots and hashes don't include the MCP config, so
  they're unchanged.
- `config_file_hashes` (INFRA-276 effective-config read-back) hashes
  every file under `config/`. The new `mcp.example.yaml` (and a real
  `mcp.yaml`) show up there as ordinary config content. That's
  observation, not a relaunch trigger.
- Existing seats keep their current config until their next
  generate (launch, rotation, restore). Nothing forces a relaunch. A
  seat picks up Notion at its next ordinary rotation.

## Seat-store and profile checks: unchanged

- `seat_store` copies an allow-list of `.claude.json` keys; `mcpServers`
  isn't among them.
- `profiles._pinned_channel_keys` inspects only the two control-channel
  keys (and only when they pin a session). A `notion` entry is never
  looked at.

Neither module is modified.

## Operator one-time steps

1. Create the integration: https://www.notion.so/profile/integrations,
   then **New integration**, type **Internal**, the workspace, and
   read-content capabilities (add insert/update only if seats should
   write). Copy the Internal Integration Secret (`ntn_…`).
2. Share the pages: on each top-level page or database the seats should
   read, open **…**, then **Connections**, and add the integration.
   Children inherit access.
3. Store the token in the login Keychain. The trailing `-w` makes
   `security` prompt, so the token isn't on argv or in shell history:

   ```sh
   security add-generic-password -s harness-mcp-notion -a integration-token -w
   ```

4. Enable it: copy `config/mcp.example.yaml` to `config/mcp.yaml` under
   the configured `--repo-root`, which is the directory the daemon's
   launchd job and the installed hook commands pass as `--repo-root`.
   Don't put it in a `runtimes/<sha>` checkout, which changes on every
   activation. The file is local and gitignored, like
   `projects.yaml`/`accounts.yaml`. Edit the `npx` path if it isn't
   `/opt/homebrew/bin/npx`. Then restart the daemon so `load_settings`
   reads it, and check that `roles status` shows no `standard MCP config
   invalid` line.
5. Rotate a Builder. Its `channels/<session>.mcp.json` now lists
   `notion`, and it can read a shared page with no `/mcp` sign-in (the
   issue's live acceptance check).
6. After step 5 passes, remove the interim hosted-OAuth `notion` entry
   from each seat directory (`CLAUDE_CONFIG_DIR=~/.claude-max-X claude
   mcp remove notion -s user`, or the name it was added under), so two
   Notion servers aren't loaded under one name.

An item created by `security` itself normally lets `security` read it
without a prompt. If macOS does show an access prompt, choose **Always
Allow**. Otherwise it comes back on every server start.

## Caveats

- The Notion server is fetched by `npx -y` on first start (network plus
  npm cache). The example pins `@2.5.2`, the current release on
  2026-09-23. Bump it deliberately.
- `mcp-keychain-exec` runs via the stable launcher's `uv run`, which
  adds interpreter start-up to the Notion server's start (hook-like
  cost, once per session).
- The Notion server itself sees the token, by design. What it logs is
  outside Harness's control.
- The live acceptance check (a freshly rotated Builder reads a Notion
  page) needs the operator steps above and wasn't run here: no real
  seats or Keychain were touched.
