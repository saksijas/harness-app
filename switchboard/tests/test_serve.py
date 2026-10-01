"""Serving on an owner-only Unix socket.

Failure modes pinned here: a 0666 socket (uvicorn's own `uds=` chmods 0666);
a stale socket after a crash; a non-socket file, a symlink or a loose
directory at the path; an over-long path; a second daemon taking over a live
instance's socket; bind_socket vs host/port precedence; uvicorn's logging
config lowering the httpx loggers (the bot token is in request URLs); the app
not reachable over the socket.
"""

import logging
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from switchboard.app import build
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.serve import bind_unix_socket, serve

H = {"Tailscale-User-Login": "me@example.com"}


@pytest.fixture
def sock_dir():
    # AF_UNIX paths are limited to 104 bytes on macOS; tmp_path is too long.
    path = Path(tempfile.mkdtemp(prefix="sb", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def accepts_connection(path: Path) -> bool:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(path))
        return True
    finally:
        client.close()


def test_socket_is_owner_only(sock_dir) -> None:
    path = sock_dir / "run" / "sb.sock"
    sock = bind_unix_socket(path)
    try:
        assert stat.S_ISSOCK(path.stat().st_mode)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert accepts_connection(path)
    finally:
        sock.close()


def test_stale_socket_is_replaced(sock_dir) -> None:
    path = sock_dir / "sb.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()  # the file stays behind, as after a crash
    os.chmod(path, 0o666)
    sock = bind_unix_socket(path)
    try:
        assert stat.S_ISSOCK(path.lstat().st_mode)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert accepts_connection(path)
    finally:
        sock.close()


def test_live_socket_is_not_taken_over(sock_dir) -> None:
    path = sock_dir / "sb.sock"
    live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    live.bind(str(path))
    live.listen()
    try:
        with pytest.raises(RuntimeError, match="already listening"):
            bind_unix_socket(path)
        assert accepts_connection(path)  # still the first instance's socket
    finally:
        live.close()


def test_refuses_regular_file_symlink_and_loose_directory(sock_dir) -> None:
    path = sock_dir / "sb.sock"
    path.write_text("not a socket")
    with pytest.raises(FileExistsError):
        bind_unix_socket(path)
    assert path.read_text() == "not a socket"
    link = sock_dir / "link.sock"
    link.symlink_to(path)
    with pytest.raises(FileExistsError):
        bind_unix_socket(link)
    assert link.is_symlink() and path.read_text() == "not a socket"
    loose = sock_dir / "loose"
    loose.mkdir()
    loose.chmod(0o755)
    with pytest.raises(PermissionError, match="0700"):
        bind_unix_socket(loose / "sb.sock")
    assert not (loose / "sb.sock").exists()


def test_path_too_long(sock_dir) -> None:
    with pytest.raises(ValueError, match="too long"):
        bind_unix_socket(sock_dir / ("x" * 120))


@pytest.fixture
def fake_server(monkeypatch):
    runs = []

    class FakeServer:
        def __init__(self, cfg):
            self.cfg = cfg

        def run(self, sockets=None):
            runs.append((self.cfg, sockets))

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    return runs


def test_serve_picks_socket_or_tcp(config, sock_dir, fake_server) -> None:
    # bind_socket wins over bind_host/bind_port when both are set.
    config.settings.bind_socket = sock_dir / "sb.sock"
    config.settings.bind_host = "0.0.0.0"
    serve("app", config.settings)
    _, sockets = fake_server[0]
    assert sockets[0].family == socket.AF_UNIX
    assert stat.S_IMODE(os.stat(sock_dir / "sb.sock").st_mode) == 0o600
    sockets[0].close()
    config.settings.bind_socket = None
    config.settings.bind_host = "127.0.0.1"
    serve("app", config.settings)
    cfg, sockets = fake_server[1]
    assert sockets is None and (cfg.host, cfg.port) == ("127.0.0.1", 8700)


def test_serve_keeps_http_loggers_quiet(config, fake_server) -> None:
    # uvicorn configures logging in Config(); Bot API URLs carry the token.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.INFO)
    serve("app", config.settings)
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).level == logging.WARNING


def test_app_answers_over_the_socket(config, sock_dir) -> None:
    config.settings.bind_socket = sock_dir / "sb.sock"
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    sock = bind_unix_socket(config.settings.bind_socket)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        transport = httpx.HTTPTransport(uds=str(config.settings.bind_socket))
        with httpx.Client(transport=transport, base_url="http://sb") as client:
            assert client.get("/api/inbox", headers=H).status_code == 200
            assert client.get("/api/inbox").status_code == 403
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
    manager.core.conn.close()
