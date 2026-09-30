# Photon command gateway

Canonical terms: Photon (this gateway) is the canonical restricted operator
notification/command Connector. "Hermes Agent" below names a separate host
application (the plugin host at `~/.hermes/hermes-agent/`) that this
gateway's sidecar happens to ship inside of. That Hermes Agent session IS the
canonical Coordinator runtime binding (see the deployment bindings table in
`README.md` and `orchestrator_workspace.py`'s two-pane ownership topology);
the "Harness" orchestrator daemon elsewhere in these docs is Core, a separate
process -- the single lock-holding supervisor that is never itself a pane and
is never the Coordinator. Every CLI command, config key, and event type below
keeps its current name verbatim. See
`docs/superpowers/specs/2026-09-08-harness-canonical-contract.md` Section 2
(Connectors).

Photon is a thin messaging caller into the same policy and confirmation
path the operations console uses. It adds no parallel authorization stack
and no new intent: a Photon message is parsed from a closed ASCII grammar
into exactly the `RemoteCommand` the console and API surfaces build, then
prepared and confirmed through the existing `ConfirmationService` — the
same confirmation phrase, 120-second expiry, idempotency, executor path,
and audit trail apply unchanged.

## What Photon is on this host

Photon is [photon.codes](https://photon.codes/), the managed iMessage
service. The only interface to it on this host is the `spectrum-ts` Node
sidecar that ships inside Hermes Agent
(`~/.hermes/hermes-agent/plugins/platforms/photon/sidecar`). The sidecar
holds the authenticated gRPC stream to Photon and exposes a loopback-only
HTTP channel guarded by a per-launch shared token: `GET /inbound` streams
one normalized event per line, `POST /send` delivers a reply into a
conversation, `POST /healthz` reports readiness. Photon, not the message,
supplies every event's `messageId`, the conversation (`space.type` is `dm`
or `group`; a DM also carries the counterpart `phone`), the authenticated
`sender.id` (an E.164 number), the content and the timestamp.

The gateway's production adapter (`remote/photon_sidecar.py`) launches its
**own** sidecar instance — the sidecar admits one inbound consumer at a
time, so it never attaches to one the Hermes Agent gateway is consuming —
under a token minted at start, on its own loopback port (default `8790`;
Hermes Agent's is `8789`), from a **dedicated Photon project** whose
credential lives only in this gateway's Keychain service. The launch
environment is built from scratch (nothing inherited) with
`PHOTON_TELEMETRY=false` pinned, the sidecar's inline-attachment cap set to
one byte, and stdin-watch on so a dead gateway can never orphan a live
Photon stream. Every envelope the policy sees is built from the sidecar's
metadata alone: sender from `sender.id`, one-to-one versus group from
`space.type`, message identity from `messageId`, telemetry from the
startup proof below. An event whose metadata is missing, malformed, or
self-inconsistent (a DM whose `phone` is not its `sender.id`, a sender that
is not E.164) is dropped without a reply. Nothing in a message body can
influence any of those facts; the body is only ever the command text the
grammar sees *after* authorization.

## Trust boundary

The Photon relay itself (the managed Photon service and the sidecar's
gRPC stream to it) is **not** end-to-end encrypted by this gateway — it is
a transport this process trusts, the same way an SSH session trusts its
network path. Nothing sensitive is designed to cross it:

- Every reply is screened against the same forbidden-value-term guard the
  console's status views use, and bounded to 300 characters. No path,
  token, credential, or free-text detail is ever composed into a reply.
- Only one operator phone number is ever authorized, and only in its own
  one-to-one conversation. Group threads, telemetry-enabled clients, and
  any sender other than the allow-listed operator are refused before the
  message is even parsed, with a single neutral "Not authorized." reply
  that never reveals the grammar.
- The operator's number itself is never held in memory beyond the HMAC
  digest computed from it at startup, and never appears in a log, an
  audit payload, or a reply.

Treat Photon as suitable for low-sensitivity operational actions only
(pause a project, retry an issue, check status) — not as a substitute for
the console when detail or confidentiality matters.

## Setup: the Keychain allowlist

The gateway reads two secrets from a Keychain service distinct from the
console's own credential service, `hermes-orchestrator-photon`:

- `operator-number` — the one phone number allowed to issue commands.
- `sender-signing` — a signing secret used only to HMAC that number; the
  number and this secret are read once, at startup, and the number itself
  is discarded immediately after the HMAC is computed.

Until a proper `photon-init` command exists (Planned; not yet
implemented), seed both with
`security add-generic-password`, for example:

```sh
security add-generic-password \
  -s hermes-orchestrator-photon -a operator-number -w
security add-generic-password \
  -s hermes-orchestrator-photon -a sender-signing -w
```

(`-w` with no value prompts interactively so the number and secret never
land in shell history.) Never print the operator's number to a terminal,
a log, or a document — this file deliberately does not either.

The production adapter reads two more items from the same service — the
dedicated Photon project the sidecar authenticates with:

- `project-id` — the Spectrum project id.
- `project-secret` — its project secret.

Create that project once with Hermes Agent's own tooling, then copy the
two values into the Keychain the same way:

```sh
# One-time, as the operator. Creates/reuses a Photon project, registers the
# operator number as its user, prints the assigned iMessage line, installs
# the sidecar's pinned Node dependencies, and writes PHOTON_TELEMETRY.
hermes photon setup --phone <operator number>
hermes photon telemetry off
security add-generic-password -s hermes-orchestrator-photon -a project-id -w
security add-generic-password -s hermes-orchestrator-photon -a project-secret -w
```

Use a project dedicated to this gateway. Two sidecars on one project would
compete for the same inbound stream, and the orchestrator's command line
should not be the number a conversational agent also answers on.

## Telemetry requirement

Telemetry must be *provably* off before the gateway starts, and the proof
comes from Photon's configuration on this host, not from the caller. The
one place Photon telemetry is configured here is `PHOTON_TELEMETRY` in the
Hermes home `.env` (`~/.hermes/.env`, or `$HERMES_HOME/.env`) — the value
`hermes photon telemetry on|off` writes and the Hermes Photon sidecar boots
from. At startup the gateway reads only that key and requires an
affirmative off: every assignment present must be a recognised false
value (`false`, `0`, `no`, `off`). Any true value refuses with
`telemetry_enabled`; a missing file, no assignment, or any other value
refuses with `telemetry_unprovable`. The sidecar the gateway then launches
gets `PHOTON_TELEMETRY=false` pinned in an environment built from scratch,
so nothing inherited can turn it back on.

The gateway also refuses when telemetry is declared enabled on the CLI
(`--telemetry-enabled`), when the Keychain allowlist above is not fully
configured, when the project credential is missing, when the sidecar or
its Node dependencies are not installed (`sidecar_not_installed`,
`sidecar_dependencies_not_installed`, `node_not_found`), and when the
launched sidecar exits or never answers `/healthz`. Every one of these is
a fail-closed startup check, not a per-message one, and every one of them
happens before a sidecar exists — a refused gateway never opens a Photon
stream at all. The refusal is a single static code on stderr; no value is
ever printed.

## Apple Watch reply shape

Every reply is shaped to read on a Watch (INFRA-237):

- **Bounded and line-whole.** Replies are at most 300 characters. A long
  status is cut only at a line boundary — a field is never half-shown —
  and ends with `Use the operations console for full detail.` on its own
  line. Forbidden-term screening runs over the whole text *before* any
  truncation, so a restricted value past the visible bound is refused,
  never hidden or partially exposed.
- **Status and confirmation first.** A confirmation prompt is exactly
  `Reply exactly: PHRASE (expires in 120s)`; a settled confirmation is
  `Result: accepted.` (the correlation id stays in the audit trail); an
  error is `Error: <code>.`. Nothing a Watch cannot act on — no link, no
  identifier that would have to be copied — is ever composed into a reply.
- **Confirmation only by typing the exact phrase.** There is no tappable
  confirm: a tapback, poll choice or any other non-text content carries no
  command text, so it can never match a phrase, and a dictated transcript
  with casing or punctuation drift (`Pause demo 7f3a.`, an en dash, smart
  quotes) is `Command not recognized.` while the exact phrase still
  confirms afterwards.

## Rollout: notifications before commands

The gateway starts in the **notifications** phase. It renders the same
sanitized status view a `status` command would return as a Watch-shaped
notification (screened and bounded identically), and it answers the
authorized operator's every message with `Commands are not enabled yet.`
— nothing is parsed, no confirmation phrase can be matched, and unknown
senders and groups still get only `Not authorized.` Commands (the grammar
below) become available only when the operator starts the gateway with
`--enable-commands`. This is the design's rollout order ("add Photon
notifications before enabling Photon commands") made a startup fact rather
than a convention.

## Grammar

Closed, ASCII-only, exact tokens, no quoting. Anything else gets a single
neutral "Command not recognized." reply that never names the grammar:

| Command | Effect |
|---|---|
| `status` | Read-only phone-safe operations summary. |
| `queue ISSUE PROJECT PRIORITY` | Admit an issue (e.g. `queue INFRA-7 demo 2`). |
| `pause PROJECT` | Pause a project. |
| `resume PROJECT` | Resume a paused project. |
| `retry ISSUE` | Retry a paused or blocked issue. |
| `reprioritize ISSUE PRIORITY` | Change an issue's priority (1-4). |
| `approve-stall PROJECT` | Approve the one pending stall consultation. |
| `checkpoint PROJECT` | Request a checkpoint for the one active worker. |
| `cleanup PROJECT` | Reclaim completed, safely provable worktrees. |

## Confirmation flow

`status` answers directly. Every other command replies with a one-time
confirmation phrase and a 120-second expiry:

```
> pause demo
< Reply exactly: PAUSE-DEMO-7F3A (expires in 120s)
> PAUSE-DEMO-7F3A
< accepted (corr-1)
```

The phrase must be replied with exactly, from the same operator session,
before it expires. A phrase replied late gets `confirmation_expired`; a
phrase replied twice (a new message id) gets `confirmation_replayed`; the
exact same message id redelivered (a transport retry) returns the
already-stored result rather than executing anything twice.

## Running it

Production — the default transport launches the dedicated sidecar and runs
the gateway over it until the sidecar stops:

```sh
hermes-orchestrator --repo-root . --state-dir ~/.local/share/hermes-orchestrator \
  photon-gateway                  # notifications phase: commands refused
hermes-orchestrator --repo-root . --state-dir ~/.local/share/hermes-orchestrator \
  photon-gateway --enable-commands
```

Options: `--hermes-home` (default `$HERMES_HOME` or `~/.hermes`) locates
the telemetry configuration and the sidecar; `--sidecar-dir` overrides the
sidecar location (default: the Hermes Agent plugin tree when its
`node_modules` are installed, otherwise Hermes' mirror under
`<hermes-home>/photon/sidecar`); `--node-bin` names the Node executable
(default `$PHOTON_NODE_BIN`, then `PATH`); `--sidecar-port` picks the
loopback port (default `8790`). The sidecar's own diagnostics are
discarded on purpose — its error lines can carry conversation ids, which
are the operator's number — so use `hermes photon status` for setup
diagnostics.

### Supervised deployment (launchd)

A foreground `photon-gateway` is an acceptance process, not a deployment:
when its sidecar stops it exits 1 and nothing restarts it (observed live
on 2026-09-04, INFRA-179). The production lifecycle is the same generated,
journaled launchd path the daemon and console use, selected as its own
opt-in fleet so a host without the Keychain allowlist, project credential
or sidecar never crash-loops it. It installs beside the existing standard
fleet and never probes, resets, or enables Tailscale serve:

```sh
hermes-orchestrator --repo-root <config-repo> deploy-render --fleet photon \
  --binary ~/.local/share/hermes-orchestrator/bin/hermes-orchestrator \
  --config-repo <config-repo> \
  --service-state-dir ~/.local/share/hermes-orchestrator \
  --log-dir ~/.local/share/hermes-orchestrator/logs \
  --output-dir ~/.local/share/hermes-orchestrator/deploy/photon-v1
hermes-orchestrator --repo-root <config-repo> deploy-install --fleet photon \
  <same spec flags> --rendered-dir ~/.local/share/hermes-orchestrator/deploy/photon-v1 \
  --launch-agents-dir ~/Library/LaunchAgents --uid "$(id -u)" --execute
```

The rendered job is `com.josystem.hermes-photon`: the worktree-independent
bootstrap running `photon-gateway --enable-commands --sidecar-port 8790`
(`--sidecar-port` overrides it) with `KeepAlive.SuccessfulExit=false`, so
every startup refusal and every `sidecar_stopped` exit is retried after the
30-second throttle, and `launchctl print gui/<uid>/com.josystem.hermes-photon`
is the liveness check. The job confirms its runtime identity against the
active activation at startup like the daemon and console, and
`runtime-activate --apply` kickstarts it with the fleet whenever it is
loaded. `deploy-status --fleet photon` and `deploy-uninstall --fleet photon
--execute` (against the same rendered dir and its install journal) are the
read-only check and the clean reversal; neither touches the standard fleet
or serve. This never installs or revives the generic Hermes Agent
conversational gateway (`ai.hermes.gateway`), which must stay stopped:
the sidecar admits one inbound consumer, and that consumer is this job.

Test only — the JSON Lines transport over stdio still exists for unit
tests and local smoke runs of the grammar and confirmation seam. Every
authorization fact on its input (`sender`, `is_group`,
`telemetry_enabled`) is whatever the writer of the line claims, so it is
never a deployed gateway. Selecting it requires saying so, and it announces
itself on stderr:

```sh
hermes-orchestrator --repo-root . --state-dir ~/.local/share/hermes-orchestrator \
  photon-gateway --transport jsonl-test --accept-unauthenticated-test-input
```

Feed it one JSON object per line on stdin:

```json
{"message_id": "1", "sender": "+15551234567", "is_group": false, "telemetry_enabled": false, "text": "status", "received_at": "2026-09-03T12:00:00+00:00"}
```

and read one JSON object per line back on stdout:

```json
{"message_id": "1", "code": "status", "text": "projects: 1\n- demo: registered\nqueue: 0\nworkers: 0\nreviews: 0\nstalls: 0"}
```

A line that cannot be read as a valid envelope never echoes back — the
reply is `{"message_id": null, "code": "invalid_envelope"}` and nothing
else. Pass `--telemetry-enabled` to prove the fail-closed refusal path;
it exits 1 before reading anything from stdin.

## Inbound stream diagnostics (INFRA-179)

The gateway records metadata-only `photon_stream.*` events so an operator
can tell where an inbound message stopped without reading any value:

| event | payload | meaning |
|-------|---------|---------|
| `photon_stream.stream_connected` | `attempt` | `GET /inbound` answered 200 |
| `photon_stream.stream_ended` | `reason` (`eof`, `http_error`, `status_4xx`, `status_5xx`, `status_other`), `attempt` | the stream closed; the transport reconnects |
| `photon_stream.event_dropped` | `reason`, presence booleans (`has_message_id`, `has_space`, `has_sender`, `has_content`, `has_timestamp`, `has_sender_id`, `has_space_counterpart`), `key_count`, and closed-enum `content_type`, `space_type`, `direction` | Harness refused one forwarded event at normalization |
| `photon_stream.envelope_delivered` | `content_type`, `space_type`, `sender_source`, `is_group` | an authenticated envelope reached the gateway |
| `photon_stream.gateway_handled` | `code`, `sent` | the gateway produced a reply with that static code |

Reading the trail: a healthy stream with no `event_dropped` and no
`envelope_delivered` means the sidecar forwarded nothing (the Hermes Agent
sidecar drops any Spectrum message whose direction is not inbound before
forwarding, and the forwarded event carries no direction); an
`event_dropped` names the exact refusing check; an `envelope_delivered`
without `gateway_handled` points at the gateway loop. Payloads never carry
message text, message ids, space ids, phone numbers, or secrets; every string
value belongs to a closed allowlist and unknown values collapse to a sentinel.
