BEGIN IMMEDIATE;
-- INFRA-516 (INFRA-282 operation 6): replace the orchestrator on a new
-- model, adopted in process by the daemon itself.
--
-- Extends the INFRA-515 rollout record (migration 0137) again instead of
-- adding a table: an ``orchestrator_replacement`` apply writes ONE
-- ``profile_rollouts`` row that the daemon's maintenance tick
-- (``orchestrator_replacement.OrchestratorReplacement``) drives to
-- ``done``/``failed``.
--
-- New on ``profile_rollouts``:
--   * ``scope`` admits ``orchestrator_replacement``; ``state = 'done'``,
--     the ``target_*`` columns and ``owner_note`` are admitted for it as
--     for ``selected_workers``. Its target is the orchestrator seat:
--     ``target_project_key = ''``, ``target_role = 'orchestrator'`` (a
--     role no other scope may name), ``target_seat_id = 'orchestrator'``,
--     ``target_generation`` the ACTIVE orchestrator generation the
--     requester saw (``adopt_binding``'s ``expected_generation``) and
--     ``target_session_id`` that generation's session;
--   * ``supervisor_step``/``supervisor_step_at`` -- the daemon tick's
--     durable journal on a PENDING orchestrator row: the step it entered
--     (``adopting``: adopt_binding runs in process; ``restarting``: the
--     daemon exits to be relaunched, and the next process verifies) and
--     when. A crash resumes from it; a settle clears both.
--
-- A rebuild, exactly as 0137 did it (rename the parent first, rebuild
-- both children against the new parent, carry the AUTOINCREMENT mark,
-- then drop the old parent). Every column, CHECK, index and row is
-- preserved and every ``rollout_id`` is copied as is. ``profile_noop_applies``
-- keeps its broadcast-only scope CHECK.

ALTER TABLE profile_rollouts RENAME TO profile_rollouts_0138_old;

CREATE TABLE profile_rollouts (
    rollout_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL CHECK (
        scope IN (
            'future_workers', 'new_duo_pairs', 'selected_workers',
            'orchestrator_replacement'
        )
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
        target_role IS NULL
        OR target_role IN ('implementer', 'merger', 'orchestrator')
    ),
    target_seat_id TEXT,
    target_generation INTEGER,
    target_session_id TEXT,
    owner_note TEXT,
    supervisor_step TEXT CHECK (
        supervisor_step IS NULL
        OR supervisor_step IN ('adopting', 'restarting')
    ),
    supervisor_step_at TEXT,
    CHECK ((state = 'failed') = (failure_reason IS NOT NULL)),
    CHECK ((action = 'revert') = (reverts_rollout_id IS NOT NULL)),
    CHECK (
        state != 'done'
        OR scope IN ('selected_workers', 'orchestrator_replacement')
    ),
    CHECK (
        (scope IN ('selected_workers', 'orchestrator_replacement')) = (
            target_project_key IS NOT NULL
            AND target_role IS NOT NULL
            AND target_seat_id IS NOT NULL
            AND target_generation IS NOT NULL
        )
    ),
    CHECK (
        owner_note IS NULL
        OR scope IN ('selected_workers', 'orchestrator_replacement')
    ),
    CHECK ((target_role = 'orchestrator') = (scope = 'orchestrator_replacement')),
    CHECK (
        (supervisor_step IS NULL AND supervisor_step_at IS NULL)
        OR (
            scope = 'orchestrator_replacement'
            AND state = 'pending'
            AND supervisor_step IS NOT NULL
            AND supervisor_step_at IS NOT NULL
        )
    )
);

INSERT INTO profile_rollouts(
    rollout_id, idempotency_key, scope, action, revision_id,
    previous_revision_id, reverts_rollout_id, state, failure_reason,
    requested_by, created_at, updated_at, request_key, target_project_key,
    target_role, target_seat_id, target_generation, target_session_id,
    owner_note
)
SELECT
    rollout_id, idempotency_key, scope, action, revision_id,
    previous_revision_id, reverts_rollout_id, state, failure_reason,
    requested_by, created_at, updated_at, request_key, target_project_key,
    target_role, target_seat_id, target_generation, target_session_id,
    owner_note
FROM profile_rollouts_0138_old
ORDER BY rollout_id;

-- Carry the high-water mark (see the header): the copy above wrote a
-- mark for the new table no higher than its highest id, while the
-- renamed table's own row holds the true one. Only a LOWER copied mark
-- is replaced, so a table whose marks already agree gets no extra write.
DELETE FROM sqlite_sequence
WHERE name = 'profile_rollouts'
  AND seq < (
      SELECT seq FROM sqlite_sequence WHERE name = 'profile_rollouts_0138_old'
  );
UPDATE sqlite_sequence SET name = 'profile_rollouts'
WHERE name = 'profile_rollouts_0138_old'
  AND NOT EXISTS (
      SELECT 1 FROM sqlite_sequence WHERE name = 'profile_rollouts'
  );

ALTER TABLE profile_duo_pins RENAME TO profile_duo_pins_0138_old;

CREATE TABLE profile_duo_pins (
    project_key TEXT PRIMARY KEY,
    rollout_id INTEGER NOT NULL REFERENCES profile_rollouts(rollout_id),
    revision_id TEXT REFERENCES profile_revisions(revision_id),
    pinned_at TEXT NOT NULL
);

INSERT INTO profile_duo_pins(project_key, rollout_id, revision_id, pinned_at)
SELECT project_key, rollout_id, revision_id, pinned_at
FROM profile_duo_pins_0138_old;

DROP TABLE profile_duo_pins_0138_old;

ALTER TABLE profile_noop_applies RENAME TO profile_noop_applies_0138_old;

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
FROM profile_noop_applies_0138_old;

DROP TABLE profile_noop_applies_0138_old;

DROP TABLE profile_rollouts_0138_old;

CREATE INDEX profile_rollouts_scope ON profile_rollouts(scope, rollout_id);

CREATE UNIQUE INDEX profile_rollouts_one_revert
    ON profile_rollouts(reverts_rollout_id)
    WHERE reverts_rollout_id IS NOT NULL;

-- A worker's CURRENT selected_workers row is its highest ``rollout_id``.
CREATE INDEX profile_rollouts_target
    ON profile_rollouts(target_project_key, target_role, rollout_id)
    WHERE scope = 'selected_workers';

-- INFRA-516: the orchestrator's CURRENT row is its scope's highest id
-- (``profile_rollouts_scope`` already serves it).

CREATE INDEX profile_rollouts_request
    ON profile_rollouts(request_key)
    WHERE request_key IS NOT NULL;

INSERT INTO schema_migrations(version, applied_at)
VALUES (138, CURRENT_TIMESTAMP);

COMMIT;
