BEGIN IMMEDIATE;
-- INFRA-513 (INFRA-282 operations 1-4): versioned instance development
-- profiles and their scoped rollouts. One state database is one Harness
-- instance, so these tables are the instance's profile; nothing here is
-- shared across instances.
--
-- ``profile_revisions``
--   Content-addressed, immutable profile documents (a
--   ``role_bindings.ProfileOverlay`` in canonical JSON). ``revision_id`` is
--   derived from the document bytes, so applying the same document twice
--   names the same revision. Model-only in this slice: no credentials,
--   config paths or prompt text are representable.
-- ``profile_rollouts``
--   One row per accepted apply or revert, in order (``rollout_id`` is the
--   rollout's durable sequence). The CURRENT rollout of a scope is that
--   scope's highest ``rollout_id``; its ``revision_id`` is the scope's
--   desired revision (NULL = the base configuration, no profile).
--   ``previous_revision_id`` is what the scope named before this rollout,
--   which is what a revert returns to. ``state`` records only what an
--   operation proved: ``pending`` (in effect, no failure observed) or
--   ``failed`` (a launch could not resolve it, or a retry found it no
--   longer valid, ``failure_reason`` a static code). Adoption is observed
--   from launched packages, never stored; superseded/reverted are derived
--   from later rows.
-- ``profile_duo_pins``
--   The revision a newly commissioned duo was launched on: written in the
--   same transaction as the first member's package binding, so the second
--   member (and later replacements of either) resolve the same revision
--   until a newer rollout applies.
--   A revert of the pinned rollout moves the pin onto the revert.
-- ``profile_noop_applies``
--   The idempotency key of an apply that named the revision already in
--   effect (outcome ``unchanged``, no rollout), so replaying that key and
--   request is ``unchanged`` again after the scope has moved on.
CREATE TABLE profile_revisions (
    revision_id TEXT PRIMARY KEY,
    document_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE profile_rollouts (
    rollout_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL CHECK (scope IN ('future_workers', 'new_duo_pairs')),
    action TEXT NOT NULL CHECK (action IN ('apply', 'revert')),
    revision_id TEXT REFERENCES profile_revisions(revision_id),
    previous_revision_id TEXT REFERENCES profile_revisions(revision_id),
    reverts_rollout_id INTEGER REFERENCES profile_rollouts(rollout_id),
    state TEXT NOT NULL CHECK (state IN ('pending', 'failed')),
    failure_reason TEXT,
    requested_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((state = 'failed') = (failure_reason IS NOT NULL)),
    CHECK ((action = 'revert') = (reverts_rollout_id IS NOT NULL))
);

CREATE INDEX profile_rollouts_scope ON profile_rollouts(scope, rollout_id);

CREATE UNIQUE INDEX profile_rollouts_one_revert
    ON profile_rollouts(reverts_rollout_id)
    WHERE reverts_rollout_id IS NOT NULL;

CREATE TABLE profile_duo_pins (
    project_key TEXT PRIMARY KEY,
    rollout_id INTEGER NOT NULL REFERENCES profile_rollouts(rollout_id),
    revision_id TEXT REFERENCES profile_revisions(revision_id),
    pinned_at TEXT NOT NULL
);

CREATE TABLE profile_noop_applies (
    idempotency_key TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('future_workers', 'new_duo_pairs')),
    revision_id TEXT NOT NULL REFERENCES profile_revisions(revision_id),
    rollout_id INTEGER NOT NULL REFERENCES profile_rollouts(rollout_id),
    created_at TEXT NOT NULL
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (134, CURRENT_TIMESTAMP);

COMMIT;
