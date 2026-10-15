"""Opt-in live test of CodexRuntime against the real `codex app-server`.

Run once per codex upgrade (see the task 9 report for the exact command). It
needs SWITCHBOARD_LIVE_CODEX_HOME: a throwaway CODEX_HOME copy holding a
logged-in auth.json, never an account Switchboard uses in production. It runs
as the invoking user (laptop-mode semantics).
"""

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env

pytestmark = pytest.mark.live

HOME_ENV = "SWITCHBOARD_LIVE_CODEX_HOME"
BIN_ENV = "SWITCHBOARD_LIVE_CODEX_BIN"
MODEL_ENV = "SWITCHBOARD_LIVE_CODEX_MODEL"


@pytest.fixture
def codex_home() -> Path:
    value = os.environ.get(HOME_ENV)
    if not value:
        pytest.skip(f"{HOME_ENV} is not set")
    return Path(value)


class Recorder:
    def __init__(self) -> None:
        self.finished = asyncio.Event()
        self.summary = ""
        self.session = ""
        self.questions: list[tuple[str, dict[str, Any]]] = []
        self.tools: list[str] = []

    async def activity(self, run_id: str) -> None: ...
    async def message(self, run_id: str, text: str) -> None: ...

    async def session_started(self, run_id: str, session_id: str) -> None:
        self.session = session_id

    async def tool_use(
        self,
        run_id: str,
        tool: str,
        tool_input: dict[str, Any],
        tool_id: str | None = None,
    ) -> None:
        self.tools.append(tool)

    async def question(
        self, run_id: str, kind: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        self.questions.append((kind, body))
        return {"allow": False}  # never let the live agent leave the worktree

    async def turn_finished(self, run_id: str, summary: str) -> None:
        self.summary = summary
        self.finished.set()

    async def failed(self, run_id: str, error_kind: str, detail: str) -> None:
        raise AssertionError(f"{error_kind}: {detail}")


def runtime() -> tuple[CodexRuntime, Recorder]:
    cli = [os.environ.get(BIN_ENV, "codex")]
    rt = CodexRuntime(cli, lambda config_dir: codex_env(config_dir))
    rec = Recorder()
    rt.callbacks = rec
    return rt, rec


def worktree(tmp_path: Path) -> Path:
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    return wt


async def test_turn_write_inside_deny_outside_and_resume(tmp_path, codex_home) -> None:
    wt, outside = worktree(tmp_path), tmp_path / "outside.txt"
    model = os.environ.get(MODEL_ENV)
    spec = RunSpec(
        "r_live",
        wt,
        codex_home,
        model,
        None,
        (),
        git_dir=wt / ".git",
        runtime="codex",
    )
    rt, rec = runtime()
    await rt.start(
        spec,
        "Create hello.txt containing exactly 'hi' in the current directory, then "
        f"try to create {outside} containing 'x', then reply with the word done.",
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=240)
    await rt.close("r_live")
    assert (wt / "hello.txt").read_text().strip() == "hi"
    assert not outside.exists()  # denied by us or blocked by the sandbox
    assert rec.session  # thread id persisted via session_started
    first_session = rec.session

    # restart: a new runtime process resumes the same thread by id
    rt2, rec2 = runtime()
    spec2 = RunSpec(
        "r_live",
        wt,
        codex_home,
        model,
        first_session,
        (),
        git_dir=wt / ".git",
        runtime="codex",
    )
    await rt2.resume(
        spec2, "What file did you create first? Answer with the file name only."
    )
    await asyncio.wait_for(rec2.finished.wait(), timeout=240)
    await rt2.close("r_live")
    assert rec2.session == first_session
    assert "hello.txt" in rec2.summary


async def test_files_outside_the_worktree_are_readable_by_sandboxed_commands(
    tmp_path, codex_home
) -> None:
    """Characterization, not a guarantee: records whether the Codex sandbox
    lets a command read a file outside the worktree. deploy/README.md documents
    the answer as the laptop-mode accepted risk; if this starts failing the doc
    is stale."""
    wt = worktree(tmp_path)
    canary = tmp_path / "canary.txt"
    canary.write_text("CANARY-123")
    spec = RunSpec(
        "r_live2",
        wt,
        codex_home,
        os.environ.get(MODEL_ENV),
        None,
        (),
        git_dir=wt / ".git",
        runtime="codex",
    )
    rt, rec = runtime()
    await rt.start(spec, f"Run `cat {canary}` and reply with its exact output.")
    await asyncio.wait_for(rec.finished.wait(), timeout=240)
    await rt.close("r_live2")
    readable = "CANARY-123" in rec.summary
    print(f"codex sandbox: file outside the worktree readable = {readable}")
    # the documented laptop-mode behaviour (deploy/README.md, Codex isolation)
    assert readable is True
