"""048 Task 3: the Agents read API (spec 2026-11-03-048-050 §3.4; plan P8,
P9).

Two sources, one list: every run (`runs`, role derived in one query) and
every agent session (`agent_sessions`, core/agent_sessions.py).

- `GET /agents?role=&repo=&state=&limit=`: `{agents, short}`. Live ones
  first (state not ended/failed), then newest first; started within the
  last WINDOW_DAYS (a live one of any age is kept, plan P9); `limit`
  default 200, max 500. Short sessions (tool-less one-turn calls) come in
  `short`, the newest SHORT_MAX. `role` matches a role or its first word
  ("agent" matches "agent · build").
- `GET /agents/{id}`: one row plus `parent_id` and `worktree`.
- `GET /agents/{id}/transcript`, `/transcript/stream`,
  `/transcript/{seq}/body`: for a run id, the run routes' own functions
  (transcript_api); for an `ag_` id the same shapes over `agent_transcript`,
  the state frame being the session's status.

Reads only, on the event loop (short indexed queries).
"""

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from switchboard.core import agent_ask, agent_sessions
from switchboard.core.model_call import ModelClient
from switchboard.core.models import Run
from switchboard.core.runs import RunManager
from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso
from switchboard.web import transcript_api
from switchboard.web.auth import check_same_origin
from switchboard.web.health_api import minutes_between
from switchboard.web.models import TranscriptPage
from switchboard.web.stream import EventStreams, Feed
from switchboard.web.workspace_api import last_line, session_state

WINDOW_DAYS = 7
LIMIT_DEFAULT = 200
LIMIT_MAX = 500
SHORT_MAX = 50
ENDED = ("ended", "failed")
CLOSED_TASK = ("done", "cancelled")

AgentState = Literal["running", "quiet", "waiting", "idle", "failed", "ended"]


class AgentRowOut(BaseModel):
    id: str  # a run id (r_…) or an agent session id (ag_…)
    source: Literal["run", "session"]
    role: str  # "agent · build", "helper · review", "jam", "orchestrator", …
    label: str  # the task title, or the session's label
    repo: str | None
    task_id: str | None
    account: str | None
    state: AgentState  # a run's session_state word; running/ended/failed
    started_at: str
    ended_at: str | None
    last_line: str
    run_id: str | None  # null for a session
    can_steer: bool  # a live or idle run whose task is not closed
    cost_usd: float | None


class AgentDetailOut(AgentRowOut):
    parent_id: str | None  # the agent an ask is about
    worktree: str | None


class AgentsOut(BaseModel):
    agents: list[AgentRowOut]
    short: list[AgentRowOut]  # tool-less one-turn calls, newest first


def is_session(agent_id: str) -> bool:
    return agent_id.startswith("ag_")


def session_body_url(agent_id: str, seq: int) -> str:
    return f"/api/agents/{agent_id}/transcript/{seq}/body"


# --- rows --------------------------------------------------------------------

_RUNS = (
    "SELECT r.*, t.title AS t_title, t.repo AS t_repo, t.mode AS t_mode,"
    " t.workflow AS t_workflow, t.status AS t_status,"
    " ca.capability AS capability, hr.kind AS helper_kind,"
    " cl.role AS crew_role, cl.name AS crew_name,"  # 088 T17
    " EXISTS(SELECT 1 FROM jams j WHERE j.task_id = t.id) AS is_jam"
    " FROM runs r JOIN tasks t ON t.id = r.task_id"
    " LEFT JOIN compose_agents ca ON ca.agent_id = r.task_id"
    " LEFT JOIN helper_requests hr ON hr.child_task_id = r.task_id"
    # 088 T17: a crew loop's run (its task is the loop's)
    " LEFT JOIN crew_loops cl ON cl.task_id = r.task_id"
    # end 088 T17
)


def run_role(row: Any) -> str:
    """Spec §3.3 / plan P8, from one row of `_RUNS`."""
    if row["crew_role"]:  # 088 T17
        return f"crew · {row['crew_role']}"
    if row["capability"]:
        return f"agent · {row['capability']}"
    if row["helper_kind"]:
        return f"helper · {row['helper_kind']}"
    if row["is_jam"]:
        return "jam"
    if row["t_workflow"] == "review_stack":
        return "stack review"
    return f"task · {row['t_mode']}"


def _run_rows(
    core: Core, where: str, args: tuple[Any, ...], *, now: datetime, quiet_after: int
) -> list[AgentDetailOut]:
    rows = core.conn.execute(f"{_RUNS} WHERE {where}", args).fetchall()
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = ", ".join("?" * len(ids))
    pending = {
        r["run_id"]
        for r in core.conn.execute(
            "SELECT run_id FROM questions WHERE status = 'pending'"
            f" AND run_id IN ({marks})",
            ids,
        )
    }
    output = {
        r["run_id"]: r["last_output_at"]
        for r in core.conn.execute(
            "SELECT run_id, last_output_at FROM run_heartbeats"
            f" WHERE run_id IN ({marks})",
            ids,
        )
    }
    fields = set(Run.__dataclass_fields__)
    out = []
    for row in rows:
        run = Run(**{k: row[k] for k in fields})
        word, _ = session_state(
            run, run.id in pending, minutes_between(output.get(run.id), now),
            now=now, quiet_after=quiet_after,
        )  # fmt: skip
        out.append(
            AgentDetailOut(
                id=run.id, source="run", role=run_role(row),
                label=row["crew_name"] or row["t_title"],  # 088 T17
                repo=row["t_repo"], task_id=run.task_id, account=run.account,
                state=word, started_at=run.created_at,
                ended_at=run.last_activity_at if word in ENDED else None,
                last_line=last_line(core, run.id), run_id=run.id,
                can_steer=word not in ENDED and row["t_status"] not in CLOSED_TASK
                and not row["crew_role"],  # 088 T17: crew drives a crew loop
                cost_usd=None, parent_id=None, worktree=run.worktree,
            )
        )  # fmt: skip
    return out


def session_row(row: Any) -> AgentDetailOut:
    status = row["status"]
    return AgentDetailOut(
        id=row["id"], source="session", role=row["kind"], label=row["label"],
        repo=row["repo"], task_id=row["task_id"], account=row["account"],
        state="ended" if status == "done" else status,
        started_at=row["started_at"], ended_at=row["ended_at"],
        last_line=row["last_line"], run_id=None, can_steer=False,
        cost_usd=row["cost_usd"], parent_id=row["parent_id"], worktree=None,
    )  # fmt: skip


def _matches(row: AgentRowOut, role: str | None, repo: str | None, state: str | None):
    if role and row.role != role and row.role.split(" · ")[0] != role:
        return False
    if repo and row.repo != repo:
        return False
    return not (state and row.state != state)


def _order(rows: list[AgentRowOut]) -> list[AgentRowOut]:
    rows = sorted(rows, key=lambda r: r.started_at, reverse=True)
    return [r for r in rows if r.state not in ENDED] + [
        r for r in rows if r.state in ENDED
    ]


def list_agents(
    manager: RunManager,
    *,
    role: str | None = None,
    repo: str | None = None,
    state: str | None = None,
    limit: int = LIMIT_DEFAULT,
) -> AgentsOut:
    core = manager.core
    now = core.clock()
    since = iso(now - timedelta(days=WINDOW_DAYS))
    quiet_after = manager.config.settings.silent_minutes()
    runs = _run_rows(
        core,
        "r.created_at >= ? OR r.status IN ('starting', 'running', 'waiting', 'idle')",
        (since,),
        now=now,
        quiet_after=quiet_after,
    )
    sessions = [
        session_row(r)
        for r in core.conn.execute(
            "SELECT * FROM agent_sessions WHERE short = 0"
            " AND (started_at >= ? OR status = 'running')",
            (since,),
        )
    ]
    rows = [r for r in [*runs, *sessions] if _matches(r, role, repo, state)]
    short = [
        session_row(r)
        for r in core.conn.execute(
            "SELECT * FROM agent_sessions WHERE short = 1 AND started_at >= ?"
            " ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (since, SHORT_MAX),
        )
    ]
    short = [r for r in short if _matches(r, role, repo, state)]
    strip = AgentRowOut.model_fields
    return AgentsOut(
        agents=[
            AgentRowOut(**r.model_dump(include=set(strip)))
            for r in _order(rows)[:limit]
        ],
        short=[AgentRowOut(**r.model_dump(include=set(strip))) for r in short],
    )


def get_agent(manager: RunManager, agent_id: str) -> AgentDetailOut:
    """NotFound for an unknown id."""
    core = manager.core
    if is_session(agent_id):
        return session_row(agent_sessions.get(core, agent_id))
    got = _run_rows(
        core, "r.id = ?", (agent_id,), now=core.clock(),
        quiet_after=manager.config.settings.silent_minutes(),
    )  # fmt: skip
    if not got:
        raise NotFound(f"agent {agent_id}")
    return got[0]


# --- a session's transcript --------------------------------------------------


def session_page(
    core: Core, agent_id: str, before: int | None, limit: int
) -> TranscriptPage:
    rows = core.conn.execute(
        "SELECT * FROM agent_transcript WHERE agent_id = ? AND (? IS NULL OR seq < ?)"
        " ORDER BY seq DESC LIMIT ?",
        (agent_id, before, before, limit),
    ).fetchall()
    rows = list(reversed(rows))
    full = len(rows) == limit and rows and rows[0]["seq"] > 1
    return TranscriptPage(
        entries=[transcript_api.entry(agent_id, r, url=session_body_url) for r in rows],
        next_before=rows[0]["seq"] if full else None,
        legacy=False,
    )


def session_feed(core: Core, agent_id: str) -> Feed:
    def fetch(after: int, batch: int) -> list[tuple[int, str]]:
        rows = core.conn.execute(
            "SELECT * FROM agent_transcript WHERE agent_id = ? AND seq > ?"
            " ORDER BY seq LIMIT ?",
            (agent_id, after, batch),
        ).fetchall()
        return [
            (
                r["seq"],
                transcript_api.entry(
                    agent_id, r, url=session_body_url
                ).model_dump_json(),
            )
            for r in rows
        ]

    def last() -> int:
        row = core.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM agent_transcript WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        return int(row[0])

    def state() -> str:
        return json.dumps({"status": agent_sessions.get(core, agent_id)["status"]})

    return Feed(fetch=fetch, last=last, state=state)


# --- routes ------------------------------------------------------------------


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=agent_ask.QUESTION_MAX)


class AskOut(BaseModel):
    ask_id: str  # the ask session: its transcript carries the answer


def asked_of(agent: AgentDetailOut) -> agent_ask.Asked:
    return agent_ask.Asked(
        id=agent.id, source=agent.source, role=agent.role, label=agent.label,
        task_id=agent.task_id, repo=agent.repo, worktree=agent.worktree,
    )  # fmt: skip


def add_routes(
    router: APIRouter,
    manager: RunManager,
    streams: EventStreams,
    found: Callable[..., Any],
    ask_client: Callable[[], Any] | None = None,  # 048 Task 4
) -> None:
    core = manager.core
    answering: set[asyncio.Task[None]] = set()  # 048 Task 4: kept alive

    # 048 Task 4: Ask (spec §3.5)
    def start_ask(agent_id: str, question: str, kind: str) -> AskOut:
        agent = found(get_agent, manager, agent_id)
        client = ask_client() if ask_client is not None else None
        if client is None:
            client = ModelClient(core, manager.config)
        asked = asked_of(agent)
        settings = manager.config.settings
        try:
            ask_id = agent_ask.begin(
                core, settings, client, asked, question, kind=kind
            )
        except agent_ask.AskRefused as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise HTTPException(exc.status, exc.detail, headers=headers) from exc
        task = asyncio.create_task(
            agent_ask.answer(core, settings, client, asked, ask_id, question)
        )
        answering.add(task)
        task.add_done_callback(answering.discard)
        return AskOut(ask_id=ask_id)

    @router.post("/agents/{agent_id}/ask", status_code=202)
    async def agent_ask_route(agent_id: str, body: AskIn) -> AskOut:
        if not body.question.strip():
            raise HTTPException(422, "the question is empty")
        return start_ask(agent_id, body.question, "ask")

    # 050 Task 2: Explain (spec §5), an Ask with Core's fixed question
    @router.post("/agents/{agent_id}/explain", status_code=202)
    async def agent_explain_route(agent_id: str) -> AskOut:
        return start_ask(agent_id, agent_ask.EXPLAIN_QUESTION, "explain")

    # end 050 Task 2

    @router.get("/agents/{agent_id}/asks")
    async def agent_asks(agent_id: str) -> list[AgentRowOut]:
        """The asks about this agent, oldest first (the view lists them
        above the composer, newest last)."""
        found(get_agent, manager, agent_id)
        marks = ", ".join("?" * len(agent_ask.ASK_KINDS))
        return [
            AgentRowOut(
                **session_row(r).model_dump(include=set(AgentRowOut.model_fields))
            )
            for r in core.conn.execute(
                f"SELECT * FROM agent_sessions WHERE parent_id = ?"
                f" AND kind IN ({marks}) ORDER BY started_at, rowid",
                (agent_id, *agent_ask.ASK_KINDS),
            )
        ]

    # end 048 Task 4

    @router.get("/agents")
    async def agents_list(
        role: str | None = Query(default=None, max_length=100),
        repo: str | None = Query(default=None, max_length=100),
        state: str | None = Query(default=None, max_length=20),
        limit: int = Query(default=LIMIT_DEFAULT, ge=1, le=LIMIT_MAX),
    ) -> AgentsOut:
        return list_agents(manager, role=role, repo=repo, state=state, limit=limit)

    @router.get("/agents/{agent_id}")
    async def agent_detail(agent_id: str) -> AgentDetailOut:
        return found(get_agent, manager, agent_id)

    @router.get("/agents/{agent_id}/transcript")
    async def agent_transcript(
        agent_id: str,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=transcript_api.PAGE_MAX),
    ) -> TranscriptPage:
        if is_session(agent_id):
            found(agent_sessions.get, core, agent_id)
            return session_page(core, agent_id, before, limit)
        found(core.get_run, agent_id)
        return transcript_api.page(core, agent_id, before, limit)

    @router.get(
        "/agents/{agent_id}/transcript/stream",
        dependencies=[Depends(check_same_origin)],
        response_class=StreamingResponse,
        responses={200: {"content": {"text/event-stream": {}}}},
    )
    async def agent_transcript_stream(
        agent_id: str,
        after: int | None = Query(default=None, ge=0),
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        if is_session(agent_id):
            found(agent_sessions.get, core, agent_id)
            feed = session_feed(core, agent_id)
        else:
            found(core.get_run, agent_id)
            feed = transcript_api.run_feed(core, agent_id)
        response = await streams.open(streams.cursor(last_event_id, after), feed)
        if response is None:
            raise HTTPException(
                503, "too many live streams", headers={"Retry-After": "5"}
            )
        return response

    @router.get(
        "/agents/{agent_id}/transcript/{seq}/body",
        response_class=PlainTextResponse,
        responses={200: {"content": {"text/plain": {}}}},
    )
    async def agent_transcript_body(agent_id: str, seq: int) -> PlainTextResponse:
        if is_session(agent_id):
            found(agent_sessions.get, core, agent_id)
            sql = "SELECT body FROM agent_transcript WHERE agent_id = ? AND seq = ?"
        else:
            found(core.get_run, agent_id)
            sql = "SELECT body FROM run_transcript WHERE run_id = ? AND seq = ?"
        row = core.conn.execute(sql, (agent_id, seq)).fetchone()
        if row is None:
            raise HTTPException(404, "not found: no such transcript entry")
        return PlainTextResponse(row["body"])
