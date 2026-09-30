BEGIN IMMEDIATE;

-- INFRA-302 (visible-takeover package-drift correction): the replacement's
-- launch package for one staged takeover is resolved ONCE, at preflight
-- time (``CmuxLeadSeater.preflight_resume_command``), and this row is the
-- durable carrier that freezes it -- keyed by (cell_id, session_id), the
-- staged takeover's own natural identity: ``session_id`` is the exact
-- replacement session ``ProjectCellService.prepare_takeover`` mints (and
-- returns unchanged on an already-acknowledged retry), so the same row is
-- read back by the later ``CmuxLeadSeater.stage`` launch regardless of
-- process restarts between the two. A row is overwritten in place on a
-- fresh preflight for the SAME (cell_id, session_id) -- there is only ever
-- one live "next" resolution per staged takeover attempt -- never a second
-- row. ``content_hash`` is the frozen role-package identity; ``stage``
-- refuses (rather than silently launching or attributing another package)
-- when a live re-resolution no longer matches it.
CREATE TABLE frozen_replacement_packages (
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    role TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    runtime TEXT NOT NULL,
    model TEXT NOT NULL,
    instructions_path TEXT NOT NULL,
    frozen_at TEXT NOT NULL,
    PRIMARY KEY (cell_id, session_id)
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (90, CURRENT_TIMESTAMP);

COMMIT;
