# INFRA-457: rotate a lead's session without rotating its credentials

## Outcome

An operator can now request a SESSION-only rotation (fresh context, same
credentials) or an ACCOUNT-only rotation (same session lineage, different
profile) with one explicit command each, before `submit-handoff` +
`rotate-lead`. Doing both remains possible (submit a handoff without any
`request-rotation` call, or `--kind account` after a session rotation
already completed) but is never required, and is never the accidental
default a bare `submit-handoff` used to fall into.

## The gap this closes

`ProjectCellService._derive_rotation_kind` already classified a handoff
episode's cause into `"session"` or `"account"` from the newest
`project_cell.handoff_required` event's `reason`. Every WRITER of that
event was code-owned (the context monitor's `context_rotation`/
`context_error`, the daemon's stall remedy via `request_checkpoint`, and
`report_provider_limit`'s `subscription_limit` observations) — no CLI
command let an *operator* choose which branch a rotation about to start
would take. An operator's `submit-handoff` + `rotate-lead`, run with no
preceding `request_checkpoint` call, always hit the "no event at all"
branch, which conservatively defaults to `"account"` — reseating onto a
different profile even when the operator's intent (per the issue) was
purely a fresh session on the SAME, already-correct account.

Separately, `_require_handoff` capped the incumbent's `profile_leases`
row (state `"capped"` + a cooldown) for EVERY reason, including
session-kind ones (`"context_rotation"`, a stall remedy's
`"stall:..."`). A session rotation keeps the same profile; capping it is
a false credential-side signal with no basis — the profile is not
capacity-exhausted, only the session is stale.

## Search for an existing pattern (review-contract §5)

Searched `src/hermes_orchestrator/cells.py`, `lead_rotation.py`,
`profiles.py` and `cli.py` for:

- **A reason → kind classifier.** Found exactly one:
  `ProjectCellService._derive_rotation_kind`, reading the newest
  `project_cell.handoff_required` event. No second classifier exists
  anywhere (grepped `RotationKind` — 5 hits total, all in `cells.py`
  before this change: the `Literal` definition, the one derivation
  method, and three call sites). **Extended it** (factored the
  reason→kind mapping out into `_rotation_kind_for_reason`, reused by
  both the derivation and the new capping decision) rather than adding
  a second mapping.
- **A durable "ask the incumbent to hand off" write.** Found exactly
  one: `request_checkpoint` (→ `_require_handoff`), the same call the
  daemon's stall remedy (`lead_rotation.py:1237`,
  `"stall:{diagnosis.reason}"`) and the context monitor
  (`cells.py`, `"context_rotation"`/`"context_error"`) already use.
  **Reused it exactly** — `request_rotation` composes a reason string
  and calls `request_checkpoint`; it does not touch `project_cells` or
  `profile_leases` directly, open its own transaction, or duplicate the
  event-append/wake logic `_require_handoff` already owns.
- **A profile-retention reservation for "same profile, fresh session".**
  Found exactly one: `ProfilePool.reserve_context_only`, already wired
  into `prepare_takeover`'s `kind == "session"` branch. Untouched.
- **A "which kind is this" reporter.** None existed. Added one thin
  public accessor, `ProjectCellService.rotation_kind` (a passthrough to
  the already-private `_derive_rotation_kind`) and a matching
  passthrough on `LeadRotation.rotation_kind`, rather than exposing the
  private method directly across the module boundary or duplicating the
  query in `cli.py`.
- **A marker reason for an operator-authored account request.** The
  existing `"lead_rotation:"` prefix is documented (in
  `_derive_rotation_kind`'s own docstring, pre-existing) as
  `_request_fresh_handoff`'s OWN internal resubmission bookkeeping —
  reusing it for an operator's explicit choice would conflate two
  different causes with one string, so a second, self-describing marker
  (`_OPERATOR_ACCOUNT_ROTATION_REASON = "operator_account_rotation"`)
  was added next to the existing `_PROVIDER_LIMIT_HANDOFF_REASON`
  constant it already sits beside — one more literal in the same small,
  already-established family, not a new mechanism.
- **An identity-bound compare-and-set for a durable mutation.** A
  critique round on the first candidate (9d9e85b0) found
  `_require_handoff`'s CAS bound only `cell_id` — an operator's
  session-scoped request could silently land on a DIFFERENT session if
  the cell rotated between observation and the write. Searched for the
  existing pattern rather than inventing one: found exactly one,
  `report_provider_limit`'s own `WHERE cell_id = ? AND session_id = ?
  AND profile_alias = ?` CAS (re-proven a second time inside its own
  transaction, exactly where a race would land). **Mirrored it** —
  `_require_handoff` gained one optional `expected_session_id` keyword
  that, when given, adds `AND session_id = ?` to the SAME UPDATE
  statement (no second UPDATE, no new table) and re-derives the failure
  cause from the row the CAS just failed against, inside the SAME
  transaction `report_provider_limit`'s own re-validation uses. No
  `profile_alias` binding was added: a rotation always moves
  `session_id` and `profile_alias` together (`_finalize_transfer`
  commits both atomically), so binding `session_id` alone already
  detects every case `profile_alias` would have caught, and the
  operator's own observation is a session id, never a profile alias, so
  a second binding would need a value nothing supplies.
- **A typed, branchable refusal shape.** Grepped existing refusal
  classes for a precedent to reuse rather than a bare string: found
  `RotationBlocked` (a `RuntimeError`, used for the seat-transfer
  refusals `prepare_takeover`/`rotate` raise — a different family of
  cause, and catching it broadly elsewhere in the codebase makes it the
  wrong parent for a NEW, narrowly-scoped refusal) and
  `ReseatRefused`/`reason_code` (`failed_launch_reseat.py`, surfaced by
  the CLI as a structured `{"refused": ..., "detail": ...}` payload —
  the closest existing shape to "typed reason, zero writes, CLI reports
  it structured"). Followed `ReseatRefused`'s shape rather than
  `RotationBlocked`'s: a small `RotationRequestRefused(ValueError)`
  base with a `reason` class attribute, so the CLI's existing
  `except ValueError` keeps catching every `request_rotation` refusal
  unchanged, while a new, earlier `except RotationRequestRefused`
  attaches the structured `reason` code the two new subclasses
  (`StaleRotationSession`, `RotationAlreadyInFlight`) carry.

No new table, no new state field, no new poll/retry loop, no second
rotation engine. `lead_rotation.py`'s rotation state machine (claim
attempts, staged takeover, the 15 `RotationReport` construction sites)
is untouched except for the one new `rotation_kind` passthrough method,
added before `rotate` rather than threaded through every report site —
the kind is reported by a read-only snapshot query in the CLI, not a new
`RotationReport` field, so no existing caller of `RotationReport`
(`dataclasses.asdict`, the daemon's own continuation path, or the test
fakes in `tests/test_cli.py::_install_fake_lead_rotation`) needed to
change shape. (`_install_fake_lead_rotation`'s `_FakeLeadRotation` did
need one new no-op `rotation_kind` method, since `rotate-lead`'s CLI
handler now calls it before `rotate()` on every invocation — the fake
returns `"account"`, matching the legacy default every test using it
already implicitly assumes.)

## Per-operation statement (review-contract §1)

### `ProjectCellService.request_rotation(cell_id, kind, reason=None, *, session_id=None)` — new

- **Entry point.** The real CLI command `request-rotation --cell <id>
  --kind session|account --session <observed-session> [--reason ...]`
  (`--session` required), dispatched in `cli.py`'s `_request_rotation`,
  which composes the same one-shot `ProjectCellService` `rotate-lead`
  itself builds (`_open_rotation_collaborators`) — no parallel cell
  service.
- **State change and side effects.** Delegates entirely to
  `request_checkpoint` → `_require_handoff`: one transaction transitions
  `project_cells.state` to `handoff_required` (compare-and-set on
  `cell_id`, `session_id` — see Identity checks — `AND state !=
  'handoff_required'`) and appends one `project_cell.handoff_required`
  event carrying the composed reason; for `kind="account"` (or any other
  reason that derives `"account"`) the SAME transaction caps
  `profile_leases`; for `kind="session"` neither the lease UPDATE nor
  `ProfilePool.set_cooldown` runs. If a handoff service is configured,
  `request_checkpoint` also journals a `handoff_requests` row and its
  terminal wake — unchanged, pre-existing behavior this issue does not
  touch.
- **Identity checks.** `session_id` (the CLI's required `--session`,
  the operator's OBSERVED live session) binds the mutation to that EXACT
  session — mirroring `report_provider_limit`'s own
  `cell_id`+`session_id`(+`profile_alias`) compare-and-set — proven
  TWICE: once as a cheap pre-check in `request_checkpoint` (before any
  transaction opens), and again inside `_require_handoff`'s own
  transaction's CAS, so a rotation that lands in the gap between those
  two reads is still caught, typed, with zero writes. Without
  `session_id` (every automatic caller) the identity check is skipped
  entirely and behavior is byte-for-byte what it was before this round.
- **Retry / recovery.** A repeat call while the cell is already
  `handoff_required` FOR THE SAME session now raises
  `RotationAlreadyInFlight` (typed, zero writes, names the in-flight
  kind) instead of the generic non-live `False` — see Refusal behavior.
  Automatic callers (no `session_id`) keep the pre-existing silent
  no-op (`updated.rowcount == 0` → return, nothing written). A stale
  kind-mismatched episode is not resolved by this issue (see Boundary
  below).
- **Refusal behavior.** In order of evaluation: (1) plain `ValueError`,
  zero writes, when the composed reason would not actually derive the
  requested `kind` (a pure string computation before anything else
  runs); (2) `KeyError` for an unknown cell (unchanged `_get_cell`
  behavior); (3) `StaleRotationSession` (zero writes) when the cell's
  live `session_id` does not match the observed one; (4)
  `RotationAlreadyInFlight` (zero writes) when the cell is already
  `handoff_required` for that same session, naming the in-flight kind
  and the supported next step (submit-handoff, then rotate-lead); (5)
  plain `False`, zero writes, for any OTHER non-live state. (3) and (4)
  both subclass `RotationRequestRefused(ValueError)` and carry a
  `.reason` code (`"stale_session"` / `"already_in_flight"`); the CLI
  catches that subclass first and adds `"reason"` to the JSON payload,
  falling through to the generic `except ValueError` (message only) for
  case (1). Every refusal returns exit code 1 with zero writes.

### `_require_handoff` — capping now conditional on the derived kind, CAS now identity-bound

- **Entry point.** Unchanged: `request_checkpoint`,
  `report_provider_limit`'s own independent capping path is untouched
  (it never calls `_require_handoff`), and the context monitor's direct
  call (`cells.py`, `decision.state == "rotate_now"`) — none of these
  pass `expected_session_id`, so their CAS and no-op-on-conflict
  behavior is byte-for-byte unchanged.
- **State change.** One transaction, as before. The NEW branch: the
  `profile_leases` UPDATE, the fable/monthly-spend capacity-observation
  insert, and the post-transaction `ProfilePool.set_cooldown` call all
  run only when `_rotation_kind_for_reason(reason) != "session"`. The
  `project_cells` transition and the `project_cell.handoff_required`
  event append are unconditional, exactly as before — a session
  rotation still needs the SAME durable evidence `prepare_takeover`
  reads.
- **Identity checks.** Only `request_checkpoint`'s own
  `expected_session_id` (only ever non-`None` from `request_rotation`)
  adds `AND session_id = ?` to the CAS's `WHERE` clause. On a CAS miss
  with `expected_session_id` set, a follow-up `SELECT` inside the SAME
  transaction distinguishes "the live session differs" (raises
  `StaleRotationSession`) from "already `handoff_required` for that same
  session" (raises `RotationAlreadyInFlight`, with the kind re-derived
  from the already-committed prior episode's event) — both typed, zero
  writes, rather than the silent no-op every other caller keeps.
- **Retry / refusal.** Unchanged for `expected_session_id is None`
  (every existing automatic caller). New, typed, zero-write refusal
  paths only for the operator's identity-bound path, described above.

### `rotate-lead --json` — reports the derived kind

- **Entry point.** The existing `rotate-lead` CLI command, unchanged
  dispatch otherwise.
- **Effect.** Read-only: `rotation.rotation_kind(args.cell)` (a
  passthrough to `ProjectCellService.rotation_kind` →
  `_derive_rotation_kind`, the SAME query `prepare_takeover` runs)
  is snapshotted BEFORE `rotation.rotate(...)` runs, so it reports
  exactly the kind that invocation's `prepare_takeover` will select from
  the same durable evidence, and cannot itself change what the rotation
  does. Added to every outcome's JSON payload (`payload["kind"] =
  kind`) — terminal or not (`awaiting_handoff`, `pending`, `queued`,
  `waiting_for_capacity`, `already_completed`, a refusal, or success) —
  since it is a property of the durable evidence at call time, not of
  which phase the rotation happened to reach.

## Applicable cases (review-contract §2)

| Case | Covered by |
| --- | --- |
| Normal success (session) | `test_request_rotation_kind_session_derives_session_kind_uncapped` (test_lead_rotation.py), `test_request_rotation_kind_session_leaves_the_lease_uncapped` (test_cli.py, real CLI entry point end to end through `rotate-lead --json`) |
| Normal success (account) | `test_request_rotation_kind_account_derives_account_kind` (test_lead_rotation.py), `test_request_rotation_kind_account_caps_the_lease_and_rotate_lead_reports_it` (test_cli.py) |
| No-event default unchanged | Pre-existing `test_rotate_lead_selects_the_only_available_profile...` and siblings (unmodified, still green) exercise `_seed_rotation_cell_state`'s no-event `"account"` default end to end |
| Stale / contradictory input | `test_request_rotation_refuses_a_session_reason_colliding_with_account` — typed `ValueError`, zero writes (cell row and lease row byte-identical before/after) |
| Refusal behavior (unknown cell) | `test_request_rotation_refuses_an_unknown_cell_with_zero_writes` — through the real CLI, zero events written |
| Refusal behavior (cmux unconfigured) | `test_request_rotation_requires_cmux_configured` — mirrors `rotate-lead`'s own precondition |
| Side-effect regression guard | `test_context_rotation_cause_leaves_the_incumbent_lease_uncapped` — proves the code-owned context-monitor path (not just the new CLI command) stopped capping a session-kind reason |
| Stale identity (competing mutation, observed vs. live) | `test_request_rotation_refuses_a_stale_session_with_zero_writes` (test_cli.py, real CLI) and `test_request_rotation_refuses_a_stale_observed_session` (test_lead_rotation.py, service level, asserting the typed exception's `.cell_id`/`.expected_session_id`/`.actual_session_id`) — a `--session` that does not name the cell's live session refuses `StaleRotationSession`, zero writes, both the row and the lease byte-identical before/after |
| Follow-on lifecycle transition / in-flight episode | `test_request_rotation_gives_a_distinct_reason_for_an_in_flight_episode` (test_cli.py, real CLI, a second request with a DIFFERENT requested kind still names the FIRST request's in-flight kind) and `test_request_rotation_refuses_an_already_in_flight_episode` (test_lead_rotation.py) — `RotationAlreadyInFlight` names the in-flight kind and the supported completion path (submit-handoff, then rotate-lead), zero additional writes |

**Skipped, and why:** interrupted external action — `request_rotation`
performs one durable write and returns; there is no follow-on effect to
interrupt (the handoff service's `request` call, when configured, is the
SAME optional best-effort notify every other `request_checkpoint` caller
already accepts without a crash-recovery test). The competing-mutation
case that was originally skipped here (two connections racing
`request_rotation` for the SAME cell) was the critique finding this round
fixes — it is no longer skipped: `_require_handoff`'s CAS now binds
`session_id` too when `request_rotation` supplies it, re-proven inside the
SAME transaction, and the two new tests above exercise the two ways that
CAS can miss (a rotated session; an already-in-flight episode) through the
real CLI entry point.

## Boundary held

- **INFRA-434** (credentials as a first-class system) and the actual
  account-switch mechanism (`account-switch`, `account_switch.py`) are
  untouched — `request_rotation`'s `kind="account"` only records intent
  through the EXISTING `reserve_replacement` branch `prepare_takeover`
  already had; no new credential-selection logic.
- **INFRA-458** (rotation resolving the live assignment) is untouched —
  `request_rotation` never touches `lead_assignments` or issue state.
- **No change to `_derive_rotation_kind`'s existing reason→kind
  mapping** for any pre-existing reason family (`subscription_limit`,
  `lead_rotation:*`, `context_rotation`/`context_error`/`stall:*`) — one
  new reason family (`operator_account_rotation`) was added alongside
  them.
- **Not resolved (explicitly out of scope): OVERRIDING an in-flight
  episode.** `request_rotation` now refuses typed
  (`RotationAlreadyInFlight`) rather than silently no-op-ing when the
  cell is already `handoff_required` (see the critique-round fix above)
  — but it still never CLEARS or REPLACES that episode's kind; the
  refusal's supported next step is completing it (submit-handoff, then
  rotate-lead), never overriding it with a second, different-kind
  request. The issue's acceptance criteria name the session path, the
  account path, and the no-event default — not resolving an in-flight
  episode of a DIFFERENT kind by force — so no clearing command was
  added. `_require_handoff`'s own silent no-op for every caller that
  does NOT bind an identity (every automatic caller) is also unchanged.
- **Not extended: `--session`-style identity binding on any OTHER
  `request_checkpoint` caller.** The daemon's stall remedy and the
  context monitor still call `request_checkpoint`/`_require_handoff`
  with no `expected_session_id` — they already hold the exact
  `ProjectCell` row they read moments earlier in the SAME code path
  (no CLI round-trip, no operator-observed staleness window), so the
  race this binding closes cannot occur for them the way it can for an
  operator typing `--session` from an earlier `status` query. Binding
  them too would be a no-op at best and a needless third parameter
  everywhere else this method is already called.

## Verification

- `uv run ruff check` on every changed `.py` file: clean, both before
  and after the critique round.
- `pytest tests/test_lead_rotation.py`: 119 passed (117 after the first
  round; 2 more new tests this round -- stale-session and in-flight
  refusal -- plus two existing kind tests extended in place to pass
  `session_id`, not counted as new).
- `pytest tests/test_cli.py -k "rotate_lead or request_rotation or
  submit_handoff"`: 34 passed (32 after the first round; 2 more new
  tests this round for the stale-session and in-flight-episode refusals
  through the real CLI; the four pre-existing `request-rotation`
  invocations updated to pass the now-required `--session`).
- `pytest tests/test_cells.py`: full suite run after the first round to
  confirm the `_require_handoff` capping-condition change did not
  regress any provider-limit / capped-seat / context-rotation coverage;
  re-run after this round since `_require_handoff`'s CAS itself changed
  shape (the identity-bound branch is new code inside it, even though
  every `test_cells.py` caller passes no `expected_session_id`).
