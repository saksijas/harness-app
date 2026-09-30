# Codex lead seats: design

Status: draft for operator review, 2026-09-29. Builds on PR #623
(provider-tagged accounts).

## Goal

Run any managed seat -- implementer, harness lead, reviewer/merger -- on a
Codex account from `config/profiles.yaml`, so every account mix works:
1 Claude + 1 Codex, 2 Codex, 1 Codex + 2 Claude, 2 Claude. When a Codex
account exists, the reviewer/merger lane defaults to it.

PR #623 already seats a lane only on accounts of its runtime's provider
and proves Codex account health and rate-limit capacity. What is missing
is the seat itself: every step of launching, proving, feeding and
restarting a managed seat is Claude-specific today.

## What we verified on codex-cli 0.151.0

Each item was checked with a live run, not taken from documentation.

| Question | Result |
|---|---|
| Per-seat config without touching `~/.codex` | `codex -p <name>` layers `$CODEX_HOME/<name>.config.toml`; `developer_instructions`, `[mcp_servers.*]` and `[[hooks.*]]` there all took effect. Works for `codex` and `codex resume`. |
| Role prompt delivery | `developer_instructions` appends to Codex's own prompt (the analogue of `--append-system-prompt-file`). `model_instructions_file` replaces the base prompt and is not used. |
| Session id | Codex mints it; no way to preassign one. The `SessionStart` hook payload carries `session_id`, `transcript_path`, `cwd`, `source` (`startup`/`resume`). |
| Turn intake | `Stop` hook payload has the same keys Claude's does (`session_id`, `transcript_path`, `cwd`, `hook_event_name`, `stop_hook_active`) plus `last_assistant_message`, `turn_id`. Printing `{"decision":"block","reason":...}` makes the model continue with that reason -- the existing Stop-hook offer works unchanged. |
| Resume | `codex resume <session_id>` reattaches with full context; `SessionStart` fires again with `source: resume`. |
| Process identity | An MCP server's direct parent is the native `codex` binary. That process's environment (readable with psutil) carries `CODEX_HOME` and any variable the pane set, e.g. `HARNESS_SEAT_SESSION`. MCP servers do not inherit the pane environment; they get only their configured `env`. |
| Channel push | Codex does not implement Claude's `notifications/claude/channel`. `codex queue --thread <id> --message <text>` queues a message into a running session. |
| Hook matchers | Codex tool names differ from Claude's; `codex_ponytail_guard` already registers PreToolUse with no matcher and filters inside the script. |

## Design

### 1. Session identity: harness id plus native id

Everything in the harness keys on a UUID the harness picks before launch
(channel config filename, `HARNESS_CONTROL_SESSION`, worker bindings,
seat packets). That stays. For a Codex seat:

- The harness still picks the seat UUID and exports it in the pane as
  `HARNESS_SEAT_SESSION=<uuid>`.
- The seat's `SessionStart` hook runs a new `seat-session-start` command
  that records `(seat session, native session id, transcript path)` in a
  new `seat_native_sessions` table (one migration). A `resume` start
  must name the same native id; a mismatch is journaled and refused.
- Resume and restart use `codex resume <native id>`, looked up from that
  row. A seat whose native id was never recorded is relaunched fresh,
  exactly as a Claude seat with no transcript is today.

### 2. Launch: one per-seat profile file, a short command

`CmuxLeadSeater` gains a Codex branch that writes
`$CODEX_HOME/harness-<seat-uuid>.config.toml` (mode 0600, rewritten on
every launch) holding:

- `developer_instructions` = the materialized package `instructions.md`;
- `model` from the template;
- `[mcp_servers.harness-control]` = the same sidecar command and
  `control_env(...)` the Claude `.mcp.json` carries, plus the configured
  standard MCP servers;
- `[[hooks.SessionStart]]`, `[[hooks.Stop]]`, `[[hooks.PreToolUse]]` =
  the same managed hook commands `hook_install.managed_hook_commands`
  builds (`stop-callback`, `review-gate`, `checkout-guard`), plus
  `seat-session-start`.

The pane command is then one of exactly two shapes, validated by a strict
grammar like `_CLASSIC_COMMAND`:

```
codex -p harness-<uuid> --dangerously-bypass-approvals-and-sandbox
codex -p harness-<uuid> --dangerously-bypass-approvals-and-sandbox resume <native-id>
```

with env `CODEX_HOME=<slot dir>` and `HARNESS_SEAT_SESSION=<uuid>`.
Nothing is written to the account's `config.toml` or `hooks.json`.
`--dangerously-bypass-hook-trust` is not needed for profile-layer hooks
in interactive mode; if it is, it joins the grammar.

### 3. Identity proof

The per-seat profile name carries the harness seat UUID, so a Codex
seat names its session in argv just as `claude --session-id <uuid>`
does: `codex -p harness-<seat uuid> ...`. The existing argv-boundary
recognizer (`process_identity._selected_sessions`, and its TypeScript
twin `seat-identity.ts:hostSessionFromCommand`) gains that one case --
an executable named exactly `codex` plus `-p`/`--profile harness-<uuid>`
-- so hub registration, the sidecar self-check, `live_claude_root` and
`scan_claude_roots` recognize a Codex seat without reading process
environments. A resumed seat's trailing native id is never read as the
session.

`seat_capacity.prove_seat_root` accepts a root whose argv[0] is an
absolute path resolving to the trusted native `codex` binary, and then
checks `CODEX_HOME` where a Claude root is checked on
`CLAUDE_CONFIG_DIR`; every other axis (durable launch row, seat pid,
cwd, no route-changing keys) is unchanged. The dead-lead `ps` sweep and
`cmux_surfaces.live_claude_argv` move with the seater in slice 4.

### 4. Feeding packets

The durable path (`seat_packets`, Stop-hook offer, `packet-fetch`/ack)
is already runtime-neutral and is used as-is. Where a Claude seat gets a
channel push, a Codex seat gets `codex queue --thread <native id>
--message "HARNESS_PACKET_READY <id>"`; the typed-envelope fallback
(`deliver_intake_envelope`) stays the backstop. The dev-channel trust
dialog does not apply to Codex and is skipped.

### 5. Evidence and capacity

- Capacity: one path only. The usage census (INFRA-602) records every
  account's capacity, Codex slots included, through
  `codex_accounts.CodexProfileProbe.read` and `record_codex_capacity`
  (PR #623 review). The response watchdog does not parse a Codex pane
  for limit banners; it reacts to a `codex`-dimension cap the census
  recorded, with the same rotation a Claude cap triggers.
- Transcripts: readers that parse Claude JSONL (`child_evidence`,
  `lead_children`, token census) skip Codex rollouts for now. Child
  (subagent) tracking for a Codex lead is prompt-enforced only in this
  phase: Codex's multi-agent tool has no `SubagentStart`/`SubagentStop`
  hooks. Called out as a known gap, not silently degraded.

### 6. Registry and defaults

- `runtime_adapters`: codex gains `subagents` (multi-agent),
  `roles_enabled` / `materializable_roles` += implementer, harness,
  merger, and a `codex_profile` prompt-delivery mode.
- The literal `runtime == "claude-code"` sites in `seat_packages`,
  `role_reconcile`, `packet_admission`, `merge_flow`, `cli` dispatch on
  the adapter instead.
- New example templates `codex-implementer`, `codex-harness-lead`,
  `codex-merger` in `config/roles.topology.example.yaml`.
- Reviewer choice: unchanged. Each project's merger is the template its
  `config/roles.yaml` assignment names; running a project's Reviewer on
  Codex means assigning it `codex-merger`. No implicit default and no
  per-account role -- one account chooser (the grant), runtime per role
  in the topology.

## Coordination

- Account choice: the pool only narrows by provider; the account grant
  (INFRA-587, INFRA-608) chooses the account. Nothing here adds a second
  chooser, and `profile_constraint` is never applied (PR #623 review).
- INFRA-579 (per-role runtime topology) owns wiring roles to runtimes;
  slice 5 only registers what the codex adapter can serve and consumes
  whatever topology INFRA-579 lands.
- INFRA-603 (the full rename) touches the same modules; land slices in
  small PRs to keep rebases cheap.

## Slices

Each lands as its own PR, tested, with no production behavior change
until slice 5 enables the roles.

1. **Codex seat launch spec** -- per-seat profile file writer, command
   composer and grammar validator, pane env. Pure and unit-tested.
2. **Native session binding** -- migration, `seat-session-start` hook
   command, resume-command lookup.
3. **Identity proof** -- Python checks plus the sidecar.
4. **Seater and restart dispatch** -- `CmuxLeadSeater` Codex branch,
   `lead_restart`, stored-resume grammar, `codex queue` push.
5. **Enable** -- registry flip, runtime-literal sites, watchdog
   capacity, transcript readers tolerate Codex, example templates.
   Before enabling: verify the `tool_name`/`tool_input` Codex sends to
   PreToolUse for its shell tool, and make `review-gate` and
   `checkout-guard` recognize it -- an unrecognized payload must never
   pass a guarded `git commit`/`git push` by default.
6. **Reviewer on Codex** -- no code: assign a project's merger to
   `codex-merger` in `config/roles.yaml`.

## Open questions for the operator

1. Codex model per role: `gpt-5.6-sol` (today's merger pin) for all
   three, or a lighter model for implementer/harness leads?
2. Is prompt-enforced child limiting acceptable for Codex leads in this
   phase, or must child tracking land before Codex implementers are
   enabled?
3. `--dangerously-bypass-approvals-and-sandbox` mirrors
   `--dangerously-skip-permissions` on Claude seats. Keep, or run Codex
   seats under its `workspace-write` sandbox instead?

## Verified in the interactive TUI

Each of these was a real blocker found by driving the interactive TUI in
a pty, not visible with `codex exec`:

- Hooks run only once trusted ("2 hooks need review before they can
  run"). The seat command carries `--dangerously-bypass-hook-trust`;
  every hook in the profile is Harness-written.
- First start in a directory stops at "Do you trust the contents of this
  directory?". The seat profile trusts the seat's checkout
  (`[projects."<real path>"] trust_level = "trusted"`).
- The session is created lazily, on the first turn: an idle fresh seat
  has no session and no SessionStart. A fresh start passes a kickoff
  prompt (`next --session=<seat>`) so it records its native id.
- `codex queue --thread <native id> --message ...` wakes an idle seat:
  it runs the message as a turn. The channel hub runs it after pushing
  an event to a Codex seat (`CodexQueueNudge`).
- PreToolUse reports the shell tool as `tool_name: "Bash"` with
  `tool_input.command` (the shape review-gate/checkout-guard read);
  SubagentStart/SubagentStop carry `agent_id`/`agent_transcript_path`;
  every hook payload's `session_id` is the NATIVE id, rewritten to the
  seat session before any Harness hook reads it.
- A spawn's PreToolUse (`collaborationspawn_agent`) carries an
  encrypted message, so the Claude `subagent-gate` packet reservation
  cannot apply at spawn time; children are still counted and settled by
  child-start/child-stop.
