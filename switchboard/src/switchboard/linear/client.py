"""Switchboard's Linear GraphQL client (M4L spec §2.3, §3.2, §6).

Async ``httpx`` on the event loop. The raw API key goes in the
``Authorization`` header (Linear's personal keys take no ``Bearer``) and
nowhere else: error messages are constant text plus values Switchboard
chose or parsed, never a response body, a header or the key, and no
exception keeps an httpx exception (which holds the request) in its chain.

Every answer is classified (spec §2.3):

- ``LinearRateLimited``: HTTP 429, or a GraphQL ``RATELIMITED`` error on any
  status; ``reset_at`` from ``X-RateLimit-Requests-Reset``.
- ``LinearAuthError``: HTTP 401, or ``AUTHENTICATION_ERROR`` (the key itself
  was rejected; M4L final fixes (1): the poller confirms it with a viewer
  query before it pauses).
- ``LinearRejected(code)``: any other GraphQL error answer (definite),
  including ``FORBIDDEN``; HTTP 403 is ``LinearRejected("FORBIDDEN")`` (a
  refusal of one request, not of the key); ``MALFORMED`` for data the
  parsers refuse.
- ``LinearUnavailable``: no usable answer (timeout, connection error, 5xx,
  4xx without GraphQL errors, non-JSON, an undecodable body, no ``data``,
  too large) to a query.
- ``LinearUncertain``: the same for a mutation: Linear may have applied it,
  so the outbox reconciles before any retry.
"""

import asyncio
import contextlib
import json
import re
from dataclasses import dataclass, field  # 091 Task 7 fix: field
from datetime import UTC, datetime
from typing import Any

import httpx

from switchboard.linear import queries
from switchboard.linear.models import (
    STATE_RANK,
    Budget,
    Comment,
    HistoryEntry,
    IssueDetail,
    IssueSummary,
    Label,
    Page,
    TeamState,
    TicketCandidate,  # 082
    Viewer,
)

LINEAR_URL = "https://api.linear.app/graphql"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
# A whole request (connect, send, every body chunk) ends within this, so a
# connection that drips bytes cannot hold the poll forever.
TOTAL_SECONDS = 60.0
MAX_RESPONSE_BYTES = 2_000_000
MAX_TRACKED = 50
# M4L wave-1 fixes (I3): the detail query's `history(last: 50)`. A window
# that came back full may have cut older entries whatever hasPreviousPage
# says, so it counts as incomplete (provenance fails closed).
HISTORY_WINDOW = 50
DEFAULT_LABEL = "switchboard"  # LinearSettings.label's default

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# 091 Task 7 fix: a team key may start with a digit (1ALL) but holds a letter
IDENTIFIER_RE = re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,10}-\d{1,7}$")
TEAM_KEY_RE = re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,10}$")
# end 091 Task 7 fix
# An error code is echoed only when it looks like one (Linear's are
# SCREAMING_SNAKE); anything else becomes GRAPHQL_ERROR.
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# Printable ASCII without spaces: a key that could break a header is
# refused before any request (and never echoed).
_KEY_SENDABLE = re.compile(r"^[\x21-\x7e]{1,256}$")
_URL_PREFIX = "https://linear.app/"
_URL_BAD = re.compile(r"[\s\x00-\x1f\x7f\\]")


class LinearError(Exception):
    """Base of every Linear failure. ``str()`` never holds Linear's text."""


class LinearAuthError(LinearError):
    pass


class LinearRateLimited(LinearError):
    def __init__(self, reset_at: str | None) -> None:
        super().__init__(
            f"Linear rate limit reached (resets {reset_at})"
            if reset_at
            else "Linear rate limit reached"
        )
        self.reset_at = reset_at


class LinearUnavailable(LinearError):
    pass


class LinearRejected(LinearError):
    def __init__(self, code: str) -> None:
        super().__init__(f"Linear refused the request ({code})")
        self.code = code


class LinearUncertain(LinearError):
    """A mutation was sent and no definite answer was read."""


@dataclass(frozen=True)
class Workspace:
    teams: dict[str, tuple[str, ...]]  # team key -> state names
    labels: tuple[str, ...]  # label names matching the configured label
    # 091 Task 7 fix: team key -> its id and its name (create_issue resolves
    # a team by key or name); empty when Linear left them out
    team_ids: dict[str, str] = field(default_factory=dict)
    team_names: dict[str, str] = field(default_factory=dict)
    # end 091 Task 7 fix


def discover_filter(
    label: str, since: str | None, *, assigned_only: bool = False
) -> dict:
    """The only discovery filter Switchboard sends (spec §1.1, §2.2).
    041: `assigned_only` drops the label clause (every open issue assigned to
    the key's user: linear.require_own_label false)."""
    f: dict[str, Any] = {
        "assignee": {"isMe": {"eq": True}},
        "labels": {"some": {"name": {"eqIgnoreCase": label}}},
        "state": {"type": {"nin": ["completed", "canceled"]}},
    }
    if assigned_only:
        del f["labels"]
    if since is not None:
        f["updatedAt"] = {"gt": since}
    return f


class LinearClient:
    def __init__(
        self, key: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        if not isinstance(key, str) or not _KEY_SENDABLE.match(key):
            raise LinearAuthError("the Linear API key is not sendable")
        self._key = key
        self.budget = Budget(remaining=None, reset_at=None)
        self._http = httpx.AsyncClient(
            transport=transport, timeout=TIMEOUT, follow_redirects=False
        )

    def __repr__(self) -> str:
        return "LinearClient()"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def execute(
        self, op: str, variables: dict, *, mutation: bool = False
    ) -> dict:
        if op not in queries.OPERATIONS:
            raise ValueError(f"unknown Linear operation {op}")  # programming error
        if mutation != (op in queries.MUTATIONS):
            raise ValueError(f"{op}: mutation flag mismatch")
        answer = await self._send(op, variables)
        if answer is None:
            return self._no_answer(op, mutation, "did not answer")
        status, headers, raw = answer
        self.budget = _budget(headers)
        if status == 401:
            raise LinearAuthError("Linear rejected the API key")
        if status == 403:  # M4L final fixes (1): this request, not the key
            raise LinearRejected("FORBIDDEN")
        if raw is None:
            if status == 429:
                raise LinearRateLimited(self.budget.reset_at)
            return self._no_answer(op, mutation, "answer was too large")
        payload = _json_or_none(raw)
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if not isinstance(errors, list) or not errors:
            errors = None
        if status == 429 or _has_code(errors, "RATELIMITED"):
            raise LinearRateLimited(self.budget.reset_at)
        if _has_code(errors, "AUTHENTICATION_ERROR"):
            raise LinearAuthError("Linear rejected the API key")
        if status >= 500 or status < 200 or (status >= 300 and not errors):
            return self._no_answer(op, mutation, f"answered {status}")
        if errors:
            raise LinearRejected(_first_code(errors))
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return self._no_answer(op, mutation, "answer had no data")
        return data

    @staticmethod
    def _no_answer(op: str, mutation: bool, what: str) -> dict:
        if mutation:
            raise LinearUncertain(f"{op}: Linear {what}")
        raise LinearUnavailable(f"{op}: Linear {what}")

    async def _send(
        self, op: str, variables: dict
    ) -> tuple[int, httpx.Headers, bytes | None] | None:
        """POST one operation; None when no answer was read. The body is
        read in chunks and abandoned past MAX_RESPONSE_BYTES (raw None)."""
        body = {
            "operationName": op,
            "query": queries.OPERATIONS[op],
            "variables": variables,
        }
        failed = False
        try:
            async with asyncio.timeout(TOTAL_SECONDS):
                request = self._http.build_request(
                    "POST", LINEAR_URL, json=body, headers={"Authorization": self._key}
                )
                resp = await self._http.send(request, stream=True)
                try:
                    raw = await _read_capped(resp)
                finally:
                    await resp.aclose()
        # M4L wave-1 fixes (I1): every httpx failure, not only transport
        # ones: a DecodingError (a body httpx cannot decode) holds the request
        # and its Authorization header too. No answer was read either way.
        except (httpx.HTTPError, httpx.StreamError, TimeoutError):
            failed = True  # raised below, outside the handler: no httpx in the chain
        # end M4L wave-1 fixes (I1)
        if failed:
            return None
        return resp.status_code, resp.headers, raw

    # Typed calls ---------------------------------------------------------

    async def viewer(self) -> Viewer:
        data = await self.execute("SbViewer", {})
        return _parse(_viewer, data)

    async def discover(
        self,
        *,
        label: str,
        since: str | None,
        after: str | None,
        assigned_only: bool = False,  # 041
    ) -> Page:
        f = discover_filter(label, since, assigned_only=assigned_only)
        data = await self.execute("SbDiscover", {"filter": f, "after": after})
        return _parse(_page, data)

    async def issue(self, ref: str) -> IssueDetail:
        """One issue by UUID or identifier (``ENG-123``)."""
        if not (UUID_RE.match(ref) or IDENTIFIER_RE.match(ref)):
            raise ValueError("an issue ref is a UUID or an identifier like ENG-123")
        data = await self.execute("SbIssue", {"id": ref})
        node = data.get("issue")
        if node is None:
            raise LinearRejected("NOT_FOUND")
        return _parse(_detail, node)

    async def tracked(self, ids: list[str]) -> list[IssueDetail]:
        """Details of up to 50 issues in one request; ids Linear does not
        return (deleted, no access) are simply absent."""
        if len(ids) > MAX_TRACKED or not all(UUID_RE.match(i) for i in ids):
            raise ValueError(f"tracked takes at most {MAX_TRACKED} issue UUIDs")
        if not ids:
            return []
        data = await self.execute("SbTracked", {"ids": list(ids)})
        return _parse(lambda d: [_detail(n) for n in _nodes(d["issues"])], data)

    async def team_states(self, team_id: str) -> list[TeamState]:
        data = await self.execute("SbTeamStates", {"id": team_id})
        team = data.get("team")
        if team is None:
            raise LinearRejected("NOT_FOUND")

        def parse(t: Any) -> list[TeamState]:
            states = [_team_state(n) for n in _nodes(t["states"])]
            return sorted(states, key=lambda s: s.position)

        return _parse(parse, team)

    async def workspace(self, *, label: str = DEFAULT_LABEL) -> Workspace:
        """Teams with their state names, and the labels named ``label``
        (default: LinearSettings' default label) for doctor and status."""
        data = await self.execute("SbWorkspace", {"label": label})

        def parse(d: Any) -> Workspace:
            teams: dict[str, tuple[str, ...]] = {}
            ids: dict[str, str] = {}  # 091 Task 7 fix
            team_names: dict[str, str] = {}  # 091 Task 7 fix
            for t in _nodes(d["teams"]):
                names = tuple(_str(s["name"]) for s in _nodes(t["states"]))
                key = _match(TEAM_KEY_RE, t["key"])
                teams[key] = names
                # 091 Task 7 fix
                if (tid := _opt(t.get("id"), _uuid)) is not None:
                    ids[key] = tid
                if (tname := _opt(t.get("name"), _str)) is not None:
                    team_names[key] = tname
                # end 091 Task 7 fix
            labels = tuple(_str(n["name"]) for n in _nodes(d["issueLabels"]))
            return Workspace(
                teams=teams, labels=labels, team_ids=ids, team_names=team_names
            )

        return _parse(parse, data)

    async def comment_exists(self, comment_id: str) -> bool:
        """Reconciliation read. Linear answers an unknown id with a GraphQL
        error (Harness prior art), so a refusal means "not there"; rate
        limits, auth errors and outages propagate.

        M4L wave-1 fixes (I4): True only for a comment the key's user wrote.
        A comment under that id by anyone else (or a bot, or Linear) is
        LinearRejected("ID_TAKEN"): the outbox fails the op visibly instead
        of adopting someone else's comment as Switchboard's."""
        _uuid_arg(comment_id)
        try:
            data = await self.execute("SbComment", {"id": comment_id})
        except LinearRejected:
            return False
        node = data.get("comment")
        if not isinstance(node, dict) or node.get("id") != comment_id:
            return False

        def author_is_viewer(d: dict) -> bool:
            user = d["comment"]["user"]
            me = _uuid(d["viewer"]["id"])
            return user is not None and _uuid(user["id"]) == me

        if not _parse(author_is_viewer, data):
            raise LinearRejected("ID_TAKEN")
        return True

    async def create_comment(self, *, comment_id: str, issue_id: str, body: str) -> str:
        _uuid_arg(comment_id)
        _uuid_arg(issue_id)
        data = await self.execute(
            "SbCommentCreate",
            {"input": {"id": comment_id, "issueId": issue_id, "body": body}},
            mutation=True,
        )
        got = _mutation_result(data, "commentCreate", "comment")
        if got.get("id") != comment_id:
            raise LinearUncertain("SbCommentCreate: Linear answered another comment id")
        return comment_id

    async def issue_state(self, issue_id: str) -> tuple[str, str, str]:
        """(state id, state type, team id) of one issue."""
        _uuid_arg(issue_id)
        data = await self.execute("SbIssueState", {"id": issue_id})
        node = data.get("issue")
        if node is None:
            raise LinearRejected("NOT_FOUND")

        def parse(n: Any) -> tuple[str, str, str]:
            return (
                _uuid(n["state"]["id"]),
                _state_type(n["state"]["type"]),
                _uuid(n["team"]["id"]),
            )

        return _parse(parse, node)

    async def set_state(self, *, issue_id: str, state_id: str) -> TeamState:
        _uuid_arg(issue_id)
        _uuid_arg(state_id)
        data = await self.execute(
            "SbIssueUpdateState", {"id": issue_id, "stateId": state_id}, mutation=True
        )
        got = _mutation_result(data, "issueUpdate", "issue")
        try:
            return _team_state(got["state"])
        except _PARSE_ERRORS:
            pass
        raise LinearUncertain("SbIssueUpdateState: malformed answer")

    async def attachment_urls(self, issue_id: str) -> set[str]:
        _uuid_arg(issue_id)
        data = await self.execute("SbAttachments", {"id": issue_id})
        node = data.get("issue")
        if node is None:
            raise LinearRejected("NOT_FOUND")
        return _parse(
            lambda n: {_str(a["url"]) for a in _nodes(n["attachments"])}, node
        )

    async def create_attachment(
        self, *, issue_id: str, url: str, title: str, subtitle: str
    ) -> str:
        """Linear upserts attachments by (issue, url): a retry updates the
        same attachment instead of adding a second one."""
        _uuid_arg(issue_id)
        data = await self.execute(
            "SbAttachmentCreate",
            {
                "input": {
                    "issueId": issue_id,
                    "url": url,
                    "title": title,
                    "subtitle": subtitle,
                }
            },
            mutation=True,
        )
        got = _mutation_result(data, "attachmentCreate", "attachment")
        try:
            return _uuid(got["id"])
        except _PARSE_ERRORS:
            pass
        raise LinearUncertain("SbAttachmentCreate: malformed answer")

    # 082 (spec 2026-11-12-082 D3, D6) ------------------------------------

    async def ticket_candidates(
        self, team_key: str, *, since: str
    ) -> tuple[str, list[TicketCandidate]] | None:
        """(team id, its open issues created after `since`, newest 100);
        None when the workspace has no such team."""
        if not TEAM_KEY_RE.match(team_key):
            raise ValueError("a team key is like ENG")
        data = await self.execute(
            "SbTicketCandidates", {"team": team_key, "since": since}
        )

        def parse(d: Any) -> tuple[str, list[TicketCandidate]] | None:
            teams = _nodes(d["teams"])
            if not teams:
                return None
            t = teams[0]
            got = [
                TicketCandidate(
                    summary=_summary(n),
                    description=_opt(n["description"], _str) or "",
                    created_at=_time(n["createdAt"]),
                )
                for n in _nodes(t["issues"])
            ]
            return _uuid(t["id"]), got

        return _parse(parse, data)

    async def create_issue(
        self, *, issue_id: str, team_id: str, title: str, description: str
    ) -> IssueSummary:
        """A new issue with the id Switchboard chose (a UUID v4), so a lost
        answer is reconciled by reading that id, never sent twice."""
        _uuid_arg(issue_id)
        _uuid_arg(team_id)
        data = await self.execute(
            "SbIssueCreate",
            {"input": {"id": issue_id, "teamId": team_id, "title": title,
                       "description": description}},
            mutation=True,
        )  # fmt: skip
        got = _mutation_result(data, "issueCreate", "issue")
        out = None
        with contextlib.suppress(*_PARSE_ERRORS):
            out = _summary(got)
        if out is None:
            raise LinearUncertain("SbIssueCreate: malformed answer")
        if out.id != issue_id:
            raise LinearUncertain("SbIssueCreate: Linear answered another issue id")
        return out

    # end 082


# Transport helpers -------------------------------------------------------


async def _read_capped(resp: httpx.Response) -> bytes | None:
    declared = resp.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_RESPONSE_BYTES:
        return None
    chunks, size = [], 0
    async for chunk in resp.aiter_bytes():  # decoded: caps a zip bomb too
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _json_or_none(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def _codes(errors: list | None) -> list[str]:
    out = []
    for e in errors or ():
        ext = e.get("extensions") if isinstance(e, dict) else None
        code = ext.get("code") if isinstance(ext, dict) else None
        out.append(code if isinstance(code, str) else "")
    return out


def _has_code(errors: list | None, *codes: str) -> bool:
    return any(c in codes for c in _codes(errors))


def _first_code(errors: list) -> str:
    code = next((c for c in _codes(errors) if c), "")
    return code if _CODE_RE.match(code) else "GRAPHQL_ERROR"


def _budget(headers: httpx.Headers) -> Budget:
    remaining = reset_at = None
    raw = headers.get("x-ratelimit-requests-remaining", "").strip()
    if raw.isdigit():
        remaining = int(raw)
    raw = headers.get("x-ratelimit-requests-reset", "").strip()
    if raw.isdigit():
        try:  # epoch milliseconds, rounded up to a whole second
            seconds = -(-int(raw) // 1000)
            reset_at = datetime.fromtimestamp(seconds, UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            reset_at = None
    return Budget(remaining=remaining, reset_at=reset_at)


# Parsers: strict; any mismatch is LinearRejected("MALFORMED") ------------


class _Malformed(Exception):
    pass


_PARSE_ERRORS = (_Malformed, KeyError, TypeError, ValueError, AttributeError)


def _parse(fn, value):
    """Run a parser; any mismatch is MALFORMED. Raised after the handler, so
    the exception chain never holds a parser error quoting Linear's data."""
    try:
        return fn(value)
    except _PARSE_ERRORS:
        pass
    raise LinearRejected("MALFORMED")


def _mutation_result(data: dict, field: str, key: str) -> dict:
    """A mutation's payload. ``success: false`` is a definite refusal; an
    answer we cannot read after a sent mutation is uncertain."""
    result = data.get(field)
    if isinstance(result, dict) and result.get("success") is False:
        raise LinearRejected("NOT_SUCCESSFUL")
    if not isinstance(result, dict) or result.get("success") is not True:
        raise LinearUncertain(f"{field}: malformed answer")
    got = result.get(key)
    if not isinstance(got, dict):
        raise LinearUncertain(f"{field}: malformed answer")
    return got


def _uuid_arg(value: str) -> None:
    if not isinstance(value, str) or not UUID_RE.match(value):
        raise ValueError("a Linear id must be a UUID")


def _str(value: Any) -> str:
    if not isinstance(value, str):
        raise _Malformed
    return value


def _opt(value: Any, fn):
    return None if value is None else fn(value)


def _match(pattern: re.Pattern, value: Any) -> str:
    if not pattern.match(_str(value)):
        raise _Malformed
    return value


def _uuid(value: Any) -> str:
    return _match(UUID_RE, value)


def _url(value: Any) -> str:
    url = _str(value)
    if not url.startswith(_URL_PREFIX) or _URL_BAD.search(url) or len(url) > 2048:
        raise _Malformed
    return url


def _state_type(value: Any) -> str:
    if _str(value) not in STATE_RANK:
        raise _Malformed
    return value


def _time(value: Any) -> str:
    """Linear's ISO-8601 timestamp, normalised to one fixed-width UTC form
    (``2026-10-05T09:00:00.000+00:00``) so strings sort like times."""
    dt = datetime.fromisoformat(_str(value))
    if dt.tzinfo is None:
        raise _Malformed
    return dt.astimezone(UTC).isoformat(timespec="milliseconds")


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise _Malformed
    return value


def _nodes(connection: Any) -> list:
    nodes = connection["nodes"]
    if not isinstance(nodes, list):
        raise _Malformed
    return nodes


def _viewer(data: dict) -> Viewer:
    v, org = data["viewer"], data["organization"]
    return Viewer(
        id=_uuid(v["id"]),
        name=_str(v["name"]),
        email=_str(v["email"]),
        org_url_key=_str(org["urlKey"]),
        org_name=_str(org["name"]),
    )


def _label(node: Any) -> Label:
    return Label(
        id=_uuid(node["id"]),
        name=_str(node["name"]),
        updated_at=_time(node["updatedAt"]),  # M4L wave-1 fixes (I2)
    )


def _summary(node: Any) -> IssueSummary:
    state, team = node["state"], node["team"]
    project, assignee = node["project"], node["assignee"]
    return IssueSummary(
        id=_uuid(node["id"]),
        identifier=_match(IDENTIFIER_RE, node["identifier"]),
        title=_str(node["title"]),
        url=_url(node["url"]),
        updated_at=_time(node["updatedAt"]),
        state_id=_uuid(state["id"]),
        state_name=_str(state["name"]),
        state_type=_state_type(state["type"]),
        team_id=_uuid(team["id"]),
        team_key=_match(TEAM_KEY_RE, team["key"]),
        project_id=_opt(project, lambda p: _uuid(p["id"])),
        project_name=_opt(project, lambda p: _str(p["name"])),
        assignee_id=_opt(assignee, lambda a: _uuid(a["id"])),
        labels=tuple(_label(n) for n in _nodes(node["labels"])),
    )


def _comment(node: Any) -> Comment:
    user, bot = node["user"], node["botActor"]
    if user is not None:
        user_id, user_name, is_bot = _uuid(user["id"]), _str(user["name"]), False
    else:  # a bot, or a system comment (neither): never the operator's words
        name = _opt(bot, lambda b: _opt(b["name"], _str))
        user_id, user_name, is_bot = None, name or "Linear", True
    return Comment(
        id=_uuid(node["id"]),
        body=_str(node["body"]),
        created_at=_time(node["createdAt"]),
        user_id=user_id,
        user_name=user_name,
        bot=is_bot,
    )


def _history(node: Any) -> HistoryEntry:
    actor = node["actor"]
    added = node["addedLabelIds"]
    if added is not None and not isinstance(added, list):
        raise _Malformed
    return HistoryEntry(
        id=_uuid(node["id"]),
        created_at=_time(node["createdAt"]),
        actor_id=_opt(actor, lambda a: _uuid(a["id"])),
        added_label_ids=tuple(_uuid(i) for i in added or ()),
        actor_name=_opt(actor, lambda a: _opt(a["name"], _str)),
    )


def _detail(node: Any) -> IssueDetail:
    history = node["history"]
    entries = [_history(n) for n in _nodes(history)]
    more = _bool(history["pageInfo"]["hasPreviousPage"])
    return IssueDetail(
        summary=_summary(node),
        description=_opt(node["description"], _str) or "",
        # M4L wave-1 fixes (I6): oldest first whatever order Linear sent
        # them in; ties in createdAt by id, never by the server's order.
        comments=tuple(
            sorted(
                (_comment(n) for n in _nodes(node["comments"])),
                key=lambda c: (c.created_at, c.id),
            )
        ),
        history=tuple(sorted(entries, key=lambda h: (h.created_at, h.id))),
        creator_id=_opt(node["creator"], lambda c: _uuid(c["id"])),
        created_at=_time(node["createdAt"]),  # M4L wave-1 fixes (I2)
        history_complete=not more and len(entries) < HISTORY_WINDOW,  # I3
    )


def _page(data: dict) -> Page:
    issues = data["issues"]
    info = issues["pageInfo"]
    return Page(
        nodes=tuple(_summary(n) for n in _nodes(issues)),
        has_next=_bool(info["hasNextPage"]),
        end_cursor=_opt(info["endCursor"], _str),
    )


def _team_state(node: Any) -> TeamState:
    position = node["position"]
    if isinstance(position, bool) or not isinstance(position, int | float):
        raise _Malformed
    return TeamState(
        id=_uuid(node["id"]),
        name=_str(node["name"]),
        type=_state_type(node["type"]),
        position=float(position),
    )
