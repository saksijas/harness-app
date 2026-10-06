# INFRA-388 slice D: watchdog login-expiry outcome and the new switch refusals

`src/hermes_orchestrator/response_watchdog.py`. Login expiry is a
CREDENTIAL fact, never a usage limit: the watchdog records no
`profile_capacity_observations` row and begins no `AccountSwitch` for a
seat whose native login is gone. The evidence is the existing read-only
`claude auth status --json` boundary, never pane text.

## Entry point

`ResponseWatchdog.tick` (daemon `cli._response_watchdog_tick`, composed
by `build_response_watchdog`). The probe port is `SeatLoginProbe`
(`logged_in(profile_alias) -> bool`); production is
`BarrierSeatLoginProbe` over the SAME `CmuxAdoptionBarrier` the composed
switch uses (`auth_status(registry.launch_env(alias, base_env))`, only
its structured `logged_in` flag is read; no pane probe, no write). A
composition that wires no probe (`login_probe=None`) skips the check.
`build_response_watchdog` now also takes `accounts` / `accounts_path`
(loaded with `AccountRegistry.load_optional(..., seats=registry)`, as
`account_switch._default_factory` does; `cli._response_watchdog_tick`
passes `<repo_root>/config/accounts.yaml`) and hands the registry to the
composed `AccountSwitch`, so a canonical-sourced mirror can be resumed
and refreshed instead of failing on an unknown alias.

## `login_expired`

Sol correction 71a462c7 packet 6: probed off the event loop at EVERY
transition in `_attempt_switch` that can execute a pending switch, not
only once before the write-ahead intent is first committed --
`_probe_login_before_switch` is the one helper every call site below
shares:

- `_inspect`, after the seat proof and the busy check, BEFORE the pane
  is read (a logged-out seat's pane is never classified, so whatever it
  renders can never become a cap).
- `_attempt_switch`, immediately before `switch_intended` would be
  committed (a cap observed while logged in, then a login lost before
  the switch phase) -- unchanged from before packet 6.
- `_attempt_switch`, immediately before resuming a switch this watchdog
  did NOT itself intend (`open_switch_for_cell` names one already in
  flight for the cell).
- `_attempt_switch`, on REPLAY of a durable `switch_intended` (a prior
  tick's intent, this process restarted or simply ticked again),
  immediately before resuming the intent's own already-`begun` switch.
- `_attempt_switch`, immediately before the destination loop calls
  `AccountSwitch.execute` -- a SECOND, independent probe from whichever
  one already ran earlier in the SAME tick (the pre-intent probe, or
  none at all on a replay whose switch never reached `begun`). This is
  what catches a seat that logs out in the exact gap between the
  pre-intent probe and `execute`.

A probe that raises OR exceeds its own bounded timeout
(`RESPONSE_WATCHDOG_LOGIN_PROBE_TIMEOUT_SECONDS`, default 30s,
`login_probe_timeout_seconds` on both `ResponseWatchdog.__init__` and
`build_response_watchdog`, enforced by `_seat_logged_in` itself via
`asyncio.wait_for` around the existing `asyncio.to_thread` call --
INDEPENDENT of whatever bound `profiles.py`'s own `subprocess.run` does
or does not honour) writes nothing this tick and is retried next tick
(fail closed, like a failed pane read; never an orphaned intent). The
timeout is deliberately far shorter than both the retry/ownership
windows it sits inside (`RESPONSE_WATCHDOG_DEADLINE_SECONDS` /
`_CAPACITY_WAIT_SECONDS` = 180s, `credential_renewal.
DEFAULT_CLAIM_TTL_SECONDS` = 600s) -- a stuck native `claude` process
must never hang a maintenance tick.

Settlement choice for a logout caught on a REPLAY path (resume-of-begun
or before-execute, intent already durable): the pending
`response_watchdog_remediation` intent is left EXACTLY as durable state
already shows it -- never settled (`switch_settled` is NOT written) and
the underlying `account_switch` switch, if one had already reached
`begun`, is left untouched (not resumed, not abandoned). This is the
same "intent stays pending" shape the pre-intent-commit probe already
had (nothing existed yet to settle); reusing it on replay keeps the
outcome idempotent under retry -- `_pending_intent_on` still finds the
SAME intent next time, so once the seat is live again (or the operator
approves the `login_expired` decision) the exact same intent is resumed
or driven to `execute`, never re-created and never a second remediation
for the same account epoch.

State change (one transaction; packet outstanding, event-count CAS,
seat snapshot re-read): one `response_watchdog.inspected` outcome
`login_expired` -- payload names the seat by ALIAS (`seat_alias`), the
durable seat snapshot and epoch, `remediation_id` (only from the switch
phase) and `decision_id`; no identity, no token, no pane text -- plus
ONE operator decision (`category=response_watchdog_login_expired`,
request key `response_watchdog:<correlation>:login_expired`, deduplicated
while pending). No capacity row, no intent, no `AccountSwitch` call.

Follow-on: the delivery is held on the decision exactly like
`uncertain` (`rearm_after_decision` accepts every `_DECISION_OUTCOMES`
member). `approved` -> `rearmed` -> one ordinary inspection (the probe
runs again; a live login and a recognized cap then proceed to `limit`,
switch, nudge); `rejected` -> `operator_declined`, terminal.

Test fixture caveat: the logged-out pane RENDERING is deliberately not
fabricated. Tests feed a usage-limit pane and a fake barrier answering
`logged_in=False`, the only evidence the watchdog consults. A live
capture of what a logged-out seat renders is still owed (INFRA-388 V0)
and must never become a parser input.

## Routing of the INFRA-388 `AccountSwitchRefused` reasons

Checked in `_handle_switch_refusal` for all three catch sites (resume of
a foreign open switch, resume of the intent's own switch, a fresh
`execute`), in this order:

- `seat_store_changed_by_login` with `terminal` `abandoned` (open switch)
  or `completed` -- checked BEFORE the generic terminal-abandoned branch,
  so it is never routed as a `switch_abandoned` that would try the next
  destination. One `superseded_by_login` outcome (`switch_id`,
  `seat_alias`, `terminal`, `account_epoch=<terminal>:<switch_id>`), the
  pending intent settled once (`switch_settled`, phase
  `superseded_by_login`, guarded by `_pending_intent_on`). No decision,
  no destination recorded as tried, no further switch: the seat continues
  on its verified account and the next phase is exactly one nudge
  (routed like `switched`). Replay/crash: the epoch-moved branch of
  `_attempt_switch` reads the sibling's `account_switch.abandoned`
  reason and attributes `seat_store_changed_by_login` the same way
  (shared remediation too). A raise that somehow lacks `terminal` is
  cell-scoped (`_CELL_SCOPED_REFUSAL_REASONS`).
- `canonical_store_protected` / `alias_reassigned`: destination-scoped.
  One `destination_refused` outcome (`reason`, `destination_alias`,
  `attempted_destinations` -- `_attempted_destinations` now reads this
  outcome too, so the destination is never retried under this epoch)
  with ONE operator decision (`response_watchdog_destination_refused`,
  key `...:destination_refused:<alias>:<reason>`). Held until resolved;
  `approved` re-arms one inspection that proceeds to the next untried
  destination; an open switch left by a post-fence refusal is the
  operator's to resume/abandon (the decision text says so).
- `account_identity_unverified`: retry-once-then-decision. Attempt
  number = prior `identity_unverified` outcomes for the same destination
  since the last `rearmed`/`operator_declined`, plus one. Attempt 1:
  outcome with `next_deadline_at` (capacity-wait backoff), no decision;
  routed like `capacity_wait`, the next due tick retries the same
  destination once. Attempt 2: outcome with ONE decision
  (`response_watchdog_identity_unverified`), held. Zero writes by the
  switch throughout (the refusal is pre-fence); nothing settles the
  intent.
- `grant_revoked` (Sol correction 71a462c7 packet 6, re-routed by
  correction b1781394 packet 5), checked FIRST in
  `_handle_switch_refusal`: `AccountSwitch` raises this ONE reason for
  the seat's own store, the seat's own full-credential SOURCE store
  (the seat's own account's canonical/preserved grant), or a
  destination's. `_grant_revoked_origin` routes SOLELY on the typed
  `refused.origin` (`getattr(refused, "origin", None)` until M1 lands
  the real attribute on `AccountSwitchRefused`) -- **never** by parsing
  `detail` wording. Parsing wording was the packet-5 bug: a source-side
  refusal's own detail ("the full-credential source (...)") does not
  start with "seat", so the former `_grant_revoked_is_seat_side` string
  classifier treated it as destination-side and let it fall through to
  destination handling/`capacity_wait` instead of the idempotent
  `login_expired` path.
  - `origin` `"seat"` or `"source"`: routed to the SAME `login_expired`
    outcome as a probe-detected logout, exactly once: no capacity row,
    no destination recorded as tried (the destination did nothing
    wrong), the pending intent left exactly as durable state shows it
    -- never `capacity_wait`, never an attempted-destination record.
    The outcome's `extra.origin` journals which one (`"seat"` or
    `"source"`) for a replay or an operator to read back.
  - `origin` `"destination"`: falls through unchanged to the caller's
    ordinary destination-scoped skip (the next eligible destination is
    tried in the same tick), regardless of wording.
  - `origin` `None` or any other value (including every raise site
    today, which carries no `origin` attribute yet): fails closed to
    the SAME `login_expired`-style hold as `"seat"`/`"source"` --
    never destination-scoped, never `capacity_wait` -- with
    `extra.origin` journaled as the sentinel `"origin_unknown"` instead
    of a real origin, so it stays distinguishable from a proven one.
  Also caught earlier, independently: a probe that itself reports the
  seat logged out (see `login_expired` above), which a seat/source-side
  `grant_revoked` from inside `execute`/`resume` can still reach even
  when the probe last saw the seat live (the logout landed in the gap
  between the probe and the mutating call).

## Cases covered (`tests/test_response_watchdog.py`)

`test_logged_out_seat_records_login_expired_without_capacity_row_or_switch`
(inspect path, real `AccountSwitch`, whole-payload, leak check, pending
hold, approve -> rearmed -> limit -> switched -> nudged);
`test_login_expiry_after_the_limit_is_caught_before_the_switch_intent`
(switch path, no intent/no `begun`, reject -> `operator_declined`);
`test_login_supersede_settles_the_remediation_without_retry_or_decision`;
`test_replay_after_login_supersede_attributes_the_epoch_once` (crash
between the sibling's journal and the watchdog's commit);
`test_destination_refusal_raises_one_decision_and_is_never_retried`
(both reasons; next destination only after approval);
`test_account_identity_unverified_retries_once_then_raises_one_decision`;
`test_build_response_watchdog_composes_production_types` (probe shares
the switch's barrier; `accounts_path` reaches the switch, and the
default `login_probe_timeout_seconds` reaches the composed watchdog).

Sol correction 71a462c7 packet 6:
`test_seat_side_grant_revoked_during_execute_routes_to_login_expired` /
`test_destination_side_grant_revoked_stays_a_destination_skip` (the two
`grant_revoked` shapes told apart by detail text);
`test_seat_logout_between_pre_intent_probe_and_execute_records_login_expired`
(two probe calls in one tick, `execute` never reached);
`test_replay_after_switch_intended_with_seat_logout_records_one_login_expired`
(crash the instant `execute` is entered, no `begun` row, a later restart
replays and probes before the fresh destination search);
`test_replay_resume_of_an_already_begun_switch_probes_login_first`
(crash right after `begun`, a later restart probes before `resume` and
leaves the open switch untouched on a logout);
`test_raising_login_probe_is_a_bounded_zero_write_retry` /
`test_blocking_login_probe_is_bounded_by_its_own_timeout` (a raising or
timed-out probe is a bounded, zero-write, retried-next-tick outcome;
safe replay once the probe answers again).
