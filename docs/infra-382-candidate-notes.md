# INFRA-382 notes: native session limits in the response watchdog

Companion to `docs/operations/provider-caps.md` (the operator-facing cap
families and their clocks) and `docs/review-contract.md` (the contract each
operation below is stated against).

Lane: `feature/infra-382`, merged with `origin/main` at `19f247c3`.

## 1. What the lane does

Production regression this repairs (INFRA-370, September 18): the PR2
Builder's real session cap was invisible to the response watchdog. The
pane's own footer was not in the accepted limit family, so the watchdog
classified a genuinely capped seat as `uncertain`, raised an operator
decision and never reached account selection. The seat sat capped until a
human looked at it.

Five changed surfaces, all additive to families that already existed:

1. **Session-footer recognition** — `seat_capacity.py`. The current native
   auto-continue footer and its matching session-cap response are
   positively identified as the pane's own outcome
   (`_footer_indices`, `seat_capacity.py:205`;
   `_current_session_footer_evidence`, `seat_capacity.py:453`), and
   `parse_seat_capacity_screen` takes a `limit_kinds` parameter
   (`seat_capacity.py:508-512`) so each caller names the families it
   accepts. `WATCHDOG_LIMIT_KINDS` (`seat_capacity.py:495`) is the
   rotation sweep's `SEAT_CAPACITY_LIMIT_KINDS` (`seat_capacity.py:89`)
   plus `"session"`; the sweep's own set is deliberately unchanged, so a
   session cap never makes an unrelated profile ineligible. A quoted,
   drafted, fenced, wrapped or superseded footer still refuses
   (`seat_capacity.py:589` gates the footer proof, and a footer shape
   that fails any part of it is a hard refusal rather than a fall-through
   to the general classifier).
2. **One session-horizon policy** — `provider_routes.py`.
   `parse_banner_reset` (`provider_routes.py:610`) reads the reset instant
   any recognised banner quotes, for any family, without raising on
   provider copy. `session_reset_horizon` (`provider_routes.py:651`)
   is the single rule for a banner that quotes a reset: the quoted instant
   when it is inside `SESSION_WINDOW_MAX` (5h), else
   `now + SESSION_CAP_FALLBACK` (1h). A stale banner still on the pane
   after its reset passed re-reads as tomorrow's occurrence, falls outside
   the window and therefore takes the flat hour — a session banner can
   never acquire a weekly or day-long horizon. A session banner that
   quotes NO usable reset is not a proven cap (the ticket's "missing-reset
   cases do not rotate"): the watchdog records it `uncertain` and the
   bounded probe refuses it, both as on main. The bounded CLI probe and
   the watchdog share this one function.
3. **The session cap is its own capacity dimension** — `profiles.py`.
   `capacity_model_for_limit_kind` (`profiles.py:1891`) derives the durable
   `(profile_alias, model)` slot from the limit kind: `"session"` lands in
   `"fable:session"`, every other family keeps writing the plain `"fable"`
   slot exactly as before. Without this, a short-lived session observation
   would become the newest row in the base slot and, on its own one-hour
   expiry, silently un-refuse a still-live weekly-Fable or monthly-spend
   cap. `_session_capacity_refusal` (`profiles.py:2056`) is checked only
   *after* the base evidence would already admit, so it never supersedes
   or masks the base families, and a profile with no session history is
   not "unproven" — a missing or already-reset session row is simply not a
   refusal.
4. **The watchdog reaches remediation** — `response_watchdog.py`. The
   watchdog passes its own accepted set (`response_watchdog.py:1181`),
   resolves a session cap's horizon through the shared policy
   (`response_watchdog.py:1201`) and records the banner's own quoted reset
   on the `limit` event as `banner_resets_at` (`response_watchdog.py:1459`
   onward) — which is where a monthly-spend banner's clock is now durably
   kept, since a monthly-spend capacity row stays horizonless by design.
5. **The bounded probe writes to the same dimensions** — `cells.py` free
   function `record_provider_limit_observation` (`cells.py:1747`), called
   by `provider-probe --fable-capacity` (`cli.py:12458`). Before this the
   CLI wrote every capped result straight into the literal `model='fable'`
   slot, bypassing the derivation, so a session probe result became the
   newest base-family observation and could clear a live base cap at the
   session's much shorter reset.

`account_switch.py` gains two things in the same spirit: a session-capped
destination is refused `destination_capped` through the unmodified shared
`capacity_admission_refusal` call (`account_switch.py:1144`), and a
completed switch rebinds the source alias's session dimension onto the new
account epoch with a fresh `available` observation inside the very same
bind transaction (`account_switch.py:7581`, insert at `:7710`) — session
capacity is account-stable across a switch, and without the rebind a
pre-switch session cap on the alias would outlive the switch and propagate
through the `account_switch.bound` alias→account link to a destination that
never earned the refusal.

### Carried, not yet on main: INFRA-402's banner half

The lane also carries the INFRA-402 commits `317360f5` ("recognise current
usage-limit banners in the watchdog") and `1f156a85` ("relax banner
recognition and clamp a stale session reset"). **Neither is on `origin/main`**
— `#321` / `473fd509` landed a different half of INFRA-402. Verified: none of
`parse_banner_reset`, `session_reset_horizon`, `SESSION_LIMIT_KIND`,
`capacity_model_for_limit_kind`, `WATCHDOG_LIMIT_KINDS`, `_footer_indices`
exists in `origin/main`'s `provider_routes.py` / `profiles.py` /
`seat_capacity.py`. Reviewers should read this candidate as INFRA-382 plus
that banner half, not as INFRA-382 alone.

## 2. Does this lane start MORE automatic account switches than main?

**Yes — one new trigger, and it runs through the INFRA-406 seat-private
`AccountSwitch` that is now on main. It is not a blocker.**

### The exact path

On `origin/main` the watchdog calls
`parse_seat_capacity_screen(screen)` with no `limit_kinds` argument
(`origin/main:src/hermes_orchestrator/response_watchdog.py:1167`) and main's
`seat_capacity.py` has no such parameter at all: the only accepted families
are `SEAT_CAPACITY_LIMIT_KINDS = {"fable", "monthly_spend"}`
(`origin/main:src/hermes_orchestrator/seat_capacity.py:61`). A session
footer therefore yields `evidence is None` and the watchdog takes
`_record_uncertain` — one operator decision, no capacity row, no switch.

On this lane the same pane takes the other branch:

| step | file:line (this HEAD) |
| --- | --- |
| watchdog accepts the session family | `src/hermes_orchestrator/seat_capacity.py:495`, passed at `src/hermes_orchestrator/response_watchdog.py:1181` |
| the session footer is positively identified | `src/hermes_orchestrator/seat_capacity.py:589` → `:453` |
| its horizon is resolved (a banner with no usable reset goes to `_record_uncertain` instead) | `src/hermes_orchestrator/response_watchdog.py:1201` → `src/hermes_orchestrator/provider_routes.py:651` |
| `_record_limit`, not `_record_uncertain` | `src/hermes_orchestrator/response_watchdog.py:1226` (vs `:1214`) |
| a `limit` outcome routes the next tick to `_attempt_switch` | `src/hermes_orchestrator/response_watchdog.py:1045-1068` → `:1656` |

Directly test-backed: `tests/test_response_watchdog.py:6599`
(`test_infra_402_the_same_banner_in_the_same_epoch_is_one_remediation`)
drives the session banner to outcomes `["limit", "switch_intended",
"switched"]` and one retry nudge. This is the intended repair — the whole
point of the issue is that a session-capped lead is exactly as unable to
read its wake as a Fable-capped one — so the answer is "yes, by design",
not "yes, by accident".

Counterweight in the same lane: destination admission got *stricter*, not
looser. A session-capped destination is now refused `destination_capped`
(`src/hermes_orchestrator/profiles.py:2056`, reached through the unmodified
`capacity_admission_refusal` at `src/hermes_orchestrator/account_switch.py:1144`),
and `ProfilePool._own_durable_cap_refusal` reports a live session cap as
durable (`src/hermes_orchestrator/profiles.py:2689`). So the lane adds one
new trigger and removes a class of destinations that would previously have
been selected.

### It runs on seat-private stores, not a shared config dir

The lane makes **no change** to any store-resolution, write-guard or
config-dir code: `git diff origin/main...HEAD -- src/hermes_orchestrator/account_switch.py`
touches only capacity-dimension reads/writes and docstrings. The switch the
new trigger reaches is main's post-INFRA-406 one:

- the production watchdog tick composes its `AccountSwitch` with the
  canonical account registry loaded from the **daemon's own repo-root**
  (`src/hermes_orchestrator/cli.py:4484`, `accounts_path=settings.repo_root /
  "config" / "accounts.yaml"`, passed into `build_response_watchdog` →
  `src/hermes_orchestrator/response_watchdog.py:3486-3493`);
- a seat alias resolves to its own launch directory
  (`src/hermes_orchestrator/account_switch.py:3129`), and
  `_store_kind` (`:3158`) classifies canonical before seat, protection
  first;
- **every** credential-store write passes
  `_assert_writable_seat_store` (`src/hermes_orchestrator/account_switch.py:3174`):
  the target must be exactly a registered seat directory, and a registered
  canonical directory — or anything nested in one, or any unregistered
  directory — refuses `canonical_store_protected` with zero writes
  (`:3244`, `:3249`).

Host check (read-only, nothing touched): the interim layout **is** enrolled.
The daemon's `--repo-root` is `/Users/josystem/Work/hermes-start-lane-recovery`
(`com.josystem.hermes-orchestrator.plist`), its `config/accounts.yaml`
exists and registers seven stored logins under
`/Users/josystem/.claude-accounts/max-{a..g}`, while seats launch on
`/Users/josystem/.claude-max-{a..d}` per `config/profiles.yaml`. Those sets
are disjoint, which is exactly what `AccountRegistry.check_disjoint`
(`src/hermes_orchestrator/profiles.py:271`) enforces at load. Each seat has
its own directory; no two seats share one.

New proof added in this lane rather than asserted:
`tests/test_infra406_interim_stored_logins.py:563`
(`test_watchdog_started_switch_never_writes_a_stored_login`) is now
parametrized over the base monthly-spend banner **and the session banner**,
so the one newly reachable trigger is held to the same assertion as the old
one — the only write target is the seat's own config dir, every stored
login is byte-identical afterwards, and no stored access token appears in
any event.

Residual condition, worth stating because it is configuration and not code:
the write guard is only as strong as `accounts.yaml`. If that file were
absent or unloadable under the daemon's repo-root, no directory would be
canonical, every `profiles.yaml` launch directory would be a writable seat
and the guard would protect nothing. INFRA-406 made this a **non-gating**
diagnostic on purpose — `profiles.stored_login_config_finding`
(`src/hermes_orchestrator/profiles.py:398`), journalled once per daemon
start as `account_stores.config_finding` and printed by
`account-switch audit-stores`, with `clears_with: create <path>
(config/accounts.example.yaml)`. That is main's inherited posture, not
something this lane introduces or weakens, and the file is present today.
Flagging it only so activation is not done on a host where that finding is
outstanding.

## 3. Per-operation review contract

### 3.1 `ResponseWatchdog._inspect` — classify one pane read

- **Entry point.** The daemon maintenance tick:
  `cli.py:4477` `build_response_watchdog(...)` → `watchdog.tick()` →
  `_process_row` (`response_watchdog.py:990`) → `_inspect` (`:1102`). Tests
  drive `ResponseWatchdog` composed the same way, with a fake cmux port and
  a real `ProfileCapacityEvidence` over a real database.
- **State change and side effects.** One `cmux` pane read at most. On a
  positively classified limit, ONE transaction writes the
  `profile_capacity_observations` row (in the family's own dimension) and
  the `response_watchdog` `limit` event together (`_record_limit`, `:1394`);
  the event payload carries the seat snapshot, the `account_epoch` and
  `banner_resets_at`. On anything else, one `uncertain` event plus one
  operator decision (`_record_uncertain`, `:1291`). No external effect.
- **Identity and revision checks.** The delivery's own event count as of
  the read (`_snapshot_stale`), plus the seat snapshot re-read inside the
  commit: cell id, session id, worker generation, profile alias and account
  epoch. Never a timestamp and never "the currently open row". A cell no
  longer seated by exactly this session is zero writes and no pane read.
- **Retry and recovery.** Replay of the same tick over the same pane is a
  no-op: the delivery's latest outcome is already `limit`, so the next tick
  dispatches to `_attempt_switch` instead of re-inspecting. A crash between
  the pane read and the commit loses nothing — the pane read has no effect.
  The competing writer loses the compare-and-set on the event count.
- **Refusal behavior.** `parse_seat_capacity_screen` returning `None` is
  not a refusal of the operation but a classification: it records
  `uncertain` and one decision, which the contract names as a permitted
  durable diagnostic. `CmuxError` on the read is zero writes, retried next
  tick. A footer shape present but failing the currentness proof refuses
  hard (`seat_capacity.py:589`) rather than falling through to the general
  classifier.
- **Cases tested.** Normal success (`test_infra_402_session_banner_is_a_limit_until_its_quoted_reset`,
  `..._monthly_banner_is_a_limit_with_its_reset_instant`); duplicate/replay
  (`test_infra_402_the_same_banner_in_the_same_epoch_is_one_remediation` —
  two deliveries, one remediation, then a tick that files nothing);
  stale input (`test_watchdog_treats_a_superseded_session_footer_as_historical`,
  `test_watchdog_refuses_a_session_footer_with_conflicting_reset_clock`,
  `..._wrapped_in_an_open_quotation`, `..._when_prefixed_onto_the_complete_fixture`,
  the whole `test_infra_402_a_banner_merely_mentioned_is_never_the_panes_own_limit`
  parametrization); follow-on transition (`limit → switch_intended →
  switched → nudge_intended → retry_nudged`, `INFRA_402_FULL_FLOW`).
- **Cases skipped, and why.** *Interrupted external action* — this
  operation performs none; the pane read is idempotent and the commit is
  one transaction. *Competing mutation* on `_inspect` specifically — the
  compare-and-set is the same `_snapshot_stale` predicate already covered
  by the pre-existing watchdog concurrency tests on main; the lane changes
  what is classified, not how it commits.

### 3.2 `profiles.own_capacity_refusal` / `ProfilePool._own_durable_cap_refusal` — admit or refuse one alias

- **Entry point.** `capacity_admission_refusal` (`profiles.py:2118`), the
  shared predicate behind `ProfilePool.acquire`,
  `reserve_replacement`, and `account_switch._capacity_refusal_for_destination`
  (`account_switch.py:1144`). No new caller and no new call site.
- **State change and side effects.** None — a pure read of
  `profile_capacity_observations` through `CapacityEvidencePort`.
- **Identity and revision checks.** Newest observation **by observation id**
  for the exact `(profile_alias, model)` dimension, so the result never
  depends on insertion order; the session dimension is a distinct `model`
  key (`capacity_model_for_limit_kind`, `profiles.py:1891`) and is read only
  after the base dimension would already admit.
- **Retry and recovery.** Idempotent. The session refusal clears by itself
  at the observation's own `resets_at`; a horizonless session cap clears
  only through a newer observation, and a completed switch writes exactly
  that newer observation in its bind transaction (3.4).
- **Refusal behavior.** `CapacityRefusal(kind="capped")` with the alias and
  either the exact reset instant or the "only a newer capacity observation
  clears it" text. Zero writes. Absent or already-reset session evidence is
  **not** a refusal — deliberately narrower than the base family's
  must-be-proven-fresh bar, so the lane does not turn every un-probed
  profile into a capped one.
- **Cases tested.** Normal success and its expiry
  (`test_own_capacity_refusal_session_cap_blocks_only_until_its_own_reset`);
  the masking case in both directions
  (`..._never_supersedes_a_live_weekly_cap`,
  `..._session_cap_and_its_expiry_never_clear_monthly_spend`); the linked
  alias (`test_capacity_admission_refusal_propagates_session_cap_through_linked_alias`);
  the pool's durable-cap path and its recovery
  (`test_pool_durable_cap_refusal_reports_session_cap_and_recovers_at_reset`);
  the same refusal reached identically by selector and operation
  (`tests/test_account_switch.py::test_linked_session_cap_refused_identically_by_selector_and_operation`).
- **Cases skipped, and why.** *Interrupted external action* and
  *competing mutation* — a pure read with no writes and no ordering
  dependence (newest-by-id). *Duplicate/replay* is the same read twice.

### 3.3 `ResponseWatchdog._attempt_switch` — the remediation this trigger now reaches

Not modified by this lane; stated because the lane widens what reaches it.

- **Entry point.** Same daemon tick; `_process_row` dispatches on the
  delivery's latest outcome (`response_watchdog.py:1045-1068`).
- **State change and side effects.** A write-ahead intent
  (`response_watchdog.switch_intended` on the remediation aggregate plus
  the delivery outcome) commits in ONE transaction **before**
  `AccountSwitch.execute` is called. The switch itself journals
  `account_switch.begun` / `bound` / `completed` (or `abandoned`) and
  writes exactly one credential store: the seat's own
  (`_assert_writable_seat_store`, `account_switch.py:3174`).
- **Identity and revision checks.** `remediation_id_for(cell, session,
  worker generation, source alias, observed account epoch)` — so every
  overdue delivery observed against the same capped epoch shares one
  remediation and a second delivery never opens a second switch. The
  completion is read from the seat's durable `completed:<switch_id>` epoch,
  not from the call's return value.
- **Retry and recovery.** A pending intent with a `begun` switch for this
  exact identity is **resumed**, never re-executed. A crash between
  `account_switch.completed` and the watchdog's own commit converges via
  the epoch-moved branch. `switch_abandoned` lets the very next tick try
  the next untried destination; `switch_held` (unverified rollback, or an
  expired shared deadline) is re-checked from the `account_switch` event
  log alone, with zero external effects until that log moves.
- **Refusal behavior.** No eligible destination → `capacity_wait` with a
  backoff deadline and **no** intent, re-searched unbounded once it passes.
  A proven `same_account` destination is terminally settled
  (`abandoned:<switch_id>`) rather than left as a live fence — the
  September 19 follow-up on the issue.
- **Cases tested.** `test_infra_402_the_same_banner_in_the_same_epoch_is_one_remediation`
  (duplicate/replay, follow-on transition);
  `test_session_cap_with_no_destination_keeps_recording_capacity_wait` (no
  distinct capacity: WIP preserved, no rotation claimed);
  `tests/test_infra406_interim_stored_logins.py:563` parametrized over the
  session banner (store-write identity, both families).
- **Cases skipped, and why.** The switch's own competing-mutation,
  crash-in-the-gap and rollback matrices are main's and are exercised by
  the pre-existing `tests/test_account_switch.py` and
  `tests/test_response_watchdog.py` suites, which stay green here; the lane
  adds no new state to that machine.

### 3.4 `AccountSwitch._bind` — rebind the source alias's session dimension

- **Entry point.** `AccountSwitch.execute` / `resume`
  (`account_switch.py:3918`, `:4074`) → `_bind` (`:7581`), reached from the
  watchdog remediation above and from `account-switch` CLI subcommands.
- **State change and side effects.** Inside the existing bind transaction,
  one additional `profile_capacity_observations` insert: an `available`
  observation for the source alias's `"fable:session"` dimension, keyed to
  `now`, `source='operator_attestation'`, with a detail string naming the
  switch id and both aliases. Same connection as the `account_switch.bound`
  event, so the link and the rebind are never observed apart.
- **Identity and revision checks.** The switch's own `SwitchIdentity`
  (source alias, destination alias, destination kind) and the switch id;
  the row is newer than any pre-switch session row by `observed_at` and by
  observation id, which is the dimension's own newest-wins contract.
- **Retry and recovery.** Bind replay after completion writes no duplicate
  (`tests/test_account_switch.py::test_bind_replay_after_completion_writes_no_duplicate_session_row`).
  It never fabricates an `available` verdict for the destination account: a
  genuine destination-account session cap lives on the destination alias's
  own session row and keeps refusing both aliases through the unmodified
  link-following (`..._destination_account_session_capped_after_bind_still_refuses_both_aliases`).
- **Refusal behavior.** Unchanged — the bind's existing refusals (including
  `canonical_store_protected` on any store write) all still apply; this
  insert adds no new refusal and is not reachable unless the bind itself
  commits.
- **Cases tested.** Normal success
  (`test_bind_rebinds_source_session_cap_admits_both_aliases_immediately`);
  duplicate/replay (above); follow-on transition (the destination-capped
  case above).
- **Cases skipped, and why.** *Stale input* — the insert is not
  conditioned on any caller-supplied revision; it writes a new fact whose
  authority is the bind that contains it. *Competing mutation* — a second
  writer would append a second row to the same dimension, which
  newest-by-id resolves identically; there is no update to lose.

### 3.5 `provider-probe --fable-capacity` — the bounded CLI probe

- **Entry point.** `cli.py:12458` `_provider_probe`, the real
  `hermes_orchestrator.cli.main` argv path. The lane's tests drive that
  entry point with a faked `subprocess.run` (both the auth-status probe and
  the capacity probe use it) and a frozen clock — never
  `parse_fable_capacity` or the write path directly.
- **State change and side effects.** One transaction, one
  `profile_capacity_observations` insert. `available` results keep the
  pre-existing literal `model='fable'` insert; capped results now route
  through `cells.record_provider_limit_observation` (`cells.py:1747`) and
  therefore through `capacity_model_for_limit_kind`, so a session result
  lands in `"fable:session"` and the base families land exactly where they
  always did. One bounded subprocess per probe; no other external effect.
- **Identity and revision checks.** The route/alias name and the frozen
  `observed_at`; the dimension key is derived from the classified
  `limit_kind`, never from the caller.
- **Retry and recovery.** Append-only: a replay appends another row to the
  same dimension and the newest-by-id read is unchanged in meaning
  (`test_provider_probe_fable_capacity_session_replay_appends_duplicate_row`).
- **Refusal behavior.** A capped fable-family result with no resolvable
  reset raises `ValueError` in `record_provider_limit_observation` rather
  than writing a horizonless base-family cap; monthly-spend is explicitly
  horizonless and permitted. Exit code 1 on a capped result, as before.
- **Cases tested.** Normal success for all four outcomes
  (`test_provider_probe_fable_capacity_available_writes_available_row`,
  `..._weekly_fable_cap_lands_in_fable_slot`,
  `..._monthly_spend_cap_lands_in_fable_slot`,
  `..._session_result_lands_in_own_dimension`); duplicate/replay (above).
- **Cases skipped, and why.** *Interrupted external action* — the probe's
  only external effect precedes the single write, so a crash leaves no
  partial state. *Competing mutation* — append-only, no compare-and-set to
  lose. *Stale input* — the probe derives everything it writes from its own
  fresh subprocess output.

## 4. Test evidence

All runs from the worktree with
`PYTHONPATH=src /Users/josystem/hermes-orchestrator/.venv/bin/python -m pytest -q -p no:randomly`,
one process at a time, no `-n`.

| selection | result |
| --- | --- |
| `tests/test_response_watchdog.py tests/test_account_switch.py tests/test_profiles.py tests/test_seat_capacity.py tests/test_provider_routes.py tests/test_credential_renewal.py tests/test_stacked_candidates.py tests/test_cells.py` | 1022 passed |
| `tests/test_cli.py` (whole file; the merge's conflict was here) | 746 passed, 2 failed — both on the known pre-existing main list |
| `tests/test_cli.py -k "provider_probe or fable_capacity or pause or paused or resume"` | 42 passed |
| `tests/test_cli.py -k "watchdog or session_cap or banner or account_switch"` | 4 passed |
| `tests/test_infra406_interim_stored_logins.py` | 19 passed (18 before the session parametrization) |

Pre-existing failures carried, not caused by this lane:
`test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`,
`test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`.

`ruff check` passes on every changed `src/` and `tests/` file. No existing
file was reformatted.

## 5. Caveats for the reviewer

1. **The lane carries INFRA-402's banner half** (`317360f5`, `1f156a85`),
   which is not on main — see §1. Review the banner-recognition surface as
   part of this candidate.
2. **The new trigger is intentional.** §2 answers the previous lead's open
   question: a session banner does now reach `_attempt_switch`, which is
   the repair the issue asks for, and it runs on seat-private stores with
   main's unmodified write guard.
3. **`accounts.yaml` is configuration, not code.** The seat-private
   guarantee depends on that file being present and loadable under the
   daemon's `--repo-root`. It is today. The daemon's own non-gating
   `account_stores.config_finding` and `account-switch audit-stores` are
   the supported way to confirm it before activation.
4. **With no distinct account capacity nothing rotates.** A session cap
   with no eligible destination records `capacity_wait` and preserves WIP;
   it does not claim a rotation occurred
   (`test_session_cap_with_no_destination_keeps_recording_capacity_wait`).
5. **The one-hour clamp is a policy choice.** `SESSION_CAP_FALLBACK = 1h`
   and `SESSION_WINDOW_MAX = 5h` (`provider_routes.py:645-648`) are the
   lane's stated numbers for "the quoted reset is stale" and "how far
   ahead a real session reset can be". (A banner quoting nothing usable
   gets no horizon at all — see D1.) They are deliberately short: a clamp that is too long
   is the INFRA-370 regression again. The cost of one that is too short is
   **not** "one extra probe" as this section originally said — the
   critique of `75c6fe15` corrected it: a cap row that expires while the
   real session window still runs makes the alias admissible as a switch
   destination again, so the cost is a switch onto a still-capped account,
   a new banner and another switch — bounded churn, one cycle per hour per
   seat. See D1 below for the decision that follows from that.

## 6. Critique (`75c6fe15`) disposition

Pre-submission critique: `artifacts/agent-orchestration/infra382-critique-75c6fe15.md`
(F1 Blocker, F2–F5 Major, F6–F15, D1/D2). Disposition, in full:

### Applied in this round

| id | change |
| --- | --- |
| **F1** (Blocker) | `seat_capacity._complete_input_box_at` + its call in `_footer_superseded`, checked **before** the generic `_CHROME_LINE` rule exactly as the bypass line already is. A complete later input box — rule / composer row / rule — is newer work, so a control message quoting a capped pane with the seat's own healthy input box rendered below it is no longer accepted as the pane's own outcome. Every row of that box matches `_CHROME_LINE` individually, which is why only the whole three-row shape can see it. Tests: `test_session_footer_refuses_when_a_live_input_box_follows_it` (column-zero and 2sp-indented quotations, the critique's FP2b/FP2d) and the positive control `test_session_footer_still_classifies_with_its_own_trailing_rule`. The captured fixture still classifies `session` — a real footer's own box is lines +0..+2 and never appears in its `trailing`. |
| **F2** (Major) | `claude.LIMIT_APOSTROPHE_CLASS` is now the ONE definition of the accepted apostrophe forms; `_LIMIT_PREFIX` and `seat_capacity._SESSION_NATIVE_OUTCOME_LINE` both build on it. The raw-string `['\u2019]` had matched the literal characters of the escape sequence and missed U+2019 itself. Test: `test_session_native_outcome_accepts_exactly_the_two_apostrophes` (ASCII and U+2019 classify; `You2ve`/`Youuve` do not). |
| **F3 / F4(a)** (Major) | `AND model = 'fable'` on both model-unfiltered `profile_capacity_observations` queries in `failed_launch_reseat.py` (the replacement-eligibility gate and the incumbent's `capped_until`), matching every other reader of that table. Tests: `test_session_capacity_row_never_proves_replacement_eligibility` (a `fable:session` `available` row — exactly the shape `AccountSwitch._bind` leaves on a switch source — refuses `REPLACEMENT_INELIGIBLE`; restoring the base row is the only difference and admits it) and `test_capped_until_ignores_a_newer_session_capacity_row` (a session row newer on BOTH ordering keys does not become `capped_until` or the pool cooldown). Both verified to fail with the filters removed. |
| **F4(b) = D2** | See the decision below. |
| **F5** (Major) | `_COMPOSER_LINE = re.compile(r"^❯")` replaces the exact-emptiness test in `_footer_indices`. Test: `test_session_footer_classifies_whatever_the_composer_holds`. |
| **F6** | `parse_fable_capacity`'s docstring now says a session cap takes `session_reset_horizon`, which is what the code does. |
| **F10** | The captured fixture `tests/fixtures/watchdog/session-limit-with-agent-footer.txt` is now a third `pytest.param` in `test_watchdog_started_switch_never_writes_a_stored_login`, so the one new trigger is proved on the shape that occurs live and not only on the synthetic trailing banner. |
| **F15** | The bare `assert warning_match is not None` is deleted. |

**Fixture repair the F3/F4(a) filters exposed.**
`tests/test_failed_launch_reseat.py::_prepare_failed_launch` seeded both of
its `profile_capacity_observations` rows with `model='claude-opus-4'`. That
value is not production-shaped: the column holds the capacity FAMILY, and
every production writer writes `'fable'` or
`profiles.capacity_model_for_limit_kind(...)` — `cells.record_provider_limit_observation`
(`model="fable"` by default), `account_switch._bind` (`'fable'` /
`'fable:session'`), `cli.py`'s probe. No live row carries a provider model
id. The unfiltered queries had made the wrong literal invisible; with the
filters, 30 of that file's 58 tests failed until both literals were
corrected to `'fable'`. Fixture bug exposed, not behaviour changed.

**Unrelated pre-existing breakage, for the reviewer.**
`tests/test_failed_launch_reseat_cli.py` is at 5 failed / 1 passed with
`INCUMBENT_NOT_CAPPED`. It is **byte-identical to `origin/main`**
(`git diff origin/main -- tests/test_failed_launch_reseat_cli.py` is empty)
and its fixture hardcodes `resets_at = '2026-09-20T00:00:00+00:00'`, now two
days in the past, so the real `ProfilePool` correctly sees the weekly cap as
cleared. It is a dated fixture firing on main today, not a consequence of
F3/F4(a) (that file already used `model='fable'`) nor of D2 (with no session
row the pre-D2 fall-through returned `None` identically). Follow-up issue.

**Consequence of F5, recorded deliberately.** The `draft` case of
`test_session_footer_requires_current_empty_composer_and_matching_status`
asserted that a footer whose composer holds text refuses. That assertion
is now false by design and the test is renamed
`test_session_footer_requires_a_current_pane_and_matching_status` with
three mutations (`historical`, `missing_status`, `clock_mismatch`); the
drafted composer moved to the positive test above. The `⚠` rows below the
box, not the composer's emptiness, are what prove the footer is the TUI's
own current one.

**Not fixed by F1, and why (evidence).** The critique's FP2 (a quoted
transcript with *nothing* below it) and FP2c (the same, indented 2sp)
still classify `session`. The prescribed correction cannot reach them:
with nothing below the footer they are byte-for-byte the shape of a
genuine minimal capped pane (the critique's own case B, asserted positive
by `test_session_footer_selects_the_last_of_two_matching_footers`), and
indentation is not a discriminator either — the captured real pane indents
its own `⎿` outcome row by two spaces. Any rule that refused them would
refuse the real pane. FP2b/FP2d — the shapes that carry the decisive proof
of idleness — are fixed. Follow-up issue if a column-zero rule for the
footer's own box turns out to be safe against a real pane.

### Operator/lead decisions

- **D1 (Q3) — the 1h/5h clamp: keep both numbers for this candidate,
  for a banner that quotes a reset only.** Reviewer correction (Coordinator
  ruling: the ticket text stands): the acceptance "quoted/draft/history
  and missing-reset cases do not rotate" is kept. A session banner with
  no usable reset (no clause, unknown zone, two clauses) takes
  `_record_uncertain` in the watchdog — one operator decision, no capacity
  row, no switch — and is refused by the bounded probe, exactly as on
  main. Tests: `test_infra_382_a_session_banner_without_a_reset_time_is_uncertain`,
  `test_watchdog_session_cap_unknown_zone_is_uncertain`,
  `test_session_banner_with_no_usable_reset_gets_no_horizon`,
  `test_parse_fable_capacity_session_limit_with_no_reset_is_refused`.
  The INFRA-370 repair is unaffected: the live pane quotes its reset. For
  a banner that DOES quote a reset, `session_reset_horizon` is fail-ACTIVE:
  a stale quote takes the flat hour rather than refusing. The trade is on
  the clamp, not on the switch: a cap row that
  clears after an hour while the session window still runs costs bounded
  switch churn (Caveat 5). On the live pool the link-exclusion in
  `eligible_switch_destinations` collapses the seats to at most two
  distinct accounts, so the churn window is one candidate. **If churn is
  observed, raise `SESSION_CAP_FALLBACK`, never `SESSION_WINDOW_MAX`** —
  the window bound is what keeps a stale banner from acquiring a day-long
  horizon, and weakening it re-opens the P3/P4 defect
  `docs/operations/provider-caps.md` records.

- **D2 (Q4/F4(b)) — a session cap must NOT admit a failed-launch reseat.
  Lead's decision: removed from `_own_durable_cap_refusal`, kept in
  `capacity_admission_refusal`.** The two predicates answer different
  questions. `capacity_admission_refusal` describes "can this alias serve
  a switch right now" — a session-capped alias genuinely cannot, that
  decision is re-taken every tick, and it stays. `durable_cap_refusal` is
  a *permission gate*: `failed_launch_reseat.py:1043` refuses a reseat
  unless it reports the incumbent capped. Calling a cap that clears within
  at most five hours — and as little as one — "durable" would admit a full
  lead replacement: retiring the incumbent, staging a new seat,
  transferring the worktree lease. **A lead replacement is the wrong
  action for a cap that clears within hours; waiting is the right one.**
  Removal was chosen over a minimum-remaining-horizon gate because it is
  the simpler change and adds no second threshold to keep in sync with
  `SESSION_WINDOW_MAX`. Test:
  `test_pool_durable_cap_refusal_never_reports_a_session_cap`
  (`tests/test_profiles.py`) asserts both halves plus a weekly-Fable
  positive control.

### Deferred to follow-up issues

- **F7** — `_classify_pre_footer_lines` and `parse_seat_capacity_screen`'s
  own loop are two state machines over one grammar; extract a single
  generator yielding `(raw, line, in_fence, in_block, sticky)`.
- **F8** — `_BANNER_RESET_PATTERN` and `_CAPACITY_RESET_PATTERN` are two
  regexes for one `resets H:MM(am|pm) (Zone)` clause; collapse to one and
  let `parse_limit_reset` reject a minutes-less match itself.
- **F9** — `SESSION_CAP_FALLBACK` and `cells._cap_cooldown`'s bare
  `timedelta(hours=1)` are one policy number written twice; import it.
- **F11** — `capacity_wait` records a fixed string with no per-alias
  reason and no clearing command; put the `CapacityRefusal.text` values
  `_capacity_refusal` already computes into the event's `extra`.
- **F12** — the dashboard capacity panel filters `model = 'fable'`, so the
  new session dimension is invisible to the operator; surface it as a
  second fact or union the two dimensions into one `CapacityFact`.
- **F13** — `ResponseWatchdog.tick()` has no per-row exception boundary,
  so an alias missing from `config/profiles.yaml` raises an untyped
  `ValueError` that aborts the whole tick; wrap `_process_row` or refuse
  typed.
- **F14** — the pre-footer classifier's top-lock, nested-native-marker and
  nested-`>`-inside-sticky rules are justified in prose rather than by a
  captured pane; keep what a real pane demonstrates and drop the rest,
  against a fresh capture.
