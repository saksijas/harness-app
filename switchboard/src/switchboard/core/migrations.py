"""Versioned, additive schema changes (PRAGMA user_version).

store.SCHEMA is the frozen version-0 baseline (CREATE ... IF NOT EXISTS, safe on
any existing DB). Every later change is one entry in MIGRATIONS: new tables,
new nullable/defaulted columns, new indexes. Never edit an applied entry and
never drop anything. Each migration runs in one BEGIN IMMEDIATE transaction
together with the version bump, so a crash leaves either all of it or none.
The exceptions: 26 rebuilds a table to widen a CHECK (its rows copied), and 27
drops the dormant Pair tables, which never held a row (031 Task 14).
"""

import sqlite3
from collections.abc import Sequence

Migration = tuple[int, tuple[str, ...]]

# (version, single statements).
# 034 Task 1: the gate's checks (followups README, 034 "Gate (operator,
# 2026-11-03)", and 030's live items L1 and L3), seeded by migration 35.
_GATE_CHECKS = (
    ("G1", "Jam round trip on a real repo",
     "Chat, distil a spec, revise, Publish: a real PR opens. Reopening the "
     "jam resumes its stored session.", "034"),
    ("G2", "Chat sessions",
     "New session, then switch back to yesterday's session: the brain "
     "resumes that session. Telegram /new works.", "034"),
    ("G3", "Agents",
     "Every agent of a real composed delivery shows up within a second. Ask "
     "on a live builder answers and leaves the builder's transcript "
     "untouched.", "034"),
    ("G4", "Recovery",
     "A real failed task shows its card with the failing command. Retry, "
     "Resume and Start over each work once.", "034"),
    ("G5", "Accounts",
     "All three subscriptions are healthy in Capacity, with readings less "
     "than 1 hour old.", "034"),
    ("G6", "Eval baseline",
     "The L-P3 eval baseline and an A/A run are recorded.", "034"),
    ("L1-030", "Mid-turn message reaches a real model",
     "Queue a message while a real build turn runs: the model sees it before "
     "the turn ends.", "030"),
    ("L3-030", "Long build without auto-compact",
     "A real long build finishes with no auto-compact (030's hand-off "
     "happens instead).", "030"),
)  # fmt: skip


def _sql(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


# end 034 Task 1


MIGRATIONS: list[Migration] = [
    (
        1,
        (
            "CREATE TABLE reservations ("
            " id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " run_id TEXT REFERENCES runs(id), holder TEXT NOT NULL,"
            " claimed_at TEXT NOT NULL, released_at TEXT, release_reason TEXT)",
            "CREATE UNIQUE INDEX one_held_reservation_per_task"
            " ON reservations(task_id) WHERE released_at IS NULL",
            "CREATE INDEX reservations_run ON reservations(run_id)",
        ),
    ),
    (
        # M3b: personas, task mode/persona, per-run persona and setup snapshots.
        2,
        (
            "CREATE TABLE personas ("
            " id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " description TEXT NOT NULL DEFAULT '',"
            " role TEXT NOT NULL, runtime TEXT NOT NULL, model TEXT, effort TEXT,"
            " instructions TEXT NOT NULL DEFAULT '',"
            " skills_json TEXT NOT NULL DEFAULT '[]',"
            " plugins_json TEXT NOT NULL DEFAULT '[]', capability TEXT NOT NULL,"
            " accounts_json TEXT NOT NULL DEFAULT '[]', seed_key TEXT,"
            " archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX personas_name_ci ON personas(lower(name))",
            "CREATE UNIQUE INDEX personas_seed_key ON personas(seed_key)"
            " WHERE seed_key IS NOT NULL",
            "ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'code'",
            "ALTER TABLE tasks ADD COLUMN persona_id TEXT",
            "ALTER TABLE runs ADD COLUMN persona_json TEXT",
            "ALTER TABLE runs ADD COLUMN setup_json TEXT",
        ),
    ),
    (
        # M3c: account health, fingerprint, operator disable, typed cooldown,
        # last usage. Existing accounts read as health 'unknown', not disabled.
        3,
        (
            "ALTER TABLE accounts ADD COLUMN fingerprint TEXT",
            "ALTER TABLE accounts ADD COLUMN drift_fingerprint TEXT",
            "ALTER TABLE accounts ADD COLUMN health TEXT NOT NULL DEFAULT 'unknown'",
            "ALTER TABLE accounts ADD COLUMN health_detail TEXT",
            "ALTER TABLE accounts ADD COLUMN health_at TEXT",
            "ALTER TABLE accounts ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE accounts ADD COLUMN cooldown_kind TEXT",
            "ALTER TABLE accounts ADD COLUMN cooldown_reason TEXT",
            "ALTER TABLE accounts ADD COLUMN usage_json TEXT",
            "ALTER TABLE accounts ADD COLUMN usage_at TEXT",
        ),
    ),
    # M4 Task 1
    (
        # M4 Task 1: delivery workflows (spec §15). Additive only: existing
        # tasks read workflow 'manual', existing runs step_id NULL.
        4,
        (
            "CREATE TABLE workflows ("
            " id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " kind TEXT NOT NULL, version INTEGER NOT NULL,"
            " executor TEXT NOT NULL DEFAULT 'python', status TEXT NOT NULL,"
            " personas_json TEXT NOT NULL, cycles_used INTEGER NOT NULL DEFAULT 0,"
            " cycle_cap INTEGER NOT NULL, rebuilds_used INTEGER NOT NULL DEFAULT 0,"
            " start_sha TEXT, branch TEXT NOT NULL, base_ref TEXT NOT NULL,"
            " repo_slug TEXT NOT NULL, approved_plan_id TEXT,"
            " admitted_at TEXT, admitted_by TEXT, admitted_via TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX one_workflow_per_task ON workflows(task_id)",
            "CREATE INDEX workflows_status ON workflows(status)",
            "CREATE TABLE workflow_steps ("
            " id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),"
            " seq INTEGER NOT NULL, kind TEXT NOT NULL,"
            " purpose TEXT NOT NULL DEFAULT 'initial', state TEXT NOT NULL,"
            " run_id TEXT REFERENCES runs(id),"
            " workspace_id TEXT REFERENCES workspaces(id),"
            " candidate_id TEXT REFERENCES candidates(id),"
            " input_json TEXT NOT NULL DEFAULT '{}', output_id TEXT,"
            " output_retries INTEGER NOT NULL DEFAULT 0, error TEXT,"
            " created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT)",
            "CREATE UNIQUE INDEX workflow_step_seq ON workflow_steps(workflow_id, seq)",
            "CREATE UNIQUE INDEX one_open_step_per_workflow"
            " ON workflow_steps(workflow_id)"
            " WHERE state IN ('pending','waiting_capacity','running','waiting')",
            "CREATE TABLE workspaces ("
            " id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " kind TEXT NOT NULL, path TEXT NOT NULL, sha TEXT, candidate_id TEXT,"
            " created_at TEXT NOT NULL, released_at TEXT, release_reason TEXT)",
            "CREATE UNIQUE INDEX workspace_path_live ON workspaces(path)"
            " WHERE released_at IS NULL",
            "CREATE INDEX workspaces_task ON workspaces(task_id)",
            "CREATE TABLE step_outputs ("
            " id TEXT PRIMARY KEY, step_id TEXT NOT NULL REFERENCES workflow_steps(id),"
            " run_id TEXT REFERENCES runs(id), kind TEXT NOT NULL,"
            " schema TEXT NOT NULL,"
            " author TEXT NOT NULL, status TEXT NOT NULL, version INTEGER,"
            " body_json TEXT, text TEXT, sha256 TEXT NOT NULL,"
            " problems_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL)",
            "CREATE INDEX step_outputs_step ON step_outputs(step_id)",
            "CREATE TABLE candidates ("
            " id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),"
            " step_id TEXT NOT NULL UNIQUE REFERENCES workflow_steps(id),"
            " seq INTEGER NOT NULL, branch TEXT NOT NULL, head_sha TEXT NOT NULL,"
            " tree_sha TEXT NOT NULL, base_sha TEXT NOT NULL, target_ref TEXT NOT NULL,"
            " target_sha TEXT NOT NULL, changed_json TEXT NOT NULL,"
            " files_changed INTEGER NOT NULL, insertions INTEGER, deletions INTEGER,"
            " agent_config_paths_json TEXT NOT NULL DEFAULT '[]', correction_of TEXT,"
            " status TEXT NOT NULL, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX candidate_seq ON candidates(workflow_id, seq)",
            "CREATE TABLE validations ("
            " id TEXT PRIMARY KEY,"
            " candidate_id TEXT NOT NULL REFERENCES candidates(id),"
            " attempt INTEGER NOT NULL, workspace_id TEXT REFERENCES workspaces(id),"
            " status TEXT NOT NULL, config_digest TEXT NOT NULL, evidence_digest TEXT,"
            " started_at TEXT NOT NULL, finished_at TEXT)",
            "CREATE UNIQUE INDEX validation_attempt"
            " ON validations(candidate_id, attempt)",
            "CREATE TABLE validation_receipts ("
            " id TEXT PRIMARY KEY,"
            " validation_id TEXT NOT NULL REFERENCES validations(id),"
            " seq INTEGER NOT NULL, name TEXT NOT NULL, argv_json TEXT NOT NULL,"
            " cwd TEXT NOT NULL, required INTEGER NOT NULL, network INTEGER NOT NULL,"
            " status TEXT NOT NULL, exit_code INTEGER,"
            " timed_out INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER,"
            " output_sha256 TEXT, output_bytes INTEGER, output_tail TEXT,"
            " runner_json TEXT NOT NULL DEFAULT '{}', receipt_sha256 TEXT,"
            " started_at TEXT NOT NULL, finished_at TEXT)",
            "CREATE UNIQUE INDEX receipt_seq"
            " ON validation_receipts(validation_id, seq)",
            "CREATE TABLE verdicts ("
            " id TEXT PRIMARY KEY,"
            " candidate_id TEXT NOT NULL REFERENCES candidates(id),"
            " step_id TEXT NOT NULL REFERENCES workflow_steps(id),"
            " run_id TEXT REFERENCES runs(id),"
            " output_id TEXT NOT NULL REFERENCES step_outputs(id),"
            " runtime TEXT NOT NULL, account TEXT, persona_id TEXT,"
            " verdict TEXT NOT NULL, reviewed_sha TEXT NOT NULL,"
            " base_sha TEXT NOT NULL,"
            " evidence_digest TEXT NOT NULL, status TEXT NOT NULL,"
            " packets_json TEXT NOT NULL, resolved_json TEXT NOT NULL DEFAULT '[]',"
            " notes_json TEXT NOT NULL DEFAULT '[]', summary_plain TEXT NOT NULL,"
            " created_at TEXT NOT NULL)",
            "CREATE INDEX verdicts_candidate ON verdicts(candidate_id)",
            "CREATE TABLE publication_ops ("
            " id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),"
            " candidate_id TEXT NOT NULL REFERENCES candidates(id),"
            " kind TEXT NOT NULL, op_key TEXT NOT NULL UNIQUE, state TEXT NOT NULL,"
            " attempts INTEGER NOT NULL DEFAULT 0, request_json TEXT NOT NULL,"
            " receipt_json TEXT, error TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE TABLE workflow_questions ("
            " id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),"
            " step_id TEXT REFERENCES workflow_steps(id), kind TEXT NOT NULL,"
            " body_json TEXT NOT NULL, status TEXT NOT NULL, answer_json TEXT,"
            " answered_by TEXT, answered_via TEXT, answered_at TEXT,"
            " created_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX one_pending_workflow_question"
            " ON workflow_questions(workflow_id) WHERE status = 'pending'",
            "CREATE TABLE task_sources ("
            " task_id TEXT PRIMARY KEY REFERENCES tasks(id), source TEXT NOT NULL,"
            " external_ref TEXT, brief_json TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX task_source_ref ON task_sources(source, external_ref)"
            " WHERE external_ref IS NOT NULL",
            "ALTER TABLE tasks ADD COLUMN workflow TEXT NOT NULL DEFAULT 'manual'",
            "ALTER TABLE runs ADD COLUMN step_id TEXT",
            "CREATE INDEX runs_task ON runs(task_id, created_at)",
            "CREATE INDEX runs_step ON runs(step_id)",
        ),
    ),
    # end M4 Task 1
    # M4L Task 1: Linear intake (M4L spec §8). Additive only: the issues
    # Switchboard has seen (one row per issue, at most one per task) and the
    # write-back journal (one row per Linear mutation, unique op_key).
    (
        5,
        (
            "CREATE TABLE linear_issues ("
            " issue_id TEXT PRIMARY KEY, identifier TEXT NOT NULL, url TEXT NOT NULL,"
            " title TEXT NOT NULL, team_key TEXT NOT NULL, project_id TEXT,"
            " project_name TEXT, state_type TEXT NOT NULL, state_name TEXT NOT NULL,"
            " assigned_to_me INTEGER NOT NULL, labelled INTEGER NOT NULL,"
            " label_added_by_me INTEGER, repo TEXT, intake TEXT NOT NULL,"
            " reason TEXT, fix TEXT, task_id TEXT REFERENCES tasks(id),"
            " linear_updated_at TEXT NOT NULL, captured_json TEXT,"
            " content_sha256 TEXT, changed_at TEXT,"
            " changes_json TEXT NOT NULL DEFAULT '[]', detached TEXT,"
            " notified_json TEXT NOT NULL DEFAULT '[]',"
            " first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX linear_issue_task ON linear_issues(task_id)"
            " WHERE task_id IS NOT NULL",
            "CREATE INDEX linear_issues_intake ON linear_issues(intake, first_seen_at)",
            "CREATE TABLE linear_ops ("
            " id TEXT PRIMARY KEY,"
            " issue_id TEXT NOT NULL REFERENCES linear_issues(issue_id),"
            " task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,"
            " milestone TEXT NOT NULL, op_key TEXT NOT NULL UNIQUE,"
            " state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,"
            " next_attempt_at TEXT, request_json TEXT NOT NULL, receipt_json TEXT,"
            " error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX linear_ops_due ON linear_ops(state, next_attempt_at)",
            "CREATE INDEX linear_ops_task ON linear_ops(task_id)",
        ),
    ),
    # end M4L Task 1
    # M4b Task 1
    (
        # M4b Task 1: stack reviews (M4b spec §11). Additive only. The version is
        # one more than the last entry on the base branch (6: M4L took 5);
        # never renumber an applied migration. stack_snapshots.notified_at is
        # UNUSED (drift ruling, Task 10): the "review ready" notice is a
        # recorded core_to_user message row, stamped by Telegram.
        6,
        (
            "CREATE TABLE stack_reviews ("
            " id TEXT PRIMARY KEY, repo TEXT NOT NULL, repo_slug TEXT NOT NULL,"
            " prs_json TEXT NOT NULL, personas_json TEXT NOT NULL,"
            " draft_task_id TEXT REFERENCES tasks(id),"
            " created_by TEXT NOT NULL, created_via TEXT NOT NULL,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX stack_reviews_created ON stack_reviews(created_at)",
            "CREATE TABLE stack_snapshots ("
            " id TEXT PRIMARY KEY,"
            " review_id TEXT NOT NULL REFERENCES stack_reviews(id),"
            " seq INTEGER NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),"
            " workflow_id TEXT NOT NULL REFERENCES workflows(id),"
            " digest TEXT NOT NULL, base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,"
            " combined_base_sha TEXT NOT NULL, top_head_sha TEXT NOT NULL,"
            " agent_config_paths_json TEXT NOT NULL DEFAULT '[]',"
            " freshness TEXT NOT NULL DEFAULT 'current',"
            " freshness_json TEXT NOT NULL DEFAULT '[]', checked_at TEXT,"
            " notified_at TEXT, superseded_by TEXT, taken_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX stack_snapshot_seq ON stack_snapshots(review_id, seq)",
            "CREATE UNIQUE INDEX stack_snapshot_task ON stack_snapshots(task_id)",
            "CREATE UNIQUE INDEX stack_snapshot_workflow"
            " ON stack_snapshots(workflow_id)",
            "CREATE TABLE stack_snapshot_prs ("
            " snapshot_id TEXT NOT NULL REFERENCES stack_snapshots(id),"
            " position INTEGER NOT NULL, number INTEGER NOT NULL, url TEXT NOT NULL,"
            " title TEXT NOT NULL, author TEXT NOT NULL, state TEXT NOT NULL,"
            " is_draft INTEGER NOT NULL, is_cross_repo INTEGER NOT NULL,"
            " base_ref TEXT NOT NULL, base_sha TEXT NOT NULL,"
            " head_ref TEXT NOT NULL, head_sha TEXT NOT NULL,"
            " diff_base_sha TEXT NOT NULL, commits_json TEXT NOT NULL,"
            " commits_total INTEGER NOT NULL, files_json TEXT NOT NULL,"
            " files_total INTEGER NOT NULL, insertions INTEGER NOT NULL,"
            " deletions INTEGER NOT NULL,"
            " agent_config_paths_json TEXT NOT NULL DEFAULT '[]',"
            " body_excerpt TEXT NOT NULL DEFAULT '',"
            " PRIMARY KEY (snapshot_id, position))",
            "CREATE UNIQUE INDEX stack_snapshot_pr_number"
            " ON stack_snapshot_prs(snapshot_id, number)",
            "CREATE TABLE stack_findings ("
            " id TEXT PRIMARY KEY,"
            " snapshot_id TEXT NOT NULL REFERENCES stack_snapshots(id),"
            " step_id TEXT NOT NULL REFERENCES workflow_steps(id),"
            " output_id TEXT NOT NULL REFERENCES step_outputs(id),"
            " ref TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, scope TEXT NOT NULL,"
            " pr_number INTEGER, prs_json TEXT NOT NULL DEFAULT '[]',"
            " commit_sha TEXT, reviewed_sha TEXT NOT NULL, severity TEXT,"
            " file TEXT, line_start INTEGER, line_end INTEGER,"
            " summary_plain TEXT NOT NULL, body_json TEXT NOT NULL,"
            " created_at TEXT NOT NULL)",
            "CREATE INDEX stack_findings_snapshot ON stack_findings(snapshot_id)",
        ),
    ),
    # end M4b Task 1
    # M4b final fix C1: where a snapshot's review checklist is read,
    # merge-base(the fetched default branch, the combined base). NULL on
    # snapshots taken before it: their checklist is not read (fail closed).
    (
        7,
        ("ALTER TABLE stack_snapshots ADD COLUMN trusted_base_sha TEXT",),
    ),
    # end M4b final fix C1
    # M4S Task 4: MCP pins and the laptop .git/config guard (M4S spec §11).
    # Additive only. The plan and spec say 7, but M4b's final fix C1 took 7,
    # so M4S is 8 and M5 uses 9. A superseded pin row stays (never deleted);
    # the partial unique index allows one live pin per (repo, runtime, name).
    (
        8,
        (
            "CREATE TABLE mcp_pins ("
            " id TEXT PRIMARY KEY, repo TEXT NOT NULL, runtime TEXT NOT NULL,"
            " name TEXT NOT NULL, definition_sha256 TEXT NOT NULL,"
            " definition_json TEXT NOT NULL, env_sha256 TEXT,"
            " command_path TEXT, command_sha256 TEXT,"
            " file_args_json TEXT NOT NULL DEFAULT '[]',"
            " pinned_by TEXT NOT NULL, pinned_at TEXT NOT NULL, superseded_at TEXT)",
            "CREATE UNIQUE INDEX mcp_pins_live ON mcp_pins(repo, runtime, name)"
            " WHERE superseded_at IS NULL",
            "CREATE TABLE repo_guards ("
            " repo TEXT PRIMARY KEY, git_config_sha256 TEXT NOT NULL,"
            " recorded_at TEXT NOT NULL, recorded_by TEXT NOT NULL)",
        ),
    ),
    # end M4S Task 4
    # M4R Task 1: stall recovery, usage, caps, hooks (M4R spec §11). One
    # more than M4S's; never renumber an applied migration. M5 uses 10.
    # Additive only. A heartbeat row is a snapshot, overwritten in place;
    # stalls, usage, extensions, hook runs and allows are append-only.
    # Value sets (spec §11): run_heartbeats.git_probe ok|failed|skipped;
    # open_tools_json [{"id","name","opened_at"}]; recent_tools_json
    # [{"tool","summary"}] (redacted, bounded); stalls.session_id is the
    # stopped session, stalls.outcome restarted|asked|restart_refused;
    # run_usage.cost_source reported|estimated|none; budget_extensions.kind
    # minutes|tokens|cost_usd; hook_runs.phase after_create|...|event:<name>,
    # hook_runs.outcome ok|failed|timeout|refused|infra.
    (
        9,
        (
            "CREATE TABLE run_heartbeats ("
            " run_id TEXT PRIMARY KEY REFERENCES runs(id),"
            " last_output_at TEXT, last_tool_at TEXT, last_git_change_at TEXT,"
            " git_fingerprint TEXT, git_probe TEXT,"
            " open_tools_json TEXT NOT NULL DEFAULT '[]',"
            " recent_tools_json TEXT NOT NULL DEFAULT '[]',"
            " agent_seconds_since_git REAL NOT NULL DEFAULT 0,"
            " pid INTEGER, cpu_seconds REAL, cpu_changed_at TEXT, probe_error TEXT,"
            " updated_at TEXT NOT NULL)",
            "CREATE TABLE stalls ("
            " id TEXT PRIMARY KEY,"
            " run_id TEXT NOT NULL REFERENCES runs(id),"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " workflow_id TEXT REFERENCES workflows(id),"
            " step_id TEXT REFERENCES workflow_steps(id),"
            " lineage TEXT NOT NULL, seq INTEGER NOT NULL,"
            " cause TEXT NOT NULL, underlying TEXT, detail TEXT NOT NULL,"
            " recommended TEXT NOT NULL, evidence_json TEXT NOT NULL,"
            " session_id TEXT,"
            " outcome TEXT NOT NULL,"
            " restart_step_id TEXT, question_id TEXT,"
            " created_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX stalls_lineage_seq ON stalls(lineage, seq)",
            "CREATE INDEX stalls_task ON stalls(task_id)",
            "CREATE TABLE run_usage ("
            " id TEXT PRIMARY KEY,"
            " run_id TEXT NOT NULL REFERENCES runs(id),"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " runtime TEXT NOT NULL, account TEXT,"
            " segment TEXT NOT NULL, seq INTEGER NOT NULL,"
            " input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,"
            " cache_read_tokens INTEGER NOT NULL,"
            " cache_write_tokens INTEGER NOT NULL,"
            " reasoning_tokens INTEGER NOT NULL,"
            " cost_usd REAL, cost_source TEXT NOT NULL,"
            " raw_json TEXT NOT NULL, recorded_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX run_usage_seq ON run_usage(run_id, segment, seq)",
            "CREATE INDEX run_usage_task ON run_usage(task_id)",
            "CREATE TABLE task_budgets ("
            " task_id TEXT PRIMARY KEY REFERENCES tasks(id),"
            " agent_seconds REAL NOT NULL DEFAULT 0,"
            " tokens INTEGER NOT NULL DEFAULT 0,"
            " cost_usd REAL NOT NULL DEFAULT 0,"
            " cost_complete INTEGER NOT NULL DEFAULT 1,"
            " cap_question_id TEXT,"
            " updated_at TEXT NOT NULL)",
            "CREATE TABLE budget_extensions ("
            " id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " kind TEXT NOT NULL,"
            " amount REAL NOT NULL, question_id TEXT,"
            " by TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE TABLE hook_runs ("
            " id TEXT PRIMARY KEY,"
            " task_id TEXT REFERENCES tasks(id), workflow_id TEXT, step_id TEXT,"
            " run_id TEXT,"
            " hook TEXT NOT NULL, phase TEXT NOT NULL,"
            " fatal INTEGER NOT NULL,"
            " outcome TEXT NOT NULL,"
            " exit_code INTEGER, duration_ms INTEGER, output_tail TEXT,"
            " started_at TEXT NOT NULL, finished_at TEXT)",
            "CREATE INDEX hook_runs_task ON hook_runs(task_id)",
            "CREATE TABLE hook_allows ("
            " id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " fingerprint TEXT NOT NULL, hooks_json TEXT NOT NULL,"
            " question_id TEXT, allowed_by TEXT NOT NULL, created_at TEXT NOT NULL)",
        ),
    ),
    # end M4R Task 1
    # M5 Task 2: LangGraph executor (M5 spec §8). Additive: one column, one
    # table, one index. Version 10: M4b's fix C1 took 7, M4S 8, M4R 9.
    # workflows.executor already exists (migration 4, 'python').
    (
        10,
        (
            "ALTER TABLE workflows ADD COLUMN executor_version TEXT",
            "CREATE TABLE graph_threads ("
            " workflow_id TEXT PRIMARY KEY REFERENCES workflows(id),"
            " thread_id TEXT NOT NULL UNIQUE,"
            " graph TEXT NOT NULL,"
            " generation INTEGER NOT NULL DEFAULT 1,"
            " position_json TEXT NOT NULL DEFAULT '{}',"
            " invocations INTEGER NOT NULL DEFAULT 0,"
            " diverged INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX workflows_executor ON workflows(executor, status)",
        ),
    ),
    # end M5 Task 2
    # yolo mode: scoped permission grants (core/grants.py). Additive: one
    # table, one index; nothing existing changes.
    (
        11,
        (
            "CREATE TABLE permission_grants ("
            " id TEXT PRIMARY KEY, repo TEXT NOT NULL,"
            " roles_json TEXT NOT NULL, kinds_json TEXT NOT NULL,"
            " expires_at TEXT, status TEXT NOT NULL,"
            " reason TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL,"
            " created_at TEXT NOT NULL, decided_at TEXT)",
            "CREATE INDEX permission_grants_status"
            " ON permission_grants(status, created_at)",
        ),
    ),
    # end yolo mode
    # repolish Task 18: notices (spec §13.2, R10). Null = chat.
    (
        12,
        ("ALTER TABLE messages ADD COLUMN kind TEXT",),
    ),
    # end repolish Task 18
    # P1 Task 7: the spare-quota backlog (sb/jobs/backlog.py). Version 13 is
    # reserved for this task; Task 9 takes 14, Task 2 takes 15.
    (
        13,
        (
            "CREATE TABLE backlog ("
            " id TEXT PRIMARY KEY, position INTEGER NOT NULL,"
            " repo TEXT NOT NULL, persona TEXT NOT NULL, prompt TEXT NOT NULL,"
            " created_at TEXT NOT NULL, task_id TEXT, finished_at TEXT)",
        ),
    ),
    # end P1 Task 7
    # P1 Task 9: the digest reads workflows by recency (work report, 001a).
    (
        14,
        ("CREATE INDEX IF NOT EXISTS workflows_updated_at ON workflows(updated_at)",),
    ),
    # end P1 Task 9
    # P1 Task 2: per-task port blocks (core/port_lease.py).
    (
        15,
        (
            "CREATE TABLE port_leases ("
            " task_id TEXT PRIMARY KEY, base INTEGER NOT NULL UNIQUE,"
            " leased_at TEXT NOT NULL)",
        ),
    ),
    # end P1 Task 2
    # P2 Task 2: the PR watcher's tables (sb/prwatch/store.py).
    (
        16,
        (
            "CREATE TABLE pr_watches(id TEXT PRIMARY KEY, url TEXT NOT NULL,"
            " slug TEXT NOT NULL, number INTEGER NOT NULL,"
            " task_id TEXT, origin TEXT NOT NULL"
            " CHECK(origin IN ('delivery','manual')),"
            " state TEXT NOT NULL CHECK(state IN ('watching','parked','stopped')),"
            " stop_reason TEXT,"
            " pr_state TEXT, head_sha TEXT, head_seen_at TEXT, base_ref TEXT,"
            " head_ref TEXT,"
            " checks TEXT NOT NULL DEFAULT 'unknown',"
            " checks_json TEXT NOT NULL DEFAULT '[]',"
            " errors INTEGER NOT NULL DEFAULT 0, last_error TEXT,"
            " next_poll_at TEXT NOT NULL, last_poll_at TEXT,"
            " deadline_at TEXT NOT NULL, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX pr_watches_live ON pr_watches(slug, number)"
            " WHERE state != 'stopped'",
            "CREATE TABLE pr_watch_items(watch_id TEXT NOT NULL,"
            " kind TEXT NOT NULL, gh_id INTEGER NOT NULL,"
            " author TEXT NOT NULL, association TEXT NOT NULL,"
            " body TEXT NOT NULL, created_at TEXT NOT NULL,"
            " path TEXT, line INTEGER, commit_id TEXT, in_reply_to INTEGER,"
            " review_state TEXT,"
            " baseline INTEGER NOT NULL DEFAULT 0,"
            " ignored INTEGER NOT NULL DEFAULT 0,"
            " verdict TEXT CHECK(verdict IN ('fixed','not_fixed','unclear')),"
            " verdict_head TEXT, verdict_note TEXT,"
            " PRIMARY KEY(watch_id, kind, gh_id))",
            "CREATE TABLE pr_watch_judgements(id INTEGER PRIMARY KEY,"
            " watch_id TEXT NOT NULL, head_sha TEXT NOT NULL,"
            " item_keys_json TEXT NOT NULL,"
            " state TEXT NOT NULL"
            " CHECK(state IN ('queued','running','done','failed','discarded')),"
            " error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE TABLE pr_watch_notices(watch_id TEXT NOT NULL,"
            " key TEXT NOT NULL, message_id TEXT, at TEXT NOT NULL,"
            " PRIMARY KEY(watch_id, key))",
        ),
    ),
    # end P2 Task 2
    # P2b Task 1: GitHub issues intake (sb/github_issues).
    (
        17,
        (
            "ALTER TABLE tasks ADD COLUMN github_issue TEXT",
            "CREATE TABLE gh_issues ("
            " node_id TEXT PRIMARY KEY, repo TEXT NOT NULL, slug TEXT NOT NULL,"
            " number INTEGER NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,"
            " state TEXT NOT NULL, state_reason TEXT,"
            " assigned_to_operator INTEGER NOT NULL, labelled INTEGER NOT NULL,"
            " label_added_by_operator INTEGER, label_event_id TEXT,"
            " label_actor TEXT, intake TEXT NOT NULL, reason TEXT, fix TEXT,"
            " task_id TEXT REFERENCES tasks(id),"
            " gh_updated_at TEXT NOT NULL, captured_json TEXT,"
            " content_sha256 TEXT, changed_at TEXT,"
            " changes_json TEXT NOT NULL DEFAULT '[]', detached TEXT,"
            " notified_json TEXT NOT NULL DEFAULT '[]',"
            " first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX gh_issue_task ON gh_issues(task_id)"
            " WHERE task_id IS NOT NULL",
            "CREATE INDEX gh_issues_intake ON gh_issues(intake, first_seen_at)",
            "CREATE INDEX gh_issues_slug ON gh_issues(slug, number)",
            "CREATE TABLE gh_issue_ops ("
            " id TEXT PRIMARY KEY,"
            " node_id TEXT NOT NULL REFERENCES gh_issues(node_id),"
            " task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,"
            " milestone TEXT NOT NULL, op_key TEXT NOT NULL UNIQUE,"
            " state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,"
            " next_attempt_at TEXT, request_json TEXT NOT NULL,"
            " receipt_json TEXT, error TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX gh_issue_ops_due ON gh_issue_ops(state, next_attempt_at)",
        ),
    ),
    # end P2b Task 1
    # P2c Task 1: helper requests (agents request helper agents)
    (
        18,
        (
            "CREATE TABLE helper_requests(id TEXT PRIMARY KEY,"
            " parent_task_id TEXT NOT NULL REFERENCES tasks(id),"
            " parent_run_id TEXT NOT NULL,"
            " kind TEXT NOT NULL CHECK(kind IN"
            " ('review','research','test','implement')),"
            " brief TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN"
            " ('requested','waiting_capacity','running','done',"
            "'failed','timed_out','refused','proposed','dismissed','started')),"
            " reason TEXT, child_task_id TEXT REFERENCES tasks(id),"
            " seen_sha TEXT, result TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX helper_requests_parent"
            " ON helper_requests(parent_task_id, state)",
            "CREATE UNIQUE INDEX helper_requests_child"
            " ON helper_requests(child_task_id) WHERE child_task_id IS NOT NULL",
        ),
    ),
    # end P2c Task 1
    # P5a Task 1: the self-improvement tables (sb/improve/store.py).
    (
        19,
        (
            "CREATE TABLE improve_findings(id TEXT PRIMARY KEY,"
            " source TEXT NOT NULL"
            " CHECK(source IN ('scout','miner','ux','bucket','paste','agent')),"
            " kind TEXT NOT NULL CHECK(kind IN ('script','doc','ui','copy',"
            "'rule','prompt','instructions','idea')),"
            " fingerprint TEXT NOT NULL UNIQUE, title TEXT NOT NULL,"
            " summary TEXT NOT NULL, detail_md TEXT NOT NULL,"
            " evidence_json TEXT NOT NULL DEFAULT '{}', est_usd_saved REAL,"
            " est_minutes_saved REAL,"
            " state TEXT NOT NULL CHECK(state IN ('new','starting','started',"
            "'dismissed','done')),"
            " task_id TEXT REFERENCES tasks(id),"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX improve_findings_state"
            " ON improve_findings(state, created_at)",
            "CREATE TABLE improve_spend(id INTEGER PRIMARY KEY,"
            " source TEXT NOT NULL, model TEXT NOT NULL, usd REAL NOT NULL,"
            " week TEXT NOT NULL, at TEXT NOT NULL)",
            "CREATE INDEX improve_spend_week ON improve_spend(week)",
        ),
    ),
    # end P5a Task 1
    # Pair Task 1: pair mode and the attention gate (spec 2026-10-19).
    (
        20,
        (
            "ALTER TABLE tasks ADD COLUMN acknowledged_at TEXT",
            "CREATE TABLE pair_state(workflow_id TEXT PRIMARY KEY"
            " REFERENCES workflows(id),"
            " phase TEXT NOT NULL DEFAULT 'plan' CHECK(phase IN ('plan','code')),"
            " round INTEGER NOT NULL DEFAULT 0, round_cap INTEGER NOT NULL,"
            " comment_reset_used INTEGER NOT NULL DEFAULT 0,"
            " awaiting TEXT NOT NULL DEFAULT 'author' CHECK(awaiting IN"
            " ('author','reviewer','operator','statements','publish')),"
            " approved_round INTEGER, pushback_round INTEGER,"
            " nudges_json TEXT NOT NULL DEFAULT '{}',"
            " statements_json TEXT NOT NULL DEFAULT '{}',"
            " author_run_id TEXT, reviewer_run_id TEXT, reviewer_task_id TEXT,"
            " review_head_sha TEXT, approved_sha TEXT, approved_at TEXT,"
            " pr_number INTEGER, pr_url TEXT,"
            " done_failures INTEGER NOT NULL DEFAULT 0,"
            " updated_at TEXT NOT NULL)",
            "CREATE TABLE pair_messages(id TEXT PRIMARY KEY,"
            " workflow_id TEXT NOT NULL, seq INTEGER NOT NULL,"
            " phase TEXT NOT NULL, round INTEGER NOT NULL,"
            " sender TEXT NOT NULL CHECK(sender IN"
            " ('author','reviewer','operator','core')),"
            " recipient TEXT NOT NULL CHECK(recipient IN"
            " ('author','reviewer','both','operator','none')),"
            " kind TEXT NOT NULL CHECK(kind IN ('message','verdict','nudge',"
            "'statement','operator','escalation','done','core')),"
            " verdict TEXT CHECK(verdict IS NULL OR verdict IN"
            " ('approve','changes','ready_for_review','agree','escalate')),"
            " text TEXT NOT NULL, delivered_at TEXT, created_at TEXT NOT NULL,"
            " UNIQUE(workflow_id, seq))",
            "CREATE TABLE attention_items(id TEXT PRIMARY KEY,"
            " task_id TEXT, event_kind TEXT NOT NULL,"
            " key TEXT NOT NULL UNIQUE, decision TEXT NOT NULL CHECK(decision IN"
            " ('interrupt','unread','drop')),"
            " blocking INTEGER NOT NULL DEFAULT 0,"
            " seeded INTEGER NOT NULL DEFAULT 0,"
            " silent INTEGER NOT NULL DEFAULT 0,"
            " message_id TEXT, sent_at TEXT, replaced_by TEXT, closed_at TEXT,"
            " created_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX one_open_interrupt_per_task"
            " ON attention_items(task_id) WHERE decision = 'interrupt'"
            " AND closed_at IS NULL AND task_id IS NOT NULL",
            "CREATE INDEX attention_items_message ON attention_items(message_id)",
            # Pair Task 21: what the Feed reads by: a task's items newest
            # first, every item by time, the open Unread items (the badge,
            # `unread_tasks`) and the `task.worktree` events by time (partial
            # indexes: nothing for other rows)
            "CREATE INDEX attention_items_task_created"
            " ON attention_items(task_id, created_at)",
            "CREATE INDEX attention_items_created ON attention_items(created_at)",
            "CREATE INDEX attention_items_unread ON attention_items(task_id)"
            " WHERE decision = 'unread' AND closed_at IS NULL",
            "CREATE INDEX events_task_worktree ON events(at)"
            " WHERE subject_type = 'task' AND kind = 'task.worktree'",
            # end Pair Task 21
            # final review M1: the Decisions read (`web/decisions_api.py`) by
            # time, over its two event kinds only (partial: nothing for the
            # other events, `run.tool` among them)
            "CREATE INDEX events_decisions ON events(at)"
            " WHERE kind IN ('task.created', 'question.escalated')",
            "CREATE TABLE blocker_keys(workflow_id TEXT NOT NULL,"
            " key TEXT NOT NULL, packet_ref TEXT, sentence TEXT,"
            " first_cycle INTEGER, last_cycle INTEGER,"
            " seen INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(workflow_id, key))",
        ),
    ),
    # end Pair Task 1
    # attachments Task 1: files the operator attaches in the dashboard chat
    # (core/attachments.py). A NULL message_id is staged: uploaded, not sent.
    (
        21,
        (
            "CREATE TABLE attachments(id TEXT PRIMARY KEY,"
            " message_id TEXT REFERENCES messages(id),"
            " name TEXT NOT NULL, media_type TEXT NOT NULL,"
            " kind TEXT NOT NULL CHECK(kind IN ('image','pdf','text','binary')),"
            " size INTEGER NOT NULL, sha256 TEXT NOT NULL,"
            " created_at TEXT NOT NULL)",
            "CREATE INDEX attachments_message ON attachments(message_id)",
        ),
    ),
    # end attachments Task 1
    # Connectors Task 3: the operator's Allow/Deny of an orchestrator
    # connector write (core/connector_approvals.py). The call's input is kept
    # as its sha256 only; a pending row left by a restart becomes `expired`.
    (
        22,
        (
            "CREATE TABLE connector_approvals(id TEXT PRIMARY KEY,"
            " tool TEXT NOT NULL, connector TEXT NOT NULL,"
            " input_sha256 TEXT NOT NULL,"
            " status TEXT NOT NULL CHECK (status IN"
            " ('pending', 'allowed', 'denied', 'expired')),"
            " created_at TEXT NOT NULL, answered_at TEXT, answered_by TEXT,"
            " via TEXT)",
            "CREATE INDEX connector_approvals_pending ON connector_approvals(status)"
            " WHERE status = 'pending'",
        ),
    ),
    # end Connectors Task 3
    # mockups Task 2: the design mockups an agent named in a question or a
    # plan (core/mockups.py): Core's snapshot, one row per file and slot. A
    # row with a `problem` was never read (sha256 and kind are NULL).
    (
        23,
        (
            "CREATE TABLE mockups(id TEXT PRIMARY KEY,"
            " owner_kind TEXT NOT NULL"
            " CHECK(owner_kind IN ('question', 'plan_output')),"
            " owner_id TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL,"
            " kind TEXT CHECK(kind IN ('svg', 'png', 'html')),"
            " size INTEGER NOT NULL DEFAULT 0, sha256 TEXT,"
            " slot_q INTEGER, slot_o INTEGER, problem TEXT,"
            " created_at TEXT NOT NULL,"
            " CHECK((problem IS NULL) = (sha256 IS NOT NULL)),"
            " CHECK((problem IS NULL) = (kind IS NOT NULL)))",
            "CREATE INDEX mockups_owner ON mockups(owner_kind, owner_id)",
        ),
    ),
    # end mockups Task 2
    # config changes: a switchboard.yaml change the operator asked for in
    # chat (core/config_changes.py), applied by Core: what changed, the
    # message that asked, both SHA-256s and the backup.
    (
        24,
        (
            "CREATE TABLE config_changes(id TEXT PRIMARY KEY,"
            " changes_json TEXT NOT NULL, reason TEXT NOT NULL,"
            " diff TEXT NOT NULL, changed_json TEXT NOT NULL,"
            " sensitive_json TEXT NOT NULL, base_sha256 TEXT NOT NULL,"
            " new_sha256 TEXT NOT NULL, changed_by TEXT NOT NULL,"
            " message_id TEXT, backup_path TEXT NOT NULL,"
            " created_at TEXT NOT NULL)",
            "CREATE INDEX config_changes_created ON config_changes(created_at)",
        ),
    ),
    # end config changes
    # 031 Task 1: composed tasks (design B, compose/records.py): who started
    # one, its goal and plan, its agents (each a child task), notebook, waits.
    (
        25,
        (
            "ALTER TABLE tasks ADD COLUMN started_by TEXT"
            " CHECK(started_by IN ('operator', 'core'))",
            "CREATE TABLE composed_tasks("
            " task_id TEXT PRIMARY KEY REFERENCES tasks(id),"
            " workflow_id TEXT REFERENCES workflows(id),"
            " goal TEXT NOT NULL, branch TEXT, target_json TEXT,"
            " plan_ref TEXT, plan_commit TEXT, plan_blob TEXT,"
            " plan_question_id TEXT, plan_approved_at TEXT, plan_approved_by TEXT,"
            " turns INTEGER NOT NULL DEFAULT 0,"
            " turn_cap INTEGER NOT NULL DEFAULT 40,"
            " finished_outcome TEXT"
            " CHECK(finished_outcome IN ('pr', 'answered', 'cancelled')),"
            " pr_url TEXT, pr_number INTEGER,"
            " history TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)",
            "CREATE TABLE compose_agents("
            " agent_id TEXT PRIMARY KEY REFERENCES tasks(id),"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " run_id TEXT REFERENCES runs(id), ordinal INTEGER NOT NULL,"
            " capability TEXT NOT NULL"
            " CHECK(capability IN ('read', 'review', 'build', 'research')),"
            " runtime TEXT NOT NULL, account TEXT, branch TEXT, checkout_ref TEXT,"
            " state TEXT NOT NULL CHECK(state IN"
            " ('queued', 'running', 'idle', 'waiting', 'stopped', 'done')),"
            " brief_digest TEXT NOT NULL, created_at TEXT NOT NULL, ended_at TEXT,"
            " UNIQUE(task_id, ordinal))",
            "CREATE UNIQUE INDEX compose_agents_run ON compose_agents(run_id)"
            " WHERE run_id IS NOT NULL",
            "CREATE TABLE notebook_entries(id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL REFERENCES tasks(id), seq INTEGER NOT NULL,"
            " kind TEXT NOT NULL"
            " CHECK(kind IN ('decision', 'core', 'open_point', 'summary')),"
            " author TEXT NOT NULL CHECK(author IN ('core', 'orchestrator')),"
            " agent_id TEXT, text TEXT NOT NULL,"
            " folded INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL, UNIQUE(task_id, seq))",
            "CREATE TABLE compose_waits(id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " until TEXT NOT NULL, deadline TEXT NOT NULL,"
            " armed_by TEXT NOT NULL CHECK(armed_by IN ('orchestrator', 'core')),"
            " fired_at TEXT,"
            " fired_why TEXT CHECK(fired_why IN ('met', 'timeout', 'cancelled')))",
            "CREATE UNIQUE INDEX one_armed_wait_per_task ON compose_waits(task_id)"
            " WHERE fired_at IS NULL",
        ),
    ),
    # end 031 Task 1
    # asks Task 1: `asks` (sb/improve/asks.py) joins improve_findings.source.
    # A CHECK list cannot be altered in SQLite: the table is rebuilt with the
    # same columns and its rows copied. No table references it.
    (
        26,
        (
            "CREATE TABLE improve_findings_new(id TEXT PRIMARY KEY,"
            " source TEXT NOT NULL"
            " CHECK(source IN ('scout','miner','ux','bucket','paste','agent',"
            "'asks')),"
            " kind TEXT NOT NULL CHECK(kind IN ('script','doc','ui','copy',"
            "'rule','prompt','instructions','idea')),"
            " fingerprint TEXT NOT NULL UNIQUE, title TEXT NOT NULL,"
            " summary TEXT NOT NULL, detail_md TEXT NOT NULL,"
            " evidence_json TEXT NOT NULL DEFAULT '{}', est_usd_saved REAL,"
            " est_minutes_saved REAL,"
            " state TEXT NOT NULL CHECK(state IN ('new','starting','started',"
            "'dismissed','done')),"
            " task_id TEXT REFERENCES tasks(id),"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "INSERT INTO improve_findings_new (id, source, kind, fingerprint,"
            " title, summary, detail_md, evidence_json, est_usd_saved,"
            " est_minutes_saved, state, task_id, created_at, updated_at)"
            " SELECT id, source, kind, fingerprint, title, summary, detail_md,"
            " evidence_json, est_usd_saved, est_minutes_saved, state, task_id,"
            " created_at, updated_at FROM improve_findings",
            "DROP TABLE improve_findings",
            "ALTER TABLE improve_findings_new RENAME TO improve_findings",
            "CREATE INDEX improve_findings_state"
            " ON improve_findings(state, created_at)",
        ),
    ),
    # end asks Task 1
    # 031 Task 14: retires the dormant Pair tables, B-R21; they never held rows
    # (Core refused pair tasks). No index was made on them.
    (
        27,
        (
            "DROP TABLE IF EXISTS pair_messages",
            "DROP TABLE IF EXISTS pair_state",
        ),
    ),
    # end 031 Task 14
    # workspace Task 1: the per-run transcript (core/transcript.py), the
    # dashboard's full record of a session, kept out of `events`.
    (
        28,
        (
            "CREATE TABLE run_transcript("
            " run_id TEXT NOT NULL REFERENCES runs(id), seq INTEGER NOT NULL,"
            " at TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN"
            " ('user', 'assistant', 'tool_use', 'tool_result', 'system')),"
            " source TEXT, tool TEXT, tool_id TEXT, is_error INTEGER,"
            " body TEXT NOT NULL, body_bytes INTEGER NOT NULL,"
            " PRIMARY KEY(run_id, seq))",
            "CREATE INDEX run_transcript_tool ON run_transcript(run_id, tool_id)"
            " WHERE tool_id IS NOT NULL",
        ),
    ),
    # end workspace Task 1
    # stacked PRs Task 1: a composed task's PRs in stack order (compose/records
    # .pr_stack); no backfill: a task without rows reads its composed_tasks PR.
    (
        29,
        (
            "CREATE TABLE compose_prs("
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " position INTEGER NOT NULL CHECK(position >= 1),"
            " head TEXT NOT NULL, base TEXT NOT NULL,"
            " number INTEGER, url TEXT NOT NULL,"
            " head_sha TEXT NOT NULL, draft INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL, retargeted_at TEXT,"
            " PRIMARY KEY(task_id, position), UNIQUE(task_id, head))",
        ),
    ),
    # end stacked PRs Task 1
    # 047 Task 1: the jam tables (spec 2026-11-03-jam-design §3, plan D2)
    (
        30,
        (
            "CREATE TABLE jams("
            " jam_id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),"
            " repo TEXT NOT NULL, title TEXT NOT NULL, base_sha TEXT NOT NULL,"
            " created_at TEXT NOT NULL, last_active_at TEXT NOT NULL,"
            " archived_at TEXT)",
            "CREATE TABLE jam_messages("
            " id TEXT PRIMARY KEY, jam_id TEXT NOT NULL REFERENCES jams(jam_id),"
            " kind TEXT NOT NULL"
            " CHECK(kind IN ('operator', 'distil', 'revise', 'retry')),"
            " text TEXT NOT NULL, created_at TEXT NOT NULL, run_id TEXT)",
            "CREATE INDEX jam_messages_jam ON jam_messages(jam_id, run_id)",
            "CREATE TABLE jam_outputs("
            " output_id TEXT NOT NULL, jam_id TEXT NOT NULL REFERENCES jams(jam_id),"
            " kind TEXT NOT NULL CHECK(kind IN ('spec', 'note', 'roadmap')),"
            " version INTEGER NOT NULL CHECK(version >= 1),"
            " title TEXT NOT NULL, slug TEXT NOT NULL, markdown TEXT NOT NULL,"
            " status TEXT NOT NULL DEFAULT 'draft'"
            " CHECK(status IN ('draft', 'published', 'sent')),"
            " unformatted INTEGER NOT NULL DEFAULT 0,"
            " pr_url TEXT, branch TEXT, path TEXT, created_at TEXT NOT NULL,"
            " PRIMARY KEY(output_id, version))",
            "CREATE INDEX jam_outputs_jam ON jam_outputs(jam_id)",
            "CREATE TABLE jam_distils("
            " id TEXT PRIMARY KEY, jam_id TEXT NOT NULL REFERENCES jams(jam_id),"
            " kind TEXT NOT NULL CHECK(kind IN ('spec', 'note', 'roadmap')),"
            " output_id TEXT, message_id TEXT,"
            " state TEXT NOT NULL CHECK(state IN ('requested', 'done', 'failed')),"
            " attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX one_open_distil_per_jam"
            " ON jam_distils(jam_id) WHERE state = 'requested'",
        ),
    ),
    # end 047 Task 1
    # 051 Task 1: chat sessions (spec 2026-11-03-051 §3). The existing chat
    # becomes `cs_legacy` ("Before sessions"), which keeps the brain's stored
    # session and is current (D4); an empty database gets it too (§9).
    (
        31,
        (
            "CREATE TABLE chat_sessions("
            " id TEXT PRIMARY KEY, title TEXT NOT NULL,"
            " title_set INTEGER NOT NULL DEFAULT 0,"
            " runtime_session_id TEXT, account TEXT,"
            " started_at TEXT NOT NULL, last_at TEXT NOT NULL,"
            " archived_at TEXT)",
            "ALTER TABLE messages ADD COLUMN chat_session_id TEXT",
            # SQLite cannot name rowid in an index; every index carries it
            "CREATE INDEX messages_chat_session ON messages(chat_session_id)",
            "INSERT INTO chat_sessions (id, title, title_set, runtime_session_id,"
            " account, started_at, last_at) SELECT 'cs_legacy', 'Before sessions', 1,"
            " (SELECT value FROM kv WHERE key = 'orchestrator.session_id'),"
            " (SELECT value FROM kv WHERE key = 'orchestrator.session_account'),"
            " COALESCE(MIN(created_at), strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')),"
            " COALESCE(MAX(created_at), strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))"
            " FROM messages WHERE direction IN ('user_to_orch', 'orch_to_user')",
            "UPDATE messages SET chat_session_id = 'cs_legacy'"
            " WHERE direction IN ('user_to_orch', 'orch_to_user')",
            "INSERT INTO kv (key, value, updated_at) VALUES ('chat.current_session',"
            " 'cs_legacy', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ),
    ),
    # end 051 Task 1
    # 048 Task 1: the agent registry (spec 2026-11-03-048-050 §3.2). Every
    # model session that is not a run: orchestrator turns, the PR judge, the
    # labeller, asks. 31 is 051's (chat sessions).
    (
        32,
        (
            "CREATE TABLE agent_sessions(id TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL, label TEXT NOT NULL, parent_id TEXT,"
            " task_id TEXT, repo TEXT, account TEXT, model TEXT,"
            " status TEXT NOT NULL CHECK(status IN ('running', 'done', 'failed')),"
            " short INTEGER NOT NULL DEFAULT 0, cost_usd REAL, error TEXT,"
            " started_at TEXT NOT NULL, ended_at TEXT,"
            " last_line TEXT NOT NULL DEFAULT '')",
            "CREATE INDEX agent_sessions_started ON agent_sessions(started_at)",
            "CREATE INDEX agent_sessions_parent ON agent_sessions(parent_id)"
            " WHERE parent_id IS NOT NULL",
            "CREATE TABLE agent_transcript("
            " agent_id TEXT NOT NULL REFERENCES agent_sessions(id),"
            " seq INTEGER NOT NULL, at TEXT NOT NULL, kind TEXT NOT NULL"
            " CHECK(kind IN ('user','assistant','tool_use','tool_result','system')),"
            " source TEXT, tool TEXT, tool_id TEXT, is_error INTEGER,"
            " body TEXT NOT NULL, body_bytes INTEGER NOT NULL,"
            " PRIMARY KEY(agent_id, seq))",
        ),
    ),
    # end 048 Task 1
    # 049 Task 1: MCP servers installed from chat (spec 2026-11-03-049 §4).
    # The plan said 30; 30 to 32 went to 047, 051 and 048, so 33. Secret
    # values are never stored here (a 0600 file per install); at most one
    # open row per (scope, name).
    (
        33,
        (
            "CREATE TABLE mcp_installs (id TEXT PRIMARY KEY,"
            " scope TEXT NOT NULL, name TEXT NOT NULL,"
            " action TEXT NOT NULL CHECK(action IN ('install', 'remove')),"
            " definition_json TEXT NOT NULL, package_json TEXT,"
            " state TEXT NOT NULL CHECK(state IN ('needs_secrets', 'installing',"
            " 'probing', 'ready', 'failed', 'active', 'denied', 'discarded',"
            " 'superseded', 'removed')),"
            " tools_json TEXT, probe_error TEXT, hashes_json TEXT, pin_id TEXT,"
            " previous_id TEXT, message_id TEXT NOT NULL,"
            " created_at TEXT NOT NULL, answered_at TEXT, answered_by TEXT)",
            "CREATE UNIQUE INDEX mcp_installs_open ON mcp_installs(scope, name)"
            " WHERE state IN ('needs_secrets', 'installing', 'probing', 'ready',"
            " 'failed')",
            "CREATE INDEX mcp_installs_scope ON mcp_installs(scope, state)",
        ),
    ),
    # end 049 Task 1
    # 028 Task 2: failures classified against the base commit (spec
    # 2026-11-03-028 §7). 33 is 049's (open PRs #156-#160).
    (
        34,
        (
            "CREATE TABLE base_checks(repo TEXT NOT NULL, base_sha TEXT NOT NULL,"
            " cmd_digest TEXT NOT NULL, name TEXT NOT NULL,"
            " status TEXT NOT NULL CHECK(status IN ('ran','broken')),"
            " exit_code INTEGER, timed_out INTEGER NOT NULL DEFAULT 0,"
            " env_cause TEXT, failing_ids_json TEXT, output_sha256 TEXT,"
            " duration_ms INTEGER, at TEXT NOT NULL,"
            " PRIMARY KEY(repo, base_sha, cmd_digest))",
            "CREATE TABLE check_classes("
            " helper_id TEXT NOT NULL REFERENCES helper_requests(id),"
            " seq INTEGER NOT NULL, name TEXT NOT NULL, head_sha TEXT NOT NULL,"
            " base_sha TEXT, class TEXT NOT NULL CHECK(class IN"
            " ('regression','inherited','flaky','broken','unclassified')),"
            " head_exit INTEGER, head_timed_out INTEGER NOT NULL DEFAULT 0,"
            " base_exit INTEGER, confirm_exit INTEGER,"
            " new_ids_json TEXT, shared_ids_json TEXT, created_at TEXT NOT NULL,"
            " PRIMARY KEY(helper_id, seq))",
        ),
    ),
    # end 028 Task 2
    # 034 Task 1: the gate checklist (spec 2026-11-03-034 Data): the eight
    # live checks, seeded, and their append-only results. 054 adds rows
    # with a later migration.
    (
        35,
        (
            "CREATE TABLE gate_checks(id TEXT PRIMARY KEY,"
            " position INTEGER NOT NULL UNIQUE, title TEXT NOT NULL,"
            " how TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE TABLE gate_results(id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " check_id TEXT NOT NULL REFERENCES gate_checks(id),"
            " result TEXT NOT NULL CHECK(result IN ('pass','fail')),"
            " note TEXT NOT NULL DEFAULT '', evidence_url TEXT,"
            " by TEXT NOT NULL CHECK(by IN ('operator','orchestrator')),"
            " via TEXT NOT NULL CHECK(via IN ('web','telegram','chat')),"
            " message_id TEXT, recorded_at TEXT NOT NULL)",
            "CREATE INDEX gate_results_check ON gate_results(check_id, id)",
            *(
                "INSERT INTO gate_checks(id, position, title, how, source,"
                f" created_at) VALUES ({_sql(i)}, {n}, {_sql(t)}, {_sql(h)},"
                f" {_sql(src)}, '2026-11-03T00:00:00+00:00')"
                for n, (i, t, h, src) in enumerate(_GATE_CHECKS, 1)
            ),
        ),
    ),
    # end 034 Task 1
    # 052 Task 2: the crew session each run joined (spec 2026-11-03-052), and
    # the reason-coded stop Core sent when the run ended (NULL until sent).
    (
        36,
        (
            "CREATE TABLE crew_sessions(run_id TEXT PRIMARY KEY REFERENCES runs(id),"
            " session_id TEXT NOT NULL, role TEXT NOT NULL, account TEXT NOT NULL,"
            " joined_at TEXT NOT NULL, stop_code TEXT, stop_note TEXT,"
            " stopped_at TEXT)",
            "CREATE INDEX crew_sessions_live ON crew_sessions(stopped_at)",
        ),
    ),
    # end 052 Task 2
    # 054 Task 4: crew's rule-proposal PRs Switchboard judged (spec
    # 2026-11-03-054 §3): one row per PR head; `commented` is the last state
    # a PR comment was posted for.
    (
        37,
        (
            "CREATE TABLE protocol_reviews(id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " repo TEXT NOT NULL, number INTEGER NOT NULL, head_sha TEXT NOT NULL,"
            " url TEXT NOT NULL, state TEXT NOT NULL"
            " CHECK(state IN ('labelled','pending','done','no_rule','error')),"
            " result_json TEXT NOT NULL DEFAULT '{}', commented TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
            " UNIQUE(repo, number, head_sha))",
        ),
    ),
    # end 054 Task 4
    # 056 Task 1: the usage of agent sessions (spec 2026-11-03-056 D1): one
    # row per model call or turn, from the SDK's own result; the session's
    # kind, label, task and account copied in so spend outlives a prune.
    (
        38,
        (
            "CREATE TABLE agent_usage(id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " agent_id TEXT NOT NULL, kind TEXT NOT NULL, label TEXT NOT NULL,"
            " task_id TEXT, repo TEXT, account TEXT, model TEXT,"
            " input_tokens INTEGER, output_tokens INTEGER,"
            " cache_read_tokens INTEGER, cache_write_tokens INTEGER,"
            " cost_usd REAL, source TEXT NOT NULL, at TEXT NOT NULL)",
            "CREATE INDEX agent_usage_at ON agent_usage(at)",
            "CREATE INDEX agent_usage_agent ON agent_usage(agent_id)",
        ),
    ),
    # end 056 Task 1
    # 055 Task 1: the review conversation on GitHub (spec 2026-11-03-055 D3):
    # one row per posted verdict (unique per PR and reviewed SHA), one per
    # finding (numbered per PR), and the PR items already read.
    (
        39,
        (
            "CREATE TABLE gh_review_rounds(id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL, slug TEXT NOT NULL, number INTEGER NOT NULL,"
            " round INTEGER NOT NULL, reviewed_sha TEXT NOT NULL,"
            " verdict TEXT NOT NULL CHECK (verdict IN ('approve', 'changes')),"
            " review_id INTEGER, reviewer_agent TEXT, state TEXT NOT NULL CHECK"
            " (state IN ('builder', 'recheck', 'approved', 'capped', 'done')),"
            " recheck_head TEXT, posted_at TEXT NOT NULL,"
            " UNIQUE(slug, number, reviewed_sha))",
            "CREATE INDEX gh_review_rounds_task ON gh_review_rounds(task_id)",
            "CREATE TABLE gh_review_findings(slug TEXT NOT NULL,"
            " number INTEGER NOT NULL, n INTEGER NOT NULL CHECK (n >= 1),"
            " task_id TEXT NOT NULL, source TEXT NOT NULL CHECK"
            " (source IN ('reviewer', 'operator')), severity TEXT NOT NULL,"
            " path TEXT, line INTEGER, text TEXT NOT NULL, comment_id INTEGER,"
            " state TEXT NOT NULL DEFAULT 'open' CHECK"
            " (state IN ('open', 'answered', 'accepted')),"
            " answer_kind TEXT, answer_sha TEXT, answer_text TEXT,"
            " round INTEGER NOT NULL, PRIMARY KEY(slug, number, n))",
            "CREATE TABLE gh_review_seen(slug TEXT NOT NULL,"
            " number INTEGER NOT NULL, item TEXT NOT NULL,"
            " PRIMARY KEY(slug, number, item))",
        ),
    ),
    # end 055 Task 1
    # 057 Task 1: a wait's own wake rules (spec 2026-11-04-057 D2): `wake`
    # always wakes when met, `cont` lets Core continue a healthy turn.
    (
        40,
        (
            "ALTER TABLE compose_waits ADD COLUMN wake INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE compose_waits ADD COLUMN cont INTEGER NOT NULL DEFAULT 0",
        ),
    ),
    # end 057 Task 1
    # 042 Task 2: whether a run had the code graph (NULL: not offered; 0:
    # offered, not loaded; 1: loaded), so Spend can compare tokens per build
    (41, ("ALTER TABLE runs ADD COLUMN code_graph INTEGER",)),
    # end 042 Task 2
    # review-outcome learning Task 1 (spec 2026-11-04-review-outcome-learning
    # D1-D6): one row per finding of an ended review conversation (its
    # outcome, who reviewed it), one per conversation (rounds, review tokens).
    (
        42,
        (
            "CREATE TABLE review_outcomes(slug TEXT NOT NULL,"
            " number INTEGER NOT NULL, n INTEGER NOT NULL, task_id TEXT NOT NULL,"
            " outcome TEXT NOT NULL CHECK"
            " (outcome IN ('fixed', 'withdrawn', 'stood', 'late')),"
            " resolution TEXT NOT NULL CHECK"
            " (resolution IN ('fixed', 'withdrawn', 'stood')),"
            " late INTEGER NOT NULL, late_basis TEXT NOT NULL,"
            " severity TEXT NOT NULL, file_kind TEXT NOT NULL,"
            " source TEXT NOT NULL, path TEXT, text TEXT NOT NULL,"
            " round INTEGER NOT NULL, reviewer_agent TEXT,"
            " reviewer_runtime TEXT NOT NULL, reviewer_account TEXT,"
            " fallback INTEGER NOT NULL DEFAULT 0, ended TEXT NOT NULL,"
            " pr_url TEXT NOT NULL, recorded_at TEXT NOT NULL,"
            " PRIMARY KEY(slug, number, n))",
            "CREATE INDEX review_outcomes_at ON review_outcomes(recorded_at)",
            "CREATE TABLE review_conversations(slug TEXT NOT NULL,"
            " number INTEGER NOT NULL, task_id TEXT NOT NULL,"
            " rounds INTEGER NOT NULL, ended TEXT NOT NULL,"
            " reviewer_runtime TEXT NOT NULL, review_tokens INTEGER NOT NULL,"
            " merged INTEGER NOT NULL DEFAULT 0, pr_url TEXT NOT NULL,"
            " recorded_at TEXT NOT NULL, PRIMARY KEY(slug, number))",
        ),
    ),
    # end review-outcome learning Task 1
    # 013 Task 1: a composed plan's tasks (compose/plan_graph.py)
    (
        43,
        (
            "CREATE TABLE plan_tasks (task_id TEXT NOT NULL REFERENCES tasks(id),"
            " key TEXT NOT NULL, ordinal INTEGER NOT NULL, title TEXT NOT NULL,"
            " brief TEXT NOT NULL, depends_on TEXT NOT NULL, base_key TEXT,"
            " state TEXT NOT NULL, agent_id TEXT, base_sha TEXT, landed_sha TEXT,"
            " branch TEXT, head_sha TEXT, pr_number INTEGER, pr_url TEXT, why TEXT,"
            " started_at TEXT, built_at TEXT, approved_at TEXT, merged_at TEXT,"
            " plan_commit TEXT NOT NULL, PRIMARY KEY(task_id, key))",
            "CREATE INDEX plan_tasks_agent ON plan_tasks(agent_id)",
            "CREATE INDEX plan_tasks_pr ON plan_tasks(pr_url)",
        ),
    ),
    # end 013 Task 1
    # 032 Task 1: the Research Scout's study queue (sb/improve/study_store.py):
    # one row per study of a project or page; a url is queued once while it
    # waits or is studied.
    (
        44,
        (
            "CREATE TABLE improve_studies(id TEXT PRIMARY KEY,"
            " url TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('repo','web')),"
            " source TEXT NOT NULL"
            " CHECK(source IN ('chat','discovery','followup')),"
            " state TEXT NOT NULL"
            " CHECK(state IN ('queued','studying','studied','failed')),"
            " task_id TEXT REFERENCES tasks(id), sha TEXT, report TEXT,"
            " prev_report TEXT, reason TEXT, created_at TEXT NOT NULL,"
            " updated_at TEXT NOT NULL, started_at TEXT, studied_at TEXT)",
            "CREATE UNIQUE INDEX improve_studies_open ON improve_studies(url)"
            " WHERE state IN ('queued','studying')",
            "CREATE INDEX improve_studies_state ON improve_studies(state, created_at)",
            "CREATE INDEX improve_studies_task ON improve_studies(task_id)",
        ),
    ),
    # end 032 Task 1
    # 073 Human QA: one row per ask of a composed task's tester (one open
    # `asked` row per task); compose/qa.py
    (
        45,
        (
            "CREATE TABLE compose_qa (id TEXT PRIMARY KEY,"
            " task_id TEXT NOT NULL REFERENCES tasks(id), slug TEXT NOT NULL,"
            " number INTEGER NOT NULL, pr_url TEXT NOT NULL, heads TEXT NOT NULL,"
            " testers TEXT NOT NULL, comment_id INTEGER NOT NULL,"
            " state TEXT NOT NULL CHECK"
            " (state IN ('asked', 'passed', 'failed', 'withdrawn')),"
            " answered_by TEXT, notes TEXT, answer_comment_id INTEGER,"
            " asked_at TEXT NOT NULL, answered_at TEXT)",
            "CREATE UNIQUE INDEX compose_qa_open ON compose_qa(task_id)"
            " WHERE state = 'asked'",
            "CREATE INDEX compose_qa_pr ON compose_qa(slug, number)",
        ),
    ),
    # end 073
    # 071: the merge lane (prwatch/merge_lane.py): one row per operator Merge
    # press; at most one live press per watch.
    (
        46,
        (
            "CREATE TABLE merge_requests(id TEXT PRIMARY KEY,"
            " watch_id TEXT NOT NULL REFERENCES pr_watches(id),"
            " task_id TEXT NOT NULL REFERENCES tasks(id),"
            " slug TEXT NOT NULL, number INTEGER NOT NULL,"
            " decided_head TEXT NOT NULL, head TEXT NOT NULL,"
            " state TEXT NOT NULL CHECK (state IN ('waiting', 'updating',"
            " 'attempted', 'queued', 'merged', 'stopped')),"
            " reason TEXT, detail TEXT, method TEXT,"
            " attempts INTEGER NOT NULL DEFAULT 0,"
            " refusals INTEGER NOT NULL DEFAULT 0,"
            " updated_from TEXT, lease_until TEXT, merge_sha TEXT,"
            " requested_at TEXT NOT NULL, requested_by TEXT NOT NULL,"
            " via TEXT NOT NULL, updated_at TEXT NOT NULL, ended_at TEXT)",
            "CREATE UNIQUE INDEX merge_requests_live ON merge_requests(watch_id)"
            " WHERE state IN ('waiting', 'updating', 'attempted', 'queued')",
            "CREATE INDEX merge_requests_state ON merge_requests(state)",
        ),
    ),
    # end 071
    # 033 Task 1: `prefs` (sb/improve/prefs.py, rung 3) joins
    # improve_findings.source, rebuilt as migration 26 did; the operator's
    # preferences memory (sb/improve/prefs_store.py), one row per line with
    # its provenance and source events; `key` marks Core's own lines.
    (
        47,
        (
            "CREATE TABLE improve_findings_new(id TEXT PRIMARY KEY,"
            " source TEXT NOT NULL"
            " CHECK(source IN ('scout','miner','ux','bucket','paste','agent',"
            "'asks','prefs')),"
            " kind TEXT NOT NULL CHECK(kind IN ('script','doc','ui','copy',"
            "'rule','prompt','instructions','idea')),"
            " fingerprint TEXT NOT NULL UNIQUE, title TEXT NOT NULL,"
            " summary TEXT NOT NULL, detail_md TEXT NOT NULL,"
            " evidence_json TEXT NOT NULL DEFAULT '{}', est_usd_saved REAL,"
            " est_minutes_saved REAL,"
            " state TEXT NOT NULL CHECK(state IN ('new','starting','started',"
            "'dismissed','done')),"
            " task_id TEXT REFERENCES tasks(id),"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "INSERT INTO improve_findings_new (id, source, kind, fingerprint,"
            " title, summary, detail_md, evidence_json, est_usd_saved,"
            " est_minutes_saved, state, task_id, created_at, updated_at)"
            " SELECT id, source, kind, fingerprint, title, summary, detail_md,"
            " evidence_json, est_usd_saved, est_minutes_saved, state, task_id,"
            " created_at, updated_at FROM improve_findings",
            "DROP TABLE improve_findings",
            "ALTER TABLE improve_findings_new RENAME TO improve_findings",
            "CREATE INDEX improve_findings_state"
            " ON improve_findings(state, created_at)",
            "CREATE TABLE operator_prefs(id TEXT PRIMARY KEY,"
            " section TEXT NOT NULL"
            " CHECK(section IN ('rules','facts','patterns','inbox')),"
            " text TEXT NOT NULL,"
            " provenance TEXT NOT NULL"
            " CHECK(provenance IN ('operator','core','untrusted')),"
            " sources_json TEXT NOT NULL DEFAULT '[]', key TEXT UNIQUE,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
        ),
    ),
    # end 033 Task 1
    # 075d: `jobs`, the slow calls the web API runs in the background
    # (core/job_store.py): one row per call, kind + subject name what it is.
    (
        48,
        (
            "CREATE TABLE jobs(id TEXT PRIMARY KEY, kind TEXT NOT NULL,"
            " subject TEXT NOT NULL,"
            " status TEXT NOT NULL"
            " CHECK(status IN ('queued','running','done','failed')),"
            " result_json TEXT, error TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX jobs_open ON jobs(kind, subject, status)",
        ),
    ),
    # end 075d
    # 077 Task 1: the PR reviewer's requests, runs and outbox
    # (switchboard/pr_review/store.py), ported from Harness migrations 0149, 0187
    # (notify) and 0188 (scope); additive.
    (
        49,
        (
            "CREATE TABLE pr_review_requests ("
            " request_id TEXT PRIMARY KEY,"
            " source TEXT NOT NULL CHECK (source IN ('slack', 'cli')),"
            " slack_channel TEXT, slack_ts TEXT, thread_ts TEXT,"
            " requester TEXT NOT NULL, requester_name TEXT,"
            " repo TEXT NOT NULL,"
            " pr_number INTEGER NOT NULL CHECK (pr_number > 0),"
            " profile_id TEXT,"
            " context_json TEXT NOT NULL DEFAULT '[]',"
            " state TEXT NOT NULL CHECK (state IN ('received', 'reviewing',"
            " 'posted', 'dry_run', 'duplicate', 'blocked', 'failed',"
            " 'refused')),"
            " attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),"
            " force INTEGER NOT NULL DEFAULT 0 CHECK (force IN (0, 1)),"
            " lease_owner TEXT, lease_expires_at TEXT, detail TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
            " notify TEXT NOT NULL DEFAULT 'thread'"
            " CHECK (notify IN ('thread', 'emoji', 'silent')),"
            " scope TEXT NOT NULL DEFAULT 'auto'"
            " CHECK (scope IN ('auto', 'full')),"
            " dry_run INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),"
            " CHECK (source = 'cli' OR"
            " (slack_channel IS NOT NULL AND slack_ts IS NOT NULL)))",
            "CREATE UNIQUE INDEX pr_review_requests_slack_message"
            " ON pr_review_requests(slack_channel, slack_ts, repo, pr_number)"
            " WHERE source = 'slack'",
            "CREATE INDEX pr_review_requests_state"
            " ON pr_review_requests(state, created_at)",
            "CREATE TABLE pr_review_runs ("
            " run_id TEXT PRIMARY KEY,"
            " request_id TEXT NOT NULL REFERENCES pr_review_requests(request_id),"
            " repo TEXT NOT NULL, pr_number INTEGER NOT NULL,"
            " head_sha TEXT NOT NULL, merge_base TEXT,"
            " release_id TEXT NOT NULL, profile_id TEXT NOT NULL,"
            " profile_hash TEXT NOT NULL, prompts_hash TEXT NOT NULL,"
            " code_hash TEXT NOT NULL,"
            " outcome TEXT NOT NULL CHECK (outcome IN ('posted', 'dry_run',"
            " 'duplicate', 'blocked', 'failed')),"
            " final_status TEXT,"
            " status_reasons_json TEXT NOT NULL DEFAULT '[]',"
            " findings_json TEXT NOT NULL DEFAULT '[]',"
            " coverage_json TEXT NOT NULL DEFAULT '{}',"
            " calls_json TEXT NOT NULL DEFAULT '[]',"
            " body_markdown TEXT, github_review_id INTEGER,"
            " github_review_url TEXT, error TEXT,"
            " started_at TEXT NOT NULL, finished_at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX pr_review_runs_posted_once"
            " ON pr_review_runs(repo, pr_number, head_sha, release_id)"
            " WHERE outcome = 'posted'",
            "CREATE INDEX pr_review_runs_request ON pr_review_runs(request_id)",
            "CREATE TABLE pr_review_effects ("
            " effect_id TEXT PRIMARY KEY,"
            " request_id TEXT NOT NULL REFERENCES pr_review_requests(request_id),"
            " run_id TEXT REFERENCES pr_review_runs(run_id),"
            " operation TEXT NOT NULL CHECK (operation IN ('github_review',"
            " 'slack_reply', 'slack_reaction_add', 'slack_reaction_remove')),"
            " state TEXT NOT NULL CHECK (state IN ('pending', 'completed',"
            " 'failed')),"
            " attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),"
            " request_json TEXT NOT NULL, response_json TEXT, error TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
            "CREATE INDEX pr_review_effects_pending"
            " ON pr_review_effects(state, created_at)",
        ),
    ),
    # end 077 Task 1
    # 081: the CI watcher (prwatch/ci_watch.py): one row per check of a
    # watched PR at a head, with its saved failure log; one row per CircleCI
    # approval decision (at most one approved per watch, head and hold); the
    # watch's CI state (its own table: pr_watches rows stay as they were).
    (
        50,
        (
            "CREATE TABLE ci_checks(watch_id TEXT NOT NULL REFERENCES pr_watches(id),"
            " head_sha TEXT NOT NULL, name TEXT NOT NULL, base TEXT NOT NULL,"
            " bucket TEXT NOT NULL, state TEXT, kind TEXT NOT NULL,"
            " link TEXT, ignored INTEGER NOT NULL DEFAULT 0,"
            " hold INTEGER NOT NULL DEFAULT 0, approved INTEGER NOT NULL DEFAULT 0,"
            " started_at TEXT, completed_at TEXT,"
            " flips INTEGER NOT NULL DEFAULT 0, gone INTEGER NOT NULL DEFAULT 0,"
            " log_path TEXT, log_bytes INTEGER, log_step TEXT, log_note TEXT,"
            " log_tests TEXT, log_key TEXT, log_tries INTEGER NOT NULL DEFAULT 0,"
            " first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
            " PRIMARY KEY(watch_id, head_sha, name))",
            "CREATE TABLE ci_approvals(id TEXT PRIMARY KEY,"
            " watch_id TEXT NOT NULL REFERENCES pr_watches(id),"
            " head_sha TEXT NOT NULL, name TEXT NOT NULL, workflow_id TEXT,"
            " ok INTEGER NOT NULL CHECK (ok IN (0, 1)), status TEXT NOT NULL,"
            " error TEXT, at TEXT NOT NULL)",
            "CREATE UNIQUE INDEX ci_approvals_once"
            " ON ci_approvals(watch_id, head_sha, workflow_id, name) WHERE ok = 1",
            "CREATE TABLE ci_watches(watch_id TEXT PRIMARY KEY"
            " REFERENCES pr_watches(id), head_sha TEXT NOT NULL,"
            " state TEXT NOT NULL CHECK"
            " (state IN ('ci_watching', 'ci_fixing', 'ci_green')),"
            " polled_at TEXT NOT NULL, note TEXT, updated_at TEXT NOT NULL)",
        ),
    ),
    # end 081
    # 086 T7: the notification monitor (core/notify_watch.py). What became of
    # an item Telegram was meant to carry: sent, rejected (Telegram refused
    # it), withheld (the exfil notice went instead) or dropped (send_loop
    # raised; sent_at stays NULL, so a restart re-sends it). NULL for older
    # rows. The index serves the unsent check (interrupts never sent, open).
    # Partial, by time: a plain (decision, ...) index won the Feed's
    # `unread_tasks` read (decision = 'unread') over attention_items_unread
    # and scanned every closed unread item; only a query that says
    # `sent_at IS NULL` can use this one.
    (
        51,
        (
            "ALTER TABLE attention_items ADD COLUMN outcome TEXT",
            "CREATE INDEX attention_items_unsent ON attention_items(created_at)"
            " WHERE decision = 'interrupt' AND sent_at IS NULL"
            " AND closed_at IS NULL",
        ),
    ),
    # end 086 T7
    # 087 T1: doc pages (docpages/store.py). One row per page of one doc
    # version; the unique index makes a page once (spec R21). `findings` is
    # JSON: kind and location only, never matched text (R29).
    (
        52,
        (
            "CREATE TABLE doc_pages(id TEXT PRIMARY KEY,"
            " source_kind TEXT NOT NULL CHECK (source_kind IN ('plan', 'jam')),"
            " source_id TEXT NOT NULL, version TEXT NOT NULL,"
            " doc_kind TEXT NOT NULL, repo TEXT NOT NULL,"
            " base_sha TEXT NOT NULL, doc_sha256 TEXT NOT NULL,"
            " title TEXT NOT NULL,"
            " page TEXT NOT NULL CHECK"
            " (page IN ('briefing', 'spec', 'review', 'questions')),"
            " state TEXT NOT NULL CHECK (state IN ('queued', 'running',"
            " 'ready', 'failed', 'skipped', 'withheld')),"
            " reason TEXT, findings TEXT, attempts INTEGER NOT NULL DEFAULT 0,"
            " usd REAL NOT NULL DEFAULT 0, file_sha256 TEXT,"
            " created_at TEXT NOT NULL, ready_at TEXT)",
            "CREATE UNIQUE INDEX doc_pages_once"
            " ON doc_pages(source_kind, source_id, version, page)",
            "CREATE INDEX doc_pages_state ON doc_pages(state, created_at)",
        ),
    ),
    # end 087 T1
    # 088 T6: the platform repo's crew asks (core/crew_platform_store.py).
    # Snapshots of `crew needs` (ok=0 rows are failed runs, doc 'null'; the
    # last 50 are kept). Marks: `skipped` (marker = the item's comment count)
    # and `sent` (marker = the item kind), once per primary key.
    (
        53,
        (
            "CREATE TABLE crew_needs_snapshots(id INTEGER PRIMARY KEY,"
            " at TEXT NOT NULL, ok INTEGER NOT NULL, doc TEXT NOT NULL,"
            " reason TEXT)",
            "CREATE TABLE crew_platform_marks(ask_id TEXT NOT NULL,"
            " kind TEXT NOT NULL CHECK (kind IN ('skipped', 'sent')),"
            " marker TEXT NOT NULL, at TEXT NOT NULL,"
            " PRIMARY KEY (ask_id, kind, marker))",
        ),
    ),
    # end 088 T6
    # 088 T13: crew loops Switchboard hosts (core/crew_loops.py). The CLI
    # writes `crew_loop_requests`; the daemon's pump consumes them.
    (
        54,
        (
            "CREATE TABLE crew_loops(id TEXT PRIMARY KEY, name TEXT NOT NULL,"
            " role TEXT NOT NULL, task_id TEXT, run_id TEXT, account TEXT,"
            " status TEXT NOT NULL CHECK (status IN ('requested','starting',"
            "'busy','idle','waiting','exited','stopped')),"
            " code TEXT, context_tokens INTEGER, started_at TEXT,"
            " stopped_at TEXT, prompt TEXT NOT NULL, resume_note TEXT)",
            "CREATE TABLE crew_loop_requests(id INTEGER PRIMARY KEY,"
            " verb TEXT NOT NULL CHECK (verb IN ('launch','stop')),"
            " loop_id TEXT NOT NULL, code TEXT, at TEXT NOT NULL,"
            " done_at TEXT, result TEXT)",
            "CREATE INDEX crew_loops_task ON crew_loops(task_id)",
            "CREATE INDEX crew_loops_run ON crew_loops(run_id)",
        ),
    ),
    # end 088 T13
    # 090 Task 3: the task a Run on a changes-requested PR opened, and the
    # re-request of review Core does after the agent pushed (my_prs/run.py)
    (
        55,
        (
            "CREATE TABLE my_pr_runs(task_id TEXT PRIMARY KEY,"
            " repo TEXT NOT NULL, number INTEGER NOT NULL,"
            " head_sha_at_start TEXT NOT NULL, rerequest_json TEXT NOT NULL,"
            " rerequested_at TEXT, error TEXT, created_at TEXT NOT NULL)",
            "CREATE INDEX my_pr_runs_pr ON my_pr_runs(repo, number)",
        ),
    ),
    # end 090 Task 3
    # 090 Task 4: the saved GitHub login -> Slack person map (my_prs/people.py)
    (
        56,
        (
            "CREATE TABLE slack_people(github_login TEXT PRIMARY KEY,"
            " slack_user_id TEXT NOT NULL, set_at TEXT NOT NULL)",
        ),
    ),
    # end 090 Task 4
    # 090 Task 5: every Ping DM sent (my_prs/ping.py), the 4 h repeat guard reads it
    (
        57,
        (
            "CREATE TABLE pr_pings(id TEXT PRIMARY KEY, repo TEXT NOT NULL,"
            " number INTEGER NOT NULL, slack_user_id TEXT NOT NULL,"
            " at TEXT NOT NULL, ts TEXT, ok INTEGER NOT NULL, error TEXT)",
            "CREATE INDEX pr_pings_pr ON pr_pings(repo, number, slack_user_id, at)",
        ),
    ),
    # end 090 Task 5
    # 091 Task 1: native tasks (native/store.py): the task's brief and park
    # state, the PRs its session opened, and the wakes waiting for it
    (
        58,
        (
            "CREATE TABLE native_tasks(task_id TEXT PRIMARY KEY, brief TEXT NOT NULL,"
            " reviewers_json TEXT NOT NULL, direct INTEGER NOT NULL, parked_at TEXT,"
            " park_reason TEXT, waiting_on_json TEXT, nudged_at TEXT,"
            " stopped_short_at TEXT, plan_approved_at TEXT, plan_approved_by TEXT,"
            " created_at TEXT NOT NULL)",
            "CREATE TABLE native_prs(id TEXT PRIMARY KEY, task_id TEXT NOT NULL,"
            " slug TEXT NOT NULL, number INTEGER NOT NULL, url TEXT NOT NULL,"
            " role TEXT NOT NULL, draft INTEGER NOT NULL, opened_at TEXT NOT NULL,"
            " UNIQUE(slug, number))",
            "CREATE TABLE native_wakes(id TEXT PRIMARY KEY, task_id TEXT NOT NULL,"
            " key TEXT NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL,"
            " created_at TEXT NOT NULL, delivered_at TEXT, run_id TEXT,"
            " UNIQUE(task_id, key))",
        ),
    ),
    # end 091 Task 1
    # 091 Task 8: the PR's title, for the reviewers' Slack ping
    (59, ("ALTER TABLE native_prs ADD COLUMN title TEXT",)),
    # end 091 Task 8
    # spend watch: agent_usage read by task_id (the per-minute expensive
    # check scanned the whole table per task and blocked the event loop).
    # IF NOT EXISTS: the laptop's database got this index by hand first.
    (
        60,
        ("CREATE INDEX IF NOT EXISTS agent_usage_task ON agent_usage(task_id)",),
    ),
]


class SchemaTooNew(RuntimeError):
    pass


def latest_version(migrations: Sequence[Migration]) -> int:
    return migrations[-1][0] if migrations else 0


LATEST_VERSION = latest_version(MIGRATIONS)


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _too_new(current: int, newest: int) -> SchemaTooNew:
    return SchemaTooNew(
        f"database is at schema version {current}; this build "
        f"knows up to {newest}. Upgrade Switchboard."
    )


def migrate(
    conn: sqlite3.Connection, migrations: Sequence[Migration] = MIGRATIONS
) -> int:
    versions = [v for v, _ in migrations]
    if versions != sorted(set(versions)):
        raise ValueError(f"migration versions must be strictly increasing: {versions}")
    newest = latest_version(migrations)
    for version, statements in migrations:
        # Re-read inside the write lock: a second process may have migrated.
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = schema_version(conn)
            if current > newest:
                raise _too_new(current, newest)
            if current < version:
                for statement in statements:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {int(version)}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    current = schema_version(conn)
    if current > newest:  # also covers an empty migration list
        raise _too_new(current, newest)
    return current
