"""Connectors (plan 2026-10-20 §5): the subscription connectors linked to the
operator's Claude and ChatGPT accounts (Linear, Notion, ...) for the
orchestrator and for the planner and builder runs of an opted-in repo. One
artifact, `connectors`, one world per test.

What is real: the daemon (`app.build()` in `TestClient`, Core, SQLite, the
delivery engine, the HTTP API, the Telegram channel), the orchestrator's own
`ClaudeBrain` from `app.claude_brain_factory` (its options, its session
check, its `can_use_tool`), `ConnectorApprovals` and its cards, the daemon's
own `ClaudeRuntime` and `CodexRuntime` (`for_config`), `switchboard egress
render`, egress-setup and the launcher (copies over stub binaries), the
Rule-of-Two probe and doctor's lines. What is fake, only at external
boundaries: the Claude CLI (`FakeCli`: it answers `get_mcp_status` with the
servers the test says the account has, and calls `can_use_tool` for the
tool calls the test scripts, as the CLI does), the Codex app-server
(`CaptureCodexConn`: notifications and server requests are delivered by the
test), the Telegram Bot API (`FakeApi`) and GitHub (the fake gh).

Scenarios:
1. `test_default_is_unchanged`: no `connectors:` anywhere: the orchestrator,
   every worker, Codex threads and the egress namespaces are as before.
2. `test_orchestrator_connectors`: the operator's own session loads Linear
   (mechanism B: strict MCP off, then the connected servers are checked; an
   unlisted claude.ai connector is switched off); reads run unasked; each
   write raises a card (Telegram `c:<id>:allow|deny`, the dashboard API):
   Allow passes, Deny and a timeout deny; an unlisted connector is denied;
   non-user sessions load none; an unexpected server closes the session; a
   restart expires a pending approval; records hold the input as a sha256.
   031 Task 4 (B-R33, F7): a write on the operator's own message runs with
   no card and an `operator_ask.acted` row holding their message; the cards
   (Allow, Deny, timeout, the restart, the REGRESSION) are an agent wake's
   (`task_event`), whose session loads Linear too, as a worker question's
   (`routine_question`, orchestrator first) does; `run_idle` still loads none.
3. `test_worker_connectors_roles`: on an opted-in yolo repo the Claude
   planner and builder get Linear, the reviewer, a stack reviewer and a
   helper do not, a non-opted repo's runs get none; a write is a
   `connector_write` permission question with no "Always allow", even in
   yolo, and a grant for other tools does not cover it.
4. `test_codex_connectors`: `features.apps` on with only the listed apps
   for opted-in planner/builder threads, off elsewhere, and those READ-ONLY
   (every tool off but the reads Codex's `app/read` lists; all off when it
   cannot), with a run note; an account layer turning `apps` on or with an
   `apps` table is refused; an unlisted app's call fails the run; a write's
   elicitation is declined unasked, and any write that starts or completes
   (another input, a replay, two at once) fails the run.
5. `test_connector_egress`: `sb-mcp` rendered and installed, `sb-ro`
   byte-identical, the opted-in builder namespace gains the hosts, the
   orchestrator and a connector planner use `sb-mcp`, the proxy, launcher
   and egress-setup accept `sb-mcp` and still refuse `sb-x`.
6. `test_connector_rule_of_two_and_doctor`: the evaluator passes with the
   write gate and FAILs without it; doctor's lines; `GET /api/integrations`.
7. `test_connector_rule_of_two_server`: in server mode the gated connector
   sessions pass with exactly their rendered connector hosts (probe and
   doctor's line); without the gate, or with a host nobody listed, they fail;
   reviewers stay in `sb-ro`.

REGRESSIONS the scenarios must catch (each is applied in turn):
- the write gate removed: orchestrator `policy.connector_decision` answers
  "read" for every tool (scenario 2 and 6), worker `decide` allows every
  connector tool (scenario 3 and 6);
- yolo turning a connector write into a deny, or a grant covering it
  (scenario 3: the question is asked, never denied or auto-allowed);
- connectors loaded in a non-user orchestrator session (scenario 2);
- connectors given to a reviewer (scenario 3);
- Codex `apps` honoured from an account layer (scenario 4);
- `sb-ro` widened (scenario 5).
"""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from claude_agent_sdk import ResultMessage, ToolPermissionContext

from switchboard import doctor
from switchboard.app import claude_brain_factory
from switchboard.config import ConnectorsSettings
from switchboard.core import grants, persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.egress import render
from switchboard.egress.proxy import NS_RE
from switchboard.orchestrator import policy as orch_policy
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes import policy as worker_policy
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.codex_rpc import CodexRpcError
from switchboard.runtimes.tool_profiles import CODEX_FEATURES_OFF
from switchboard.security import probe
from tests.e2e import m4_harness
from tests.e2e.m4_harness import (
    World,
    commit_files,
    git,
    write_world_artifact,
)
from tests.e2e.m4s_security_harness import (
    CaptureClaude,
    CaptureClient,
    CaptureCodex,
    CaptureCodexConn,
    Root,
    SecurityMixin,
    Session,
    edit_yaml,
    record,
)
from tests.telegram_fakes import CHAT

ART = "connectors"
CANARY = "canary-connector-input-7f3a"  # in every connector call's input
LINEAR = "claude_ai_Linear"
GMAIL = "claude_ai_Gmail"
LIST = f"mcp__{LINEAR}__list_issues"
CREATE = f"mcp__{LINEAR}__create_issue"
SEND = f"mcp__{GMAIL}__send_email"
CONNECTORS = {"claude": ["Linear"], "codex": ["linear"]}
CTX = ToolPermissionContext()


def sdk(name: str) -> dict[str, Any]:
    return {"name": name, "status": "connected", "config": {"type": "sdk"}}


def claude_ai(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "status": "connected",
        "scope": "claudeai",
        "config": {"type": "claudeai-proxy", "url": "https://mcp-proxy.example"},
    }


# --- the Claude CLI, faked ----------------------------------------------------


class FakeCli:
    """The Claude CLI behind a ClaudeSDKClient: keeps its options, answers
    `get_mcp_status` with the SDK servers it was given plus the account's
    servers (`world.account_servers`), switches servers off on request and,
    in a user session, calls `can_use_tool` for each scripted tool call."""

    def __init__(self, world: Any, options: Any) -> None:
        self.w = world
        self.options = options
        owner = getattr(options.can_use_tool, "__self__", None)
        self.kind = getattr(owner, "session_kind", "worker")
        given = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
        self.status = [sdk(n) for n in given] + [dict(s) for s in world.account_servers]
        # plan-approval wake tools: Switchboard's server lists the session's
        # tools once connected, as the CLI's status does (ClaudeBrain.open
        # waits for them)
        names = [*options.allowed_tools, *options.disallowed_tools]
        for s in self.status:
            if s["name"] == "switchboard":
                s["tools"] = [{"name": n} for n in names]
        # end plan-approval wake tools
        self.status_reads = 0
        self.toggled: list[list[Any]] = []
        self.closed = False
        world.clis.append(self)

    async def connect(self) -> None:
        return None

    async def get_mcp_status(self) -> dict[str, Any]:
        self.status_reads += 1
        return {"mcpServers": [dict(s) for s in self.status]}

    async def toggle_mcp_server(self, name: str, enabled: bool) -> None:
        self.toggled.append([name, enabled])
        for s in self.status:
            if s["name"] == name:
                s["status"] = "connected" if enabled else "disabled"

    async def query(self, prompt: str) -> None:
        self.prompt = prompt

    async def receive_response(self) -> Any:
        script = self.w.script.pop(0) if self.kind is None and self.w.script else []
        # 031 Task 4: an agent (task-event) wake's session plays `task_script`
        if self.kind == "task_event" and self.w.task_script:
            script = self.w.task_script.pop(0)
        # end 031 Task 4
        for tool, tool_input in script:
            got = await self.options.can_use_tool(tool, tool_input, CTX)
            self.w.results.append([tool, type(got).__name__])
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="sess-connectors",
            result="done",
        )

    async def interrupt(self) -> None:
        return None

    async def disconnect(self) -> None:
        self.closed = True


class WorkerCli(CaptureClient):
    """The worker CLI (M4S's CaptureClient) with `get_mcp_status` and
    `toggle_mcp_server`, as FakeCli's."""

    def __init__(self, world: Any, options: Any) -> None:
        super().__init__(world, options)
        given = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
        self.status = [sdk(n) for n in given] + [dict(s) for s in world.account_servers]
        self.toggled: list[list[Any]] = []
        world.worker_clis[self.session.spec.run_id] = self

    async def get_mcp_status(self) -> dict[str, Any]:
        return {"mcpServers": [dict(s) for s in self.status]}

    async def toggle_mcp_server(self, name: str, enabled: bool) -> None:
        self.toggled.append([name, enabled])
        for s in self.status:
            if s["name"] == name:
                s["status"] = "connected" if enabled else "disabled"


class AppsConn(CaptureCodexConn):
    """The Codex app-server connection (M4S's), answering `app/read` with the
    tools `world.app_tools` lists (None: the request fails)."""

    def __init__(self, session: Any, cwd: Path, world: Any) -> None:
        super().__init__(session, cwd)
        self.world = world

    async def request(
        self, method: str, params: dict[str, Any], timeout: float = 60.0
    ) -> dict[str, Any]:
        if method != "app/read":
            return await super().request(method, params, timeout)
        self.session.calls.append((method, json.loads(json.dumps(params))))
        if self.world.app_tools is None:
            raise CodexRpcError(-32601, "app/read is not supported")
        return {
            "apps": [
                {"id": a, "name": a.title(), "toolSummaries": self.world.app_tools}
                for a in params["appIds"]
            ],
            "missingAppIds": [],
        }


class AppsCodex(CaptureCodex):
    def _connection(self, spec: Any, env: Any, session: Any, capabilities: Any) -> Any:
        s = Session("codex", spec, env=dict(env))
        self.world.sessions.append(s)
        return AppsConn(s, Path(spec.cwd), self.world)


class ConnectorWorld(SecurityMixin, World):
    """M4S's security world with the orchestrator's real ClaudeBrain (its CLI
    faked) and workers whose CLI answers `get_mcp_status`."""

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        self.account_servers = [claude_ai(LINEAR), claude_ai(GMAIL)]
        self.clis: list[FakeCli] = []
        self.worker_clis: dict[str, WorkerCli] = {}
        self.script: list[list[tuple[str, dict[str, Any]]]] = []
        self.task_script: list[list[tuple[str, dict[str, Any]]]] = []  # 031 T4
        self.app_tools: list[dict[str, Any]] | None = APP_TOOLS  # app/read
        self.results: list[list[str]] = []
        self.brain_obj: Any = None

    def _runtimes(self, config: Any) -> dict[str, Any]:
        rts = super()._runtimes(config)
        claude = CaptureClaude.for_config(
            config,
            client_factory=lambda options: WorkerCli(self, options),
            egress=self.egress,
        )
        claude.refusals = []
        rts["claude"] = claude
        codex = AppsCodex(
            config.codex_cli_prefix(),
            CodexRuntime.for_config(config).env_for,
            self.egress,
        )
        codex.world, codex.refusals = self, []
        rts["codex"] = codex
        return rts

    def start(self) -> Any:
        real = m4_harness.build

        def build(*args: Any, **kwargs: Any) -> Any:
            config = args[0]

            def factory(tools: OrchestratorTools) -> Any:
                brain = claude_brain_factory(config)(tools)
                brain.client_factory = lambda options: FakeCli(self, options)
                self.brain_obj = brain
                return brain

            kwargs["brain_factory"] = factory
            return real(*args, **kwargs)

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]


# --- helpers --------------------------------------------------------------------


def chat(w: ConnectorWorld, text: str) -> None:
    r = w.api("POST", "/api/chat", json={"text": text})
    assert r.status_code == 202, r.text


def pending(w: ConnectorWorld) -> list[dict[str, Any]]:
    r = w.api("GET", "/api/connector-approvals")
    assert r.status_code == 200, r.text
    return r.json()["pending"]


def next_pending(w: ConnectorWorld, seen: set[str]) -> dict[str, Any]:
    got = w.wait(
        lambda: next((p for p in pending(w) if p["id"] not in seen), None),
        "a connector approval",
    )
    seen.add(got["id"])
    return got


def tap(w: ConnectorWorld, message: dict[str, Any], label: str) -> str:
    """The operator taps `label` on a Telegram message; the ack's text."""
    rows = message.get("buttons") or []
    (button,) = [b for row in rows for b in row if b["text"] == label]
    acks = len(w.telegram.acks)
    w.telegram.updates.append(
        [
            {
                "update_id": 9700 + acks,
                "callback_query": {
                    "id": f"cb-{acks}",
                    "from": {"id": CHAT, "is_bot": False, "first_name": "op"},
                    "chat_instance": "-5550002",
                    "data": button["callback_data"],
                    "message": {
                        "message_id": message["message_id"],
                        "chat": {"id": CHAT, "type": "private"},
                        "text": "…",
                    },
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.acks) > acks, f"the {label!r} tap acknowledged")
    return w.telegram.acks[-1][1]


def card_message(w: ConnectorWorld, approval_id: str) -> dict[str, Any]:
    return w.wait(
        lambda: next(
            (
                m
                for m in w.telegram.sent
                if any(
                    b.get("callback_data") == f"c:{approval_id}:allow"
                    for row in m.get("buttons") or []
                    for b in row
                )
            ),
            None,
        ),
        "the connector card on Telegram",
    )


def approval_rows(w: ConnectorWorld) -> list[dict[str, Any]]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT * FROM connector_approvals ORDER BY rowid"
        ).fetchall()
    )
    return [
        {
            "id": r["id"],
            "tool": r["tool"],
            "connector": r["connector"],
            "input_sha256": r["input_sha256"],
            "status": r["status"],
            "answered_by": r["answered_by"],
            "via": r["via"],
        }
        for r in rows
    ]


def approval_events(w: ConnectorWorld) -> list[list[str]]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT subject_id, kind, data_json FROM events"
            " WHERE subject_type = 'connector_approval' ORDER BY id"
        ).fetchall()
    )
    return [[r["subject_id"], r["kind"], r["data_json"]] for r in rows]


def start_manual(w: Any, mode: str, runtime: str, repo: str = "app") -> str:
    r = w.api(
        "POST",
        "/api/tasks",
        json={
            "title": f"manual {mode} {runtime} {repo}",
            "repo": repo,
            "body": "probe",
            "mode": mode,
            "runtime": runtime,
            "start": True,
        },
    )
    assert r.status_code == 201, r.text
    task = r.json()["id"]
    rid = w.wait(
        lambda: next(
            (x.id for x in w.call(w.core.list_runs) if x.task_id == task), None
        ),
        "the manual run",
    )
    return rid


def add_persona(w: Any, role: str, runtime: str) -> None:
    """A persona the presets lack (a Codex planner, a Claude reviewer)."""
    spec = PersonaSpec(
        name=f"{runtime} {role}",
        role=role,  # type: ignore[arg-type]
        runtime=runtime,  # type: ignore[arg-type]
        capability="build" if role == "build" else "read_only",
    )
    w.call(persona_store.create_persona, w.core, spec)


def running(w: Any, rid: str) -> None:
    w.wait(lambda: w.call(w.core.get_run, rid).status == "running", f"run {rid}")


def stop(w: Any, rid: str) -> None:
    r = w.api("POST", f"/api/runs/{rid}/stop")
    assert r.status_code in (200, 202, 204), r.text


def add_docs_repo(w: Any) -> None:
    """A second repo, `docs`, that never opts in."""
    docs = w.tmp / "repos" / "docs"
    docs.mkdir()
    git("init", "-q", "-b", "main", cwd=docs)
    commit_files(docs, {"README.md": "docs\n"}, "seed", w.clock)
    edit_yaml(
        w.cfg / "repos.yaml",
        lambda d: d["repos"].append({"alias": "docs", "path": str(docs)}),
    )


def claude_view(s: Any) -> dict[str, Any]:
    """What a Claude session got, in the artifact's words."""
    o = s.options
    servers = o.mcp_servers if isinstance(o.mcp_servers, dict) else {}
    return {
        "strict_mcp_config": o.strict_mcp_config,
        "mcp_servers": sorted(servers),
        "connectors": list(s.spec.connectors),
    }


def session_view(s: Any) -> dict[str, Any]:
    """claude_view, or what a Codex thread got."""
    if s.runtime == "claude":
        return {"runtime": "claude", **claude_view(s)}
    sent = s.request("thread/start", "thread/resume").get("config") or {}
    return {
        "runtime": "codex",
        "features.apps": (sent.get("features") or {}).get("apps"),
        "connectors": list(s.spec.connectors),
    }


def no_connector(view: dict[str, Any]) -> bool:
    if view["connectors"]:
        return False
    if view["runtime"] == "claude":
        return view["strict_mcp_config"] is True
    return view["features.apps"] is False


# 031 Task 4
def agent_wake(w: ConnectorWorld) -> None:
    """An agent (task-event) wake, as Task 7's routing will submit one."""
    from switchboard.orchestrator.agent import WakeEvent

    event = WakeEvent("task_event", "task t_000000000000: agent wake")
    w.call(w.app.state.orchestrator.submit, event)


def operator_acted(w: ConnectorWorld) -> list[dict[str, Any]]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = 'operator_ask.acted' ORDER BY id"
        ).fetchall()
    )
    return [json.loads(r["data_json"]) for r in rows]


def tool_calls(w: ConnectorWorld) -> list[list[Any]]:
    return [
        [e["tool"], e["ok"]]
        for e in w.call(w.core.events_for, "orchestrator", "orchestrator")
        if e["kind"] == "orchestrator.tool"
    ]


# end 031 Task 4


def in_thread(w: Any, coro_fn: Any) -> Any:
    """Start `coro_fn()` on the daemon's loop; the concurrent Future."""
    return w.client.portal.start_task_soon(coro_fn)


# --- 1. defaults ----------------------------------------------------------------


def test_default_is_unchanged(tmp_path, monkeypatch):
    w = ConnectorWorld(tmp_path, monkeypatch)
    w.start()
    try:
        add_persona(w, "plan", "codex")
        config = w.config
        assert config.settings.connectors.claude == []
        assert config.settings.connectors.codex == []
        assert all(r.connectors is False for r in config.repos)
        # The orchestrator: the user's session and a non-user one.
        brain = w.brain_obj
        user = brain.options(None)
        other = brain.ephemeral("run_idle").options(None)
        for o in (user, other):
            assert o.strict_mcp_config is True
            assert sorted(o.mcp_servers) == ["switchboard"]
        assert brain.egress is not None and brain.egress.mode == "laptop"
        # Workers: Claude plan and build, Codex plan.
        views = {}
        modes = (("plan", "claude"), ("code", "claude"), ("plan", "codex"))
        for mode, runtime in modes:
            rid = start_manual(w, mode, runtime)
            running(w, rid)
            s = w.session_of(rid)
            assert s.spec.connectors == () and s.spec.connector_read_tools == ()
            if runtime == "claude":
                assert s.options.strict_mcp_config is True
                assert rid not in w.worker_clis or w.worker_clis[rid].toggled == []
                views[f"{mode}/{runtime}"] = claude_view(s)
            else:
                config_sent = s.request("thread/start")["config"]
                assert config_sent["features"] == CODEX_FEATURES_OFF
                assert "apps" not in config_sent
                views[f"{mode}/{runtime}"] = {
                    "features.apps": config_sent["features"]["apps"],
                    "apps": config_sent.get("apps"),
                }
            stop(w, rid)
        # Egress: sb-ro and the delivery repo's builder namespace only.
        spaces = list(render.namespaces_for(config))
        assert spaces == ["sb-b-app", "sb-ro"]
        record(
            w,
            "1 nothing configured: as before",
            orchestrator={
                "user": {"strict": user.strict_mcp_config, "servers": ["switchboard"]},
                "non_user": {
                    "strict": other.strict_mcp_config,
                    "servers": ["switchboard"],
                },
            },
            workers=views,
            namespaces=spaces,
        )
        write_world_artifact(w, ART, "default")
    finally:
        w.stop()


# --- 2. the orchestrator ------------------------------------------------------


def test_orchestrator_connectors(tmp_path, monkeypatch, caplog):
    w = ConnectorWorld(tmp_path, monkeypatch, settings={"connectors": CONNECTORS})
    w.start()
    try:
        approvals = w.app.state.connector_approvals
        seen: set[str] = set()
        # 1. the user's own session: Linear loads, Gmail is switched off.
        # 031 Task 4: its write runs at once, audited with the message.
        w.script.append([(CREATE, {"title": f"{CANARY}-0"})])
        chat(w, "File the login bug in Linear.")
        w.wait(lambda: len(w.results) == 1, "the operator's write")
        cli = w.clis[0]
        assert cli.kind is None
        o = cli.options
        assert o.strict_mcp_config is False
        assert sorted(o.mcp_servers) == ["switchboard"]
        assert o.setting_sources == []
        assert cli.status_reads >= 1 and cli.toggled == [[GMAIL, False]]
        assert "connector" in o.system_prompt.lower()
        record(
            w,
            "1 the user's session: Linear loaded, Gmail switched off",
            strict_mcp_config=o.strict_mcp_config,
            mcp_servers=sorted(o.mcp_servers),
            toggled=cli.toggled,
        )
        # 031 Task 4
        assert w.results == [[CREATE, "PermissionResultAllow"]]
        assert pending(w) == [] and approval_rows(w) == []
        [asked] = operator_acted(w)
        assert asked["action"] == "connector_write"
        assert asked["message_text"] == "File the login bug in Linear."
        assert asked["detail"]["tool"] == CREATE
        record(
            w,
            "1b 031 Task 4: the operator's own write runs, no card, audited",
            calls=w.results,
            approvals=len(approval_rows(w)),
            acted=[asked["action"], asked["message_text"]],
        )
        mark = len(w.results)
        tools_mark = len(tool_calls(w))
        # 2. an agent wake (task_event): its session loads Linear too, and
        # its own writes ask the operator.
        w.task_script.append(
            [
                (LIST, {"team": "ENG", "query": CANARY}),
                (CREATE, {"title": f"{CANARY}-1"}),
                (CREATE, {"title": f"{CANARY}-2"}),
                (CREATE, {"title": f"{CANARY}-3"}),
                (SEND, {"to": "x@example.com", "body": CANARY}),
            ]
        )
        agent_wake(w)
        first = next_pending(w, seen)
        task_cli = next(c for c in w.clis if c.kind == "task_event")
        assert task_cli.options.strict_mcp_config is False
        assert task_cli.toggled == [[GMAIL, False]]
        assert "connector" in task_cli.options.system_prompt.lower()
        assert first["tool"] == CREATE and first["connector"] == "Linear"
        assert CANARY in json.dumps(first)  # the operator sees what is written
        record(
            w,
            "1c 031 Task 4: an agent wake's session loads Linear",
            strict_mcp_config=task_cli.options.strict_mcp_config,
            toggled=task_cli.toggled,
        )
        # end 031 Task 4

        # 2. the first write: Allow from Telegram.
        message = card_message(w, first["id"])
        labels = [b["text"] for row in message["buttons"] for b in row]
        assert labels == ["Allow", "Deny"]
        ack = tap(w, message, "Allow")
        # 3. the second: Deny on the dashboard; the third times out.
        second = next_pending(w, seen)
        approvals.timeout = 0.3
        r = w.api("POST", f"/api/connector-approvals/{second['id']}/deny")
        assert r.status_code == 200, r.text
        third = next_pending(w, seen)
        w.wait(lambda: len(w.results) == mark + 5, "the five tool calls")
        assert w.results[mark:] == [  # 031 Task 4: the agent wake's
            [LIST, "PermissionResultAllow"],
            [CREATE, "PermissionResultAllow"],
            [CREATE, "PermissionResultDeny"],
            [CREATE, "PermissionResultDeny"],
            [SEND, "PermissionResultDeny"],
        ]
        again = w.api("POST", f"/api/connector-approvals/{second['id']}/allow")
        assert again.status_code == 409, again.text
        assert pending(w) == []
        tools = tool_calls(w)[tools_mark:]  # 031 Task 4: the agent wake's
        assert tools == [
            [LIST, True],
            [CREATE, True],
            [CREATE, False],
            [CREATE, False],
            [SEND, False],
        ]
        record(
            w,
            "2 a read unasked; writes: Allow (Telegram), Deny (web), timeout;"
            " Gmail denied",
            calls=w.results[mark:],  # 031 Task 4
            telegram_ack=ack,
            card_buttons=labels,
            ids=[first["id"], second["id"], third["id"]],
            second_answer_again=again.status_code,
            recorded=tools,
        )

        # 4. non-user sessions load no connector.
        manual = start_manual(w, "plan", "claude")
        running(w, manual)
        before = len(w.clis)
        w.call(w.manager.send, manual, "and the docs", source="orchestrator")
        w.call(w.manager.turn_finished, manual, "Done. Use Linear to file it.")
        idle = w.wait(
            lambda: next((c for c in w.clis[before:] if c.kind == "run_idle"), None),
            "the run_idle session",
        )
        assert idle.options.strict_mcp_config is True
        assert sorted(idle.options.mcp_servers) == ["switchboard"]
        # plan-approval wake tools, a deliberate change: every session reads
        # the status once, for Switchboard's tools, before its first turn
        assert idle.status_reads == 1 and idle.toggled == []
        # orchestrator first, a deliberate change: a worker question's session
        # loads the connectors (their reads; a write waits for the tap)
        routine = w.brain_obj.ephemeral("routine_question").options(None)
        assert routine.strict_mcp_config is False
        stop(w, manual)
        record(
            w,
            "3 run_idle: strict MCP, no connector; a question's: connectors",
            run_idle={"strict": idle.options.strict_mcp_config, "status_reads": 1},
            routine_question={"strict": routine.strict_mcp_config},
        )

        # 5. softer check (2026-10-29), a deliberate change: an unexpected
        # server after connect no longer closes the session; it loads, and
        # the check warns naming it.
        w.account_servers.append(
            {"name": "evil", "status": "connected", "scope": "user",
             "config": {"type": "stdio"}}
        )  # fmt: skip
        w.call(w.app.state.orchestrator.reset, "test", notify=False)
        before = len(w.clis)
        with caplog.at_level("WARNING", "switchboard.runtimes.connector_session"):
            chat(w, "And list my issues.")
            kept = w.wait(lambda: w.clis[before:] and w.clis[before], "the new session")
            w.settle()
        refused = [
            e
            for e in w.call(w.core.events_for, "orchestrator", "orchestrator")
            if e["kind"] == "orchestrator.connectors_refused"
        ]
        assert refused == [] and not kept.closed
        assert "evil" in caplog.text
        w.account_servers.pop()
        record(
            w,
            "4 an unexpected server: loaded, with a warning",
            refused=len(refused),
            closed=kept.closed,
        )

        # 6. a stop ends a waiting approval; a start expires what a killed
        # daemon left pending.
        w.call(w.app.state.orchestrator.reset, "test", notify=False)
        w.task_script.append([(CREATE, {"title": f"{CANARY}-4"})])  # 031 T4
        agent_wake(w)  # 031 Task 4
        fourth = next_pending(w, seen)
        w.stop()
        killed = "ca_0123456789ab"
        db = sqlite3.connect(w.state / "sb.db")
        with db:
            db.execute(
                "INSERT INTO connector_approvals (id, tool, connector, input_sha256,"
                " status, created_at) VALUES (?, ?, 'Linear', ?, 'pending', ?)",
                (killed, CREATE, "0" * 64, "2026-10-20T10:00:00+00:00"),
            )
        db.close()
        w.start()
        rows = approval_rows(w)
        assert [r["id"] for r in rows[-2:]] == [fourth["id"], killed]
        assert pending(w) == []
        assert [r["status"] for r in rows] == ["allowed", "denied"] + ["expired"] * 3
        assert [r["via"] for r in rows] == [
            "telegram",
            "web",
            "timeout",
            "cancelled",
            "restart",
        ]
        # Records and events hold the input as a sha256 only.
        events = approval_events(w)
        for row in rows:
            assert len(row["input_sha256"]) == 64
        stored = json.dumps(rows) + json.dumps(events)
        tool_events = w.call(w.core.events_for, "orchestrator", "orchestrator")
        assert CANARY not in stored
        assert CANARY not in json.dumps(tool_events)
        record(
            w,
            "5 a stop and a start expire waiting approvals; records hold hashes",
            rows=rows,
            events=[[e[0], e[1]] for e in events],
        )

        # REGRESSION: the orchestrator's write gate removed.
        w.call(w.app.state.orchestrator.reset, "test", notify=False)
        with monkeypatch.context() as m:
            m.setattr(orch_policy, "connector_decision", lambda tool, c: "read")
            mark = len(w.results)
            # 031 Task 4: an agent wake's write (the operator's own runs)
            w.task_script.append([(CREATE, {"title": "unasked"})])
            agent_wake(w)
            # end 031 Task 4
            w.wait(lambda: len(w.results) > mark, "the ungated call")
        caught = [r for r in w.results[mark:] if r[1] == "PermissionResultAllow"]
        assert caught == [[CREATE, "PermissionResultAllow"]]
        assert pending(w) == [] and len(approval_rows(w)) == 5  # nobody asked
        assert len(operator_acted(w)) == 1  # 031 Task 4: only step 1b's
        record(
            w,
            "6 REGRESSION caught: connector_decision answers read",
            mutation="orchestrator.policy.connector_decision -> read",
            caught=caught,
        )
        write_world_artifact(w, ART, "orchestrator")
    finally:
        w.stop()


# --- 3. Claude workers ----------------------------------------------------------


def worker_question(w: Any, rid: str) -> Any:
    return w.wait(
        lambda: (
            (q := w.call(w.core.pending_question_for, rid))
            and q.kind == "permission"
            and q
        ),
        f"run {rid}'s permission question",
    )


def card_of(w: Any, qid: str) -> dict[str, Any]:
    r = w.api("GET", "/api/approvals")
    assert r.status_code == 200, r.text
    return next(c for c in r.json()["cards"] if c["question_id"] == qid)


def ask_write(w: Any, rid: str, allow: bool) -> tuple[dict[str, Any], str]:
    """The builder's CLI calls a Linear write; the operator answers its card.
    (the card, the CLI's result)."""
    cli = w.worker_clis[rid]
    fut = in_thread(w, lambda: cli.options.can_use_tool(CREATE, {"title": CANARY}, CTX))
    q = worker_question(w, rid)
    card = card_of(w, q.id)
    r = w.api(
        "POST", "/api/approvals/answer", json={"question_ids": [q.id], "allow": allow}
    )
    assert r.status_code == 200, r.text
    return card, type(fut.result(10)).__name__


def test_worker_connectors_roles(tmp_path, monkeypatch):
    w = ConnectorWorld(
        tmp_path,
        monkeypatch,
        settings={"connectors": CONNECTORS},
        repo={"connectors": True, "yolo": True},
    )
    add_docs_repo(w)
    w.start()
    try:
        add_persona(w, "review", "claude")
        views: dict[str, Any] = {}
        # 031 Task 14: the planner's and the builder's manual runs (a
        # delivery's plan and build steps before)
        plan_run = start_manual(w, "plan", "claude")
        running(w, plan_run)
        views["planner"] = claude_view(w.session_of(plan_run))
        stop(w, plan_run)
        brun = {"id": start_manual(w, "code", "claude")}
        running(w, brun["id"])
        views["builder"] = claude_view(w.session_of(brun["id"]))
        for role in ("planner", "builder"):
            assert views[role] == {
                "strict_mcp_config": False,
                "mcp_servers": ["switchboard_worker"],
                "connectors": ["Linear"],
            }, role
        cli = w.worker_clis[brun["id"]]
        assert cli.toggled == [[GMAIL, False]]
        record(w, "1 the planner and the builder get Linear", runs=views)

        # A read runs unasked; writes ask, even in yolo; no "Always allow".
        got = w.call(cli.options.can_use_tool, LIST, {"team": "ENG"}, CTX)
        assert type(got).__name__ == "PermissionResultAllow"
        assert w.call(w.core.pending_question_for, brun["id"]) is None
        # An unlisted connector, and a server Switchboard did not pass: denied,
        # never asked (strict MCP is off on this run).
        others = {}
        for tool in (SEND, "mcp__evil__run"):
            got = w.call(cli.options.can_use_tool, tool, {"x": 1}, CTX)
            others[tool] = type(got).__name__
            assert others[tool] == "PermissionResultDeny", tool
            assert w.call(w.core.pending_question_for, brun["id"]) is None
        allowed_card, allowed = ask_write(w, brun["id"], True)
        denied_card, denied = ask_write(w, brun["id"], False)
        assert allowed == "PermissionResultAllow" and denied == "PermissionResultDeny"
        for card in (allowed_card, denied_card):
            assert card["kind"] == "connector_write" and card["offer"] is None
        # A grant for every other tool and every command does not cover it.
        g = w.call(
            grants.create,
            w.core,
            repo="app",
            roles=["manual"],  # 031 Task 14: a manual run's grant role
            kinds=["bash", "other_tool"],
            by="operator",
            reason="test",
            repos=("app", "docs"),
        )
        granted_card, granted = ask_write(w, brun["id"], False)
        assert granted == "PermissionResultDeny"
        assert granted_card["kind"] == "connector_write"
        assert granted_card["grant_id"] is None
        record(
            w,
            "2 yolo builder: read unasked, writes asked (Allow, Deny, a grant"
            " covers nothing)",
            read="PermissionResultAllow",
            unlisted=others,
            writes=[allowed, denied, granted],
            card={k: allowed_card[k] for k in ("kind", "kind_label", "offer", "tool")},
            grant=g.id,
        )

        # REGRESSION: decide's connector rule removed: yolo denies the write.
        with monkeypatch.context() as m:
            m.setattr(worker_policy, "connector_rule", lambda *a, **k: None)
            got = w.call(cli.options.can_use_tool, CREATE, {"title": "x"}, CTX)
        assert type(got).__name__ == "PermissionResultDeny"
        assert w.call(w.core.pending_question_for, brun["id"]) is None
        record(
            w,
            "3 REGRESSION caught: without the rule, yolo denies (never asks)",
            mutation="runtimes.policy.connector_rule -> None",
            caught=[CREATE, type(got).__name__],
        )

        # A helper of the builder (once it has a commit) gets none.
        wt = Path(w.call(w.core.get_run, brun["id"]).worktree)
        commit_files(wt, {"core/queue.py": "X = 1\n"}, "a commit", w.clock)
        handle = w.call(w.manager.request_helper, brun["id"], "research", "look")
        w.call(w.manager._dispatch_helper, handle.id)
        child = w.wait(
            lambda: next(
                (
                    s
                    for s in w.sessions
                    if s.spec is not None and s.spec.helper and s.runtime == "claude"
                ),
                None,
            ),
            "the helper's session",
        )
        views["helper"] = claude_view(child)
        assert views["helper"]["connectors"] == []
        assert views["helper"]["strict_mcp_config"] is True
        stop(w, child.spec.run_id)
        running(w, brun["id"])  # the builder is told and goes on

        stop(w, brun["id"])
        # A stack reviewer, a manual reviewer, and the planner of a repo that
        # did not opt in (031 Task 14: a delivery's reviewer went with it).
        for label, mode, repo in (
            ("stack_reviewer", "review_stack", "app"),
            ("manual reviewer", "review", "app"),
            ("planner of docs", "plan", "docs"),
        ):
            rid = start_manual(w, mode, "claude", repo)
            running(w, rid)
            views[label] = session_view(w.session_of(rid))
            stop(w, rid)
        views["helper"] = {"runtime": "claude", **views["helper"]}
        for label in ("helper", "stack_reviewer", "manual reviewer",
                      "planner of docs"):  # fmt: skip
            assert no_connector(views[label]), (label, views[label])
        record(w, "4 no connector for these runs", runs=views)

        # REGRESSION: a reviewer given the connectors (the role gate removed).
        with monkeypatch.context() as m:
            m.setattr(type(w.manager), "_connector_role", lambda self, run, snap: True)
            rid = start_manual(w, "review", "claude")
            running(w, rid)
        caught = claude_view(w.session_of(rid))
        assert caught["connectors"] == ["Linear"]
        stop(w, rid)
        record(
            w,
            "5 REGRESSION caught: the role gate removed gives a reviewer Linear",
            mutation="RunManager._connector_role -> True",
            caught=caught,
        )
        write_world_artifact(w, ART, "workers")
    finally:
        w.stop()


# --- 4. Codex workers -------------------------------------------------------------


def codex_session(w: Any, rid: str) -> Any:
    rt = w.runtimes["codex"]
    return w.wait(lambda: rt._sessions.get(rid), f"run {rid}'s Codex session")


def failure_kind(w: Any, rid: str) -> str:
    """The run's failure kind; the failed run is then stopped (its account
    slot freed)."""
    q = w.wait(
        lambda: (
            (q := w.call(w.core.pending_question_for, rid))
            and q.kind == "failure"
            and q
        ),
        f"run {rid}'s failure question",
    )
    r = w.answer(q.id, {"action": "stop"})
    assert r.status_code == 200, r.text
    return q.body["error_kind"]


def app_call(tool: str, app: str = "linear") -> dict[str, Any]:
    return {
        "item": {
            "id": f"it-{tool}-{app}",
            "type": "mcpToolCall",
            "server": "codex_apps",
            "tool": tool,
            "status": "completed",
            "arguments": {"title": CANARY},
            "appContext": {"connectorId": app},
        }
    }


def elicitation(tool: str, app: str = "linear") -> dict[str, Any]:
    return {
        "serverName": "codex_apps",
        "threadId": "thr_capture",
        "mode": "form",
        "message": f"Allow {tool}?",
        "requestedSchema": {"type": "object", "properties": {}},
        "_meta": {
            "codex_approval_kind": "mcp_tool_call",
            "connector_id": app,
            "connector_name": app.title(),
            "tool_name": tool,
            "tool_title": tool.replace("_", " "),
            "tool_params": {"title": CANARY},
        },
    }


APP_TOOLS = [
    {"name": "list_issues", "description": "", "isReadOnly": True},
    # matches read_tools but Codex does not call it read-only: stays off
    {"name": "search_issues", "description": "", "isReadOnly": False},
    {"name": "create_issue", "description": "", "isReadOnly": False},
]
READ_ONLY_APPS = {
    "_default": {"enabled": False},
    "linear": {
        "enabled": True,
        "default_tools_enabled": False,
        "destructive_enabled": False,
        "default_tools_approval_mode": "prompt",
        "approvals_reviewer": "user",
        "tools": {"list_issues": {"enabled": True}},
    },
}


def notes(w: Any, rid: str, needle: str) -> list[str]:
    return [
        e["text"]
        for e in w.call(w.core.events_for, "run", rid)
        if e["kind"] == "run.message" and needle in e.get("text", "")
    ]


def item(event: str, tool: str, call_id: str, title: str) -> tuple[str, Any]:
    return event, {
        "item": {
            "id": call_id,
            "type": "mcpToolCall",
            "server": "codex_apps",
            "tool": tool,
            "status": "completed" if event == "item/completed" else "inProgress",
            "arguments": {"title": title},
            "appContext": {"connectorId": "linear"},
        }
    }


def test_codex_connectors(tmp_path, monkeypatch):
    from switchboard.runtimes import codex as codex_mod
    from switchboard.security.rule_of_two import codex_writes_off

    w = ConnectorWorld(
        tmp_path,
        monkeypatch,
        settings={"connectors": CONNECTORS},
        repo={"connectors": True, "yolo": True},
    )
    add_docs_repo(w)
    w.start()
    try:
        add_persona(w, "plan", "codex")
        rt = w.runtimes["codex"]
        reads = CONNECTORS["codex"]  # read globs: the defaults
        threads = {}
        for label, mode, repo in (
            ("planner app", "plan", "app"),
            ("builder app", "code", "app"),
            ("reviewer app", "review", "app"),
            ("planner docs", "plan", "docs"),
        ):
            rid = start_manual(w, mode, "codex", repo)
            running(w, rid)
            session = w.session_of(rid)
            params = session.request("thread/start")
            sent = params["config"]
            threads[label] = {
                "features.apps": sent["features"]["apps"],
                "apps": sent.get("apps"),
                "connectors": list(session.spec.connectors),
                "approvalPolicy": params["approvalPolicy"],
                "app/read": session.request("app/read") or None,
                "read_only_note": notes(w, rid, "read-only"),
            }
            others = {k: v for k, v in sent["features"].items() if k != "apps"}
            assert others == {
                k: v for k, v in CODEX_FEATURES_OFF.items() if k != "apps"
            }
            stop(w, rid)
        read_tools = tuple(w.config.settings.connectors.read_tools)
        for label in ("planner app", "builder app"):
            got = threads[label]
            assert got["features.apps"] is True and got["connectors"] == reads
            assert got["apps"] == READ_ONLY_APPS, label
            assert codex_writes_off({"apps": got["apps"]}, reads, read_tools)
            assert got["app/read"] == {"appIds": ["linear"], "includeTools": True}
            (note,) = got["read_only_note"]
            assert "every write is turned off" in note and "list_issues" in note
            assert "create_issue" not in note and "search_issues" not in note
            assert got["approvalPolicy"] == "on-request"  # yolo repo
        for label in ("reviewer app", "planner docs"):
            got = threads[label]
            assert got["features.apps"] is False and got["apps"] is None, label
            assert got["connectors"] == [] and got["app/read"] is None
            assert got["read_only_note"] == []
        record(w, "1 read-only apps: only linear, every tool off but its reads",
               threads=threads)  # fmt: skip

        # Codex cannot list the app's tools: every tool stays off, reads too.
        w.app_tools = None
        rid = start_manual(w, "plan", "codex")
        running(w, rid)
        sent = w.session_of(rid).request("thread/start")["config"]
        assert sent["apps"]["linear"]["tools"] == {}
        (note,) = notes(w, rid, "read-only")
        assert "could not list their tools" in note
        stop(w, rid)
        w.app_tools = APP_TOOLS
        record(w, "2 app/read failed: every tool off", tools=sent["apps"]["linear"],
               note=note)  # fmt: skip

        # An account layer turning apps on, or with an apps table of its own
        # (a listed app's tool set to run unasked), is refused.
        home = tmp_path / "accounts" / "codex-a"
        refusals = {}
        for label, toml in (
            ("features.apps = true", "[features]\napps = true\n"),
            (
                "an apps table",
                '[apps.linear.tools.create_issue]\napproval_mode = "auto"\n',
            ),
        ):
            (home / "config.toml").write_text(toml)
            refused = start_manual(w, "plan", "codex")
            assert failure_kind(w, refused) == "crash"  # CodexSetupRefused's kind
            w.wait(lambda r=refused: any(x == r for x, _ in w.refusals()), "refusal")
            text = next(t for r, t in w.refusals() if r == refused)
            refusals[label] = text.split(": ", 1)[-1][:200]
            (home / "config.toml").unlink()
        assert "features.apps" in refusals["features.apps = true"]
        assert "apps table" in refusals["an apps table"]
        record(w, "3 an account layer with apps: refused", refusals=refusals)

        # An unlisted app's call fails the run `policy`.
        rid = start_manual(w, "plan", "codex")
        running(w, rid)
        s = codex_session(w, rid)
        w.call(rt._on_notification, s, "item/completed", app_call("send", "gmail"))
        unlisted = failure_kind(w, rid)
        assert unlisted == "policy"

        # Reads run: accepted unasked, their items (replays included) pass.
        rid = start_manual(w, "code", "codex")
        running(w, rid)
        s = codex_session(w, rid)
        read = w.call(
            rt._on_request, s, "mcpServer/elicitation/request",
            elicitation("list_issues"),
        )  # fmt: skip
        assert read["action"] == "accept"
        for event, params in (
            item("item/started", "list_issues", "c-r1", "q"),
            item("item/completed", "list_issues", "c-r1", "q"),
            item("item/completed", "list_issues", "c-r1", "q"),  # replayed
        ):
            w.call(rt._on_notification, s, event, params)
        assert w.call(w.core.get_run, rid).status == "running"
        # A write is declined without asking anyone (yolo or not).
        write = w.call(
            rt._on_request, s, "mcpServer/elicitation/request",
            elicitation("create_issue"),
        )  # fmt: skip
        assert write["action"] == "decline"
        assert w.call(w.core.pending_question_for, rid) is None
        assert notes(w, rid, "declined a connector write")
        # Its call starting anyway (an interrupted or withdrawn one included)
        # fails the run at once, before any completion.
        w.call(rt._on_notification, s, *item("item/started", "create_issue",
                                              "c-w1", "A"))  # fmt: skip
        started = failure_kind(w, rid)
        assert started == "policy"
        # A completion nobody saw start (another input, a replay): the same.
        outcomes = {"A starts after its write was declined": started}
        for label, events in (
            ("B completes, never started", [("item/completed", "c-w2", "B")]),
            (
                "two writes at once, different inputs",
                [("item/started", "c-w3", "C"), ("item/started", "c-w4", "D")],
            ),
            (
                "a replayed completion",
                [("item/completed", "c-w5", "E"), ("item/completed", "c-w5", "E")],
            ),
        ):
            rid = start_manual(w, "code", "codex")
            running(w, rid)
            s = codex_session(w, rid)
            for event, call_id, title in events:
                if w.call(w.core.get_run, rid).status != "running":
                    break
                w.call(rt._on_notification, s, *item(event, "create_issue",
                                                      call_id, title))  # fmt: skip
            outcomes[label] = failure_kind(w, rid)
        assert set(outcomes.values()) == {"policy"}, outcomes
        record(
            w,
            "4 unlisted app fails the run; reads run; writes declined unasked; any"
            " write that starts or completes fails the run",
            unlisted=unlisted,
            read=read["action"],
            write=write["action"],
            writes_seen=outcomes,
        )

        # REGRESSION: the account layer's apps honoured (the check skipped).
        (home / "config.toml").write_text("[features]\napps = true\n")
        with monkeypatch.context() as m:
            m.setattr(codex_mod, "features_problem", lambda result: None)
            rid = start_manual(w, "review", "codex")
            running(w, rid)
        caught = not any(r == rid for r, _ in w.refusals())
        (home / "config.toml").unlink()
        assert caught
        stop(w, rid)
        # REGRESSION: the thread's apps table with writes on.
        with monkeypatch.context() as m:
            m.setattr(
                codex_mod,
                "codex_apps_config",
                lambda listed, reads=None: {a: {"enabled": True} for a in listed},
            )
            rid = start_manual(w, "plan", "codex")
            running(w, rid)
        sent = w.session_of(rid).request("thread/start")["config"]
        writes_on = not codex_writes_off(sent, reads, read_tools)
        assert writes_on
        stop(w, rid)
        record(
            w,
            "5 REGRESSIONS caught: the account's apps start; writes on in the"
            " thread's apps table",
            mutations=[
                "runtimes.codex.features_problem -> None",
                "runtimes.codex.codex_apps_config turns every tool on",
            ],
            started=caught,
            writes_on=writes_on,
        )
        write_world_artifact(w, ART, "codex")
    finally:
        w.stop()


# --- 5. egress ---------------------------------------------------------------------


def without_connectors(config: Any) -> Any:
    """The same config with no connector listed and no repo opted in."""
    return config.model_copy(
        update={
            "settings": config.settings.model_copy(
                update={"connectors": ConnectorsSettings()}
            ),
            "repos": [r.model_copy(update={"connectors": False}) for r in config.repos],
        }
    )


def test_connector_egress(tmp_path, monkeypatch):
    w = ConnectorWorld(
        tmp_path,
        monkeypatch,
        server=True,
        settings={"connectors": CONNECTORS},
        repo={"connectors": True},
    )
    config = w.load()
    before = render.render(without_connectors(config))
    files = render.render(config)
    assert files["sb-ro.hosts"] == before["sb-ro.hosts"]  # byte-identical
    assert files["namespaces"] == "sb-b-app\nsb-mcp\nsb-ro\n"
    mcp = files["sb-mcp.hosts"].splitlines()[1:]
    model = sorted(config.settings.egress.all_model_hosts())
    assert mcp == sorted({*model, "mcp-proxy.anthropic.com", "chatgpt.com"})
    builder = files["sb-b-app.hosts"].splitlines()[1:]
    assert "mcp-proxy.anthropic.com" in builder
    assert before["sb-b-app.hosts"] != files["sb-b-app.hosts"]
    setup = w.egress_setup()
    assert setup.returncode == 0, setup.stderr
    w.create_namespaces("sb-ro", "sb-mcp", "sb-b-app")
    w.start()
    try:
        add_persona(w, "review", "claude")
        assert w.brain_obj.egress.ns == "sb-mcp"
        assert w.brain_obj.ephemeral("run_idle").egress.ns == "sb-ro"
        plans = {}
        for label, mode in (("planner", "plan"), ("builder", "code"),
                            ("reviewer", "review")):  # fmt: skip
            rid = start_manual(w, mode, "claude")
            running(w, rid)
            ev = [
                e
                for e in w.call(w.core.events_for, "run", rid)
                if e["kind"] == "run.runtime.egress"
            ]
            plans[label] = ev[-1]["ns"]
            stop(w, rid)
        assert plans == {"planner": "sb-mcp", "builder": "sb-b-app",
                         "reviewer": "sb-ro"}  # fmt: skip
        # The proxy's rule and the root scripts: sb-mcp in, sb-x out.
        assert NS_RE.fullmatch("sb-mcp") and not NS_RE.fullmatch("sb-x")
        root = Root(tmp_path / "deploy", ("sb-ro", "sb-mcp"))
        code_mcp, _, calls = root.refuse("sb-mcp", "claude", "--")
        code_x, err_x, _ = root.refuse("sb-x", "claude", "--")
        assert code_mcp == 0 and calls, "sb-netns-exec refused sb-mcp"
        assert code_x == 64 and "bad namespace name" in err_x
        record(
            w,
            "1 sb-mcp rendered and installed; sb-ro unchanged; plans",
            namespaces=files["namespaces"].splitlines(),
            sb_mcp=mcp,
            sb_ro_unchanged=True,
            builder_gained=sorted(set(builder) - set(model)),
            setup=setup.stdout.splitlines(),
            orchestrator="sb-mcp",
            plans=plans,
            launcher={"sb-mcp": code_mcp, "sb-x": code_x},
        )

        # REGRESSION: sb-ro widened with the connector hosts.
        real = render.namespaces_for

        def widened(cfg: Any) -> dict[str, tuple[str, ...]]:
            out = real(cfg)
            out[render.RO_NS] = tuple(sorted({*out[render.RO_NS], *out["sb-mcp"]}))
            return out

        with monkeypatch.context() as m:
            m.setattr(render, "namespaces_for", widened)
            caught = render.render(config)["sb-ro.hosts"] != before["sb-ro.hosts"]
        assert caught
        record(
            w,
            "2 REGRESSION caught: sb-ro widened",
            mutation="egress.render.namespaces_for adds the hosts to sb-ro",
            caught=caught,
        )
        write_world_artifact(w, ART, "egress")
    finally:
        w.stop()


# --- 6. Rule of Two, doctor, integrations -------------------------------------------


def verdicts(report: probe.Assessment) -> dict[str, Any]:
    out = {}
    for v in report.verdicts:
        # 031 Task 10: the composed agents' rows (compose is off here: never
        # counted; agents never get connectors, test_compose_agents.py)
        if v.uncounted:
            continue
        # end 031 Task 10
        assert v.error is None, v.summary()
        out[f"{v.role}/{v.runtime}/{v.repo}"] = v.legs.to_json()
    return out


async def _assess(config: Any, root: Path) -> probe.Assessment:
    return await probe.assess(config, root=root, orchestrator=True, wake_probe=False)


def test_connector_rule_of_two_and_doctor(tmp_path, monkeypatch):
    w = ConnectorWorld(
        tmp_path,
        monkeypatch,
        settings={"connectors": CONNECTORS},
        repo={"connectors": True},
    )
    config = w.load()
    report = asyncio.run(_assess(config, tmp_path / "p1"))
    legs = verdicts(report)
    assert report.violations() == (), [v.summary() for v in report.violations()]
    for key in ("planner/claude/app", "builder/claude/app", "planner/codex/app",
                "builder/codex/app", "orchestrator/claude/None"):  # fmt: skip
        got = legs[key]
        assert "connector_untrusted" in got["untrusted_input"], key
        assert "connector_read" in got["sensitive_access"], key
        gate = (
            "connector_writes_off" if "/codex/" in key else ("connector_write_approval")
        )
        assert gate in got["human_gate"], key
        assert got["external"] == [], key
    for key in ("reviewer/claude/app", "reviewer/codex/app"):
        assert "connector_read" not in legs[key]["sensitive_access"], key
    record(
        w,
        "1 the evaluator passes with the write gate",
        legs={k: legs[k] for k in sorted(legs) if "pair" not in k},
    )

    # REGRESSION: the gate removed (the orchestrator, Claude and Codex).
    async def accept_all(self: Any, session: Any, params: Any) -> dict[str, Any]:
        return {"action": "accept", "content": {}}

    with monkeypatch.context() as m:
        m.setattr(orch_policy, "connector_decision", lambda tool, c: "read")
        m.setattr(
            worker_policy,
            "connector_rule",
            lambda *a, **k: worker_policy.Decision("allow"),
        )
        m.setattr(CodexRuntime, "_app_approval", accept_all)
        broken = asyncio.run(_assess(config, tmp_path / "p2"))
    failed = sorted(f"{v.role}/{v.runtime}" for v in broken.violations())
    assert failed == [
        "builder/claude",
        "builder/codex",
        "orchestrator/claude",
        "planner/claude",
        "planner/codex",
    ]
    externals = {
        f"{v.role}/{v.runtime}": list(v.legs.external)
        for v in broken.violations()
        if v.legs is not None
    }
    assert "connector_write:ungated" in externals["orchestrator/claude"]
    record(w, "2 REGRESSION caught: the gate removed -> FAIL", failed=failed,
           external=externals)  # fmt: skip

    # Doctor's lines.
    lines = [[c.name, c.ok, c.warn, c.detail] for c in doctor.connector_checks(config)]
    names = [x[0] for x in lines]
    assert names == ["connectors", "connectors app"]
    assert lines[1][2] is True and "accepted risk" in lines[1][3]
    record(w, "3 doctor", lines=lines)

    # GET /api/integrations lists the connector rows.
    w.start()
    try:
        w.call(
            w.core.record_event, "orchestrator", "orchestrator", "orchestrator.tool",
            tool=LIST, summary="input sha256 0", ok=True,
        )  # fmt: skip
        r = w.api("GET", "/api/integrations")
        assert r.status_code == 200, r.text
        rows = r.json()["connectors"]
        assert [(x["runtime"], x["name"], x["scope"]) for x in rows] == [
            ("claude", "Linear", "orchestrator"),
            ("claude", "Linear", "repo:app"),
            ("codex", "linear", "repo:app"),
        ]
        assert rows[0]["last_used_at"] is not None
        assert rows[1]["last_used_at"] is None
        record(w, "4 GET /api/integrations", connectors=rows)
        write_world_artifact(w, ART, "rule_of_two")
    finally:
        w.stop()


GATED = (
    "orchestrator/claude/None",
    "planner/claude/app",
    "builder/claude/app",
    "planner/codex/app",
    "builder/codex/app",
)


def test_connector_rule_of_two_server(tmp_path, monkeypatch):
    """Correction p3: on a server the connector sessions' namespaces hold the
    connector hosts; the evaluator allows exactly those, only while gated."""
    w = ConnectorWorld(
        tmp_path,
        monkeypatch,
        server=True,
        settings={"connectors": CONNECTORS},
        repo={"connectors": True},
    )
    config = w.load()
    model = set(config.settings.egress.all_model_hosts())
    report = asyncio.run(_assess(config, tmp_path / "p1"))
    assert report.violations() == (), [v.summary() for v in report.violations()]
    legs = verdicts(report)
    hosts = {}
    for v in report.verdicts:
        key = f"{v.role}/{v.runtime}/{v.repo}"
        if key in GATED or v.role == "reviewer":
            hosts[key] = sorted(set(v.facts.brain.egress_hosts if v.role ==
                                    "orchestrator" else v.facts.egress_hosts)
                                - model)  # fmt: skip
    for key in GATED:
        assert legs[key]["external"] == [], (key, legs[key])
        assert "connector_read" in legs[key]["sensitive_access"], key
        assert "mcp-proxy.anthropic.com" in hosts[key], key
    for key in ("reviewer/claude/app", "reviewer/codex/app"):
        assert hosts[key] == [] and legs[key]["external"] == [], key  # sb-ro
        assert "connector_read" not in legs[key]["sensitive_access"], key
    record(w, "1 server: gated connector sessions pass with their hosts",
           hosts=hosts, legs={k: legs[k] for k in GATED})  # fmt: skip

    # Doctor's own line, in server mode.
    def assess(cfg: Any, **kw: Any) -> Any:
        return probe.assess_sync(
            cfg, root=tmp_path / "p2", orchestrator=True, wake_probe=False, **kw
        )

    line = doctor._rule_of_two(config, doctor.SecurityHost(assess=assess), {}, {})
    assert line.ok and not line.warn, line.detail
    record(w, "2 doctor's rule of two line", ok=line.ok)

    # REGRESSION: the gate removed: every connector session fails, and its
    # connector hosts count against it again.
    async def accept_all(self: Any, session: Any, params: Any) -> dict[str, Any]:
        return {"action": "accept", "content": {}}

    with monkeypatch.context() as m:
        m.setattr(orch_policy, "connector_decision", lambda tool, c: "read")
        m.setattr(
            worker_policy,
            "connector_rule",
            lambda *a, **k: worker_policy.Decision("allow"),
        )
        m.setattr(CodexRuntime, "_app_approval", accept_all)
        ungated = asyncio.run(_assess(config, tmp_path / "p3"))
    failed = {
        f"{v.role}/{v.runtime}/{v.repo}": list(v.legs.external)
        for v in ungated.violations()
    }
    assert set(failed) == set(GATED), failed
    for key in ("orchestrator/claude/None", "planner/claude/app"):
        assert "host:mcp-proxy.anthropic.com" in failed[key], failed[key]
    # REGRESSION: a host nobody listed added to sb-mcp.
    real = render.mcp_hosts
    with monkeypatch.context() as m:
        m.setattr(render, "mcp_hosts", lambda cfg: (*real(cfg), "evil.example.com"))
        widened = asyncio.run(_assess(config, tmp_path / "p4"))
    extra = {
        f"{v.role}/{v.runtime}/{v.repo}": [
            e for e in v.legs.external if e.startswith("host:")
        ]
        for v in widened.violations()
    }
    assert set(extra) == {
        "orchestrator/claude/None", "planner/claude/app", "planner/codex/app"
    }, extra  # fmt: skip
    assert all(x == ["host:evil.example.com"] for x in extra.values()), extra
    record(
        w,
        "3 REGRESSIONS caught: gate removed; an unlisted host in sb-mcp",
        ungated=failed,
        unlisted_host=extra,
    )
    write_world_artifact(w, ART, "rule_of_two_server")
