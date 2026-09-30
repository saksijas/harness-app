# INFRA-417 candidate notes: the Merger role runs on Claude Code

Issue: "Merger role runs on Claude Code: land the claude-merger topology
on main and retire codex-only checks". Deliverable: `config/roles.yaml` on
main matches the daemon config root (claude-merger template, defaults, all
merger assignments); config-adopt journaled; duo-check merger probe no
longer codex-only.

## 1. Diagnosis (2026-09-21, main b65c5b0e, runtime generation 130)

### 1a. `config/roles.yaml`: main versus the daemon config root

The daemon loads configuration from its `--repo-root` (the "config root"),
never from the activated runtime artifact. Compared by shape and value:

| | main (`config/roles.yaml`) | config root |
|---|---|---|
| `claude-merger` template (`kind: merger`, `runtime: claude-code`, `model: claude-fable-5-1`, `role_package: bounded-merger-v1`, `wake_route: none`, no `provider:`) | absent | present |
| `defaults.merger` | `merger` (Codex) | `claude-merger` |
| merger assignments | every project -> `merger` (Codex) | every project -> `claude-merger` |
| projects assigned | agent-orchestration, **pr2**, harness-lab | agent-orchestration, harness-runtime-environments, harness-delivery-migration, harness-lab, pr2-reboot |
| `pr2-reboot-implementer` template (implementer pinned to one profile alias) | absent | present |
| Codex `merger` template | present, used | present, **unused** |

The config root is right for a Codex-free deployment; it was hand-flipped
on 2026-09-21 following `docs/operations/role-runtime-switch.md` step 1,
which is exactly the template/defaults/assignment shape that runbook tells
an operator to write. Before this issue a `claude-merger` template existed
only in that runbook and in test fixtures (`tests/test_reviewer_seat_flip.py`,
`tests/test_review_seat_lane.py`), never in a shipped config file.

Main's copy is wrong twice over: (i) it resolves every merger to `codex`,
so `_seat_driven_merger_projects` (cli.py) excludes every project and the
dead Codex `MergerSession` path is the only driver (the queue-starvation
diagnosis's root cause); (ii) it assigns a project (`pr2`) the config root
no longer configures, and `load_topology` refuses an unknown project, so
**main's file could not be adopted at all**: `config-adopt --plan` would
refuse "the merged configuration has an invalid role topology".

### 1b. What "config-adopt journaled" means

`hermes_orchestrator/config_adoption.py` (`ConfigAdopter`, INFRA-276; verb
`config-adopt --plan|--apply|--recover`, runbook
`docs/operations/config-adoption.md`) is the one supported way merged
config reaches the daemon: it copies named `config/` paths from the ACTIVE
runtime artifact onto the config root, journals
`intended -> validated -> applied -> restarted -> verified` in
`config_adoptions` (one `config_adoption.<state>` event each), restarts the
supervised fleet, and proves the restarted daemon's own read-back. Nothing
is automatic: merging and activating a runtime never touches the config
root. `config_adoption_claims` is the single-writer lease per target root;
it blocks only a concurrent adopter (`TARGET_CLAIMED`) and is taken over
when its owner is dead or expired.

Live facts (read-only): `config_adoptions` has **zero rows** - the verb has
never run against this deployment - and the config root's
`config/roles.yaml` is **modified relative to that repository's own git
HEAD** (the hand flip was never committed there; `config/projects.yaml` is
git-ignored there). Two defects follow:

* `ConfigAdopter.plan` refuses any adopted path that `git status` reports
  dirty in the target, even when its bytes already equal the artifact's.
  So adopting a main copy that MATCHES the hand-flipped file - the whole
  point of this issue - refuses `dirty`.
* An adoption never commits in the target, so every adopted path is dirty
  afterwards and a SECOND `--apply` of the same path refuses `dirty`
  forever. The verb is not idempotent. No existing test adopts twice.

### 1c. Codex-only checks against a claude-code merger

| Check | Effect on a seat-routed project | Verdict |
|---|---|---|
| `duo_check.probe_merger_task` (`duo-check` `round_trip`) | always reads the Merger task through the Codex App Server; with a bound, ready seat it answers `Merger task probe failed: ...` | **MISREPORTS** - fixed here |
| `_seat_driven_merger_projects` / `_OWNER_DRIVEN_MERGER_FACTORIES` (cli.py) | correct code; wrong input (`runtime: codex`) | cured by the topology |
| `_start_merge_flow`'s "owner activity inconclusive; leaving 'ready' as is (no standalone re-probe)" and `candidate submit`'s `codex app-server unavailable` | reached only when `project_merger_rpc(flow, project)` is not None and the project is not seat-driven (INFRA-393) | noise under the Codex topology only; cured by the topology |
| `wake-deliver-administrative --list-pending` "nothing to run: the daemon claims this wake on its next delivery tick" | false while no driver covers the project | becomes true once `SeatReviewDriver` ticks the project; cured by the topology |
| `roles validate`, `roles status` (`role_reconcile._walk_merger`) | runtime-neutral: walks channel -> bound package and compares it with the desired template | nothing to change |
| `_start_merge_transport`, `merger-turn`, `merger-channel-reconcile` | Codex-only verbs; with no RPC transport they print the typed INFRA-393 refusal and write nothing | nothing to change |
| `role_topology.topology_from_legacy_defaults`, `role_bindings._LEGACY_DEFAULTS` | a deployment with NO `roles.yaml` still resolves the merger to Codex | not changed: pinned byte-for-byte by legacy-parity tests, and no deployment runs without a `roles.yaml` |
| `status --json`, dashboard sources | no merger-runtime assumption (the only Codex fact is the rate-limit tile, recorded as unavailable) | nothing to change |

The deliverable is therefore partly OPERATIONAL: code on main cannot write
the config root. What belongs on main is the config file, the two
`config-adopt` defects that make the adoption refuse, and the duo-check
probe. The operational steps are in section 4.

## 2. Contract (what this candidate changes)

1. **`config/roles.yaml` is byte-identical to the daemon config root's
   file** (compared with `cmp` at build time). Every project's merger
   resolves to `claude-code` / `claude-fable-5-1`, so
   `_seat_driven_merger_projects` covers every project, `SeatReviewDriver`
   ticks them, and nothing falls to the Codex `MergerSession` path. The
   file is deployment-specific by design (it always was: it names the live
   projects): validating it needs a project registry naming
   agent-orchestration, harness-runtime-environments,
   harness-delivery-migration, harness-lab and pr2-reboot, and a profile
   registry with the `max-d` alias (`pr2-reboot-implementer` pins it; an
   alias NAME, never a path or credential). `pr2-reboot` declares no
   harness lane, so `defaults.harness` derives one (16 assignments, 1
   derived) exactly as in the config root.
2. **`config-adopt` refuses dirt only where it would replace bytes**
   (`ConfigAdopter.plan`). A target path that already carries the
   artifact's exact bytes is adoptable whatever `git status` says about it.
   So is a path whose bytes WILL change but whose current bytes are exactly
   what the target's most recent `verified` adoption OF THAT PATH wrote
   (`_verified_adoptions`, walked newest-first, gated on the target's
   latest settled row being `verified` -- the same
   `_latest_verified_adoption` query `_already_adopted` uses -- so a
   rollback or an ambiguous outcome revokes the exemption): adoption never
   commits in the target, so that dirt is the adopter's own journaled,
   backed-up write. Resolving it per path matters: adopt {a, b}, then {a}
   alone, then {a, b} again, and `b` still carries the first adoption's
   bytes. A hand edit on top of an
   adopted file differs from that hash and still refuses `dirty`; the
   refusal names its clearing command (commit the path in the target
   repository, then rerun). `git restore` is deliberately NOT offered:
   adoption never commits in the target, so a restore would discard every
   verified adoption of that path, and the rerun's backup would then
   snapshot the pre-adoption bytes.
3. **`config-adopt --apply` is idempotent** (`ConfigAdopter._already_adopted`):
   nothing changed + the target's latest settled adoption is the `verified`
   one of these exact paths and bytes => that adoption is returned
   (`reason: already adopted; nothing was changed or restarted`), with no
   journal row and no fleet restart. A first adoption of bytes the target
   already carries still runs the whole protocol -- that run is the journal
   entry the deliverable asks for.
4. **`duo-check` answers a seat-routed Merger from durable rows**
   (`duo_check.probe_merger_seat`): the rule `seat_handoff_outcome` already
   used -- the ready channel's cell has an ACTIVE `worker_bindings` row and
   `seat_matches_channel` holds. Healthy => `round_trip` PASS with the seat
   identity and `last_packet_fetched_at` as evidence. Otherwise the typed
   `seat_unbound` / `seat_generation_stale`, naming `reviewer-seat rotate
   --project <key> --session <id> --expected-generation <worker generation>`
   (and `start-lane --project <key> --lane review`). No process
   probe, no App Server, no new
   mechanism. Routing is `_merger_is_seat` (the durable bound package), so
   a Codex-routed project's report is byte-identical. A project with no
   reviewer channel at all still reads `no reviewer channel is registered
   for the project` (duo-check has no topology in hand, deliberately: it
   runs without a config root).

## 3. What was deleted / not deleted

* Deleted: the unconditional dirty-path refusal for unchanged bytes; the
  runbook's "duo-check's Merger transport probe still reads ... the Codex
  App Server" limitation; the Codex merger in both example files.
* NOT deleted: the unused Codex `merger` template in `config/roles.yaml`.
  The config root still carries it, and byte-identity is what makes the
  first adoption a no-change journal entry. Removing it is a one-hunk
  follow-up adoptable with the same command -- true because of the
  own-write rule in section 2 item 2: after the first `verified` adoption
  the root's `config/roles.yaml` is still dirty against the root's git
  HEAD, and without that rule every later CHANGING adoption refused
  `dirty` until someone committed the file there. Also not touched:
  `topology_from_legacy_defaults` / `_LEGACY_DEFAULTS` (Codex merger when
  NO `roles.yaml` exists) -- pinned by legacy-parity tests, and no
  deployment runs without a `roles.yaml`.

## 4. Post-merge steps (Coordinator / operator)

Automatic: nothing. Merging and activating a runtime never writes the
config root. The live daemon ALREADY runs the claude-merger topology (the
root was hand-flipped); this issue makes main agree with it and journals it.

1. Activate the merged commit as usual (`runtime-activate`), note the
   active sha and generation.
2. From the config root:
   `hermes-orchestrator config-adopt --runtime-sha <sha> --generation <gen> --path config/roles.yaml --plan --json`
   Expect `"changed": []`. If `changed` names `config/roles.yaml`, the root
   was edited after this candidate was built: diff the two files, and
   either land the difference on main first or COMMIT the root's edit in
   the root's own git repository (a differing uncommitted edit refuses
   `dirty`, and that is the one clearing command the refusal names).
   Never discard it with `git restore`: adoption does not commit in the
   root, so a restore drops every adopted version of the path, not just
   the hand edit, and the rerun's backup would then snapshot the
   pre-adoption bytes.
3. Same command with `--apply`. It journals `intended -> validated ->
   applied -> restarted -> verified` (exactly one
   `config_adoption.verified`), restarts the daemon and console, and
   proves the daemon's read-back. Running it again answers `already
   adopted`. **Even this no-change adoption restarts the daemon and the
   operations console once** (`launchctl kickstart -k`, the same fleet
   restart `runtime-activate --apply` does; seats are not killed), and a
   verify timeout rolls back identical bytes and restarts once more. Run
   it in the same quiet window as the activation in step 1.
4. If an `--apply` is interrupted: `hermes-orchestrator config-adopt
   --recover` (settles the nonterminal row and releases its
   `config_adoption_claims` lease).
5. Verify: `roles status --project <project> --json` (merger `adopted`,
   `identity matches`, once a seat is bound) and `duo-check --project
   <project>`; an unbound project names `start-lane --project <project>
   --lane review`.
6. Operational note (live rows, read-only): only agent-orchestration and
   pr2-reboot hold a `ready` claude-fable-5-1 reviewer channel with an
   active worker binding. harness-lab, harness-runtime-environments and
   harness-delivery-migration still hold Codex-era `reviewer_channels` rows
   in state `uncertain` (no model/provider, old Codex package), so
   `duo-check` stops at `merger_identity` for them and never reaches the
   seat check. Bind a review seat for each
   (`start-lane --project <project> --lane review`) before `duo-check` can
   answer for them.

## 5. Interactions

* **INFRA-414** (seat driver runs the publication walk; not on main): this
  issue makes `SeatReviewDriver` the ONLY driver for every project on main's
  config, so until 414 lands a queued publication is retried only when a
  seat is bound and the head step runs. 414 is what makes publication
  independent of the seat. No file overlap (414 touches
  `merger_session.py`).
* **INFRA-395** (Coordinator on Claude Code; not on main): will change the
  `orchestrator` template (`runtime: hermes`, `gpt-5.6-sol`) in this same
  file. Whichever lands second must re-mirror `config/roles.yaml` against
  the config root and re-adopt; the adoption command is unchanged, and
  the changing re-adoption is not refused `dirty` for the bytes this
  issue's adoption wrote (section 2 item 2). It IS refused `dirty`, naming
  the clearing command, if the root's file was hand-edited after the last
  `verified` adoption of it, or if the target's latest SETTLED adoption is
  not a `verified` one at all (a rollback or an ambiguous outcome). An
  adoption of OTHER paths in between no longer refuses: INFRA-424 resolves
  the exemption per path. Clearing command: commit the file in the config
  root's git repository, then rerun.
* **INFRA-403** (merge convergence): no overlap; it owns `reviews.py` /
  `merge_flow.py`.

## 6. Tests (each new behaviour seen failing first)

* `tests/test_cli.py::test_the_committed_topology_puts_every_merger_on_the_claude_code_seat_stack`
  (`roles validate`, `roles status --json`, `_seat_driven_merger_projects`)
  and `::test_roles_validate_accepts_the_committed_topology_file`.
* `tests/test_duo_check.py`: bound seat => green; no bound seat => typed
  `seat_unbound` naming both commands (with `--project <key>`), never an
  App-Server error; a rotated seat => typed `seat_generation_stale` naming
  the same commands; a Codex-routed `round_trip` unchanged.
* `tests/test_config_adoption.py::TestAllowlistAndDirtyTarget`: adopt v1 ->
  activate a second source with different bytes -> second adoption
  `verified` (refused `dirty` before the own-write rule); a hand edit on
  top of an adopted file refuses `dirty` with zero writes, no restart, and
  is never answered `already adopted` (same source and newer source); the
  `dirty` refusal text names its clearing commands.
* `tests/test_cli_config_adopt.py::test_config_adopt_journals_the_committed_roles_once_and_is_idempotent`
  (`[True]` = hand-flipped, uncommitted, byte-identical root; `[False]` =
  Codex-era root): one `config_adoption.verified`, one restart, second run
  a no-op. Uses a temp git repository shaped like the config root, never
  the real one.

## Independent critique of `c270a1fd`: what it changed

- **MAJOR-1, the exemption was scoped to the single latest verified
  adoption.** Reproduced: adopt `{policies, second}` -> adopt
  `{policies}` -> adopt `{policies, second}` refused `config/second.yaml
  is dirty ...`. Change: `config_adoption.py:404-431` resolves
  `own_writes` PER PATH from `_verified_adoptions` (new helper,
  `:879-891`, verified rows newest-first), still gated on
  `_latest_verified_adoption` so a rollback or ambiguous outcome revokes
  it. Test: `tests/test_config_adoption.py::TestAllowlistAndDirtyTarget::
  test_an_earlier_adoptions_own_write_is_not_refused_dirty_later` (seen
  failing with the exact refusal above).
- **MAJOR-2, the seat refusal named a command argparse rejects.**
  Verified against `cli._parser()`: `reviewer-seat bind --project demo
  --session s-1` exits 2, "the following arguments are required:
  --expected-generation". Change: `duo_check.py:711-745`
  (`seat_not_bound_remedy` takes the session and generation) and `:773`
  (the `seat_generation_stale` branch passes the active binding's own
  session id and worker generation -- that flag is the WORKER
  generation, not the channel's). With no active binding `bind` would
  itself refuse `seat_unbound`, so that branch names `reviewer-seat
  register` first. Test:
  `tests/test_duo_check.py::test_every_command_the_seat_remedy_names_parses`
  parses every backticked command of both remedies. **SUPERSEDED by
  correction c4d82b8f below: making `bind` parse was the wrong fix. It
  parses and is still refused `stale_channel` in both states. The remedy
  now names `rotate`.**
- **MINOR-1, the dirt check was skipped entirely for unchanged paths.**
  Confirmed for the untracked case: an untracked target file with the
  artifact's exact bytes adopted and journaled while the repo tracks
  nothing there. Change: `config_adoption.py:424-431` +
  `_refuse_if_dirty(..., untracked_only=True)` (`:509-517`) -- a path
  whose bytes will not change is still refused when untracked, unless it
  carries a verified adoption's own write (the path adoption created).
  Test: `test_an_untracked_path_with_identical_bytes_is_still_refused`
  (seen failing "DID NOT RAISE"). The critique's second case,
  staged-only dirt on a path whose worktree bytes already match, is NOT
  refused: adoption replaces no bytes there, so the operator's staged
  version is theirs to keep, and refusing it would be dirt outside what
  adoption touches.
- **MINOR-2, the runbook did not state the scoping.** Change: with
  MAJOR-1 fixed, `docs/operations/config-adoption.md:39-41`,
  `docs/operations/role-runtime-switch.md:324` and this file's rule 2 now
  say "the most recent `verified` adoption OF THAT PATH".
- **MINOR-3, the head was 3 commits behind `origin/main`.** Change:
  merged `origin/main` (`0ec82b5f`), no conflicts.

## Corrections after review (c4d82b8f)

Reviewed sha `ebd3cdd9` (INFRA-417's own head). Both packets are answered
by ONE corrected sha on `prep/infra-417-followup`, which carries
INFRA-417 **and** the stacked follow-up INFRA-424.

**One sha covers both issues, and INFRA-417 must not land alone.**
`git merge-base --is-ancestor ebd3cdd9 HEAD` succeeds on this branch, so
this candidate is a strict superset of the reviewed parent. Landing the
parent alone regresses the ticket's own acceptance criterion ("a topology
edit is adopted through the supported command with no hand state
repair"): on the parent, the own-write exemption is resolved for the
single latest verified adoption only, so the next CHANGING adoption of an
already-adopted path is refused `dirty` -- adoption never commits its own
write in the config root. That is live, not theoretical: on 2026-09-21
`git -C /Users/josystem/Work/hermes-start-lane-recovery status --short --
config/` shows ` M config/roles.yaml`, so INFRA-395's topology edit would
be blocked behind a hand commit in the config root. Reproduced on the
Reviewer's own fixture (parent `src` + this branch's `tests`):
`PYTHONPATH=src pytest tests/test_config_adoption.py -q` -> **2 failed,
43 passed** (`TestAllowlistAndDirtyTarget::
test_a_later_changing_adoption_is_not_blocked_by_the_adopters_own_write`
and `::test_a_modified_adopted_path_is_refused`); the same file on this
sha -> **48 passed**. Landing order also matters mechanically: main +
squash(parent) + INFRA-424 conflicts in six files, while this one sha
merges clean.

| Packet | Change (file:line) | Test |
| --- | --- | --- |
| 1: the remedy named a command that can never succeed | `duo_check.py:720-762` (`seat_not_bound_remedy` names `reviewer-seat rotate --project <key> --session <id> --expected-generation <worker generation>`; the `seat_unbound` branch names `register` first, then `rotate`); `docs/operations/role-runtime-switch.md:480-493`; `docs/operations/candidate-queue.md:143`; this file's rule 4 | `tests/test_duo_check.py:820` `test_the_remedy_command_clears_a_stale_seat`, `:851` `test_the_remedy_commands_clear_an_unbound_seat` (both run every `reviewer-seat` command the refusal names through the REAL CLI and require the probe to go green), `:872` `test_the_refused_bind_is_why_the_remedy_names_rotate`, `:711` `test_every_command_the_seat_remedy_names_parses` (now asserts `bind` is never named) |
| 1: the probe was a third inline copy of the seat derivation | `claude_merger_delivery.py:214-250` (`active_seat_ref`, the ACTIVE `worker_bindings` read extracted from `seat_ref_from_active_binding:290`), `:252-288` (`seat_not_ready_reason`, the `seat_matches_channel` classification extracted from `_seat_refusal:432-450`); `duo_check.py:763-812` calls both, plus `duo_check.py:186-195` `SEAT_ROUTED_RUNTIME` | `tests/test_claude_merger_delivery.py` (29 passed), `tests/test_duo_check.py` (22 passed), `tests/test_reviewer_channel_store.py` (76 passed), `tests/test_channel_hub.py` (194 passed) |
| 2b: the `before_hashes[path] is None` arm was unpinned | no source change (the guard at `config_adoption.py:426-429` is correct) | `tests/test_config_adoption.py:588` `TestAllowlistAndDirtyTarget::test_a_hand_deleted_tracked_target_file_is_refused` |
| 2c: stale dirty-refusal text | `docs/operations/role-runtime-switch.md:321-336` (per-path exemption; an adoption of OTHER paths no longer revokes it), this file's post-merge step 2 and section 5 (`commit/discard` -> COMMIT, never `git restore`) | docs only |

**Why `bind` can never be the remedy.** `probe_merger_seat` runs only
after `merger_identity` PASSES, which requires a `ready`
`reviewer_channels` row, and `SeatReviewerChannels.bind_seat_in` raises
`StaleChannelError` for any existing channel that is not already on the
seat being named -- which is exactly `seat_unbound` and
`seat_generation_stale`. The Reviewer's probe, before the fix:
`BIND: 1 {... "refused":"stale_channel"}` / `ROTATE: 0` in both states.
`rotate` is the one command that moves a ready channel onto a different
seat, and `docs/operations/role-runtime-switch.md:133` already said so
("the move is **`rotate`, not `bind`**"). The earlier round's fix -- add
`--expected-generation` so argparse accepts it -- was wrong in substance:
a command that parses and always refuses is still a defect.

`start-lane --lane review` is still named alongside `rotate`, and it is
not the same kind of offer. On `seat_unbound` there is no ACTIVE binding
at all, so `ReviewSeatLane` goes straight to `_relaunch` and the command
launches and binds a seat: a real cure. On `seat_generation_stale` there
IS an active seat, so a HAND-registered one is reported `seat_unmanaged`
with zero writes -- and that refusal's own detail names
`reviewer-seat rotate` (`review_seat_lane.py:455-473`). That is why the
stale remedy leads with `rotate`, which the tests prove succeeds in both
states, and mentions `start-lane` only as the way to put the seat back
under management.

**Failing-first evidence.**

* Packet 1: the new remedy tests fail on the reviewed text because it
  names `bind`, and `bind` exits 1 `stale_channel`:
  `assert result.exit_code == 0, (filled, result.output)`. The three
  pre-existing seat tests were seen failing on the assertion
  `assert any("reviewer-seat bind" in command ...)` and on the two
  `round_trip["detail"]` assertions that required a backticked
  `reviewer-seat bind --project demo ` prefix -- **3 failed, 4 passed, 15
  deselected** -- before they were rewritten to require `rotate` and to
  forbid `bind`.
* Packet 2b: with the guard removed (`if before_hashes[path] ==
  own_writes.get(path):`), `test_a_hand_deleted_tracked_target_file_is_refused`
  fails `Failed: DID NOT RAISE ConfigAdoptionRefused` and the rest of the
  file still passes -- **1 failed, 47 passed** -- which is the proof the
  arm was untested in BOTH shas. Restored: 48 passed.

**Reusing the existing seat derivation: yes, the probe can.** It now
does. `claude_merger_delivery.active_seat_ref` and
`seat_not_ready_reason` are the exact pair
`ClaudeMergerDelivery._seat_refusal` classifies a delivery with, so
`duo-check` can no longer disagree with the refusal it predicts. Two
notes on the shape: (i) the deliverer's resolver
(`seat_ref_from_active_binding`) reaches the cell through
`channels.read_channel`, while the probe is already handed the channel's
`(thread_id, generation)` by `_merger_identity`, so the reusable unit is
`active_seat_ref` (the binding read) rather than the closure -- the
closure is now one call to it; (ii) `SeatRef` requires a `runtime`
string, which `seat_matches_channel` never reads, so the probe stamps
`SEAT_ROUTED_RUNTIME = "claude-code"` (the same value `merge_flow` and
`cli` build the real resolver with) and nothing is decided by it. The
import is function-local because `claude_merger_delivery` pulls in the
Codex merger stack that imports `duo_check`'s callers.

**Tracker bookkeeping (I cannot edit the tracker; this is what must be
recorded).**

1. INFRA-417 and INFRA-424 are delivered by ONE candidate sha on
   `prep/infra-417-followup`. INFRA-417 must NOT be landed or merged on
   its own: alone it leaves the `dirty` refusal that blocks the next
   topology adoption, which is INFRA-417's own acceptance criterion.
2. Record this sha against BOTH issues, or close INFRA-424 as delivered
   by the INFRA-417 candidate (its commits `d203cc87`, `06eec584`,
   `554ead47` are in this lineage, with `06eec584` superseded by the
   `rotate` correction above).
3. Note on INFRA-395 (Coordinator on Claude Code): it may adopt
   `config/roles.yaml` only on top of this sha. On INFRA-417 alone its
   adoption is refused `dirty` against the live config root's current
   ` M config/roles.yaml`.
