BEGIN IMMEDIATE;
-- INFRA-559: the daemon is the one background system. Every job it runs
-- from ``config/jobs.yaml`` (the scheduled job table, plus the opt-in
-- supervised operations console) keeps ONE row here, keyed by the
-- configured job name.
--
-- ``kind``           ``scheduled`` (interval or daily-time job) or
--                    ``supervised`` (the console: restarted when it exits).
-- ``schedule``       The canonical schedule the row's ``next_run_at`` was
--                    computed under (``interval:900``, ``daily:23:51``,
--                    ``supervised``). A config change is detected by
--                    comparing it, and ``next_run_at`` is recomputed from
--                    the durable last start.
-- ``next_run_at``    When the job is next due (scheduled), or when the
--                    console may next be restarted (supervised backoff).
--                    Advanced in the SAME transaction that claims a run,
--                    so a restart can neither double-run nor skip a slot.
-- ``run_count``      The durable run sequence; a run's identity is
--                    (name, run_count), never a timestamp.
-- ``last_outcome``   ``running`` while a claimed run is live; otherwise
--                    how the last run ended: ``exited`` (exit status in
--                    ``last_exit_status``), ``timed_out`` (killed at its
--                    deadline), ``spawn_failed``, ``lost`` (the daemon
--                    lost the child across a restart: exit status unknown)
--                    or ``replaced`` (a console left by a previous daemon,
--                    stopped so this generation starts its own).
-- ``running_pid`` / ``running_pid_created``
--                    The live child's pid and its process creation time:
--                    together the identity a restarted daemon checks
--                    before it adopts (or stops) a survivor.
-- ``consecutive_failures``
--                    Console restarts since it last stayed up; drives the
--                    restart backoff.
CREATE TABLE background_jobs (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('scheduled', 'supervised')),
    schedule TEXT NOT NULL,
    next_run_at TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    last_started_at TEXT,
    last_finished_at TEXT,
    last_outcome TEXT CHECK (
        last_outcome IS NULL OR last_outcome IN (
            'running', 'exited', 'timed_out', 'spawn_failed', 'lost',
            'replaced'
        )
    ),
    last_exit_status INTEGER,
    running_pid INTEGER,
    running_pid_created REAL,
    running_deadline_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    CHECK (running_pid IS NULL OR last_outcome = 'running')
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (136, CURRENT_TIMESTAMP);

COMMIT;
