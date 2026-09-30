BEGIN IMMEDIATE;

-- INFRA-586 (D4, S587-B): a capacity observation must be attributable to
-- the actual account a profile/seat ran when it was recorded (D3's
-- durable seat->account record is the ``account_alias.bound`` event, not
-- this table; this is the observation's OWN account, so the usage
-- census -- and any operator reading -- never has to join the two just
-- to know whose reading a row is), and the census's tier-1/tier-2 reads
-- (``cachedUsageUtilization``/``claude -p /usage``) carry a raw meter
-- percentage this table has never recorded since migration 0050 -- only
-- the derived ``available``/``capped`` verdict. The census also writes
-- its own ``source`` value, ``usage_census``, which the ``source`` CHECK
-- has never admitted.
--
-- Widening an existing column's CHECK is not something
-- ``ALTER TABLE ... ADD COLUMN`` can do (that statement only adds new
-- columns; an existing column's CHECK is part of the CREATE TABLE text
-- and only changes by rebuilding the table), so this is a full rebuild,
-- exactly the 0138/0137 pattern: rename the old table, create the new
-- one with every existing column and CHECK unchanged plus the widened
-- ``source`` CHECK and the two additive ``account_alias``/
-- ``used_percent`` columns, copy every row across in id order, carry
-- the AUTOINCREMENT high-water mark, drop the renamed old table, then
-- recreate the one index. Every existing row, column, CHECK and index
-- is preserved; every pre-existing row reads NULL for both new columns,
-- which satisfies the ``used_percent`` CHECK (a NULL is a first-class
-- value of that check).
--
--   * ``account_alias`` -- the account alias a writer knows at record
--     time; NULL when it does not, exactly like every other
--     family-specific column already on this table;
--   * ``used_percent`` -- 0..100, the meter reading a percentage-based
--     observation carries; NULL for every verdict-only observation;
--   * ``source`` -- now also admits ``usage_census``.

ALTER TABLE profile_capacity_observations
    RENAME TO profile_capacity_observations_0139_old;

CREATE TABLE profile_capacity_observations (
    observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_alias TEXT NOT NULL,
    model TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('available', 'capped')),
    source TEXT NOT NULL CHECK (
        source IN ('provider_limit', 'operator_attestation', 'usage_census')
    ),
    observed_at TEXT NOT NULL,
    resets_at TEXT,
    detail TEXT,
    limit_kind TEXT,
    account_alias TEXT,
    used_percent REAL CHECK (
        used_percent IS NULL OR (used_percent >= 0 AND used_percent <= 100)
    )
);

INSERT INTO profile_capacity_observations(
    observation_id, profile_alias, model, state, source, observed_at,
    resets_at, detail, limit_kind
)
SELECT
    observation_id, profile_alias, model, state, source, observed_at,
    resets_at, detail, limit_kind
FROM profile_capacity_observations_0139_old
ORDER BY observation_id;

-- Carry the high-water mark (see migration 0138's identical dance): the
-- copy above wrote a mark for the new table no higher than its highest
-- id, while the renamed table's own row holds the true one. Only a
-- LOWER copied mark is replaced, so a table whose marks already agree
-- gets no extra write.
DELETE FROM sqlite_sequence
WHERE name = 'profile_capacity_observations'
  AND seq < (
      SELECT seq FROM sqlite_sequence
      WHERE name = 'profile_capacity_observations_0139_old'
  );
UPDATE sqlite_sequence SET name = 'profile_capacity_observations'
WHERE name = 'profile_capacity_observations_0139_old'
  AND NOT EXISTS (
      SELECT 1 FROM sqlite_sequence
      WHERE name = 'profile_capacity_observations'
  );

DROP TABLE profile_capacity_observations_0139_old;

CREATE INDEX profile_capacity_observations_current
    ON profile_capacity_observations(profile_alias, model, observation_id);

INSERT INTO schema_migrations(version, applied_at)
VALUES (139, CURRENT_TIMESTAMP);

COMMIT;
