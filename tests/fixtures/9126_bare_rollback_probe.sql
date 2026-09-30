BEGIN IMMEDIATE;
-- tests/fixtures probe migration (never shipped). Numbered 9xxx,
-- outside the real migration range forever: the runner's glob is
-- [0-9][0-9][0-9][0-9]_*.sql and its version is int(name before the
-- first _), so a 9xxx probe parses, sorts last and can never
-- collide with a real migration -- no probe here needs renumbering
-- again.
--
-- A bare ROLLBACK: the
-- hazard _within_runner_transaction's translation defends against
-- (INFRA-364, MigrationSelfRolledBack). Untranslated, this statement
-- would roll back the RUNNER's own outer transaction (its BEGIN
-- IMMEDIATE and any earlier work for this version), not just this
-- script's own CREATE TABLE. There is deliberately no trailing ledger
-- insert or COMMIT: a script that rolls itself back never reaches one.
CREATE TABLE probe_rollback_ledger (id INTEGER PRIMARY KEY);
ROLLBACK;
