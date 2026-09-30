# Reviewer seat: flip procedure, managed lane, and review gate

Canonical terms: "Merger" below is the current-code name for the canonical
Reviewer Role (Merger; Sol; Codex Merger); a settled review verdict is the
canonical Verdict. Every CLI command, table name, and event type below
keeps its current name verbatim. See
`docs/superpowers/specs/2026-09-08-harness-canonical-contract.md` Section 3
(Roles) and Section 5 (lifecycle: Verdict).

This is the Reviewer-specific companion to
`docs/operations/role-runtime-switch.md`. That short doc covers the
daemon-driven reconciler that flips a project's Merger or Builder runtime
by editing the topology and letting the daemon converge; THIS document
covers everything specific to running the Reviewer role on a Claude seat
that the reconciler and its predecessor procedures depend on: the exact,
tested command sequence that moves a project's Reviewer from a Codex
thread onto a Claude seat, the managed lane that then keeps that seat
alive without an operator, and the Ponytail review gate a Claude Reviewer
seat runs.

The procedure comes first.

## The flip procedure

This is the supported, tested procedure for moving a project's Reviewer
(the `merger` role) from its Codex thread to a Claude Code seat. It needs
no Codex App Server at any step: every command below was executed, in
this order and with these exact arguments, by
`tests/test_reviewer_seat_flip.py::test_the_runbook_command_sequence_flips_a_codex_project_end_to_end`,
which reads the `hermes-orchestrator` command blocks out of THIS section
and runs them through `hermes_orchestrator.cli.main` against a migrated
database that starts with a READY Codex channel at generation 5 and a
candidate `delivered` to it, with every Codex RPC client method patched to
raise. Change a command here and that test changes with it.

### Prerequisites

* **The active runtime generation carries migration `0128`** (`seat_packets`
  and the `HARNESS_PACKET_READY` packet kind). No migration beyond `0128` is
  needed by this procedure: `reviewer-seat register` writes only an ordinary
  `worker_bindings` row.
* **Flip every project in one edit.** Codex is permanently unavailable, so a
  project left on the `codex` merger template has no Reviewer at all: its
  candidates stay `pending` forever, `candidate submit` for it refuses
  `codex app-server unavailable`, and the daemon's Codex `MergerSession`
  fails to start on every tick (contained per project, but noisy). A
  mixed topology is supported by the router; it is simply useless while
  the Codex side cannot run.
* **One Claude Code account per role per project.** The Reviewer session
  must run on a profile alias that is not the project's Builder account.
  `register`, `bind` and `rotate` all refuse `builder_profile_shared`
  otherwise. Only alias NAMES are compared (`config/profiles.yaml`
  guarantees one config directory per alias); nothing reads a config
  directory or a credential.

### 1. Edit the topology (version 2) and restart the daemon

`config/roles.yaml` is a version-2 topology. **The version-1
`projects: <project>: merger:` override is ignored under version 2**: it
validates ("roles: valid") and the merger silently stays on Codex. The
working edit is a `kind: merger` template on `claude-code`, and each
project's merger assignment (or the `defaults:` merger) pointing at it:

    templates:
      claude-merger:
        kind: merger
        purpose: Bounded merger/reviewer on Claude Code
        runtime: claude-code
        model: claude-fable-5-1
        visible_panel: true
        role_package: bounded-merger-v1
        wake_route: none

    defaults:
      merger: claude-merger

    assignments:
      - project: <project_key>
        role: claude-merger
        required: true
        lane_role: merger

Do not set a `provider:` on the template: a Claude seat's provider is
derived (`anthropic`) and a configured one is compared against it.

```bash
hermes-orchestrator roles validate
```

**The shipped `config/roles.yaml` already carries this edit (INFRA-417)**;
landing an edited topology on the daemon's own config root uses the
standard journaled `config-adopt --path config/roles.yaml` procedure
(`docs/operations/config-adoption.md`), which also restarts the daemon
and proves the restarted read-back.

After a hand edit, **restart the daemon**. Every CLI command resolves the
topology fresh, but the daemon composes its merge flow once at start, and
only a daemon composed after the edit runs the seat tick
(`SeatReviewDriver`) for the project. Nothing later in this procedure needs a restart.

From this point a `candidate submit` for the project succeeds with exit 0
and says what happened to the handoff (`handoff_outcome`): `waiting for a
Reviewer seat` until step 3 has run, `queued behind <event>` while another
candidate holds the Reviewer, `dispatched; admission pending the
Reviewer's fetch` once the packet is out, `admitted` after the fetch. Exit
1 is reserved for a real failure.

### 2. Register the operator-launched reviewer session

Start an ordinary Claude Code session for the review work, on the
Reviewer's own profile, and note its session id. This is still how the
FIRST reviewer seat of a project is created; from then on Harness
relaunches it (see "The managed review lane" below). The seat is never
counted, offered work, or rotated by the response watchdog — it has no
`project_cells` row by design.

```bash
hermes-orchestrator reviewer-seat register \
  --project <project_key> --session <session-id> \
  --profile <profile-alias> --json
```

This writes one `worker_bindings` row under the deterministic cell id
`reviewer-seat:<project_key>` (reported as `cell_id`, with its
`generation`, 1 the first time) and no `project_cells` row, which is what
keeps it invisible to capacity, dispatch, intake offers, lead rotation and
the response watchdog. Replaying it is a no-op. Typed, zero-write
refusals: `builder_session`, `session_managed_elsewhere`,
`builder_profile_shared`, `profile_invalid`, `profile_unknown`,
`seat_occupied`, `seat_profile_conflict`, `seat_generation_stale`.

When the reviewer session is later restarted under a new session id,
register the new one with `--expected-generation <current generation>`
(a compare-and-swap that retires the old binding), then run step 3 again
with the new session and generation. Since INFRA-396 the daemon does
exactly this for you when the session is gone; do it by hand only when
you are replacing a session that is still running.

### 3. Rotate the reviewer channel onto the seat

Every live project already has a reviewer channel (its Codex thread), so
the move is **`rotate`, not `bind`**: `bind` refuses `stale_channel` for a
project that has a channel, and is only for a project with none.

```bash
hermes-orchestrator reviewer-seat rotate \
  --project <project_key> --session <session-id> \
  --expected-generation <seat-generation> --json
```

`--expected-generation` is the seat's own WORKER generation from step 2,
not the channel generation. In one transaction the command:

* moves the channel from its current `(thread, generation)` -- the Codex
  thread -- to `(reviewer-seat:<project_key>, generation + 1)`, `ready`;
* binds the merger role package at that channel key and stamps the model
  proof from it;
* makes the channel the project pair's reviewer member
  (`project_teams`), so `submit-review` is not refused "project pair not
  ready or member generation stale";
* returns every unreviewed candidate the Codex thread still held to
  `pending` (next heading);
* resolves the project's pending `seat_unbound` /
  `seat_generation_stale` Merger coordinator actions -- the ones filed
  while candidates were submitted before this step -- so nobody has to
  approve them by hand (`resolved_decisions` in the output).

All identity, collision, self-review and account checks run before the
first write, so a refusal (`seat_unbound`, `seat_generation_stale`,
`builder_profile_shared`, `self_review_refused`,
`seat_package_collision`, `channel_missing`, `stale_channel`,
`merger_model_mismatch`, `identity_mismatch`, `member_mismatch`,
`stale_member`, `stale_team`, `team_uncertain`) leaves the channel, the
pair and every wake exactly as they were. Replaying a completed rotate
writes nothing. A channel an interrupted older rotation left `replacing`,
or one whose pair re-bind never landed, is converged by running the same
command again.

#### What happens to candidates the Codex thread held

A candidate that was `delivered` to the Codex thread with no verdict (the
live `pr2-reboot` case), one `claimed` by an in-flight Codex delivery, and
one dispatched to Codex under a receipt but never admitted are each
returned to a clean `pending` inside the rotation transaction, journaled
`wake.requeued_for_seat_rotation`. The next daemon tick dispatches exactly
one packet for the head candidate to the new seat, and the seat reviews and
settles it like any other. A verdict the old binding persisted but never
settled (row still `submitted`) does not hold its candidate back: the
candidate is requeued and the new seat's `submit-review` supersedes that
row. A candidate with a settled verdict, a review or a merge settlement is
left to settlement, and so is an `admitted` one — INFRA-397: that state
means a verdict was already submitted and its settlement is in flight,
so requeueing it would race that settlement. The rotate output still
lists those as `admitted_unsettled_event_ids` so the operator sees them
(nothing is refused because of them), but they are no longer a hand
chore: the wake stays `admitted` and both settlement fences keep
refusing the retired seat's verdict zero-write, while the next daemon
tick **re-offers the candidate to the new seat for re-review** — exactly
one review packet, addressed to the live binding, whose body says *"the
previous Reviewer's verdict was submitted at a retired generation;
re-review this candidate and submit again"*. The new seat fetches it
with `packet-fetch` like any other packet and submits its own verdict at
the new generation; that submission supersedes the stale row and settles
the same event to a real merge. A settlement that is merely SLOW is
never re-offered — the re-offer fires only when the submission's
reviewed `(thread, generation)` is not the live channel's, which is the
same comparison the settlement fence refuses on — so no candidate is
ever reviewed twice at once.

#### Rotating a Reviewer mid-review: what to expect (INFRA-397)

* **Do not rotate a Reviewer whose `submit-review` is still running.**
  That comparison is read at two different times by two different
  processes, so a rotation can flip it while the old `submit-review`
  is still inside its own settlement. The re-offer therefore waits out
  the driver's existing submission grace (`settle_grace`, 60s by
  default, measured from the newest `submitted` verdict): inside that
  window the tick writes nothing. The grace makes the window small, it
  does not remove it — if the old process is still settling after it,
  the candidate can still be re-offered while that process runs, and a
  settlement already in `merging` is allowed to finish and land its
  merge. Rotate a seat you have reason to believe is done or dead,
  and when in doubt wait until `review-context` shows no pending
  packet and the wake is no longer `admitted`.
* **A re-review packet that is fetched but never answered is re-sent
  only by another rotation.** The re-offer is exactly once per
  `(wake, channel generation)`; once the packet exists in any state the
  next tick is a zero-write no-op, and an `admitted` wake has no
  redelivery pacing. If the new seat fetches the packet and then dies
  without submitting, rotate the seat again (or run the fallback
  `submit-review --event <id> --candidate-sha <sha> --thread <seat>
  --generation <new>` by hand).
* **The retired seat's own re-review packet is left open.** Each
  rotation mints a new dispatch key, so the previous generation's
  packet stays visible on the retired seat. It is inert: that seat's
  `submit-review` is refused by `check_submission_gates` on the stale
  generation before any write.

### 4. Verify

```bash
hermes-orchestrator roles status --project <project_key> --json
```

The `merger` role must read `adopted` with reason `identity matches`.

**What the `merger` row says about the seat.** For a project whose
ready reviewer channel names `reviewer-seat:<project_key>`, the row
carries a `seat` object (the human form prints it as an indented
`seat:` line under the row). A Codex- or hermes-routed project's row has
no `seat` key and is unchanged. `roles status` is a read: it writes
nothing, launches nothing and probes no process, so the seat view never
says "alive" or "dead" — only what the durable rows say.

`seat.status` uses the SAME two typed words a delivery refuses with and
`duo-check`'s Merger probe reports — `seat_unbound` and
`seat_generation_stale` — because all three read the one derivation
(`claude_merger_delivery.active_seat_ref` + `seat_not_ready_reason`),
and it prints the same remedy text `duo-check` prints
(`seat_remedies.seat_not_bound_remedy`), with the launcher name
prefixed so `clearing_command` is a line you can run as-is.
`seat.status` is one of:

| `seat.status` | Meaning | Row | Clearing command (`seat.clearing_command`) |
| --- | --- | --- | --- |
| `adopted` | The seat cell has an active worker binding and the channel generation names exactly that `(worker generation, session)` — the same `seat_matches_channel` proof every delivery uses. | `adopted` (or `drift`/`unproven`, by the identity comparison as before) | none |
| `seat_unbound` | The channel names the seat cell but no worker binding is active there. Exactly what a delivery would refuse with and what `duo-check` reports. | `stale`, reason `seat_unbound: …` | `hermes-orchestrator start-lane --project <project_key> --lane review` — it LAUNCHES a managed Reviewer (no binding, so nothing can be probed) and opts the project into managed recovery: stop any hand-launched Reviewer first. The detail carries `duo-check`'s own remedy, whose hand-run alternative is `reviewer-seat register` then `reviewer-seat rotate` |
| `seat_generation_stale` | A seat is bound, but the channel generation names a different worker generation or session (a Reviewer re-registered without a rotation). Same word and same remedy as `duo-check`. | `stale`, reason `seat_generation_stale: …` | `hermes-orchestrator reviewer-seat rotate --project <project_key> --session <bound session> --expected-generation <its worker generation>` (printed with the exact values) |
| `stale` | The seat is the exact bound one, but it has durably not taken its work for over 30 minutes (`role_reconcile.SEAT_STALE_AFTER`) and the bound session has fetched no packet in that time. Two shapes, and only these two: a LIVE OFFER — a `pending`/`claimed` wake whose dispatch receipt names a `seat_packets` row still `published`, aged from THAT packet's `created_at`; or a `stalled` wake — a turn that ended with no verdict — aged from the row's own `updated_at`. A `delivered` wake (the review in progress) never makes the seat `stale`, however long it runs. | `stale`, reason `stale: …` | Live offer: `managed: true`: `hermes-orchestrator start-lane --project <project_key> --lane review` — it probes and leaves a live MANAGED seat alone (if it reports `seat_alive`, nothing needs clearing). `managed: false`: the same command is printed, but the detail says to confirm the hand-launched seat is gone or stop it first (see below). Stalled wake: the printed `wake-deliver-administrative … --requeue-stalled --reason "<why>"` |

A non-`adopted` seat word only ever replaces a row that would have read
`adopted`; the row's reason then starts with the word and ends with
``clear with `<command>` ``.

The other fields: `session_id`, `worker_generation`, `profile_alias`
(the bound seat); `managed` (`true` only when the bound session has the
`managed_launches` row INFRA-396's automatic recovery keys on — a
hand-launched Reviewer reads `false` and is never relaunched by the
daemon); `channel_generation`, `seat_matches_channel` (the view exists
only for a `ready` channel, so there is no channel state to print);
`last_sign_of_life_at` / `_age_seconds` (the bound session's newest
`seat_packets.received_at`, i.e. its last `packet-fetch` — the one row
the seat's own process writes); `waiting_event_id` / `waiting_state` /
`waiting_age_seconds` (DISPLAY only: the oldest wake still waiting on
the seat, `delivered` included, and how long it has been in the shape it
is in now — `MAX(dispatched_at, updated_at)`, so a requeue resets it);
`decided_event_id` / `decided_age_seconds` (the wake the `stale`
decision is actually made on and the age it compares against the 30
minutes — routinely a DIFFERENT wake from the displayed one, and `null`
when nothing on the seat qualifies); and `admitted_unsettled_event_ids`
(in-flight settlements a rotation walked past — informational, see
"Rotating a Reviewer mid-review").

Neither age is ever read from `dispatched_at` alone. A dispatch receipt
outlives every requeue, and a redispatch under an unchanged dispatch key
reuses the stored `dispatched_at`, so a receipt's age is the age of a
possibly superseded offer.

`roles status`' `stale` and `wake-deliver-administrative --list-pending`'s
`stale` are different words for different things, deliberately. The
listing's `stale` is a WAKE STATE (`wake_deliveries.state = 'stalled'`):
this candidate's turn ended with no verdict and nothing will move it
until it is requeued — a statement about one candidate, true the instant
it happens. This view's `stale` is a statement about the SEAT: work has
been sitting on it for over 30 minutes with no sign of life from the
bound session. Read the listing to ask "what is stuck in the queue?" and
this view to ask "is the Reviewer taking its work?". A stalled wake is
the one input both read, which is why this view prints the listing's own
`--requeue-stalled` command for it.

What it cannot know without a probe: whether the session's process is
running. A seat that died with nothing dispatched to it reads `adopted`
until an offered wake goes unfetched for 30 minutes. A seat that died
MID-REVIEW also reads `adopted`, and keeps reading it: the seat driver
dispatches one wake at a time and a review fetches its packet once, at
the start, so the `delivered` wake of a dead seat looks exactly like a
long healthy review. `waiting_state: delivered` with a large
`waiting_age_seconds` is the only hint, and it is a hint to look at the
Reviewer's terminal, not a status.

`stale` names `start-lane --lane review` rather than a rotation because
that command runs the process probe and leaves a live MANAGED seat
alone.

It does NOT leave a live hand-launched seat alone. The probe matches the
session id in the process's argv, which a hand-run `claude` does not
carry, so beside a live `managed: false` Reviewer `start-lane` launches
a SECOND Reviewer, rotates the channel away from the working session
and opts the project into managed recovery (see "Adopting a project").
So whenever `managed` is `false` — and for `seat_unbound`, where there
is no binding to probe at all — the detail and the row's reason say:
confirm the hand-launched seat is gone or stop it first. For the two
not-ready words the detail also carries `duo-check`'s remedy, which
names the hand-run route (`reviewer-seat register` then
`reviewer-seat rotate`) with the exact values filled in.

```bash
hermes-orchestrator review-context --session <session-id> --json
```

must answer (not `session_not_reviewer`) with `thread_id`
`reviewer-seat:<project_key>` and the CHANNEL `generation` (the old
channel generation plus one). Those two values are the `--thread` and
`--generation` of every `submit-review` below.

### 5. The Reviewer loop

The reviewing session repeats this. No daemon restart, redelivery command
or Codex step is involved; the daemon's seat tick dispatches the head
pending candidate, waits while its packet is unfetched, commits the
admission once it is fetched, and settles a submitted verdict.

Run `review-context` (the same command as in step 4). `pending_packet` is
the id of the packet dispatched to this session and not yet fetched;
`null` means nothing is waiting. (A managed seat is told by its channel
and Stop-hook offer; an interim seat has neither, so this read is how it
finds its packet.)

```bash
hermes-orchestrator packet-fetch --session <session-id> --packet <packet-id>
```

prints the exact review packet and durably records the receipt. The first
line is `Harness Claude Merger contract <version>`. A second line
`Redispatch N: this packet replaces one retired before it was fetched.`
means the same candidate was dispatched again (after a rotation, for
example); it is not a second candidate.

**How the seat is told (INFRA-419).** A managed review seat (one the lane
launched) attaches the control channel like a Builder seat, so a published
packet is pushed to it as a `HARNESS_PACKET_READY` channel event: that push is
the wake. If the pushed packet is still unfetched after 90 seconds AND the
seat's Stop hook has proven it idle, the daemon types ONE line into the seat's
bound pane through the same closed-grammar route `intake-signal` uses —
`HARNESS_PACKET_READY <packet-id>`, which the role contract maps to the
`packet-fetch` command above. The daemon never types into a pane whose channel
has not registered (a startup, trust or login dialog may be showing) or whose
seat is not proven idle; it then writes nothing and tries again next tick. One
seat is typed into at most once per tick, and a typed wake counts as a turn
start until its packet is fetched, so a second packet on the same seat waits
for that seat's next Stop rather than landing in the turn the first one began.

A wake is settled only by its own delivery row reaching `announced` (which the
route writes only after cmux accepted the envelope) or by the
`seat_packet.wake_sent` event, so a replay, a later tick or a restart never
types twice, while a transient refusal — dead surface, binding not there yet,
cmux unavailable mid-send — is retried on the next tick and resolved against
the pane itself before anything is typed again. A new packet (a re-dispatch, an
INFRA-397 re-offer) gets its own wake. Nothing reads the wake to gate
`packet-fetch`.

`hermes-orchestrator wake-deliver-administrative --project <project>
--list-pending` lists every unfetched packet as `packet published, woken`,
`wake pending`, or `seat not woken: <reason>` — waiting states
`channel_not_connected`, `channel_push_settling`, `seat_not_proven_idle`, or the
last recorded refusal `no_surface_binding`, `surface_bound_to_other_session`,
`signal_refused`, `cmux_error`, `cmux_not_configured` — each with a clearing
action that is safe to run in the state it is named for:

* `channel_not_connected` or `seat_not_proven_idle`: nothing may be typed into
  that pane at all — the channel has not proven startup is past, or the seat is
  mid-turn. The listing says to WAIT (the daemon wakes the seat itself once the
  push lands or the turn ends) and names the pull path, the `packet-fetch`
  command above, which the Reviewer session runs without touching the pane.
* any other reason, with a bound pane: when that pane sits at an empty prompt,
  run `hermes-orchestrator intake-signal --cell <seat-id> --session
  <session-id> --packet <packet-id> --kind packet` (the listing prints it
  filled in). The deliberate command is the ownership assertion, so it is not
  under the daemon's guard; it types the wake once.
* hand-launched seat (no binding, no channel): nothing can signal it; the
  Reviewer session itself runs the `packet-fetch` command.

`start-lane --project <project> --lane review` only relaunches a DEAD MANAGED
seat: it answers `seat_alive` for a live managed one and must not be run beside
a live hand-launched Reviewer.

Run `review-context` again: it now reports the fetched candidate's
`event`, `issue`, `candidate_sha` and `branch`. Review that branch at that
sha, read-only, then submit the verdict document
(`{"verdict": "approved" | "corrections_required", "repository": ...,
"branch": ..., "reviewed_sha": ..., "packets": [...]}`):

```bash
hermes-orchestrator submit-review \
  --project <project_key> --issue <issue_id> --event <event_id> \
  --candidate-sha <candidate_sha> \
  --thread <seat-cell> --generation <channel-generation> \
  --verdict <verdict-file>
```

`--thread` is the seat's cell id (`reviewer-seat:<project_key>`) and
`--generation` is the CHANNEL generation from `review-context`, never the
seat's worker generation. The read-only gates run first (held review,
channel not ready, stale thread or generation, provenance,
`self_review_refused`: all zero writes); then the fetched packet's
admission is committed inline if the daemon has not already done so, and
the verdict settles. A `corrections_required` verdict records the review
and returns one correction to the Builder labelled `claude_review`; the
next pending candidate is dispatched automatically.

## The managed review lane (INFRA-396)

Harness can keep a project's Reviewer seat alive by itself: probe it,
relaunch it when it is gone, and rebind the reviewer channel onto the
replacement, with no human in the loop.

**Activation is opt-in, one project at a time.** Merging this changes
nothing anywhere. The daemon only ever recovers a Reviewer seat that
*this lane launched* — proven by the `managed_launches` row of the seat
cell's active lead cmux binding. Every hand-launched Reviewer (the
`launch-reviewer.sh` kit, or anything an operator started in a terminal)
has no such row, so the tick reports `seat_unmanaged` and writes
nothing. That is deliberate: the `ps`-level liveness probe was never a
precondition of a hand registration, so a `False` from it on such a seat
is not evidence of death — it can simply mean the session id is not in
that process's argv, and acting on it would start a SECOND Reviewer
beside a live one and rotate the channel away from the working session
mid-review.

### Adopting a project

1. **Stop that project's hand-launched Reviewer first.** The command
   below will not launch over a session the probe can still see (it
   reports `seat_unmanaged` and leaves it alone), and Harness cannot
   close a cmux workspace it has no binding row for.
2. Run, once, for that project:

   ```bash
   hermes-orchestrator start-lane --project <project_key> --lane review --json
   ```

   This is the ONLY path that adopts. It leases a `review`-lane profile
   (any configured alias that is not the project's Builder account and
   holds no other lane's lease), launches the seat with the project's
   configured merger role package (INFRA-495: `prompts/claude-merger.md`
   plus the review contract, materialized as
   `<state_dir>/packages/<hash>/instructions.md` and appended with
   `--model <merger model>` and the harness-control channel — the same
   package the registration then binds to the new channel generation)
   **in the project's review checkout** —
   `repo_path` itself while the project configures no `worktree_root`,
   and `<worktree_root>/<project>/<repo_path.name>-review` once it does
   (INFRA-428 slice B; provisioned on first launch as a detached
   worktree at `repo_path`'s HEAD, folder trust pre-accepted, protected
   from issue leases and the untracked sweep). Never the Builder's
   `lead_cwd`/worktree. It registers it
   and rotates the reviewer channel onto it in one transaction, which
   returns every unreviewed wake to `pending`. The JSON carries
   `admitted_unsettled_event_ids`: the in-flight reviews the rotation
   leaves to settlement, exactly as `reviewer-seat rotate` reports them —
   and, since INFRA-397, re-offers to the new seat on the next tick.
3. **Watch the next two maintenance ticks.** The status must settle on
   `seat_alive` and no further `review_seat.relaunched` event may appear
   for that project. A repeating relaunch event means the probe cannot
   see the seat it just started — stop and investigate before adopting
   another project.

To hand a project back, stop the seat and run the same command with
`--release` (below); the daemon then reports `seat_unmanaged` and leaves
it alone again.

**What the daemon then does, every maintenance tick, per project.** It
probes the bound reviewer session with the same `ps`-level check the
dead-lead sweep uses. A live session (or a probe that cannot answer) is
left completely alone. A definitively absent MANAGED one is relaunched,
exactly as in step 2 above, and one `review_seat.relaunched` event
records it. At most one relaunch attempt per project per tick, and a
launch that fails writes nothing at all.

**The clearing command for anything stuck** is the same
`start-lane --project P --lane review` — it calls the identical
function, so it is safe to run at any time. `--issue` and
`--harness-run` are refused: a Reviewer holds neither.

Reported statuses, and what each one needs from you:

| status | exit | what to do |
|---|---|---|
| `project_paused` | 1 | the project is paused and nothing is probed or launched; the daemon retries every tick. An operator hold is lifted only by the operator -- `hermes-command --json '{"intent": "resume", "project_key": "<key>"}'` (operator action: `resume`; restore it first if it is archived). The daemon's own missing-path pause (actor `daemon:project-path`) is not cleared by `resume` -- the next tick pauses it again while the path is missing; restore the folder, or point the project's repo_path at the right folder and restart the daemon, and the pause lifts by itself |
| `seat_alive`, `seat_probe_unknown` | 0 | nothing |
| `relaunched`, `rotated` | 0 | nothing; the driver redelivers on its next tick |
| `seat_unmanaged` | 1 | this Reviewer was not started by the lane. Nothing is wrong: either leave it hand-run, or stop it and run `start-lane --lane review` to adopt it. To only move the channel onto a live hand-run seat, use `reviewer-seat rotate` |
| `relaunch_failed` | 1 | the managed launch raised and nothing was written. Log in on the named profile (`claude auth status` under its `CLAUDE_CONFIG_DIR`), accept its folder-trust prompt, or restore cmux; then re-run `start-lane --lane review`. One event per project per daemon process, never one per tick |
| `profile_unavailable` | 1 | free an alias: `start-lane --project <other> --lane review --release` gives back another project's review alias, or stop what holds it / re-probe it eligible. You can also seat one by hand with `reviewer-seat register` |
| `account_switch_in_progress` | 1 | the Reviewer seat has an unfinished `account-switch` (INFRA-537), which froze its registration, pane binding and review lease; nothing was launched or written (`--release` refuses with this status too). The detail names the switch: finish it with `account-switch resume --switch-id <id>` or close it with `account-switch abandon --switch-id <id> --by <who> --reason <why>`. The daemon retries every tick and relaunches once the switch closes |
| `lane_checkout_refused` | 1 | a directory that is not a worktree of this repository sits where the review checkout belongs, and nothing was written (checked before the lease). The detail names the path: move or remove that directory, then re-run `start-lane --lane review`. The daemon retries every tick |
| `launch_package_refused` | 1 | the project's merger role package cannot be materialized for launch, and nothing was written (checked before the lease). The detail starts with the typed reason (`merger_package_unresolved`, `model_invalid`, `unsupported_runtime_adapter:<runtime>`, `materialized_package_tampered`, …): fix the merger role in `config/roles.yaml` or its prompt file (a tampered file under `<state_dir>/packages/<hash>/` is evidence — move it aside, never edit it), then re-run `start-lane --lane review`. The daemon retries every tick |
| `channel_unbound` | 1 | run steps 2 and 3 once: the FIRST bind is still an operator step |
| `channel_not_ready` | 1 | finish the channel recovery that owns that state |
| `channel_not_seat_routed` | 1 | the project's Reviewer is still a Codex thread; run step 3 |

### Freeing a review alias

```bash
hermes-orchestrator start-lane --project <project_key> --lane review --release --json
```

One flag, one delete: it releases the pool affinity and deletes the
project's `(project_key, 'review')` `profile_leases` row, then exits 0
(`lease_released`, with the alias it freed, or `null` if the lane held
none). Idempotent, and refused on any other lane. Note the steady-state
requirement this lane introduces: **a Reviewer holds an alias of its own
for as long as it runs**, so N adopted projects need N aliases *besides*
their Builders'. `ProfilePool.acquire` is first-fit with no lane
priority, so a review lease taken now is an alias a Builder dispatch
later in the same maintenance pass cannot have. There is deliberately no
new priority mechanism; provision the aliases, or release a review lane
you are not using.

**What it deliberately does not do.** It never rotates accounts and never
enrols the seat in the response watchdog's account-switch path
(INFRA-406): a usage-limited Reviewer is relaunched on the same alias,
and if that alias is capped the lane waits. It does not notice a seat
that is alive but wedged — that stays an operator observation. It never
mints a `project_cells` row, so the Reviewer still costs no Builder slot
and is never offered the Builder's work. It does not REQUEUE an `admitted`
review — `admitted` means a verdict was already submitted and its
settlement is in flight, not that the Reviewer is reading, so requeueing
it would race that settlement — it names it in the
`review_seat.relaunched` payload and in the command's JSON, and leaves
the row verbatim. INFRA-397 then closes the loop without touching it:
the next `SeatReviewDriver` tick re-offers that candidate to the
relaunched seat for re-review, and the seat's own `submit-review` at the
new generation supersedes the fenced verdict and settles it. Full
contract, including every outcome and its clearing command:
`docs/infra-396-candidate-notes.md` and
`docs/infra-397-candidate-notes.md`.

## The Ponytail review gate on a Claude Reviewer seat

INFRA-398. The gate is the same one Codex has always run
(`codex_ponytail_guard`): while the Reviewer's worktree differs from
HEAD, `git commit`, `git push` and `hermes-orchestrator reviewer-fix`
are blocked until that exact snapshot has been recorded as reviewed.
Those three are the whole gate, and they are exactly the commands that
publish the Reviewer's *own* uncommitted worktree — `reviewer-fix`
stages it (`git add --all`), commits it under
`ACCEPT_WITH_REVIEWER_FIX` and pushes it with an expected-head
`--force-with-lease`, through an in-process `GitRunner` no hook can
see, which is why the launcher invocation itself is matched (Reviewer
correction 7aab5ce7 packet 2). Nothing else is gated: `gh pr merge`
merges an already-pushed pull request head, never the worktree
snapshot, and only what the Reviewer types into **Bash** is seen at all
— a git subprocess spawned by a script file or any non-Bash path is
outside the hook by construction (an interpreter one-liner typed into
Bash, `python3 -c`/`perl -e`/`node -e`/`ruby -e` — or code piped or
heredoc'd into one — whose text names `git` then `commit`/`push` and
shells out, is gated on the review like `bash do.sh`, INFRA-501; a
`cd` inside an unclosed `if`/loop or a function body, behind `||`, or
in a pipeline makes the directory unknown, so a later guarded verb
fails closed, while one behind only `&&` is tracked to the end of its
list). That interpreter rule is a text guard rail, not a parser:
deliberate obfuscation (a verb built by concatenation, held in a
variable or split by tabs) and other program runners (`osascript`,
`php`, `awk system()`) are out of its scope. The
DECISION is on the command's argv
(`git` + `commit`/`push` in command position, the launcher basename +
its `reviewer-fix` subcommand, including behind `exec`, `command`,
`env`, `nohup` and `uv run`), so a verdict that quotes the gate's own
messages, spans several lines, passes `--correction "$(cat file)"` or
writes a heredoc whose body mentions a commit is not blocked (packet 3).
A whole-text word scan is only a permissiveness fast path on top of
that — it decides what is worth analyzing, never what is blocked — plus
the structural cases that fail closed because they cannot be attributed
to any argv at all: a subshell, a background `&`, an unbalanced quote or
substitution, untokenizable text, and a wrapper that runs the verb
somewhere this snapshot cannot answer for (`sudo`, `xargs`,
`find -exec`, `ssh`, `timeout`). A command that runs unreadable text
HERE — `eval`, `source`/`.`, a shell given a script file or stdin
instead of a readable `-c` string — is a third case: it is GATED on the
review exactly like `git commit`, because the gate exists to stop
unreviewed commits and `source .venv/bin/activate` on a clean tree
commits nothing. So a clean worktree is never blocked for a provable or
an opaque command, and a merge and push of an already-committed
candidate passes untouched; only the unattributable shapes above block
whatever the worktree looks like, and the repair is always to run the
guarded command directly.

On Codex it binds as a session-scoped `thread/start` config override. On
claude-code it is one ordinary managed hook: a `PreToolUse` hook on
`Bash`, installed into **every** profile by `hooks-install` alongside
every other Harness hook. There is no per-profile flag and nothing to
retire — which seat the gate actually applies to is decided at run time
from the launch environment:

    HARNESS_LANE_ROLE=review

A managed review-lane launch exports it automatically
(`cmux_surfaces._managed_launch_env`), and a `restart-stalled-lead` or
`adopt-hooks` respawn re-derives it from the seat's binding row
(`lane_role`), so a respawned review seat keeps it. Any other seat — a
Builder, the harness lane — has no such variable, the hook's own shell
test exits allow before anything else runs (measured ~6 ms per Bash
call: one `/bin/sh` fork, no Python start), and nothing is gated. That
shell test is load-bearing: past it, the hook is the stable launcher's
own `review-gate` subcommand, exactly like every other Harness hook, and
costs the full CLI import (0.6–0.8 s measured, plus `uv run`) on each of
a review seat's Bash calls.

A broken ACTIVE artifact, or a rollback to a runtime that predates
`review-gate`, makes the hook exit 2, which blocks every Bash call on a
review seat (the same exposure `subagent-gate` already has); Builders are
shielded by the shell test. The clearing command is
`hermes-orchestrator runtime-activate --apply`, run from a checkout that
HAS `review-gate`: it proves the checkout (clean tree, schema match),
records it as the active runtime identity, restarts the supervised job
and rolls back if the new daemon does not report that generation.

**Who runs it: not the blocked seat.** A fully blocked review seat cannot
clear itself — *every* Bash call it makes goes through the same hook and
exits 2, including `runtime-activate` itself. Run the clearing command
from a **Builder seat or an operator shell with `HARNESS_LANE_ROLE`
unset** (measured on the rolled-back runtime: with
`HARNESS_LANE_ROLE=review` the launcher answers `invalid choice:
'review-gate'` and exits 2; the identical command under `env -u
HARNESS_LANE_ROLE` exits 0, because the hook's shell test allows before
anything else runs). The blocked Reviewer's own job is to say so and
wait; another seat or the operator does the clearing. A
genuinely broken artifact -- one `runtime-activate` cannot prove -- is
reinstalled with `deploy-install --execute` (plus the deployment's own
`--rendered-dir` / `--launch-agents-dir` / `--uid` and spec flags).
Re-running `hooks-install` writes the same hook command and clears
nothing.

For an **operator-launched Reviewer**, export the same variable in the
environment you launch the seat from, before `claude` starts (the hook
reads the process environment, and Claude Code reads its settings once at
launch):

    HARNESS_LANE_ROLE=review claude ...

A block prints its own clearing command (`<python> -m
hermes_orchestrator.codex_ponytail_guard record`, run from the repository
the commit targets, then retry — and `record` must be the last action
before the commit, since a later `git add` re-blocks); nothing durable is
written on a block.

A **launch** is never refused for a missing gate; a **seat bind** is
(Reviewer correction 7aab5ce7). `reviewer-seat register` and the managed
review lane both read the profile's own `settings.json` before their
first write and refuse `review_gate_missing`, with zero writes, when it
does not register the gate — a seat bound ungated is not a Reviewer, it
is an ungated Claude holding the Reviewer's channel. On the managed lane
it is a reported OUTCOME, not an exception: `start-lane --project P
--lane review` prints `review_gate_missing` with the repair in its
`detail` and exits 1, and the daemon tick reports the same status every
tick instead of swallowing an exception. The refusal names
its own clearing steps: `hermes-orchestrator hooks-install`, then
`hermes-orchestrator hooks-verify --profile ALIAS`, then relaunch and
register again. A profile this repo root has no `config_dir` for is
refused earlier and for a different reason (`profile_unknown`), because
there is no settings file to read at all — that refusal names the same
repair (list the alias, `hooks-install`, `hooks-verify --profile ALIAS`,
relaunch, register again).

An **already-running** seat is never interrupted for it:
`hermes-orchestrator hooks-verify --profile ALIAS` prints the missing
binding and names `hooks-install` as the clearing command, and
`adopt-hooks` and `restart-stalled-lead` on that seat's cell answer
`SETTINGS_INVALID` for the same reason (display only — neither gates
work). `hooks-install` installs into the profiles `config/profiles.yaml`
lists, and additionally REPORTS — on stderr and as `ungated_review_seats`
in `--json`, without failing the command, because `hooks-install` is
itself the clearing command other fail-closed states name — every profile
that durably holds a review seat — the active worker binding of a
`reviewer-seat:<project>` cell, or a `review`-lane profile lease — which
that file does not list: exactly the live shape that left
`agent-orchestration`'s Reviewer on `max-e` ungated for three review
rounds while four listed profiles were gated.

Rollout step: re-run `hermes-orchestrator hooks-install` after INFRA-398
merges, then `adopt-hooks --project P --session S` for the running
MANAGED Reviewer. For a **hand-launched Reviewer on a profile
`config/profiles.yaml` does not list** (the live `max-e` shape): add that
alias and its `config_dir` to `config/profiles.yaml` first, then run
`hermes-orchestrator hooks-install`, check it with `hermes-orchestrator
hooks-verify --profile ALIAS`, and only then quit and relaunch the seat
with the variable exported and re-register it. Builders need nothing for
this gate.

