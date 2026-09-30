# Adopt an activated configuration revision

Canonical terms: `--runtime-sha`/`RUNTIME_SHA` names a canonical Commit;
`--generation` names a canonical Epoch; the adopted `config/` snapshot
(and its `before_hashes`/adopted hashes) is a canonical Version. This
runbook introduces no new Role; it is Core's own config-revision
mechanism. See `docs/superpowers/specs/2026-09-08-harness-canonical-contract.md`
Section 7 (reserved terms).

INFRA-276. The supervised daemon runs code from the immutable runtime
artifact of the active activation (`<state_dir>/runtimes/<sha>/`), but
loads configuration from the external live config repository named by
`--repo-root`. Those two can drift: a merged, activated commit can carry
a new `config/policies.yaml` (for example an experiment cohort) while
the live repository still holds the old tracked baseline. `config-adopt`
is the one supported, reversible transition that closes that gap.

## What it does

```bash
hermes-orchestrator config-adopt \
  --runtime-sha <exact active sha> --generation <active generation> \
  --path config/policies.yaml --plan --json
```

`--plan` is a pure read. It refuses or reports, and never changes a file:

- the SHA (and generation, when given) must name the ACTIVE activation,
  and the artifact on disk must carry that exact `RUNTIME_SHA`;
- every `--path` must be a tracked, repo-relative path under `config/`
  that exists in the artifact; local overrides (`*.local.*`) are never
  adoptable and every unlisted path is preserved byte-for-byte;
- every target path whose bytes would CHANGE must be clean (`git status
  --porcelain` empty for that path; a modified, staged, or untracked file
  at the path refuses `dirty`); a path that already carries the artifact's
  exact bytes is never refused for dirt (INFRA-417: nothing there can be
  lost, and adoption never commits in the target, so every previously
  adopted path is dirty), and neither is a changing path whose current
  bytes are exactly what the target's most recent `verified` adoption OF
  THAT PATH wrote -- a path adopted earlier and left out of later
  adoptions is still recognised
  (the adopter's own journaled, backed-up write -- a hand edit on top of
  it still refuses `dirty`); dirt elsewhere in the live repository is
  tolerated, never repaired. Clearing a `dirty` refusal (the message
  names it): commit the path in the config root's own git repository,
  then rerun. Never `git restore` it -- adoption does not commit there, so
  a restore discards every adopted version of the path;
- the merged settings (target `config/` with the allowlisted paths
  overlaid) must load: unknown experiment projects, an invalid version-2
  role topology, or invalid provider/profile references refuse.

The plan prints the exact before/after SHA-256 of every adopted path and
the expected effective policy and topology.

`--apply` runs the journaled protocol (`config_adoptions` table plus
`config_adoption.<state>` events): `intended` -> `validated` -> backup of
the exact prior bytes under `<state_dir>/backups/config-adopt-<id>/` ->
atomic per-file replace -> `applied` -> supervised fleet restart through
the same lifecycle `runtime-activate --apply` uses -> `restarted` -> the
freshly started daemon's own `daemon.started` read-back must carry the
adopted hashes, the preserved hashes, and the expected policy/topology
-> `verified`.

`--apply` is idempotent (INFRA-417): when nothing would change and the
target's latest settled adoption is the `verified` one of these exact
paths and bytes, it returns that adoption (`reason: already adopted;
nothing was changed or restarted`) -- no new journal row, no restart. A
first adoption of bytes the target already carries still runs the whole
protocol -- including one restart of the daemon and the operations console
(seats are not killed) -- and that run is what journals and proves them;
schedule it in the same quiet window as the activation.

Any failure after the replace (restart failure, no startup proof, or a
read-back that does not match) restores the exact prior bytes, restarts
the fleet again, proves the prior configuration is running, and records
`rolled_back`. Anything that cannot be proven either way is `ambiguous`
and exits non-zero; inspect the journal row and the backup directory
before retrying.

## Single-writer claim (Reviewer corrections 9c58ced3, e8ea916c, and review correction 7d428819)

`--apply` acquires a durable, CAS-based claim on the normalized
`--repo-root` before it touches anything: `config_adoption_claims` has
one row per target root, and a second `--apply`/`recover()` against the
same target while that claim is live and unexpired refuses with
`TARGET_CLAIMED`, naming the holder (pid, host, execution id, adoption
id, expiry).

**Ownership is scoped to the EXECUTION, not the adoption.** Each
`ConfigAdopter` instance's run carries its own `execution_id` (a fresh
uuid, exposed as `ConfigAdopter.execution_id`); the claim row is keyed
on it. A live, unreleased, unexpired claim held by a DIFFERENT
execution always refuses -- even a `recover()` working the SAME
`adoption_id` a still-live `--apply` is applying is a different
execution and gets exactly the same `TARGET_CLAIMED` refusal (Reviewer
correction e8ea916c closed a gap where comparing `adoption_id` instead
let a same-ID recovery attempt slip straight past a live claim). A
claim already owned by this execution is always refreshed/moved to a
new `adoption_id` without any liveness check -- this is how one
`recover()` call settles several nonterminal rows for the same target
in sequence.

The claim's lifetime is `verify_timeout_seconds * 4 + 120` seconds and
is refreshed at every journal transition, so a genuinely running apply
never loses it mid-flight. A claim survives its owner only if the owner
crashed: a claim whose lease has expired, or whose owner pid is
provably dead **on the same host** (a claim from a different host is
never treated as dead -- liveness cannot be proven remotely), is taken
over and a `config_adoption.claim_recovered` event is journaled.

Every journal transition (`ConfigAdopter._journal`) is fenced on this
claim: it re-checks, in the SAME transaction, that this execution is
still the live, unreleased holder before writing anything, and refuses
to journal (raising, never silently stamping a row it no longer owns)
once the claim is lost.

**The ownership check and the file effect are ONE critical section
(review correction 7d428819).** An earlier version of the fence
checked ownership immediately before each file replace/restore as a
SEPARATE, unlocked read -- which still left a window: an execution
suspended (GC pause, descheduled thread, slow disk) between that check
and the actual write could resume after its lease expired and recovery
had already restored/removed the file, and overwrite it anyway.
`ConfigAdopter._effect_under_claim` closes this by running the
ownership SELECT and the filesystem mutation (`_write_atomic`/
`os.replace`, a restore write, or an unlink) inside the SAME
`BEGIN IMMEDIATE` transaction on `config_adoption_claims` that
`_acquire_claim` itself uses to take over a claim. SQLite grants that
write lock to only one side at a time, so a concurrent takeover cannot
even READ the claims row until this transaction commits or rolls back;
once it commits with a new owner, the very next effect's ownership
check (or a stale execution resuming mid-effect) observes the change
and raises `ConfigAdoptionFailed` -- WITHOUT the mutation ever running.
There is no other, unlocked ownership read for these effects. Every
path replacement in `_apply_files`, and every restore and unlink in
`_restore_files` (used by both a live rollback and `recover()`), goes
through this critical section; each also refreshes the claim's
`expires_at` before committing, bounding lease expiry across a long
file loop. `Database.open`'s `busy_timeout` (5 seconds) is what makes a
waiting takeover actually BLOCK on this lock rather than immediately
raising "database is locked" -- comfortably longer than one file
effect (a read, a write, and a small journal update).

Immediately after acquiring the claim -- before the backup is written
or any byte replaced -- the **complete current `config/` inventory** is
compared to the journaled plan's full snapshot at plan time
(`ConfigAdoptionPlan.before_inventory`): not just previously known
paths, but every path, so a file created after planning (a new local
override, a newly added `providers.yaml`/`profiles.yaml`) is exactly as
much a divergence as a changed or deleted one. Any mismatch refuses
with `TARGET_DIVERGED`, listing exactly which paths were added,
removed, or changed, and mutates nothing. The backup itself is then
hashed and required to equal the journaled `before_hashes` before any
file is replaced; the backup's hashes are recorded on the row
(`backup_hashes_json`) as durable proof of what a later restore
actually restores from.

`adopt()` also re-checks, atomically under its own just-acquired claim,
for any OTHER nonterminal row on the same target and refuses
`RECOVERY_REQUIRED` if one exists (releasing the claim it just took and
journaling its own attempt `refused`) -- this closes a plan-to-claim
race where one execution plans while nothing is nonterminal, a second
execution claims, journals through `applied`, and dies before its
first replace; the first execution's `adopt()` may take over that dead
claim, but must discover the second execution's unsettled row before
proceeding, not silently overwrite it. Likewise, `recover()` re-reads
each row's CURRENT state on the same connection that just acquired its
claim, so a row settled by someone else between the initial (unlocked)
lookup and claim acquisition is left untouched rather than restored a
second time.

## Crash recovery: `config-adopt --recover`

A process or host loss between `intended` and `verified`/`rolled_back`
leaves a row nonterminal. **`--plan` and `--apply` both refuse with
`RECOVERY_REQUIRED` while any nonterminal row exists for `--repo-root`**
-- settle it first:

```bash
hermes-orchestrator config-adopt --runtime-sha <sha> --recover --json
```

`recover()` settles every nonterminal row for the target, oldest first,
under the same single-writer claim (taking over a stale one exactly as
`--apply` would):

- `intended`/`validated` rows never mutated the target (the backup, if
  any, is a side file, not a target byte): if the target still matches
  the journaled plan, the row is settled `refused`
  (`INTERRUPTED_BEFORE_MUTATION`); if it has since diverged for any
  other reason, it is `ambiguous`.
- `applied`/`restarted` rows may have mutated the target, fully,
  partially, or not at all -- `applied` is now journaled BEFORE the
  per-file replace loop runs, precisely so a crash mid-loop is caught
  here. The backup is re-verified against `before_hashes` (a missing or
  corrupt backup is `ambiguous`), every adopted path is restored from
  it, the restore is verified, and the fleet is kickstarted and proven
  exactly like a live rollback -- `rolled_back` on a complete proof,
  `ambiguous` (raising) otherwise.

`recover()` is idempotent: once nothing is left nonterminal it returns
an empty list.

**Recovery runs BEFORE `load_settings` ever validates the live target
(Reviewer correction e8ea916c, packet 2).** A multi-file adoption
interrupted mid-sequence -- say between `config/policies.yaml` and
`config/projects.yaml` in sorted order -- can leave the live target
temporarily INVALID for `load_settings` (an experiment now referencing
a project that does not exist yet, because `projects.yaml` was never
reached). If recovery were gated behind a successful `load_settings`,
it could never run at all. So both `config-adopt --recover` and
`reconcile` resolve ONLY `target_root` and `state_dir` -- exactly what
`load_settings` itself would resolve first -- open the state database
directly, and run `ConfigAdopter.recover()` from that durable
identity alone, entirely before `main()`'s own `settings =
load_settings(...)` call:

- `config-adopt --recover` never calls `load_settings` at all; it
  prints the recovery reports and exits.
- `reconcile` runs this same early recovery pass unconditionally, folds
  its result into `config_adoptions_recovered` in the payload, and only
  THEN calls `load_settings` -- which now validates the restored,
  correct configuration -- before the rest of `reconcile` proceeds. (It
  no longer recovers a second time after `service.start()`; that would
  just be settling the same rows twice.)

A recovery failure (an `ambiguous` row, or an unexpected error) is
reported -- as a typed, non-zero exit for `--recover`, or in the
payload for `reconcile`, which still completes if `load_settings`
subsequently succeeds.

**The supervised daemon's own startup path must NEVER call `recover()`**
-- recovery restarts the same fleet being started, which would restart
the calling process mid-protocol. It belongs only at an external
boundary: `config-adopt --recover`, or `reconcile`.

## Identity and the mandatory read-back

A read-back -- on apply, rollback, AND recovery -- must carry a
`repo_root` that names the exact adopted `--repo-root`, compared after
normalizing both with `Path(...).expanduser().resolve(strict=False)`.
Byte-identical config hashes read back from some OTHER repository (for
example a daemon started against the wrong `--repo-root`) do not prove
the supervised process loaded from the target that was adopted, and
refuse/roll back on mismatch.

A rollback or recovery proof is held to exactly the same bar as an
apply proof: a startup event whose `effective_config` is missing, or
present but not a mapping carrying `hashes`, `policy`, `topology`, and
`repo_root`, is `ambiguous` and raises -- it is never accepted as a
successful `rolled_back`.

## What it never does

- It never runs `git pull`, `git reset`, or `git checkout` against the
  live repository.
- It never makes the immutable runtime artifact the config authority
  implicitly; the artifact is only ever an explicit, exact source.
- It never touches local override files or any path not on the
  allowlist.

## Read-back

The running daemon journals `effective_config` on its `daemon.started`
event: the SHA-256 of every file under `config/`, the effective policy
(mode and experiment cohorts), and the topology summary. A generation
whose code predates INFRA-276 records no read-back, so an adoption
against it rolls back with an explicit reason: activate a runtime that
carries the read-back first, then adopt.
