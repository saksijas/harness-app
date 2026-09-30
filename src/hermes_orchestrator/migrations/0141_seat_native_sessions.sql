BEGIN IMMEDIATE;
-- Codex seats (docs/superpowers/specs/2026-09-29-codex-lead-seats-design.md,
-- slice 2): a Claude seat's runtime session IS the harness seat session
-- (``claude --session-id <uuid>``), but Codex mints its own session id and
-- accepts none at launch. The seat's SessionStart hook
-- (``seat-session-start``) reports it; this table maps the harness seat
-- session every other row keys on to the native id ``codex resume`` needs.
--
-- One row per seat session, overwritten only by a fresh ``startup``; a
-- ``resume`` naming a different native id is journaled, never written.
-- Additive only: one new table.
CREATE TABLE seat_native_sessions (
    seat_session TEXT PRIMARY KEY,
    runtime TEXT NOT NULL,
    native_session TEXT NOT NULL,
    transcript_path TEXT,
    recorded_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO schema_migrations(version, applied_at)
VALUES (141, CURRENT_TIMESTAMP);
COMMIT;
