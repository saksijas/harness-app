BEGIN IMMEDIATE;
-- INFRA-336 finding 3: replace the per-event fan-out over every bound
-- node with a constant-cost watermark. ``checked_sequence`` records the
-- durable event watermark each binding was last verified against;
-- ``graph_lifecycle.tick`` walks only bindings whose ``checked_sequence``
-- trails ``work_graph_repair.event_watermark``, in bounded batches.
ALTER TABLE work_node_bindings ADD COLUMN checked_sequence INTEGER NOT NULL DEFAULT 0;
-- Matches tick's own bounded selection order (WHERE checked_sequence<?
-- ORDER BY checked_sequence, node_id LIMIT ?) so the watermark-driven
-- path stays O(limit), not O(bindings), as bindings grow.
CREATE INDEX work_node_bindings_checked ON work_node_bindings(checked_sequence, node_id);
-- Sol correction on 86fdbd2: the resource claims committed to the bound
-- execution, snapshotted at bind time and unioned on every renewal while
-- the executor still occupies its lane. Editing the node's claims (scope
-- drift) must not free a resource the running execution may still use;
-- the snapshot is what the graph holds against other work until the
-- execution finishes.
ALTER TABLE work_node_bindings ADD COLUMN claims_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE work_graph_repair ADD COLUMN event_watermark INTEGER NOT NULL DEFAULT 0;
-- Durable round-robin position for the periodic full sweep: on a quiet
-- ledger (no new events, nothing completing) every processed binding's
-- checked_sequence collapses back to the same watermark value, so
-- ordering candidates by checked_sequence alone would pick the exact
-- same low-node_id batch every 60 seconds forever. sweep_cursor instead
-- names the last node_id the sweep visited, so each due sweep continues
-- strictly after it (wrapping back to the start once exhausted),
-- guaranteeing every binding is eventually revisited.
ALTER TABLE work_graph_repair ADD COLUMN sweep_cursor TEXT NOT NULL DEFAULT '';
-- ``work_graph_dirty`` is retired: it was populated by an O(bindings)
-- write on every event (the exact cost finding 3 flags), and its
-- per-node causation_sequence column silently reattributed completion
-- to whichever unrelated event happened to run last (finding 4). Any
-- rows it still holds are discarded here; nothing is lost because every
-- binding's checked_sequence starts at 0, below any watermark a
-- pre-existing event has already reached, so the next tick's bounded
-- sweep naturally reconsiders it.
DROP TABLE work_graph_dirty;
INSERT INTO schema_migrations(version, applied_at) VALUES (104, CURRENT_TIMESTAMP);
COMMIT;
