BEGIN IMMEDIATE;
-- INFRA-393 slice 2 ("packets and adapter"): the durable half of the
-- role-agnostic runtime seat port's ``deliver``/``receive`` operations
-- (see docs/infra-393-runtime-seat-adapter-design.md, sections (b) and
-- (c) O1/O2). ``seat_packets`` is the durable record of one dispatched
-- unit of work to a seat, persisted BEFORE anything reaches the seat's
-- transport (persist-before-publish). ``dispatch_key`` is the exact
-- identity a replay or a competing dispatch is checked against -- it
-- binds project, subject and generation the same way the Codex
-- adapter's own dispatch key already does; its UNIQUE constraint is
-- what makes redelivering an identical packet a no-op against the
-- durable record rather than a second live send. ``packet_id`` is
-- derived from ``dispatch_key`` (its first 32 hex characters) when the
-- caller supplies one, so the packet's own identity and its dispatch
-- identity are provably the same fact, never two independently chosen
-- values that could drift apart.
--
-- State machine: 'published' (persisted, not yet durably received) ->
-- 'received' (the seat's session fetched it -- ``received_at``,
-- ``received_digest`` and ``receipt_id`` are then all set together in
-- the same transaction, see O2) -- or 'published' -> 'superseded' when
-- a caller-requested supersede (a moved binding, a cleared dispatch)
-- retires an orphaned packet without ever having been fetched. A
-- 'received' row is terminal for THIS packet; the next dispatch for the
-- same subject is a new row with its own ``dispatch_key``.
CREATE TABLE seat_packets (
    packet_id TEXT PRIMARY KEY,
    packet_type TEXT NOT NULL,
    project_key TEXT NOT NULL,
    role TEXT NOT NULL,
    seat_id TEXT NOT NULL,
    seat_generation INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    subject_ref TEXT NOT NULL,
    dispatch_key TEXT NOT NULL UNIQUE,
    body TEXT NOT NULL,
    body_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('published', 'received', 'superseded')
    ),
    created_at TEXT NOT NULL,
    received_at TEXT,
    received_digest TEXT,
    receipt_id TEXT
);
-- The seat-liveness read (O4/``activity``) asks, for one exact
-- (seat_id, seat_generation): is there an outstanding published or an
-- unsettled received packet? This is the index that query needs; it
-- covers only the two live states, since a superseded packet is never
-- outstanding work for anyone.
CREATE INDEX seat_packets_seat_state_idx
    ON seat_packets(seat_id, seat_generation, state);
-- The intake/watchdog path (and a session's own ``packet-fetch``) looks
-- up a packet by the session it was addressed to plus its own id.
CREATE INDEX seat_packets_session_idx
    ON seat_packets(session_id, packet_id);
-- Admission proof lookup (O3) keys off the receipt id once a packet has
-- been received.
CREATE INDEX seat_packets_receipt_idx
    ON seat_packets(receipt_id)
    WHERE receipt_id IS NOT NULL;

-- The channel-event and intake-delivery grammars admit the new kind
-- (INFRA-393 slice 2, following the 0040 precedent): a durable seat
-- packet is pushed the same way an assignment or a control operation
-- is -- the daemon's ``publish_pending`` wakes the exact session, and
-- the Stop-hook intake offer is the fallback when the channel stalls.
-- ``HARNESS_PACKET_READY`` deliberately carries the operator's
-- corrected system name (Harness, not Hermes) rather than the legacy
-- ``HERMES_`` prefix every other kind below still carries; those stay
-- exactly as they are until a separate, tracked rename migrates them.
CREATE TABLE channel_events_v128 (
    event_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (
        kind IN (
            'HERMES_CORRECTION_READY', 'HERMES_WORK_READY',
            'HERMES_ASSIGNMENT_READY', 'HERMES_CONTROL_READY',
            'HARNESS_PACKET_READY'
        )
    ),
    packet_id TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('pending', 'published', 'acked', 'superseded')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    published_at TEXT,
    acked_at TEXT,
    UNIQUE (kind, packet_id, session_id)
);
INSERT INTO channel_events_v128(
    event_id, kind, packet_id, cell_id, session_id, state, attempts,
    created_at, updated_at, published_at, acked_at
)
SELECT event_id, kind, packet_id, cell_id, session_id, state, attempts,
    created_at, updated_at, published_at, acked_at
FROM channel_events;
DROP TABLE channel_events;
ALTER TABLE channel_events_v128 RENAME TO channel_events;

CREATE TABLE lead_intake_deliveries_v128 (
    delivery_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (
        kind IN (
            'HERMES_CORRECTION_READY', 'HERMES_WORK_READY',
            'HERMES_ASSIGNMENT_READY', 'HERMES_CONTROL_READY',
            'HARNESS_PACKET_READY'
        )
    ),
    packet_id TEXT NOT NULL,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    surface_uuid TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'claimed', 'attempted', 'announced', 'offered',
            'delivered', 'superseded'
        )
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    offer_token TEXT,
    offered_at TEXT,
    claimed_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    delivered_at TEXT,
    UNIQUE (kind, packet_id, session_id)
);
INSERT INTO lead_intake_deliveries_v128(
    delivery_id, kind, packet_id, cell_id, session_id, surface_uuid,
    state, attempts, offer_token, offered_at, claimed_at, updated_at,
    delivered_at
)
SELECT delivery_id, kind, packet_id, cell_id, session_id, surface_uuid,
    state, attempts, offer_token, offered_at, claimed_at, updated_at,
    delivered_at
FROM lead_intake_deliveries;
DROP TABLE lead_intake_deliveries;
ALTER TABLE lead_intake_deliveries_v128 RENAME TO lead_intake_deliveries;

INSERT INTO schema_migrations(version, applied_at)
VALUES (128, CURRENT_TIMESTAMP);
COMMIT;
