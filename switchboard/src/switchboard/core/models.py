import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any, Self

ACTIVE_RUN_STATUSES = ("starting", "running", "waiting")
USER_ONLY_KINDS = ("permission", "approval", "decision", "failure")
# M4 Task 1: routine questions are a worker tool only the orchestrator answers
# (spec §10); workflow kinds name what drives a task (spec §1).
ROUTINE_KIND = "routine"
QUESTION_KINDS = (*USER_ONLY_KINDS, ROUTINE_KIND)
WORKFLOW_KINDS = ("manual", "deliver")
# end M4 Task 1
# M4b Task 1: a read-only review of an existing PR stack (M4b spec §1).
WORKFLOW_KINDS = (*WORKFLOW_KINDS, "review_stack")
# end M4b Task 1
# 031 Task 1: the orchestrator composes the workflow (design B). Not dormant:
# admit_composed creates one, behind `compose.enabled`.
WORKFLOW_KINDS = (*WORKFLOW_KINDS, "composed")
# end 031 Task 1
# 031 Task 14: B replaced Deliver. `deliver` stays above so old rows load as
# history; a new one is refused (`Core._insert_task`). Pair, dormant until
# now (no task of it was ever written), is retired with its tables (B-R21).
WORKFLOW_KINDS_STARTABLE = ("manual", "review_stack", "composed")
DELIVER_REPLACED = "Deliver was replaced by composed tasks; use open_task"
# end 031 Task 14


@dataclass(frozen=True)
class Task:
    id: str
    title: str
    body: str
    repo: str
    linear_id: str | None
    parent_id: str | None
    status: str
    queue_pos: int | None
    phase: str
    default_runtime: str
    worktree: str | None
    branch: str | None
    created_at: str
    # M3b (migration 2), defaulted and last so positional constructors still work.
    mode: str = "code"
    persona_id: str | None = None
    # M4 Task 1 (migration 4): 'manual' for every pre-M4 task.
    workflow: str = "manual"
    # end M4 Task 1
    # P2b Task 1 (migration 17): "owner/repo#12" for a GitHub issue delivery.
    github_issue: str | None = None
    # end P2b Task 1
    # repolish Task 24: from the task.created event, not a column.
    origin: str | None = None
    # end repolish Task 24
    # Pair Task 1 (migration 20): when the operator acknowledged the task.
    acknowledged_at: str | None = None
    # end Pair Task 1
    # 031 Task 1 (migration 25): "operator" or "core" for a composed task and
    # its children only (B-R3); None for every other task.
    started_by: str | None = None
    # end 031 Task 1

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


# M4L Task 6 (controller ruling D2): a Linear issue's title is written by
# anyone in the workspace. Agents (workers and the orchestrator) and the
# Telegram heads get Switchboard's own `Linear issue ENG-1` instead; the real
# title appears only inside the fenced brief. `tasks.linear_id` is set for
# Linear deliveries only (M4L Task 1), so it decides; an identifier that does
# not look like one is never echoed.
# 091 Task 7 fix 2: a team key may start with a digit (1ALL) but holds a letter
_LINEAR_KEY = r"(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{1,10}"
LINEAR_IDENTIFIER_RE = re.compile(rf"^{_LINEAR_KEY}-[0-9]{{1,9}}$")
LINEAR_TITLE_RE = re.compile(rf"^Linear issue( {_LINEAR_KEY}-[0-9]{{1,9}})?$")
# end 091 Task 7 fix 2

# P2 Task 6
PR_FIX_TITLE = "Fix review on PR"
PR_FIX_TITLE_RE = re.compile(r"^Fix review on PR #[0-9]{1,9}$")
# end P2 Task 6

# P2b Task 1
GITHUB_ISSUE_LABEL_RE = re.compile(
    r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}#[0-9]{1,7}$"
)
# end P2b Task 1


def agent_title(task: Task, source: str | None = None) -> str:
    """The title an agent or a Telegram head shows for `task`: M4's
    `task.title`, or for a Linear task (`linear_id` set, or its brief source
    is "linear") the Switchboard-made `Linear issue <IDENTIFIER>`."""
    # P2 Task 6: a fix delivery's title is Core's own ("Fix review on PR #12");
    # anything else under that source is never shown.
    if source == "pr_watch":
        return task.title if PR_FIX_TITLE_RE.fullmatch(task.title) else PR_FIX_TITLE
    # end P2 Task 6
    # P2b Task 1: a GitHub issue's title is written by anyone; only the label
    # (matched strictly) is shown.
    if task.github_issue is not None or source == "github_issue":
        label = task.github_issue or ""
        if GITHUB_ISSUE_LABEL_RE.fullmatch(label):
            return f"GitHub issue {label}"
        return "GitHub issue"
    # end P2b Task 1
    if task.linear_id is None and source != "linear":
        return task.title
    ident = task.linear_id or ""
    if LINEAR_IDENTIFIER_RE.fullmatch(ident):
        return f"Linear issue {ident}"
    return "Linear issue"


# end M4L Task 6


@dataclass(frozen=True)
class Run:
    id: str
    task_id: str
    runtime: str
    role: str
    account: str | None
    worktree: str | None
    branch: str | None
    session_id: str | None
    status: str
    last_activity_at: str
    created_at: str
    # M3b (migration 2): frozen PersonaSnapshot / effective setup, NULL before M3b.
    persona_json: str | None = None
    setup_json: str | None = None
    # M4 Task 1 (migration 4): the workflow step this run serves; NULL for
    # manual runs.
    step_id: str | None = None
    # end M4 Task 1
    # 042 Task 2 (migration 41): NULL not offered, 0 not loaded, 1 loaded
    code_graph: int | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Question:
    id: str
    # M4 Task 1: None for a workflow question (no run; see from_workflow_row).
    run_id: str | None
    kind: str
    body: dict[str, Any]
    status: str
    answer: dict[str, Any] | None
    answered_by: str | None
    answered_via: str | None
    answered_at: str | None
    created_at: str
    # M4 Task 1: set only for workflow questions (table workflow_questions).
    workflow_id: str | None = None
    step_id: str | None = None
    # end M4 Task 1

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        d["body"] = json.loads(d.pop("body_json"))
        raw = d.pop("answer_json")
        d["answer"] = json.loads(raw) if raw else None
        return cls(**d)

    # M4 Task 1
    @classmethod
    def from_workflow_row(cls, row: sqlite3.Row) -> Self:
        """A `workflow_questions` row: no run; its workflow and step instead."""
        d = dict(row)
        return cls(
            id=d["id"],
            run_id=None,
            kind=d["kind"],
            body=json.loads(d["body_json"]),
            status=d["status"],
            answer=json.loads(d["answer_json"]) if d["answer_json"] else None,
            answered_by=d["answered_by"],
            answered_via=d["answered_via"],
            answered_at=d["answered_at"],
            created_at=d["created_at"],
            workflow_id=d["workflow_id"],
            step_id=d["step_id"],
        )

    # end M4 Task 1


# orchestrator first: a worker's routine, decision or failure question goes
# to the orchestrator first (workflow/routine.py). Decision and failure ones
# carry FIRST_KEY, set by Core when it raised them while the orchestrator was
# up; a routine one always is the orchestrator's. Until it is escalated no
# channel shows it to the operator (who may still answer it on the web).
FIRST_KINDS = ("decision", "failure")
FIRST_KEY = "orchestrator_first"


def orchestrator_first(q: Question) -> bool:
    """A run question the orchestrator handles first (escalated or not)."""
    if q.run_id is None:
        return False
    body = q.body if isinstance(q.body, dict) else {}
    return q.kind == ROUTINE_KIND or (
        q.kind in FIRST_KINDS and body.get(FIRST_KEY) is True
    )


def held_by_orchestrator(q: Question) -> bool:
    """An orchestrator-first question nobody escalated yet: not the
    operator's (Telegram, the inbox and the attention gate skip it)."""
    body = q.body if isinstance(q.body, dict) else {}
    return orchestrator_first(q) and body.get("escalated") is not True


# end orchestrator first


MESSAGE_DIRECTIONS = ("user_to_orch", "orch_to_user", "core_to_user")


@dataclass(frozen=True)
class Message:
    id: str
    direction: str
    channel: str
    text: str
    question_id: str | None
    external_id: str | None
    created_at: str
    # repolish Task 18: "notice" or None (chat); last and defaulted so a
    # select of explicit columns still builds.
    kind: str | None = None
    # end repolish Task 18
    # 051 Task 1: the chat session a chat row is filed under (None for
    # core_to_user rows and a select without the column)
    chat_session_id: str | None = None
    # end 051 Task 1

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Event:
    id: int
    at: str
    subject_type: str
    subject_id: str
    kind: str
    data: dict[str, Any]

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        d["data"] = json.loads(d.pop("data_json"))
        return cls(**d)


@dataclass(frozen=True)
class Account:
    """An account as the dashboard shows it: no config_dir."""

    alias: str
    provider: str
    max_runs: int
    cooldown_until: str | None
    usable: bool
    active_runs: int


@dataclass(frozen=True)
class Session:
    email: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class PushSubscription:
    id: str
    endpoint: str
    p256dh: str
    auth: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


# attachments Task 1
@dataclass(frozen=True)
class Attachment:
    """A file the operator attached in the chat (core/attachments.py stores
    it at `<attachments_dir>/<id>/<name>`). `message_id` None: staged."""

    id: str
    message_id: str | None
    name: str
    media_type: str
    kind: str  # image | pdf | text | binary
    size: int
    sha256: str
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


# end attachments Task 1


# mockups Task 2
@dataclass(frozen=True)
class Mockup:
    """A design mockup Core copied from an agent's worktree when a question
    was raised or a plan accepted (core/mockups.py keeps the bytes at
    `<mockups_dir>/<sha256>`). `owner_kind` is `question` or `plan_output`;
    `slot_q`/`slot_o` are the decision question and option it belongs to
    (None: the question, or the whole routine question or plan). A row with
    a `problem` was never read: no kind, no sha256."""

    id: str
    owner_kind: str
    owner_id: str
    seq: int
    name: str
    kind: str | None  # svg | png | html
    size: int
    sha256: str | None
    slot_q: int | None
    slot_o: int | None
    problem: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


# end mockups Task 2


@dataclass(frozen=True)
class Reservation:
    id: str
    task_id: str
    run_id: str | None
    holder: str
    claimed_at: str
    released_at: str | None
    release_reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(**dict(row))


@dataclass(frozen=True)
class Persona:
    id: str
    name: str
    description: str
    role: str
    runtime: str
    model: str | None
    effort: str | None
    instructions: str
    skills: list[str]
    plugins: list[str]
    capability: str
    preferred_accounts: list[str]
    seed_key: str | None
    archived: bool
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        d = dict(row)
        return cls(
            skills=json.loads(d.pop("skills_json")),
            plugins=json.loads(d.pop("plugins_json")),
            preferred_accounts=json.loads(d.pop("accounts_json")),
            archived=bool(d.pop("archived")),
            **d,
        )


# repolish Task 3: the short title cards show (spec §7.3). Pure, no LLM.
SHORT_MAX = 28
_CUTS = (" (", " — ", " - ", ". ", "\n")


def short_title(title: str) -> str:
    text = " ".join(title.split())
    _head, sep, rest = text.partition(": ")
    if sep and rest.strip():
        text = rest
    for cut in _CUTS:
        before = text.split(cut, 1)[0]
        if before.strip():
            text = before
    text = text.strip(" .:;,—-()")
    if not text:
        text = " ".join(title.split())
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    if len(text) <= SHORT_MAX:
        return text
    cut = text[: SHORT_MAX - 1]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip(" ,;:—-") + "…"


# end repolish Task 3
