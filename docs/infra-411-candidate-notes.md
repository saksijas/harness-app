# INFRA-411: manifest identity is the content digest

Short candidate notes for the review contract (`docs/review-contract.md`).

## 1. The identity rule now

**A manifest's identity is its CONTENT DIGEST, and nothing else.**

`read_manifest_snapshot` (`manifests.py:372`) is the only way any
consumer reads a manifest, and it proves, in one call, that the file:

- is named `<eventId>.json` and sits directly inside the resolved state
  root, is not a symlink and is a regular file (`manifests.py:390-414`);
- is not writable, checked on the OPEN DESCRIPTOR, unconditionally
  (`manifests.py:417`);
- has an identical stat before the read, after the read and on the path
  the read used -- the torn-read guard (`manifests.py:419-428`);
- hashes, over exactly the `before.st_size` bytes read, to the
  `expected_digest` the caller recorded at publication or delivery
  (`manifests.py:431-436`).

The stat fields -- `st_dev`, inode, size, `mtime_ns`, mode -- are
**advisory**. `ManifestIdentity` (`manifests.py:158`) is now simply the
record of what was observed, written to the `manifest_*` columns.
Nothing compares them against a stored record: not a CAS predicate, not
a row-versus-row check, not `read_manifest_snapshot` itself. (The
candidate also carried an advisory drift log, `note_identity_drift`,
fed by a `stored_identity=` argument and `identity_from_row`; the
post-merge cleanup deleted all three -- after a reboot every stored
record differs and nothing re-stamps them, so the line repeated per
wake per heartbeat forever and named nothing an operator could act on.)

### Why the digest alone is sufficient

The argument is the independent critique's, and it rests on the checks
above:

- **Mode adds nothing.** `manifests.py:417` refuses `st_mode & 0o222`
  outright, on the descriptor. A stored `manifest_mode` could only ever
  distinguish `0444` from `0555`, which no settlement cares about.
- **Size is implied by the digest.** `manifests.py:419-431` hashes
  exactly `before.st_size` bytes and requires before/after/current stat
  equality within the read, so a SHA-256 match already fixes the length.
- **Inode, `mtime_ns` and `st_dev` uniquely detect only one thing**: a
  *byte-identical* manifest for the same eventId at a new inode. That is
  not a threat to the property being protected ("the manifest the
  Reviewer judged is the manifest being settled") -- the judged artifact
  IS the content, the filename is pinned to the eventId
  (`manifests.py:447`), the path is confined to the resolved root, and
  symlinks and non-regular files are already refused. It is also exactly
  what restoring or relocating the state directory produces.
- **Every blocking site already passed the digest.** All ten sites that
  used to pass `expected_identity` also passed `expected_digest`; not
  one was stat-only. So deleting the stat comparison removes no case
  that the digest did not already decide.

### What it cost to make them blocking

A host reboot renumbers a mounted filesystem's `st_dev` (the live case:
16777231 -> 16777232 at ~21:12 UTC on 2026-09-20). Restoring or
relocating the state directory -- `settings.state_dir / "manifests"`,
not a worktree, so INFRA-385's relocation does not touch it, but
operator state repair does -- keeps content, size and mode, keeps
`mtime_ns` under `tar -p` / `rsync -a` / `cp -p`, and **never** keeps
the inode. Either way the manifest is provably the same file and
settlement-time admission refused `admission_race` **forever**, with no
supported clearing command: `wake-reattest` (since deleted) refused
`NOT_PENDING` for a `delivered` wake, so the only exit was hand SQL under operator
discretion (receipt
`operator-backups/pr2-3032-manifest-device-fix-receipt-20260921.json`).
That is the 1ALL-3032 outage.

## 2. Decision record: deletion, not a second mechanism

The issue's Boundary 3 asked for a supported command that corrects a
**delivered** wake's stored identity in one guarded, audited step. The
critique offered two exits: honour Boundary 3 with a delivered-wake
identity reseed, or **delete the check and let the digest decide**.

**We took the deletion.** Per the operator direction ("prefer deleting a
check to adding one"; "every fail-closed state needs a supported
clearing command"), a reseed command would be a second mechanism
guarding a state that need not exist. Boundary 3 is now structurally
moot for **every** stat field, not merely for the device: there is no
fail-closed state left for any stat drift, so there is nothing to clear
and no command to add. A genuine identity change -- different bytes --
still fails closed on the digest, exactly as before, and that is a
refusal an agent should never be able to clear.

No new table, no new CLI verb, no migration. (Boundary 2's active
search, kept for the record, is in section 5.)

## 3. Every consumer, made consistent

Line numbers are as of candidate `89453fa3`. Rows marked *(since
deleted)* were removed by the post-merge cleanup; every site that says
"advisory `stored_identity`" now simply reads with `expected_digest`.

| Site | What changed |
| --- | --- |
| `manifests.py:158` `ManifestIdentity` | now the five OBSERVED stat fields, advisory; docstring states the one rule and why it is sufficient |
| `manifests.py:351` `ManifestSnapshot` | the separate `device` field folded back into `identity` |
| `manifests.py:372` `read_manifest_snapshot` | `expected_identity` + `expected_device` replaced by ONE advisory `stored_identity`; the identity REFUSAL is deleted |
| `manifests.py:419-428` | the within-read stat equality kept, widened to five fields (`st_dev` added; torn-read guard, not stored identity) |
| `manifests.py:478` `identity_from_row` *(since deleted)* | rebuilt all five stat fields from a row or a stall marker |
| `manifests.py:496` `note_identity_drift` *(since deleted)* | was `note_device_drift`; covers any stat field, logs, never refuses |
| `manifests.py:522` `_observed_identity` | was `_full_identity`; returns the record directly |
| **deleted** `manifests.row_identity_matches` | no blocking purpose left |
| `codex_merger.py:1644` `_manifest_binding_holds` | stat comparison deleted; reads with `stored_identity=identity_from_row(row)` (`:1679`) |
| **deleted** `PendingAdmissionBinding.manifest_identity` | nothing read it after the CAS terms went |
| `codex_merger.py:4525` `register_wake.payload_conflicts` | stat comparison deleted |
| `codex_merger.py:4625/4688/4743` `register_wake` writes | still record all five columns, from the freshly observed advisory values |
| `codex_merger.py:5169` delivery CAS (`record_pending_wake_admission`, `:5031`) | keeps `project_key`, `event_id`, state, receipt, `manifest_path` and `manifest_digest`; the four stat terms dropped |
| `codex_merger.py:5765` settlement CAS (`admit_wake`, `:5597`) | same -- **this is the statement that refused 1ALL-3032** |
| `codex_merger.py:6155` pending fallback re-read | advisory `stored_identity` |
| `completed_turn_stall.py:385` `_guard_owed` | marker-vs-row stat comparison deleted; advisory read at `:427` |
| `completed_turn_stall.py:797` `_bind` | advisory `stored_identity` (`:815`) |
| `completed_turn_stall.py:1140` `_stall` | row comparison and CAS stat terms dropped (`:1230`); advisory read at `:1201` |
| `completed_turn_stall.py:1316` stall marker payload | still records all five columns (diagnosis only), copied from the row inside the CAS transaction; `_Bound.manifest_identity` *(since deleted)* |
| `merger_turns.py:3620` reviewer-fix successor proof | advisory `stored_identity` |
| `merger_turns.py:3901` successor advance write | still records all five columns |
| `reviews.py:1375`, `reviews.py:2729` | advisory `stored_identity` |
| `pending_wake_admission.py:442` | advisory `stored_identity` |
| `review_holds.py:1203` `_sealed` | advisory `stored_identity` |
| `wake_reattestation.py:294` *(since deleted)* | unchanged guard; module docstring and CLI help made truthful (section 6) |

Readers that never compared a stat identity are untouched:
`candidate_withdrawal.py:1920/2261`, `cli.py:14305/21496/21550`,
`legacy_wake_requeue.py:346`, `merger_turns.py:3189/3831/4226`,
`review_intake.py:688`, `reviewer_delivery_preflight.py:270`,
`reviewer_fix.py:675`.

**CAS safety.** None of the dropped columns is indexed
(`migrations/0004_wake_deliveries.sql`), so no index plan or uniqueness
guarantee changes. All three statements still pin `project_key` AND
`event_id` AND the state AND `manifest_digest` (plus their receipt and
payload terms), so the one-winner property is unchanged.

**Stale rows.** Nothing reads a stored stat field as authority, so
pre-existing rows -- including the hand-repaired 1ALL-3032 row -- trip
nothing. No migration is required. The columns stay `NOT NULL` and keep
being written.

## 4. Skipped deliberately (and why)

- `manifests.write_manifest` still compares `(st_dev, st_ino)` between
  `fstat` on its own descriptor, the temporary name and the published
  link. That is a same-instant "is this the file I just wrote" check
  inside one publication, not durable identity: no reboot and no restore
  can land between those three syscalls.
- The within-read stat equality inside `read_manifest_snapshot` is kept
  for the same reason -- it detects a file mutating DURING the read, and
  is never compared against anything stored. It was in fact WIDENED from
  four fields to five: `_observed_identity` includes `st_dev`, which the
  deleted `_full_identity` left out. Harmless -- two of the three stats
  are on one descriptor and the third is same-instant, so no reboot or
  remount can land between them.
- `graph_lifecycle._observe_directory_id` / `CheckoutRevalidationToken`
  use `(st_dev, st_ino)` as a within-operation revalidation token
  (observed at resolution, re-checked moments later at the write
  boundary, never persisted). INFRA-371 already made the durable
  worktree identity a marker-file uuid for exactly this reason.
- `native_supervisor.directory_identity_fingerprint` and
  `remote/views._open_file_identity` likewise compare within one launch
  or one process lifetime. None of these can span a reboot or a restore.

## 5. Active search before building anything (Boundary 2)

Searched: `worktree_identity_reseeds` (table, migration
`0124_reseed_identity_index.sql`), its writers
(`graph_lifecycle._append_identity_reseeded`, `WorktreeLeases.register_in`,
`SubagentPackets.create`, `resolve_checkout_for_write`), the
`work-graph repair-worktree-identities` CLI, `worktree_identity` in
`0123_worktree_identity.sql`, and `wake_reattestations` +
`wake_reattestation.py` + the `wake-reattest` CLI.

**Finding.** `worktree_identity_reseeds` is *not* an "identity was
corrected, here is the receipt" mechanism. It is a dedupe projection
added by INFRA-371 correction 34c0d70b: one row per reseeded
`wt:phys:<uuid>` identity naming the single event that journaled it, so
a live write boundary's "is this already journaled?" check is a primary
key seek instead of a JSON scan of `events`. It has no prior/new value,
no guard predicates, no operator entry point, and its key is a worktree
identity string, not a `(project_key, event_id)` wake. Extending it to
manifest identity would mean inventing the correction semantics, not
reusing them.

The shape that *does* already exist for exactly this is
`wake_reattestations` (migration `0083_reboot_reassociation.sql`). The
table is kept for history and not extended: after section 1 there is
nothing for it to correct.

## 6. `wake-reattest`: deleted

The candidate kept `wake-reattest` and only made its help and docstring
truthful. The post-merge cleanup deleted it: the `wake-reattest` verb,
`wake_reattestation.py` and `tests/test_wake_reattestation.py` (plus the
one `tests/test_cli.py` case that drove it). Reason: it was the LAST
blocking stat comparison in `src` -- it refused `METADATA_DRIFT` when the
inode, size, `mtime_ns` or mode differed, i.e. on exactly the state-dir
restore it claimed to cover, with no clearing command -- and nothing
blocks on the stat columns any more, so it had no job. No repair is
needed: the manifest's content digest is its identity.

Kept: the `wake_reattestations` table and migration
`0083_reboot_reassociation.sql` (audit history; still counted by the
Reviewer-thread reference accounting), and every existing write of the
advisory `manifest_*` columns (`NOT NULL`).

## 7. Integration with INFRA-401 (resolved)

INFRA-401 (`2deb2705`) merged before this change and landed digest-only:
`administrative_wake_delivery.py` reads the wake's registered
`manifest_digest` and never compares a stat column, so the blocking
`manifest_device` comparison and its "re-attest it first" refusal text
that an earlier revision of that branch carried do not exist on `main`.
Nothing is left to drop. The one stale sentence the merge did bring in
-- a docstring paragraph claiming other readers still pass
`expected_identity` and repair with `wake-reattest` -- was deleted in the
post-merge cleanup.

## 8. Review-contract cases

Changed operations: `CodexMerger.admit_wake` (`codex_merger.py:5597`)
and `CodexMerger.record_pending_wake_admission` (`codex_merger.py:5031`)
-- CAS predicate narrowed to the content digest; `CompletedTurnStalls`
stall CAS (`completed_turn_stall.py:1140`) -- likewise; and every
identity re-read listed in section 3.

- **Entry points**: `MergerTurnService.submit_review` (settlement-time
  admission -- the live failure), `PendingWakeAdmissions.reconcile`
  (delivery-time), `CompletedTurnStalls.release` (stall and owed
  replay), `ReviewHolds.reassess` (sealed re-read), `ReviewService`
  verdict recovery and stranded-lease reconciliation.
- **State change**: unchanged in every case; only the predicate that
  decides whether the same transition may commit is narrower.
- **Identity and revision checks**: the manifest's content digest,
  proven inside the same compare-and-set, plus every payload and receipt
  term that was there before.
- **Retry/recovery**: unchanged. A stat-only drift now simply succeeds;
  a content change still leaves the wake `delivered` and retryable with
  no terminal write.
- **Refusal behavior**: unchanged typed reasons, zero writes.

Cases covered by tests (all through real entry points, against real
manifest files on a real migrated SQLite database):

| Case | Test |
| --- | --- |
| Normal success: device, inode, size, mtime_ns and mode column drifts, and a real byte-identical republication at a NEW inode, all settle `submit_review` -> merged/completed | `tests/test_merger_turns.py::test_settlement_admission_settles_through_every_stat_drift` (6 parameters) |
| Stale input: a CONTENT change still fails closed, with ZERO writes -- the WHOLE `wake_deliveries` row and `count(*) FROM events` both unchanged | `tests/test_merger_turns.py::test_settlement_still_fails_closed_on_a_content_change` |
| Delivery-time half (pending wake), including the replacement landing DURING the owner read | `tests/test_pending_wake_admission.py::test_a_stat_drift_alone_still_reconciles_to_delivered` (7 parameters) |
| Stall CAS (delivered wake, owner continuation) | `tests/test_completed_turn_stall.py::test_a_stat_drift_alone_still_stalls_and_retries` (6 parameters) |
| Owed continuation replay after a crash, with the manifest restored at a new inode meanwhile | `tests/test_completed_turn_stall.py::test_an_owed_replay_survives_a_byte_identical_manifest_at_a_new_inode` |
| Sealed re-read (hold reassessment), both ends | `tests/test_review_holds.py::test_a_stat_drift_alone_never_refuses_a_reassessment` (12 parameters) and `test_every_registered_identity_field_is_reproven` (digest, status, base_sha, branch) |
| Stranded Sol lease reconciliation through a new inode | `tests/test_reviews.py::test_stranded_sol_lease_reconciliation_accepts_a_manifest_at_new_inode`; the digest refusal one test above is unchanged |
| The reader itself: a new inode reads as the same manifest; a content change refuses | `tests/test_manifests.py::test_identical_bytes_at_a_new_inode_are_the_same_judged_manifest`, `::test_replacement_before_open_is_rejected_by_the_durable_digest` |
| Duplicate/replay and competing mutation on the touched CAS statements | unchanged; the existing two-connection one-winner and replay tests in each suite still pass |

*Interrupted external action* is untouched -- no external effect is
added, removed or reordered.

## Independent critique of `99122177`: what it changed

Verdict was SHIP WITH FOLLOW-UPS, three MINOR.

- **MINOR-2, the stall marker copied five columns of the adjacent row
  verbatim.** Confirmed: the marker is appended in the same transaction,
  beside that very `wake_deliveries` row, and the guard that reads it
  back compares none of them. Change: the five `manifest_*` keys are
  gone from the marker payload
  (`completed_turn_stall.py:1303-1309`). Test:
  `tests/test_completed_turn_stall.py::
  test_a_stat_drift_alone_still_stalls_and_retries` (all six
  parametrizations) now asserts the marker carries none of them while
  the row is still left exactly as found -- seen failing first on the
  old verbatim-copy assertion.
- **MINOR-1, `manifest_*` is a write-only NOT NULL representation.**
  Partly fixed, as the critique's smallest option: `ManifestIdentity`'s
  docstring (`manifests.py:184-194`) now says the stored values are not
  authoritative for diagnosis either -- a row is stamped at registration
  and re-stamped only when a resubmission rewrites it
  (`merger_turns.py:4096-4110`, `codex_merger.py:4710`/`:4765`), so
  after a reboot or a state-directory restore every existing row holds
  values that no longer describe the file. Dropping the five columns
  needs a migration on NOT NULL columns and is left as a follow-up
  issue; it is not a fail-closed state, since nothing reads them.
- **MINOR-3, the head was 3 commits behind `origin/main`.** Change:
  merged `origin/main` (`0ec82b5f`), no conflicts.
