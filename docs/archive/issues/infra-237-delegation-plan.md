# INFRA-237 delegation plan: Apple Watch responses for the Photon channel

Lead-owned (Fable, cell 83b52ed1, sessions 72789518 then 7e577a4d), base 1162dd2 (origin/main merged after INFRA-178 #155 and INFRA-235 #156).
Review unit R5 of docs/infra-183-remote-control-decomposition.md.

## Sequencing

Reply shaping layers on `remote/photon.py` from INFRA-178 (in progress on
feature/infra-178). Work starts after INFRA-178 merges so the reply
formatter extends the merged gateway rather than a parallel copy.

## Planned packet (after the merge)

| # | Scope | Files |
|---|-------|-------|
| P1 | Watch reply formatter: bounded length, status and confirmation first, no links or copy-only identifiers, notifications available before commands, confirmation only by typed exact phrase; dictation-drift and truncation adversarial tests | remote/photon.py (formatter section) or remote/photon_replies.py, tests/remote/test_photon_replies.py, docs/operations/photon.md |

## Executed (lead-direct, after the INFRA-178 merge)

The planned packet was executed by the lead directly: the formatter is the
existing `_screen_and_truncate` in `remote/photon.py`, extended rather than
duplicated.

- `REPLY_MAX_LENGTH` is 300; truncation keeps whole leading lines only and
  ends with the console pointer on its own line; screening over the whole
  text precedes truncation.
- A settled confirmation replies `Result: <code>.` -- the correlation id
  stays in the audit trail; nothing that must be copied is composed.
- `PhotonGateway(commands_enabled=...)`: the notifications-first rollout.
  `build_photon_dependencies` defaults it to False and the CLI exposes
  `--enable-commands`; in the notifications phase the authorized operator
  gets `Commands are not enabled yet.` (code `commands_disabled`) before any
  parse or phrase match, unknown senders and groups still get only the
  neutral refusal, and `PhotonGateway.notification()` renders the sanitized
  status view screened and bounded exactly like a reply (audited as
  `photon_notification_rendered`).
- Confirmation only by the exact typed phrase: tapbacks and poll choices
  carry no text over the sidecar, so they can never match.
- Tests: `tests/remote/test_photon_replies.py` (line-whole truncation,
  screening beyond the bound, single-line word-boundary cut, no identifier
  in results, ten dictation-drift variants that never confirm while the
  exact phrase still does, tapback/poll never confirms end to end over the
  fake sidecar, notifications-phase refusals, notification sanitization
  and bounding, CLI default phase).
- Notification *delivery* (which conversation receives a scheduled
  notification) is not wired here; INFRA-179's end-to-end leg owns the
  assembled path. This issue makes notifications renderable and commands
  gated, which is the ordering the design requires.
