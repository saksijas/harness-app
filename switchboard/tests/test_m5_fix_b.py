# M5 final fix B
"""M5 Task 21, fix group B: the server, graph, socket-guard, reason-text and
import-warning fixes from the final security and product reviews. The first
test of each security finding is the review's probe, copied in as a test.
The doctor's fix texts (product P2-2) are pinned in ``test_doctor.py``.

Failure modes, written down before the code:

Security M1 (uvicorn loads a WebSocket protocol)
1a. ``serve`` builds a ``uvicorn.Config`` whose ``ws`` is not "none" (the
    socket or the TCP path): uvicorn then loads a WebSocket implementation,
    and an ``Upgrade: websocket`` request becomes an ASGI ``websocket`` scope
    that no HTTP dependency (``require_login``, the same-origin check) runs on;
1b. with ``ws="none"`` an Upgrade request is dropped or answered by uvicorn
    itself instead of reaching the HTTP route: a logged-in request must get
    the route's 200, one without the header ``require_login``'s 403;
1c. the change touches anything else of the config (graceful shutdown,
    host and port).

Security M5 (the router's ``last_node`` is not type-checked)
2a. a forged non-str ``last_node`` (list, dict, int, None) in the replayed
    ``__start__`` input raises inside the router (``GraphSpec.allowed``
    hashes it) -> ``ainvoke`` raises -> ``advance`` asks a failure question;
2b. it is routed as anything but ``START`` (a divergence alarm recorded with
    a non-str source);
2c. a real string divergence stops raising the alarm.

Security M6 (the E2E socket guard misses DNS and UDP)
3a. ``socket.getaddrinfo`` of a non-local name reaches the resolver and is
    not recorded (DNS egress passes the guard);
3b. ``socket.socket.sendto`` (both signatures) to a non-loopback address
    sends and is not recorded (UDP egress passes the guard);
3c. the guard breaks loopback: ``getaddrinfo`` of None (a bind), localhost or
    a loopback address, or a datagram to 127.0.0.1;
3d. installing it twice wraps twice.

Product P2-3 (the unavailable reason stutters)
5a. the reason still reads "the langgraph executor is not available: ...",
    which the chip prefixes with "LangGraph unavailable: ";
5b. it loses the cause, or the engine's waiting reason and the API's
    ``waiting_on`` (observe) read differently;
5c. it does not point at ``switchboard doctor`` (executor).

Product minor (the startup warning)
6a. ``require_langgraph`` prints langchain-core's
    ``LangChainPendingDeprecationWarning`` (the serializer's default
    ``allowed_objects``) when LangGraph is first imported;
6b. the filter is global: the same category from another module, or another
    category from LangGraph, is silenced too;
6c. the filter goes in before langchain-core's own "default" filter (which
    langchain-core inserts when it is imported), so it silences nothing.
"""

import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from switchboard.app import build
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.serve import serve
from switchboard.workflow import executors, records, transitions
from switchboard.workflow.engine import StartAgentStep, Wait
from switchboard.workflow.graph import build as graph_build
from switchboard.workflow.graph import observe
from switchboard.workflow.graph import state as st
from switchboard.workflow.graph.spec import DELIVER_V1, GRAPHS
from tests import test_graph_build as tgb
from tests import test_graph_executor, test_serve, workflow_fixtures
from tests.e2e import m5_harness
from tests.test_graph_executor import (  # 031 Task 14: stack reviews
    GRAPH,
    ex_of,
    failed_steps,
    lg_stack,
    reviewed,
    thread,
)

H = {"Tailscale-User-Login": "me@example.com"}
sock_dir = test_serve.sock_dir
fake_server = test_serve.fake_server
core_db = workflow_fixtures.core_db
world = workflow_fixtures.world
lg = test_graph_executor.lg
FORGED = (["x"], {"a": 1}, 7, None)


async def _asgi(scope, receive, send) -> None:  # a real ASGI callable to load
    return None


# --- M1: no WebSocket protocol ---------------------------------------------------


def test_serve_loads_no_websocket_protocol(config, sock_dir, fake_server) -> None:
    """The review's probe (probe_uvicorn_ws.py): which WebSocket
    implementation serve's uvicorn.Config loads, on the socket and on TCP."""
    config.settings.bind_socket = sock_dir / "sb.sock"
    serve(_asgi, config.settings)
    config.settings.bind_socket = None
    serve(_asgi, config.settings)
    (sock_cfg, sockets), (tcp_cfg, _) = fake_server
    sockets[0].close()
    for cfg in (sock_cfg, tcp_cfg):
        assert cfg.ws == "none"
        assert cfg.timeout_graceful_shutdown == 5  # 1c
        cfg.load()
        assert cfg.ws_protocol_class is None
    assert (tcp_cfg.host, tcp_cfg.port) == ("127.0.0.1", 8700)


def _upgrade(path: Path, login: str | None) -> tuple[int, bytes]:
    """A WebSocket upgrade for GET /api/inbox over the Unix socket: the status
    and the body (read to its Content-Length; the connection stays open)."""
    lines = [
        "GET /api/inbox HTTP/1.1",
        "Host: sb",
        "Upgrade: websocket",
        "Connection: Upgrade",
        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
        "Sec-WebSocket-Version: 13",
    ]
    if login is not None:
        lines.append(f"Tailscale-User-Login: {login}")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
        c.settimeout(5)
        c.connect(str(path))
        c.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = c.recv(65536)
            if not chunk:
                break
            buf += chunk
        head, _, body = buf.partition(b"\r\n\r\n")
        length = None
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length":
                length = int(value.strip())
        while length is not None and len(body) < length:
            chunk = c.recv(65536)
            if not chunk:
                break
            body += chunk
    return int(head.split(b" ")[1]), body


def test_an_upgrade_request_is_plain_http_behind_require_login(
    config, sock_dir, monkeypatch
) -> None:
    """The review's live probe (probe_uvicorn_ws_live.py), through serve()
    itself and the real app: an Upgrade request is an HTTP request, so
    require_login decides it (1a, 1b)."""
    config.settings.bind_socket = sock_dir / "sb.sock"
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    servers: list[uvicorn.Server] = []

    class Recording(uvicorn.Server):
        def __init__(self, cfg: uvicorn.Config) -> None:
            super().__init__(cfg)
            servers.append(self)

    monkeypatch.setattr(uvicorn, "Server", Recording)
    runner = threading.Thread(target=serve, args=(app, config.settings))
    runner.start()
    try:
        deadline = time.monotonic() + 10
        while not (servers and servers[0].started) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert servers and servers[0].started
        status, body = _upgrade(config.settings.bind_socket, H["Tailscale-User-Login"])
        assert status == 200, body  # the HTTP route answered, logged in
        assert body.startswith(b"{") or body.startswith(b"["), body
        status, body = _upgrade(config.settings.bind_socket, None)
        assert (status, body) == (403, b'{"detail":"forbidden"}')  # require_login
        status, body = _upgrade(config.settings.bind_socket, "intruder@example.com")
        assert (status, body) == (403, b'{"detail":"forbidden"}')
        assert servers[0].config.ws_protocol_class is None
    finally:
        if servers:
            servers[0].should_exit = True
        runner.join(10)
    assert not runner.is_alive()
    manager.core.conn.close()


# --- M5: the router's last_node ------------------------------------------------------


def test_the_probe_a_forged_last_node_makes_allowed_raise() -> None:
    """The review's probe (probe_router_last_node.py), as it was given: what
    the router hands GraphSpec.allowed. A str that names no node is only a
    divergence; the router must never pass anything else (fix in the router)."""
    s = GRAPHS["deliver/1"]
    phase = s.phase_nodes[1]
    assert s.allowed("not-a-node", phase) is False
    for forged in (["x"], {"a": 1}):
        with pytest.raises(TypeError, match="unhashable"):
            s.allowed(forged, phase)


@pytest.mark.parametrize("forged", FORGED, ids=["list", "dict", "int", "none"])
async def test_a_forged_last_node_routes_as_start(core_db, forged) -> None:
    """2a, 2b: Core's target, no exception, no alarm (START reaches any node)."""
    core, _ = core_db
    wf, plan = tgb._setup(core)
    transitions.close_and_next(core, plan, "succeeded", "build")
    eng = tgb.ScriptedEngine(core, wf, [tgb.Entry(tgb._open(StartAgentStep))])
    progs = tgb.Progs()
    route = graph_build._router(DELIVER_V1, eng, progs)
    state = {"workflow_id": wf, "last_node": forged}
    assert await route(state, tgb._cfg(wf)) == "build"
    assert tgb._diverged(core, wf) == []
    assert eng.performed == [] and eng.failures == []


async def test_a_real_divergence_still_raises_the_alarm(core_db) -> None:
    """2c: a str source is checked as before."""
    core, _ = core_db
    wf, plan = tgb._setup(core)
    transitions.close_and_next(core, plan, "succeeded", "build")
    eng = tgb.ScriptedEngine(core, wf, [tgb.Entry(tgb._open(StartAgentStep))])
    route = graph_build._router(DELIVER_V1, eng, tgb.Progs())
    assert await route({"workflow_id": wf, "last_node": "plan"}, tgb._cfg(wf)) == (
        "build"
    )
    (alarm,) = tgb._diverged(core, wf)
    assert (alarm["src"], alarm["dst"]) == ("plan", "build")


async def test_a_forged_start_input_runs_the_graph_from_core(core_db) -> None:
    """2a through the compiled graph: the forged input is the __start__ input
    the router reads; the invocation goes on from Core's rows."""
    core, _ = core_db
    wf, plan = tgb._setup(core)
    transitions.close_and_next(core, plan, "succeeded", "build")
    script = [
        tgb.Entry(tgb._open(StartAgentStep), tgb._running),
        tgb.Entry(Wait("agent working"), advance=False),
    ]
    eng = tgb.ScriptedEngine(core, wf, script)
    app = tgb._app(DELIVER_V1, eng, tgb.Progs())
    forged = {**tgb._start(core, wf), "last_node": ["x"]}
    seen, paused = await tgb._run(app, forged, wf)
    assert seen == ["build"], seen
    assert eng.failures == [] and len(eng.performed) == 1
    assert tgb._diverged(core, wf) == []
    assert [p["reason"] for p in paused] == ["agent working"]


async def test_a_forged_save_is_replayed_and_never_asks(lg) -> None:
    """2a end to end, the review's case: the thread's only save is its input
    (as after a crash before the first step) and that __start__ input carries
    a list as last_node. The executor replays it; the first review starts and
    the workflow goes on to the next, with no failed step and no question
    (031 Task 14: a stack review; was a delivery to its plan gate)."""
    w = lg
    d = lg_stack(w, prs=(11, 12))
    spec, graph = ex_of(w)._graph(GRAPH)
    view = records.load_view(w.core, d.wf_id)
    forged = {**st.initial_state(view, spec), "last_node": ["x"]}
    cfg = {"configurable": {"thread_id": d.wf_id, "workflow_id": d.wf_id}}
    await graph.aupdate_state(cfg, forged, as_node="__input__")
    snap = await graph.aget_state(cfg)
    assert snap.next == ("__start__",) and not snap.interrupts  # a pending input
    await w.advance(d.wf_id)  # the executor replays the pending __start__
    assert thread(w, d.wf_id).thread_id == d.wf_id  # that save, not a reset
    assert failed_steps(w, d.wf_id) == [] and w.question(d.wf_id) is None
    assert w.step(d.first_step_id).state == "running"  # PR 11's review started
    await reviewed(w, d.first_step_id)
    await w.settle()
    nxt = w.open_step(d.wf_id)
    assert nxt.kind == "review_pr" and nxt.input["position"] == 2, nxt
    assert w.question(d.wf_id) is None and failed_steps(w, d.wf_id) == []
    assert thread(w, d.wf_id).diverged == 0


# --- M6: the socket guard catches DNS and UDP ----------------------------------------


@pytest.fixture
def leaks(monkeypatch) -> list[str]:
    """Stand-ins for the real resolver and sendto, installed before the guard
    (so the guard wraps them): a name or a non-loopback datagram that gets
    past the guard is recorded here and goes nowhere. Loopback passes."""
    leaked: list[str] = []
    real_gai = socket.getaddrinfo
    real_sendto = socket.socket.sendto

    def getaddrinfo(host, port, *a, **k):
        if host is None or host == "localhost" or m5_harness._is_ip(str(host)):
            return real_gai(host, port, *a, **k)
        leaked.append(f"getaddrinfo {host}")
        raise socket.gaierror(socket.EAI_NONAME, "the test's resolver stand-in")

    def sendto(self, data, *args):
        address = args[-1]
        if not m5_harness._local(self.family, address):
            leaked.append(f"sendto {address}")
            raise OSError("the test's sendto stand-in")
        return real_sendto(self, data, *args)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    return leaked


def test_the_guard_refuses_dns_and_udp_and_records_them(monkeypatch, leaks) -> None:
    """3a, 3b, 3d (offline: the stand-ins above are the 'real' calls)."""
    guard = m5_harness.install_socket_guard(monkeypatch)
    assert m5_harness.install_socket_guard(monkeypatch) is guard
    with pytest.raises(OSError):
        socket.getaddrinfo("example.com", 443)
    with pytest.raises(OSError):
        socket.getaddrinfo("api.telegram.org", 443, socket.AF_INET)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        with pytest.raises(OSError):
            udp.sendto(b"q", ("192.0.2.1", 53))
        with pytest.raises(OSError):
            udp.sendto(b"q", 0, ("192.0.2.1", 53))  # the flags signature
    assert leaks == [], leaks
    assert len(guard) == 4, guard
    assert any("example.com" in g for g in guard), guard
    assert any("api.telegram.org" in g for g in guard), guard
    assert sum("192.0.2.1" in g for g in guard) == 2, guard
    guard.clear()  # this test's own attempts


def test_the_guard_lets_loopback_resolve_and_send(monkeypatch, leaks) -> None:
    """3c."""
    guard = m5_harness.install_socket_guard(monkeypatch)
    assert socket.getaddrinfo(None, 0, socket.AF_INET, socket.SOCK_STREAM, 0,
                              socket.AI_PASSIVE)  # fmt: skip
    assert socket.getaddrinfo("localhost", 80)
    assert socket.getaddrinfo("127.0.0.1", 80)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx:
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(5)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
            tx.sendto(b"one", rx.getsockname())
            tx.sendto(b"two", 0, rx.getsockname())
        assert {rx.recvfrom(16)[0], rx.recvfrom(16)[0]} == {b"one", b"two"}
    assert guard == [] and leaks == []


# --- P2-3: the unavailable reason -----------------------------------------------------


def test_the_unavailable_reason_reads_once_and_points_at_the_doctor() -> None:
    """5a, 5c."""
    text = executors.unavailable_reason("langgraph", "graph saves: disk is full")
    assert text == (
        "the LangGraph executor is unavailable: graph saves: disk is full; "
        "see `switchboard doctor` (executor)"
    )
    assert "not available" not in text and "LangGraph unavailable" not in text


async def test_the_engine_and_the_api_give_the_same_reason(world) -> None:
    """5b: a failed acceptance; the engine's waiting reason is observe's."""
    w = world
    d = lg_stack(w)  # 031 Task 14: a stack review (was a delivery)
    test_graph_executor.use_setting(w, "langgraph")
    await w.engine.start_executors(env={"LANGSMITH_API_KEY": "x"})
    status = w.engine.executor_status["langgraph"]
    assert not status.passed
    await w.advance(d.wf_id)
    reason = w.engine.waiting_reason(d.wf_id)
    assert reason == executors.unavailable_reason("langgraph", status.reason)
    assert reason.startswith("the LangGraph executor is unavailable: tracing: ")
    wf = records.get_workflow(w.core, d.wf_id)
    assert observe.unavailable(w.engine, wf) == reason
    assert observe.executor_out(w.engine, wf).waiting_on.reason == reason
    assert w.question(d.wf_id) is None and failed_steps(w, d.wf_id) == []


def test_the_api_reasons_before_the_engine_starts() -> None:
    """5b: the other two observe reasons have the same shape."""

    class Wf:
        executor, executor_version = "langgraph", "review_stack/1"

    class Engine:
        def __init__(self) -> None:
            self.executor_status: dict = {}

    assert observe.unavailable(None, Wf()) == executors.unavailable_reason(
        "langgraph", "delivery workflows are not running"
    )
    assert observe.unavailable(Engine(), Wf()) == executors.unavailable_reason(
        "langgraph", "not started"
    )


# --- the startup warning ---------------------------------------------------------

_IMPORT = textwrap.dedent(
    """
    import warnings
    from switchboard.workflow.graph import deps
    deps.require_langgraph()
    from langchain_core._api.deprecation import LangChainPendingDeprecationWarning
    warnings.warn(LangChainPendingDeprecationWarning("canary-other-module"))
    warnings.warn_explicit("canary-other-category", UserWarning, "x.py", 1,
                           module="langgraph.canary")
    """
)


def test_importing_langgraph_prints_no_pending_deprecation_warning() -> None:
    """6a, 6b, 6c: a fresh interpreter (the import happens once per process)."""
    out = subprocess.run(
        [sys.executable, "-c", _IMPORT],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert "allowed_objects" not in out.stderr, out.stderr  # 6a, 6c
    assert "canary-other-module" in out.stderr, out.stderr  # 6b: not global
    assert "canary-other-category" in out.stderr, out.stderr


# end M5 final fix B
