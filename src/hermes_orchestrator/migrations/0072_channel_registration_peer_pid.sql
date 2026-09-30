BEGIN IMMEDIATE;
-- INFRA-261 (Sol correction b0e470e9, packet 2): reconnect verification
-- for ``restart-stalled-lead`` must causally identify the REPLACEMENT
-- sidecar this restart's own respawn launched, not merely a
-- registration row that is new and matches the right cell/session/
-- generation -- a delayed incumbent (the OLD process, reconnecting on
-- its own after a transient drop) can satisfy every one of those
-- predicates without ever being the process the respawn started.
-- Registration-id novelty plus timestamps cannot tell the two apart,
-- since both are observed facts about the ROW, not about the process
-- that opened the connection.
--
-- ``channel_hub`` already reads the registering sidecar's OS-level
-- peer pid at accept time (INFRA-255's ``_read_peer_pid``, used today
-- only to detect a same-identity ownership conflict); this column
-- durably records it on the registration row itself so a later reader
-- (``lead_restart``'s verification) can correlate on the PROCESS that
-- registered, not merely the row. NULL when the platform or transport
-- could not prove a peer pid -- callers must treat NULL as "cannot
-- correlate", never as an implicit match.
--
-- Amended in place (correction 96edd345, before this migration was
-- ever applied to any live database -- the live schema was still 70
-- when this correction landed, exactly like the amendment to 0071) to
-- ALSO add ``seat_pid``: the pid of the registering sidecar's DIRECT
-- PARENT -- the role-owning claude root ``channel_hub.seat_process_
-- proof`` already reasons about -- derived at registration time via
-- an injectable ``parent_pid`` collaborator and recorded alongside
-- ``peer_pid`` in ``ChannelHub._record_registration``. Sol's evidence:
-- a pid-novelty-against-history rule built on ``peer_pid`` ALONE broke
-- immediately after THIS upgrade, because every pre-existing row's
-- ``peer_pid`` is NULL -- a delayed incumbent reconnecting with its
-- unchanged (now first-recorded) pid is trivially "absent" from an
-- empty historical set. ``lead_restart``'s verification therefore
-- stops comparing against history at all and instead correlates
-- POSITIVELY: a registration's ``seat_pid`` must equal the pid of the
-- live claude root the restart operation itself observes immediately
-- after the respawn, and differ from the root it observed immediately
-- before -- proof that survives NULL-filled history from any earlier
-- schema entirely. NULL exactly like ``peer_pid`` when the platform or
-- transport cannot prove the parent -- never an implicit match.
ALTER TABLE channel_registrations ADD COLUMN peer_pid INTEGER;
ALTER TABLE channel_registrations ADD COLUMN seat_pid INTEGER;
INSERT INTO schema_migrations(version, applied_at)
VALUES (72, CURRENT_TIMESTAMP);
COMMIT;
