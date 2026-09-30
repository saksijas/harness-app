-- INFRA-322 (Sol correction 8e5d1413, reviewed commit f02e72f):
-- ``lead_children.child_id`` is the SubagentStart/SubagentStop lifecycle
-- agent id; ``subagent_packets.tool_use_id`` is the PreToolUse invocation
-- id. Two prior call sites (residual_completion.py, terminal_ownership.py)
-- joined these two columns directly, treating them as the same identity --
-- they are not. hook_install.py installs the child-start hook on
-- SubagentStart, which shares its agent_id namespace with SubagentStop,
-- never on PreToolUse, whose tool_use_id names the invocation, not the
-- spawned agent lifecycle.
--
-- This table is the EVIDENCED mapping between the two namespaces, captured
-- from the real producer paths a lead transcript actually carries: a
-- launch-result record (``toolUseResult.agentId`` alongside the
-- ``tool_result`` block's own ``tool_use_id``, source ``launch_result``)
-- and a ``<task-notification>`` block's ``<task-id>``/``<tool-use-id>``
-- pair (source ``notification``). The two namespaces are never equated --
-- every row is one observed binding, scoped to the exact session it was
-- observed in.
--
-- A child with EXACTLY ONE row for a session is BOUND to that
-- tool_use_id. A child with more than one DISTINCT tool_use_id row, or a
-- tool_use_id claimed by more than one child in the same session, is
-- AMBIGUOUS -- contradictory evidence is surfaced, never silently
-- resolved by picking one candidate over another.
BEGIN IMMEDIATE;

CREATE TABLE lead_child_invocations (
    session_id TEXT NOT NULL,
    child_id TEXT NOT NULL,        -- lifecycle agent_id (lead_children.child_id)
    tool_use_id TEXT NOT NULL,     -- PreToolUse invocation id (subagent_packets.tool_use_id)
    source TEXT NOT NULL CHECK (source IN ('launch_result', 'notification')),
    bound_at TEXT NOT NULL,
    PRIMARY KEY (session_id, child_id, tool_use_id)
);

CREATE INDEX lead_child_invocations_tool_use
    ON lead_child_invocations(session_id, tool_use_id);

INSERT INTO schema_migrations(version, applied_at)
VALUES (97, CURRENT_TIMESTAMP);
COMMIT;
