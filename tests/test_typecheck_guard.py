"""INFRA-612: a child's hand-run TypeScript check takes the typecheck permit.

The enforcement point is the ``checkout-guard`` PreToolUse:Bash hook
(:mod:`hermes_orchestrator.typecheck_guard`): an unwrapped ``tsc`` is
refused with the exact ``command-permit run --class typecheck`` form, and
that form runs under the EXISTING admission -- a seat heavy slot
(INFRA-598) plus the host-wide typecheck lock. Driven through the real
CLI entry points as OS subprocesses, against tmp state directories only.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_orchestrator.command_permits import CommandPermits
from hermes_orchestrator.typecheck_guard import (
    permitted_form,
    typecheck_refusal,
    unwrapped_typechecks,
)

LEAD_A = "aaaaaaaa-1111-4aaa-8aaa-000000000612"
LEAD_B = "bbbbbbbb-2222-4bbb-8bbb-000000000612"

_CLI = (
    "import sys; from hermes_orchestrator.cli import main; sys.exit(main(sys.argv[1:]))"
)

#: A stand-in for npx/pnpm: records its argv as ``started-$JOB_NAME``,
#: then waits for ``go-$JOB_NAME``, so a test controls how long it holds.
_FAKE_RUNNER = (
    "import os, pathlib, sys, time\n"
    "work = pathlib.Path(os.environ['JOB_WORK'])\n"
    "name = os.environ['JOB_NAME']\n"
    "(work / ('started-' + name)).write_text(' '.join(sys.argv[1:]))\n"
    "deadline = time.monotonic() + 60\n"
    "while not (work / ('go-' + name)).exists():\n"
    "    if time.monotonic() > deadline:\n"
    "        sys.exit(9)\n"
    "    time.sleep(0.02)\n"
)


def _payload(
    command: str, *, session_id: str, agent_id: str, tool_use_id: str
) -> dict[str, object]:
    """A PreToolUse:Bash payload shaped like Claude Code's hook input
    for a sub-agent's tool call."""

    return {
        "session_id": session_id,
        "transcript_path": f"/tmp/transcripts/{session_id}.jsonl",
        "cwd": "/tmp",
        "permission_mode": "bypassPermissions",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "typecheck"},
        "tool_use_id": tool_use_id,
        "agent_id": agent_id,
        "agent_type": "implementer-sonnet",
    }


def _base(configured_repo: tuple[Path, Path]) -> list[str]:
    repo_root, state_dir = configured_repo
    return ["--repo-root", str(repo_root), "--state-dir", str(state_dir)]


def _hook(
    configured_repo: tuple[Path, Path], payload: dict[str, object]
) -> subprocess.CompletedProcess[str]:
    """The real hook entry: the launcher's ``checkout-guard`` subcommand,
    reading the payload on stdin."""

    return subprocess.run(
        [sys.executable, "-c", _CLI, *_base(configured_repo), "checkout-guard"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _permitted_line(stderr: str) -> str:
    lines = [
        line.strip()
        for line in stderr.splitlines()
        if line.strip().startswith("hermes-orchestrator command-permit run")
    ]
    assert len(lines) == 1, stderr
    return lines[0]


class _Child:
    """A child's Bash call running the hook's permitted form for real:
    ``hermes-orchestrator`` becomes this interpreter's CLI entry."""

    def __init__(
        self,
        configured_repo: tuple[Path, Path],
        command: str,
        *,
        work: Path,
        name: str,
        env: dict[str, str],
    ) -> None:
        argv = shlex.split(command)
        assert argv[0] == "hermes-orchestrator", command
        self.work = work
        self.name = name
        self.process = subprocess.Popen(
            [sys.executable, "-c", _CLI, *_base(configured_repo), *argv[1:]],
            env={**env, "JOB_WORK": str(work), "JOB_NAME": name},
        )

    @property
    def started(self) -> bool:
        return (self.work / f"started-{self.name}").exists()

    @property
    def argv_seen(self) -> str:
        return (self.work / f"started-{self.name}").read_text()

    def go(self) -> int:
        (self.work / f"go-{self.name}").touch()
        return self.process.wait(timeout=30)

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)


def _wait_until(predicate, *, seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _stays_false(predicate, *, seconds: float = 1.5) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return False
        time.sleep(0.05)
    return True


@pytest.fixture
def fake_node_env(tmp_path: Path) -> dict[str, str]:
    """PATH with fake ``npx``/``pnpm`` first; no inherited session ids,
    so the permitted form's own ``--session`` is what decides the seat."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("npx", "pnpm"):
        script = bin_dir / name
        script.write_text(f"#!{sys.executable}\n{_FAKE_RUNNER}", encoding="utf-8")
        script.chmod(0o755)
    env = dict(os.environ)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("CLAUDE_SESSION_ID", None)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    return env


def test_child_typechecks_take_the_existing_admission_through_the_hook(
    configured_repo: tuple[Path, Path], tmp_path: Path, fake_node_env: dict[str, str]
) -> None:
    """Seat LEAD_A has two heavy slots. Child 1's ``npx tsc --noEmit`` is
    refused by the hook, and its permitted form takes a seat heavy slot
    AND the host-wide typecheck lock. Child 2's ``pnpm tsc --noEmit``
    takes the seat's second slot and waits on the typecheck lock. With
    both slots held, a third heavy job of that seat waits; a typecheck
    from another seat (LEAD_B) waits on the machine-wide lock."""

    work = tmp_path / "work"
    work.mkdir()
    permits = CommandPermits(configured_repo[1] / "permits")

    first = _hook(
        configured_repo,
        _payload(
            "cd web && npx tsc --noEmit",
            session_id=LEAD_A,
            agent_id="agent-child-0001",
            tool_use_id="toolu_child_0001",
        ),
    )
    assert first.returncode == 2, first.stderr
    assert "typecheck-guard (INFRA-612)" in first.stderr
    form_1 = _permitted_line(first.stderr)
    assert form_1 == (
        "hermes-orchestrator command-permit run --class typecheck "
        f"--session {LEAD_A} -- npx tsc --noEmit"
    )
    # The permitted form itself passes the same hook.
    rerun = _hook(
        configured_repo,
        _payload(
            f"cd web && {form_1}",
            session_id=LEAD_A,
            agent_id="agent-child-0001",
            tool_use_id="toolu_child_0002",
        ),
    )
    assert rerun.returncode == 0, rerun.stderr

    second = _hook(
        configured_repo,
        _payload(
            "pnpm tsc --noEmit",
            session_id=LEAD_A,
            agent_id="agent-child-0002",
            tool_use_id="toolu_child_0003",
        ),
    )
    assert second.returncode == 2, second.stderr
    form_2 = _permitted_line(second.stderr)

    other_seat = _hook(
        configured_repo,
        _payload(
            "npx tsc --noEmit",
            session_id=LEAD_B,
            agent_id="agent-child-0003",
            tool_use_id="toolu_child_0004",
        ),
    )
    assert other_seat.returncode == 2, other_seat.stderr
    form_b = _permitted_line(other_seat.stderr)
    assert f"--session {LEAD_B}" in form_b

    children: list[_Child] = []
    try:
        tsc_1 = _Child(
            configured_repo, form_1, work=work, name="tsc1", env=fake_node_env
        )
        children.append(tsc_1)
        assert _wait_until(lambda: tsc_1.started)
        assert tsc_1.argv_seen == "tsc --noEmit"
        typecheck_holder = permits.holder("typecheck")
        assert typecheck_holder is not None
        assert typecheck_holder.session_id == LEAD_A
        assert len(permits.holders("heavy", session_id=LEAD_A)) == 1

        tsc_2 = _Child(
            configured_repo, form_2, work=work, name="tsc2", env=fake_node_env
        )
        children.append(tsc_2)
        # Child 2 takes the seat's second heavy slot, then queues on the
        # host-wide typecheck lock child 1 holds.
        assert _wait_until(
            lambda: len(permits.holders("heavy", session_id=LEAD_A)) == 2
        )
        assert _stays_false(lambda: tsc_2.started)

        heavy_form = (
            "hermes-orchestrator command-permit run --class heavy "
            f"--session {LEAD_A} -- npx vitest run"
        )
        heavy_3 = _Child(
            configured_repo, heavy_form, work=work, name="heavy3", env=fake_node_env
        )
        children.append(heavy_3)
        tsc_b = _Child(
            configured_repo, form_b, work=work, name="tscB", env=fake_node_env
        )
        children.append(tsc_b)
        assert _wait_until(lambda: permits.waiting("heavy") >= 1)
        assert _stays_false(lambda: heavy_3.started or tsc_b.started)
        assert LEAD_A in permits.waiting_sessions("heavy")
        assert LEAD_B in permits.waiting_sessions("typecheck")

        # Child 1 finishes: its slot and the typecheck lock pass on.
        assert tsc_1.go() == 0
        assert _wait_until(lambda: tsc_2.started and heavy_3.started)
        assert not tsc_b.started  # still one typecheck host-wide
        assert tsc_2.go() == 0
        assert _wait_until(lambda: tsc_b.started)
        assert heavy_3.go() == 0
        assert tsc_b.go() == 0
    finally:
        for child in children:
            child.kill()


def test_a_non_typecheck_bash_command_passes_unchanged(
    configured_repo: tuple[Path, Path],
) -> None:
    result = _hook(
        configured_repo,
        _payload(
            "uv run pytest tests/test_x.py -q && git status",
            session_id=LEAD_A,
            agent_id="agent-child-0009",
            tool_use_id="toolu_child_0009",
        ),
    )
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize(
    "command",
    [
        "tsc",
        "tsc --noEmit",
        "npx tsc --noEmit",
        "npx -p typescript tsc --noEmit",
        "cd web && pnpm tsc --noEmit",
        "yarn tsc",
        "npm run typecheck",
        "npm run typecheck:web",
        "pnpm -r typecheck",
        "pnpm --filter web run type-check",
        "yarn workspace web typecheck",
        "npm exec -- tsc -p .",
        "bun x tsc",
        "./node_modules/.bin/tsc -b",
        "node node_modules/typescript/lib/tsc.js --noEmit",
        "FOO=1 npx tsc",
        "env NODE_OPTIONS=--max-old-space-size=4096 tsc",
        "timeout 600 npx tsc --noEmit",
        "time nice -n 5 npx tsc --noEmit",
        'bash -c "npx tsc --noEmit"',
        "echo $(tsc -p .)",
        "bunx vue-tsc --noEmit",
        "hermes-orchestrator command-permit run --class heavy -- npx tsc",
    ],
)
def test_matcher_catches(command: str) -> None:
    assert unwrapped_typechecks(command), command


@pytest.mark.parametrize(
    "command",
    [
        "hermes-orchestrator command-permit run --class typecheck -- npx tsc",
        "/x/bin/hermes-orchestrator command-permit run --class=typecheck "
        "--session s -- pnpm typecheck",
        "npx tsc --version",
        "pnpm tsc --version",
        "tsc --help",
        "npm test",
        "npm run build",
        "ls node_modules/.bin/tsc",
        'git commit -m "run tsc"',
        'rg "npm run typecheck"',
        "cat tsconfig.json",
        "echo tsc",
        "uv run pytest tests/",
        "npm install typescript",
        "cat <<EOF\ntsc --noEmit\nEOF",
        "echo $(",  # unparseable: fail open
    ],
)
def test_matcher_passes(command: str) -> None:
    assert unwrapped_typechecks(command) == [], command


def test_permitted_form_moves_assignments_to_env_and_drops_unsafe_sessions() -> None:
    assert permitted_form(["FOO=1", "tsc"], "s-1") == (
        "hermes-orchestrator command-permit run --class typecheck --session s-1 "
        "-- env FOO=1 tsc"
    )
    assert permitted_form(["tsc"], "bad session; rm -rf /") == (
        "hermes-orchestrator command-permit run --class typecheck -- tsc"
    )


def test_refusal_ignores_other_events_and_tools() -> None:
    payload = _payload(
        "npx tsc", session_id=LEAD_A, agent_id="a", tool_use_id="toolu_1"
    )
    assert typecheck_refusal(payload) is not None
    assert typecheck_refusal({**payload, "tool_name": "Edit"}) is None
    assert typecheck_refusal({**payload, "hook_event_name": "PostToolUse"}) is None
    assert typecheck_refusal({**payload, "tool_input": {}}) is None
