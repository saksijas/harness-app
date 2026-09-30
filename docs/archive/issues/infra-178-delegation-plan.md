# INFRA-178 delegation plan: Photon command authorization

Lead-owned (Fable, cell 83b52ed1, session 72789518), base 052e8da.
Review unit R4 of docs/infra-183-remote-control-decomposition.md.

## Shape

The gateway is a thin caller into `remote/policy.py` and
`remote/commands.py`: `ConfirmationService.prepare`/`confirm` bind to a
free-form session id, so a Photon session is `photon:<hmac(sender)>` and the
same phrase, expiry, idempotency, audit and executor path apply unchanged. No
new intent, no new table. The operator number lives in Keychain under the
distinct service `hermes-orchestrator-photon` / `operator-number` through the
existing `SecretStore` port; only an HMAC of it is held in memory.

Grammar (closed, ASCII only, exact tokens, no quoting):
`status` | `queue ISSUE PROJECT PRIORITY` | `pause PROJECT` |
`resume PROJECT` | `retry ISSUE` | `reprioritize ISSUE PRIORITY` |
`approve-stall PROJECT` | `checkpoint PROJECT` | `cleanup PROJECT`.
A mutation reply carries the confirmation phrase; the operator answers with
the exact uppercase phrase and the gateway confirms the pending id for that
session. Replies are screened by `FORBIDDEN_VALUE_TERMS` and truncated to
800 characters.

## Packets

| # | Scope | Files | Depends |
|---|-------|-------|---------|
| P1 | `remote/photon.py`: envelope, allowlist, policy (group/unknown sender rejected before parsing, telemetry-off startup check), parser, gateway over the real ConfirmationService, reply screening and truncation | remote/photon.py, tests/remote/test_photon.py | — |
| P2 | transport port with a JSONL adapter, `build_photon_dependencies` over the console graph, `photon-gateway` CLI runner with startup refusals, operator doc | remote/serve.py, cli.py, tests/remote/test_photon_runner.py, docs/operations/photon.md, README.md | P1 |
| P3 (Sol correction dbd867a4, reviewed e346f67) | production adapter over the real Photon boundary on this host: Hermes Agent's `spectrum-ts` sidecar on loopback. Lead-owned (security boundary). Launch a dedicated sidecar (minted token, own port, from-scratch env with `PHOTON_TELEMETRY=false`, stdin-watch), prove host telemetry off from `<hermes-home>/.env` before anything spawns, derive sender / dm-vs-group / message id from the sidecar's authenticated metadata only, route replies solely to the originating space; JSONL demoted to `--transport jsonl-test` behind `--accept-unauthenticated-test-input` with a stderr banner | remote/photon_sidecar.py, remote/photon_transport.py, remote/serve.py, cli.py, tests/remote/test_photon_sidecar.py, tests/remote/test_photon_runner.py, docs/operations/photon.md | P2 |

## Correction dbd867a4 (Critical): why the sidecar, why launch it ourselves

Sol's finding: the candidate at e346f67 shipped only JSONL over stdio, whose
input asserts its own sender, group and telemetry facts. On this host the
actual Photon relay is Hermes Agent 0.20.5's Photon platform plugin: a Node
sidecar running the `spectrum-ts` SDK's authenticated gRPC stream to
photon.codes, exposing a token-guarded loopback HTTP channel (`GET
/inbound` NDJSON events with Photon-supplied `messageId`, `space{type,
phone}`, `sender.id`; `POST /send`; `POST /healthz`). It admits one inbound
consumer, so attaching to a sidecar the Hermes Agent gateway consumes would
steal its stream; the gateway therefore launches its own instance from a
dedicated project credential in the `hermes-orchestrator-photon` Keychain
service. Telemetry is proven off from `PHOTON_TELEMETRY` in the Hermes home
`.env` (what `hermes photon telemetry on|off` writes) and pinned off in the
launch environment; absent or ambiguous is unprovable and refuses. No second
authorization stack and no new intent: the adapter only builds envelopes and
routes replies; `PhotonPolicy`, the parser and `ConfirmationService` are
unchanged.
