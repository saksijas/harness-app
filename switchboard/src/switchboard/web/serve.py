"""Serve the app on an owner-only Unix socket, or on host:port."""

import logging
import os
import socket
import stat
from pathlib import Path
from typing import Any

import uvicorn

from switchboard.config import Settings

MAX_SOCKET_PATH = 100  # sun_path is 104 bytes on macOS, 108 on Linux
QUIET_LOGGERS = ("httpx", "httpcore")  # they log request URLs: the bot token


def _check_directory(directory: Path) -> None:
    info = directory.stat()
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        raise PermissionError(
            f"{directory} must be mode 0700 (is {mode:04o}) so only the daemon "
            "user can reach the socket"
        )
    if info.st_uid != os.geteuid():
        raise PermissionError(
            f"{directory} must be owned by the daemon user (uid {os.geteuid()}), "
            f"not uid {info.st_uid}, and be mode 0700"
        )


def _remove_stale(path: Path) -> None:
    """Remove a socket left by a crashed run; refuse anything else."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise FileExistsError(f"{path} exists and is not a socket; not replacing it")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(path))
    except OSError:
        path.unlink()  # nobody listens: stale
        return
    finally:
        probe.close()
    raise RuntimeError(f"another switchboard is already listening on {path}")


def bind_unix_socket(path: Path) -> socket.socket:
    """Bind and listen on a socket only the daemon user can connect to.

    The socket is created mode 0600 (tight umask, then chmod) inside a 0700
    directory owned by the daemon user, and handed to uvicorn: uvicorn's own
    `uds=` option chmods the socket to 0666, so it is not used.
    """
    size = len(os.fsencode(path))
    if size > MAX_SOCKET_PATH:
        raise ValueError(f"socket path too long ({size} > {MAX_SOCKET_PATH}): {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_directory(path.parent)
    _remove_stale(path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        old_umask = os.umask(0o177)
        try:
            sock.bind(str(path))
        finally:
            os.umask(old_umask)
        os.chmod(path, 0o600)
        sock.listen()
    except BaseException:
        sock.close()
        raise
    return sock


def quiet_http_loggers() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


GRACEFUL_SHUTDOWN_SECONDS = 5
# M5 final fix B (security M1): no WebSocket protocol. The app has no
# WebSocket route, and uvicorn's default ("auto") would turn an `Upgrade:
# websocket` request into a `websocket` scope that no HTTP dependency
# (require_login, the same-origin check) runs on. With "none" it stays an
# HTTP request and require_login decides it.
WEBSOCKETS = "none"
# end M5 final fix B


def stop_streams_first(server: Any, app: Any) -> None:
    """End the live event streams as soon as uvicorn starts shutting down.

    uvicorn waits for open responses to finish before it runs the lifespan
    shutdown, and an event stream never finishes on its own: without this a
    restart would hang until GRACEFUL_SHUTDOWN_SECONDS (or systemd's kill).
    Patches the instance (tests replace uvicorn.Server with a fake that has
    no `shutdown`; then this does nothing).
    """
    original = getattr(server, "shutdown", None)
    streams = getattr(getattr(app, "state", None), "streams", None)
    if original is None or streams is None:
        return

    # workspace Task 2: the per-run transcript streams end with them
    runs = getattr(app.state, "transcript_streams", None)

    async def shutdown(sockets: list[socket.socket] | None = None) -> None:
        streams.stop()
        if runs is not None:
            runs.stop()
        await original(sockets=sockets)

    server.shutdown = shutdown


def serve(
    app: Any, settings: Settings, *, sock: socket.socket | None = None
) -> None:
    """Run uvicorn. `bind_socket`, when set, wins over bind_host/bind_port.

    `sock`: the already bound `bind_socket` (cli serve binds it before
    building the app); bound here when not given.
    """
    if settings.bind_socket is not None:
        if sock is None:
            sock = bind_unix_socket(settings.bind_socket)
        config = uvicorn.Config(
            app,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
            ws=WEBSOCKETS,  # M5 final fix B
        )
        quiet_http_loggers()  # Config() just applied uvicorn's logging config
        server = uvicorn.Server(config)
        stop_streams_first(server, app)
        try:
            server.run(sockets=[sock])
        finally:
            sock.close()
    else:
        config = uvicorn.Config(
            app,
            host=settings.bind_host,
            port=settings.bind_port,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
            ws=WEBSOCKETS,  # M5 final fix B
        )
        quiet_http_loggers()
        server = uvicorn.Server(config)
        stop_streams_first(server, app)
        server.run()
