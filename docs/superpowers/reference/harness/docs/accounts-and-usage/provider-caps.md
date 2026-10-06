# Provider caps: classification, recording, and recovery

Canonical terms: "lead" below is the current-code name for the canonical
Builder Role (a Fable-backed Claude Code lead); `rotate-lead` replaces a
Seat's occupant, it does not change the Builder Role's authority contract.
See `docs/superpowers/specs/2026-09-08-harness-canonical-contract.md`
Section 3 (Roles) and Section 14 (projection table).

Harness distinguishes three Claude subscription-limit families, decided by
one classifier (`hermes_orchestrator.claude.classify_limit_text`) that only
matches the exact authoritative surface wording:

| family | example surface text | durable record | clears when |
|--------|----------------------|----------------|-------------|
| `fable` | `You've hit your Fable 5 limit` | `profile_capacity_observations` row `capped`, `limit_kind=fable`, weekly worst-case `resets_at` unless the provider names a clock | the horizon passes or a newer observation |
| `session` | `You've hit your session limit · resets 3pm (…)`, as the pane's own trailing banner or as the native auto-continue footer | managed stream and rotation sweep: no capacity row, the profile lease cools down for one hour. Response watchdog and bounded probe: `profile_capacity_observations` row `capped`, `limit_kind=session`, under its OWN `<model>:session` capacity dimension (never the plain `<model>` slot `fable`/`monthly_spend` share), `resets_at` = the quoted reset clamped to the session window. A session banner that quotes no usable reset is NOT a cap here: the watchdog records `uncertain` (one operator decision, no row, no switch) and the probe refuses it | the flat hour (stream); the quoted reset when it is within the session window, else one flat hour (watchdog/probe) — independently of any active weekly-Fable or monthly-spend cap on the same profile (see "Interaction with the other families") |
| `monthly_spend` | `You've hit your monthly spend limit · your session limit resets 12:20am (America/Chicago) · /usage-credits …` | row `capped`, `limit_kind=monthly_spend`, **`resets_at` NULL** | **only** a newer authoritative provider observation |

A monthly-spend cap is a hard, account-level exhaustion that needs
operator/account action. The session-reset clock quoted in that message is
never treated as its clearance horizon, and the profile pool refuses to
reseat the profile until a newer `available` observation exists. Rate-limit
telemetry, child-agent caps, and limit language inside prompts or tool
results never classify.

`report_provider_limit` — the ingestion path both the daemon-driven stream
and the classic per-tick seat-capacity sweep call — only ever accepts
`fable` and `monthly_spend`; it raises before writing anything if handed a
`session` observation. A session cap is recorded by the response watchdog
(INFRA-382) and by the bounded `provider-probe --fable-capacity` probe,
both described below, through the same shared derivation — never by either
of `report_provider_limit`'s two older ingestion paths.

## How a cap is recorded

* **Daemon-driven leads** (`-p` stream): the `provider.limit` stream event
  runs the cap path in `ProjectCellService` (lease capped, observation
  written per family, `project_cell.handoff_required` journaled,
  machine-formed capped-seat handoff, `provider_capped` terminal wake).
  `fable`/`monthly_spend` only — see above.
* **Classic interactive seats** (INFRA-302): the daemon consumes no stream,
  so its per-tick seat-capacity sweep reads each live lead seat's own
  terminal tail. The observation is code-owned: the sweep freezes the exact
  managed seat authority (active lead binding and generation, cell row,
  profile lease, worker binding, the single live `claude` root for the
  session under the profile's own `CLAUDE_CONFIG_DIR`), reads the surface,
  re-freezes and compares, and classifies only the CURRENT outcome (never a
  quoted, fenced or superseded line). A generic `You've reached your Fable
  limit.` applies the conservative weekly cap; a provider-quoted exact reset
  wins. The observation is ingested through the same cap path the stream
  event runs, replay-safe by evidence key, and the committed cap enqueues
  the cell in the host-wide rotation FIFO. There is no caller-text report
  intent: terminal prose supplied by a caller is never capacity evidence.
  This sweep never recognizes the session family
  (`SEAT_CAPACITY_LIMIT_KINDS` deliberately omits it). Its lease-cooldown
  horizon (`ProjectCellService._cap_cooldown`, distinct from the durable
  capacity row's own `resets_at`) is the weekly worst case for `fable`,
  and the historical flat hour for `monthly_spend` — unrelated to, and
  unchanged by, the response-watchdog behaviour below.

* **Response watchdog** (INFRA-370/402 banner recognition, INFRA-382
  recording; `ResponseWatchdog.tick` → `_inspect` → `_record_limit`): the
  only automatic, continuously-running observer of a session cap (the
  bounded probe below is the other, an operator/script-invoked one-shot).
  On each tick, once a delivery's seat is proven live, `_inspect` reads
  that seat's pane once and classifies it with the same closed parser
  (`seat_capacity.parse_seat_capacity_screen`), called with the watchdog's
  own recognised set `WATCHDOG_LIMIT_KINDS` = `fable`, `monthly_spend`
  **and `session`**. That parser recognises the seat's own outcome in two
  shapes, both structurally rather than by wording:

  - the pane's trailing banner, one row or one the pane WRAPPED over two
    to four directly adjacent unmarked column-0 rows (first row
    classifies, no non-final row ends in a full stop, rows joined with a
    space, tail not parsed — so new provider copy never turns a wrapped
    banner into `uncertain`);
  - the native auto-continue FOOTER, through a bounded
    structural-currentness proof (the last footer outside every open
    quotation/fence, not superseded by newer work, paired with the newest
    applicable outcome line before it). This is the shape the live TUI
    actually renders once a session cap hits — the banner is NOT the
    pane's last line there, it sits above the composer under its own
    `⎿` marker — so it is the only path that classifies a real capped
    lead mid-session; see the TODO below. A footer shape that is present
    but fails any part of the proof is a hard refusal, never a
    fall-through to the trailing-banner classifier.

  A banner quoted in assistant prose, a diff, or a sub-agent failure sits
  under a `⏺`/`⎿` marker block or a fence, which the parser refuses.
  `_record_limit` then writes, in ONE transaction, both the durable
  `profile_capacity_observations` row (via
  `cells.record_provider_limit_observation_in`, under the session's own
  `<model>:session` dimension — see `profiles.capacity_model_for_limit_kind`)
  and the `response_watchdog` `limit` event — the latter carrying
  `banner_resets_at`, the reset instant the banner itself quoted, in UTC,
  for every family (this is where a monthly-spend banner's quoted session
  clock is durably recorded, since that row stays horizonless). Both are
  gated by a compare-and-set on the delivery's own event count AND the
  seat snapshot read before the pane read; a stale delivery or a seat that
  moved in the meantime yields zero writes.

  *Reset/freshness rule — ONE session policy*
  (`provider_routes.session_reset_horizon`, shared with the bounded probe):
  the reset clause the banner quotes (`resets 6:20pm (America/Chicago)`,
  any family, read by `provider_routes.parse_banner_reset`) is resolved as
  the next occurrence of that local clock in the named zone, in UTC. A
  session cap that quotes a reset is then a limit with a bounded horizon:
  that instant when it is within `SESSION_WINDOW_MAX` (five hours — a
  provider session window is never longer), else a flat
  `SESSION_CAP_FALLBACK` hour, the same hour
  `ProjectCellService._cap_cooldown` gives the family everywhere else. A
  STALE banner still on the pane after its own reset passed (which
  re-reads as tomorrow's occurrence, well beyond the window) takes the
  flat hour. A session banner therefore never acquires a weekly or
  day-long horizon, and there is no weekly fallback for this family
  (`FABLE_CAP_FALLBACK` is Fable-only).

  *Missing reset does not rotate* (INFRA-382 acceptance): a session
  banner quoting no reset, or an unreadable clock or zone, or two reset
  clauses, names no usable instant and is not treated as a proven cap.
  The watchdog takes its `uncertain` path — one operator decision, no
  `limit` outcome, no capacity row, no switch — exactly as `main` did
  before this lane; the bounded probe refuses it with `ValueError`.

  This REPLACES the earlier fail-closed rule from INFRA-382's corrections
  P3/P4 (`provider_routes.resolve_session_reset`, a stricter freshness
  test with a narrow midnight-rollover window, whose elapsed/ambiguous
  clocks refused to `uncertain`) for a banner that DOES quote a reset.
  Both rules exist for the same bug — a stale session clock rolling
  forward into a false ~22h "capped" row — but bounding the horizon
  solves it without refusing: the clamp records the cap, takes the
  in-place account switch, and clears on its own hour. The fail-closed
  freshness rule and its tests are deleted; the missing-reset refusal
  above is kept.

  *Interaction with the other families*: a session cap is layered
  strictly on top of the base weekly-Fable/monthly-spend check — it
  NEVER supersedes or clears either one, and the base check is not even
  read for the session dimension unless it would itself admit. So once
  the session horizon passes, admission stays refused for as long as
  either older family's own cap is still active: monthly-spend stays
  horizonless until a newer authoritative `available` observation, and
  weekly-Fable keeps its own independent horizon. A profile with no
  active base-family cap recovers exactly at its own session `resets_at`.
  Every alias the durable alias→account link groups together shares the
  same verdict (`profiles.capacity_admission_refusal`).

  *Account-switch and nudge side effects*: the `limit` outcome from one
  tick does not itself move anything. A LATER tick evaluates the current
  destinations; when at least one alias is admitted by
  `ProfilePool.eligible_switch_destinations`, that tick commits a durable
  `switch_intended` write-ahead intent and then drives
  `account_switch.AccountSwitch` in place on the SAME seat (never a
  cmux-visible takeover — contrast the rotation-based recovery below),
  and once the switch completes, nudges exactly one retry of the
  outstanding, still-unprocessed packet under its own write-ahead claim.
  When no destination currently has capacity, the tick instead journals a
  bounded `capacity_wait` outcome with no intent and no external effect
  at all — the capped seat's WIP is preserved untouched and the
  destination search simply re-runs on a later tick; no rotation is
  claimed to have happened.

  *Fail-closed uncertain path*: a banner or footer that is quoted inside
  an open composer/assistant draft or a fence, wraps a historical or
  superseded outcome, or whose native session-outcome line names a reset
  clock that conflicts with the footer's own, refuses to the SAME
  `uncertain` outcome the classifier already used for unrelated pane
  content. A missing or ambiguous RESET no longer refuses — it is a
  recognised cap with the flat-hour horizon above. An `uncertain` outcome
  makes zero capacity, switch, or nudge writes; it raises exactly one
  operator decision, which is informational only (it never holds dispatch,
  activation or targeting — every other pending decision category still
  does), and stays fail-closed until
  `ResponseWatchdog.rearm_after_decision` consumes that decision.

  **TODO (INFRA-402 follow-up, blocked on a real captured pane excerpt):** the
  realistic live shape -- a working lead capped mid-session -- is NOT
  classified by the TRAILING-BANNER path (only by the native-footer proof
  above, which is why that proof is kept), because every `⏺`/`⎿` block
  stays open ("sticky") until the next marker, so any pane with an assistant
  bullet above the banner refuses. The
  watchdog tests render the assistant reply without its `⏺` bullet and so do
  not cover it. From the pre-submission critique's probe matrix (main / branch
  default / branch watchdog):

  | pane | main | default | watchdog |
  |------|------|---------|----------|
  | a1 `⏺ <earlier reply>` / blank / banner / input-box chrome | None | None | None |
  | a3 `⏺ <banner>`; a4 `  ⎿  <banner>`; a5 `⏺ API Error: <banner>` | None | None | None |
  | e80r/e120r wrapped banner after a `⏺` reply + blank | None | None | None |

  The proposed relaxation (a blank line closes an assistant-marker block for
  the watchdog call, keeping the live composer `❯` sticky) must be checked
  against a real capped pane first; do not guess the rendering.

* **Bounded probe**: `provider-probe --route <alias> --fable-capacity`
  records the probe's own observation, through the SAME shared
  `cells.record_provider_limit_observation` derivation the response
  watchdog uses. `CAPACITY_OK` writes `available` (this is the supported
  way a monthly-spend cap clears); the monthly-spend message writes the
  horizonless hard cap again; and a classified session result lands in
  its own `<model>:session` dimension with the SAME clamped horizon the
  watchdog uses (`session_reset_horizon`); a session result with no
  usable reset is refused, as the watchdog records it `uncertain` — so a
  session cap is observed by BOTH the
  response watchdog and this
  bounded, operator/script-invoked probe, never by either of
  `report_provider_limit`'s two older ingestion paths.

## Recovery of a capped incumbent

Two independent recovery mechanisms exist, for two different seat kinds and
cap families; neither reuses the other's cooldown or transfer machinery.

**Classic seat rotation** (`lead_rotation.py`, `fable`/`monthly_spend` only,
driven by the sweep or the daemon-stream path above): rotation is driven by
the daemon's single worker from the host-wide `rotation_queue`
(`rotate-lead --cell <id>` re-drives the same item). The replacement is a
visible takeover: it is staged as a managed cmux seat beside the still-active
incumbent, proven (live pid, registered channel, pinned trust), and only then
are the cell, profile lease, worker binding and cmux seats transferred in one
transaction; the incumbent's panel is closed after that commit. When the
incumbent is durably provider-capped (newest `project_cell.handoff_required`
reason is `subscription_limit…` for that exact session) and its bound issue
lane is dirty, rotation first takes the custodian's mechanical WIP checkpoint
(`git add -A`, WIP commit, push, recorded on the worktree lease) and journals
`lead_rotation.capped_lane_checkpointed`, then re-measures the lane. No model
is involved. Any other dirty lane keeps the existing refusal, and a failed
checkpoint refuses with its reason. Replacement selection then fails closed
on current capacity evidence exactly as before. This path still
intentionally uses the flat-hour/weekly-worst-case lease cooldown described
above for a horizonless `fable`/`monthly_spend` observation — it is
unrelated to, and unaffected by, the response-watchdog session-cap contract.

**Response-watchdog session-cap recovery** (INFRA-382; see "How a cap is
recorded" above): recovery is in-place, never a cmux takeover — the SAME
seat's account is switched under `account_switch.AccountSwitch` once a
distinct destination alias currently has capacity, keyed by the exact seat
identity plus the source account epoch the cap was observed on, so a second
delivery sharing that epoch never opens a second switch.

`ProfilePool.eligible_switch_destinations` always excludes the source
alias itself (and its linked aliases), so the source's OWN `resets_at`
horizon passing never by itself makes it an eligible destination. With no
distinct-account capacity available, every due tick still routes to
`_attempt_switch` and finds nothing to switch to: it records another
bounded `capacity_wait` (no intent, no external effect) and the
destination search simply re-runs on the next due tick — unbounded,
exactly as many times as it takes — until a genuinely distinct alias is
admitted. The seat, its WIP, and its conversation are preserved untouched
throughout; no rotation is claimed to have happened.

The outstanding packet is retried (nudged) BY THE WATCHDOG only once an
in-place switch to a distinct destination actually completes. Passing the
session's own `resets_at` horizon while no distinct destination exists
does **not**, by itself, produce a nudge, a switch intent, or any other
transition — the watchdog keeps recording `capacity_wait` and re-attempting
a switch on each due tick. Recovery in that case comes from outside the
watchdog entirely: the provider's own auto-continue past the session's
reset, or an operator action — never a rotation (classic seat rotation is
`fable`/`monthly_spend` only, see above, and is not a mechanism this
family uses).
