BEGIN IMMEDIATE;
-- INFRA-515 (INFRA-282 operation 5): replace selected existing workers.
--
-- Extends the INFRA-513 rollout record (migration 0134) instead of adding
-- a table: a ``selected_workers`` apply writes ONE ``profile_rollouts``
-- row per selected worker, and that row tracks the worker until its
-- launched package names the row's revision.
--
-- New on ``profile_rollouts``:
--   * ``scope`` admits ``selected_workers``;
--   * ``state`` admits ``done`` (``selected_workers`` rows only): the
--     worker's live generation was OBSERVED on the row's revision. Every
--     other scope still stores only ``pending``/``failed``;
--   * ``request_key`` -- the caller's idempotency key for the whole
--     selection (each row's own ``idempotency_key`` is derived from it
--     and the target), so a replay finds every row of the request;
--   * ``target_project_key``/``target_role``/``target_seat_id``/
--     ``target_generation``/``target_session_id`` -- the exact worker the
--     row replaces (the lane cell or reviewer seat thread, the live
--     generation the requester saw, and that generation's session), set
--     for and only for ``selected_workers`` rows. A retry of a failed row
--     re-binds them to the worker live at retry time;
--   * ``owner_note`` -- the replacing owner's last word on a
--     ``selected_workers`` row: why a pending replacement waits (a queued
--     or held rotation) or the detail behind a ``failed`` code (a blocked
--     rotation's reason, an owner exception). Display only; a retry
--     clears it.
--
-- SQLite cannot ALTER a CHECK, so this is a rebuild. ``profile_rollouts``
-- is a PARENT (``profile_duo_pins``, ``profile_noop_applies`` and its own
-- ``reverts_rollout_id``), and the migration runs with foreign keys ON
-- inside one transaction, so it renames FIRST: the old parent becomes
-- ``profile_rollouts_0137_old`` (its children are rewritten to point at
-- it), the new parent is created and filled, both children are rebuilt
-- against the new parent, and only then is the old parent dropped (no
-- row references it any more). Every column, CHECK, index and row is
-- preserved and every ``rollout_id`` is copied as is. The AUTOINCREMENT
-- high-water mark does NOT follow a copy on its own (SQLite keeps it in
-- ``sqlite_sequence`` under the renamed table's name, and the copy only
-- raises the new table's mark to the highest SURVIVING id), so the old
-- table's ``sqlite_sequence`` row is moved onto the new table before the
-- old one is dropped: an id is never reused.

ALTER TABLE profile_rollouts RENAME TO profile_rollouts_0137_old;

CREATE TABLE profile_rollouts (
    rollout_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL CHECK (
        scope IN ('future_workers', 'new_duo_pairs', 'selected_workers')
    ),
    action TEXT NOT NULL CHECK (action IN ('apply', 'revert')),
    revision_id TEXT REFERENCES profile_revisions(revision_id),
    previous_revision_id TEXT REFERENCES profile_revisions(revision_id),
    reverts_rollout_id INTEGER REFERENCES profile_rollouts(rollout_id),
    state TEXT NOT NULL CHECK (state IN ('pending', 'failed', 'done')),
    failure_reason TEXT,
    requested_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    request_key TEXT,
    target_project_key TEXT,
    target_role TEXT CHECK (
        target_role IS NULL OR target_role IN ('implementer', 'merger')
    ),
    target_seat_id TEXT,
    target_generation INTEGER,
    target_session_id TEXT,
    owner_note TEXT,
    CHECK ((state = 'failed') = (failure_reason IS NOT NULL)),
    CHECK ((action = 'revert') = (reverts_rollout_id IS NOT NULL)),
    CHECK (state != 'done' OR scope = 'selected_workers'),
    CHECK (
        (scope = 'selected_workers') = (
            target_project_key IS NOT NULL
            AND target_role IS NOT NULL
            AND target_seat_id IS NOT NULL
            AND target_generation IS NOT NULL
        )
    ),
    CHECK (owner_note IS NULL OR scope = 'selected_workers')
);

INSERT INTO profile_rollouts(
    rollout_id, idempotency_key, scope, action, revision_id,
    previous_revision_id, reverts_rollout_id, state, failure_reason,
    requested_by, created_at, updated_at
)
SELECT
    rollout_id, idempotency_key, scope, action, revision_id,
    previous_revision_id, reverts_rollout_id, state, failure_reason,
    requested_by, created_at, updated_at
FROM profile_rollouts_0137_old
ORDER BY rollout_id;

-- Carry the high-water mark (see the header): the copy above wrote a
-- mark for the new table no higher than its highest id, while the
-- renamed table's own row holds the true one. Only a LOWER copied mark
-- is replaced, so a table whose marks already agree gets no extra write.
DELETE FROM sqlite_sequence
WHERE name = 'profile_rollouts'
  AND seq < (
      SELECT seq FROM sqlite_sequence WHERE name = 'profile_rollouts_0137_old'
  );
UPDATE sqlite_sequence SET name = 'profile_rollouts'
WHERE name = 'profile_rollouts_0137_old'
  AND NOT EXISTS (
      SELECT 1 FROM sqlite_sequence WHERE name = 'profile_rollouts'
  );

ALTER TABLE profile_duo_pins RENAME TO profile_duo_pins_0137_old;

CREATE TABLE profile_duo_pins (
    project_key TEXT PRIMARY KEY,
    rollout_id INTEGER NOT NULL REFERENCES profile_rollouts(rollout_id),
    revision_id TEXT REFERENCES profile_revisions(revision_id),
    pinned_at TEXT NOT NULL
);

INSERT INTO profile_duo_pins(project_key, rollout_id, revision_id, pinned_at)
SELECT project_key, rollout_id, revision_id, pinned_at
FROM profile_duo_pins_0137_old;

DROP TABLE profile_duo_pins_0137_old;

ALTER TABLE profile_noop_applies RENAME TO profile_noop_applies_0137_old;

CREATE TABLE profile_noop_applies (
    idempotency_key TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('future_workers', 'new_duo_pairs')),
    revision_id TEXT NOT NULL REFERENCES profile_revisions(revision_id),
    rollout_id INTEGER NOT NULL REFERENCES profile_rollouts(rollout_id),
    created_at TEXT NOT NULL
);

INSERT INTO profile_noop_applies(
    idempotency_key, scope, revision_id, rollout_id, created_at
)
SELECT idempotency_key, scope, revision_id, rollout_id, created_at
FROM profile_noop_applies_0137_old;

DROP TABLE profile_noop_applies_0137_old;

DROP TABLE profile_rollouts_0137_old;

CREATE INDEX profile_rollouts_scope ON profile_rollouts(scope, rollout_id);

CREATE UNIQUE INDEX profile_rollouts_one_revert
    ON profile_rollouts(reverts_rollout_id)
    WHERE reverts_rollout_id IS NOT NULL;

-- A worker's CURRENT selected_workers row is its highest ``rollout_id``.
CREATE INDEX profile_rollouts_target
    ON profile_rollouts(target_project_key, target_role, rollout_id)
    WHERE scope = 'selected_workers';

CREATE INDEX profile_rollouts_request
    ON profile_rollouts(request_key)
    WHERE request_key IS NOT NULL;

INSERT INTO schema_migrations(version, applied_at)
VALUES (137, CURRENT_TIMESTAMP);

COMMIT;
