"""M4S Task 7: Switchboard's allowlisting egress proxy (spec §5.3, S8, E3).

One process per network namespace. systemd creates the listening socket
inside the namespace (`switchboard-egress@<ns>.socket`, 127.0.0.1:3128) and
starts this proxy as `sbproxy` in the host namespace with that socket as
fd 3. Agents in the namespace reach nothing else.

Rules, per client connection:
1. one request head, at most MAX_HEAD bytes within `head_timeout`; only
   `CONNECT host:443 HTTP/1.x` (405 otherwise; 400 too large; 408 too slow);
2. `host` normalised (case, one trailing dot); IP literals and anything that
   is not an exact hostname are refused (403);
3. port 443 exactly (403);
4. `host` must be a line of the hosts file: no wildcard, suffix or regex;
5. resolve once (`resolve_timeout`); drop every blocked answer
   (`hosts.is_blocked_address`: private, loopback, tailnet, metadata, ULA,
   mapped forms); none left is 403. The vetted ADDRESS is dialled, never
   the name again, so a rebinding DNS server gets no second answer;
6. dial the first remaining address (`connect_timeout`), answer 200 and
   splice both ways; `idle_timeout` with no byte either way closes it, and
   more than `cap_bytes` in one direction closes it;
7. one JSON log line per connection, never a request byte beyond the parsed
   host and port (and the host only when it is shaped like one);
8. at most `max_tunnels` tunnels at once (503 beyond). (M4S final fix B) A
   connection takes a tunnel slot only once its request is accepted (rules
   1-4); until then it counts as a head, at most `max_heads` of them, each
   for `head_timeout` at most: a new connection over that cap closes the
   oldest head (logged `head_evicted`), so idle clients can neither hold the
   tunnels nor keep a real client out.

No TLS interception, no credentials, no upstream proxy, no added headers:
the request head is never forwarded, only what follows it.
"""

import argparse
import asyncio
import ipaddress
import json
import os
import re
import socket
import sys
from collections.abc import Callable, MutableMapping
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from switchboard.egress.hosts import (
    is_blocked_address,
    is_ip_literal,
    is_valid_host,
    normalise_host,
    validate_hosts,
)

MAX_HEAD = 8192
MAX_HOSTS_FILE = 64 << 10
CHUNK = 64 << 10
SD_LISTEN_FDS_START = 3
# The namespace names deploy/sb-netns-exec accepts (spec §5.3).
# Connectors Task 7: and `sb-mcp`, the connector sessions' (egress/render.py).
NS_RE = re.compile(r"sb-(ro|mcp|b-[a-z0-9][a-z0-9-]{0,23})", re.ASCII)
_CONNECT_RE = re.compile(r"CONNECT (\S+):(\d{1,5}) HTTP/1\.[01]", re.ASCII)
_LOGGABLE_RE = re.compile(r"[a-z0-9.:\[\]-]{1,253}", re.ASCII)
_OK = b"HTTP/1.1 200 Connection established\r\n\r\n"
# reason -> (status, phrase, text). Constant: a refusal never echoes a byte.
_REFUSALS = {
    "not_connect": (405, "Method Not Allowed", "only CONNECT host:443 is accepted"),
    "head_too_large": (400, "Bad Request", "request head too large"),
    "head_timeout": (408, "Request Timeout", "request head too slow"),
    "bad_host": (403, "Forbidden", "not an exact hostname"),
    "ip_literal": (403, "Forbidden", "IP addresses are refused; use a hostname"),
    "port": (403, "Forbidden", "only port 443 is allowed"),
    "not_allowed": (403, "Forbidden", "host not allowed"),
    "private_address": (403, "Forbidden", "resolves to a private address"),
    "resolve_failed": (502, "Bad Gateway", "could not resolve the host"),
    "connect_failed": (502, "Bad Gateway", "could not connect to the host"),
    "busy": (503, "Service Unavailable", "too many tunnels"),
}


class Resolver(Protocol):
    async def resolve(self, host: str) -> list[str]: ...  # IP strings


class Connector(Protocol):
    async def open(
        self, ip: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]: ...


@dataclass(frozen=True)
class Decision:
    ns: str
    host: str  # "" when the request had no hostname-shaped host
    port: int
    verdict: Literal["allow", "deny"]
    # "ok" | "not_connect" | "head_too_large" | "head_timeout" | "client_closed"
    # | "bad_host" | "ip_literal" | "port" | "not_allowed" | "private_address"
    # | "resolve_failed" | "connect_failed" | "busy" | "internal_error"
    # | "head_evicted" (M4S final fix B)
    reason: str
    bytes_up: int = 0
    bytes_down: int = 0
    ended: str = ""  # allowed tunnels: "eof" | "idle" | "cap" | "error"
    ms: int = 0


class SystemResolver:
    """The host's resolver (the proxy runs in the host namespace)."""

    async def resolve(self, host: str) -> list[str]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        out: list[str] = []
        for family, *_, sockaddr in infos:
            if family in (socket.AF_INET, socket.AF_INET6) and sockaddr[0] not in out:
                out.append(sockaddr[0])
        return out


class DirectConnector:
    """Dials an address; AI_NUMERICHOST: a name here is an error, not a lookup."""

    async def open(self, ip: str, port: int):
        return await asyncio.open_connection(ip, port, flags=socket.AI_NUMERICHOST)


class _TooLarge(Exception):
    pass


class _Closed(Exception):
    pass


class _Tunnel:
    def __init__(self, now: float) -> None:
        self.last, self.up, self.down = now, 0, 0


# M4S final fix B
class _Conn:
    """One client connection: a head until its request is accepted, then a
    tunnel (it holds a slot); `evicted` when a newer head closed it."""

    __slots__ = ("evicted", "tunnel", "writer")

    def __init__(self, writer) -> None:
        self.writer, self.tunnel, self.evicted = writer, False, False


# end M4S final fix B


def _dialable(answer: object) -> str | None:
    """The address to dial, or None: blocked, or not an address at all."""
    if not isinstance(answer, str):
        return None
    try:
        return None if is_blocked_address(answer) else str(ipaddress.ip_address(answer))
    except ValueError:
        return None


async def _read_head(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    """(head through the blank line, bytes the client sent after it)."""
    buf = b""
    while (end := buf.find(b"\r\n\r\n")) < 0:
        if len(buf) >= MAX_HEAD:
            raise _TooLarge
        chunk = await reader.read(MAX_HEAD - len(buf))
        if not chunk:
            raise _Closed
        buf += chunk
    return buf[: end + 4], buf[end + 4 :]


class ProxyServer:
    def __init__(
        self,
        ns: str,
        hosts: frozenset[str],
        *,
        resolver: Resolver,
        connector: Connector,
        log: Callable[[Decision], None],
        max_tunnels: int = 256,
        head_timeout: float = 5.0,  # M4S final fix B: short (was 10.0)
        idle_timeout: float = 600.0,
        cap_bytes: int = 2 << 30,
        resolve_timeout: float = 5.0,
        connect_timeout: float = 10.0,
        max_heads: int = 64,  # M4S final fix B
    ) -> None:
        if not NS_RE.fullmatch(ns):
            raise ValueError(
                "egress proxy: the namespace must be sb-ro, sb-mcp or sb-b-<alias>"
            )
        for h in hosts:
            if not (is_valid_host(h) and normalise_host(h) == h):
                raise ValueError("egress proxy: hosts must be exact, normalised names")
        timeouts = (head_timeout, idle_timeout, resolve_timeout, connect_timeout)
        if max_tunnels < 1 or cap_bytes < 1 or min(timeouts) <= 0:
            raise ValueError("egress proxy: limits must be positive")
        if max_heads < 1:  # M4S final fix B
            raise ValueError("egress proxy: limits must be positive")
        self.ns, self.hosts = ns, frozenset(hosts)
        self.resolver, self.connector, self.log = resolver, connector, log
        self.max_tunnels, self.cap_bytes = max_tunnels, cap_bytes
        self.head_timeout, self.idle_timeout = head_timeout, idle_timeout
        self.resolve_timeout, self.connect_timeout = resolve_timeout, connect_timeout
        self.active = 0  # tunnels: accepted requests (resolving, dialling, open)
        # M4S final fix B: connections still sending their head, oldest
        # first (a dict keeps insertion order).
        self.max_heads = max_heads
        self._heads: dict[int, _Conn] = {}

    @property
    def heads(self) -> int:
        """Connections in their head phase (M4S final fix B)."""
        return len(self._heads)

    def _evict_oldest_head(self) -> None:
        """Close the oldest head-phase connection to make room (M4S final
        fix B): its reader sees EOF, its handler logs `head_evicted`."""
        conn = self._heads.pop(next(iter(self._heads)))
        conn.evicted = True
        with suppress(Exception):
            conn.writer.transport.abort()

    # end M4S final fix B

    async def serve(self, sock: socket.socket) -> None:
        """Serve the listening socket until cancelled."""
        server = await asyncio.start_server(self.handle, sock=sock)
        try:
            await asyncio.get_running_loop().create_future()
        finally:
            server.close()
            server.close_clients()

    async def handle(self, reader, writer) -> None:
        loop = asyncio.get_running_loop()
        start = loop.time()
        # M4S final fix B: no tunnel slot until the request is accepted (was:
        # every connection took one on accept, so idle clients held them
        # all); a head over max_heads closes the oldest head instead of
        # being refused.
        while len(self._heads) >= self.max_heads:
            self._evict_oldest_head()
        conn = _Conn(writer)
        self._heads[id(conn)] = conn
        try:
            d = await self._one(reader, writer, conn)
        except Exception:  # a bug costs this connection, never the server
            d = Decision(self.ns, "", 0, "deny", "internal_error")
        finally:
            self._heads.pop(id(conn), None)
            if conn.tunnel:
                self.active -= 1
            writer.close()
        if conn.evicted and d.reason == "client_closed":
            d = replace(d, reason="head_evicted")
        # end M4S final fix B
        with suppress(Exception):
            self.log(replace(d, ms=int((loop.time() - start) * 1000)))

    async def _one(self, reader, writer, conn: _Conn) -> Decision:
        def deny(reason: str, host: str = "", port: int = 0) -> Decision:
            return Decision(self.ns, host, port, "deny", reason)

        try:
            head, rest = await asyncio.wait_for(_read_head(reader), self.head_timeout)
        except TimeoutError:
            return await self._refuse(writer, deny("head_timeout"), reader)
        except _TooLarge:
            return await self._refuse(writer, deny("head_too_large"), reader)
        except (_Closed, OSError):
            return deny("client_closed")
        m = _CONNECT_RE.fullmatch(head.split(b"\r\n", 1)[0].decode("latin-1"))
        if m is None:
            return await self._refuse(writer, deny("not_connect"), reader)
        host, port = normalise_host(m[1]), int(m[2])
        shown = host if _LOGGABLE_RE.fullmatch(host) else ""
        if is_ip_literal(host):
            reason = "ip_literal"
        elif not is_valid_host(host):
            reason = "bad_host"
        elif m[2] != "443":
            reason = "port"
        elif host not in self.hosts:
            reason = "not_allowed"
        else:
            reason = ""
        if reason:
            return await self._refuse(writer, deny(reason, shown, port), reader)
        # M4S final fix B: the accepted request takes a tunnel slot now.
        if self.active >= self.max_tunnels:
            return await self._refuse(writer, deny("busy", host, 443), reader)
        self._heads.pop(id(conn), None)
        self.active += 1
        conn.tunnel = True
        # end M4S final fix B
        try:
            answers = await asyncio.wait_for(
                self.resolver.resolve(host), self.resolve_timeout
            )
        except Exception:  # timeout, NXDOMAIN or a resolver bug: never dial
            answers = None
        if not answers or not isinstance(answers, list):
            return await self._refuse(writer, deny("resolve_failed", host, 443), reader)
        ips = [ip for ip in map(_dialable, answers) if ip]
        if not ips:
            return await self._refuse(
                writer, deny("private_address", host, 443), reader
            )
        try:
            up_r, up_w = await asyncio.wait_for(
                self.connector.open(ips[0], 443), self.connect_timeout
            )
        except Exception:
            return await self._refuse(writer, deny("connect_failed", host, 443), reader)
        try:
            writer.write(_OK)
            up, down, ended = await self._splice(reader, writer, up_r, up_w, rest)
        finally:
            up_w.close()
        return Decision(self.ns, host, 443, "allow", "ok", up, down, ended)

    async def _refuse(self, writer, d: Decision, reader=None) -> Decision:
        status, phrase, text = _REFUSALS[d.reason]
        body = f"switchboard egress: {text}\n".encode()
        writer.write(
            b"HTTP/1.1 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
            b"Connection: close\r\n\r\n%s" % (status, phrase.encode(), len(body), body)
        )
        with suppress(Exception):
            await asyncio.wait_for(writer.drain(), 5.0)
            if reader is not None:  # FIN after the answer, not a reset over it:
                writer.write_eof()  # drop what the client still sends (bounded)
                async with asyncio.timeout(1.0):
                    left = 64 << 10
                    while left > 0 and (data := await reader.read(left)):
                        left -= len(data)
        writer.close()
        return d

    async def _splice(self, c_r, c_w, u_r, u_w, rest: bytes) -> tuple[int, int, str]:
        t = _Tunnel(asyncio.get_running_loop().time())
        if len(rest) > self.cap_bytes:
            return 0, 0, "cap"
        if rest:  # what the client pipelined after the head
            u_w.write(rest)
            t.up = len(rest)
        pumps = [
            asyncio.create_task(self._pump(c_r, u_w, t, "up")),
            asyncio.create_task(self._pump(u_r, c_w, t, "down")),
        ]
        ends: list[str] = []
        try:
            for done in asyncio.as_completed(pumps):
                ends.append(await done)
                if ends[-1] != "eof":  # idle, cap or error ends both ways
                    break
        finally:
            for p in pumps:
                p.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
        ended = next((e for e in ("cap", "idle") if e in ends), ends[0])
        return t.up, t.down, ended

    async def _pump(self, src, dst, t: _Tunnel, way: str) -> str:
        """Copy src to dst until EOF ("eof"), no byte EITHER way for
        idle_timeout or a peer that stops reading ("idle"), more than
        cap_bytes this way ("cap"), or a socket error ("error")."""
        loop = asyncio.get_running_loop()
        try:
            while True:
                wait = t.last + self.idle_timeout - loop.time()
                if wait <= 0:
                    return "idle"
                try:
                    data = await asyncio.wait_for(src.read(CHUNK), wait)
                except TimeoutError:
                    continue  # re-check: the other direction may have moved
                if not data:
                    with suppress(OSError, RuntimeError):
                        if dst.can_write_eof():
                            dst.write_eof()
                    return "eof"
                total = getattr(t, way) + len(data)
                if total > self.cap_bytes:
                    return "cap"
                setattr(t, way, total)
                t.last = loop.time()
                dst.write(data)
                await asyncio.wait_for(dst.drain(), self.idle_timeout)
        except TimeoutError:
            return "idle"
        except Exception:
            return "error"


def json_line(d: Decision) -> str:
    """The journal line: fixed keys, never request bytes."""
    return json.dumps(
        {
            "ns": d.ns,
            "host": d.host,
            "port": d.port,
            "verdict": d.verdict,
            "reason": d.reason,
            "ended": d.ended,
            "up": d.bytes_up,
            "down": d.bytes_down,
            "ms": d.ms,
        },
        separators=(",", ":"),
    )


def log_json(d: Decision) -> None:
    print(json_line(d), file=sys.stderr, flush=True)


def load_hosts(path: Path) -> frozenset[str]:
    """The installed hosts file: one exact, normalised hostname per line;
    `#` comments and blank lines allowed. Anything else refuses the file,
    naming the line. No per-file count limit (a builder namespace holds the
    model hosts plus up to MAX_HOSTS repo hosts)."""
    path = Path(path)
    raw = path.read_bytes()
    if len(raw) > MAX_HOSTS_FILE:
        raise ValueError(f"{path.name}: larger than {MAX_HOSTS_FILE} bytes")
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError(f"{path.name}: not ASCII") from None
    hosts: list[str] = []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        what = f"{path.name} line {n}"
        (host,) = validate_hosts([line], what)
        if host != line:
            raise ValueError(
                f"{what}: not in normal form (lower case, no dot or space)"
            )
        if host in hosts:
            raise ValueError(f"{what}: duplicate host")
        hosts.append(host)
    if not hosts:
        raise ValueError(f"{path.name}: lists no host")
    return frozenset(hosts)


def _check_listener(sock: socket.socket) -> None:
    """TCP, bound to loopback, not connected (start_server calls listen())."""
    if sock.type != socket.SOCK_STREAM or sock.family not in (
        socket.AF_INET,
        socket.AF_INET6,
    ):
        raise ValueError("the socket is not TCP")
    host, port = sock.getsockname()[:2]
    if not port or not ipaddress.ip_address(host.split("%")[0]).is_loopback:
        raise ValueError("the socket is not bound to a loopback address")
    try:
        sock.getpeername()
    except OSError:
        return
    raise ValueError("the socket is connected, not listening")


def systemd_listen_socket(
    environ: MutableMapping[str, str] | None = None, *, fd: int = SD_LISTEN_FDS_START
) -> socket.socket:
    """The one listening socket systemd passed (LISTEN_PID is us, LISTEN_FDS
    is 1, fd 3), checked to be loopback TCP and listening. The LISTEN_*
    variables are removed so nothing this process starts inherits them."""
    env = os.environ if environ is None else environ
    if env.get("LISTEN_PID") != str(os.getpid()):
        raise ValueError("no socket from systemd for this process (LISTEN_PID)")
    if env.get("LISTEN_FDS") != "1":
        raise ValueError("systemd must pass exactly one socket (LISTEN_FDS)")
    for name in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        env.pop(name, None)
    try:
        sock = socket.socket(fileno=fd)
    except OSError:
        raise ValueError("systemd's fd is not a socket") from None
    try:
        _check_listener(sock)
    except (OSError, ValueError):
        sock.close()
        raise
    return sock


def listen_socket(spec: str) -> socket.socket:
    """Bind HOST:PORT for --listen: loopback only, never an open proxy."""
    host, _, port = spec.rpartition(":")
    host = host[1:-1] if host[:1] == "[" and host[-1:] == "]" else host
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is None or not addr.is_loopback or not re.fullmatch(r"\d{1,5}", port):
        raise ValueError("--listen takes a loopback HOST:PORT such as 127.0.0.1:3128")
    family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((str(addr), int(port)))
    sock.listen(128)
    return sock


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--ns", required=True, help="sb-ro, sb-mcp or sb-b-<alias> (log lines)"
    )
    p.add_argument(
        "--hosts", required=True, type=Path, help="/etc/switchboard/egress/<ns>.hosts"
    )
    how = p.add_mutually_exclusive_group(required=True)
    how.add_argument(
        "--systemd-socket", action="store_true", help="serve systemd's socket (fd 3)"
    )
    how.add_argument("--listen", metavar="HOST:PORT", help="bind loopback (tests)")


def run(args: argparse.Namespace) -> int:
    """64 when the namespace, the hosts file or the socket is refused."""

    def refuse(why: str) -> int:
        print(f"switchboard egress proxy: {why}", file=sys.stderr)
        return 64

    if not NS_RE.fullmatch(args.ns):
        return refuse("--ns must be sb-ro, sb-mcp or sb-b-<alias>")
    try:
        hosts = load_hosts(args.hosts)
    except (OSError, ValueError) as e:
        return refuse(f"hosts file refused: {e}")
    try:
        sock = (
            systemd_listen_socket()
            if args.systemd_socket
            else listen_socket(args.listen)
        )
    except (OSError, ValueError) as e:
        return refuse(str(e))
    proxy = ProxyServer(
        args.ns,
        hosts,
        resolver=SystemResolver(),
        connector=DirectConnector(),
        log=log_json,
    )
    print(f"switchboard egress proxy: {args.ns}, {len(hosts)} hosts", file=sys.stderr)
    with suppress(KeyboardInterrupt):
        asyncio.run(proxy.serve(sock))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="switchboard egress proxy",
        description="M4S CONNECT-only allowlisting proxy for one egress namespace",
    )
    add_arguments(p)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
