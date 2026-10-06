# INFRA-441: main is red — test_legacy_upgrade.py pinned CURRENT_SCHEMA as a literal

## Symptom

`tests/test_legacy_upgrade.py` hand-pinned `CURRENT_SCHEMA = 91` (line 21) and asserted it against
`database.schema_version()` in six places. The pin was correct when the file was last touched
(f8f44c93, 2026-09-12); by the time this issue was filed, main had shipped through migration 0129
without the literal ever being bumped, so 6 of 10 tests in the file failed on every clean checkout
of `origin/main`. By the time this fix was applied (after merging origin/main), the real max
migration had advanced further, to 0131.

## Fix

Replaced the literal with a `_max_migration_version()` helper that derives the current schema
version from the migrations directory itself (the highest `NNNN_*.sql` file number under
`MIGRATIONS`, the same `Path("src/hermes_orchestrator/migrations")` constant this file already
uses elsewhere). This mirrors the identically-named helper already used in `tests/test_cli.py`,
`tests/test_candidate_pull_requests_migration.py`, and `tests/test_merge_effect_inclusions_migration.py`,
so a future migration can no longer break this assertion — it now derives from the same source of
truth the production code applies migrations from.

`CURRENT_SCHEMA` is kept as a module-level name (now computed via the helper at import time rather
than hand-edited) since it is referenced by name in six assertions in this file; no test logic or
assertion strength changed, only how the expected value is computed.

## What each affected test still proves

All six previously-failing tests assert that after opening a legacy or fresh database, the durable
schema is fully upgraded to the current maximum migration version. That property is unchanged and
is exactly what `_max_migration_version()` now supplies without requiring a manual bump. No
assertion was weakened, removed, or given a different tolerance.

## Verification

- `tests/test_legacy_upgrade.py` alone: 6 failed -> 0 failed after the fix (10/10 pass).
- `tests/test_legacy_upgrade.py tests/test_db.py` together: 110 passed / 6 failed before the fix,
  116 passed / 0 failed after.
- Confirmed the pre-fix 6 failures are identical to the failures on a clean `origin/main` checkout
  (same test names, same `assert 131 == 91` / equivalent shape) before applying this change.
- `ruff check tests/test_legacy_upgrade.py`: all checks passed. File was not reformatted.

## Not done

`tests/test_db.py` currently hard-codes the literal `131` in ~30 assertions rather than deriving it.
It happens to be correct today (131 is the current max migration) but is exactly the same latent
failure mode this issue fixes in `test_legacy_upgrade.py`. Out of scope for INFRA-441 (issue scope
is `test_legacy_upgrade.py` only); flagging here as a candidate follow-up rather than silently
fixing scope creep.
