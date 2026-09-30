# INFRA-429 — index `events` by (event_type, aggregate_id) — candidate notes

## The live index this migration adopts

The live database (`~/.local/share/hermes-orchestrator/state.db`, schema 129)
already carries a hand-created repair index. Read read-only before anything
was written:

```
sqlite> select sql from sqlite_master where name='events_type_aggregate_idx';
CREATE INDEX events_type_aggregate_idx ON events(event_type, aggregate_id, sequence)
```

It is **three** columns, not the two the issue title names: the trailing
`sequence` is load-bearing, because every per-tick probe that uses this index
either orders by `sequence`, takes `MAX`/`LIMIT 1` over it, or compares it.
Migration 0130 uses that exact name and that exact column list and order, so
applying it to the live database is a no-op adoption rather than
`index events_type_aggregate_idx already exists`.

## Migration number

`src/hermes_orchestrator/migrations/0130_events_type_aggregate_index.sql`.

Main's highest shipped migration is 0129 (INFRA-396). 0125 and 0126 are
reserved by unmerged lanes (INFRA-385 and INFRA-386) and are deliberately not
reused. 0130 is the next free number; the live database is at 129, so 0130 is
the one pending version it will apply.

The statement is a single

```sql
CREATE INDEX IF NOT EXISTS events_type_aggregate_idx
    ON events(event_type, aggregate_id, sequence);
```

following the shape of 0122's `github_merge_effect_inclusions_effect_idx`.

**Runner behaviour, confirmed by reading `Database._apply_migrations`:** the
runner takes its own `BEGIN IMMEDIATE` per unapplied version, splits the
script with `_migration_statements` (SQLite's own tokenizer) and executes each
statement inside that transaction; the script's own `BEGIN`/`COMMIT` are
translated by `_within_runner_transaction` into the runner's
`migration_script` savepoint. A `CREATE INDEX IF NOT EXISTS` is an ordinary
DDL statement there: on a fresh database it creates the index, on the live
database it does nothing, and in both cases the version's ledger insert is the
statement that makes the version durable. Proven by
`test_migration_0130_adopts_an_identically_defined_existing_index`, where the
whole open reports `total_changes == 1` — the ledger row and nothing else.

## Profile

`events` is the only large table: **101,243 rows**. The next largest table in
the live database is `control_operations` at 6,942, then `process_leases`
3,135 — none of them is scanned per tick.

Before/after plans are real `EXPLAIN QUERY PLAN` output: "before" from a
database built by applying migrations 0001–0129 (no 0130), "after" from the
live database read-only, which already carries the index.

| Query (per-tick path) | Before | After |
| --- | --- | --- |
| `post_merge.py:275` successor_pending probe | `SCAN events` | `SEARCH events USING COVERING INDEX events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `post_merge.py:320` merge.advanced probe | `SCAN events` | `SEARCH … COVERING INDEX events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `post_merge.py:899` applier_spawned newest | `SCAN events` | `SEARCH … events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `post_merge.py:937` applier claim state | `SCAN events` | `SEARCH … COVERING INDEX events_type_aggregate_idx` + temp b-tree for ORDER BY |
| `merger_turns.py:1936` graph_blocked probe | `SCAN events` | `SEARCH … COVERING INDEX events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `merger_turns.py:2232` coordinator_action_held probe | `SCAN events` | `SEARCH … events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `channel_hub.py:2089` fallback renewal count | `SCAN events` | `SEARCH … COVERING INDEX events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `channel_hub.py:2211` renewal window (`aggregate_id` + `event_type IN`) | `SCAN events` | `SEARCH … events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `channel_hub.py:2032` fallback attempt join | `SCAN claim` + `SEARCH attempt` (no index) | `SEARCH claim USING COVERING INDEX events_type_aggregate_idx (event_type=?)`; subquery `SEARCH attempt … (event_type=? AND aggregate_id=?)` |
| `administrative_wake_delivery.py:1427` admission catch-up | `SCAN events` | `SEARCH … events_type_aggregate_idx (event_type=?)` + temp b-tree |
| `administrative_wake_delivery.py:418` wake_delivery newest | `SEARCH … events_aggregate_idx (aggregate_type=? AND aggregate_id=?)` | `SEARCH … events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `credential_renewal.py:1592` trigger settled | `SEARCH … events_aggregate_idx (aggregate_type=?)` | `SEARCH … events_type_aggregate_idx (event_type=?)` |
| `credential_renewal.py:3363` ownership head (NOT EXISTS subquery) | subquery `SEARCH closed … events_aggregate_idx (aggregate_type=? AND aggregate_id=? AND sequence>?)` | subquery `SEARCH closed … events_type_aggregate_idx (event_type=? AND aggregate_id=? AND sequence>?)` |
| `lead_intake.py:1556` nudge claim probe | `SEARCH … events_aggregate_idx (aggregate_type=? AND aggregate_id=?)` | `SEARCH … events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `graph_lifecycle.py:6253` completion-deferred newest | `SEARCH … events_aggregate_idx (aggregate_type=? AND aggregate_id=?)` | `SEARCH … events_type_aggregate_idx (event_type=? AND aggregate_id=?)` |
| `response_watchdog.py:3228` account_switch begun | `SEARCH … events_aggregate_idx (aggregate_type=?)` | `SEARCH … events_type_aggregate_idx (event_type=?)` |
| `response_watchdog.py:453` switch settled join | `SEARCH begun … events_aggregate_idx (aggregate_type=?)` | `SEARCH begun … events_type_aggregate_idx (event_type=?)` |

**After 0130 no per-tick query plans as a full SCAN of a large table.** The
ten `SCAN events` rows above were each 101,243 rows per probe, several probes
per tick, growing without bound with global event history.

## Deliberately left — follow-ups with evidence

No further index is added in this migration. Everything remaining is a
`SEARCH` bounded by `event_type`; the residual cost is the size of one
`event_type` bucket, and closing it would need an expression index over
`json_extract(payload_json, …)`, which is neither small nor obviously right.
Recorded here rather than guessed at:

- `administrative_wake_delivery.py:1427` — `SEARCH … (event_type=?)` then
  three `json_extract` filters and a temp b-tree for `ORDER BY sequence DESC`.
  `merger.admission_catchup` is **765** live rows (down from 101,243). A
  follow-up would be an expression index on
  `json_extract(payload_json,'$.event_id')` or, better, a dedicated
  projection table in the shape of 0124's `worktree_identity_reseeds`.
- `response_watchdog.py:3228` — `SEARCH … (event_type=?)` + temp b-tree;
  `account_switch.begun` is **3** live rows. Not worth an index.
- `credential_renewal.py:1592` — `SEARCH … (event_type=?)` then a
  `json_extract` equality on `$.intent_event_id`. Same shape, same follow-up.
- `post_merge.py:937` and `channel_hub.py:2032` still build a temp b-tree for
  their `ORDER BY`, but only over one `(event_type, aggregate_id)` bucket.
- `post_merge.py:454` and `baseline_scorecard.py` reads are not per-tick hot
  paths for the maintenance loop and were not changed.

No code was restructured. Every query above is untouched; only the plan
changed.

The "2.0 s" the issue quotes is hub NUDGE latency measured after this index
was already live, so it is not evidence of a remaining SQL scan: with 0130
adopted no per-tick query still full-scans a large table (the plans above are
all `SEARCH`, and the largest residual bucket is one `event_type`). Whatever
remains in that 2.0 s is somewhere else on the nudge path. The recommended
follow-up is a per-phase timer around the hub nudge path to say where — NOT
built here, because guessing at it with another index would be exactly the
overengineering this candidate avoided.

## Test probe numbering

The migration probes in `tests/test_db.py` are numbered **9xxx**
(`tests/fixtures/9126_bare_rollback_probe.sql`,
`tests/fixtures/9132_lock_timeout_probe.sql`, and the inline
`9125_savepoint_probe.sql`), outside the real migration range forever. The
runner globs `[0-9][0-9][0-9][0-9]_*.sql` and takes the version from the
digits before the first `_`, so a 9xxx probe parses, sorts last, and can never
collide with a real migration. Each of those fixtures had already been
renumbered once or twice as real migrations claimed their numbers (0123 ->
0124 -> 0126; 0122 -> 0123 -> 0125; 0130 -> 0132), and
`tests/fixtures/0126_bare_rollback_probe.sql` collided in number with
`origin/feature/infra-386`'s real `0126_worktree_cleanup_requests.sql`. The
tests now stage `_max_shipped_version()` rather than a hard-coded number, so
they need no edit when the lineage grows. Verified by dropping a simulated
real `0131`/`0132` into the shipped lineage: the candidate's numbering failed
those probe tests, and this one passes them.

`tests/fixtures/0117_bare_add_column_probe.sql` is deliberately NOT renumbered
— its whole point is to carry the same version as the real 0117.

## Rollback

0130 adds one index and nothing else — no table, no column, no row. An older
runtime generation opening a database that carries the index simply ignores
it: nothing in the codebase names an index, SQLite's planner resolves them, so
an unknown index is invisible to old code and only changes plan shape. To back
it out by hand:

```sql
DROP INDEX IF EXISTS events_type_aggregate_idx;
DELETE FROM schema_migrations WHERE version = 130;   -- only if 0130 should re-apply later
```

Correctness is unaffected either way; only query plans change. This backs out a
hand-applied index; it is an operator action at a SQL prompt, not a clearing
command for any refusal, because 0130 refuses nothing.

**Known limit of `IF NOT EXISTS`** (pinned by
`test_migration_0130_silently_keeps_a_differently_defined_existing_index`): it
matches on NAME alone. A database carrying an index of that name with a
different column list keeps the wrong index and still records 130. No runtime
guard was added for this — nothing in the product creates that name except
0130 and the one live repair 0130 exists to adopt, and a runtime check would
be machinery for a state that cannot arise.

This is deliberately NOT a "supported clearing command" in the review contract's
sense, and 0130 introduces no fail-closed state that needs one: Harness cannot
produce this state, so no agent can reach it by running Harness. It is a manual
repair of a database a human hand-edited, for an operator at a SQL prompt, and
the migration test proves it converges:

```sql
DROP INDEX events_type_aggregate_idx;
DELETE FROM schema_migrations WHERE version = 130;
```

then reopen — 0130 is pending again and installs the accepted definition.
