"""Approval cards: a permission question as the operator reads it in the
orchestrator chat and on Telegram, from Core's data only.

A card says who asks and for what (the role and `agent_title`), what the
request needs (Core's kind label, runtimes/approval_kind.py; the agent's own
description is shown beside it as the agent's words, never in its place),
and the exact command or path (channels/tool_text.py, PR #34's format). Its
buttons act on Core's question id: Allow, Deny, and, where a grant may
cover the request, "Always allow <kind> for <role> on <repo>", which makes
a permission grant (core/grants.py) through the operator's path and answers
every waiting question it covers (RunManager.apply_grants).

Pending cards that share a kind, a role, a repo and an offer are one group
("2 Planner requests to read code": Allow all 2, Review each). An answered
card collapses to one line ("Allowed by you · 14:02", "Auto-allowed by
grant: ...", "Denied by you · 14:03").

No model is called per card: everything here is deterministic. The
orchestrator may add one line of its own above a card (`question.note`,
written by `note_from_orchestrator` when it replies during the wake about
that one question); it is shown as the orchestrator's words and never
answers anything.

"Always allow" is never offered (and `always_allow` refuses) for what no
grant may cover: a Codex run, a request `policy.request_kinds` returns ()
for (web tools, a changed Skill, AskUserQuestion, edits outside the
worktree, commands outside the sandbox), a network or outside request,
a subscription connector's write (Connectors Task 5), and every question
that is not a permission question (operator gates).
"""

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.channels.tool_text import one_line, summarize
from switchboard.core import grants
from switchboard.core.models import Question, agent_title
from switchboard.core.service import AlreadyAnswered, NotFound
from switchboard.core.store import iso, new_id
from switchboard.runtimes.approval_kind import LABELS, classify

if TYPE_CHECKING:
    from switchboard.core.runs import RunManager

# What a group of cards asks for ("2 Planner requests to read code").
GROUP_PHRASES = {
    "read": "to read code",
    "edit": "to edit files in their workspaces",
    "run": "to run code (tests, builds)",
    "command": "to run a command",
    "network": "to use the network",
    "outside": "to reach outside their workspaces",
    "connector_write": "to write to a connected workspace",  # Connectors Task 5
}
# The grant an "Always allow" makes, by the narrowest kind that covers the
# request (policy.request_kinds), and how the button names it.
OFFERS: dict[str, tuple[tuple[str, ...], str]] = {
    "bash_read": (("read", "bash_read"), "reading code"),
    "read": (("read", "bash_read"), "reading code"),
    "edit_in_worktree": (("edit_in_worktree",), "edits in its workspace"),
    "bash": (("bash",), "commands"),
    "other_tool": (("other_tool",), "other tools"),
}
# Connectors Task 5: a connector write is asked every time (no grant).
NO_OFFER_KINDS = frozenset({"network", "outside", "connector_write"})
RECENT = timedelta(hours=24)
MAX_RECENT = 50
MAX_NOTE_TEXT = 300
ALWAYS_EVENT = "approval.always"
NOTE_EVENT = "question.note"
BATCH_KEY = "approvals.batch."
MAX_GROUP = 50
YOUR_ANSWERERS = frozenset({"user", "operator"})


# 086 T2 (spec §2, R14): a card's `destructive` mark, from the exact command
# of a Bash request (Claude's and Codex's both). Style only: the prompt gives
# Allow once the danger colour and shows no "Always allow"; it never blocks a
# request and never changes a grant, so a miss is cosmetic.
MAX_SCAN = 10_000  # characters of the command read: bounded on hostile text
MAX_ARGS = 64  # words read after a program's name
_SEGMENTS = re.compile(r"[;&|\n()`]+|\$\(")
_SQL_DROP = re.compile(
    r"\bDROP\s+(?:TABLE|DATABASE|SCHEMA|VIEW|INDEX|COLUMN|USER|ROLE)\b", re.I
)
_SQL_TRUNCATE = re.compile(r"\bTRUNCATE\s+(?:TABLE\s+)?[\w.\"`]+\s*(?:;|$|[\"'])", re.I)
_SQL_DELETE = re.compile(r"\bDELETE\s+FROM\s+[^;\"']*", re.I)
_SQL_WHERE = re.compile(r"\bWHERE\b", re.I)
# The patterns, as the operator reads them (the list R14 names).
DESTRUCTIVE = (
    "rm with -r or -f",
    "git push with --force, -f or --force-with-lease",
    "git reset --hard",
    "git clean -f",
    "git branch -D",
    "git checkout -- over paths",
    "SQL DROP, TRUNCATE, DELETE FROM without WHERE",
    "mkfs",
    "dd of=",
    "chmod -R",
    "chown -R",
)
_PROGRAMS = frozenset({"rm", "git", "mkfs", "dd", "chmod", "chown"})


def _short(arg: str, letters: str) -> bool:
    """A short option cluster (`-rf`, `-fu`) holding any of `letters`."""
    return (
        arg.startswith("-") and not arg.startswith("--")
        and any(c in arg[1:] for c in letters)
    )  # fmt: skip


def _git_destructive(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):  # git -C path -c k=v ...
        i += 2 if args[i] in ("-C", "-c") else 1
    if i >= len(args):
        return False
    sub, rest = args[i], args[i + 1 :]
    if sub == "push":
        return any(
            a.startswith("+")  # a `+refspec` is a force push
            or a in ("--force", "--force-with-lease")
            or a.startswith("--force-with-lease=")
            or _short(a, "f")
            for a in rest
        )
    if sub == "reset":
        return "--hard" in rest
    if sub == "clean":
        return any(a == "--force" or _short(a, "f") for a in rest)
    if sub == "branch":
        return any(_short(a, "D") for a in rest)
    if sub == "checkout":
        return "--" in rest and rest.index("--") < len(rest) - 1
    return False


def _program_destructive(name: str, args: list[str]) -> bool:
    if name == "rm":
        return any(a in ("--recursive", "--force") or _short(a, "rRf") for a in args)
    if name == "git":
        return _git_destructive(args)
    if name == "mkfs" or name.startswith("mkfs."):
        return True
    if name == "dd":
        return any(a.startswith("of=") for a in args)
    if name in ("chmod", "chown"):
        return any(a == "--recursive" or _short(a, "R") for a in args)
    return False


def destructive(tool: Any, data: Any) -> bool:
    """Whether a request's exact command matches a DESTRUCTIVE pattern. Only
    a Bash request has one (an edit's text is not a command)."""
    if tool != "Bash" or not isinstance(data, dict):
        return False
    command = data.get("command")
    if not isinstance(command, str):
        return False
    # the first and the last MAX_SCAN characters (086 T2 review: a long
    # harmless prefix cannot hide a trailing `rm -rf`)
    return _scan(command[:MAX_SCAN]) or (
        len(command) > MAX_SCAN and _scan(command[-MAX_SCAN:])
    )


def _scan(text: str) -> bool:
    if _SQL_DROP.search(text) or _SQL_TRUNCATE.search(text):
        return True
    if any(not _SQL_WHERE.search(m.group(0)) for m in _SQL_DELETE.finditer(text)):
        return True
    for segment in _SEGMENTS.split(text):
        words = segment.split()
        for i, word in enumerate(words):
            name = word.strip("\"'").lstrip("\\").rsplit("/", 1)[-1]  # `\rm`
            if name not in _PROGRAMS and not name.startswith("mkfs."):
                continue
            if _program_destructive(name, words[i + 1 : i + 1 + MAX_ARGS]):
                return True
    return False


# end 086 T2


class ApprovalError(ValueError):
    """A request the cards refuse; the message says why."""


@dataclass(frozen=True)
class Offer:
    kinds: tuple[str, ...]
    phrase: str
    role: str
    repo: str

    @property
    def label(self) -> str:
        role = grants.ROLE_LABELS.get(self.role, self.role)
        return f"Always allow {self.phrase} for {role} on {self.repo}"


@dataclass(frozen=True)
class Card:
    question_id: str
    run_id: str
    task_id: str
    task_title: str
    role: str
    role_label: str
    repo: str
    runtime: str
    kind: str  # Core's classifier, never the agent's
    kind_label: str
    tool: str
    heading: str  # PR #34's sentence ("Agent wants to run a command")
    description: str  # the agent's own words: untrusted, one line
    lines: list[str]  # the exact command or preview, one entry per line
    status: str  # pending | answered | cancelled
    outcome: str  # pending | allowed | auto | denied | cancelled
    outcome_line: str  # the collapsed line, "" while pending
    created_at: str
    answered_at: str | None
    offer: Offer | None
    group: str | None  # pending cards with the same group are one card
    note: str  # the orchestrator's own line above the card, "" when none
    grant_id: str | None = None  # the grant that auto-allowed it
    destructive: bool = False  # 086 T2: Core's mark (R14), style only
    extra: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        out = asdict(self)
        out.pop("extra")
        out["offer"] = (
            {"label": self.offer.label, "kinds": list(self.offer.kinds)}
            if self.offer
            else None
        )
        return out


def is_card(q: Question) -> bool:
    """A permission question of a run: the questions these cards answer."""
    return q.kind == "permission" and q.run_id is not None


def _unsandboxed(manager: "RunManager") -> frozenset[str] | None:
    from switchboard.runtimes.policy import excluded_programs

    sandbox = manager.config.settings.sandbox
    return excluded_programs(sandbox.excluded_commands) if sandbox.enabled else None


def offer_for(
    manager: "RunManager", q: Question, kind: str | None = None
) -> Offer | None:
    """The "Always allow" this question may offer, or None. Core decides it
    from the run, the tool and its input; never from the agent's text."""
    from switchboard.runtimes.policy import request_kinds

    if not is_card(q):
        return None
    run = manager.core.get_run(q.run_id)  # type: ignore[arg-type]
    if run.runtime != "claude" or not run.worktree:
        return None  # a Codex approval runs outside its sandbox
    tool, data = q.body.get("tool"), q.body.get("input")
    if not isinstance(tool, str) or not isinstance(data, dict):
        return None
    cwd = Path(run.worktree)
    if (kind or classify(tool, data, cwd)) in NO_OFFER_KINDS:
        return None
    read_only = manager.snapshot_of(run).capability != "build"
    kinds = request_kinds(
        tool, data, cwd, unsandboxed=_unsandboxed(manager), allow_git=not read_only
    )
    if not kinds or kinds[0] not in OFFERS:
        return None
    grant_kinds, phrase = OFFERS[kinds[0]]
    repo = manager.core.get_task(run.task_id).repo
    return Offer(grant_kinds, phrase, manager.grant_role(run), repo)


def _grant_of(manager: "RunManager", q: Question) -> str | None:
    for e in manager.core.events_for("run", q.run_id or ""):
        if e["kind"] == "permission.auto_allowed" and e.get("question_id") == q.id:
            return str(e.get("grant_id") or "") or None
    return None


def _clock(at: str | None) -> str:
    return at[11:16] if at and len(at) >= 16 else ""


def outcome(manager: "RunManager", q: Question) -> tuple[str, str, str | None]:
    """(outcome, collapsed line, grant id) of an answered or cancelled card."""
    if q.status == "pending":
        return "pending", "", None
    if q.status == "cancelled":
        return "cancelled", "Cancelled", None
    when = _clock(q.answered_at)
    allowed = bool((q.answer or {}).get("allow"))
    if allowed and q.answered_by == "grant":
        gid = _grant_of(manager, q)
        what = gid or "a grant"
        if gid:
            try:
                what = grants.get(manager.core, gid).describe()
            except grants.GrantError:
                what = gid  # a repos.yaml yolo grant is not stored
        return "auto", f"Auto-allowed by grant: {what}", gid
    who = "you" if q.answered_by in YOUR_ANSWERERS else str(q.answered_by)
    verb = "Allowed" if allowed else "Denied"
    return ("allowed" if allowed else "denied"), f"{verb} by {who} · {when}", None


def card(manager: "RunManager", q: Question) -> Card:
    """One permission question as a card, from Core's data only."""
    if not is_card(q):
        raise ApprovalError(f"{q.id} is not a permission question of a run")
    core = manager.core
    run = core.get_run(q.run_id)  # type: ignore[arg-type]
    task = core.get_task(run.task_id)
    tool, data = q.body.get("tool"), q.body.get("input")
    cwd = Path(run.worktree) if run.worktree else None
    kind = classify(tool, data, cwd)
    s = summarize(tool, data)
    lines = [s.prefix + c for c in s.lines]
    role = manager.grant_role(run)
    result, line, gid = outcome(manager, q)
    offer = None
    group = None
    if q.status == "pending":
        offer = offer_for(manager, q, kind)
        # 086 T2 review: a destructive card never shares a group (its
        # "Always allow" would cover the harmless members' kind and more)
        mark = destructive(tool, data)
        group = json.dumps(
            [kind, role, task.repo, run.runtime, list(offer.kinds) if offer else None]
            + ([q.id] if mark else [])  # its own group key
        )
    return Card(
        question_id=q.id,
        run_id=run.id,
        task_id=task.id,
        task_title=agent_title(task),
        role=role,
        role_label=grants.ROLE_LABELS.get(role, role),
        repo=task.repo,
        runtime=run.runtime,
        kind=kind,
        kind_label=LABELS[kind],
        tool=one_line(tool, 60) if tool else "",
        heading=s.heading,
        description=s.note,
        lines=lines,
        status=q.status,
        outcome=result,
        outcome_line=line,
        created_at=q.created_at,
        answered_at=q.answered_at,
        offer=offer,
        group=group,
        note=_note(manager, q.id),
        grant_id=gid,
        destructive=destructive(tool, data),  # 086 T2
    )


def _note(manager: "RunManager", question_id: str) -> str:
    notes = [
        e for e in manager.core.events_for("question", question_id)
        if e["kind"] == NOTE_EVENT
    ]  # fmt: skip
    return one_line(notes[-1].get("text", ""), MAX_NOTE_TEXT) if notes else ""


def note_from_orchestrator(manager: "RunManager", question_id: str, text: str) -> None:
    """The orchestrator's one line above a card (its reply during the wake
    about this one question). Words only: it answers nothing."""
    manager.core.record_event(
        "question", question_id, NOTE_EVENT, text=one_line(text, MAX_NOTE_TEXT)
    )


def group_title(cards: list[Card]) -> str:
    first = cards[0]
    n = len(cards)
    return f"{n} {first.role_label} request{'s' if n != 1 else ''} " + (
        GROUP_PHRASES.get(first.kind, "to run a command")
    )


def groups(cards: list[Card]) -> list[dict[str, Any]]:
    """Pending cards sharing a group key, two or more, oldest first."""
    by: dict[str, list[Card]] = {}
    for c in cards:
        if c.status == "pending" and c.group is not None:
            by.setdefault(c.group, []).append(c)
    out = []
    for key, members in by.items():
        if len(members) < 2:
            continue
        members = members[:MAX_GROUP]
        offer = members[0].offer
        out.append(
            {
                "key": key,
                "title": group_title(members),
                "question_ids": [c.question_id for c in members],
                "kind": members[0].kind,
                "kind_label": members[0].kind_label,
                "role_label": members[0].role_label,
                "repo": members[0].repo,
                "offer": {"label": offer.label, "kinds": list(offer.kinds)}
                if offer
                else None,
                "created_at": members[-1].created_at,
            }
        )
    return out


def pending_cards(manager: "RunManager") -> list[Card]:
    out = []
    for q in manager.core.pending_questions():
        if is_card(q):
            try:
                out.append(card(manager, q))
            except NotFound:
                continue
    return out


def recent_cards(manager: "RunManager") -> list[Card]:
    """Answered or cancelled permission questions of the last day (newest
    MAX_RECENT), oldest first: the collapsed lines in the chat."""
    since = iso(manager.core.clock() - RECENT)
    rows = manager.core.conn.execute(
        "SELECT * FROM questions WHERE kind = 'permission' AND status != 'pending'"
        " AND created_at >= ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (since, MAX_RECENT),
    ).fetchall()
    out = []
    for row in reversed(rows):
        try:
            out.append(card(manager, Question.from_row(row)))
        except NotFound:
            continue
    return out


def notices(manager: "RunManager") -> list[dict[str, Any]]:
    """The confirmation lines "Always allow" posted (last day)."""
    since = iso(manager.core.clock() - RECENT)
    rows = manager.core.conn.execute(
        "SELECT id, at, subject_id, data_json FROM events WHERE kind = ?"
        " AND at >= ? ORDER BY id DESC LIMIT ?",
        (ALWAYS_EVENT, since, MAX_RECENT),
    ).fetchall()
    return [
        {
            "id": f"n{r['id']}",
            "at": r["at"],
            "grant_id": r["subject_id"],
            "text": json.loads(r["data_json"]).get("text", ""),
        }
        for r in reversed(rows)
    ]


def feed(manager: "RunManager") -> dict[str, Any]:
    cards = [*recent_cards(manager), *pending_cards(manager)]
    cards.sort(key=lambda c: c.created_at)
    return {
        "cards": [c.to_json() for c in cards],
        "groups": groups(cards),
        "notices": notices(manager),
    }


# --- answering ---------------------------------------------------------------


# 086 T2 review: "Always allow" never auto-allows a destructive request.
def destructive_covered(manager: "RunManager", offer: Offer) -> list[str]:
    """Pending destructive permission questions (this one included) that a
    grant of `offer` would answer: the same repo and grant role, and a kind
    of the request (policy.request_kinds, as RunManager.apply_grants reads
    it) in the offer's kinds."""
    from switchboard.runtimes.policy import request_kinds

    out = []
    for q in manager.core.all_pending_questions():
        if not is_card(q):
            continue
        tool, data = q.body.get("tool"), q.body.get("input")
        if not destructive(tool, data) or not isinstance(tool, str):
            continue
        try:
            run = manager.core.get_run(q.run_id)  # type: ignore[arg-type]
            if run.runtime != "claude" or not run.worktree:
                continue  # apply_grants never answers these
            if manager.core.get_task(run.task_id).repo != offer.repo:
                continue
            if manager.grant_role(run) != offer.role:
                continue
            read_only = manager.snapshot_of(run).capability != "build"
            kinds = request_kinds(
                tool, data, Path(run.worktree),
                unsandboxed=_unsandboxed(manager), allow_git=not read_only,
            )  # fmt: skip
        except NotFound:
            continue
        if set(kinds) & set(offer.kinds):
            out.append(q.id)
    return out


# end 086 T2 review


async def answer_many(
    manager: "RunManager", question_ids: list[str], allow: bool, *, via: str
) -> dict[str, list[str]]:
    """Allow or deny exactly these permission questions (Allow all N). Each
    is its own compare-and-set: one answered elsewhere is skipped."""
    answered: list[str] = []
    skipped: list[str] = []
    for qid in dict.fromkeys(question_ids):
        try:
            q = manager.core.get_question(qid)
        except NotFound:
            skipped.append(qid)
            continue
        if not is_card(q) or q.status != "pending":
            skipped.append(qid)
            continue
        answer = {"allow": allow, "message": "" if allow else "Denied by the operator."}
        try:
            await manager.answer(qid, answer, via=via)
        except (AlreadyAnswered, NotFound, ValueError):
            skipped.append(qid)
            continue
        answered.append(qid)
    return {"answered": answered, "skipped": skipped}


async def always_allow(
    manager: "RunManager", question_id: str, *, via: str
) -> tuple[grants.Grant, list[str], str]:
    """ "Always allow" from one card: the operator's grant of exactly the
    card's offer (Core recomputes it here, never from the client), then
    every waiting question it covers is answered (this one included)."""
    try:
        q = manager.core.get_question(question_id)
    except NotFound as exc:
        raise ApprovalError(f"no question {question_id}") from exc
    if not is_card(q):
        raise ApprovalError("only a permission question can be always allowed")
    if q.status != "pending":
        raise ApprovalError(f"question {question_id} is already {q.status}")
    offer = offer_for(manager, q)
    if offer is None:
        raise ApprovalError(
            "no grant may cover this request (web, a changed skill, outside the"
            " workspace, the network, a Codex approval): answer it here"
        )
    # 086 T2 review: the grant would auto-allow a waiting destructive request
    if waiting := destructive_covered(manager, offer):
        raise ApprovalError(
            f"a destructive request ({', '.join(waiting)}) is waiting that this"
            " grant would allow: answer it first, then Always allow"
        )
    g = grants.create(
        manager.core, repo=offer.repo, roles=[offer.role], kinds=list(offer.kinds),
        by="operator", reason=f"Always allow from an approval card ({via})",
        repos=tuple(r.alias for r in manager.config.repos),
    )  # fmt: skip
    answered = await manager.apply_grants()
    n = len(answered)
    text = (
        f"Always allowing {g.describe()} (grant {g.id}): answered {n} waiting "
        f"request{'s' if n != 1 else ''}. Revoke it in Settings or with /grants."
    )
    manager.core.record_event(
        "grant", g.id, ALWAYS_EVENT, text=text, question_id=question_id,
        answered=answered, via=via,
    )  # fmt: skip
    await manager.notify_approval_always(g.id, text, via)
    return g, answered, text


# --- Telegram batches -----------------------------------------------------------


def save_batch(manager: "RunManager", question_ids: list[str]) -> str:
    """A batch's members, frozen when its message is posted: "Allow all N"
    answers these and never a question that arrived after."""
    bid = new_id("ab")
    manager.core.set_kv(BATCH_KEY + bid, json.dumps(question_ids))
    return bid


def load_batch(manager: "RunManager", bid: str) -> list[str]:
    raw = manager.core.get_kv(BATCH_KEY + bid)
    if raw is None:
        raise ApprovalError("that batch is gone")
    ids = json.loads(raw)
    return [str(i) for i in ids] if isinstance(ids, list) else []
