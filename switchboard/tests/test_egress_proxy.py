"""M4S Task 7: the allowlisting egress proxy (spec §5.3 rules 1-8, S8, E3).

Failure modes (written before the code):

1. Anything but `CONNECT host:443 HTTP/1.x` is tunnelled: an absolute-form
   `GET http://pypi.org/` (plain HTTP through the proxy), an origin-form
   `GET /`, a lower-case method, HTTP/2, extra spaces, a missing port, a bare
   `\\n` smuggling a second line into the request line.
2. The head is unbounded: a 9 KiB head is buffered, or a head that never
   ends (slowloris) holds a slot forever. A client that closes early crashes
   the handler or leaks its slot.
3. A host is matched loosely: suffix, case or trailing-dot variants of an
   allowed host, a name that is not in the hosts file, a non-ASCII name
   that folds into an allowed ASCII one.
4. An IP literal is dialled (dotted, v6, bracketed, and the inet_aton forms
   2130706433, 0x7f000001, 0177.0.0.1, 127.1), or a userinfo/percent/
   wildcard/bracketed name slips through as a host.
5. A port other than 443 (80, 8443, 0443, 99999) is dialled.
6. DNS rebinding: an allowed name resolves to the tailnet (100.64/10),
   loopback, metadata (169.254.169.254), private, ULA, a mapped or
   IPv4-compatible form of those, the unspecified `::` (Linux connects it to
   the local host), local-use NAT64, or garbage; the proxy dials it, or
   dials by NAME (a second lookup the rebinder controls) instead of the
   vetted address. With a mixed answer only the public address is dialled.
7. The resolver or the connector hangs or fails: the client waits forever,
   or the slot leaks. An empty answer is reported as a private address.
8. More than `max_tunnels` connections are served (fd exhaustion); a closed
   tunnel never frees its slot.
9. A tunnel lives forever (no idle timeout), or one quiet direction kills a
   tunnel whose other direction is busy (a long download); a peer that never
   reads stalls the pump forever; more than `cap_bytes` goes either way.
   Bytes the client pipelines after the head are lost.
10. The hosts file is trusted: a wildcard, an IP, a port, a non-normal
    spelling, a duplicate, non-ASCII or an empty list is loaded; the error
    does not say which line. A builder namespace (model hosts + 32 repo
    hosts) is refused by the per-repo MAX_HOSTS.
11. The systemd socket is trusted: LISTEN_PID of another process, LISTEN_FDS
    other than 1, an fd that is not a listening loopback TCP socket, or the
    LISTEN_* variables left in the environment. `--listen` binds a
    non-loopback address (an open proxy on the host's network).
12. A secret reaches the log, the client or the upstream: request headers
    (Proxy-Authorization), payload or an unprintable host appear in a log
    line or a refusal body; the CONNECT head is forwarded upstream; the
    proxy adds a header.
13. A bad --ns, hosts file or socket starts the proxy anyway (main must
    refuse with exit 64).

Every test runs the real proxy in-process on 127.0.0.1 with a fake resolver
and a connector that dials an in-process fake upstream. Nothing here
touches the real network; the real resolver is only asked for `localhost`.
"""

import asyncio
import contextlib  # M4S final fix B
import json
import os
import resource  # M4S final fix B
import socket
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.egress import proxy as px
from switchboard.egress.hosts import is_blocked_address
from switchboard.egress.proxy import (
    Decision,
    ProxyServer,
    load_hosts,
    systemd_listen_socket,
)

HOSTS = frozenset({"pypi.org", "files.pythonhosted.org", "api.anthropic.com"})
PUBLIC = "104.16.0.1"
CANARY = "canary-m4s-t7-7f3a"


# --- fakes at the external boundaries ---------------------------------------


class FakeResolver:
    """host -> answers | "hang" | an exception; unknown hosts get PUBLIC."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.asked: list[str] = []

    async def resolve(self, host):
        self.asked.append(host)
        a = self.answers.get(host, [PUBLIC])
        if a == "hang":
            await asyncio.sleep(3600)
        if isinstance(a, BaseException):
            raise a
        return list(a)


class Upstream:
    """The fake upstream, on 127.0.0.1:0: records every byte it receives.
    echo: echoes; flood: sends 4 KiB at once; ticker: one byte every 50 ms
    ten times, then closes; stall: never reads until released."""

    def __init__(self, mode="echo"):
        self.mode = mode
        self.received = bytearray()
        self.server = None
        self.port = 0
        self.release = asyncio.Event()

    async def start(self):
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _handle(self, r, w):
        try:
            if self.mode == "flood":
                w.write(b"x" * 4096)
                await w.drain()
            if self.mode == "ticker":
                for _ in range(10):
                    w.write(b"t")
                    await w.drain()
                    await asyncio.sleep(0.05)
                return
            if self.mode == "stall":
                await self.release.wait()
                return
            while data := await r.read(65536):
                self.received += data
                if self.mode == "echo":
                    w.write(data)
                    await w.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            w.close()


class Connector:
    """Dials the fake upstream whatever address it is given; records it."""

    def __init__(self, port, fail=None):
        self.port = port
        self.fail = fail
        self.opened: list[tuple[str, int]] = []

    async def open(self, ip, port):
        self.opened.append((ip, port))
        if self.fail == "hang":
            await asyncio.sleep(3600)
        if self.fail is not None:
            raise self.fail
        return await asyncio.open_connection("127.0.0.1", self.port)


@asynccontextmanager
async def running(hosts=HOSTS, answers=None, mode="echo", fail=None, **kw):
    upstream = Upstream(mode)
    await upstream.start()
    resolver = FakeResolver(answers)
    connector = Connector(upstream.port, fail)
    decisions: list[Decision] = []
    proxy = ProxyServer(
        "sb-b-platform",
        hosts,
        resolver=resolver,
        connector=connector,
        log=decisions.append,
        **kw,
    )
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    env = SimpleNamespace(
        port=server.sockets[0].getsockname()[1],
        proxy=proxy,
        decisions=decisions,
        resolver=resolver,
        connector=connector,
        upstream=upstream,
    )
    try:
        yield env
    finally:
        upstream.release.set()
        server.close()
        upstream.server.close()


def head(target: bytes | str, extra: bytes = b"") -> bytes:
    if isinstance(target, str):
        target = target.encode()
    return b"CONNECT %s HTTP/1.1\r\nHost: %s\r\n%s\r\n" % (target, target, extra)


async def send(env, data: bytes):
    r, w = await asyncio.open_connection("127.0.0.1", env.port)
    if data:
        w.write(data)
        await w.drain()
    return r, w


async def response_head(r) -> int:
    got = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 3)
    return int(got.split(b" ")[1])


async def refused(env, data: bytes) -> tuple[int, bytes]:
    """The status and the whole response; reading to EOF proves the close."""
    r, w = await send(env, data)
    got = await asyncio.wait_for(r.read(), 3)
    w.close()
    return int(got.split(b" ")[1]), got


async def tunnel(env, target="pypi.org:443", extra=b""):
    r, w = await send(env, head(target, extra))
    assert await response_head(r) == 200
    return r, w


async def settled(env, n=1) -> list[Decision]:
    for _ in range(300):
        if len(env.decisions) >= n:
            return env.decisions
        await asyncio.sleep(0.01)
    raise AssertionError(f"expected {n} decisions, got {env.decisions}")


def only(env) -> Decision:
    assert len(env.decisions) == 1, env.decisions
    return env.decisions[0]


# --- (1) allowed tunnels ------------------------------------------------------


async def test_allowed_connect_tunnels_both_ways_and_logs_bytes():
    async with running() as env:
        r, w = await tunnel(env, extra=b"Proxy-Connection: keep-alive\r\n")
        w.write(b"hello")
        await w.drain()
        assert await asyncio.wait_for(r.readexactly(5), 3) == b"hello"
        w.write_eof()
        assert await asyncio.wait_for(r.read(), 3) == b""
        w.close()
        await settled(env)
        assert only(env) == Decision(
            "sb-b-platform",
            "pypi.org",
            443,
            "allow",
            "ok",
            bytes_up=5,
            bytes_down=5,
            ended="eof",
            ms=only(env).ms,
        )
        assert env.connector.opened == [(PUBLIC, 443)]
        assert env.resolver.asked == ["pypi.org"]
        # The head (and every header in it) never goes upstream.
        assert bytes(env.upstream.received) == b"hello"
        assert env.proxy.active == 0


async def test_a_case_and_trailing_dot_variant_is_the_same_host():  # (2)
    async with running() as env:
        _r, w = await tunnel(env, "PyPI.ORG.:443")
        w.close()
        await settled(env)
        assert only(env).host == "pypi.org" and only(env).verdict == "allow"
        assert env.resolver.asked == ["pypi.org"]


async def test_bytes_pipelined_after_the_head_reach_the_upstream():  # (9)
    async with running() as env:
        r, w = await send(env, head("pypi.org:443") + b"early")
        assert await response_head(r) == 200
        assert await asyncio.wait_for(r.readexactly(5), 3) == b"early"
        w.close()
        await settled(env)
        assert only(env).bytes_up == 5


# --- (3) exact hosts, (5) port 443 only -------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        "example.com:443",
        "evil.pypi.org:443",
        "pypi.org.evil.com:443",
        "xpypi.org:443",
        "pythonhosted.org:443",
    ],
)
async def test_a_host_not_in_the_file_is_refused(target):
    async with running() as env:
        status, body = await refused(env, head(target))
        assert status == 403 and b"host not allowed" in body
        await settled(env)
        assert only(env).reason == "not_allowed" and only(env).verdict == "deny"
        assert env.resolver.asked == [] and env.connector.opened == []


@pytest.mark.parametrize(
    "target", ["pypi.org:80", "pypi.org:8443", "pypi.org:0443", "pypi.org:99999"]
)
async def test_any_port_but_443_is_refused(target):
    async with running() as env:
        status, _ = await refused(env, head(target))
        assert status == 403
        await settled(env)
        assert only(env).reason == "port"
        assert env.resolver.asked == [] and env.connector.opened == []


# --- (1) CONNECT only ---------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"GET http://pypi.org/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: pypi.org\r\n\r\n",
        b"POST pypi.org:443 HTTP/1.1\r\n\r\n",
        b"connect pypi.org:443 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:443 HTTP/2.0\r\n\r\n",
        b"CONNECT  pypi.org:443 HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org HTTP/1.1\r\n\r\n",
        b"CONNECT pypi.org:443\r\n\r\n",
        b"CONNECT pypi.org:443 HTTP/1.1\nX: y\r\n\r\n",
        b"\r\n\r\n",
    ],
)
async def test_anything_but_connect_gets_405(data):
    async with running() as env:
        status, _ = await refused(env, data)
        assert status == 405
        await settled(env)
        assert only(env).reason == "not_connect" and only(env).host == ""
        assert env.resolver.asked == [] and env.connector.opened == []


# --- (2) a bounded head -------------------------------------------------------


async def test_a_9_kib_head_gets_400():
    async with running() as env:
        status, _ = await refused(
            env, head("pypi.org:443", b"X: " + b"a" * 9000 + b"\r\n")
        )
        assert status == 400
        await settled(env)
        assert only(env).reason == "head_too_large"
        assert env.resolver.asked == []


async def test_a_head_of_exactly_8_kib_is_accepted():
    base = head("pypi.org:443", b"X: \r\n")
    data = head("pypi.org:443", b"X: " + b"a" * (8192 - len(base)) + b"\r\n")
    assert len(data) == 8192
    async with running() as env:
        r, w = await send(env, data)
        assert await response_head(r) == 200
        w.close()


async def test_a_head_that_never_ends_is_closed_after_head_timeout():
    async with running(head_timeout=0.1) as env:
        r, w = await send(env, b"CONNECT pypi.org:443 HTTP/1.1\r\n")
        got = await asyncio.wait_for(r.read(), 3)  # EOF: the proxy closed it
        assert got.startswith(b"HTTP/1.1 408 ")
        w.close()
        await settled(env)
        assert only(env).reason == "head_timeout"
        assert env.resolver.asked == [] and env.proxy.active == 0


async def test_a_client_that_closes_before_the_head_frees_its_slot():
    async with running() as env:
        _r, w = await send(env, b"CONNECT pypi")
        w.close()
        await settled(env)
        assert only(env).reason == "client_closed" and env.proxy.active == 0


# --- (4) IP literals and non-hostnames ---------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        "1.1.1.1:443",
        "[::1]:443",
        "::1:443",
        "2130706433:443",
        "0x7f000001:443",
        "0177.0.0.1:443",
        "127.1:443",
        "[fd7a:115c:a1e0::1]:443",
        "169.254.169.254:443",
    ],
)
async def test_ip_literals_are_refused_before_any_lookup(target):
    async with running() as env:
        status, _ = await refused(env, head(target))
        assert status == 403
        await settled(env)
        assert only(env).reason == "ip_literal"
        assert env.resolver.asked == [] and env.connector.opened == []


@pytest.mark.parametrize(
    "target",
    [
        b"user@pypi.org:443",
        b"pypi%2eorg:443",
        b"*.pypi.org:443",
        b"pypi.org..:443",
        b"[pypi.org]:443",
        b"pypi:443",
        b"example.123:443",
        b"py_pi.org:443",
        b"\xe2\x84\xaaey.org:443",
        b"pypi.org\x00.x:443",
    ],
)
async def test_non_hostnames_are_refused(target):
    async with running(hosts=HOSTS | {"key.org"}) as env:
        status, _ = await refused(env, head(target))
        assert status == 403
        await settled(env)
        assert only(env).reason == "bad_host"
        assert env.resolver.asked == [] and env.connector.opened == []


# --- (6) DNS rebinding --------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        ["100.100.1.1"],
        ["169.254.169.254"],
        ["::ffff:127.0.0.1"],
        ["127.0.0.1"],
        ["10.0.0.5"],
        ["192.168.1.1"],
        ["fd7a:115c:a1e0::1"],
        ["::1"],
        ["0.0.0.0"],
        ["::"],
        ["::127.0.0.1"],
        ["::ffff:0:7f00:1"],
        ["64:ff9b:1::7f00:1"],
        ["64:ff9b::a9fe:a9fe"],
        ["fe80::1%eth0"],
        ["ff02::1"],
        ["not-an-address"],
        ["10.0.0.5", "::1", "100.64.0.1"],
    ],
)
async def test_a_name_resolving_only_to_blocked_addresses_is_refused(answer):
    async with running(answers={"pypi.org": answer}) as env:
        status, body = await refused(env, head("pypi.org:443"))
        assert status == 403 and b"resolves to a private address" in body
        await settled(env)
        assert only(env).reason == "private_address"
        assert env.connector.opened == []


@pytest.mark.parametrize(
    "ip", ["::", "::127.0.0.1", "::ffff:0:7f00:1", "64:ff9b:1::7f00:1", "ff02::1"]
)
def test_the_shared_rule_blocks_the_task_7_additions(ip):
    assert is_blocked_address(ip)


async def test_a_mixed_answer_dials_the_public_address_only_by_address():
    answers = {"pypi.org": ["10.0.0.5", "::1", PUBLIC, "2606:4700::1111"]}
    async with running(answers=answers) as env:
        _r, w = await tunnel(env)
        w.close()
        await settled(env)
        # Dialled once, by the vetted address: never by name (no second
        # lookup a rebinding server could answer differently).
        assert env.connector.opened == [(PUBLIC, 443)]
        assert env.resolver.asked == ["pypi.org"]


# --- (7) resolver and connector failures --------------------------------------


@pytest.mark.parametrize(
    "answer", [[], "hang", socket.gaierror(socket.EAI_NONAME, "x"), OSError("x")]
)
async def test_a_failed_or_slow_lookup_is_resolve_failed(answer):
    async with running(answers={"pypi.org": answer}, resolve_timeout=0.1) as env:
        status, _ = await refused(env, head("pypi.org:443"))
        assert status == 502
        await settled(env)
        assert only(env).reason == "resolve_failed"
        assert env.connector.opened == [] and env.proxy.active == 0


@pytest.mark.parametrize("fail", ["hang", ConnectionRefusedError(), OSError("x")])
async def test_a_failed_or_slow_connect_is_connect_failed(fail):
    async with running(fail=fail, connect_timeout=0.1) as env:
        status, _ = await refused(env, head("pypi.org:443"))
        assert status == 502
        await settled(env)
        assert only(env).reason == "connect_failed" and env.proxy.active == 0


# --- (8) bounded connections --------------------------------------------------


async def test_the_default_limits_are_the_spec_values():
    p = ProxyServer(
        "sb-ro", HOSTS, resolver=FakeResolver(), connector=None, log=lambda d: None
    )
    assert p.max_tunnels == 256
    # M4S final fix B, a deliberate change: a short head timeout (was 10 s)
    # and a separate cap on connections still sending their head.
    assert p.max_heads == 64
    assert (p.head_timeout, p.resolve_timeout, p.connect_timeout) == (5, 5, 10)
    assert p.idle_timeout == 600 and p.cap_bytes == 2 << 30
    assert px.MAX_HEAD == 8192


async def test_one_past_max_tunnels_gets_503_and_a_closed_tunnel_frees_a_slot():
    async with running(max_tunnels=3) as env:
        open_ = [await tunnel(env) for _ in range(3)]
        # M4S final fix B, a deliberate change: a client is refused for a
        # full proxy once its request is accepted, not on connect (was:
        # `refused(env, b"")`, Decision host "" port 0): idle clients
        # without a head no longer hold or need a tunnel slot.
        status, _ = await refused(env, head("pypi.org:443"))
        assert status == 503
        await settled(env)
        assert only(env) == Decision(
            "sb-b-platform", "pypi.org", 443, "deny", "busy", ms=only(env).ms
        )
        assert env.connector.opened == [(PUBLIC, 443)] * 3  # never dialled
        open_[0][1].close()
        for _ in range(300):
            if env.proxy.active == 2:
                break
            await asyncio.sleep(0.01)
        r, w = await tunnel(env)
        assert env.proxy.active == 3
        for _, writer in [*open_[1:], (r, w)]:
            writer.close()


# M4S final fix B. Failure modes, written before the code:
# 8b. a connection that never sends its head holds a tunnel slot for the
#     whole head timeout, so 256 idle clients (any process in the namespace,
#     reconnecting) refuse every real tunnel with 503;
# 8c. head-phase connections are unbounded instead (fd exhaustion), or the
#     newest client is refused when they are at their cap (the idle ones
#     keep the namespace blocked); an evicted client is not closed, not
#     logged, or leaks its count;
# 8d. a refused request (403/405/408) or a busy one counts as a tunnel.
@contextlib.contextmanager
def more_fds(n: int):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = n if hard == resource.RLIM_INFINITY else min(n, hard)
    if soft < want:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    try:
        yield
    finally:
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


async def until(cond, tries=500):
    for _ in range(tries):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def test_256_idle_clients_cannot_block_a_namespace():  # 8b, 8c
    with more_fds(4096):
        async with running() as env:  # the default limits
            idle = []
            for _ in range(0, 256, 32):
                idle += await asyncio.gather(*(send(env, b"") for _ in range(32)))
            await until(lambda: len(env.decisions) >= 256 - env.proxy.max_heads)
            assert env.proxy.heads <= env.proxy.max_heads
            _r, w = await tunnel(env)  # a real client still gets through
            assert env.proxy.active == 1
            w.close()
            evicted = [d for d in env.decisions if d.reason == "head_evicted"]
            assert len(evicted) >= 256 - env.proxy.max_heads
            assert all(d.verdict == "deny" and d.host == "" for d in evicted)
            for _r, iw in idle:
                iw.close()
            await until(lambda: env.proxy.heads == 0 and env.proxy.active == 0)


async def test_an_evicted_head_is_closed_and_its_count_freed():  # 8c
    async with running(max_heads=2) as env:
        r1, w1 = await send(env, b"CONNECT pypi")  # half a head, then silence
        _r2, w2 = await send(env, b"")
        await until(lambda: env.proxy.heads == 2)
        _r3, w3 = await send(env, b"")  # the oldest (1) makes room
        assert await asyncio.wait_for(r1.read(), 3) == b""  # closed, no answer
        await settled(env)
        assert only(env).reason == "head_evicted" and env.proxy.heads == 2
        assert env.resolver.asked == []
        for w in (w1, w2, w3):
            w.close()
        await until(lambda: env.proxy.heads == 0)


async def test_heads_and_tunnels_are_counted_apart():  # 8b, 8d
    async with running(max_tunnels=1, max_heads=2) as env:
        _r, w = await tunnel(env)
        assert (env.proxy.active, env.proxy.heads) == (1, 0)
        status, _ = await refused(env, head("example.com:443"))  # 403
        assert status == 403
        status, _ = await refused(env, head("pypi.org:443"))  # busy
        assert status == 503
        await settled(env, 2)
        assert [d.reason for d in env.decisions] == ["not_allowed", "busy"]
        await until(lambda: env.proxy.heads == 0)
        assert env.proxy.active == 1
        w.close()
        await until(lambda: env.proxy.active == 0)
        _r, w = await tunnel(env)
        w.close()


async def test_head_limits_must_be_positive():  # 8c
    for kw in ({"max_heads": 0}, {"head_timeout": 0}):
        with pytest.raises(ValueError, match="positive"):
            ProxyServer(
                "sb-ro", HOSTS, resolver=FakeResolver(), connector=None,
                log=lambda d: None, **kw,
            )  # fmt: skip


# end M4S final fix B


# --- (9) idle timeout and byte cap ---------------------------------------------


async def test_an_idle_tunnel_is_closed():
    async with running(idle_timeout=0.2) as env:
        r, w = await tunnel(env)
        assert await asyncio.wait_for(r.read(), 3) == b""
        w.close()
        await settled(env)
        assert only(env).verdict == "allow" and only(env).ended == "idle"


async def test_traffic_one_way_keeps_a_tunnel_alive():
    # The client is silent for 0.5 s (longer than the idle timeout) while
    # the upstream sends: a download must not be cut as idle.
    async with running(mode="ticker", idle_timeout=0.3) as env:
        r, w = await tunnel(env)
        assert await asyncio.wait_for(r.read(), 5) == b"t" * 10
        w.close()
        await settled(env)
        assert only(env).ended == "eof" and only(env).bytes_down == 10


async def test_more_than_cap_bytes_up_closes_the_tunnel():
    async with running(cap_bytes=1024) as env:
        r, w = await tunnel(env)
        w.write(b"u" * 2048)
        await w.drain()
        got = await asyncio.wait_for(r.read(), 3)
        w.close()
        await settled(env)
        assert only(env).ended == "cap" and only(env).bytes_up <= 1024
        assert len(env.upstream.received) <= 1024 and len(got) <= 1024


async def test_more_than_cap_bytes_down_closes_the_tunnel():
    async with running(mode="flood", cap_bytes=1024) as env:
        r, w = await tunnel(env)
        got = await asyncio.wait_for(r.read(), 3)
        w.close()
        await settled(env)
        assert len(got) <= 1024
        assert only(env).ended == "cap" and only(env).bytes_down <= 1024


async def test_pipelined_bytes_count_towards_the_cap():
    async with running(cap_bytes=1024) as env:
        r, w = await send(env, head("pypi.org:443") + b"p" * 2048)
        got = await asyncio.wait_for(r.read(), 3)
        w.close()
        await settled(env)
        assert only(env).ended == "cap" and len(env.upstream.received) == 0
        assert got.startswith(b"HTTP/1.1 200 ")


async def test_a_peer_that_never_reads_is_bounded_by_the_idle_timeout():
    async with running(mode="stall", idle_timeout=0.3) as env:
        _r, w = await tunnel(env)
        w.write(b"z" * (8 << 20))  # far more than the socket buffers hold
        with suppress(ConnectionError):
            await asyncio.wait_for(w.drain(), 5)
        w.close()
        await settled(env)
        assert only(env).verdict == "allow" and only(env).ended == "idle"
        assert env.proxy.active == 0


# --- (12) no secret in the log, the response or the upstream -------------------


async def test_no_request_header_payload_or_odd_host_reaches_a_log_line():
    auth = f"Proxy-Authorization: Basic {CANARY}\r\n".encode()
    async with running() as env:
        r, w = await tunnel(env, extra=auth)
        w.write(CANARY.encode())
        await w.drain()
        await asyncio.wait_for(r.readexactly(len(CANARY)), 3)
        w.close()
        bodies = [
            (await refused(env, head("example.com:443", auth)))[1],
            (await refused(env, f"GET http://{CANARY}.org/ HTTP/1.1\r\n\r\n".encode()))[
                1
            ],
            (await refused(env, head(f"{CANARY}@pypi.org:443", auth)))[1],
            (await refused(env, head(f"[fe80::1%{CANARY}]:443", auth)))[1],
        ]
        await settled(env, 5)
        assert {d.reason for d in env.decisions} == {
            "ok",
            "not_allowed",
            "not_connect",
            "bad_host",
            "ip_literal",
        }
        for d in env.decisions:
            line = px.json_line(d)
            assert CANARY not in line and CANARY not in repr(d)
        for body in bodies:
            assert CANARY.encode() not in body
        # Upstream got the payload only: no head, no Proxy-Authorization.
        assert bytes(env.upstream.received) == CANARY.encode()


def test_the_log_line_is_one_json_object_with_fixed_keys():
    d = Decision("sb-ro", "pypi.org", 443, "allow", "ok", 5, 7, "eof", 12)
    line = px.json_line(d)
    assert "\n" not in line
    assert json.loads(line) == {
        "ns": "sb-ro",
        "host": "pypi.org",
        "port": 443,
        "verdict": "allow",
        "reason": "ok",
        "ended": "eof",
        "up": 5,
        "down": 7,
        "ms": 12,
    }


# --- (10) the hosts file -------------------------------------------------------


def write(tmp_path: Path, text: str | bytes) -> Path:
    p = tmp_path / "sb-ro.hosts"
    if isinstance(text, str):
        p.write_text(text)
    else:
        p.write_bytes(text)
    return p


def test_load_hosts_accepts_comments_blank_lines_and_many_hosts(tmp_path):
    many = [f"h{i}.example.com" for i in range(40)]  # model hosts + 32 repo hosts
    p = write(tmp_path, "# sha256 abc\n\napi.anthropic.com\n" + "\n".join(many) + "\n")
    assert load_hosts(p) == frozenset({"api.anthropic.com", *many})


@pytest.mark.parametrize(
    "bad, needle",
    [
        ("*.x.com", "wildcard"),
        ("1.1.1.1", "not a hostname"),
        ("x.com:443", "not a hostname"),
        ("PyPI.org", "normal form"),
        ("pypi.org.", "normal form"),
        (" pypi.org", "normal form"),
        ("pypi.org", "duplicate"),
    ],
)
def test_load_hosts_refuses_a_bad_line_naming_it(tmp_path, bad, needle):
    p = write(tmp_path, f"# header\npypi.org\n{bad}\n")
    with pytest.raises(ValueError, match=needle) as exc:
        load_hosts(p)
    assert "line 3" in str(exc.value)


@pytest.mark.parametrize(
    "text",
    ["", "# only a comment\n\n", b"pypi.org\n\xff\xfe.org\n", "py\u0131pi.org\n"],
)
def test_load_hosts_refuses_empty_and_non_ascii_files(tmp_path, text):
    with pytest.raises(ValueError):
        load_hosts(write(tmp_path, text))


def test_proxy_refuses_hosts_that_did_not_pass_the_rules():
    for hosts in ({"*.x.com"}, {"PyPI.org"}, {"1.1.1.1"}, {"pypi.org."}):
        with pytest.raises(ValueError):
            ProxyServer(
                "sb-ro",
                frozenset(hosts),
                resolver=FakeResolver(),
                connector=None,
                log=lambda d: None,
            )
    for ns in ("sb-x", "sb-b-UPPER", "../sb-ro", "sb-b-" + "a" * 25, "sb-ro\n"):
        with pytest.raises(ValueError):
            ProxyServer(
                ns, HOSTS, resolver=FakeResolver(), connector=None, log=lambda d: None
            )


# --- (11) the systemd socket ---------------------------------------------------


def listener() -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen()
    return s


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"LISTEN_PID": "1", "LISTEN_FDS": "1"},
        {"LISTEN_PID": "<pid>", "LISTEN_FDS": "2"},
        {"LISTEN_PID": "<pid>", "LISTEN_FDS": "0"},
        {"LISTEN_PID": "<pid>"},
    ],
)
def test_systemd_socket_refuses_another_pid_or_fd_count(environ):
    env = {k: str(os.getpid()) if v == "<pid>" else v for k, v in environ.items()}
    with listener() as s, pytest.raises(ValueError):
        systemd_listen_socket(env, fd=s.fileno())


def test_systemd_socket_refuses_an_fd_that_is_not_a_listening_tcp_socket():
    env = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}
    r, w = os.pipe()
    try:
        with pytest.raises(ValueError):
            systemd_listen_socket(dict(env), fd=r)
    finally:
        os.close(w)
        with suppress(OSError):
            os.close(r)
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    with pytest.raises(ValueError):
        systemd_listen_socket(dict(env), fd=os.dup(udp.fileno()))
    udp.close()
    unbound = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(ValueError, match="loopback"):
        systemd_listen_socket(dict(env), fd=os.dup(unbound.fileno()))
    unbound.close()
    with listener() as s:  # a connected socket, not the listener
        client = socket.create_connection(s.getsockname())
        with pytest.raises(ValueError, match="connected"):
            systemd_listen_socket(dict(env), fd=os.dup(client.fileno()))
        client.close()


async def test_systemd_socket_is_served_and_its_variables_are_dropped():
    s = listener()
    env = {
        "LISTEN_PID": str(os.getpid()),
        "LISTEN_FDS": "1",
        "LISTEN_FDNAMES": "x",
        "OTHER": "kept",
    }
    sock = systemd_listen_socket(env, fd=os.dup(s.fileno()))
    s.close()
    assert env == {"OTHER": "kept"}
    upstream = Upstream()
    await upstream.start()
    decisions: list[Decision] = []
    proxy = ProxyServer(
        "sb-ro",
        HOSTS,
        resolver=FakeResolver(),
        connector=Connector(upstream.port),
        log=decisions.append,
    )
    task = asyncio.create_task(proxy.serve(sock))
    try:
        port = sock.getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(head("api.anthropic.com:443"))
        assert await response_head(r) == 200
        w.close()
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        upstream.server.close()


# --- (13) main refuses bad input with exit 64 --------------------------------------


@pytest.fixture
def hosts_file(tmp_path) -> Path:
    return write(tmp_path, "# sha256 x\napi.anthropic.com\n")


@pytest.mark.parametrize(
    "listen",
    [
        "0.0.0.0:3128",
        "192.168.1.10:3128",
        "[::]:3128",
        "localhost:3128",
        "127.0.0.1",
        "127.0.0.1:x",
    ],
)
def test_main_refuses_a_listen_address_that_is_not_loopback(hosts_file, listen, capsys):
    argv = ["--ns", "sb-ro", "--hosts", str(hosts_file), "--listen", listen]
    assert px.main(argv) == 64
    assert "loopback" in capsys.readouterr().err


def test_main_refuses_a_bad_namespace_hosts_file_or_socket(
    tmp_path, hosts_file, capsys, monkeypatch
):
    listen = ["--listen", "127.0.0.1:0"]
    assert px.main(["--ns", "sb-x", "--hosts", str(hosts_file), *listen]) == 64
    bad = tmp_path / "bad.hosts"
    bad.write_text("pypi.org\n*.npmjs.org\n")
    assert px.main(["--ns", "sb-ro", "--hosts", str(bad), *listen]) == 64
    assert "line 2" in capsys.readouterr().err
    missing = str(tmp_path / "missing.hosts")
    assert px.main(["--ns", "sb-ro", "--hosts", missing, *listen]) == 64
    for name in ("LISTEN_PID", "LISTEN_FDS"):
        monkeypatch.delenv(name, raising=False)
    argv = ["--ns", "sb-ro", "--hosts", str(hosts_file), "--systemd-socket"]
    assert px.main(argv) == 64
    with pytest.raises(SystemExit):
        px.main(
            ["--ns", "sb-ro", "--hosts", str(hosts_file), *listen, "--systemd-socket"]
        )


def test_listen_socket_binds_loopback_only():
    s = px.listen_socket("127.0.0.1:0")
    try:
        assert s.getsockname()[0] == "127.0.0.1"
        socket.create_connection(s.getsockname(), 3).close()  # it listens
    finally:
        s.close()


# --- the real resolver and connector, offline -----------------------------------


async def test_the_system_resolver_returns_address_strings():
    # `localhost` never leaves the machine; the proxy would refuse it anyway.
    ips = await px.SystemResolver().resolve("localhost")
    assert ips and all(is_blocked_address(ip) for ip in ips)


async def test_the_direct_connector_dials_the_address_it_is_given():
    upstream = Upstream()
    await upstream.start()
    try:
        r, w = await px.DirectConnector().open("127.0.0.1", upstream.port)
        w.write(b"ping")
        await w.drain()
        assert await asyncio.wait_for(r.readexactly(4), 3) == b"ping"
        w.close()
    finally:
        upstream.server.close()
