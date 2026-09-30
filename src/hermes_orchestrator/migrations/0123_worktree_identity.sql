BEGIN IMMEDIATE;
-- INFRA-371 (Sol correction db630835, storage half; vocabulary and
-- indexing updated by correction 18656c91): ONE durable, typed,
-- filesystem-independent worktree identity per lease and per packet,
-- established at the authoritative write boundary
-- (``WorktreeLeases.register_in`` right after ``git worktree add`` or
-- for an existing non-git directory; ``SubagentPackets.create`` when
-- the packet is planned) while the checkout provably exists, and
-- consumed VERBATIM by every later comparison -- never recomputed from
-- the stored path at read time, which is exactly the defect:
-- ``canonical_worktree_identity`` realpath'd a stored path only while it
-- still existed and fell back to raw text afterwards, so unlinking a
-- symlink alias silently changed ownership equality for every
-- packet/lease/binding/graph/scheduler comparison.
--
-- Vocabulary (``graph_lifecycle.parse_worktree_identity``):
--   wt:phys:<uuid>            ONE minted physical identity for any real,
--                             existing checkout (git or not); a uuid
--                             read from -- or minted exactly once into
--                             -- a durable marker file living INSIDE the
--                             checkout itself (its own git admin dir, or
--                             ``.hermes-worktree-identity`` for a
--                             non-git directory), so a rename, a linked
--                             worktree named ``main``, an alias removal
--                             or a supported move never changes it, and
--                             two distinct checkouts are always
--                             distinct.
--   wt:issue:<ISSUE-ID>       a synthetic, non-path exclusive marker.
--   wt:legacy:<lease_id|packet_id>
--                             unprovable: a PRE-correction row whose
--                             stored path does not exist AT ALL at
--                             backfill/repair time (see below) -- there
--                             is no filesystem evidence left to capture
--                             for it, unlike a live write boundary or an
--                             existing directory still found then.
--
-- Nullable on purpose: every row that predates this migration is
-- backfilled deterministically, NEVER as a side effect of a read
-- (correction 18656c91 P2/P3) -- only inline, in fixed-size batches
-- composed on the caller's own transaction, at the write boundaries
-- that already touch a project's rows (``bind_node_in``,
-- ``transfer_resources_in``, ``upsert_node_in``,
-- ``graph_lifecycle.backfill_worktree_identities[_in]``), or through
-- the explicit, standalone ``graph_lifecycle.repair_worktree_identities``
-- maintenance operation (``work-graph repair-worktree-identities``): a
-- stored path that is still a real checkout right now gets its
-- ``wt:phys:<uuid>`` identity, read or minted once; only a path that
-- does not exist at all gets ``wt:legacy:<row id>``, a typed identity
-- that no comparison may ever prove equal OR unequal to anything --
-- every equality-requiring comparison refuses typed
-- (``worktree_identity_unprovable``) with zero writes instead of
-- silently changing ownership.
--
-- Renumbered to 0123 at integration with INFRA-364's 0116
-- (ci_repair_custody, off the same former maximum 114), INFRA-375's own
-- 0117 (ci_repair_custody_escalated_origin) and, from the SAME 375
-- merge, 0118 (stack_binding_custody_id) and 0119
-- (merge_intent_custody_id) -- both developed on main independently of
-- this branch and already merged into it. This file was previously
-- numbered 0118 while 375's own 117 was still the only reserved gap;
-- once 375 shipped 118 and 119 as well, this migration moved again, to
-- 120; then, once INFRA-381's own 0120 (candidate_pull_requests) and
-- correction af0d84c0's own 0121 (its custody-upgrade rebuild) claimed
-- both of those numbers in turn, it moved once more, to 122; finally,
-- once INFRA-387's own 0122 (github_merge_effect_inclusions) claimed
-- that number too, it moved once more, to the next free number, 123.
-- Migrations apply by file glob in sorted file-name order (``db.py``'s
-- ``_apply_migrations``), never by contiguous integer succession, so
-- this is a pure rename: the DDL and semantics below are unchanged by
-- any renumber.
--
-- Correction 18656c91 P3: a partial index on ``worktree_identity IS
-- NULL`` for each table keeps every bounded backfill/repair batch's
-- ``SELECT ... LIMIT`` -- and the standalone repair operation's
-- "how much is left" count -- an index range scan over exactly the
-- still-pending rows, never a full table scan, however large the table
-- grows once the vast majority of rows are already converted.
--
-- SQLite has no ``ADD COLUMN IF NOT EXISTS`` and no pure-SQL
-- ``PRAGMA table_info`` guard, so a bare re-execution of this script
-- outside the runner still fails with ``sqlite3.OperationalError:
-- duplicate column name`` (see
-- ``test_competing_opens_never_reexecute_a_bare_add_column_migration``'s
-- own probe fixture for that hazard in isolation). Two ``Database.open``
-- calls racing this exact version now converge cleanly, though:
-- INFRA-364's runner takes its own ``BEGIN IMMEDIATE`` per version and
-- re-reads ``schema_migrations`` under that lock before running the
-- version's script, so the loser sees 123 already recorded and never
-- re-executes the ``ADD COLUMN`` at all (see
-- ``test_concurrent_opens_converge_on_one_migration_0123_commit`` in
-- tests/test_db.py, retargeted to 123 at this renumber). The DDL here is
-- kept minimal so that guard needs nothing from this file.
ALTER TABLE worktree_leases ADD COLUMN worktree_identity TEXT;
ALTER TABLE subagent_packets ADD COLUMN worktree_identity TEXT;
-- Pre-submission critique (correction 18656c91, finding 1): a partial
-- index whose predicate is never implied by any hot-path query is dead
-- weight -- ``subagent_packets.worktree`` is declared ``NOT NULL`` (see
-- 0045), so ``worktree IS NOT NULL`` in the old predicate was always
-- true and contributed nothing; every backfill/peek/repair/count on
-- ``subagent_packets`` still fell back to a full scan. Each table now
-- gets a single-column, PK-keyed partial index for the project-less
-- (standalone repair, no ``--project``) case, PLUS a
-- ``(project_key, pk)`` partial variant for the project-scoped hot path
-- (``bind_node_in``/``transfer_resources_in``/``upsert_node_in``'s
-- composed backfill, and a ``--project``-filtered repair batch), so
-- both shapes are an index range scan, never ``SCAN TABLE``. Finding 8
-- additionally narrows every predicate to the rows a consumer can ever
-- still read: a reclaimed lease or a terminal
-- (failed/rejected/accepted) packet is durably settled and nothing
-- ever looks at its identity again, so backfill/repair skip it and the
-- index predicate matches that same exclusion (kept in exact sync with
-- ``NON_TERMINAL_PACKET_STATES`` in graph_lifecycle.py).
CREATE INDEX worktree_leases_identity_pending_idx
    ON worktree_leases(lease_id)
    WHERE worktree_identity IS NULL AND state != 'reclaimed';
CREATE INDEX worktree_leases_identity_pending_project_idx
    ON worktree_leases(project_key, lease_id)
    WHERE worktree_identity IS NULL AND state != 'reclaimed';
CREATE INDEX subagent_packets_identity_pending_idx
    ON subagent_packets(packet_id)
    WHERE worktree_identity IS NULL
    AND state IN ('planned', 'reserved', 'returned');
CREATE INDEX subagent_packets_identity_pending_project_idx
    ON subagent_packets(project_key, packet_id)
    WHERE worktree_identity IS NULL
    AND state IN ('planned', 'reserved', 'returned');
-- Finding 1: the resolver's own evidence query
-- (``WorktreeClaimResolver.__init__``) filters
-- ``subagent_packets`` by ``project_key`` and a non-terminal ``state``
-- IN-list with no existing covering index -- a plain (not partial)
-- composite index, since that query's own predicate is
-- ``worktree_identity IS NOT NULL``, the opposite of the partial
-- indexes above.
CREATE INDEX subagent_packets_project_state_idx
    ON subagent_packets(project_key, state);
-- Correction 97071647 (P3): ``_historical_identities_for_path`` (the
-- one-time legacy claims_json conversion's own uniqueness proof) reads
-- EVERY lease/packet row -- live or terminal -- whose stored path text
-- equals a claim's raw remainder exactly, scoped by project_key; a
-- covering composite index makes that an index-only lookup instead of
-- a full scan of the project's (or the whole table's) history.
CREATE INDEX worktree_leases_project_path_idx
    ON worktree_leases(project_key, path, worktree_identity);
CREATE INDEX subagent_packets_project_worktree_idx
    ON subagent_packets(project_key, worktree, worktree_identity);
-- Correction 97071647 (P3): the standalone repair operation's third
-- batch used to select candidate ``work_nodes``/``work_node_bindings``
-- rows with an unindexed ``claims_json LIKE '%worktree:%'`` scan --
-- SQLite's LIKE optimization only helps a PREFIX pattern, never one
-- that opens with ``%``, so this was a full table scan on every call
-- however few rows still needed conversion.
--
-- Correction 1b5bd510 (P2): the bare ``%worktree:%`` predicate matched
-- ANY claim text containing that substring anywhere -- e.g. a file
-- claim literally named ``file:src/worktree:adapter.py`` -- and
-- permanently classified it as convertible. The predicate was then
-- anchored on the JSON element boundary (``%"worktree:%``) so only a
-- claim that itself STARTS with ``worktree:`` would match.
--
-- Correction 4bb79c5b (P3): that element-boundary anchor was STILL a
-- substring test over the raw ``claims_json`` TEXT, not over each
-- DECODED array element, and it broke two ways: (1) SQLite's ``LIKE``
-- is ASCII CASE-INSENSITIVE, so a claim like ``"WorkTree:/x"`` matched
-- ``%"worktree:%`` and was marked pending FOREVER, even though
-- ``_convert_legacy_claims_json``'s own ``str.startswith("worktree:")``
-- check is case-sensitive and would never touch it -- an unfixable,
-- permanently-selected row (``remaining`` could never reach zero); (2)
-- the literal text ``"worktree:`` can appear INSIDE a valid claim's own
-- escaped value with no element actually starting there --
-- ``file:src/"worktree:adapter.py`` serializes as
-- ``["file:src/\"worktree:adapter.py"]``, and the escaped quote right
-- before ``worktree:`` reproduces the exact ``"worktree:`` byte
-- sequence the predicate looked for, even though the array holds
-- exactly one element and it does not start with ``worktree:`` at all.
-- Both defects are exactly what a VIRTUAL generated column recomputing
-- a raw-text LIKE could never see past: it has no access to the
-- decoded array, only the serialized bytes.
--
-- ``claims_worktree_pending`` is therefore now a STORED, real column
-- (default 0, backfilled below) -- no longer a VIRTUAL one SQLite
-- recomputes on its own. Every writer of ``claims_json``
-- (``project_work_graph.upsert_node_in``, ``graph_lifecycle.
-- bind_node_in``'s own upsert AND its terminal-binding claims release,
-- ``graph_lifecycle.transfer_resources_in``'s two binding writes, and
-- the standalone repair's own third-batch conversions) computes and
-- writes this column itself, in the SAME statement as its own
-- ``claims_json`` write, via ``graph_lifecycle.claims_worktree_pending``
-- -- the identical rule ``graph_lifecycle._is_pending_worktree_claim``
-- applies to each DECODED array element: a JSON STRING element whose
-- Python ``str.startswith("worktree:")`` is true (case-sensitive).
--
-- Correction 3f756037 (P4): an issue-shaped remainder
-- (``worktree:<ISSUE-ID>``) is counted pending TOO, no longer excluded.
-- The prior rule excluded it on the reasoning that ``typed_claim``
-- already resolves it correctly at READ time with no rewrite required
-- -- true, but ``graph_lifecycle._convert_legacy_claims_json`` still
-- durably REWRITES an issue-shaped raw marker to
-- ``wt:issue:<ISSUE-ID>`` (its own docstring: "MUST also count as a
-- conversion"), and the exclusion meant this column -- and this exact
-- backfill -- never counted such a row pending in the first place: the
-- standalone repair's own batch select (``WHERE claims_worktree_pending
-- = 1``) never even saw it, so ``work-graph repair-worktree-identities``
-- reported ``converted=0``/``remaining=0`` while the row's claims_json
-- stayed raw ``worktree:`` text forever -- a false completion through
-- the CLI, not a correct exemption.
--
-- The backfill below for EXISTING rows must apply that identical rule
-- to converge with every later Python-side write, so it walks each
-- row's claims_json array with ``json_each`` -- operating on the
-- DECODED element VALUE, never the raw serialized TEXT, so neither of
-- the two false-positive defects above (ASCII-insensitive ``LIKE``, an
-- escaped-quote substring reproducing the element-boundary anchor) is
-- reachable. ``substr`` is byte-exact and case-sensitive by SQLite's
-- default BINARY collation, matching Python's ``str.startswith``
-- exactly -- unlike the old predicate's ``LIKE``.
ALTER TABLE work_nodes ADD COLUMN claims_worktree_pending INTEGER
    NOT NULL DEFAULT 0;
ALTER TABLE work_node_bindings ADD COLUMN claims_worktree_pending INTEGER
    NOT NULL DEFAULT 0;
UPDATE work_nodes SET claims_worktree_pending = (
    CASE WHEN EXISTS (
        SELECT 1 FROM json_each(work_nodes.claims_json) AS je
        WHERE je.type = 'text'
          AND substr(je.value, 1, 9) = 'worktree:'
    ) THEN 1 ELSE 0 END
);
UPDATE work_node_bindings SET claims_worktree_pending = (
    CASE WHEN EXISTS (
        SELECT 1 FROM json_each(work_node_bindings.claims_json) AS je
        WHERE je.type = 'text'
          AND substr(je.value, 1, 9) = 'worktree:'
    ) THEN 1 ELSE 0 END
);
-- The global (no ``--project``) partial index, keyed on ``node_id``
-- (the third batch's own ``ORDER BY``) so the batch's ``LIMIT`` is
-- satisfied by an index range scan alone, never a temp B-tree sort.
CREATE INDEX work_nodes_worktree_pending_idx
    ON work_nodes(claims_worktree_pending, node_id)
    WHERE claims_worktree_pending = 1;
CREATE INDEX work_node_bindings_worktree_pending_idx
    ON work_node_bindings(claims_worktree_pending, node_id)
    WHERE claims_worktree_pending = 1;
-- Correction 4bb79c5b (P2): a project-scoped repair call's third batch
-- used to walk the GLOBAL ``(claims_worktree_pending, node_id)`` index
-- above with ``project_key`` only as a RESIDUAL filter -- every OTHER
-- project's pending rows ahead of this project's own, in ``node_id``
-- order, were still visited (and rejected one at a time) before this
-- project's own candidates were ever reached, so a large unrelated
-- backlog inflated a scoped call's own bounded work without limit.
-- ``work_nodes`` gets its own project-keyed partial index so a scoped
-- batch select/count is a direct range scan over exactly this
-- project's pending rows.
CREATE INDEX work_nodes_worktree_pending_project_idx
    ON work_nodes(project_key, node_id)
    WHERE claims_worktree_pending = 1;
-- ``work_node_bindings`` had no ``project_key`` column of its own at
-- this point in this migration's own history (its project came only
-- from a JOIN onto ``work_nodes``), so no partial index on IT could
-- ever answer a project-scoped query the same way.
-- ``graph_lifecycle.repair_worktree_identities`` used to discover a
-- project's candidate binding node_ids OUTSIDE its own write lock,
-- driven from THIS plain (non-partial -- every node of the project, not
-- just its own pending ones, since a binding's pending flag is
-- independent of its node's) project-ordered index, CROSS JOINed onto
-- ``work_node_bindings.claims_worktree_pending``: cost was bounded by
-- the target project's own node count, never by another project's
-- pending row count in ``work_node_bindings`` -- but STILL
-- proportional to the target project's own total node history, pending
-- or not (correction 3f756037 P3's own defect: a project with a large,
-- overwhelmingly non-pending node history still cost discovery work
-- proportional to that count before ever reaching -- or exhausting
-- without finding -- its own pending binding).
CREATE INDEX work_nodes_project_node_idx
    ON work_nodes(project_key, node_id);
-- Correction 3f756037 (P3): ``work_node_bindings`` now durably carries
-- its OWN ``project_key`` column, populated by every writer of its
-- ``claims_json`` in the SAME statement as that write
-- (``graph_lifecycle.bind_node_in``'s own upsert AND its
-- terminal-binding claims release, ``graph_lifecycle.
-- transfer_resources_in``'s two binding writes) -- never recomputed
-- from a join at read time -- with a dedicated partial index mirroring
-- ``work_nodes_worktree_pending_project_idx`` above, keyed
-- ``(project_key, node_id) WHERE claims_worktree_pending = 1``. A
-- project-scoped repair call's binding discovery now seeks DIRECTLY
-- into this project's own pending bindings through this index alone --
-- bounded by the target project's own PENDING binding count, never by
-- its total node count (the defect above) and never by another
-- project's pending backlog. ``work_nodes_project_node_idx`` above is
-- no longer read by this discovery path but is left in place: removing
-- it is no part of this correction, and it may still serve any other
-- project-scoped node_id lookup.
--
-- Backfilled below from the owning ``work_nodes`` row -- the only
-- durable source of truth for which project a PRE-existing binding
-- belongs to (every binding's ``node_id`` is a foreign key into
-- ``work_nodes``, so this subquery always matches exactly one row) --
-- so an existing binding converges with what every later writer above
-- would have written for it, migration-safe regardless of how many
-- other unrelated migrations run in the same ``Database.open`` call.
ALTER TABLE work_node_bindings ADD COLUMN project_key TEXT;
UPDATE work_node_bindings SET project_key = (
    SELECT n.project_key FROM work_nodes n
    WHERE n.node_id = work_node_bindings.node_id
);
CREATE INDEX work_node_bindings_worktree_pending_project_idx
    ON work_node_bindings(project_key, node_id)
    WHERE claims_worktree_pending = 1;
-- Correction 3f756037 (Sol packet 2, important): ``graph_lifecycle.
-- durable_live_worktree_identity_matches_in`` -- the durable-seed
-- lookup a write boundary (``WorktreeLeases.register_in``,
-- ``SubagentPackets.create``) consults on its OWN transaction before
-- letting a fresh identity marker be minted -- used to scan EVERY live
-- row of EVERY project and call ``os.path.realpath`` once per row:
-- 10/1,000/5,000 unrelated live rows cost 10/1,000/5,000 realpath
-- calls and a proportional VM-step count for a lookup that only ever
-- cares about ONE checkout. ``checkout_key`` is the row's own
-- canonical realpath -- the SAME text ``os.path.realpath`` would
-- recompute from the row's stored ``path``/``worktree``, but computed
-- and persisted ONCE, at the row's own authoritative write boundary
-- (``register_in``/``create``, and the composed/standalone identity
-- backfills that already resolve a row's real path), never
-- recomputed at read time -- so a lookup by THIS checkout's own
-- realpath becomes a single indexed ``checkout_key = ?`` seek, with
-- ZERO further realpath calls for any row that already carries one.
-- Nullable, exactly like ``worktree_identity`` itself (this migration's
-- own rationale above): a bare ``ADD COLUMN`` cannot compute a realpath in
-- pure SQL, so an existing row is backfilled lazily, in code, at the
-- identical write boundaries that already backfill ``worktree_identity``
-- for a NULL row -- never as a side effect of a read. Each partial
-- index is filtered to exactly the live states :func:`durable_live_
-- worktree_identity_matches_in`/:data:`NON_TERMINAL_PACKET_STATES`
-- already restrict to, mirroring ``*_identity_pending_idx`` above; the
-- companion ``checkout_key IS NULL`` index bounds the fallback query
-- for a row that has not been keyed yet by however many such rows
-- exist, never by how many OTHER, already-keyed live rows exist in any
-- project -- so a fully migrated database's lookup cost never grows
-- with unrelated history either way.
ALTER TABLE worktree_leases ADD COLUMN checkout_key TEXT;
ALTER TABLE subagent_packets ADD COLUMN checkout_key TEXT;
CREATE INDEX worktree_leases_checkout_key_idx
    ON worktree_leases(checkout_key)
    WHERE checkout_key IS NOT NULL AND state != 'reclaimed';
CREATE INDEX worktree_leases_checkout_key_pending_idx
    ON worktree_leases(lease_id)
    WHERE checkout_key IS NULL AND state != 'reclaimed'
    AND worktree_identity IS NOT NULL;
CREATE INDEX subagent_packets_checkout_key_idx
    ON subagent_packets(checkout_key)
    WHERE checkout_key IS NOT NULL
    AND state IN ('planned', 'reserved', 'returned');
CREATE INDEX subagent_packets_checkout_key_pending_idx
    ON subagent_packets(packet_id)
    WHERE checkout_key IS NULL
    AND state IN ('planned', 'reserved', 'returned')
    AND worktree_identity IS NOT NULL;
INSERT INTO schema_migrations(version, applied_at)
VALUES (123, CURRENT_TIMESTAMP);
COMMIT;
