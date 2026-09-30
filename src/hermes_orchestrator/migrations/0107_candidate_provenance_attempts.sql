BEGIN IMMEDIATE;

-- INFRA-340 (same-SHA retry regression): migration 0068's
-- ``candidate_provenance`` is a write-once row keyed by (project_key,
-- issue_id, candidate_sha) whose immutable IMPLEMENTER identity
-- (implementer_seat_id, implementer_generation, implementer_package_hash)
-- must never be silently overwritten. But a healthy operator/daemon
-- retry of the exact same candidate sha -- a fresh ``candidate submit``
-- under a NEW wake event, typically because the orchestrator's own
-- runtime advanced between attempts -- is a new delivery ATTEMPT of
-- that same candidate, not a conflicting one, and must not be refused
-- with ``RolePackageConflict`` merely because ``event_id`` or the
-- attempt-scoped merger/attribution fields (``software_revision``,
-- ``policy_hash``, ``experiment_id``, ``variant_id``,
-- ``merger_thread_id``/``merger_generation``/``merger_package_hash``)
-- differ from the original capture.
--
-- ``candidate_provenance_attempts`` is the additive, append-only record
-- of every capture attempt for one candidate -- the original capture
-- and every later retry alike -- keyed by the exact wake event it was
-- captured under. The canonical ``candidate_provenance`` row is never
-- rewritten by a later attempt; this table is where the later
-- attempt's own event id and runtime context are durably recorded
-- instead, so the full delivery history stays visible without ever
-- disturbing the immutable original.
CREATE TABLE candidate_provenance_attempts (
    project_key TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    candidate_sha TEXT NOT NULL,
    event_id TEXT NOT NULL,
    software_revision TEXT,
    policy_hash TEXT,
    experiment_id TEXT,
    variant_id TEXT,
    merger_thread_id TEXT,
    merger_generation INTEGER,
    merger_package_hash TEXT,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (project_key, issue_id, candidate_sha, event_id),
    FOREIGN KEY (project_key, issue_id, candidate_sha)
        REFERENCES candidate_provenance(project_key, issue_id, candidate_sha)
);

CREATE INDEX candidate_provenance_attempts_candidate_idx
    ON candidate_provenance_attempts(project_key, issue_id, candidate_sha, recorded_at);

-- Sol correction e64b01cc: this migration created
-- ``candidate_provenance_attempts`` empty, with no backfill from the
-- pre-existing ``candidate_provenance`` rows it is meant to extend --
-- so an upgraded (not freshly bootstrapped) database's every canonical
-- candidate loses its "the original capture is attempt one" guarantee
-- until that candidate happens to record a fresh attempt of its own.
-- Every existing ``candidate_provenance`` row becomes exactly the
-- first (``recorded_at`` = its own ``captured_at``) attempt row for
-- its candidate here, in the SAME migration transaction, using its own
-- exact event id and attempt-scoped context columns -- identical to
-- what ``RolePackageStore._record_attempt_in`` would have written for
-- that original capture. ``INSERT OR IGNORE`` makes this idempotent
-- against a canonical row whose original attempt was already recorded
-- (e.g. a database that reached 107 before this correction and then
-- captured at least one further attempt for that candidate, or a
-- migration replay) -- the primary key
-- (project_key, issue_id, candidate_sha, event_id) refuses the
-- duplicate silently rather than erroring, and never rewrites a row
-- that is already there.
INSERT OR IGNORE INTO candidate_provenance_attempts(
    project_key, issue_id, candidate_sha, event_id,
    software_revision, policy_hash, experiment_id, variant_id,
    merger_thread_id, merger_generation, merger_package_hash,
    recorded_at
)
SELECT
    project_key, issue_id, candidate_sha, event_id,
    software_revision, policy_hash, experiment_id, variant_id,
    merger_thread_id, merger_generation, merger_package_hash,
    captured_at
FROM candidate_provenance;

INSERT INTO schema_migrations(version, applied_at)
VALUES (107, CURRENT_TIMESTAMP);

COMMIT;
