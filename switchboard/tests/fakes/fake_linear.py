"""FakeLinear: an in-process Linear GraphQL server behind ``httpx.MockTransport``
(M4L Task 2). Tests only; no network.

Strict on purpose (plan decision "the fake is strict"): a request whose query
text is not the client's constant for its operation, a variable it does not
know or a filter key ``discover_filter`` does not produce is a GraphQL
validation error, so a client change the fake does not understand fails
tests instead of passing silently.

State is plain dicts. Ids are ``uuid5(FAKE_NS, "<kind>:<n>")``, so they are
stable across runs (artifacts alias them). ``updatedAt`` comes from the
injected clock (any ``() -> datetime``; by default ``fake.clock_now``).

Fault injection: ``fail(op, kind, times=1, reset_ms=..., code=...)``, consumed
in order per operation. Kinds:

- ``ratelimited`` (HTTP 400) / ``ratelimited200`` (HTTP 200): a GraphQL
  ``RATELIMITED`` error with ``X-RateLimit-Requests-Remaining: 0`` and
  ``X-RateLimit-Requests-Reset: <reset_ms>`` (default: clock + 60 s).
- ``http429``: a bare 429 (no body; reset header unless ``reset_ms=None``).
- ``http401``, ``http403``: the status with a text body.
- ``autherror`` / ``forbidden``: HTTP 400 with ``AUTHENTICATION_ERROR`` /
  ``FORBIDDEN``.
- ``rejected``: HTTP 400 with a GraphQL error (``code``, default
  ``GRAPHQL_VALIDATION_FAILED``).
- ``http500``, ``http400``: the status with a non-JSON body.
- ``timeout`` (``httpx.ReadTimeout`` before applying), ``connect``
  (``httpx.ConnectError``), ``lost`` (apply the mutation, then
  ``httpx.ReadTimeout``), ``hang`` (never answers).
- ``garbage`` (200, not JSON), ``nodata`` (200, ``{}``), ``huge`` (200, a
  3 MB streamed body without Content-Length; ``huge_bytes_read`` counts what
  the client pulled).
- ``badencoding`` (200, ``Content-Encoding: gzip`` on a body that is not
  gzip: httpx raises ``DecodingError`` while reading it).

Every error body and every raised httpx exception carries ``CANARY`` so
tests prove Linear's text never reaches Switchboard's messages.
"""

import asyncio
import contextlib
import json
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from switchboard.linear import queries

FAKE_NS = uuid.UUID("6f1d5c3e-2a4b-4c8d-9e0f-1a2b3c4d5e6f")
T0 = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)
DEFAULT_STATES = (
    "Triage:triage",
    "Backlog:backlog",
    "Todo:unstarted",
    "In Progress:started",
    "In Review:started",
    "Done:completed",
    "Canceled:canceled",
)
FAULT_KINDS = frozenset(
    {
        "ratelimited",
        "ratelimited200",
        "http429",
        "http401",
        "http403",
        "autherror",
        "forbidden",
        "rejected",
        "http500",
        "http400",
        "timeout",
        "connect",
        "lost",
        "hang",
        "garbage",
        "nodata",
        "huge",
        "badencoding",  # M4L wave-1 fixes (I1)
    }
)
HUGE_BYTES = 3_000_000
PAGE = 50
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_VARIABLES = {
    "SbViewer": set(),
    "SbDiscover": {"filter", "after"},
    "SbIssue": {"id"},
    "SbTracked": {"ids"},
    "SbTeamStates": {"id"},
    "SbWorkspace": {"label"},
    "SbComment": {"id"},
    "SbCommentCreate": {"input"},
    "SbIssueState": {"id"},
    "SbIssueUpdateState": {"id", "stateId"},
    "SbAttachments": {"id"},
    "SbAttachmentCreate": {"input"},
    "SbTicketCandidates": {"team", "since"},  # 082
    "SbIssueCreate": {"input"},  # 082
}


class _Me:
    def __repr__(self) -> str:
        return "ME"


ME: Any = _Me()  # "the key's user" wherever a user handle is taken
_DEFAULT: Any = object()


class _Missing:
    def __repr__(self) -> str:
        return "MISSING"


@dataclass(frozen=True)
class FakeIssue:
    id: str
    identifier: str
    url: str
    title: str


@dataclass
class _Fault:
    kind: str
    times: int
    reset_ms: int | None
    code: str | None


class _GqlError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _HugeStream(httpx.AsyncByteStream):
    def __init__(self, fake: "FakeLinear") -> None:
        self.fake = fake

    async def __aiter__(self):
        chunk = b" " * 65_536
        sent = 0
        while sent < HUGE_BYTES:
            sent += len(chunk)
            self.fake.huge_bytes_read += len(chunk)
            yield chunk


def _ts(dt: datetime) -> str:
    """Linear's wire format: ``2026-10-05T09:00:00.000Z``."""
    dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _is_v4(value: str) -> bool:
    u = uuid.UUID(value)
    return u.version == 4 and u.variant == uuid.RFC_4122


def _slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "issue"


class FakeLinear:
    CANARY = "FAKE-LINEAR-CANARY-9c41"
    MISSING: Any = _Missing()

    def __init__(
        self,
        *,
        clock=None,
        org_url_key: str = "acme",
        org_name: str = "Acme",
        newest_first: bool = True,
    ) -> None:
        self.t0 = T0
        # M4L wave-1 fixes (I6): the wire order of comments and history
        # (Linear's is checked live, Task 16). The window is the newest
        # 100 / 50 either way; the client sorts.
        self.newest_first = newest_first
        self.clock_now = T0
        self.clock = clock or (lambda: self.clock_now)
        self.org_url_key = org_url_key
        self.org_name = org_name
        self.keys: set[str] = set()
        self.users: dict[str, dict] = {}  # handle -> {id, name, email}
        self.me: str | None = None
        self.teams: dict[str, dict] = {}  # key -> {id, key, states, next}
        self.labels: dict[str, str] = {}  # name -> id
        self.label_updated: dict[str, datetime] = {}  # id -> updatedAt
        self.projects: dict[str, str] = {}  # name -> id
        self.issues: dict[str, dict] = {}  # id -> issue
        self.comments: dict[str, str] = {}  # comment id -> issue id
        self.remaining = 1000
        self.headers_override: dict[str, str] | None = None
        # What the server saw, for assertions.
        self.requests: list[str] = []  # operation names, in order
        self.detail_requests: list[tuple[str, str]] = []  # ("SbIssue", ref)
        self.urls: list[str] = []
        self.threads: set[int] = set()
        self.seen_keys: set[str] = set()
        self.huge_bytes_read = 0
        self._faults: dict[str, list[_Fault]] = {}
        self._counters: dict[str, int] = {}
        self._seq = 0

    # Setup -------------------------------------------------------------

    def transport(self, key: str | None = None) -> httpx.MockTransport:
        """A transport for ``LinearClient``; ``key`` is added to the keys
        this server accepts (``accept_key``/``revoke_key`` change them)."""
        if key is not None:
            self.keys.add(key)
        return httpx.MockTransport(self._handle)

    def accept_key(self, key: str) -> None:
        self.keys.add(key)

    def revoke_key(self, key: str) -> None:
        self.keys.discard(key)

    def add_user(
        self, handle: str, name: str, *, me: bool = False, email: str | None = None
    ) -> str:
        uid = self._id("user")
        self.users[handle] = {
            "id": uid,
            "name": name,
            "email": email or f"{handle}@example.com",
        }
        if me:
            self.me = handle
        return uid

    def add_team(self, key: str, states=None, name: str | None = None) -> dict:
        team = {"id": self._id("team"), "key": key, "states": [], "next": 1}
        team["name"] = name or key  # 091 Task 7 fix: the team's display name
        for pos, spec in enumerate(states or DEFAULT_STATES):
            name, _, stype = spec.partition(":")
            team["states"].append(
                {
                    "id": self._id("state"),
                    "name": name,
                    "type": stype,
                    "position": float(pos),
                }
            )
        self.teams[key] = team
        return team

    def label(self, name: str) -> str:
        """The workspace label (case-insensitive: an existing one is reused)."""
        for existing, lid in self.labels.items():
            if existing.casefold() == name.casefold():
                return lid
        self.labels[name] = self._id("label")
        self.label_updated[self.labels[name]] = self.clock()
        return self.labels[name]

    def rename_label(self, old: str, new: str) -> None:
        """Someone renames a workspace label (bumps its ``updatedAt``)."""
        lid = self.labels.pop(old)
        self.labels[new] = lid
        self.label_updated[lid] = self.clock()

    def add_project(self, name: str) -> str:
        if name not in self.projects:
            self.projects[name] = self._id("project")
        return self.projects[name]

    def add_issue(
        self,
        team: str,
        title: str,
        *,
        assignee: Any = ME,
        labels=(),
        labelled_by: str | None = None,
        state: str | None = None,
        description: str = "",
        project: str | None = None,
        url: str | None = None,
        creator: Any = ME,
        history_complete: bool = True,
        issue_id: str | None = None,  # 082: SbIssueCreate's own id
    ) -> FakeIssue:
        """A new issue. Labels are added by ``labelled_by`` (a history entry)
        or, when it is None, set at creation by ``creator`` (no entry, as in
        Linear). ``history_complete=False`` hides the history it has now and
        reports ``hasPreviousPage``."""
        t = self.teams[team]
        identifier = f"{team}-{t['next']}"
        t["next"] += 1
        now = self.clock()
        iid = issue_id or self._id("issue")  # 082
        st = (
            self._state(t, state)
            if state
            else next(
                (s for s in t["states"] if s["type"] == "unstarted"), t["states"][0]
            )
        )
        issue = {
            "id": iid,
            "identifier": identifier,
            "title": title,
            "description": description,
            "url": url
            or f"https://linear.app/{self.org_url_key}/issue/{identifier}/{_slug(title)}",
            "team": team,
            "state_id": st["id"],
            "assignee": self._user_id(assignee),
            "labels": [],
            "project": project,
            "creator": self._user_id(creator),
            "createdAt": now,
            "updatedAt": now,
            "comments": [],
            "history": [],
            "history_hidden": 0,
            "attachments": [],
            "overrides": {},
            "seq": self._next_seq(),
        }
        if project is not None:
            self.add_project(project)
        self.issues[iid] = issue
        label_ids = [self.label(n) for n in labels]
        issue["labels"] = list(label_ids)
        if label_ids and labelled_by is not None:
            self._history(issue, labelled_by, added=label_ids)
        if not history_complete:
            issue["history_hidden"] = len(issue["history"])
        return FakeIssue(iid, identifier, issue["url"], title)

    # Changes made "in Linear" by people --------------------------------

    def comment(
        self,
        issue_id: str,
        body: str,
        *,
        by: Any = ME,
        bot: str | None = None,
        system: bool = False,
        comment_id: str | None = None,
    ) -> str:
        """A comment by a user (``by``), a bot (``bot="GitHub"``) or Linear
        itself (``system=True``: no user, no bot actor)."""
        issue = self.issues[issue_id]
        cid = comment_id or self._id("comment")
        user = None if (bot or system) else self._user(by)
        issue["comments"].append(
            {
                "id": cid,
                "body": body,
                "createdAt": self.clock(),
                "user": None
                if user is None
                else {"id": user["id"], "name": user["name"]},
                "botActor": {"name": bot} if bot else None,
            }
        )
        self.comments[cid] = issue_id
        self._touch(issue)
        return cid

    def add_label(self, issue_id: str, name: str, *, by: Any = ME) -> None:
        issue = self.issues[issue_id]
        lid = self.label(name)
        if lid not in issue["labels"]:
            issue["labels"].append(lid)
        self._history(issue, by, added=[lid])
        self._touch(issue)

    def remove_label(self, issue_id: str, name: str, *, by: Any = ME) -> None:
        issue = self.issues[issue_id]
        lid = self.label(name)
        issue["labels"] = [x for x in issue["labels"] if x != lid]
        self._history(issue, by)
        self._touch(issue)

    def move(self, issue_id: str, state_name: str, *, by: Any = ME) -> None:
        issue = self.issues[issue_id]
        issue["state_id"] = self._state(self.teams[issue["team"]], state_name)["id"]
        self._history(issue, by)
        self._touch(issue)

    def edit(
        self,
        issue_id: str,
        *,
        title: str | None = None,
        description: str | None = None,
        by: Any = ME,
    ) -> None:
        issue = self.issues[issue_id]
        if title is not None:
            issue["title"] = title
        if description is not None:
            issue["description"] = description
        self._history(issue, by)
        self._touch(issue)

    def assign(self, issue_id: str, handle: Any, *, by: Any = ME) -> None:
        issue = self.issues[issue_id]
        issue["assignee"] = self._user_id(handle)
        self._history(issue, by)
        self._touch(issue)

    def rename_state(self, team: str, old: str, new: str) -> None:
        self._state(self.teams[team], old)["name"] = new

    def tamper(self, issue_id: str, **fields: Any) -> None:
        """Override fields of the issue's GraphQL node as served
        (``FakeLinear.MISSING`` drops the field), to test strict parsing."""
        self.issues[issue_id]["overrides"].update(fields)

    # Faults --------------------------------------------------------------

    def fail(
        self,
        op: str,
        kind: str,
        times: int = 1,
        *,
        reset_ms: Any = _DEFAULT,
        code: str | None = None,
    ) -> None:
        if op not in queries.OPERATIONS:
            raise ValueError(f"unknown operation {op}")
        if kind not in FAULT_KINDS:
            raise ValueError(f"unknown fault {kind}")
        if reset_ms is _DEFAULT:
            reset_ms = int((self.clock() + timedelta(seconds=60)).timestamp() * 1000)
        self._faults.setdefault(op, []).append(_Fault(kind, times, reset_ms, code))

    def clear_faults(self) -> None:
        self._faults.clear()

    # Inspection ----------------------------------------------------------

    def comments_on(self, issue_id: str) -> list[str]:
        """Comment bodies, oldest first."""
        return [c["body"] for c in self._sorted_comments(self.issues[issue_id])]

    def comment_heads(self, issue_id: str) -> list[str]:
        return [b.split("\n", 1)[0] for b in self.comments_on(issue_id)]

    def state_of(self, issue_id: str) -> str:
        issue = self.issues[issue_id]
        return self._state_by_id(issue)["name"]

    def attachments_on(self, issue_id: str) -> list[tuple[str, str, str]]:
        return [
            (a["url"], a["title"], a["subtitle"])
            for a in self.issues[issue_id]["attachments"]
        ]

    def mutations(self) -> list[str]:
        return [op for op in self.requests if op in queries.MUTATIONS]

    # The server ----------------------------------------------------------

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.threads.add(threading.get_ident())
        self.urls.append(str(request.url))
        key = request.headers.get("authorization")
        if key is not None:
            self.seen_keys.add(key)
        try:
            body = json.loads(request.content)
        except ValueError:
            return self._error(400, "GRAPHQL_PARSE_FAILED", "body is not JSON")
        op = body.get("operationName") if isinstance(body, dict) else None
        self.requests.append(op)
        if key is None or key not in self.keys:
            return httpx.Response(401, text=f"unauthorized {self.CANARY}")
        variables = body.get("variables") or {}
        if (
            op not in queries.OPERATIONS
            or body.get("query") != queries.OPERATIONS[op]
            or not isinstance(variables, dict)
            or set(variables) != _VARIABLES[op]
        ):
            return self._error(400, "GRAPHQL_VALIDATION_FAILED", "unknown document")
        if op == "SbIssue":
            self.detail_requests.append(("SbIssue", variables.get("id")))
        fault = self._take_fault(op)
        if fault is not None:
            return await self._fault(fault, op, variables, request)
        try:
            data = getattr(self, f"_op_{op}")(variables)
        except _GqlError as exc:
            return self._error(400, exc.code, exc.message)
        return self._json(200, {"data": data})

    def _take_fault(self, op: str) -> _Fault | None:
        pending = self._faults.get(op)
        if not pending:
            return None
        fault = pending[0]
        fault.times -= 1
        if fault.times <= 0:
            pending.pop(0)
        return fault

    async def _fault(
        self, fault: _Fault, op: str, variables: dict, request: httpx.Request
    ) -> httpx.Response:
        k = fault.kind
        limit = {"X-RateLimit-Requests-Remaining": "0"}
        if fault.reset_ms is not None:
            limit["X-RateLimit-Requests-Reset"] = str(fault.reset_ms)
        if k in ("ratelimited", "ratelimited200"):
            status = 200 if k == "ratelimited200" else 400
            return self._error(status, "RATELIMITED", "rate limited", headers=limit)
        if k == "http429":
            return httpx.Response(429, headers=limit)
        if k in ("http401", "http403", "http500", "http400"):
            return httpx.Response(int(k[4:]), text=f"<html>{self.CANARY}</html>")
        if k == "autherror":
            return self._error(400, "AUTHENTICATION_ERROR", "bad key")
        if k == "forbidden":
            return self._error(400, "FORBIDDEN", "forbidden")
        if k == "rejected":
            return self._error(400, fault.code or "GRAPHQL_VALIDATION_FAILED", "no")
        if k == "timeout":
            raise httpx.ReadTimeout(f"timed out {self.CANARY}", request=request)
        if k == "connect":
            raise httpx.ConnectError(f"refused {self.CANARY}", request=request)
        if k == "lost":  # applied, then the answer never arrives
            with contextlib.suppress(_GqlError):
                getattr(self, f"_op_{op}")(variables)
            raise httpx.ReadTimeout(f"lost {self.CANARY}", request=request)
        if k == "hang":
            await asyncio.sleep(3600)
        if k == "garbage":
            return httpx.Response(200, text=f"<html>{self.CANARY}</html>")
        if k == "nodata":
            return self._json(200, {})
        if k == "badencoding":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip"},
                content=f"not gzip {self.CANARY}".encode(),
            )
        # huge
        return httpx.Response(200, stream=_HugeStream(self))

    def _headers(self) -> dict[str, str]:
        reset = int((self.clock() + timedelta(hours=1)).timestamp() * 1000)
        headers = {
            "X-RateLimit-Requests-Remaining": str(self.remaining),
            "X-RateLimit-Requests-Reset": str(reset),
        }
        if self.headers_override is not None:
            headers = dict(self.headers_override)
        return headers

    def _json(self, status: int, payload: dict, headers=None) -> httpx.Response:
        return httpx.Response(status, json=payload, headers=headers or self._headers())

    def _error(self, status: int, code: str, message: str, headers=None):
        payload = {
            "errors": [
                {"message": f"{message} {self.CANARY}", "extensions": {"code": code}}
            ],
            "data": None,
        }
        return self._json(status, payload, headers)

    # Operations ------------------------------------------------------------

    def _op_SbViewer(self, v: dict) -> dict:
        user = self._user(ME)
        return {
            "viewer": {"id": user["id"], "name": user["name"], "email": user["email"]},
            "organization": {"urlKey": self.org_url_key, "name": self.org_name},
        }

    def _op_SbDiscover(self, v: dict) -> dict:
        try:
            return self._discover(v)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "filter") from None

    def _discover(self, v: dict) -> dict:
        f = v["filter"]
        # 041: `labels` is left out when the poller takes every assigned issue
        if not isinstance(f, dict) or not {"assignee", "state"} <= set(f):
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "filter")
        if set(f) - {"assignee", "labels", "state", "updatedAt"}:
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "unknown filter key")
        label = None
        if "labels" in f:
            label = f["labels"].get("some", {}).get("name", {}).get("eqIgnoreCase")
            if (
                f["labels"] != {"some": {"name": {"eqIgnoreCase": label}}}
                or not isinstance(label, str)
            ):
                raise _GqlError("GRAPHQL_VALIDATION_FAILED", "filter shape")
        # end 041
        nin = f["state"].get("type", {}).get("nin")
        if (
            f["assignee"] != {"isMe": {"eq": True}}
            or f["state"] != {"type": {"nin": nin}}
            or not isinstance(nin, list)
        ):
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "filter shape")
        since = None
        if "updatedAt" in f:
            gt = f["updatedAt"].get("gt") if isinstance(f["updatedAt"], dict) else None
            if set(f["updatedAt"]) != {"gt"} or not isinstance(gt, str):
                raise _GqlError("GRAPHQL_VALIDATION_FAILED", "updatedAt")
            since = datetime.fromisoformat(gt)
        me = self._user(ME)["id"]
        hits = [
            i
            for i in self.issues.values()
            if i["assignee"] == me
            and (
                label is None  # 041
                or any(
                    self._label_name(lid).casefold() == label.casefold()
                    for lid in i["labels"]
                )
            )
            and self._state_by_id(i)["type"] not in nin
            and (since is None or i["updatedAt"] > since)
        ]
        hits.sort(key=lambda i: (i["updatedAt"], i["seq"]))
        start = 0
        if v["after"] is not None:
            m = re.fullmatch(r"cursor-(\d+)", str(v["after"]))
            if not m:
                raise _GqlError("INVALID_INPUT", "bad cursor")
            start = int(m.group(1)) + 1
        page = hits[start : start + PAGE]
        end = start + len(page) - 1
        return {
            "issues": {
                "nodes": [self._summary_node(i) for i in page],
                "pageInfo": {
                    "hasNextPage": start + PAGE < len(hits),
                    "endCursor": f"cursor-{end}" if page else None,
                },
            }
        }

    def _op_SbIssue(self, v: dict) -> dict:
        return {"issue": self._detail_node(self._find_issue(v["id"]))}

    def _op_SbTracked(self, v: dict) -> dict:
        ids = v["ids"]
        if not isinstance(ids, list) or len(ids) > PAGE:
            raise _GqlError("INVALID_INPUT", "ids")
        found = [self.issues[i] for i in ids if i in self.issues]
        return {"issues": {"nodes": [self._detail_node(i) for i in found]}}

    def _op_SbTeamStates(self, v: dict) -> dict:
        team = next((t for t in self.teams.values() if t["id"] == v["id"]), None)
        if team is None:
            raise _GqlError("INVALID_INPUT", "Entity not found: Team")
        return {"team": {"states": {"nodes": [dict(s) for s in team["states"]]}}}

    def _op_SbWorkspace(self, v: dict) -> dict:
        teams = [
            {
                "key": t["key"],
                # 091 Task 7 fix: create_issue resolves a team by key or name
                "id": t["id"],
                "name": t["name"],
                # end 091 Task 7 fix
                "states": {"nodes": [{"name": s["name"]} for s in t["states"]]},
            }
            for t in self.teams.values()
        ]
        want = str(v["label"]).casefold()
        labels = [{"name": n} for n in self.labels if n.casefold() == want]
        return {"teams": {"nodes": teams}, "issueLabels": {"nodes": labels}}

    def _op_SbComment(self, v: dict) -> dict:
        if v["id"] not in self.comments:
            raise _GqlError("INVALID_INPUT", "Entity not found: Comment")
        issue = self.issues[self.comments[v["id"]]]
        node = next(c for c in issue["comments"] if c["id"] == v["id"])
        user = node["user"]
        return {
            "comment": {
                "id": v["id"],
                "user": None if user is None else {"id": user["id"]},
            },
            "viewer": {"id": self._user(ME)["id"]},
        }

    def _op_SbCommentCreate(self, v: dict) -> dict:
        inp = v["input"]
        if not isinstance(inp, dict) or set(inp) != {"id", "issueId", "body"}:
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "CommentCreateInput")
        if not _UUID_RE.match(str(inp["id"])) or not _is_v4(str(inp["id"])):
            # M4L wave-1 fixes (I4): Linear documents the id as a UUID v4.
            raise _GqlError("INVALID_INPUT", "id must be a UUID v4")
        if inp["id"] in self.comments:
            raise _GqlError("INVALID_INPUT", "a comment with this id exists")
        issue = self._find_issue(inp["issueId"])
        self.comment(issue["id"], str(inp["body"]), by=ME, comment_id=inp["id"])
        self._history(issue, ME)
        return {"commentCreate": {"success": True, "comment": {"id": inp["id"]}}}

    def _op_SbIssueState(self, v: dict) -> dict:
        issue = self._find_issue(v["id"])
        st = self._state_by_id(issue)
        return {
            "issue": {
                "state": {"id": st["id"], "type": st["type"]},
                "team": {"id": self.teams[issue["team"]]["id"]},
            }
        }

    def _op_SbIssueUpdateState(self, v: dict) -> dict:
        issue = self._find_issue(v["id"])
        team = self.teams[issue["team"]]
        st = next((s for s in team["states"] if s["id"] == v["stateId"]), None)
        if st is None:
            raise _GqlError("INVALID_INPUT", "state is not in the issue's team")
        issue["state_id"] = st["id"]
        self._history(issue, ME)
        self._touch(issue)
        return {"issueUpdate": {"success": True, "issue": {"state": dict(st)}}}

    def _op_SbAttachments(self, v: dict) -> dict:
        issue = self._find_issue(v["id"])
        nodes = [{"url": a["url"]} for a in issue["attachments"]]
        return {"issue": {"attachments": {"nodes": nodes}}}

    def _op_SbAttachmentCreate(self, v: dict) -> dict:
        inp = v["input"]
        if not isinstance(inp, dict) or set(inp) != {
            "issueId",
            "url",
            "title",
            "subtitle",
        }:
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "AttachmentCreateInput")
        issue = self._find_issue(inp["issueId"])
        found = next((a for a in issue["attachments"] if a["url"] == inp["url"]), None)
        if found is None:  # Linear upserts by (issue, url)
            found = {"id": self._id("attachment"), "url": inp["url"]}
            issue["attachments"].append(found)
        found.update(title=inp["title"], subtitle=inp["subtitle"])
        self._history(issue, ME)
        self._touch(issue)
        return {
            "attachmentCreate": {"success": True, "attachment": {"id": found["id"]}}
        }

    # 082 (spec 2026-11-12-082 D3, D6)
    def _op_SbTicketCandidates(self, v: dict) -> dict:
        key, since = v["team"], v["since"]
        if not isinstance(key, str) or not isinstance(since, str):
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "variables")
        try:
            after = datetime.fromisoformat(since)
        except ValueError:
            raise _GqlError("INVALID_INPUT", "since") from None
        team = self.teams.get(key)
        if team is None:
            return {"teams": {"nodes": []}}
        hits = [
            i for i in self.issues.values()
            if i["team"] == key and i["createdAt"] > after
            and self._state_by_id(i)["type"] not in ("completed", "canceled")
        ]  # fmt: skip
        hits.sort(key=lambda i: (i["createdAt"], i["seq"]), reverse=True)
        nodes = [
            {**self._summary_node(i), "description": i["description"],
             "createdAt": _ts(i["createdAt"])}
            for i in hits[:100]
        ]  # fmt: skip
        return {"teams": {"nodes": [
            {"id": team["id"], "key": key, "issues": {"nodes": nodes}}
        ]}}  # fmt: skip

    def _op_SbIssueCreate(self, v: dict) -> dict:
        inp = v["input"]
        if not isinstance(inp, dict) or set(inp) != {
            "id", "teamId", "title", "description"
        }:  # fmt: skip
            raise _GqlError("GRAPHQL_VALIDATION_FAILED", "IssueCreateInput")
        if not _UUID_RE.match(str(inp["id"])) or not _is_v4(str(inp["id"])):
            raise _GqlError("INVALID_INPUT", "id must be a UUID v4")
        if inp["id"] in self.issues:
            raise _GqlError("INVALID_INPUT", "an issue with this id exists")
        key = next((k for k, t in self.teams.items() if t["id"] == inp["teamId"]), None)
        if key is None:
            raise _GqlError("INVALID_INPUT", "Entity not found: Team")
        self.add_issue(
            key, str(inp["title"]), assignee=None, description=str(inp["description"]),
            creator=ME, issue_id=inp["id"],
        )  # fmt: skip
        issue = self.issues[inp["id"]]
        return {"issueCreate": {"success": True, "issue": self._summary_node(issue)}}

    # end 082

    # Nodes -----------------------------------------------------------------

    def _summary_node(self, issue: dict) -> dict:
        return self._apply_overrides(issue, self._raw_summary(issue))

    def _raw_summary(self, issue: dict) -> dict:
        st = self._state_by_id(issue)
        team = self.teams[issue["team"]]
        project = issue["project"]
        node = {
            "id": issue["id"],
            "identifier": issue["identifier"],
            "title": issue["title"],
            "url": issue["url"],
            "updatedAt": _ts(issue["updatedAt"]),
            "state": {"id": st["id"], "name": st["name"], "type": st["type"]},
            "team": {"id": team["id"], "key": team["key"]},
            "project": None
            if project is None
            else {"id": self.projects[project], "name": project},
            "assignee": None
            if issue["assignee"] is None
            else {"id": issue["assignee"]},
            "labels": {
                "nodes": [
                    {
                        "id": lid,
                        "name": self._label_name(lid),
                        "updatedAt": _ts(self.label_updated[lid]),
                    }
                    for lid in issue["labels"]
                ]
            },
        }
        return node

    def _detail_node(self, issue: dict) -> dict:
        node = self._raw_summary(issue)
        comments = self._sorted_comments(issue)[-100:]
        visible = issue["history"][issue["history_hidden"] :]
        history = visible[-50:]
        node.update(
            description=issue["description"],
            createdAt=_ts(issue["createdAt"]),
            creator=None if issue["creator"] is None else {"id": issue["creator"]},
            # The wire order is `newest_first` (I6): the client must sort.
            comments={
                "nodes": [
                    {**c, "createdAt": _ts(c["createdAt"])}
                    for c in self._wire(comments)
                ]
            },
            history={
                "nodes": [
                    {**h, "createdAt": _ts(h["createdAt"])} for h in self._wire(history)
                ],
                "pageInfo": {
                    "hasPreviousPage": issue["history_hidden"] > 0 or len(visible) > 50
                },
            },
        )
        return self._apply_overrides(issue, node)

    def _wire(self, items: list[dict]) -> list[dict]:
        return items[::-1] if self.newest_first else list(items)

    def _apply_overrides(self, issue: dict, node: dict) -> dict:
        for field, value in issue["overrides"].items():
            if value is self.MISSING:
                node.pop(field, None)
            else:
                node[field] = value
        return node

    # Helpers ---------------------------------------------------------------

    def _id(self, kind: str) -> str:
        n = self._counters.get(kind, 0) + 1
        self._counters[kind] = n
        return str(uuid.uuid5(FAKE_NS, f"{kind}:{n}"))

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _user(self, handle: Any) -> dict:
        if handle is ME:
            if self.me is None:
                raise _GqlError("AUTHENTICATION_ERROR", "no viewer")
            handle = self.me
        return self.users[handle]

    def _user_id(self, handle: Any) -> str | None:
        return None if handle is None else self._user(handle)["id"]

    def _label_name(self, lid: str) -> str:
        return next(n for n, i in self.labels.items() if i == lid)

    def _state(self, team: dict, name: str) -> dict:
        return next(s for s in team["states"] if s["name"] == name)

    def _state_by_id(self, issue: dict) -> dict:
        team = self.teams[issue["team"]]
        return next(s for s in team["states"] if s["id"] == issue["state_id"])

    def _sorted_comments(self, issue: dict) -> list[dict]:
        return sorted(issue["comments"], key=lambda c: c["createdAt"])

    def _find_issue(self, ref: Any) -> dict:
        for issue in self.issues.values():
            if ref in (issue["id"], issue["identifier"]):
                return issue
        raise _GqlError("INVALID_INPUT", "Entity not found: Issue")

    def _history(self, issue: dict, by: Any, *, added=()) -> None:
        user = self._user(by)
        issue["history"].append(
            {
                "id": self._id("history"),
                "createdAt": self.clock(),
                "actor": {"id": user["id"], "name": user["name"]},
                "addedLabelIds": list(added) if added else None,
            }
        )

    def _touch(self, issue: dict) -> None:
        issue["updatedAt"] = max(issue["updatedAt"], self.clock())
        issue["seq"] = self._next_seq()
