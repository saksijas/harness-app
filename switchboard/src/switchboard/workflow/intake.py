"""Intake and admission (M4 Task 12; spec §11).

A delivery starts from a brief. Two sources ship in M4:

- `ConversationSource`: Core captures the user<->orchestrator transcript
  itself (spec §11.1, option A); the orchestrator only names the request,
  which is stored labelled as its summary. The operator's own words reach the
  Planner verbatim.
- `FormSource`: the dashboard form; its body is the request and the only
  transcript line.

M4L plugs `LinearSource` into `SOURCES` through the same `IntakeSource`
protocol (`capture`, `on_delivered`); the engine resolves `SOURCES` lazily
for `on_delivered`.

Admission (spec §11.4) checks everything before any row is written; each
refusal is an `AdmissionRefused` with the reason and the fix, shown to the
operator. No substitution: a default persona whose runtime cannot run here is
refused, never swapped for another runtime. `admit_delivery` writes the task,
its draft workflow and its brief in one transaction and, with `start`, admits
it (`start_delivery`: fetch the target SHA from the remote, then
`draft -> active` and the plan step). A start refused after the task exists
returns the task id and the error (spec §11.5), so nobody creates it twice.

SQLite stays on the event loop; git and gh run in threads / subprocesses.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path  # M4S Task 4
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from switchboard.config import (  # M4S Task 4: Config
    Config,
    RepoConfig,
    repo_full_access,  # fullaccess
)
from switchboard.core import persona_resolve, worktrees
from switchboard.core.attachments import human_size  # attachments Task 4
from switchboard.core.github import GitHubError
from switchboard.core.models import Message, Task
from switchboard.core.persona_resolve import PersonaMismatch
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso, new_id
from switchboard.workflow import (  # M5 Task 3: executors
    executors,
    github_pr,
    gitops,
    records,
    transitions,
    validation,
)
from switchboard.workflow.transitions import Conflict

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager
    from switchboard.workflow.engine import DeliveryEngine

BRIEF_SCHEMA = "switchboard.brief/1"
# Spec §11.1 bounds of a captured conversation (the cut marker included).
MAX_MESSAGES = 40
MAX_CHARS = 30_000
OMITTED = "(earlier messages omitted)"
DEFAULT_MESSAGES = 20
DEFAULT_WINDOW = timedelta(hours=24)
BODY_BUDGET = 32_000  # tasks.body
TITLE_LIMIT = 200
CUT = "\n\n(cut: the rest is in the stored brief)"
CHAT = ("user_to_orch", "orch_to_user")
# Roles of a delivery and the mode each resolves its persona with.
ROLE_MODES = {"plan": "plan", "build": "code", "review": "review"}
LOGIN_TTL = 60.0  # plan decision: the GitHub login check is cached 60 s
# The platform the daemon runs on; a module value so tests can stand in macOS.
PLATFORM = sys.platform

_GITHUB_URL = re.compile(
    r"^(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"([A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}?)(?:\.git)?/?$"
)


# Orchestrator control: the PR number a targeted delivery adopts.
TARGET_PR_KV = "workflow.target_pr."


class AdmissionRefused(Exception):
    """A delivery cannot be admitted (or started); both parts are shown to
    the operator."""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(f"{reason}; fix: {fix}")
        self.reason = reason
        self.fix = fix


def _refused(text: str, default_fix: str) -> AdmissionRefused:
    """A helper's message that may carry its own "fix: ..." part."""
    head, sep, tail = text.partition("fix:")
    if not sep:
        return AdmissionRefused(text.strip(), default_fix)
    reason = head.rstrip(" ;(").strip() or text.strip()
    return AdmissionRefused(reason, tail.strip().rstrip(")").strip() or default_fix)


# --- briefs --------------------------------------------------------------------


@dataclass(frozen=True)
class BriefMessage:
    id: str
    direction: str
    channel: str
    at: str
    text: str
    # M4L Task 1: who wrote a Linear description or comment ("Ana",
    # "Mustafa (you)"); None for every other source.
    author: str | None = None

    def to_json(self) -> dict[str, str | None]:
        return {
            "id": self.id,
            "direction": self.direction,
            "channel": self.channel,
            "at": self.at,
            "text": self.text,
            "author": self.author,  # M4L Task 1: always written (one shape)
        }

    # end M4L Task 1


# attachments Task 4
ATTACHMENTS_REL = ".switchboard/attachments"
# correction p3: the task body's `## Attachments` lines get this much of
# BODY_BUDGET before the conversation is cut; files whose lines do not fit
# (oldest first) are left out of the brief, and the body says how many.
MANIFEST_BUDGET = 12_000


@dataclass(frozen=True)
class BriefAttachment:
    """A file the operator attached to a message of the brief's transcript.
    Its copy in each agent workspace is `rel_path` (agent_steps)."""

    id: str
    message_id: str
    name: str
    media_type: str
    kind: str
    size: int
    sha256: str

    @property
    def rel_path(self) -> str:
        return f"{ATTACHMENTS_REL}/{self.id}-{self.name}"

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "message_id": self.message_id,
            "name": self.name,
            "media_type": self.media_type,
            "kind": self.kind,
            "size": self.size,
            "sha256": self.sha256,
        }

    def line(self) -> str:
        """The `## Attachments` line of the task body."""
        size = human_size(self.size)
        if self.kind == "binary":
            return f"- `{self.rel_path}` (binary, {self.media_type}, {size}; name only)"
        return f"- `{self.rel_path}` ({self.kind}, {self.media_type}, {size})"


# end attachments Task 4


def _clock(at: str) -> str:
    try:
        return datetime.fromisoformat(at).strftime("%H:%M")
    except ValueError:
        return at[:16]


@dataclass(frozen=True)
class Brief:
    # P2 Task 6: pr_watch. P2c Task 5: helper (an `implement` proposal,
    # helpers/proposals.py; its request is Core's text, the brief fenced).
    # P2b Task 1: "github_issue" joins the sources. P3 Task 3: "eval"
    # (evals.instance.EvalSource).
    source: Literal[
        "conversation",
        "form",
        "linear",
        "pr_watch",
        "github_issue",
        "eval",
        "helper",
    ]
    # end P2b Task 1 / end P3 Task 3
    external_ref: str | None
    title: str
    request: str
    transcript: tuple[BriefMessage, ...]
    repo: str
    captured_at: str
    # M4L Task 1: the issue's display id ("ENG-123") for a Linear brief
    # (external_ref is its UUID); None for every other source.
    external_label: str | None = None
    # attachments Task 4: the files of the kept operator messages.
    attachments: tuple[BriefAttachment, ...] = ()
    # correction p3: older files left out because their lines did not fit.
    attachments_omitted: int = 0

    def to_json(self) -> dict[str, Any]:
        """Spec §11.2; user text is data (JSON strings), never markup.
        M4L: `external_label` and each message's `author` are always written
        (null outside Linear), so every brief has one JSON shape.
        attachments Task 4: `attachments` likewise (empty for most)."""
        return {
            "schema": BRIEF_SCHEMA,
            "source": self.source,
            "external_ref": self.external_ref,
            "external_label": self.external_label,
            "title": self.title,
            "request": self.request,
            "transcript": [m.to_json() for m in self.transcript],
            "repo": self.repo,
            "captured_at": self.captured_at,
            "attachments": [a.to_json() for a in self.attachments],
            "attachments_omitted": self.attachments_omitted,
        }

    def _linear_markdown(self) -> list[str]:
        """The Linear issue as `tasks.body` lines: the issue line, then the
        description and comments (oldest first) with their authors. The
        `omitted` pseudo-message is a note in italics. Issue text is
        untrusted; agents see it only inside the brief fence (M4L Task 6)."""
        parts = [
            f"# Linear issue {self.external_label} — {self.title}",
            "",
            "## Issue",
            "",
            self.request,
            "",
        ]
        for m in self.transcript:
            if m.id in ("omitted", ""):
                parts += [f"_{m.text}_", ""]
            elif m.direction == "linear_description":
                by = f" (by {m.author})" if m.author else ""
                parts += [f"### Description{by}", "", m.text, ""]
            else:
                when = m.at[:16].replace("T", " ")
                parts += [f"### Comment by {m.author or 'someone'}, {when}", ""]
                parts += [m.text, ""]
        return parts

    # end M4L Task 1

    # P2b Final: a GitHub issue brief names its authors.
    def _github_markdown(self) -> list[str]:
        """The GitHub issue as `tasks.body` lines, laid out like the Linear
        one: issue line, description, then each comment with its author
        (for example "alice (member)", "op (you)"). Notes are italic. All of
        it is untrusted and shown to agents only inside the brief fence."""
        parts = [
            f"# GitHub issue {self.external_label} — {self.title}",
            "",
            "## Issue",
            "",
            self.request,
            "",
        ]
        for m in self.transcript:
            if m.id == "" or m.direction == "note":
                parts += [f"_{m.text}_", ""]
            elif m.direction == "github_issue_body":
                parts += ["### Description", "", m.text, ""]
            else:
                when = m.at[:16].replace("T", " ")
                parts += [f"### Comment by {m.author or 'someone'}, {when}", ""]
                parts += [m.text, ""]
        return parts

    # end P2b Final

    def markdown(self) -> str:
        """`tasks.body`: the request (for a conversation labelled as the
        orchestrator's summary), then the transcript with the operator's
        lines first-class. At most BODY_BUDGET characters; the full brief
        stays in `task_sources`."""
        # M4L Task 1: a Linear brief has its own layout, the same cap.
        if self.source == "linear":
            text = "\n".join(self._linear_markdown()).rstrip() + "\n"
            if len(text) > BODY_BUDGET:
                text = text[: BODY_BUDGET - len(CUT)] + CUT
            return text
        # end M4L Task 1
        # P2b Final
        if self.source == "github_issue":
            text = "\n".join(self._github_markdown()).rstrip() + "\n"
            if len(text) > BODY_BUDGET:
                text = text[: BODY_BUDGET - len(CUT)] + CUT
            return text
        # end P2b Final
        parts = [f"# {self.title}", ""]
        if self.source == "conversation":
            parts += [
                "## Orchestrator's summary",
                "",
                "(The orchestrator's words. Where the conversation below says "
                "otherwise, the operator's own messages win.)",
                "",
                self.request,
                "",
                "## Conversation",
                "",
            ]
        # P2 Task 6: a fix delivery's request is Core's text with the review
        # comments fenced inside it; it has no transcript.
        # P2c Task 5: a proposal's (`helper`) likewise.
        # Scout draft fix: a brief built without a transcript (Scout's draft)
        # would otherwise drop its request.
        elif self.source in ("pr_watch", "helper") or not self.transcript:
            parts += ["## Request", "", self.request, ""]
        # end Scout draft fix
        # end P2 Task 6
        else:
            parts += ["## Request", ""]
        # attachments Task 4: each file named on its message's line, then
        # listed with where the agents find it.
        attached: dict[str, list[BriefAttachment]] = {}
        for a in self.attachments:
            attached.setdefault(a.message_id, []).append(a)
        for m in self.transcript:
            who = "You" if m.direction == "user_to_orch" else "Orchestrator"
            if m.id == "":  # the cut marker
                parts += [f"_{m.text}_", ""]
                continue
            files = "".join(
                f" [attached: {a.name} → {a.rel_path}]" for a in attached.get(m.id, [])
            )
            parts += [f"**{who}** ({m.channel}, {_clock(m.at)}): {m.text}{files}", ""]
        # correction p3: the file list is never cut; the conversation is, to
        # leave it room (its lines fit MANIFEST_BUDGET, _attachments_of).
        manifest = ""
        if self.attachments or self.attachments_omitted:
            notes = [
                f"_{self.attachments_omitted} older attachments did not fit in this"
                " delivery and were left out._",
                "",
            ] if self.attachments_omitted else []  # fmt: skip
            manifest = "\n".join(
                [
                    "",
                    "## Attachments",
                    "",
                    "The operator's files, copied into your checkout (never commit"
                    " them unless the plan says to add one to the repository):",
                    "",
                    *(a.line() for a in self.attachments),
                    "",
                    *notes,
                ]
            ).rstrip() + "\n"
        # end attachments Task 4
        text = "\n".join(parts).rstrip() + "\n"
        if not manifest:  # unchanged for a brief without attachments
            if len(text) > BODY_BUDGET:
                text = text[: BODY_BUDGET - len(CUT)] + CUT
            return text
        room = BODY_BUDGET - len(manifest) - 1  # the newline after CUT
        if len(text) > room + 1:
            text = text[: room - len(CUT)] + CUT + "\n"
        return text + manifest


def _bounded(messages: list[BriefMessage]) -> tuple[BriefMessage, ...]:
    """Newest kept: at most MAX_MESSAGES and MAX_CHARS of text, the marker
    (which counts) first when anything was cut."""
    if (
        len(messages) <= MAX_MESSAGES
        and sum(len(m.text) for m in messages) <= MAX_CHARS
    ):
        return tuple(messages)
    budget = MAX_CHARS - len(OMITTED)
    kept: list[BriefMessage] = []
    for m in reversed(messages):
        if len(kept) >= MAX_MESSAGES - 1:
            break
        if len(m.text) > budget:
            if not kept:  # the newest alone is too long: keep its start
                kept.append(_with_text(m, m.text[:budget]))
            break
        kept.append(m)
        budget -= len(m.text)
    marker = BriefMessage("", "note", "core", kept[-1].at if kept else "", OMITTED)
    return (marker, *reversed(kept))


def _with_text(m: BriefMessage, text: str) -> BriefMessage:
    # M4L Task 1: keep the author.
    return BriefMessage(m.id, m.direction, m.channel, m.at, text, m.author)
    # end M4L Task 1


def _of(msg: Message) -> BriefMessage:
    return BriefMessage(msg.id, msg.direction, msg.channel, msg.created_at, msg.text)


def _title(title: str) -> str:
    t = " ".join(title.split())
    if not t:
        raise AdmissionRefused(
            "the delivery has no title", "give the delivery a short title"
        )
    return t[:TITLE_LIMIT]


@runtime_checkable
class IntakeSource(Protocol):
    """Spec §11.3 (plan review: the protocol carries the capture too)."""

    name: str
    # M4S Task 4 (spec §7.4, S18): the tracker secrets this source's Core
    # side uses (env names; dirs or files under `config`). The worker env
    # scrub and the sandbox deny-list must cover them; the tracker-token
    # test (Task 17) plants a canary in each. `register_source` refuses a
    # source that does not declare them.
    secret_envs: tuple[str, ...]

    def secret_dirs(self, config: Config) -> tuple[Path, ...]: ...

    # end M4S Task 4

    def capture(self, *args: Any, **kwargs: Any) -> Brief: ...

    async def on_delivered(self, task: Task, receipt: dict) -> None: ...


class ConversationSource:
    name = "conversation"
    # M4S Task 4: the conversation is Core's own table; no tracker secret.
    secret_envs: tuple[str, ...] = ()

    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        return ()

    # end M4S Task 4

    def capture(
        self,
        core: Core,
        *,
        title: str,
        repo: str,
        request: str,
        from_message_id: str | None,
        now: datetime,
    ) -> Brief:
        """From `from_message_id` (inclusive) to now, else the last
        DEFAULT_MESSAGES user<->orchestrator messages of the last 24 hours.
        Question renderings and notices (`core_to_user`) are never in it."""
        if from_message_id is not None:
            try:
                start = core.message_rowid(from_message_id)
            except NotFound:
                raise AdmissionRefused(
                    f"unknown message {from_message_id!r}",
                    "pass the id of a message from this conversation, or none",
                ) from None
            rows = core.conn.execute(
                "SELECT * FROM messages WHERE direction IN (?, ?) AND rowid >= ?"
                " ORDER BY rowid",
                (*CHAT, start),
            ).fetchall()
            msgs = [Message.from_row(r) for r in rows]
        else:
            since = now - DEFAULT_WINDOW
            rows = core.conn.execute(
                "SELECT * FROM messages WHERE direction IN (?, ?)"
                " ORDER BY rowid DESC LIMIT ?",
                (*CHAT, DEFAULT_MESSAGES),
            ).fetchall()
            msgs = [
                m
                for m in (Message.from_row(r) for r in reversed(rows))
                if _after(m.created_at, since)
            ]
        transcript = _bounded([_of(m) for m in msgs])
        files, omitted = _attachments_of(core, transcript)  # correction p3
        return Brief(
            source="conversation",
            external_ref=None,
            title=_title(title),
            request=request[:BODY_BUDGET],
            transcript=transcript,
            repo=repo,
            captured_at=iso(now),
            attachments=files,  # attachments Task 4
            attachments_omitted=omitted,  # correction p3
        )

    async def on_delivered(self, task: Task, receipt: dict) -> None:
        """Nothing: the "PR opened" notice is Core's."""


# attachments Task 4
def _attachments_of(
    core: Core, transcript: tuple[BriefMessage, ...]
) -> tuple[tuple[BriefAttachment, ...], int]:
    """The files of the operator's messages the transcript kept, in order,
    newest kept while their task-body lines fit MANIFEST_BUDGET (correction
    p3); and how many older ones were left out."""
    ids = [m.id for m in transcript if m.direction == "user_to_orch" and m.id]
    files = core.attachments_for(ids)
    every = [
        BriefAttachment(
            id=a.id,
            message_id=a.message_id or m_id,
            name=a.name,
            media_type=a.media_type,
            kind=a.kind,
            size=a.size,
            sha256=a.sha256,
        )
        for m_id in ids
        for a in files.get(m_id, [])
    ]
    used, start = 0, len(every)
    while start > 0 and used + len(every[start - 1].line()) + 1 <= MANIFEST_BUDGET:
        start -= 1
        used += len(every[start].line()) + 1
    return tuple(every[start:]), start


# end attachments Task 4


def _after(at: str, since: datetime) -> bool:
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        return False
    if when.tzinfo is None and since.tzinfo is not None:
        when = when.replace(tzinfo=since.tzinfo)
    return when >= since


class FormSource:
    name = "form"
    # M4S Task 4: the dashboard form; no tracker secret.
    secret_envs: tuple[str, ...] = ()

    def secret_dirs(self, config: Config) -> tuple[Path, ...]:
        return ()

    # end M4S Task 4

    def capture(self, *, title: str, repo: str, body: str, now: datetime) -> Brief:
        at = iso(now)
        line = BriefMessage(new_id("fm"), "user_to_orch", "web", at, body[:MAX_CHARS])
        return Brief(
            source="form",
            external_ref=None,
            title=_title(title),
            request=body[:BODY_BUDGET],
            transcript=(line,),
            repo=repo,
            captured_at=at,
        )

    async def on_delivered(self, task: Task, receipt: dict) -> None:
        """Nothing: the "PR opened" notice is Core's."""


SOURCES: dict[str, IntakeSource] = {
    "conversation": ConversationSource(),
    "form": FormSource(),
}


# M4L Task 1
def register_source(source: IntakeSource) -> None:
    """M4L: the app registers LinearSource at build time (SOURCES is M4's
    module dict; replacing by name keeps one source per name). The engine
    resolves SOURCES lazily, so a source registered after it is built is
    still the one `on_delivered` reaches."""
    # M4S Task 4: a source must declare its tracker secrets (S18), else a
    # new one would escape the tracker-token test silently.
    if not isinstance(getattr(source, "secret_envs", None), tuple) or not callable(
        getattr(source, "secret_dirs", None)
    ):
        raise TypeError(
            f"intake source {type(source).__name__} ({getattr(source, 'name', '?')})"
            " must declare secret_envs (a tuple) and secret_dirs(config) (M4S)"
        )
    # end M4S Task 4
    SOURCES[source.name] = source


def unregister_source(source: IntakeSource) -> None:
    """M4L: SOURCES is process-global, so an app that registered `source`
    takes it out when it stops (lifespan `finally`); otherwise it would
    outlive its app (E2E restarts, test order) and kick a dead loop. Only
    that same object is removed: a newer app's registration stays, and
    M4's built-in sources are never removed this way by another object."""
    if SOURCES.get(source.name) is source:
        del SOURCES[source.name]


# end M4L Task 1


# --- admission -----------------------------------------------------------------


@dataclass(frozen=True)
class DeliveryPersonas:
    """Persona ids; None: the role's default persona."""

    plan: str | None = None
    build: str | None = None
    review: str | None = None


@dataclass(frozen=True)
class Admission:
    repo: RepoConfig
    slug: str
    base_ref: str
    personas: dict[str, str]
    runtimes: dict[str, str]
    cycle_cap: int


def _origin_url(repo: RepoConfig) -> str | None:
    """remote.origin.url from <repo>/.git/config, read as a file (no
    includes, no global or system config). Blocking."""
    # No inherited GIT_* (a GIT_CONFIG_PARAMETERS or GIT_DIR must not steer
    # the read); pinned like worktrees.config_includes.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    try:
        proc = subprocess.run(
            [
                "git",
                *worktrees._SAFE,  # M4 final security review (I1)
                "config",
                "--file",
                str(repo.path / ".git" / "config"),
                "--no-includes",
                "--get",
                "remote.origin.url",
            ],
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
            cwd=repo.path,
            timeout=worktrees.GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def slug_for(repo: RepoConfig) -> str:
    """The repo's GitHub `owner/name`: `github:` from repos.yaml, else a
    GitHub origin URL. Both present and different: refused. Blocking."""
    fix_entry = f"set `github: owner/name` on the {repo.alias!r} entry in repos.yaml"
    url = _origin_url(repo)
    m = _GITHUB_URL.fullmatch(url or "")
    origin = m[1] if m else None
    if repo.github and origin and repo.github.lower() != origin.lower():
        raise AdmissionRefused(
            f"repo {repo.alias!r} says github: {repo.github} but its origin is "
            f"{origin}",
            f"{fix_entry} to the repository its origin really is, or correct the "
            "origin",
        )
    slug = repo.github or origin
    if slug is None:
        raise AdmissionRefused(
            f"repo {repo.alias!r} has no github slug and its origin is not a "
            "GitHub URL",
            fix_entry,
        )
    return slug


def resolve_personas(
    core: Core, manager: "RunManager", chosen: DeliveryPersonas
) -> tuple[dict[str, str], dict[str, str]]:
    """role -> persona id and role -> runtime. Explicit choices must fit the
    role and not be archived; defaults are each role's first persona in
    creation order, whatever runtime it is on (never a swap). Every runtime
    must be registered and have a configured account."""
    personas: dict[str, str] = {}
    runtimes: dict[str, str] = {}
    pick = "pick another persona for this delivery"
    for role, mode in ROLE_MODES.items():
        pid = getattr(chosen, role)
        if pid is not None:
            try:
                p = persona_resolve._explicit(core, mode, pid, None)
            except PersonaMismatch as exc:
                raise AdmissionRefused(f"{role} persona: {exc}", pick) from None
            if p.archived:
                raise AdmissionRefused(
                    f"{role} persona {p.name} is archived",
                    f"restore it on the Personas page, or {pick}",
                )
        else:
            found = persona_resolve.default_persona(core, mode)
            if found is None:
                raise AdmissionRefused(
                    f"no {role} persona exists",
                    "create or restore one on the Personas page",
                )
            p = found
        if role == "build" and p.capability != "build":
            raise AdmissionRefused(
                f"build persona {p.name} is read-only and cannot write code", pick
            )
        if reason := manager.unavailable_reason(p.runtime):
            raise AdmissionRefused(
                f"{role} persona {p.name}: {reason}",
                f"add a {p.runtime} account to accounts.yaml and log it in "
                "(`switchboard account login ALIAS`), or pick a "
                f"{role} persona on another runtime",
            )
        personas[role] = p.id
        runtimes[role] = p.runtime
    return personas, runtimes


# Per engine: (monotonic time, auth) of the last successful login check.
_LOGINS: "weakref.WeakKeyDictionary[Any, tuple[float, Any]]" = (
    weakref.WeakKeyDictionary()
)


async def _check_github(engine: "DeliveryEngine") -> None:
    auth = engine.github
    if auth is None:
        raise AdmissionRefused(
            "GitHub is not configured in this daemon",
            "set gh_config_dir and run `switchboard github login`",
        )
    hit = _LOGINS.get(engine)
    now = engine.monotonic()
    if hit is not None and hit[1] == auth and now - hit[0] < LOGIN_TTL:
        return
    try:
        await github_pr.gh_login(auth, runner=engine.gh_runner)
    except (GitHubError, OSError) as exc:
        raise AdmissionRefused(
            f"GitHub is not logged in ({exc})", "`switchboard github login`"
        ) from None
    _LOGINS[engine] = (now, auth)


def _check_validation(engine: "DeliveryEngine", repo: RepoConfig) -> None:
    if repo.validation is None:
        raise AdmissionRefused(
            f"repo {repo.alias!r} has no validation block",
            "add a `validation:` block to repos.yaml (an empty `commands: []` is "
            "allowed)",
        )
    cmds = repo.validation.commands
    if not cmds:
        return
    # M4S Task 9: validation is always offline, on every host. This replaces
    # M4's macOS opt-in (plan review I3) and the Linux laptop one (final
    # review I3): `macos_network`/`linux_network` are UNUSED, and a server
    # refuses too (it used to pass `1` to check-worker).
    # fullaccess: a full-access repo's validation runs online
    online = repo_full_access(engine.config, repo.alias)
    if not online and (names := validation.network_commands(repo.validation)):
        raise AdmissionRefused(
            f"repo {repo.alias}: validation commands {', '.join(names)} ask for "
            "the network",
            validation.NETWORK_REFUSED,
        )
    # end M4S Task 9
    if problem := validation.sandbox_problem(
        engine.config, PLATFORM, repo=repo.alias  # fullaccess
    ):
        raise _refused(problem, "run `switchboard doctor`")


async def check_admission(
    engine: "DeliveryEngine", repo_alias: str, chosen: DeliveryPersonas
) -> Admission:
    """Every admission check, in order (plan Task 12); no writes."""
    config = engine.config
    try:
        repo = config.repo(repo_alias)
    except KeyError:
        raise AdmissionRefused(
            f"repo {repo_alias!r} is not registered",
            "add it with `switchboard repo add owner/name`",
        ) from None
    if problem := await engine.manager.repo_guard.problem(repo):
        raise _refused(problem, "run the commands above as root, then try again")
    slug = await asyncio.to_thread(slug_for, repo)
    _check_validation(engine, repo)
    await _check_github(engine)
    personas, runtimes = resolve_personas(engine.core, engine.manager, chosen)
    if runtimes["review"] == runtimes["build"]:
        provider = runtimes["build"]
        n = sum(1 for a in config.accounts if a.provider == provider)
        if n < 2:
            raise AdmissionRefused(
                f"the reviewer runs on {provider} like the builder, and there is no "
                f"second {provider} account (an independent review needs one)",
                f"add a second {provider} account, or pick a reviewer on the other "
                "runtime",
            )
    return Admission(
        repo=repo,
        slug=slug,
        base_ref=repo.default_branch,
        personas=personas,
        runtimes=runtimes,
        cycle_cap=config.settings.delivery.max_correction_cycles,
    )


@dataclass(frozen=True)
class Admitted:
    task: Task
    workflow_id: str
    started: bool
    error: str | None

    def refused_reply(self) -> dict[str, Any] | None:
        """Spec §11.5: the reply when the start was refused after the task
        was created (None when it started or was not asked to)."""
        if self.error is None:
            return None
        return {
            "task_id": self.task.id,
            "status": self.task.status,
            "error": self.error,
            "note": "created; do not create it again, use start_run",
        }


def delivery_for_message(core: Core, message_id: str) -> str | None:
    """M4 Wave 3 review B (I3): the task id of the delivery created or
    started from user message `message_id` (its `intake.brief` or
    `workflow.admitted` event names it), else None. The orchestrator's
    duplicate guard reads it, so a restart that replays the message, a retry
    with another title or a parallel call is not a second delivery.

    M4 final security review (M4): in any workflow status. A message whose
    delivery was cancelled (or delivered) must not make a new one on a
    replay; the user asks again in a new message."""
    row = core.conn.execute(
        "SELECT w.task_id FROM workflows w JOIN events e"
        " ON e.subject_type = 'workflow' AND e.subject_id = w.id"
        " WHERE e.kind IN ('intake.brief', 'workflow.admitted')"
        " AND json_extract(e.data_json, '$.message_id') = ?"
        " ORDER BY e.id LIMIT 1",
        (message_id,),
    ).fetchone()
    return str(row["task_id"]) if row else None


async def admit_delivery(
    engine: "DeliveryEngine",
    brief: Brief,
    *,
    personas: DeliveryPersonas,
    admitted_by: Literal["operator", "orchestrator", "improve"],  # P5a Task 5
    via: str,
    start: bool,
    message_id: str | None = None,
    # P2 Task 6: a fix delivery continues an existing branch (`sb/<original
    # task>`): its checkouts start at `checkout_sha` (the PR head Core fetched
    # and checked), while `start_sha`, the trusted base every guard compares
    # with, stays the original delivery's (a target-branch commit). All three
    # or none; `base_ref` (the PR's base) replaces the repo's default.
    branch: str | None = None,
    start_sha: str | None = None,
    checkout_sha: str | None = None,
    base_ref: str | None = None,
    # end P2 Task 6
    target_pr: int | None = None,  # Orchestrator control: the PR it adopts
) -> Admitted:
    """Check, then write the task, its draft workflow and its brief in one
    transaction; with `start`, start it. Raises AdmissionRefused before any
    write; a start refused afterwards returns the draft with the error."""
    # P2 Task 6
    pinned = (branch, start_sha, checkout_sha)
    if any(v is None for v in pinned) and any(v is not None for v in pinned):
        raise ValueError("branch, start_sha and checkout_sha go together")
    for sha in (start_sha, checkout_sha):
        if sha is not None and not gitops.HEX40.fullmatch(sha):
            raise ValueError(f"not a 40-hex SHA: {sha!r}")
    # end P2 Task 6
    adm = await check_admission(engine, brief.repo, personas)
    core = engine.core
    task_id = new_id("t")
    with core.tx():
        core._insert_task(
            task_id,
            brief.title[:TITLE_LIMIT],
            brief.repo,
            body=brief.markdown()[:BODY_BUDGET],
            # M4L Task 1: a Linear delivery records its issue's identifier.
            linear_id=brief.external_label if brief.source == "linear" else None,
            # end M4L Task 1
            # P2b Task 1
            github_issue=(
                brief.external_label if brief.source == "github_issue" else None
            ),
            # end P2b Task 1
            runtime=adm.runtimes["build"],
            queued=False,
            mode="deliver",
            persona_id=adm.personas["build"],
            workflow="deliver",
            # repolish Task 24
            # Pair Task 24: a delivery the orchestrator admitted reads "orchestrator"
            origin=(
                "linear"
                if brief.source == "linear"
                else "orchestrator"
                if admitted_by == "orchestrator"
                else "workflow"
            ),
            # end Pair Task 24
            # end repolish Task 24
        )
        wf_id = transitions.create_workflow_tx(
            core,
            task_id=task_id,
            personas=adm.personas,
            cycle_cap=adm.cycle_cap,
            branch=branch or f"sb/{task_id}",  # P2 Task 6: branch
            base_ref=base_ref or adm.base_ref,  # P2 Task 6: base_ref
            repo_slug=adm.slug,
        )
        # P2 Task 6: the draft carries its pinned trusted base (start_delivery
        # uses it) and, apart from it, where its checkouts start.
        if start_sha is not None and checkout_sha is not None:
            core.conn.execute(
                "UPDATE workflows SET start_sha = ? WHERE id = ?", (start_sha, wf_id)
            )
            records.set_checkout_sha_tx(core, task_id, checkout_sha)
        # end P2 Task 6
        # Orchestrator control: a delivery targeting an existing PR adopts
        # it at publication (workflow/targets.py, publication._pr).
        if target_pr is not None:
            core.conn.execute(
                "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, ?)",
                (TARGET_PR_KV + wf_id, json.dumps({"number": target_pr}), core.now()),
            )
        # end Orchestrator control
        core.conn.execute(
            "INSERT INTO task_sources (task_id, source, external_ref, brief_json,"
            " created_at) VALUES (?, ?, ?, ?, ?)",
            (
                task_id,
                brief.source,
                brief.external_ref,
                json.dumps(brief.to_json(), sort_keys=True),
                core.now(),
            ),
        )
        core._event(
            "workflow",
            wf_id,
            "intake.brief",
            source=brief.source,
            messages=len(brief.transcript),
            admitted_by=admitted_by,
            via=via,
            # M4 Wave 3 review B (I3): the user message this delivery came
            # from, so a draft dedupes like a started one.
            message_id=message_id,
        )
    if not start:
        return Admitted(core.get_task(task_id), wf_id, False, None)
    try:
        await start_delivery(
            engine, task_id, by=admitted_by, via=via, message_id=message_id
        )
    except AdmissionRefused as exc:
        # Spec §11.5: the task exists; say so, so nobody creates it again.
        return Admitted(core.get_task(task_id), wf_id, False, str(exc))
    return Admitted(core.get_task(task_id), wf_id, True, None)


async def start_delivery(
    engine: "DeliveryEngine",
    task_id: str,
    *,
    by: str,
    via: str,
    message_id: str | None = None,
) -> None:
    """A draft delivery -> `active` with its plan step, at the SHA the
    remote reports now. Admission is checked again (personas, GitHub and the
    repo may have changed since the draft). Raises AdmissionRefused and
    leaves the draft untouched."""
    core = engine.core
    wf = records.workflow_for_task(core, task_id)
    if wf is None:
        raise AdmissionRefused(
            f"task {task_id} is not a delivery", "start it as an ordinary task"
        )
    # M4b Task 2: another workflow kind (a stack review draft) never runs
    # delivery admission (it would fetch an empty base ref and open a plan
    # step).
    if wf.kind != "deliver":
        raise AdmissionRefused(
            f"task {task_id} is a stack review, not a delivery",
            "start or rerun it from its stack review, not as a delivery",
        )
    # end M4b Task 2
    if wf.status in ("active", "waiting_operator"):
        raise AdmissionRefused(
            f"delivery {task_id} is already started",
            "nothing to do; follow it on the task page",
        )
    if wf.status != "draft":
        raise AdmissionRefused(
            f"delivery {task_id} is {wf.status}", "create a new delivery instead"
        )
    task = core.get_task(task_id)
    chosen = DeliveryPersonas(**{r: wf.personas.get(r) for r in ROLE_MODES})
    adm = await check_admission(engine, task.repo, chosen)
    if adm.slug.lower() != wf.repo_slug.lower():
        raise AdmissionRefused(
            f"repo {task.repo!r} now points at {adm.slug}, but this delivery was "
            f"created for {wf.repo_slug}",
            "cancel this draft and create the delivery again",
        )
    auth = await engine.remote_auth()
    try:
        fetched = await asyncio.to_thread(
            gitops.fetch_target, auth, adm.repo, wf.repo_slug, wf.base_ref
        )
    except (worktrees.WorktreeError, OSError) as exc:
        raise AdmissionRefused(
            f"could not fetch origin/{wf.base_ref}: {str(exc)[:300]}",
            f"check `switchboard doctor` (github auth, delivery {task.repo})",
        ) from None
    # M5 Task 3: the executor is chosen at the start (a draft takes the
    # setting in force now) and pinned in admission's compare-and-set.
    choice = executors.choose_for_admission(engine, wf.kind)
    # end M5 Task 3
    try:
        transitions.admit(
            core,
            wf.id,
            by=by,
            via=via,
            # P2 Task 6: a fix delivery's draft pinned its trusted base.
            start_sha=wf.start_sha or fetched.target_sha,
            message_id=message_id,
            # M5 Task 3
            executor=choice.executor,
            executor_version=choice.version,
            executor_reason=choice.reason,
            # end M5 Task 3
        )
    except Conflict:
        raise AdmissionRefused(
            f"delivery {task_id} is already started",
            "nothing to do; follow it on the task page",
        ) from None
    engine.kick(wf.id)
