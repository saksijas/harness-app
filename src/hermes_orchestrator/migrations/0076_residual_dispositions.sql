BEGIN IMMEDIATE;
-- INFRA-274: gating an issue's Done transition on a Completion Check
-- means an operator (or an already-accepted scope) must be able to
-- DISPOSITION whatever residual work ``residual_completion.py``'s
-- resolver reported -- same_scope (wake the live cell to keep
-- working the issue), new_scope (spin off a linked follow-up issue),
-- or obsolete (record why the residual no longer blocks completion).
-- This table is that durable, idempotent record: one row per applied
-- disposition, keyed by an operator- or resolver-supplied
-- ``idempotency_key`` so a replayed apply (e.g. a resumed completion
-- transaction) is a pure no-op rather than a second wake or a second
-- follow-up admission. ``state`` carries only ``'applied'`` today --
-- every write here is the effect of an already-accepted
-- ``ResidualDecision`` (see ``residual_completion.py``'s resolver);
-- there is no separate pending/rejected lifecycle to model.
--
-- Reviewer correction (coverage binding, idempotency fingerprint):
-- ``covered_residuals_json`` freezes the EXACT blocking residual
-- inventory (sorted ``{kind, identity, state}`` triples) this
-- disposition was decided against, and ``inventory_fingerprint`` is a
-- sha256 digest of that same canonical JSON -- ``CompletionBarrier.
-- check_in`` authorizes completion only while the issue's CURRENT
-- blocking set is covered by this frozen inventory, so a residual
-- that appears after the disposition was applied can never inherit a
-- waiver it was never decided against. ``request_fingerprint`` is a
-- sha256 digest over the whole logical request (project, issue,
-- disposition, decider, evidence, follow-up spec, brief, reason, and
-- ``inventory_fingerprint``) -- replaying ``idempotency_key`` is only
-- ever a true no-op when this also matches; a reused key for a
-- materially different request is a typed conflict instead.
CREATE TABLE residual_dispositions (
    disposition_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    project_key TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    disposition TEXT NOT NULL CHECK (
        disposition IN ('same_scope', 'new_scope', 'obsolete')
    ),
    decided_by TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    follow_up_issue_id TEXT,
    follow_up_node_id TEXT,
    assignment_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('applied')),
    reason TEXT,
    covered_residuals_json TEXT NOT NULL DEFAULT '[]',
    inventory_fingerprint TEXT NOT NULL DEFAULT '',
    request_fingerprint TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX residual_dispositions_project_issue
    ON residual_dispositions(project_key, issue_id, created_at);

INSERT INTO schema_migrations(version, applied_at)
VALUES (76, CURRENT_TIMESTAMP);
COMMIT;
