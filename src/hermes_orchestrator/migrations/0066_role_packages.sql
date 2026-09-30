BEGIN IMMEDIATE;

-- INFRA-215 (role-packages plan Task 1; design doc "Assignable role
-- packages"): an active seat must never silently change behavior
-- because a source instruction/skill/goal file changed on disk. Every
-- resolved role package -- instructions, ordered skill manifest, goal,
-- policy, and runtime/model/capability binding -- is captured as one
-- immutable snapshot keyed by the sha256 of its canonical JSON. The
-- row is inserted once and never updated: content_hash is the primary
-- key, and the application layer only ever checks-then-inserts inside
-- one transaction, so two callers resolving the same content always
-- converge on the same row.
CREATE TABLE role_package_snapshots (
    content_hash TEXT PRIMARY KEY,
    package_id TEXT NOT NULL,
    role TEXT NOT NULL,
    canonical_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- A seat generation binds to exactly one package snapshot for its
-- lifetime, so a later outcome analysis can attribute a seat
-- generation to the exact package that produced it. PRIMARY
-- KEY(seat_id, generation) makes "which package is generation N of
-- this seat running" a single deterministic row; applying a new
-- package is a bounded transition that inserts a new generation
-- rather than rewriting this one. Rebinding an existing generation to
-- a different hash is refused at the application layer
-- (RolePackageConflict) rather than silently overwritten here.
CREATE TABLE seat_package_bindings (
    seat_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    content_hash TEXT NOT NULL REFERENCES role_package_snapshots(content_hash),
    bound_at TEXT NOT NULL,
    PRIMARY KEY (seat_id, generation)
);

INSERT INTO schema_migrations(version, applied_at)
VALUES (66, CURRENT_TIMESTAMP);

COMMIT;
