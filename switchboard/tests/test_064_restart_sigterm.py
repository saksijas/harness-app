"""064: a self-restart survives uvicorn's re-raise of SIGTERM.

Incident (2026-11-06): a self-update restart shut the daemon down and it never
came back. uvicorn re-raises the signal it caught after a graceful shutdown,
with the handler set before it ran; with the default handler, our own
restart's SIGTERM killed the process before `exec_if_requested`. A real
uvicorn in a subprocess, as `cli serve` runs it.
"""

import subprocess
import sys
import textwrap

SCRIPT = textwrap.dedent(
    """
    import asyncio, os, signal, socket, sys
    import uvicorn
    from switchboard.core import restart

    class R:
        requested = {requested!r}

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    asyncio.get_running_loop().call_later(
                        0.3, os.kill, os.getpid(), signal.SIGTERM)
                    await send({{"type": "lifespan.startup.complete"}})
                elif msg["type"] == "lifespan.shutdown":
                    await send({{"type": "lifespan.shutdown.complete"}})
                    return

    {install}
    s = socket.socket(); s.bind(("127.0.0.1", 0))
    uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[s])
    print("SURVIVED", flush=True)
    """
)


def run(requested: str | None, install: bool) -> subprocess.CompletedProcess:
    code = SCRIPT.format(
        requested=requested,
        install="restart.install_sigterm(R())" if install else "",
    )
    return subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=30
    )


def test_a_requested_restart_survives_the_reraise() -> None:
    got = run("self_x", install=True)
    assert got.returncode == 0 and "SURVIVED" in got.stdout, got


def test_without_the_handler_the_reraise_kills_it() -> None:
    # documents the uvicorn behaviour the fix is for
    got = run("self_x", install=False)
    assert got.returncode == -15 and "SURVIVED" not in got.stdout, got


def test_a_plain_sigterm_still_exits() -> None:
    got = run(None, install=True)
    assert got.returncode == -15 and "SURVIVED" not in got.stdout, got
