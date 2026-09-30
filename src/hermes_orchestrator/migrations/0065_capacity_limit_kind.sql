BEGIN IMMEDIATE;

-- INFRA-180: profile_capacity_observations (migration 0050) recorded
-- every capacity fact as one undifferentiated weekly-Fable family, so a
-- provider's monthly-spend cap -- a hard, account-level exhaustion that
-- only operator/account action resolves -- was indistinguishable from an
-- ordinary weekly Fable cap and could be cleared by an unrelated later
-- probe. limit_kind names the family the observation belongs to: NULL
-- means the pre-existing weekly-Fable family (today's rows, untouched);
-- 'monthly_spend' marks a monthly-spend cap, whose resets_at is always
-- NULL (the provider names no horizon that clears it) and which clears
-- only through a newer authoritative provider observation. Additive
-- only: no existing row, index, or constraint changes.
ALTER TABLE profile_capacity_observations ADD COLUMN limit_kind TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (65, CURRENT_TIMESTAMP);

COMMIT;
