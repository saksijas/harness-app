BEGIN IMMEDIATE;
-- INFRA-386: reclaim inactive worktrees automatically when harness work
-- completes. The durable cleanup REQUEST queue lives on the lease row
-- itself, never in a second cleanup subsystem: a completion, cancellation
-- or child integration enqueues an idempotent attempt
-- (``WorktreeLeases.request_cleanup_in``: one compare-and-set on
-- ``cleanup_requested_at IS NULL`` plus one ``worktree.cleanup_requested``
-- event per row it actually changed), and the bounded automatic attempt
-- (``WorktreeCustodian.reclaim_requested``) drains it in request order.
--
--   cleanup_requested_at  -- when the request was recorded; NULL = never
--                            requested. Never cleared: a live lease with a
--                            request is either reclaimed or deferred.
--   cleanup_reason        -- the requester's own reason (``issue_completed``,
--                            ``issue_cancelled``, ``child_integrated`` ...).
--   cleanup_attempts      -- how many automatic attempts DEFERRED so far;
--                            drives the 1,2,4,...,60-minute backoff.
--   cleanup_last_reason   -- the typed ``<kind>:<identity>`` obligation or
--                            refusal the last attempt recorded.
--   cleanup_next_after    -- the instant before which the queue skips this
--                            row; NULL = eligible now.
--   retained_kind/_ref    -- the truthful retention evidence the custodian
--                            resolved for the checkout's HEAD before
--                            removal: ``review_merged`` (a merged review of
--                            exactly that sha, ref = merge sha),
--                            ``integration_contains`` (HEAD reachable from
--                            the fetched integration branch, ref =
--                            ``<remote>/<integration>``) or
--                            ``remote_verified`` (the lease's own durable
--                            remote verification names HEAD, ref =
--                            ``<remote>/<branch>@<sha>``). Bound by the
--                            cleanup claim's compare-and-set.
--
-- The partial index serves exactly the queue's own selection:
-- ``project_key = ? AND cleanup_requested_at IS NOT NULL AND state IN
-- ('active', 'checkpointed') ... ORDER BY cleanup_requested_at``.
ALTER TABLE worktree_leases ADD COLUMN cleanup_requested_at TEXT;
ALTER TABLE worktree_leases ADD COLUMN cleanup_reason TEXT;
ALTER TABLE worktree_leases ADD COLUMN cleanup_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE worktree_leases ADD COLUMN cleanup_last_reason TEXT;
ALTER TABLE worktree_leases ADD COLUMN cleanup_next_after TEXT;
ALTER TABLE worktree_leases ADD COLUMN retained_kind TEXT;
ALTER TABLE worktree_leases ADD COLUMN retained_ref TEXT;

CREATE INDEX worktree_leases_cleanup_requested_idx
    ON worktree_leases(project_key, cleanup_requested_at)
    WHERE cleanup_requested_at IS NOT NULL
    AND state IN ('active', 'checkpointed');

INSERT INTO schema_migrations(version, applied_at) VALUES (126, CURRENT_TIMESTAMP);
COMMIT;
