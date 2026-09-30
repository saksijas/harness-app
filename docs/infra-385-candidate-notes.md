# INFRA-385 candidate notes — configurable worktree root and lane relocation

Harness moves an issue lane's checkout to its derived path under a
**configured** worktree root. Slice A makes the root configurable; slice
B relocates a lane that is already sitting at the old derived path.

## Contract as built

**Slice A — the configured root.** `ProjectConfig.worktree_root` is the
one new setting. `ProjectConfig.issue_worktree_root` is the single
property every derivation site reads; unset, it is `repo_path.parent`,
which is exactly the pre-INFRA-385 derivation, byte for byte, so a
project that configures nothing keeps landing new lanes where it always
did. `worktrees.dedicated_issue_path(repo_path, issue_id, *,
worktree_root=None)` takes the root as a keyword and changes only the
PARENT — the derived directory name (`{repo_path.name}-issue-{issue_id}`)
is untouched, so configuring a root is a parent change, never a rename.
`load_settings` resolves a relative configured root against the config
root and refuses one that equals, contains, or is contained by
`repo_path`. `validate_issue_worktree_lease` accepts a lease at EITHER
the configured-root path or the legacy `repo_path.parent` path, so a
lease created before the root was configured still validates, unmoved,
until a relocation actually moves it.

**Slice B — `worktree-relocate`.** One owned issue checkout moves to its
derived path under the root, with `git worktree move` (the only
primitive that carries HEAD, branch, index, dirty tracked edits and
untracked files with the directory), and every durable record that names
the old path follows it in ONE transaction: the lease's `path` and
`checkout_key`, the project's non-terminal `subagent_packets.worktree`
(+ `checkout_key`), and the exact `worktree:<path>` claim strings in
`work_nodes.claims_json` / `work_node_bindings.claims_json`
(`worktree:<issue_id>` claims name a lease by issue, not by path, and are
never touched). `lead_assignments` references the lease by id and needs
nothing. `worktree_identity` is marker-backed — it lives inside the
checkout — so it travels with the directory untouched.

Three phases, two transactions, one external action:

1. `BEGIN IMMEDIATE` — load the lease, prove every refusal predicate
   against durable state and the real checkout, and in the SAME
   transaction as the `worktree.relocation_intended` event, CAS
   `cleanup_owner` from NULL to `relocate:<id>`.
2. `git worktree move <from> <to>` — the external action. The old path
   is valid until this instant, the new one from then on.
3. `BEGIN IMMEDIATE` — prove the checkout at the target is a registered
   worktree of the repository on the lease's branch, CAS the lease path
   (still requiring this run's own owner) while clearing the claim in the
   same statement, rewrite the packet and claim rows, append
   `worktree.relocated`.

Replaying a completed relocation is `already_relocated`, a read-only
no-op.

## The claim mechanism (correction packet 3)

The reservation is the **existing** ownership boundary, not a second
one: `worktree_leases.cleanup_owner` / `cleanup_claimed_at`, with a
`relocate:<relocation_id>` owner
(`worktrees.RELOCATION_OWNER_PREFIX`, `src/hermes_orchestrator/worktrees.py:138`)
and the same `CHECKPOINT_CLAIM_TTL_SECONDS` TTL the `checkpoint:` claims
use. That is the whole fence: `claim_cleanup`, `claim_checkpoint`,
`transfer_writer_in` and `advance_submitted_candidate_in` already refuse
a claimed lease, so a cleanup claim, a checkpoint claim, a writer
transfer and a submitted-candidate advance are all fenced out of the
relocation window with no new mechanism. `ProcessRegistry.register`
extends its existing one-query gate to the same prefix
(`src/hermes_orchestrator/processes.py:247`), exactly as it already
refuses a `cwd` under a `'reclaiming'` lease.

The earlier candidate's `relocation_id` / `relocation_claimed_at`
columns, its `resume_after_seconds` knob, migration 0125 and the alias
`dedicated_issue_path_under` are **deleted**. The claim needs no columns
of its own because the durable fields a resume needs (source, target,
head, branch) already live in the `worktree.relocation_intended` event —
the existing journal, keyed by the same `relocation_id` the owner
carries.

**The stated decision.** An EXPIRED `relocate:` claim **may** be
superseded by a writer transfer **before** the move and **may not**
after it. Before the move, the lease's own `path` is still a real
directory, so the claim reserves a lane that is exactly where the lease
says it is: handing it to another writer is safe and the relocation
simply starts over. After `git worktree move` has run, that path is
gone, so a transfer would hand the next writer a checkout that is not
there; the claim stands and the relocation's own next run finishes the
move. The discriminator is therefore `Path(lease.path).exists()`
(`src/hermes_orchestrator/worktrees.py:2103`), and every refusal that
reports a `relocate:` claim appends the rerun that clears it
(`claim_refusal_hint`, `src/hermes_orchestrator/worktrees.py:4074`) —
a hint that is TRUE only since critique B1 was fixed, because before it
a rerun could refuse and leave the claim standing. The `exists()`
discriminator itself is a known approximation; see "Recorded, not
fixed" (packet 3(b)) below.

## The definition of "live writer" (correction packet 4)

A lane has a live writer when a **non-terminal `lead_assignments` row is
bound to its lease** — `worktree_lease_id = <lease>` with `state IN
('published', 'acknowledged')`. The table's CHECK constraint allows
exactly those two plus `superseded`, and only `superseded` is terminal.
This is a signal production really carries: read-only on live
`state.db`, `lead_assignments` holds 33 `published`, 11 `acknowledged`
and 152 `superseded` rows, 193 of them bound to a worktree lease. A
non-terminal assignment means a Builder was told to work in this lane,
whether or not it happens to hold a process lease at that instant — and
`SELECT count(*) FROM process_leases WHERE cwd LIKE '%-issue-%'` is 0 in
live state and always has been, so the process-lease signal alone could
never defer a real Builder.

Two more signals sit beside it (critique #2, M2 and T1):

- a **non-terminal `subagent_packets` row whose `worktree` is at or
  under the lane** (`planned`, `reserved`, `returned`). Phase 3 rewrites
  exactly those rows, so anything the move would have to follow is by
  definition a writer the move must not run underneath; a `reserved`
  packet is a subagent actually running in the lane with no
  `lead_assignments` row of its own, which the assignment signal cannot
  see. `_live_packet`
  (`src/hermes_orchestrator/worktree_relocation.py:722`) runs the same
  query and the same at-or-under test (`_at_or_under`, `:1054`) the
  rewrite uses, so the two sets are one set.
- the pre-existing **process-lease** probe, one query the registry
  already answers. It is exact when it fires and is the only signal that
  sees a process the durable rows do not.

The `index.lock` check is **deleted**. It had its own reason code
(`git_operation_in_progress`), its own deferral-set membership, its own
notes row and its own test, to catch a lock any concurrent `git status`
holds for an instant and that `git worktree move` refuses for itself:
it could only ever produce a FALSE deferral. The earlier version of
this file claimed "neither can produce a false deferral", which was
untrue.

A consequence of the packet signal, stated plainly: a relocatable lane
carries no non-terminal packet of its own, so phase 3's packet rewrite
now only covers a packet **planned inside the relocation window** —
between phase 1's commit and phase 3 — because phase 1's predicates do
not run again on a resume. That window is exactly where the two
relocation tests now prove the rewrite.

A deferral is **zero-write**, is a DEFER and not an error exit — the CLI
prints `{"kind": "deferred", "status": "deferred", ...}` and returns 0
(`DEFERRED_REASON_CODES`,
`src/hermes_orchestrator/worktree_relocation.py:155`;
`src/hermes_orchestrator/cli.py:10482`) so one lane a Builder is working
in never fails a batch that relocates several — and it names what clears
it.

## Failure states: what an agent sees and what clears it

Every row below was re-checked after the critique against **argparse**
AND the named handler's own **preconditions in the state the row
describes**. Three of the earlier rows named commands that cannot run in
that state (critique N1, N2, N3); a refusal that names an unusable lever
is worse than one that names none, so where no command exists the row
says so and says why.

| Reason code | What an agent sees | What clears it |
| --- | --- | --- |
| `live_writer` — assignment (defer, exit 0) | a non-terminal `lead_assignments` row bound to this lease | **no command.** The assignment reaches `superseded` through its own lifecycle when the Builder finishes the issue. `assignment-supersede` does **not** clear it: it needs an unreleased hold for a `published` packet (`assignment_supersede.py:452`), refuses while the lease carries any `cleanup_owner` (`:860`), and on success publishes a successor in state `published` bound to the SAME `worktree_lease_id` (`:1218`), so the deferral fires again. There is deliberately no `--force` |
| `live_writer` — packet (defer, exit 0) | a non-terminal `subagent_packets` row naming the lane | **no command.** The packet is settled by its lead and reaches `accepted` / `rejected` / `failed` (`subagent_packets.py:1634`, `:1309`); nothing lets one agent settle another's packet |
| `live_writer` — process (defer, exit 0) | an active `process_leases` row whose `cwd` is at or under the lane | the process exits; then `hermes-orchestrator reconcile` (no required arguments) expires the dead lease in its process-lease stage (`reconcile.py:525` → `ProcessRegistry.expire_dead`). Then rerun `worktree-relocate` |
| `cleanup_claimed` (defer, exit 0) | the lease carries a `cleanup:`/`checkpoint:` owner | **no command.** A live `checkpoint:` claim is released in the checkpointing call's own `finally` (`worktrees.py:3632`); an expired one is superseded by the next `claim_cleanup` / `claim_checkpoint` / `transfer_writer_in` claimant after the 600 s TTL. (A `cleanup:` claim moves the lease to `reclaiming`, which refuses earlier as `lease_not_relocatable`.) Rerun `worktree-relocate` then |
| `writer_transferred` (defer, exit 0) | the lane is sol-owned (a candidate is in review) | the review completes, or `hermes-orchestrator candidate-withdraw --project <p> --issue <i> --sha <sha> ...` (argparse: `--project`, `--issue`, `--sha` required; `--event` required unless `--before-registration`). It returns the writer to fable only against a proven, already-restored head. Rerun `worktree-relocate` then |
| `relocation_in_progress` (defer, exit 0) | another caller claimed the lease less than the 600 s TTL ago | wait out the TTL and rerun `worktree-relocate`: the stale claim is then released **in its own committed transaction** before the fresh phase 1, so the release survives whatever that phase 1 decides (critique B1) |
| `worktree_root_invalid` (exit 2) | `--worktree-root` is not absolute after `expanduser()`, or is not disjoint from `repo_path` | rerun `worktree-relocate --worktree-root <the absolute path the message names>`. Zero writes, before the service is constructed |
| `unknown_project` (exit 2) | the project alias is not configured | not a command: fix `config/projects.yaml` |
| `lease_missing` (exit 1) | no live lease for the project/issue | `hermes-orchestrator reconcile --bind-issue-lane <project>:<issue>` — which requires the issue to be an ADMITTED issue of the project in a lane-bindable state (`cells.py:739`), and creates the lane under the configured root. Then rerun `worktree-relocate` |
| `lease_ambiguous` (exit 1) | more than one live lease for the project/issue | **no command.** `reconcile --bind-issue-lane` returns the first existing live lease unchanged (`worktrees.py:606`) and reduces nothing; the duplicate lease has to be reclaimed through the cleanup custodian |
| `lease_not_relocatable` (exit 1) | the lease is `reclaiming`/`reclaimed` | nothing to move. Let cleanup finish, then `hermes-orchestrator reconcile --bind-issue-lane <project>:<issue>` creates the issue's next lane (no live lease remains, so the idempotent early return does not apply) and that one is relocated |
| `target_occupied` (exit 1) | something already sits at the derived target, and this lane's checkout is PROVEN at the source | `git worktree remove <target>` when the occupant is a registered worktree, a plain rename when it is not (`git worktree remove` refuses a directory that is not a working tree). The source proof runs first, so `<target>` is never this lane (critique B2) |
| `source_unproven` (exit 1) | the lane's own checkout is missing, unreadable, or not a registered worktree on its branch | `git worktree repair` in the repo, then rerun `worktree-relocate`. If the checkout is gone for good the lease must be reclaimed through the cleanup custodian first — `reconcile --bind-issue-lane` returns the existing live lease unchanged and will NOT recreate a checkout under it. Any stale relocation claim is already released by the call that printed this |
| `target_unproven` (exit 1) | the checkout moved but the target is not provably this lane | `git worktree repair` in the repo so the target is registered on the lane's branch, then rerun `worktree-relocate`, which finishes the move. The claim is deliberately KEPT meanwhile (the source is gone); once it is older than the 600 s TTL the next run releases it in its own transaction and starts over |
| `move_failed` (exit 1) | `git worktree move` failed; **the claim is released in the same call** | fix the cause named in the message and rerun `worktree-relocate` — it starts over from a fresh phase 1 |
| `lease_changed` (exit 1) | the lease row changed under phase 3 | rerun `worktree-relocate`; it re-reads the lease and either finishes the move or starts a fresh one |

**Raw database edits.** There is no state in this lane whose only exit
is a hand-written `UPDATE`. The one that existed is critique B1: a
`relocate:` claim left by a crash used to be released INSIDE phase 1's
transaction, so any later refusal rolled the release back, and nothing
else in the codebase supersedes a `relocate:` claim whose lease path no
longer exists (`claim_cleanup` and `claim_checkpoint` match
`checkpoint:%`; `transfer_writer_in` needs `Path(lease.path).exists()`;
`recover_cleanup` needs `state='reclaiming'`). The release is now
committed on its own
(`worktree_relocation.py:280` `relocate()`, `:512` `_release_claim`),
so `worktree-relocate` always leaves the lease either claimed by a
relocation that is genuinely in flight or unclaimed — proven by
`tests/test_worktree_relocation.py::test_a_stale_claim_is_released_even_when_the_fresh_phase_one_refuses`,
which crashes, makes the source unreadable, and converges with no raw
SQL at all.

**Destructive advice audit** (asked for after the critique). Grepped
every added line of `git diff 0ec82b5f..HEAD` for `git worktree remove`,
`rm`, `git checkout --`, `git reset --hard`, and delete/prune/purge/wipe
verbs. Production hits: exactly **one** — the `git worktree remove
<target>` in `target_occupied`
(`worktree_relocation.py:585` block), which critique B2 showed could
name this lane's own relocated checkout; it is fixed by proving the
source first and by deciding completion from the target alone. The
notes' `target_occupied` row is the same string and is corrected above.
Everything else is test code (`shutil.rmtree` and `git worktree remove
--force` as SETUP in `tests/test_worktree_relocation.py`, both against
fixture directories) or prose describing the defect. **Nothing else in
the diff names a destructive command against a path the harness moves
or owns.**

## What is deferred from the issue, and why

**The issue's cleanup-integration section is not in this diff.** Nothing
here teaches `WorktreeCustodian` / the reclamation pipeline about the
configured root: cleanup still finds lanes through the lease rows, which
this slice keeps truthful, but the issue's "relocate-then-reclaim"
integration (automatic reclaim of a relocated lane, and reclaiming lanes
left under the old root) is **not** implemented. It belongs to
**INFRA-386 (automatic worktree reclaim)**, which is queued behind this
lane on `origin/prep/infra-386-after-385`. That branch builds on this
lane's code and used **migration 0126**; removing migration 0125 and the
parallel `relocation_id` / `relocation_claimed_at` columns means 386
must be **re-integrated on top of this corrected lane** (its claim reads
and its migration number both need rebasing) before it can land.

Also deliberately out of scope here:

- **Batch relocation.** `worktree-relocate` moves exactly ONE lane per
  call, by project and issue. A batch driver is a caller concern; the
  deferral contract (exit 0, `kind: "deferred"`) exists precisely so one
  can be written safely.
- **Moving a live writer.** Never, by design: it defers instead. There is
  no `--force`.
- **Relocating a `reclaiming`/`reclaimed` lease.** A lane being cleaned
  up is not moved; the next `target-issue` creates it under the
  configured root.
- **Rewriting terminal packets.** Terminal `subagent_packets` are
  history and keep the path they ran in.

## Corrections (review d90c9c90, reviewed sha 7af724d8)

| Packet | Change (file:line) | Test |
| --- | --- | --- |
| 1 (Critical) — a crash before the move plus a Builder commit wedged the lease | `worktree_relocation.py:395` `_resume` releases a claim whose move never completed and falls through to a FRESH phase 1 (`:291`), re-reading HEAD and re-proving every predicate; `:473` `_release_claim_in` journals `worktree.relocation_abandoned`; `:739` `_phase_three` proves the registered checkout at the target and lets the lease FOLLOW it, recording `head_sha`/`intent_head_sha`/`head_drift` in the event (`:849`) instead of refusing; `head_drift` and `relocation_ambiguous` are deleted | `tests/test_worktree_relocation.py::test_a_stale_claim_whose_move_never_ran_is_released_and_starts_over` (the Reviewer's R1, no raw SQL), `::test_head_drift_after_the_move_is_recorded_and_the_lease_follows` (replaces `test_head_drift_after_the_move_refuses_phase_three`), `::test_a_checkout_at_both_paths_refuses_target_occupied_with_zero_writes`; `tests/integration/test_worktree_cleanup.py::test_relocation_claim_blocks_new_process_attachment` now uses the real service instead of raw `UPDATE`s |
| 2 — a relative `--worktree-root` wedged the lease | `cli.py:10540` refuses a non-absolute override before the service is constructed, before any write and before `target.parent.mkdir`, naming the absolute form; `worktree_relocation.py:278` releases the claim on ANY `move_failed` | `tests/test_worktree_relocation.py::test_relative_worktree_root_is_refused_with_zero_writes` (the Reviewer's R3), `::test_move_failed_releases_its_own_claim_then_a_retry_converges` |
| 3 — the relocation claim was a second mechanism | `worktrees.py:138` `RELOCATION_OWNER_PREFIX`; `worktrees.py:2103` the expired-claim decision in `transfer_writer_in` and `:2131` its journal; `worktrees.py:4074` `claim_refusal_hint` (also used at `:2599`); `processes.py:247` the gate reads the prefix; `worktree_relocation.py:291`/`:739` claim and clear `cleanup_owner`; migration `0125_worktree_relocation_claim.sql`, both columns and `dedicated_issue_path_under` deleted; `tests/test_db.py` and `tests/test_merge_effect_inclusions_migration.py` re-derived by running them, back to main's ledger exactly | `tests/test_worktree_relocation.py::test_a_writer_transfer_is_refused_while_a_relocation_holds_the_lease` (the Reviewer's R2), `::test_a_cleanup_claim_is_refused_while_a_relocation_holds_the_lease`, `::test_a_checkpoint_claim_is_refused_while_a_relocation_holds_the_lease`; `tests/test_worktree_writer_transfer.py::test_transfer_refuses_a_lease_claimed_for_relocation`, `::test_transfer_supersedes_an_expired_relocation_claim_before_the_move`, `::test_transfer_never_supersedes_a_relocation_claim_after_the_move` |
| 4 — "a live writer is deferred" rested on a signal production never produces | `worktree_relocation.py:142` `NON_TERMINAL_ASSIGNMENT_STATES`; `:629` `_live_assignment`; the assignment check precedes the process-lease check in `_refuse_unless_relocatable`; `:155` `DEFERRED_REASON_CODES` and `cli.py:10482` make a deferral exit 0 | `tests/test_worktree_relocation.py::test_a_non_terminal_assignment_defers_with_zero_writes`; the happy path (`::test_cli_relocates_one_owned_checkout_with_its_records`) now seeds a TERMINAL assignment so it no longer relocates a lane a Builder is working in; `::test_cli_refusal_shape_and_exit_code` asserts the deferral (exit 0) and a genuine refusal (exit 1) separately |

## Corrections after the independent critique (`artifacts/agent-orchestration/infra385-critique2-e10da8bc.md`)

Reviewed sha `e10da8bc`; verdict FIX BEFORE REVIEW (2 BLOCKER, 2 MAJOR,
7 MINOR, 1 TOO-DEFENSIVE, 3 DOC-UNTRUE). Each finding was re-proved
against the code before it was fixed; the failing test came first in
every behavioural case.

| Finding | Change (file:line) | Test (seen failing first) |
| --- | --- | --- |
| **B1** — a `relocate:` claim left by a crash was released inside phase 1's transaction, so any later refusal rolled the release back and raw SQL was the only exit | `worktree_relocation.py:234` `_StaleClaim`; `:280` `relocate()` releases it in its OWN committed transaction and re-enters phase 1; `:340` `_phase_one` returns the stale claim instead of writing; `:444` `_resume` no longer writes; `:512` `_release_claim` takes a `relocation_id` | `tests/test_worktree_relocation.py::test_a_stale_claim_is_released_even_when_the_fresh_phase_one_refuses` (failed `assert 'relocate:…' is None`) |
| **B2** — "move completed" was `target registered AND source not registered`, so a checkout re-registered at the old path made the service print `git worktree remove <target>` against this lane's real relocated checkout (data loss) | `worktree_relocation.py:444` completion proved by the target ALONE via `:761` `_is_this_lane` → `_prove_registered_checkout(target, branch=intent.branch)`, the same proof phase 3 runs (`_is_registered` deleted); `:585` the source proof moved AHEAD of the target-occupied check and both messages rewritten | `::test_a_completed_move_is_finished_when_the_old_path_is_re_registered` (replaces `test_a_checkout_at_both_paths_refuses_target_occupied_with_zero_writes`, which ASSERTED the destructive advice; failed `DID NOT RAISE`), `::test_a_foreign_checkout_at_the_source_refuses_naming_the_source` (failed `'target_occupied' == 'source_unproven'`) |
| **M1** — `live_writer` named `assignment-supersede`, which cannot clear it; the test cleared it with raw SQL | `worktree_relocation.py:585` the assignment refusal states the lifecycle and names no command; module docstring `:99` corrected | `::test_a_non_terminal_assignment_defers_with_zero_writes` (failed on `'assignment-supersede' not in detail`); its raw `UPDATE lead_assignments` clearing is deleted |
| **M2** — a non-terminal `subagent_packets` row was not a live-writer signal although phase 3 rewrites exactly those rows | `worktree_relocation.py:722` `_live_packet`; `:585` the predicate; `:1054` `_at_or_under` shared with `_rewrite_path` | `::test_a_non_terminal_packet_in_the_lane_defers_with_zero_writes` (failed `DID NOT RAISE`), `::test_a_terminal_packet_in_the_lane_does_not_defer`; the happy-path tests, which relocated a lane holding a `reserved` packet, now seed terminal packets and prove the rewrite on the window/resume path |
| **N1** — `target-issue …` printed without the REQUIRED `--instruction` (`cli.py:710`), and not runnable for a lane that already holds a lease | `worktree_relocation.py:585` both `source_unproven` messages rewritten | covered by the B1/B2 tests above |
| **N2** — `bind-issue` is not a subcommand | `worktree_relocation.py:340` `lease_not_relocatable` names `reconcile --bind-issue-lane <project>:<issue>` (`cli.py:896`) | — (message only; argparse verified) |
| **N3** — `child-stop` settles a `lead_children` completion (`cli.py:1769`), it does not stop a process | `worktree_relocation.py:585` the process refusal names `hermes-orchestrator reconcile`, whose process-lease stage really expires a dead lease (`reconcile.py:525`) | — (message only) |
| **N4** — an absolute configured `worktree_root` never reached `.resolve()`, so `/roots/../repo/lanes` defeated the lexical disjointness invariant | `config.py:1013` the validator resolves both sides itself; `config.py:1099` `load_settings` stores an absolute, resolved root for every input and its now-unreachable absoluteness branch is deleted | `tests/test_config.py::test_an_absolute_worktree_root_is_resolved_before_the_disjointness_check` (failed `DID NOT RAISE ValueError`) |
| **N5** — a `~`-prefixed `--worktree-root` was refused with the suggestion `<cwd>/~/…` | `cli.py:10532` `expanduser()` before the absolute test | `tests/test_worktree_relocation.py::test_a_tilde_worktree_root_is_expanded_not_refused` (failed `assert 2 == 0`) |
| **N8** — the process gate built its `LIKE` pattern with an f-string | `processes.py:258` bound parameter | `tests/test_processes.py` (22 passed, unchanged behaviour) |
| **T1** — `git_operation_in_progress` | deleted: the reason code, its `DEFERRED_REASON_CODES` membership, the predicate, the docstring lines and the notes row | `::test_a_momentary_index_lock_does_not_defer` replaces `test_git_operation_in_progress_refuses` |
| **D1/D2/D3** — the notes' closing "no raw edit" claim, the `live_writer` row and the `relocation_in_progress` / `source_unproven` / `lease_missing` rows | the whole failure-state table above was rewritten and every row re-checked against argparse AND the handler's preconditions in the state it describes; two MORE untrue hints were found that way and corrected (`reconcile --bind-issue-lane` cannot repair a lane that still holds a live lease — `worktrees.py:606` returns it unchanged; `lease_ambiguous` has no command at all) | — |

### Which B1 fix, and why not the other one

The critique offered two: (a) commit the release in its own transaction
before the fresh phase 1, or (b) the deletion — widen
`claim_cleanup`/`claim_checkpoint` so an EXPIRED `relocate:` claim ages
out exactly like a `checkpoint:` one. **(a) was chosen.** (b) does not
actually clear the state B1 names, and it loosens a fence:

- `claim_cleanup` requires `state = 'checkpointed'`
  (`worktrees.py:1704`); the wedged lease in B1 is `active`. Its only
  agent-reachable driver, `WorktreeCustodian.reclaim`, needs a
  `RemoteProof`, the lease's `checkpoint_sha`, and a `head_sha` read
  **at `lease.path`** (`worktrees.py:3806`) — the very path that is
  unreadable. It cannot run.
- `claim_checkpoint` is reached only through `checkpoint(...,
  expected_writer=...)` (`worktrees.py:3632`), which then performs git
  mutations in that same unreadable checkout.
- Widening either predicate would also let a cleanup claim take a lease
  AFTER `git worktree move` has run, which is exactly the hazard
  `transfer_writer_in` deliberately guards against: cleanup would then
  operate on a path the checkout has left. That is adding risk, not
  deleting a check.
- And (b) alone leaves `worktree-relocate` — the command every refusal
  and `claim_refusal_hint` names — answering `source_unproven` forever
  with the claim still held. (a) makes that hint true.

(a) costs one dataclass and one branch in `relocate()`; it moves a
transaction boundary rather than widening a predicate, and it is what
the test proves.

**Nothing INFRA-386 integrates against moved.** The owner token is still
`relocate:<relocation_id>` with `worktrees.RELOCATION_OWNER_PREFIX`;
`claim_cleanup` / `claim_checkpoint` / `transfer_writer_in` /
`advance_submitted_candidate_in` are untouched; the `cleanup_claimed`
reason code and `claim_refusal_hint` (`worktrees.py:4074`) are
unchanged, and that hint is now TRUE where it was not. The only
behaviour a caller could observe differently is that a refusing
`worktree-relocate` run now leaves the lease UNCLAIMED where it used to
leave the stale `relocate:` claim standing.

### Recorded, not fixed

- **N6 — a worktree root inside another lane's checkout.** Only
  equality with / containment of / containment by `repo_path` is
  refused, so relocating lane A under lane B's checkout would dirty B
  and nest two registered worktrees. Not fixed here: the invariant needs
  a live enumeration of the project's other leases (or of
  `git worktree list`) inside a pure config validator that has neither,
  which is a new mechanism rather than a widened predicate. PLAUSIBLE in
  the critique, not reproduced. Belongs with the cleanup/reclaim
  integration in **INFRA-386**.
- **N7 — the 600 s claim TTL can expire DURING phase 2.** A second
  caller would then treat the claim as stale and start a second
  concurrent `git worktree move`. There is no renewal. Low likelihood
  (git's move is a rename; a cross-device move fails fast with EXDEV,
  which `move_failed` already releases), and adding a renewal heartbeat
  is a new mechanism. Recorded so it is not a surprise; the TTL is the
  one shared `CHECKPOINT_CLAIM_TTL_SECONDS`, so any future change is a
  single constant.
- **Packet 3(b) — the `Path(lease.path).exists()` discriminator in
  `transfer_writer_in`** (`worktrees.py:2103`). The critique showed it is
  wrong in both directions: a directory recreated at the freed old path
  lets a writer transfer supersede an EXPIRED `relocate:` claim after
  the move, and an unmounted volume stops it superseding one before the
  move. The critique's own smallest fix — decide on the journalled
  intent's target being a registered worktree — needs a **git port
  inside `WorktreeLeases`**, which is a pure database class with none,
  so it is not a few lines and it is not a deletion. What B1 changes is
  the consequence: the after-the-move case now leaves the lease
  unclaimed and `worktree-relocate` answers `source_unproven` naming
  `git worktree repair`, rather than wedging. Worth fixing where the
  git port already lives (the custodian) — recorded for **INFRA-386**.
- **T1, the process-lease half.** The critique proposed deleting the
  process-lease probe along with `index.lock`. The `index.lock` check is
  deleted. The process probe is KEPT: it is the only signal that sees a
  running process the durable rows do not, the Reviewer's criterion is
  "never move a live writer", and `git worktree move` does not refuse a
  directory a process has `cwd`'d into — so deleting it would lose
  something the external action does not enforce. Its clearing hint was
  the real defect (N3) and is fixed.
