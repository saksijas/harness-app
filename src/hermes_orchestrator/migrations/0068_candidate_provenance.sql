BEGIN IMMEDIATE;

-- INFRA-215 (operator comment 295da57e): migration 0067's
-- ``candidate_attributions`` is populated by inferring implementer/
-- merger package identity from whatever configuration happens to be
-- live AT REVIEW TIME -- so both package hashes land NULL whenever
-- nothing wires ``implementer_seat``/``merger_seat`` at that call
-- site (today, always). That is backwards: provenance must be
-- captured PROSPECTIVELY, at the moment a candidate is emitted, and
-- carried forward to the outcome -- never reconstructed later from
-- drifted state.
--
-- ``candidate_provenance`` is that prospective capture, one row per
-- emitted candidate, keyed exactly like ``candidate_attributions``
-- (project_key, issue_id, candidate_sha) -- see migration 0067 for
-- the full identity rationale (the same triple resolves back to a
-- ``reviews`` row without a separate foreign key). It carries:
--
-- * ``event_id`` -- the wake event this candidate was emitted under.
-- * ``implementer_seat_id``/``implementer_generation`` -- the
--   producing development cell's worker-binding identity (see
--   ``work_claims.WorkerBinding``: cell_id, generation) at the
--   moment of emission, plus ``implementer_package_hash`` resolved
--   from ``seat_package_bindings`` for that exact seat/generation.
-- * ``merger_thread_id``/``merger_generation`` -- the bound Sol
--   reviewer channel identity the candidate's worktree-lease writer
--   was handed to, plus ``merger_package_hash`` resolved from
--   ``seat_package_bindings`` where seat_id = the thread id.
-- * ``software_revision`` -- the emitting runtime's own git sha, when
--   an existing helper can name it; ``NULL`` otherwise.
-- * ``policy_hash`` -- the live policy hash at emission, when known.
-- * ``experiment_id``/``variant_id`` -- the live experiment cohort at
--   emission, when one is running, from the same source the review
--   side's ``AttributionContext`` callback already draws from.
-- * ``capture_state`` -- ``'captured'`` only when EVERY one of the six
--   implementer/merger identity fields above AND
--   ``software_revision``/``policy_hash``/``experiment_id``/
--   ``variant_id`` resolved; ``'partial'`` when ANY of those ten
--   fields could not be -- the row is still recorded, distinguishing
--   "we captured this and it is incomplete" from silence, but a
--   partial/null field is NEVER fabricated to look complete, and
--   review-time context can neither overwrite nor fill in a captured
--   row's fields.
--
-- Every non-identity column stays nullable: a legacy candidate has no
-- row here at all (this table did not exist yet), and history is
-- never invented for it -- ``candidate_attributions.attribution_source``
-- (added below) is how that legacy silence reads explicitly as
-- ``'unknown'`` rather than being confused with a captured empty row.
CREATE TABLE candidate_provenance (
    project_key TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    candidate_sha TEXT NOT NULL,
    event_id TEXT NOT NULL,
    implementer_seat_id TEXT,
    implementer_generation INTEGER,
    implementer_package_hash TEXT REFERENCES role_package_snapshots(content_hash),
    merger_thread_id TEXT,
    merger_generation INTEGER,
    merger_package_hash TEXT REFERENCES role_package_snapshots(content_hash),
    software_revision TEXT,
    policy_hash TEXT,
    experiment_id TEXT,
    variant_id TEXT,
    capture_state TEXT NOT NULL CHECK (capture_state IN ('captured', 'partial')),
    captured_at TEXT NOT NULL,
    PRIMARY KEY (project_key, issue_id, candidate_sha)
);

CREATE INDEX candidate_provenance_project_idx
    ON candidate_provenance(project_key, captured_at);

-- A candidate_attributions row recorded before this migration (or
-- recorded after it but with no matching candidate_provenance row)
-- was, and remains, inferred with no provenance capture behind it.
-- ``attribution_source`` names that plainly: every existing row reads
-- 'unknown' (the column default), and only a FRESH attribution
-- recorded against a captured/complete candidate_provenance row is
-- ever written as 'provenance'. Legacy rows are never rewritten to
-- claim a provenance basis they never had.
ALTER TABLE candidate_attributions
    ADD COLUMN attribution_source TEXT NOT NULL DEFAULT 'unknown';

-- Packets and assignment envelopes gain the same optional linkage: the
-- resolved package hash active for the seat they were issued to, when
-- known at issue time. NULL -- the value every pre-existing row reads
-- -- means unknown, not "no package"; nothing is ever backfilled.
ALTER TABLE subagent_packets ADD COLUMN package_hash TEXT;
ALTER TABLE lead_assignments ADD COLUMN package_hash TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (68, CURRENT_TIMESTAMP);

COMMIT;
