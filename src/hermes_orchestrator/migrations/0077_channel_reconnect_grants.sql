BEGIN IMMEDIATE;
-- INFRA-278 slice D: re-register live lead channels after a
-- hermes-control hub restart.
--
-- The sidecar parks on a small, fixed set of TERMINAL_REFUSALS from
-- the hub (channels/hermes-control/src/hub-client.ts) -- most notably
-- "stale binding generation" and "peer is not the seat process" --
-- and then retries registration on its own slow fixed cadence
-- forever. Nothing in that retry ladder can ever re-prove identity on
-- its own: the hub's automatic checks
-- (``ChannelHub._refuse_registration`` / ``_seat_process_conflict``,
-- backed by ``seat_process_proof``/``read_process_lineage``) only ever
-- run against the CONNECTING peer, and a hub restart can leave that
-- peer looking stale or unprovable even though the exact same seat
-- process is still genuinely live.
--
-- ``channel_reconnect.ChannelReconnect`` is the one supported manual
-- recovery transition for exactly that situation: it independently
-- re-derives, out of band, that the live process tree still proves
-- the SAME (cell, session) identity the last registration recorded,
-- and if so mints ONE narrowly-scoped, TTL-bounded grant naming the
-- exact (cell_id, session_id, generation, seat_pid) it just proved.
-- This table is that grant's durable home -- never a general
-- allowlist, never renewed, never broadened: a grant permits exactly
-- one future registration attempt for the exact identity it names,
-- within its TTL, and is consumed at most once
-- (``ChannelReconnect.consume_in``, CAS on ``state``). No process is
-- ever touched, no registration or trust-anchor row is ever edited,
-- and no terminal is ever typed into to produce one -- see
-- ``channel_reconnect.py``'s module docstring for the full contract
-- and the exact hub call sites a grant is meant to unblock.
--
-- Reviewer correction (packet 1): a grant used to bind ONLY
-- (cell_id, session_id, generation, seat_pid) -- the frozen
-- ``proof_json`` carried the rest of what ``recover`` proved (the
-- anchor, the profile, the package) purely as unenforced history. A
-- grant now binds the COMPLETE authority it proved, as first-class
-- columns ``ChannelReconnect.consume_in`` revalidates, fresh, on the
-- consuming connection, at the moment of consumption -- never merely
-- trusting the out-of-band proof was once true:
--
--   * ``anchor_id`` -- the cell's active ``channel_trust_anchors`` row
--     at mint time; consumption refuses unless this is STILL the
--     cell's current active anchor (a retired or replaced anchor,
--     e.g. one requiring different launch argv, refuses).
--   * ``profile_alias`` -- the cell's active lead binding's profile
--     alias at mint time (``cmux_surface_bindings``); consumption
--     refuses on any change.
--   * ``binding_generation`` -- the cell's active lead binding's OWN
--     generation at mint time. Deliberately distinct from the
--     existing ``generation`` column: ``generation`` names the
--     protocol identity a stale-generation reconnect will resend (and
--     is INTENTIONALLY allowed to differ from the binding's current
--     generation -- that mismatch is the entire reason a grant exists
--     for that call site), while ``binding_generation`` freezes what
--     the binding's generation WAS the moment this grant was minted,
--     so consumption can refuse a grant made stale by a SECOND,
--     independent relaunch landing between mint and consumption.
--   * ``package_hash`` -- the seat's bound role package content hash
--     at mint time (``seat_package_bindings.content_hash`` for this
--     cell and ``binding_generation``), or NULL when the binding
--     carries no package binding at all; consumption refuses on any
--     change (NULL only matches NULL).
--
-- Any mismatch at consumption is refused with a typed
-- ``GRANT_AUTHORITY_MISMATCH:<field>`` journal entry
-- (``channel.reconnect_grant_authority_mismatch``); the grant is
-- NOT consumed (it stays ``granted`` for a later, genuinely matching
-- attempt within its TTL) and the registration is refused exactly as
-- it would be with no grant at all -- a prior out-of-band proof never
-- defeats a current authoritative mismatch.
--
-- Reviewer correction (packet 1, second cycle): the columns above
-- still bound a grant only to the SEAT's pid (``seat_pid``), never to
-- the SIDECAR's own pid, and froze ``sidecar_identity`` as the active
-- anchor's ``session_id`` -- a value that is essentially constant for
-- a cell and proves nothing about which process is connecting. Two
-- sibling sidecars sharing one parent seat (a lead's sidecar and a
-- subagent's re-spawned copy of it, the INFRA-255 shape) derive the
-- SAME ``seat_pid``, so a grant minted for one could be consumed by a
-- registration attempt from the OTHER. Two new columns bind the EXACT
-- sidecar process instead:
--
--   * ``sidecar_pid`` -- the prior registration's own ``peer_pid``,
--     independently re-proven alive and owning the seat at mint time
--     (``ChannelReconnect.recover``, via the SAME
--     ``seat_process_proof``/``read_process_lineage`` predicate the
--     hub applies to a live connection). Consumption
--     (``ChannelReconnect.consume_in``) now additionally takes the
--     CONSUMING connection's own OS-authenticated ``peer_pid`` and
--     refuses unless it equals this column exactly.
--   * ``sidecar_proof_json`` -- the lineage fingerprint that proved
--     ``sidecar_pid`` at mint time: ``{"pid", "ppid", "argv_template_
--     match", "start_time"}`` (``ppid`` is the seat pid its parent was
--     proven to be; ``start_time`` is ``null`` -- the current lineage
--     reader exposes no process-start-time signal). Consumption
--     re-derives this SAME fingerprint fresh, from a live lineage read
--     of the consuming ``peer_pid`` taken right now, and refuses on
--     any difference -- never trusting the frozen JSON as proof on its
--     own, since an OS pid can be reused by an unrelated process
--     between mint and consumption.
--
-- ``sidecar_identity`` keeps its column but changes meaning: it is now
-- the canonical string ``f"pid:{sidecar_pid}"`` (or ``f"pid:
-- {sidecar_pid}:{start_time}"`` when a start time is available) --
-- informational/audit only, never itself compared at consumption
-- (``sidecar_pid``/``sidecar_proof_json`` are the enforced columns).
-- Any mismatch on the exact sidecar process is refused as the typed
-- ``GRANT_AUTHORITY_MISMATCH:sidecar`` reason, with the same
-- not-consumed, refuse-the-registration behavior as every other
-- authority fact above.
--
-- Reviewer correction (packet 3): a partial unique index enforces "at
-- most one LIVE grant per exact (cell_id, session_id)" durably, not
-- merely by an eligibility read that ran before the insert. Combined
-- with ``ChannelReconnect.recover`` moving that same eligibility
-- check (plus lazily expiring stale ``granted`` rows) INSIDE the
-- insertion's own ``BEGIN IMMEDIATE`` transaction, two racing
-- ``recover`` executions for the same identity can mint at most one
-- live grant: the loser's insert violates this index and is reported
-- as the typed ``GRANT_ALREADY_LIVE`` refusal, with zero effect.
CREATE TABLE channel_reconnect_grants (
    grant_id TEXT PRIMARY KEY,
    cell_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    seat_pid INTEGER,
    anchor_id TEXT,
    profile_alias TEXT,
    binding_generation INTEGER,
    sidecar_identity TEXT,
    package_hash TEXT,
    sidecar_pid INTEGER,
    sidecar_proof_json TEXT,
    proof_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('granted', 'consumed', 'expired')),
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX channel_reconnect_grants_cell_session_state
    ON channel_reconnect_grants(cell_id, session_id, state);

-- Packet 3: at most one LIVE (``state = 'granted'``) grant may ever
-- exist for one exact (cell_id, session_id) pair -- a durable CAS
-- backstop behind the in-transaction eligibility recheck, so a race
-- that slips past that recheck (or any future caller that forgets it)
-- still cannot mint two usable grants for the same identity.
CREATE UNIQUE INDEX channel_reconnect_grants_live_unique
    ON channel_reconnect_grants(cell_id, session_id)
    WHERE state = 'granted';

-- Reviewer correction (packet 4): an abrupt hub death (process killed,
-- host crash) never runs ``ChannelHub.stop()``, so its
-- ``channel_registrations`` rows stay durably ``active`` even though
-- no live socket connection remains anywhere. A hub restart must be
-- able to durably tell "a registration accepted by a hub instance
-- that is no longer this one" apart from "a registration this hub
-- itself accepted" -- one row per hub run (``ChannelHub.start``)
-- makes that distinction durable and monotonic (newest ``started_at``
-- wins), and ``channel_registrations.hub_incarnation_id`` stamps
-- which incarnation accepted each registration row.
CREATE TABLE channel_hub_incarnations (
    hub_incarnation_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL
);

ALTER TABLE channel_registrations ADD COLUMN hub_incarnation_id TEXT;

INSERT INTO schema_migrations(version, applied_at)
VALUES (77, CURRENT_TIMESTAMP);
COMMIT;
