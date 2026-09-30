# INFRA-494 candidate notes — register rebinds the reviewer channel

Ticket: *"`reviewer-seat register --expected-generation N` for a
replacement session leaves the Reviewer channel bound to the old session
(`seat_generation_stale` until a manual `reviewer-seat rotate`)."*

Stacked on INFRA-495 at first submission (`d8bab628`, `1ba38e50`);
INFRA-495 squash-merged to main as `2e4249eb` before this candidate was
ready, so the branch was rebased onto `origin/main` (clean, no
conflicts) and no longer depends on an unmerged PR. After the pre-submit
critique below, `origin/main` had advanced again (to `2cc7f9b3`); the
branch was rebased a second time (`git rebase origin/main`, clean, no
conflicts).

## The incident, restated

`reviewer-seat register`'s worker-binding compare-and-swap
(`ReviewerSeatRegistry.register_in`) has never touched the reviewer
channel — only `reviewer-seat bind|rotate` (and the managed review lane's
own install transaction) ever call `SeatReviewerChannels.bind_seat_in`/
`rotate_seat_in`. A replacement registration therefore always needed a
follow-up `reviewer-seat rotate` before `seat_matches_channel` would let
any delivery through; until that second command ran, every delivery
refused `seat_generation_stale`, however many worker generations
happened to match by number. The live incident (2026-09-22) is exactly
that: a project's register created a new worker generation and, this
time, nobody ran the follow-up rotate — three refused deliveries and two
`coordinator_action` decisions later, a manual `reviewer-seat rotate`
cleared it.

## Pre-submit critique (on `d48b595f`) and how each finding was fixed

**F1 (HIGH): register moved the channel but not the project pair.**
`rotate_seat_in` alone is not what `reviewer-seat rotate` commits —
`ProjectTeamService.replace_reviewer_member` moves with it, in the SAME
transaction, or `review_intake.py`'s pair-readiness check
(`teams.resolve(sol_generation=channel.generation)`) refuses
`submit-review` with `member_mismatch`/`stale_member` the moment the
pair still names the channel's PRIOR identity. The first submission's
register rebind called `rotate_seat_in` directly and never touched the
pair at all, and the acceptance test stopped at `packet-fetch`, so it
never noticed.

Fixed by extracting the rotate handler's own body — the
`reviewer_seat_collision` preflight, `expected_previous = replaced if
member == replaced else None`, `rotate_seat_in`, and
`replace_reviewer_member` — into one helper,
`cli._rotate_reviewer_seat_channel_in`, used by BOTH `reviewer-seat
rotate`'s genuine-rotation branch and the register rebind, on the same
transaction. Neither entry point can now move the channel without also
converging the pair. `test_register_rebinds_a_channel_stale_at_the_coincident_generation`
is extended through a real `submit-review` call, proving the settled
verdict AND the live pair's `sol_thread_id`/`sol_generation` both land
on the new channel identity. Verified sensitive: temporarily dropping
the helper's `replace_reviewer_member` call reproduces the exact
`review_intake` refusal
(`project pair not ready or member generation stale: sol thread
'reviewer-seat:demo' is not the ready team's 'thr-codex-demo'...`) the
test now catches.

**F2 (MED): an unconditional rebind on a legacy (no-journal) channel
double-reviews.** The first submission's decision was `if bound is None
or bound.session_id != seat.session_id: rebind`. For a legacy,
pre-journal channel row (no `BoundSeat` recorded at all), a plain
SAME-session register replay would then ALWAYS rotate — bumping the
channel generation and requeuing the live Reviewer's own in-flight,
still-being-reviewed wake, for no reason.

Fixed: when `bound is None`, the decision is
`not seat_matches_channel(..., worker_generation=seat.generation,
session_id=seat.session_id)` — the ONE legacy-fallback rule every other
reader of a no-journal channel already shares (worker generation ==
channel generation). A same-session replay against such a row is
therefore recognized as already matching and writes nothing.
`test_register_replay_on_a_legacy_channel_never_rotates_or_requeues`
constructs exactly that row (a direct `UPDATE reviewer_channels`, no
`reviewer_seat.bound`/`.rotated` event) and proves a same-session
replay leaves the whole database byte-identical.

**F3 (LOW-MED): `SeatReviewerChannels` was still built eagerly.** Its
constructor calls `_configured_identity` for every configured project,
so a project with NO reviewer channel at all could newly refuse
`model_invalid`/`binding_unsupported` on a disabled or empty merger
role it never touches — a regression `register` never had before this
ticket.

Fixed: a raw, one-column `SELECT thread_id FROM reviewer_channels WHERE
project_key = ?` on the open transaction decides whether the channel is
seat-routed BEFORE `SeatReviewerChannels` (or `ProjectTeamService`) is
constructed at all; nothing merger-role-shaped is resolved otherwise.
`test_register_with_no_channel_never_resolves_the_merger_binding` proves
it by COUNTING calls to `RoleBindingsConfig.resolve` for the merger
role: `config.load_settings`'s own `roles.validate_all()` makes exactly
one such call while parsing `config/roles.yaml` (a malformed-but-still-
loadable merger binding cannot exist — `RoleBinding` validates
model/runtime/capability shape at config-parse time, so there was no way
to force `MergerBindingUnsupported`/`RoleRuntimeUnsupported` through a
real, loadable config to test this the other way); register must add no
SECOND call for a project whose channel it never examines. Verified
sensitive: forcing eager construction reproduces `['demo', 'demo']`
(two calls) against the assertion of one.

## The fix (operation contract shape, per `docs/review-contract.md`)

**Entry point.** `cli._reviewer_seat_register` (`reviewer-seat register`
— the only caller changed; `ReviewerSeatRegistry.register`/`register_in`
themselves are untouched, so the managed review lane
(`review_seat_lane.ReviewSeatRecovery._install`, which already commits
its own registration + channel + pair move in one transaction) and every
other caller of the registry class directly are unaffected).

**State change, one transaction.** `registry.register_in(...)` (the
worker-binding compare-and-swap, unchanged) followed, on the SAME
connection, by: a raw read of whether `reviewer_channels.thread_id`
already names this project's reviewer-seat cell (F3 — nothing
merger-role-shaped is resolved otherwise). When it does, read the
channel and its journaled `BoundSeat`
(`reviewer_channel_store.read_bound_seat`); rebind is needed when a
`BoundSeat` IS journaled and names a session OTHER than the one just
registered, or when none is journaled at all (a legacy, pre-journal row)
and the ACTIVE worker binding does not already match the channel by
`seat_matches_channel`'s own legacy fallback (F2). A needed rebind runs
through `cli._rotate_reviewer_seat_channel_in` (F1) — the exact shared
body `reviewer-seat rotate`'s genuine-rotation branch also runs, moving
the channel (`SeatReviewerChannels.rotate_seat_in`) AND the project
pair's reviewer member (`ProjectTeamService.replace_reviewer_member`)
together. `package_hash` is left `None`, so the rebind resolves the
currently configured merger package live, the same as a hand-run
`reviewer-seat rotate` always has (only the managed launch installer
threads a frozen `content_hash`, per INFRA-495). The pending Merger
coordinator actions a rebind cures are resolved on this same transaction
(`cure_seat_coordinator_actions_in`), exactly as for `bind`/`rotate`.
**A project with no reviewer channel yet is unchanged** — register still
only creates the seat's worker binding, and never resolves the merger
role's configuration at all in that case; the first channel bind is
still `reviewer-seat bind`, which is not this incident's shape (there is
no old session to strand a channel on before any channel exists).

**Identity and revision checks.** By exact session id and the seat's own
worker generation, never by comparing generation NUMBERS across the
worker binding and the channel when a `BoundSeat` IS journaled — the
Boundary's own text, and the literal mechanism the incident's own
hypothesis ("AO's new worker generation equalled its existing channel
generation (3/3)... the register path probably treats that as already
bound") warned against. When NO `BoundSeat` is journaled at all (a
legacy row), the decision instead defers to `seat_matches_channel`'s own
one shared legacy-fallback rule (F2), so a same-session replay against
such a row is never mistaken for a stale one either.

**Retry and recovery.** Replay (identical `(session, alias)` already
active AND the channel already naming that exact session, by whichever
rule applies) is a zero-write no-op on the channel. A crash between the
worker-binding swap and the channel-and-pair rebind cannot happen: all
of it is the same open transaction, so it commits or rolls back
together, exactly like `reviewer-seat rotate`.

**Refusal behavior.** Reusing `_rotate_reviewer_seat_channel_in` means
register now also inherits every refusal `reviewer-seat rotate`'s
genuine-rotation branch has: `SelfReviewRefused` (a strictly ADDITIVE
safety check; register alone never checked this before),
`MergerModelMismatch`, `StaleChannelError` (a competing mutation),
`SeatRuntimeUnsupported`, `ReviewerSeatCollision` (the NEW channel key
already held by another role or a development-lane cell), and the
`ProjectTeamService` family (`SolModelMismatch`, `TeamUncertain`,
`StaleTeamMember`, `TeamMemberMismatch`, `ReviewerMemberUnproven`,
`StaleTeamGeneration`) `replace_reviewer_member` can raise. All are
zero-write and roll back the worker-binding swap `register_in` already
performed on the same connection. The existing `ReviewerSeatRefused`
family (`seat_generation_stale`, `seat_occupied`, `builder_session`,
`builder_profile_shared`, `session_managed_elsewhere`,
`review_gate_missing`, `profile_unknown`, `profile_invalid`,
`seat_profile_conflict`) is unchanged — those are `register_in`'s own
checks, none of them touched. `MergerBindingUnsupported`/
`RoleRuntimeUnsupported` (construction-time) are now caught inside the
transaction (F3 moved construction inside it) rather than before it, but
still roll back everything on refusal.

**Output shape.** `channel_generation`/`channel_rebound` are added to
the JSON payload, but only when a seat-routed channel was actually
examined (`channel_generation is not None`) — a project with no channel
yet, or one still Codex-routed, keeps byte-identical output to before
INFRA-494, so every existing exact-dict-equality assertion for those
shapes needed no change. The pair (`team_generation`/`team_state`) is
NOT added to register's own output — `reviewer-seat rotate`'s payload
already reports it for a caller that wants to see it; register's own
contract stays "the seat, and whether the channel moved."

## Applicable cases (`docs/review-contract.md` §2)

| Case | Covered by |
| --- | --- |
| Normal success (fresh bind, no channel yet) | `test_register_creates_only_the_seat_binding_and_replay_writes_nothing` (channel is Codex-routed in this fixture — unaffected; still proves zero channel writes) |
| Normal success (no channel at all, merger binding never resolved) | `test_register_with_no_channel_never_resolves_the_merger_binding` (new, F3) |
| Normal success (stale, seat-routed channel, coincident generations, pair converges) | `test_register_rebinds_a_channel_stale_at_the_coincident_generation` (new, extended through `submit-review` for F1) — the exact live shape, through the real CLI |
| Duplicate or replay (journaled channel) | Same test: the identical replacement registered again is a zero-write no-op on the channel |
| Duplicate or replay (legacy, no-journal channel) | `test_register_replay_on_a_legacy_channel_never_rotates_or_requeues` (new, F2) |
| Stale input | `test_register_refuses_a_stale_replacement_with_zero_writes` — a stale `--expected-generation` refuses `seat_generation_stale` with zero writes, channel included |
| Competing mutation | Untouched — `register_in`'s own `WorkerBindings.swap_in` compare-and-swap already covers two connections racing the worker binding; `rotate_seat_in`'s/`replace_reviewer_member`'s own `StaleChannelError`/`StaleTeamMember`/`TeamUncertain` cover a racing channel or pair move (existing coverage in `reviewer_channel_store`/`project_teams` tests) |
| Follow-on lifecycle transition | `test_register_rebinds_a_channel_stale_at_the_coincident_generation`'s tail: a fresh candidate is submitted, delivered end to end (`candidate-ready` → daemon tick → `review-context` → `packet-fetch`) to the newly registered session with no `reviewer-seat rotate` in between, and settles through a real `submit-review` |

## Test-suite fallout and how it was resolved

Several pre-existing tests constructed a channel-stays-stale-behind-a-
replacement shape specifically to prove behavior this fix changes on
purpose. Each was updated, not silenced:

* `tests/test_reviewer_seat_flip.py` — three tests captured an event
  watermark (`_last_sequence`) *between* the replacement `register` call
  and the follow-up `reviewer-seat rotate`, on the assumption that the
  channel move is always the rotate command's own write. The watermark
  is now taken before `register` (which now performs that move itself);
  one test's exact event-type list was widened to include register's own
  `worker_binding.retired`/`.bound`/`reviewer_seat.registered` events
  ahead of `reviewer_seat.rotated`.
* `tests/test_duo_check.py` — two tests exist specifically to prove the
  OLD remedy (`probe_merger_seat` naming `reviewer-seat rotate` for a
  channel a replacement registration left stale). That shape can no
  longer be reached through the CLI; it is now constructed through
  `ReviewerSeatRegistry.register()` directly (the one remaining way it
  can occur — a script or REPL calling the registry, never the CLI),
  documented as such in both tests.
* `tests/test_review_lane_managed_launch.py` — `seed_pr2_shape`'s whole
  point is a channel deliberately left stale (so the managed review
  lane's package-key mismatch is the thing under test, an orthogonal
  INFRA-495 concern). Its second registration now goes through the same
  `ReviewerSeatRegistry` bypass (`_register_leaving_channel_stale`)
  instead of the CLI, for the same reason.

No test was deleted or weakened to pass; every change either follows the
watermark to where the write now actually happens, or reproduces the
now-CLI-unreachable "stale-behind-a-replacement" shape through the one
remaining path that can still produce it. The critique fixes above (F1,
F2, F3) introduced no further fallout in this file or any other suite
run.

## Scope decisions

* **No fresh `bind_seat_in` on register.** A project with no reviewer
  channel at all is left exactly as before — register still only
  creates the worker binding. The Outcome/Boundary/Acceptance text is
  entirely about a channel that already exists and already has (or
  should have) a journaled seat; inventing a first-bind-on-register
  behavior would be a second, unrequested feature with its own blast
  radius (it would need to resolve/prove a merger package before any
  operator has run `bind` even once).
* **The project pair now converges with the channel (revised after the
  critique).** The first submission left `ProjectTeamService.
  replace_reviewer_member` untouched by register, reasoning that
  delivery is proven by the channel alone. That was incomplete:
  `submit-review` is proven by the PAIR (`review_intake.py`), not the
  channel, so a register that moves the channel without the pair just
  trades one manual-rotate-required refusal for another. The pair now
  moves in the same transaction, through the shared
  `_rotate_reviewer_seat_channel_in` helper.
* **`package_hash` stays `None`.** Only the managed launch installer
  (INFRA-495) has a frozen snapshot to thread; a hand `register` has
  never had one, matching hand `bind`/`rotate` today.

## Commands

```
cd <worktree>
uv run ruff check src/hermes_orchestrator/cli.py tests/test_reviewer_seat_flip.py tests/test_review_lane_managed_launch.py tests/test_duo_check.py
uv run pytest tests/test_reviewer_seat_flip.py tests/test_review_lane_managed_launch.py tests/test_duo_check.py -q
uv run pytest tests/test_seat_reviewer_hold.py tests/test_hook_install.py tests/test_worktrees.py tests/integration/test_reviewer_flow_runtime_parity.py -q
uv run pytest tests/test_cli.py -q
```

## Caveats

* `tests/test_reviewer_seat_flip.py::test_candidate_ready_exits_one_for_a_real_seat_handoff_failure`,
  `tests/test_cli.py::test_orchestrator_workspace_ensure_reconciles_a_title_only_suffix_change`
  and `tests/test_cli.py::test_candidate_ready_still_refuses_a_genuine_mismatch_after_partial_settlement`
  fail identically on `origin/main` before this candidate's commits
  (verified by swapping `src/hermes_orchestrator/cli.py` back to the
  pre-INFRA-494 revision and re-running each in isolation) — pre-existing,
  not a regression from this change.
* `channel_generation`/`channel_rebound` are new, additive JSON fields on
  `reviewer-seat register`'s output; no existing caller of the JSON shape
  was found that would break on unknown keys (the CLI's own `_print`
  writes the dict as-is), but a strict outside consumer that rejects
  unknown fields would need to tolerate them.
* `_rotate_reviewer_seat_channel_in` is a new module-level helper in
  `cli.py`, shared by `_reviewer_seat` (the rotate action's
  genuine-rotation branch) and `_reviewer_seat_register`. The
  `already_on_seat` and `bind` branches of `_reviewer_seat` were left
  untouched (their own `reviewer_seat_collision` preflight and
  `replace_reviewer_member` call are still inline) — they are a
  different shape (predecessor-based `expected_previous`, or no prior
  channel at all) that neither the critique nor the incident asked to
  change, and touching their refusal-message construction risked
  breaking unrelated, already-passing assertions.
