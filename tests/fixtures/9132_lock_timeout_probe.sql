BEGIN IMMEDIATE;
-- tests/fixtures probe migration (never shipped). Numbered 9xxx,
-- outside the real migration range forever: the runner's glob is
-- [0-9][0-9][0-9][0-9]_*.sql and its version is int(name before the
-- first _), so a 9xxx probe parses, sorts last and can never
-- collide with a real migration -- no probe here needs renumbering
-- again.
--
-- A normal, well-formed
-- migration used only as "a pending version exists" bait for
-- test_open_raises_typed_lock_timeout_and_retry_succeeds (INFRA-364).
-- Its own DDL/ledger insert are unremarkable; the test's interest is
-- entirely in the runner's BEGIN IMMEDIATE against a competing holder
-- of the write lock, not in this script's content.
CREATE TABLE probe_lock_timeout (id INTEGER PRIMARY KEY);
INSERT INTO schema_migrations(version, applied_at) VALUES (9132, CURRENT_TIMESTAMP);
COMMIT;
