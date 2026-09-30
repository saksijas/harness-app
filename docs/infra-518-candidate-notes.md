# INFRA-518: INFRA-400 slice 4, `worktree_leases.writer_role` in role names (state A)

Base: `origin/main` a931a986 (INFRA-514, slice 2, already merged).
Slice plan and live counts: `docs/infra-400-diagnosis.md` section 1.3 and
section 2, row 4. This candidate does not edit the diagnosis (coordinator
instruction: the slices kept conflicting on it). Everything specific to
slice 4 is recorded here.

## What ships: state A

The canonical writer roles are now `builder` / `reviewer` (plus
`relinquished`, which was already role-neutral). What each binary state
does:

| State | Reads | Writes (rows and event payloads) |
| --- | --- | --- |
| pre-A (main before this) | `fable` / `sol` only | `fable` / `sol` |
| **A (this candidate)** | both spellings | `fable` / `sol` (legacy) |
| B (the flip, later) | both spellings | `builder` / `reviewer` |

All of it is in one leaf module, `src/hermes_orchestrator/writer_roles.py`.
It has no package imports, so any module can use it without an import
cycle:

- `canonical_writer_role(value)` maps `fable` to `builder` and `sol` to
  `reviewer`. A canonical name maps to itself, an unknown value is
  returned unchanged (so it never equals a role), and `None` stays
  `None`. **Every** writer-role comparison in `src` goes through this
  function.
- `writer_role_spellings(role)` returns both stored spellings for a
  parameterized `writer_role IN (?, ?)`. `writer_role_sql_in(role)`
  returns the literal `('builder', 'fable')` for fixed predicates; the
  values are module constants, never input. An unknown role matches only
  itself, so the CAS misses exactly as it did before.
- `minted_writer_role(role)` is the one place the written spelling is
  chosen, reading it off the `MINTED_WRITER_ROLES` table (`builder` ->
  `fable`, `reviewer` -> `sol`, `relinquished` -> `relinquished`) is
  state A. **The flip to state B is that table's values: a table edit,
  not a boolean.** This mirrors `manifests.MINTED_WAKE_STATUSES` and
  `project_team_names.MINTED_BOUND_STATES`.
- `worktrees.py` re-exports `BUILDER_WRITER`, `REVIEWER_WRITER`,
  `RELINQUISHED_WRITER`, `WRITER_ROLES` and the helpers. `WRITER_ROLES`
  now holds the canonical names. Its only user was the transfer
  validation, which canonicalizes first.

Lease registration used to rely on the column DEFAULT `'fable'` from
migration 0063; the diagnosis's "every insert already passes the role
explicitly; verify this first" turned out to be false. The INSERT now
names `writer_role = minted_writer_role(BUILDER_WRITER)`, so the flip
really is the one table. The DEFAULT itself stays: SQLite cannot alter a
default without rebuilding the table, and after this change no src
insert reads it.

## Site inventory (114 changed code sites, 22 src files)

Found with `grep writer_role`, `grep '"fable"\|"sol"'` and the
`writer_of` / `expected_writer` / `lease_writer_role` call shapes, then
confirmed by the AST scan below. On `origin/main` the scan flags **115**
sites; on this candidate it flags **0**.

- **Python comparisons** (routed through `canonical_writer_role`):
  `reviews.py` (21, including the `not in ("fable", "relinquished")`
  fence), `worktrees.py` (transfer, relinquish, `prove_writer`,
  `advance_submitted_candidate_in`, keep-set `active_writer`, the
  `sol_writer` obligation, `_checkpoint_claim_refusal`),
  `candidate_withdrawal.py` (5), `issue_targeting.py` (3), `cli.py` (3),
  `emission.py`, `merger_turns.py` (including `writer_of(...)[0]`),
  `codex_merger.py` (2, plus the `PendingAdmissionBinding` compare),
  `completed_turn_stall.py` (2), `merge_flow.py`, `graph_same_scope.py`,
  `pending_wake_admission.py`, `legacy_wake_requeue.py`,
  `review_holds.py`, `residual_dispositions.py`,
  `failed_launch_reseat.py`, `assignment_supersede.py`, `cells.py`,
  `handoff_permits.py`, `worktree_relocation.py`.
- **SQL predicates** (both spellings): `worktrees.py` checkpoint claim,
  claimed-checkpoint record, transfer CAS, relinquish CAS,
  submitted-candidate advance; `candidate_withdrawal.py` lease CAS;
  `cli.py` stale-candidate return; `merge_flow.py` owner-start cwd;
  `worktree_relocation.py` (2); `channel_reconnect.py`;
  `builder_seats.py`.
- **Writes** (routed through `minted_writer_role`): lease INSERT,
  transfer `SET writer_role` and the `to_writer_role` payload, relinquish
  `SET`, the withdrawal `SET` and both of its transfer receipts
  (`from`/`to`), and the `cli.py` stale-candidate return.
- **Caller literals** (`expected_writer_role="sol"`,
  `to_writer_role="fable"`, `expected_writer=("fable", n)`,
  `lease_writer_role="sol"` and three defaults) are now the canonical
  constants. The callee canonicalizes and mints them.
- **Historical payload reader:** `candidate_withdrawal.prove_withdrawal_receipts`
  (formerly `:871`) reads `from_writer_role` / `to_writer_role` of the
  immutable receipts through `canonical_writer_role`.

**Guard:** `tests/test_writer_role_spellings.py::test_no_raw_writer_role_comparison_is_reintroduced`
parses every `src` module with `ast`. Comments and docstrings are prose
and are not scanned. It fails on:

- a raw comparison of anything naming a writer role (`x.writer_role`,
  `row["writer_role"]`, `payload["to_writer_role"]`, `*_writer_role`
  names, `writer[0]`, or `str(...)` of these);
- a SQL `WHERE/AND/OR/ON ... writer_role =` (as opposed to `IN`, or a
  `SET`);
- a literal role spelling in SQL;
- literal `*_writer_role=` keyword arguments and defaults, and a literal
  `expected_writer=` role;
- literal `*writer_role` values in payload dicts.

`test_the_scan_catches_each_reintroduced_shape` proves that each of
these shapes is caught.

## Review contract

**Entry points:** `WorktreeLeases.register`, `transfer_writer(_in)`,
`prove_writer`, `claim_checkpoint` / `record_checkpoint_claimed`,
`relinquish_writer_in` and `advance_submitted_candidate_in`;
`candidate submit` (emission hand-over); `candidate-withdraw`
(`CandidateWithdrawal.withdraw_stale_submission`);
`rework-lease-reconcile` / `merge-settle` (the reviews writer return);
`WorktreeCustodian.reclaim_requested`; the capped-lane checkpoint
(`cli`); and every reader listed above.

**State change:** none new. Every write is the value it was before, now
produced by `minted_writer_role`. Every predicate matches a superset:
the stored spelling plus its alias for the same role.

**Identity and CAS:** each writer CAS still pins `(lease_id,
writer_generation)`. Every writer-role change bumps the generation
(transfer, relinquish, the withdrawal CAS and the `cli` return all do
`writer_generation + 1`). So matching either spelling of the same role
at the same generation cannot half-match a row that another writer has
moved. The mixed-spelling window that the diagnosis warned about
("dual spellings on live rows would split the CAS") is closed because
the predicate is `IN (both)`, not `= stored`.

**Replay:** withdrawal replay accepts a receipt in either spelling
(`sol->fable`, `reviewer->builder`, and mixed). A receipt that names the
wrong role still refuses `replay_receipt_mismatch` with zero writes. A
rework-reconcile replay is a no-op in every spelling state.

**Crash:** there are no new effects or transactions. Every changed
statement sits inside the transaction it was already in.

**Rollback:**

- A to pre-A is safe because A writes nothing a pre-A binary cannot
  read. The rows and payloads are the legacy spelling
  (`test_state_a_mints_the_legacy_spelling`; the transfer tests assert
  the stored `fable`/`sol`; the scan forbids a literal write).
- B to A is safe because A reads both spellings everywhere. The
  entry-point tests below seed rows and receipts in the role spelling and
  drive A over them.
- The flip must not ship while any pre-A binary still runs. A pre-A
  binary reading a `builder` row would treat the lease as not
  builder-owned and refuse.

| Case | Test (all through the real entry point) |
| --- | --- |
| Normal success, acquire | `test_writer_role_spellings.py::test_acquire_writes_the_minted_spelling_explicitly[A/B]` |
| Transfer to reviewer and back, every stored × caller spelling | `::test_transfer_to_reviewer_and_back_across_spellings` (8 combinations; checks stored value, generation, and journal `from`/`to`) |
| Stale input / wrong role, either spelling | `::test_the_wrong_role_refuses_in_either_spelling`, `::test_a_transfer_to_the_role_already_held_refuses_in_either_spelling` (zero writes) |
| Competing mutation (CAS) | `::test_the_checkpoint_claim_cas_matches_either_spelling_at_its_generation` (a stale generation loses with a byte-identical row whichever spelling was claimed; the live generation wins whichever spelling) |
| Candidate withdraw, B→A, A→B, B | `test_candidate_withdrawal.py::test_withdraws_a_reviewer_lease_in_either_spelling` (plus replay no-op) |
| Replay over immutable receipts | `::test_replay_accepts_an_immutable_receipt_in_either_spelling` (4), `::test_replay_still_refuses_a_receipt_naming_the_wrong_role` (2) |
| Rework-lease reconcile + candidate submit (CLI, real git lane) | `test_rejected_candidate_lease.py::test_rework_reconcile_and_resubmit_across_writer_role_spellings` (B→A, A→B, B; submit runs over the builder lease in the *other* spelling) |
| Reclaim (follow-on lifecycle) | `test_worktrees.py::test_reclaim_reads_either_writer_role_spelling` (3; a reviewer-held lease defers `sol_writer:<stored>`, a builder-held one settles) |
| Guard | `test_writer_role_spellings.py` scan and scan self-test |

Skipped: an interrupted external action, because no push, launch or
merge changed. Relinquish in role spelling is not driven directly (it
needs a live seat fixture). Its CAS uses the same `IN (both)` shape the
checkpoint-claim CAS test proves, and the scan covers it.

## Migration decision: none in this candidate, and none needed for the flip

State A needs no migration: it reads both spellings and writes the old
one. I also recommend **not shipping a data migration at the flip (B)**:

1. It cannot remove the alias. The 1325 `worktree.writer_transferred`
   payloads (610 `sol->fable`, 715 `fable->sol` on the copy) are
   immutable and are re-read by the withdrawal replay proof. The helper
   therefore stays for ever with or without a row rewrite.
2. It is pure risk to live work. A forward migration must bump
   `writer_generation`, which by design makes every in-flight CAS on the
   28 live leases (27 active, 1 checkpointed) lose and retry. That is the
   disruption state A exists to avoid.
3. It is not needed for convergence. After the flip, each live lease is
   rewritten in the role spelling on its next transfer, return,
   relinquish or withdrawal (each of those writes the minted value).
   Reclaimed rows are history, like the payloads.

If a later issue wants the rows tidied anyway, the SQL below is the
rehearsed pair. It should ship dormant, gated behind the flip and after
every binary is at least state A.

```sql
-- forward (flip step only; never in state A)
UPDATE worktree_leases SET
  writer_role = CASE writer_role WHEN 'fable' THEN 'builder' WHEN 'sol' THEN 'reviewer' END,
  writer_generation = writer_generation + 1
WHERE writer_role IN ('fable', 'sol');
-- inverse (also bumps: a CAS taken on the forward generation must lose, never re-match)
UPDATE worktree_leases SET
  writer_role = CASE writer_role WHEN 'builder' THEN 'fable' WHEN 'reviewer' THEN 'sol' END,
  writer_generation = writer_generation + 1
WHERE writer_role IN ('builder', 'reviewer');
```

### Rehearsal on a copy of live state (2026-09-23)

The copy was made with `sqlite3 ~/.local/share/hermes-orchestrator/state.db
".backup <scratchpad>/copy.db"`, at schema 133. The live file was never
opened for writing.

Phase 1 is plain `sqlite3` on the copy: forward, then inverse, with this
candidate's helper.

```
integrity ok
baseline spellings {('fable','reclaimed'): 217, ('fable','active'): 25, ('sol','reclaimed'): 22, ('sol','active'): 2, ('sol','checkpointed'): 1}
transfer payloads 1325 raw {('fable','sol'): 715, ('sol','fable'): 610} canonical {('builder','reviewer'): 715, ('reviewer','builder'): 610}
forward rewrote 267 spellings {('builder','reclaimed'): 217, ('builder','active'): 25, ('reviewer','reclaimed'): 22, ('reviewer','active'): 2, ('reviewer','checkpointed'): 1}
CAS taken before forward, after forward matches rows: 0
inverse rewrote 267 spellings {('fable','reclaimed'): 217, ('fable','active'): 25, ('sol','reclaimed'): 22, ('sol','active'): 2, ('sol','checkpointed'): 1}
integrity ok
REHEARSAL OK
```

The script also asserted the following:

- The canonical role of every row is unchanged by forward and by
  inverse.
- The generation is +1 after forward and +2 after inverse.
- Inverse restores every original spelling exactly.
- State A's `IN (both)` predicates select the identical live-lease set
  before forward, after forward and after inverse.
- The withdrawal reader's canonical `reviewer->builder` count equals the
  raw `sol->fable` count (610).

Phase 2 ran this binary's real `WorktreeLeases` (via `Database.open`) on
a second copy that had already been forward-migrated, i.e. a B-shaped
database:

```
prove_writer ok on 27 active migrated leases
claim_checkpoint (caller says 'fable') matched stored builder gen 2
stale pre-migration generation refused: CleanupBlocked
events unchanged by refusal: True
PHASE 2 OK
```

## Left as is (not writer_role values)

- The `sol_writer` obligation kind and `cleanup_last_reason` prefix
  (`sol_writer:<stored role>`; 2 live rows) are a reason code, not a
  writer role, and nothing matches on them. The key keeps the stored
  spelling, so after the flip new rows read `sol_writer:reviewer`.
  Renaming the prefix goes with the flip or slice 8.
- `candidate_withdrawal`'s `lease_custody` payload field (`"fable"` /
  `"returned_from_sol"`) is write-only provenance with no src reader.
  It belongs with slice 7 (provenance strings).
- Refusal and display text (`"not fable"`, `"fable lease of ..."`) is
  slice 8. `handoff_permits` keeps its message text literally so that
  existing matchers still hold.

## Tests run

All were run in the foreground, one heavy run at a time on the host,
after rebasing onto a931a986.

| Selection | Result |
| --- | --- |
| `test_worktrees`, `test_worktree_writer_transfer`, `test_candidate_submit_descendant`, `test_rejected_candidate_lease`, `test_candidate_withdrawal`, `test_writer_role_spellings`, `integration/test_worktree_cleanup`, `test_handoff_permits` | 608 passed, 1 failed (pre-existing, below) |
| `test_reviews -k lease`, `test_cells -k lease` | 47 passed |
| `test_merger_turns`, `test_codex_merger`, `test_cli` `-k "writer or lease or sol or withdraw or rework or checkpoint"` | 208 passed, 1 failed (pre-existing) |
| Suites of the other touched modules (`test_assignment_supersede`, `builder_seats`, `channel_reconnect`, `completed_turn_stall`, `emission`, `failed_launch_reseat`, `graph_same_scope`) | 499 passed, 1 failed (pre-existing) |
| (`test_issue_targeting`, `legacy_wake_requeue`, `merge_flow`, `pending_wake_admission`, `residual_dispositions`, `review_holds`, `worktree_relocation`) | 531 passed |
| `test_command_surface_names` | 26 passed |
| `ruff check` on every changed `.py` | clean |

The following tests fail identically on an export of `origin/main`
a931a986 with this candidate's diff absent. None of them touches writer
roles.

- `test_handoff_permits.py::test_launcher_option_vocabulary_matches_the_real_parser`
  (`candidate` / `candidate-ready` option vocabulary)
- `test_codex_merger.py::test_ponytail_guard_binds_nowhere_but_the_managed_sol_boundary`
  (`claude.py` imports the guard)
- `test_assignment_supersede.py::TestSupersedeCoordinatorOrigin::test_supersedes_acknowledged_packet_with_coordinator_provenance`

One existing expectation changed:
`test_cli.py::test_capped_lane_checkpoint_runs_the_custodian_on_a_fable_owned_lane`.
The caller now passes `("builder", 1)` to the custodian's claim, and
the claim CAS matches either stored spelling.
