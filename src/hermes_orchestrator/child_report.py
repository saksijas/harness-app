"""INFRA-606: a child that stopped without reporting is named to its lead.

Observed live (2026-09-29 16:26): a helper started a background ``pnpm
install``, ended its turn to wait for it and never reported. Its
SubagentStop settled the execution like any other completion, so the
lead's accounting read "returned" and the lead waited on a report that
was never coming.

This is not a second child tracker. It runs on the existing child-stop
hook path (``cli._child_event``), AFTER ``LeadChildTracker.child_completed``
and ``_settle_child_packets`` have settled the execution, and reads only
evidence that path already has: the SubagentStop payload
(``last_assistant_message``, ``background_tasks``), the child's own
transcript beside the lead transcript (``ChildEvidence`` layout), the
settled ``lead_children`` execution and its ``subagent_packets`` row.

"Report" -- the evidence the hook can read that the child ended with a
report for its lead. A stop is ``returned_without_report`` when ANY of:

* ``background_command_running`` -- a ``run_in_background`` Bash the
  child started has no observed end: the payload's ``background_tasks``
  lists it ``running``, or the child transcript holds no completion
  notification, no finished output read and no kill for it. A child
  that ends its turn while its own command runs has, by the helper
  contract, not finished;
* ``empty_final_message`` -- the stop's final assistant message (the
  payload's ``last_assistant_message``; the transcript's last assistant
  turn when the payload has none) carries no text. A stop with neither
  (no key, no assistant turn on disk) is not judged on this reason;
* ``packet_still_reserved`` -- the packet bound to this execution's
  launch is still ``reserved`` after the stop settled it.

* ``uncommitted_work`` -- the child's OWN worktree has uncommitted
  paths. The helper rule is "commit and push after each meaningful
  step, and before stopping", so a stop that leaves dirt behind did
  not finish;
* ``unpushed_commits`` -- the child's OWN worktree branch is ahead of
  its upstream.

The two git reasons apply only to a worktree known to be the child's
own: the bound packet's worktree, or an absolute ``cd`` / ``git -C``
target the child ran that differs from the lead's cwd (the stop
payload's ``cwd``). A child that only worked in the lead's worktree
(its transcript ``cwd``, or a target equal to the lead's cwd) is never
judged on git state: that dirt is the lead's own.

Durable shape: two journal events on the one aggregate
``lead_child:<session>:<child>:<execution>``.
``lead_child.returned_without_report`` (the mark, written at the stop)
and ``lead_child.report_gap_surfaced`` (written at the lead Stop that
told the lead). Each is written at most once per aggregate, checked
inside the writing transaction, so a replayed SubagentStop or a second
lead Stop is a no-op. A later execution of the same child (a resume)
is a new aggregate and is judged afresh.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator.child_evidence import ChildEvidence, scan_notifications
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

MARK_EVENT = "lead_child.returned_without_report"
SURFACED_EVENT = "lead_child.report_gap_surfaced"
AGGREGATE_TYPE = "lead_child"

#: How many uncommitted paths the one surfaced line names.
GIT_PATHS_SHOWN = 5
GIT_TIMEOUT_SECONDS = 5
_LABEL_CAP = 80

_BACKGROUND_ID_RE = re.compile(r"with ID: ([A-Za-z0-9_-]+)")
_CD_RE = re.compile(r"(?:^|[;&|]\s*)cd\s+(/[^\s;&|]+)")
_GIT_C_RE = re.compile(r"\bgit\s+-C\s+(/[^\s;&|]+)")
_FINISHED = {"completed", "failed", "killed", "cancelled", "canceled", "stopped"}
_KILL_TOOLS = {"KillShell", "KillBash", "TaskStop"}
_OUTPUT_TOOLS = {"BashOutput", "TaskOutput"}


@dataclass(frozen=True, slots=True)
class BackgroundCommand:
    tool_use_id: str
    task_id: str | None
    description: str


@dataclass(frozen=True, slots=True)
class ReportGap:
    session_id: str
    child_id: str
    execution: int
    label: str
    worktree: str | None
    reasons: tuple[str, ...]
    git_summary: str
    resume: str

    @property
    def aggregate_id(self) -> str:
        return aggregate_id(self.session_id, self.child_id, self.execution)

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "child_id": self.child_id,
            "execution": self.execution,
            "label": self.label,
            "worktree": self.worktree,
            "reasons": list(self.reasons),
            "git_summary": self.git_summary,
            "resume": self.resume,
        }


def aggregate_id(session_id: str, child_id: str, execution: int) -> str:
    return f"{session_id}:{child_id}:{execution}"


def resume_command(child_id: str) -> str:
    """What the lead can actually run: the native resume of that child."""

    return f'SendMessage(to="{child_id}")'


def _records(path: Path | None) -> list[dict]:
    if path is None:
        return []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    records = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _content_items(record: dict) -> list[dict]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        return [item for item in content if isinstance(item, dict)]
    return []


def _text_of(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(
            str(item.get("text", ""))
            for item in value
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return ""


def _clip(text: str, cap: int = _LABEL_CAP) -> str:
    text = " ".join(text.split())
    return text if len(text) <= cap else text[: cap - 3] + "..."


def background_commands(
    records: list[dict],
) -> tuple[list[BackgroundCommand], set[str]]:
    """Every ``run_in_background`` Bash the child started, and every task
    or tool-use id the child transcript shows ENDED (a finished output
    read or a kill; notifications are read separately)."""

    started: dict[str, str] = {}
    task_ids: dict[str, str] = {}
    ended: set[str] = set()
    tool_names: dict[str, tuple[str, dict]] = {}
    for record in records:
        for item in _content_items(record):
            if item.get("type") == "tool_use":
                name = str(item.get("name") or "")
                tool_input = item.get("input")
                tool_input = tool_input if isinstance(tool_input, dict) else {}
                identity = str(item.get("id") or "")
                tool_names[identity] = (name, tool_input)
                if name == "Bash" and tool_input.get("run_in_background") is True:
                    started[identity] = str(
                        tool_input.get("description")
                        or tool_input.get("command")
                        or "background command"
                    )
                if name in _KILL_TOOLS:
                    for key in ("shell_id", "bash_id", "task_id"):
                        if tool_input.get(key):
                            ended.add(str(tool_input[key]))
            elif item.get("type") == "tool_result":
                identity = str(item.get("tool_use_id") or "")
                result = record.get("toolUseResult")
                result = result if isinstance(result, dict) else {}
                if identity in started:
                    task = result.get("backgroundTaskId")
                    if not task:
                        match = _BACKGROUND_ID_RE.search(_text_of(item.get("content")))
                        task = match.group(1) if match else None
                    if task:
                        task_ids[identity] = str(task)
                name, tool_input = tool_names.get(identity, ("", {}))
                if name in _OUTPUT_TOOLS:
                    status = str(result.get("status") or "").lower()
                    if status in _FINISHED:
                        for key in ("bash_id", "shell_id", "task_id"):
                            if tool_input.get(key):
                                ended.add(str(tool_input[key]))
    commands = [
        BackgroundCommand(
            tool_use_id=identity, task_id=task_ids.get(identity), description=text
        )
        for identity, text in started.items()
    ]
    return commands, ended


def running_background_commands(
    records: list[dict],
    *,
    transcript: Path | None,
    payload_tasks: object,
) -> list[BackgroundCommand]:
    commands, ended = background_commands(records)
    if not commands:
        return []
    notified = scan_notifications(transcript) if transcript is not None else {}
    notified_tool_uses = {
        tool_use for _status, tool_use in notified.values() if tool_use
    }
    reported: dict[str, str] = {}
    if isinstance(payload_tasks, list):
        for task in payload_tasks:
            if isinstance(task, dict) and task.get("id"):
                reported[str(task["id"])] = str(task.get("status") or "").lower()
    running = []
    for command in commands:
        status = reported.get(command.task_id or "")
        if status == "running":
            running.append(command)
            continue
        if status in _FINISHED:
            continue
        if (
            (command.task_id and command.task_id in notified)
            or (command.task_id and command.task_id in ended)
            or command.tool_use_id in notified_tool_uses
        ):
            continue
        running.append(command)
    return running


def _final_assistant_text(records: list[dict]) -> str | None:
    for record in reversed(records):
        if record.get("type") != "assistant":
            continue
        return _text_of(
            record.get("message", {}).get("content")
            if isinstance(record.get("message"), dict)
            else None
        )
    return None


def _child_worktree(records: list[dict]) -> tuple[str | None, str | None]:
    """Best-effort ``(target, cwd)``: the last absolute ``cd <dir>`` /
    ``git -C <dir>`` the child ran, and the transcript's own ``cwd``."""

    found: str | None = None
    cwd: str | None = None
    for record in records:
        if isinstance(record.get("cwd"), str):
            cwd = record["cwd"]
        for item in _content_items(record):
            if item.get("type") == "tool_use" and item.get("name") == "Bash":
                command = (item.get("input") or {}).get("command")
                if isinstance(command, str):
                    for regex in (_CD_RE, _GIT_C_RE):
                        for match in regex.finditer(command):
                            found = match.group(1)
    return found, cwd


@dataclass(frozen=True, slots=True)
class GitState:
    branch: str
    paths: tuple[str, ...]
    ahead: int
    has_upstream: bool


def git_state(worktree: str | None) -> GitState | None:
    """Bounded: one ``git status --porcelain --branch`` with a timeout;
    None when the worktree is unknown or git cannot read it."""

    if not worktree:
        return None
    try:
        result = subprocess.run(
            ["git", "-C", worktree, "status", "--porcelain=v1", "--branch"],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = result.stdout.splitlines()
    header = lines[0] if lines and lines[0].startswith("## ") else ""
    ahead = re.search(r"\[ahead (\d+)", header)
    return GitState(
        branch=header[3:].split("...", 1)[0].strip() if header else "",
        paths=tuple(line[3:] for line in lines if not line.startswith("## ")),
        ahead=int(ahead.group(1)) if ahead else 0,
        has_upstream="..." in header,
    )


def git_summary(worktree: str | None, state: GitState | None = None) -> str:
    if not worktree:
        return "worktree unknown"
    state = state or git_state(worktree)
    if state is None:
        return "git status unavailable"
    parts = []
    if state.branch:
        parts.append(f"branch {state.branch}")
    if state.paths:
        shown = ", ".join(state.paths[:GIT_PATHS_SHOWN])
        more = len(state.paths) - GIT_PATHS_SHOWN
        parts.append(
            f"{len(state.paths)} uncommitted "
            f"({shown}{f', +{more} more' if more > 0 else ''})"
        )
    else:
        parts.append("no uncommitted files")
    if state.ahead:
        parts.append(f"{state.ahead} unpushed commit(s)")
    elif state.branch and not state.has_upstream:
        parts.append("no upstream")
    return ", ".join(parts)


def _label(evidence: ChildEvidence, child_id: str, payload: Mapping) -> str:
    if evidence.subagents_dir is not None:
        try:
            meta = json.loads(
                (evidence.subagents_dir / f"agent-{child_id}.meta.json").read_text(
                    encoding="utf-8"
                )
            )
            if isinstance(meta, dict) and meta.get("description"):
                return _clip(str(meta["description"]))
        except (OSError, ValueError):
            pass
    tasks = payload.get("background_tasks")
    if isinstance(tasks, list):
        for task in tasks:
            if (
                isinstance(task, dict)
                and task.get("id") == child_id
                and task.get("description")
            ):
                return _clip(str(task["description"]))
    return child_id


def mark_returned_without_report(
    database: Database,
    *,
    session_id: str,
    child_id: str,
    payload: Mapping,
    execution: int,
    transcript_path: str | None,
    agent_transcript_path: str | None,
) -> ReportGap | None:
    """Judge one observed child stop (see the module docstring); journal
    the mark once. ``execution`` is the execution this stop found open
    (the caller reads it before settling). Returns the gap when this call
    wrote it, else None."""

    execution_row = database.execute(
        "SELECT execution, state, tool_use_id FROM lead_children "
        "WHERE session_id = ? AND child_id = ? "
        "ORDER BY execution DESC LIMIT 1",
        (session_id, child_id),
    ).fetchone()
    # Only the stop that settled the child's LATEST execution is judged:
    # that execution must be the one this stop found open, and it must now
    # be completed. Anything else (a replay of an older stop, a stop
    # absorbed by a ghost row, an ignored stop) does nothing.
    if (
        execution_row is None
        or execution_row["state"] != "completed"
        or int(execution_row["execution"]) != execution
    ):
        return None
    aggregate = aggregate_id(session_id, child_id, execution)
    if _has_event(database, MARK_EVENT, aggregate):
        return None

    evidence = (
        ChildEvidence.from_transcript(Path(transcript_path))
        if transcript_path
        else ChildEvidence(transcript_path=None, subagents_dir=None)
    )
    child_transcript = Path(agent_transcript_path) if agent_transcript_path else None
    records = _records(child_transcript)
    reasons: list[str] = []
    for command in running_background_commands(
        records,
        transcript=child_transcript,
        payload_tasks=payload.get("background_tasks"),
    ):
        reasons.append(
            "background_command_running: "
            f"{_clip(command.description, 60)}"
            + (f" ({command.task_id})" if command.task_id else "")
        )
    # No evidence is not an empty message: a stop whose payload carries no
    # final message and whose transcript holds no assistant turn (absent,
    # unreadable, or not yet flushed) is not judged on this reason.
    final_text: str | None
    if "last_assistant_message" in payload:
        final = payload.get("last_assistant_message")
        final_text = final if isinstance(final, str) else ""
    else:
        final_text = _final_assistant_text(records)
    if final_text is not None and not final_text.strip():
        reasons.append("empty_final_message")
    packet = None
    if execution_row["tool_use_id"]:
        packet = database.execute(
            "SELECT packet_id, state, worktree FROM subagent_packets "
            "WHERE session_id = ? AND tool_use_id = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (session_id, str(execution_row["tool_use_id"])),
        ).fetchone()
    # A settlement the tracker DEFERRED (a transient read failure; the
    # recovery sweep retries it) leaves the packet reserved on purpose:
    # that is not a missing report.
    if (
        packet is not None
        and packet["state"] == "reserved"
        and not _has_event(
            database,
            "lead_child.packet_settlement_deferred",
            f"{session_id}:{execution_row['tool_use_id']}",
        )
    ):
        reasons.append(f"packet_still_reserved: {packet['packet_id']}")
    target, transcript_cwd = _child_worktree(records)
    lead_cwd = payload.get("cwd")
    own_worktree: str | None = None
    if packet is not None and packet["worktree"]:
        own_worktree = str(packet["worktree"])
    elif target and target != lead_cwd:
        own_worktree = target
    state = git_state(own_worktree)
    if state is not None:
        if state.paths:
            reasons.append(f"uncommitted_work: {len(state.paths)} path(s)")
        if state.ahead:
            reasons.append(f"unpushed_commits: {state.ahead}")
    if not reasons:
        return None

    worktree = own_worktree or target or transcript_cwd
    gap = ReportGap(
        session_id=session_id,
        child_id=child_id,
        execution=execution,
        label=_label(evidence, child_id, payload),
        worktree=worktree,
        reasons=tuple(reasons),
        git_summary=git_summary(
            worktree, state if worktree == own_worktree else None
        ),
        resume=resume_command(child_id),
    )
    events = EventStore(database)
    with database.transaction() as connection:
        if _has_event(connection, MARK_EVENT, aggregate):
            return None
        events.append(
            connection,
            EventInput(
                event_type="lead_child.returned_without_report",
                aggregate_type=AGGREGATE_TYPE,
                aggregate_id=aggregate,
                actor="child-stop",
                payload=gap.as_payload(),
            ),
        )
    return gap


def gap_line(payload: Mapping) -> str:
    return (
        f'HARNESS child returned_without_report: "{payload.get("label")}" '
        f"({payload.get('child_id')}) in "
        f"{payload.get('worktree') or 'unknown worktree'}"
        f": {'; '.join(str(r) for r in payload.get('reasons') or ())}"
        f"; worktree: {payload.get('git_summary')}"
        f"; resume with {payload.get('resume')}"
    )


def surface_report_gaps(database: Database, session_id: str) -> tuple[str, ...]:
    """At the lead's Stop: one line per marked, not-yet-surfaced stop of
    this session's children, each surfaced exactly once. A child already
    resumed since (a newer execution exists) is recorded surfaced
    silently -- the lead already acted on it."""

    rows = database.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_type = ? "
        "AND json_extract(payload_json, '$.session_id') = ? "
        "AND aggregate_id NOT IN (SELECT aggregate_id FROM events "
        "WHERE event_type = ? AND aggregate_type = ?) "
        "ORDER BY sequence",
        (MARK_EVENT, AGGREGATE_TYPE, session_id, SURFACED_EVENT, AGGREGATE_TYPE),
    ).fetchall()
    if not rows:
        return ()
    events = EventStore(database)
    lines: list[str] = []
    with database.transaction() as connection:
        for row in rows:
            aggregate = str(row["aggregate_id"])
            if _has_event(connection, SURFACED_EVENT, aggregate):
                continue
            payload = json.loads(row["payload_json"])
            newer = connection.execute(
                "SELECT 1 FROM lead_children WHERE session_id = ? "
                "AND child_id = ? AND execution > ? LIMIT 1",
                (
                    session_id,
                    str(payload.get("child_id")),
                    int(payload.get("execution") or 0),
                ),
            ).fetchone()
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.report_gap_surfaced",
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=aggregate,
                    actor="stop-callback",
                    payload={"suppressed": "resumed"} if newer else {},
                ),
            )
            if newer is None:
                lines.append(gap_line(payload))
    return tuple(lines)


def _has_event(reader: object, event_type: str, aggregate: str) -> bool:
    return (
        reader.execute(  # type: ignore[attr-defined]
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_type = ? "
            "AND aggregate_id = ? LIMIT 1",
            (event_type, AGGREGATE_TYPE, aggregate),
        ).fetchone()
        is not None
    )
