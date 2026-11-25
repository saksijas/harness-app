"""What the orchestrator session may do besides its own MCP tools."""

import os  # fullaccess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from switchboard.runtimes import connectors as connector_rules  # Connectors Task 4
from switchboard.runtimes.policy import is_path_inside, is_pattern_ok

SERVER_NAME = "switchboard"
MCP_PREFIX = f"mcp__{SERVER_NAME}__"
READ_ONLY_TOOLS = ("Read", "Glob", "Grep")
# The closed tool list; orchestrator/tools.py builds TOOL_SPECS in this order.
TOOL_NAMES = (
    "status",
    "create_task",
    "reorder_queue",
    "start_run",
    "send_to_run",
    "interrupt_run",
    "stop_run",
    "close_task",
    "reply_to_user",
    # M4 Task 16: routine questions only (Core refuses every other kind,
    # routine.refuse_orchestrator). 031 Task 14: create_delivery and
    # deliver_linear_issue went with Deliver (open_task replaces them).
    "answer_question",
    "escalate_question",
    # end M4 Task 16
    # M4b Task 13: read-only stack reviews, from a user message only.
    "create_stack_review",
    "rerun_stack_review",
    # end M4b Task 13
    # yolo mode: proposes a permission grant; only the operator's tap
    # creates it (core/grants.py). It never decides a request itself.
    "propose_grant",
    # end yolo mode
    # config changes: changes switchboard.yaml when the operator asks (Core
    # validates, backs up and writes it; core/config_changes.py).
    "change_config",
    # end config changes
    # P2 Task 5: PR watching through Core (never a loop of the agent's own).
    "watch_pr",
    "pr_watch_status",
    # end P2 Task 5
    # Orchestrator repo tools: Core syncs a clone and reads GitHub for the
    # chat (no shell, no gh of its own); pushes stay tasks.
    "sync_repo",
    "github_read",
    # end Orchestrator repo tools
    # Orchestrator control: pause and resume (031 Task 14: a composed task;
    # amend_delivery went with Deliver), a task's notes, Core's timings.
    "pause_delivery",
    "resume_delivery",
    # 050 Task 9: the task card's Retry, Resume and Start over
    "retry_task",
    "resume_task",
    "start_over_task",
    # end 050 Task 9
    "read_task_notes",
    "progress",
    # end Orchestrator control
    # Orchestrator push_branch: Core pushes a manual task's commits.
    "push_branch",
    # end Orchestrator push_branch
    # 031 Task 2: a composed task's notebook (compose/notebook.py).
    "note",
    "notebook_read",
    # end 031 Task 2
    # 031 Task 3: a composed task's plan approval and operator questions.
    "request_plan_approval",
    "ask_operator",
    # end 031 Task 3
    # 031 Task 4: a composed task from the operator's message (on an
    # existing PR or branch too), and Core's fenced read of a Linear issue.
    "open_task",
    "linear_read",
    # end 031 Task 4
    # 031 Task 5: Core opens a composed task's PR, and ends the task.
    "open_pr",
    "finish",
    # end 031 Task 5
    # 031 Task 6: a composed task's agents (no agent cap).
    "spawn_agent",
    "message_agent",
    "stop_agent",
    # end 031 Task 6
    # 031 Task 7: a wake when the task's agents are idle, or at a deadline.
    "wait_for",
    # end 031 Task 7
)
# fullaccess: the orchestrator does the operator's chores itself, on their
# message (host_command, trust_git_config, restart_daemon), and reads Core's
# integration status (orchestrator/host_command.py, core/restart.py).
TOOL_NAMES = (
    *TOOL_NAMES,
    "host_command",
    "trust_git_config",
    "restart_daemon",
    "integrations_status",
    "github_prs",  # the operator's amendment: a repo's PR list
)
# end fullaccess
# M4S Task 2: every tool above is in exactly one of these two (pinned by
# tests/test_m4s_wake.py). A wake that is not the user's own message carries
# worker-written text, so these refuse there (OrchestratorTools.
# _needs_user_message, or a draft-only path through _user_wake()).
USER_WAKE_TOOLS: frozenset[str] = frozenset(
    {
        # M4S Task 21: its queue=true path too (pump_queue starts a queued
        # task); otherwise only a plain, unqueued draft.
        "create_task",  # its start=true and queue=true paths
        "start_run",
        "send_to_run",
        "interrupt_run",
        "stop_run",
        "create_stack_review",
        "rerun_stack_review",
        # yolo mode: only when the operator asks (a worker's text must not
        # get a grant proposed; the operator's tap is the second wall).
        "propose_grant",
        # config changes: only the operator's own message may change settings
        # (a worker's text never gets a change made; Core's DENIED is the floor)
        "change_config",
        # Orchestrator repo tools: they change the clone's branch or start
        # Core's polling, so only when the operator asks.
        "sync_repo",
        "watch_pr",
        # end Orchestrator repo tools
        # Orchestrator control: they hold, move or re-plan a delivery, or
        # (read_task_notes) return worker-written text, so only when the
        # operator asks.
        "pause_delivery",
        "resume_delivery",
        "read_task_notes",
        # end Orchestrator control
        # 050 Task 9 (D12): they rerun, continue or replace work
        "retry_task",
        "resume_task",
        "start_over_task",
        # end 050 Task 9
    }
)
# 031 Task 1: design B's third class. Allowed on the operator's message; on
# any other wake only for the wake's own composed tasks, and only when the
# task's `started_by` is "operator". Empty until Tasks 3-7 add their tools.
TASK_WAKE_TOOLS: frozenset[str] = frozenset(
    {
        # 031 Task 2
        "note",
        # end 031 Task 2
        # 031 Task 3
        "request_plan_approval",
        "ask_operator",
        # end 031 Task 3
        # 031 Task 5
        "open_pr",
        "finish",
        # end 031 Task 5
        # 031 Task 6
        "spawn_agent",
        "message_agent",
        "stop_agent",
        # end 031 Task 6
        # 031 Task 7
        "wait_for",
        # end 031 Task 7
    }
)
# end 031 Task 1
# 031 Task 4: it admits a task the operator started (B-R3), so only on the
# operator's own message.
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"open_task"}
# end 031 Task 4
# fullaccess: a shell as the operator, a trusted .git/config and a restart
# are the operator's own asks only (each audited with their message:
# orchestrator/operator_ask.record_tx).
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {
    "host_command", "trust_git_config", "restart_daemon",
}  # fmt: skip
# end fullaccess
# 041: Core clones and registers a GitHub repo the daemon can push to, on the
# operator's own message only (audited with it: operator_ask.record).
TOOL_NAMES = (*TOOL_NAMES, "add_repo")
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"add_repo"}
# end 041
# orchestrator first: fetch a ref into Core's own refs of a clone, a gh api
# GET of a registered repo, and a file of the clone into the asking agent's
# checkout (orchestrator/repo_tools.py). Ungated (below): every wake that
# handles a worker's question gets them.
TOOL_NAMES = (*TOOL_NAMES, "fetch_ref", "gh_api", "place_file")
# end orchestrator first
# 049 Task 7: Core drafts an MCP server install or removal from the
# operator's own message (the operator approves it on the card; Core
# installs, never the orchestrator).
TOOL_NAMES = (*TOOL_NAMES, "install_mcp", "remove_mcp")
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"install_mcp", "remove_mcp"}
# end 049 Task 7
# 034 Task 5: a gate check's result, recorded from the operator's own message
# (who said it passed is the operator, never a worker or a document).
TOOL_NAMES = (*TOOL_NAMES, "record_gate_result")
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"record_gate_result"}
# end 034 Task 5
# 052 Task 5: crew's drain and stop-all, on the operator's own message only
# (a worker's text must never drain or stop the fleet). Lifting stop-all is
# the operator's alone (Home, Telegram, their shell), never a tool.
CREW_TOOLS = ("crew_drain", "crew_undrain", "crew_stop_all")
TOOL_NAMES = (*TOOL_NAMES, *CREW_TOOLS)
USER_WAKE_TOOLS = USER_WAKE_TOOLS | set(CREW_TOOLS)
# end 052 Task 5
# direct mode: a composed task's plan waived on the operator's own message
# (an agent's or an issue's text must never waive it).
TOOL_NAMES = (*TOOL_NAMES, "waive_plan")
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"waive_plan"}
# end direct mode
# 032 Task 2: a link the operator drops in chat, queued for the Research
# Scout (a queue row only: it starts nothing; a worker's text never queues).
TOOL_NAMES = (*TOOL_NAMES, "queue_study")
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"queue_study"}
# end 032 Task 2
# 088 T15: the hosted crew loops' pause, stop and resume, on the operator's
# own message only (a worker's text must never stop or resume the loops).
CREW_HOST_TOOLS = ("crew_host_pause", "crew_host_stop", "crew_host_resume")
TOOL_NAMES = (*TOOL_NAMES, *CREW_HOST_TOOLS)
USER_WAKE_TOOLS = USER_WAKE_TOOLS | set(CREW_HOST_TOOLS)
# end 088 T15
# 088 T17: the crew view, read only (ungated, below)
CREW_VIEW_TOOLS = ("crew_loops", "crew_fleet", "crew_needs")
TOOL_NAMES = (*TOOL_NAMES, *CREW_VIEW_TOOLS)
# end 088 T17
# 091 Task 7: a Linear issue the jam ends in, on the operator's own message
# only (a worker's or an issue's text never creates one)
TOOL_NAMES = (*TOOL_NAMES, "create_issue")
USER_WAKE_TOOLS = USER_WAKE_TOOLS | {"create_issue"}
# end 091 Task 7
# The rest, with the reason each is safe from any wake.
UNGATED_TOOLS: dict[str, str] = {
    "status": "read-only: Switchboard's own snapshot",
    # M4S Task 21: reasons checked against the Task 15 evaluator's finding.
    "reorder_queue": "reorders tasks the user already queued; it never queues "
    "a draft, and starts, steers or stops nothing",
    "close_task": "outside a user-message wake closes only a manual task with "
    "no live run and no worktree on disk, so it stops nothing and deletes no "
    "work (checked in close_task); never one with a pending question, and a "
    "delivery or stack review only in a user-message wake; dismiss_question "
    "(cancel with a pending question, which is cancelled, never answered) "
    "only in a user-message wake",
    # end M4S Task 21
    "reply_to_user": "talks to the user only, who is the human in the loop",
    # M4S final fix C: bound to the one question of its session.
    "answer_question": "routine questions only, each in its own session "
    "(which sees that question alone) or a user wake; Core refuses every "
    "other kind",
    "escalate_question": "escalation: hands a routine question to the user, "
    "from that question's own session or a user wake",
    # end M4S final fix C
    # P2 Task 5 (watch_pr moved to USER_WAKE_TOOLS: Orchestrator repo tools)
    "pr_watch_status": "read-only: the stored state of one PR watch",
    # end P2 Task 5
    # Orchestrator repo tools
    "github_read": "read-only: Core reads one PR or issue of a registered "
    "repo through its allowlisted gh reads; it writes nothing to GitHub, "
    "starts, steers or stops no run, and its fenced result goes to the "
    "operator's session",
    # end Orchestrator repo tools
    # Orchestrator control
    "progress": "read-only: Core's own timestamps and counts; no worker text",
    # end Orchestrator control
    # Orchestrator push_branch
    "push_branch": "outside a user-message wake it pushes only a manual task "
    "the operator started (orchestrator/push_branch.operator_started), only "
    "to its own sb/<task>, and any scan finding refuses; from any wake a "
    "fast-forward of committed work only, never main or the default branch, "
    "never a secret, and agent or CI configuration only after the operator "
    "answers Core's notice; it starts, steers or stops no run",
    # 031 Task 5: on a composed task (any wake) it pushes only a build agent's
    # branch to the task's branch or sb/<task>-<name>; outside the user's
    # message only for the wake's own task the operator started, with the
    # operator's approved plan unchanged at that commit (compose/publish.py,
    # COMPOSED_SCOPED). The text above stays as it is: the manual push_branch
    # artifact (orch_push_branch.e2e.json) records it byte for byte.
    # end 031 Task 5
    # end Orchestrator push_branch
    # 031 Task 2
    "notebook_read": "read-only: Core's render of a composed task's notebook; "
    "agents' summaries are fenced; Task 4 scopes it to the wake's tasks",
    # end 031 Task 2
    # 031 Task 4
    "linear_read": "read-only: Core reads one Linear issue, fenced",
    # end 031 Task 4
    # fullaccess
    "integrations_status": "read-only: Core's own integration snapshot; no "
    "secret, no worker text",
    "github_prs": "read-only: Core lists a registered repo's pull requests "
    "through its gh login; GitHub's text comes back fenced; it writes nothing",
    # end fullaccess
    # orchestrator first
    "fetch_ref": "writes only Core's own refs/switchboard/fetch/<kind>/<name> "
    "of a registered clone (a PR head, branch or tag GitHub reported, checked "
    "after the fetch); never a branch, a worktree or GitHub; it starts, steers "
    "or stops no run",
    "gh_api": "read-only: a GET of a registered repo's own GitHub endpoints "
    "through Core's gh login; GitHub's text comes back fenced",
    "place_file": "writes one file of a registered clone under "
    ".switchboard/fetched/ of one agent's checkout: the wake's own question's "
    "run, or an agent of the wake's own tasks (a user wake: any); never "
    "outside it, never through a symlink; it starts, steers or stops no run",
    # end orchestrator first
    # 088 T17
    "crew_loops": "read-only: Core's stored crew loop rows and crew's last "
    "stored read; it runs no crew and sends nothing to a loop",
    "crew_fleet": "read-only: crew's last stored fleet read, the loops' "
    "lines fenced; it runs no crew",
    "crew_needs": "read-only: crew's last stored asks, fenced; it rules on nothing",
    # end 088 T17
}
# end M4S Task 2

# M4S final fix C
# What each session is shown (ClaudeBrain hides the rest with
# disallowed_tools). The user's own messages: every tool. A routine
# question's session: its question alone, `status` and the two answering
# tools, which answer only that question (OrchestratorTools). Every other
# non-user wake: the tools that can still act there (drafts, the queue's
# order, a close that stops and deletes nothing, the user's phone, and
# (Orchestrator push_branch) a push of a task the operator started); the
# rest would only be refused.
ROUTINE_WAKE = "routine_question"
QUESTION_SESSION_TOOLS = ("status", "answer_question", "escalate_question")
# orchestrator first: a question's session reads and fetches what the worker
# lacks before it answers or escalates (each call is audited)
READ_FETCH_TOOLS = (
    "github_read", "github_prs", "linear_read", "fetch_ref", "gh_api",
    "place_file",
)  # fmt: skip
QUESTION_SESSION_TOOLS = (*QUESTION_SESSION_TOOLS, *READ_FETCH_TOOLS)
# end orchestrator first
NON_USER_SESSION_TOOLS = (
    "status",
    "create_task",
    "reorder_queue",
    "close_task",
    "reply_to_user",
    "progress",  # Orchestrator control: real numbers in a run_idle wake
    "push_branch",  # Orchestrator push_branch: operator-started tasks only
    *CREW_VIEW_TOOLS,  # 088 T17: a crew loop's stop wakes read them
)


# 031 Task 4: an agent (task-event) wake about the composed tasks in
# `WakeContext.task_ids`. Its session is shown TASK_WAKE_TOOLS and these
# (F4); OrchestratorTools._task_scope_refusal holds every scoped call to the
# wake's own tasks the operator started.
TASK_WAKE = "task_event"
TASK_SESSION_TOOLS = (
    "status",
    "notebook_read",
    "github_read",
    "linear_read",
    "progress",
    "push_branch",
    "reply_to_user",
)
# orchestrator first: and the read and fetch tools
TASK_SESSION_TOOLS = (
    *TASK_SESSION_TOOLS,
    *(t for t in READ_FETCH_TOOLS if t not in TASK_SESSION_TOOLS),
)
# end orchestrator first
# 059 agents unblock: an answered question's task wake may record the
# operator's answer as a waiver (waive_plan with question_id; without one it
# still refuses outside the operator's message)
TASK_SESSION_TOOLS = (*TASK_SESSION_TOOLS, "waive_plan")
# end 059 agents unblock
# Ungated as built; on a composed task (notebook_read: on any task, F5) the
# scope rule applies too.
COMPOSED_SCOPED = frozenset({"push_branch", "notebook_read"})
NOT_YOUR_TASK = (
    "this wake is about task(s) {ids}; act on another task only from the "
    "operator's message"
)
NOT_OPERATOR_STARTED = (
    "task {id} was not started by the operator; only the operator's message "
    "can act on it"
)
# end 031 Task 4
# main green: _needs_user_message's refusal (the rule-of-two probe reads it)
NEEDS_USER_MESSAGE = "only during a wake caused by a user message"
# end main green


def session_tools(kind: str | None) -> tuple[str, ...]:
    """The switchboard tools a session for a wake of `kind` is shown."""
    if kind == "user_message":
        return TOOL_NAMES
    if kind == ROUTINE_WAKE:
        return QUESTION_SESSION_TOOLS
    # 031 Task 4
    if kind == TASK_WAKE:
        shown = TASK_WAKE_TOOLS | set(TASK_SESSION_TOOLS)
        return tuple(name for name in TOOL_NAMES if name in shown)
    # end 031 Task 4
    return NON_USER_SESSION_TOOLS


# end M4S final fix C
_MCP_TOOLS = frozenset(f"{MCP_PREFIX}{name}" for name in TOOL_NAMES)
_PATH_KEY = {"Read": "file_path", "Glob": "path", "Grep": "path"}
_PATTERN_KEY = {"Glob": "pattern", "Grep": "glob"}  # Grep's "pattern" is a regex


def orchestrator_allows(
    tool_name: str,
    tool_input: dict[str, Any],
    repo_paths: list[Path],
    read_roots: Sequence[Path] = (),  # attachments Task 3
    # fullaccess: the operator's own session also reads these (Read, Glob,
    # Grep), never inside `denied` (operator_read_roots / _denied)
    operator_roots: Sequence[Path] = (),
    denied: Sequence[Path] = (),
) -> bool:
    """Allow switchboard MCP tools, and Read/Glob/Grep inside a configured repo.

    The path must be absolute: a missing or relative path resolves against the
    orchestrator's cwd, not a repo. Everything else (Bash, Edit, Write,
    NotebookEdit, WebFetch, WebSearch, Task, other MCP servers, unknown tools)
    is denied. Never raises: a malformed input is a denial.

    attachments Task 3: Read alone may also open a file inside one of
    `read_roots` (the chat's attachments dir); Glob and Grep stay repo-only.
    """
    if tool_name in _MCP_TOOLS:
        return True
    key = _PATH_KEY.get(tool_name)
    if key is None or not isinstance(tool_input, dict):
        return False
    raw = tool_input.get(key)
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        return False
    pattern_key = _PATTERN_KEY.get(tool_name)
    if pattern_key is not None and not is_pattern_ok(tool_input.get(pattern_key)):
        return False
    roots = [*repo_paths, *(read_roots if tool_name == "Read" else ())]
    roots += list(operator_roots)  # fullaccess
    try:
        # fullaccess: a secret is never read, whatever root it sits under
        if any(_inside_or_is(d, raw) for d in denied):
            return False
        # end fullaccess
        # fullaccess fixes: nor searched: a Glob or Grep (or Read) whose path
        # holds a secret (Grep path=<config dir> would read telegram.token)
        if any(_inside_or_is(Path(raw), str(d)) for d in denied):
            return False
        # end fullaccess fixes
        return any(is_path_inside(root, raw) for root in roots)
    except (OSError, ValueError):  # e.g. an embedded NUL byte, a symlink loop
        return False


# fullaccess: Read, Glob and Grep on the config, the worktrees and the logs
# for the operator's own session (the operator's amendment, 2026-10-22);
# never Core's secrets.
def operator_read_roots(config: Any) -> tuple[Path, ...]:
    """The config dir, each repo's worktrees (`worktree_root/<alias>`: never
    the orchestrator's own dir or the chat's attachments, which live there
    too) and Core's log dirs (validation, workspace hooks, host commands)."""
    s = config.settings
    state = s.db_path.parent
    roots = [
        config.config_dir,
        *(s.worktree_root / r.alias for r in config.repos),
        s.delivery.validation_log_dir or state / "validation",
        state / "hooks",
        state / "host-commands",
    ]
    return tuple(dict.fromkeys(Path(r) for r in roots if r is not None))


def operator_read_denied(config: Any) -> tuple[Path, ...]:
    """What no orchestrator read reaches: every account dir and the gh dir
    (`sandbox_deny_read`), the Linear dir, the Telegram token file, the
    database and its WAL."""
    s = config.settings
    db = s.db_path
    paths = [
        *config.sandbox_deny_read(),
        s.linear_config_dir,
        s.telegram_token_file,
        db,
        db.with_name(db.name + "-wal"),
        db.with_name(db.name + "-shm"),
    ]
    return tuple(dict.fromkeys(Path(p) for p in paths if p is not None))


def _inside_or_is(root: Path, raw: str) -> bool:
    """`raw` is `root` itself or under it (by both the literal and the real
    path, so a symlink to a secret is caught too)."""
    path = Path(raw)
    for p in {path, Path(os.path.realpath(path))}:
        for r in {root, Path(os.path.realpath(root))}:
            if p == r or r in p.parents:
                return True
    return False


# end fullaccess


# Connectors Task 4
def connector_decision(
    tool_name: str, connectors: Any
) -> Literal["read", "write"] | None:
    """For the user's own session with connectors (ClaudeBrain): "read" for a
    tool of a connector `connectors.claude` lists whose name matches
    `connectors.read_tools` (allowed, recorded), "write" for its every other
    tool (allowed only on the operator's Allow), None for anything else
    (`orchestrator_allows` decides; it denies every other MCP tool).
    `connectors`: config.ConnectorsSettings or None. Pure; never raises."""
    if connectors is None:
        return None
    try:
        got = connector_rules.classify(
            tool_name, "claude", connectors.claude, connectors.read_tools
        )
    except Exception:
        return None
    return None if got is None else got[0]


# end Connectors Task 4
