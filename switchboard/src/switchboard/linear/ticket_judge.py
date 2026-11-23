"""The ticket judge (082, spec 2026-11-12-082; control-center INFRA-691).

Before a task pasted into the dashboard or asked for in chat starts, find
the open Linear ticket that already IS this task, or create one, so the work
does not get a second ticket next to the first.

- **Candidates** (pure): the repo team's open issues created in the last
  `linear.ticket_judge_days` (one read, `SbTicketCandidates`), scored by the
  ask's keywords found in title + description; score >= 2, best first, at
  most 6. Keywords never decide.
- **Availability** (a hard rule, never the judge's): unassigned or the key's
  user's, not started, not linked to a Switchboard task already.
- **The judge**: one tool-less call (`core/model_call`, as the PR-watch
  judge and the labeller), the ask and the candidates fenced as data. It
  answers `{"ticket": KEY | null, "confidence": 0-1, "reason": "..."}`.
  Reuse only an available candidate named with confidence >= 0.7.
- **Fail open**: Linear down, no team, a secret in the text, a lost create:
  the task starts without a ticket and its notebook says why. Junk, no
  account, a timeout, a low confidence: a new ticket.

`plan(...)` is read-only (the preview; nothing is created). `apply(...)`
links or creates after the task exists, and records `ticket_judge.decided`.
"""

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from switchboard.core import agent_sessions, spend
from switchboard.core.model_call import ModelClient, NoAccount
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.linear import auth, records
from switchboard.linear.client import (
    IDENTIFIER_RE,
    LinearAuthError,
    LinearClient,
    LinearError,
    LinearRateLimited,
    LinearRejected,
    LinearUncertain,
)
from switchboard.linear.models import IssueSummary, TicketCandidate
from switchboard.workflow.prompting import fence

log = logging.getLogger(__name__)

ADOPT_CONFIDENCE = 0.7
MIN_SCORE = 2
MAX_CANDIDATES = 6
MAX_KEYWORDS = 6
DESCRIPTION_MAX = 1500
REASON_MAX = 300
TICKET_TEXT_MAX = 4000
TIMEOUT_S = 60.0
MAX_TOKENS = 400
DECIDED = "ticket_judge.decided"
CREATE_ATTEMPTED = "ticket_judge.create_attempted"
VIA = "ticket_judge"
CHOICES_FIXED = ("new", "none")
STATES = ("off", "no_team", "linear_down", "no_candidates", "judged", "chosen")

SYSTEM = (
    "You decide whether an open ticket is the same task as an ask. Answer with"
    " the one JSON line the user message asks for, nothing else."
)
PROMPT = """Decide whether one of these open Linear issues (team {team}) is the
SAME task as the ask.

The same task = the same change to the same code or data for the same
reason. A related or adjacent task, a parent epic, a ticket that merely
mentions the same things, or one marked "not available" -> null.

{ask}

{candidates}

Reply with exactly one JSON line and nothing else:
{{"ticket": "KEY" | null, "confidence": 0-1, "reason": "<one sentence>"}}
"""

# control-center `names.ts`: words that name no task
_STOP = """
a an the and for with this that from have been was were will would should
could into onto when then than them they their there here what which while
where who whom whose why how also just only very more most some such each
every other about after before over under again further once your yours ours
please make sure need needs want wants like lets let's using use used able
add fix fixed update change changes task ticket issue linear read file link
https http github pull did doing done see look check shared context local
"""
STOP_WORDS = frozenset(_STOP.split())
_WORD = re.compile(r"[a-z0-9][a-z0-9-]*")
_URL = re.compile(r"\bhttps?://\S+", re.IGNORECASE)
_PATH = re.compile(r"(?:^|\s)/\S+")
_FENCE = re.compile(r"```.*?```", re.DOTALL)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


# --- pure ---------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    key: str
    issue_id: str
    title: str
    url: str
    state: str
    state_type: str
    assignee_id: str | None
    created_at: str
    score: int
    title_hits: int
    available: bool
    note: str | None  # why it is not available
    description: str = ""


@dataclass
class Plan:
    """What a task's ticket will be. `choice`: an issue key (reuse), "new"
    (create) or "none" (no ticket)."""

    state: str
    choice: str
    reason: str
    confidence: float | None = None
    candidates: list[Candidate] = field(default_factory=list)
    team: str | None = None
    team_id: str | None = None

    @property
    def ticket(self) -> Candidate | None:
        return next((c for c in self.candidates if c.key == self.choice), None)

    def to_out(self) -> dict[str, Any]:
        t = self.ticket
        return {
            "state": self.state, "choice": self.choice, "reason": self.reason,
            "confidence": self.confidence,
            "ticket": None if t is None else {"key": t.key, "title": t.title,
                                              "url": t.url},
            "candidates": [
                {"key": c.key, "title": c.title, "url": c.url, "score": c.score,
                 "available": c.available, "note": c.note}
                for c in self.candidates
            ],
        }  # fmt: skip


def keywords_of(text: str, *, limit: int = MAX_KEYWORDS) -> list[str]:
    """The ask's most distinctive words: no URLs, paths or fenced code, at
    least 4 letters, no stop words; longest first, then first seen."""
    plain = _PATH.sub(" ", _URL.sub(" ", _FENCE.sub(" ", text))).lower()
    seen: dict[str, int] = {}
    for i, m in enumerate(_WORD.finditer(plain)):
        w = m.group(0).strip("-")
        if len(w) < 4 or w in STOP_WORDS or w.isdigit() or w in seen:
            continue
        seen[w] = i
    return sorted(seen, key=lambda w: (-len(w), seen[w]))[:limit]


def unavailable(
    c: TicketCandidate, *, viewer_id: str, linked_task: str | None
) -> str | None:
    """Why this issue can never be reused (None: it can)."""
    s = c.summary
    if linked_task is not None:
        return f"already Switchboard task {linked_task}"
    if s.assignee_id is not None and s.assignee_id != viewer_id:
        return "assigned to someone else"
    if s.state_type == "started":
        return f"already {s.state_name}"
    if s.state_type in ("completed", "canceled"):
        return f"{s.state_name}"
    return None


def rank(
    issues: list[TicketCandidate],
    keywords: list[str],
    *,
    viewer_id: str,
    linked: dict[str, str],
) -> list[Candidate]:
    """Candidates with score >= 2: title hits, then score, then newest; at
    most 6. `linked`: issue id -> the Switchboard task it belongs to."""
    out = []
    for c in issues:
        s = c.summary
        hay = f"{s.title}\n{c.description}".lower()
        score = sum(1 for k in keywords if k in hay)
        if score < MIN_SCORE:
            continue
        note = unavailable(c, viewer_id=viewer_id, linked_task=linked.get(s.id))
        out.append(Candidate(
            key=s.identifier, issue_id=s.id, title=s.title, url=s.url,
            state=s.state_name, state_type=s.state_type,
            assignee_id=s.assignee_id, created_at=c.created_at, score=score,
            title_hits=sum(1 for k in keywords if k in s.title.lower()),
            available=note is None, note=note,
            description=c.description[:DESCRIPTION_MAX],
        ))  # fmt: skip
    out.sort(key=lambda c: (-c.title_hits, -c.score, _neg(c.created_at)))
    return out[:MAX_CANDIDATES]


def _neg(stamp: str) -> tuple[int, ...]:
    return tuple(-ord(ch) for ch in stamp)


def prompt(*, team: str, title: str, text: str, candidates: list[Candidate]) -> str:
    blocks = []
    for c in candidates:
        avail = "available" if c.available else f"not available ({c.note})"
        desc = c.description.strip() or "(empty)"
        blocks.append(
            f"- {c.key}: {c.title}\n  state: {c.state} · {avail}\n  description: {desc}"
        )
    ask = fence("ticket_ask", f"proposed title: {title}\n\n{text.strip() or title}")
    cands = fence("ticket_candidates", "\n".join(blocks))
    return PROMPT.format(team=team, ask=ask, candidates=cands)


def _objects(text: str) -> list[str]:
    """Every balanced `{...}` of `text` (strings respected), by its end."""
    out: list[str] = []
    starts: list[int] = []
    in_str = esc = False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            if starts:
                in_str = True
        elif ch == "{":
            starts.append(i)
        elif ch == "}" and starts:
            out.append(text[starts.pop() : i + 1])
    return out


def _confidence(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        n = float(v) if isinstance(v, int | float | str) and str(v).strip() else None
    except ValueError:
        return None
    return n if n is not None and 0 <= n <= 1 else None


_MISSING = object()


def _key(v: Any) -> Any:
    if v is None:
        return None
    if not isinstance(v, str):
        return _MISSING
    k = v.strip().upper()
    if k in ("", "NULL", "NONE"):
        return None
    return k if IDENTIFIER_RE.match(k) else _MISSING


def plain(text: Any, limit: int = REASON_MAX) -> str:
    """Model text as plain words: no control characters, collapsed, cut."""
    flat = re.sub(r"\s+", " ", _CONTROL.sub(" ", str(text))).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def parse_reply(text: str | None) -> tuple[str | None, float, str] | None:
    """(ticket, confidence, reason) from the LAST JSON object with a key or
    null `ticket` and a 0..1 `confidence`; None: unreadable."""
    if not text or not text.strip():
        return None
    for raw in reversed(_objects(text)):
        try:
            doc = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(doc, dict) or "ticket" not in doc:
            continue
        key, conf = _key(doc.get("ticket")), _confidence(doc.get("confidence"))
        if key is _MISSING or conf is None:
            continue
        return key, conf, plain(doc.get("reason", ""))
    return None


def decide(
    reply: tuple[str | None, float, str] | None, candidates: list[Candidate]
) -> tuple[str, str]:
    """(choice, why): reuse only an available candidate named with
    confidence >= 0.7; anything else is a new ticket."""
    if reply is None:
        return "new", "no readable answer from the judge"
    key, conf, reason = reply
    reason = reason or "no reason given"
    if key is None:
        return "new", reason
    hit = next((c for c in candidates if c.key.upper() == key), None)
    if hit is None:
        return "new", f"named {key}, which is not a candidate: {reason}"
    if not hit.available:
        return "new", f"named {hit.key}, which is not available ({hit.note}): {reason}"
    if conf < ADOPT_CONFIDENCE:
        return "new", (
            f"named {hit.key} with confidence {conf} < {ADOPT_CONFIDENCE}: {reason}"
        )
    return hit.key, reason


# --- Linear and the model -------------------------------------------------------


def enabled(config: Any) -> bool:
    return bool(config.settings.linear.ticket_judge)


def team_of(config: Any, repo: str) -> str | None:
    try:
        return config.repo(repo).linear_team or None
    except KeyError:
        return None


def _client(intake: Any) -> LinearClient | None:
    key = auth.read_key(intake.config)
    if key.key is None or intake.status().paused_for(key):
        return None
    try:
        return LinearClient(key.key, transport=intake.transport)
    except LinearError:
        return None


def _model(intake: Any) -> Any:
    return getattr(intake, "ticket_model", None) or ModelClient(
        intake.core, intake.config
    )


def _linked(core: Core, issue_ids: list[str]) -> dict[str, str]:
    out = {}
    for i in issue_ids:
        row = records.get_issue(core, i)
        if row is not None and row.task_id is not None:
            out[i] = row.task_id
    return out


async def plan(intake: Any, *, repo: str, title: str, body: str) -> Plan:
    """The preview: which ticket the task would get. Read-only."""
    if intake is None:
        return Plan("off", "none", "Linear is off in this daemon")
    if not enabled(intake.config):
        return Plan("off", "none", "the ticket judge is off (linear.ticket_judge)")
    team = team_of(intake.config, repo)
    if team is None:
        return Plan("no_team", "none", f"repo {repo} has no linear_team")
    client = _client(intake)
    if client is None:
        return Plan("linear_down", "none", "Linear is not signed in", team=team)
    try:
        viewer = await client.viewer()
        days = intake.config.settings.linear.ticket_judge_days
        since = iso(intake.core.clock() - timedelta(days=days))
        got = await client.ticket_candidates(team, since=since)
    except LinearError as exc:
        return Plan("linear_down", "none", _down(exc), team=team)
    except ValueError:  # not a team key Linear could have
        return Plan("no_team", "none", f"{team} is not a Linear team key", team=team)
    finally:
        await client.aclose()
    if got is None:
        return Plan("no_team", "none", f"Linear has no team {team}", team=team)
    team_id, issues = got
    words = keywords_of(f"{title}\n{body}")
    linked = _linked(intake.core, [c.summary.id for c in issues])
    cands = rank(issues, words, viewer_id=viewer.id, linked=linked)
    if not any(c.available for c in cands):
        why = (
            "no open ticket shares two keywords"
            if not cands
            else ("no matching ticket is available")
        )
        return Plan("no_candidates", "new", why, None, cands, team, team_id)
    choice, why, conf = await _judge(intake, team, title, body, cands, repo)
    return Plan("judged", choice, why, conf, cands, team, team_id)


async def _judge(
    intake: Any, team: str, title: str, body: str, cands: list[Candidate], repo: str
) -> tuple[str, str, float | None]:
    client = _model(intake)
    alias = client.account()
    if alias is None:
        return "new", "no Claude account could judge; a new ticket", None
    text = prompt(team=team, title=title, text=body, candidates=cands)
    core, s = intake.core, intake.config.settings.linear
    model = spend.model_for(core, s.ticket_judge_model)
    try:
        async with asyncio.timeout(TIMEOUT_S):
            result = await agent_sessions.short_call(
                core, kind="ticket_judge", label=f"Ticket judge: {title[:60]}",
                prompt=text, repo=repo, account=alias, model=model,
                call=lambda: client.ask(text, system=SYSTEM, model=model,
                                        max_tokens=MAX_TOKENS),
                text_of=lambda r: r.text,
                cost_of=lambda r: getattr(r, "usage_usd", 0.0) or None,
                usage_of=lambda r: getattr(r, "usage", None),
            )  # fmt: skip
    except NoAccount:
        return "new", "no Claude account could judge; a new ticket", None
    except TimeoutError:
        return "new", f"the judge did not answer within {int(TIMEOUT_S)} s", None
    except Exception as exc:
        log.warning("ticket judge failed: %s", type(exc).__name__)
        return "new", f"the judge failed ({type(exc).__name__})", None
    reply = parse_reply(getattr(result, "text", ""))
    choice, why = decide(reply, cands)
    return choice, why, None if reply is None else reply[1]


def _down(exc: Exception) -> str:
    if isinstance(exc, LinearRateLimited):
        return "Linear is rate limiting Switchboard"
    if isinstance(exc, LinearAuthError):
        return "Linear rejected the key"
    if isinstance(exc, LinearRejected):
        return f"Linear refused the read ({exc.code})"
    return "Linear did not answer"


def chosen(choice: str) -> Plan:
    """The operator's choice from a preview (no second judge call). A key
    still passes the availability rule in `apply`."""
    c = choice.strip()
    if c in CHOICES_FIXED:
        return Plan("chosen", c, f"chosen in the preview ({c})")
    k = c.upper()
    if not IDENTIFIER_RE.match(k):
        raise ValueError("ticket must be an issue key like ENG-12, new or none")
    return Plan("chosen", k, f"chosen in the preview ({k})")


async def decide_for(
    intake: Any, *, repo: str, title: str, body: str, choice: str | None
) -> Plan | None:
    """The plan for a new task (None: the judge is off, nothing to do)."""
    if intake is None or not enabled(intake.config):
        return None
    if choice is not None:
        return chosen(choice)
    return await plan(intake, repo=repo, title=title, body=body)


async def apply(
    intake: Any, task_id: str, p: Plan, *, repo: str, title: str, body: str
) -> dict[str, Any]:
    """Link the chosen ticket to the new task, or create one; never raises
    for Linear's trouble (the task runs without a ticket). The outcome is
    returned and recorded (`ticket_judge.decided`, a notebook line)."""
    outcome: dict[str, Any] = {"choice": p.choice, "ticket": None, "note": p.reason}
    if p.choice != "none":
        outcome.update(await _link_or_create(intake, task_id, p, repo, title, body))
    _record(intake.core, task_id, p, outcome)
    return outcome


# 082 fix round 1: after the task exists nothing here may fail its caller
APPLY_FAILED = "the Linear ticket step failed; the task runs without a ticket"


async def apply_or_note(
    intake: Any, task_id: str, p: Plan, *, repo: str, title: str, body: str
) -> dict[str, Any]:
    """`apply`, but any exception (a bug, the database) is logged with a
    fixed phrase and answered as "no ticket", never raised: the task
    already exists, so its creator must not see a failure."""
    try:
        return await apply(intake, task_id, p, repo=repo, title=title, body=body)
    except Exception as exc:  # the task exists: never fail its creator
        log.warning(
            "ticket judge: the ticket step failed after task %s was created (%s)",
            task_id, type(exc).__name__,
        )  # fmt: skip
        return {"choice": p.choice, "ticket": None, "note": APPLY_FAILED}


# end 082


async def _link_or_create(
    intake: Any, task_id: str, p: Plan, repo: str, title: str, body: str
) -> dict[str, Any]:
    client = _client(intake)
    if client is None:
        return {"note": "Linear is not signed in"}
    try:
        viewer = await client.viewer()
        if p.choice == "new":
            got = await _create(intake, client, task_id, p, repo, title, body)
            if isinstance(got, str):
                return {"note": got}
            summary = got
        else:
            detail = await client.issue(p.choice)
            summary = detail.summary
            linked = _linked(intake.core, [summary.id]).get(summary.id)
            cand = TicketCandidate(summary, detail.description, detail.created_at)
            why = unavailable(cand, viewer_id=viewer.id, linked_task=linked)
            if why is not None:
                return {"note": f"{summary.identifier} is not available ({why})"}
        return _link(intake, task_id, summary, repo, viewer.id, p)
    except LinearError as exc:
        return {"note": _down(exc)}
    except ValueError:  # a team key or ref Linear could not have
        return {"note": "the ticket or team is not one Linear could have"}
    finally:
        await client.aclose()


async def _create(
    intake: Any,
    client: LinearClient,
    task_id: str,
    p: Plan,
    repo: str,
    title: str,
    body: str,
) -> IssueSummary | str:
    """The new issue, or why there is none."""
    from switchboard.workflow import exfil_scan

    core = intake.core
    text = (body.strip() or title)[:TICKET_TEXT_MAX]
    scan = exfil_scan.scan_published([("title", title), ("description", text)])
    if scan.findings:
        n = len(scan.findings)
        return f"the text has {n} possible secret{'' if n == 1 else 's'}"
    team_id = p.team_id
    if team_id is None:
        team = p.team or team_of(intake.config, repo)
        got = (
            None
            if team is None
            else await client.ticket_candidates(team, since=iso(core.clock()))
        )
        if got is None:
            return "the repo's Linear team was not found"
        team_id = got[0]
    issue_id = str(uuid.uuid4())
    core.record_event("task", task_id, CREATE_ATTEMPTED, issue_id=issue_id)
    try:
        return await client.create_issue(
            issue_id=issue_id, team_id=team_id, title=title[:250], description=text
        )
    except LinearUncertain:
        try:  # reconcile once by the id Switchboard chose; never sent twice
            return (await client.issue(issue_id)).summary
        except LinearError:
            # checked once only (no re-check on poll): the note, which becomes
            # the task's notebook line, names the id a late ticket would have
            return (
                "Linear's answer to the create was lost and no ticket was found;"
                f" a ticket may still appear in Linear with id {issue_id}"
            )


def _link(
    intake: Any, task_id: str, s: IssueSummary, repo: str, viewer_id: str, p: Plan
) -> dict[str, Any]:
    from switchboard.linear.outbox import LinearConflict

    core = intake.core
    label = intake.config.settings.linear.label
    try:
        with core.tx():
            records.upsert_issue_tx(
                core, s, assigned_to_me=s.assignee_id == viewer_id,
                labelled=s.has_label(label), now=core.now(),
            )  # fmt: skip
            records.link_task_tx(
                core, s.id, task_id, repo=repo, captured=None,
                label_added_by_me=None, via=VIA,
                evidence={"choice": p.choice, "state": p.state,
                          "confidence": p.confidence},
                reason=None,
            )  # fmt: skip
            core.conn.execute(
                "UPDATE tasks SET linear_id = ? WHERE id = ?", (s.identifier, task_id)
            )
            # linear branch names: nothing is pushed yet, so the task's
            # branch takes the issue's name
            from switchboard.compose import admit

            admit.rename_for_issue_tx(core, task_id, s.identifier, s.title)
            # end linear branch names
    except LinearConflict:
        return {"note": f"{s.identifier} was linked to another task meanwhile"}
    verb = "created" if p.choice == "new" else "reused"
    return {"ticket": {"key": s.identifier, "url": s.url, "title": s.title},
            "note": f"{verb} {s.identifier}: {p.reason}"}  # fmt: skip


def _record(core: Core, task_id: str, p: Plan, outcome: dict[str, Any]) -> None:
    from switchboard.compose import notebook

    ticket = outcome.get("ticket")
    data = {
        "state": p.state, "choice": p.choice, "confidence": p.confidence,
        "candidates": [c.key for c in p.candidates],
        "ticket": None if ticket is None else ticket["key"],
    }  # fmt: skip
    line = f"Ticket: {outcome['note']}" if ticket else (f"No ticket: {outcome['note']}")
    with core.tx():
        core._event("task", task_id, DECIDED, **data)
        try:
            notebook.core_line_tx(core, task_id, plain(line))
        except Exception:
            log.info("task %s has no notebook for the ticket line", task_id)
