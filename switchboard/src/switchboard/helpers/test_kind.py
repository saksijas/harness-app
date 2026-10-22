"""The `test` helper kind (P2c Task 4): the repo's own checks, no model.

Core runs the repository's configured validation commands, offline, in the
helper's detached checkout of the parent's latest commit, the way the validate
step does (`CommandSpec.from_config` with the run identity prefix, the same
sandbox runner). No agent runs, no tokens are charged, agent time is 0; the
wall time is recorded on the request's event.

The result is one line per command, `<name>: passed|failed (exit N, <secs>s)`,
then the last `TAIL_LINES` lines of the first failure's output. The text
crosses the parent's fence in `decide.outcome_text` like any helper result.
"""

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Any

from switchboard.core import worktrees
from switchboard.core.service import Core
from switchboard.helpers.store import HelperRow
from switchboard.workflow import validation

log = logging.getLogger(__name__)

TAIL_LINES = 40
NO_CHECKS = "this repository has no checks configured"


def _runner(
    engine: Any, manager: Any, repo: str | None = None  # fullaccess: per repo
) -> validation.CheckRunner:
    injected = getattr(engine, "check_runner", None)
    if injected is not None:
        return injected
    return validation.runner_for(manager.config, repo=repo)


def _line(name: str, ran: validation.Ran, timeout: int) -> str:
    secs = f"{ran.duration_ms / 1000:.1f}s"
    if ran.timed_out:
        return f"{name}: failed (timed out after {timeout}s, {secs})"
    status = "passed" if ran.exit_code == 0 else "failed"
    return f"{name}: {status} (exit {ran.exit_code}, {secs})"


async def run_test_kind(core: Core, engine: Any, row: HelperRow) -> str:
    """The summary of running the repo's checks against `row.seen_sha`, in a
    detached checkout that is removed afterwards. Raises on an infrastructure
    problem (the caller ends the request `start_failed`)."""
    manager = getattr(engine, "manager", engine)
    repo = manager.config.repo(core.get_task(row.parent_task_id).repo)
    if repo.validation is None or not repo.validation.commands:
        return f"Core ran no checks: {NO_CHECKS}."
    if row.seen_sha is None:
        raise ValueError(f"helper {row.id} has no commit to check out")
    git_config = await worktrees.guard_git_config(core, repo, manager.config)
    checkout = await asyncio.to_thread(
        worktrees.helper_checkout,
        repo,
        manager.config.settings.worktree_root,
        f"{row.id}.test",
        row.seen_sha,
        git_config=git_config,
    )
    try:
        return await _run(core, engine, manager, repo, row, checkout)
    finally:
        await asyncio.to_thread(worktrees.release_worktree, repo, checkout)


async def _run(
    core: Core, engine: Any, manager: Any, repo: Any, row: HelperRow, checkout: Path
) -> str:
    from switchboard.core.workspace_env import identity_for

    runner = _runner(engine, manager, repo.alias)  # fullaccess
    log_dir = log_dir_of(manager, row.id)
    identity = identity_for(
        core, row.parent_task_id, repo_root=repo.path, worktree=checkout
    )
    started = time.monotonic()
    lines: list[str] = []
    first_failure: tuple[str, str] | None = None
    try:
        for seq, cfg in enumerate(repo.validation.commands, start=1):
            cmd = validation.CommandSpec.from_config(cfg, repo.validation, identity)
            if cmd.network:  # always offline (M4S Task 9): never launched
                lines.append(f"{cmd.name}: failed (not run: it asks for the network)")
                continue
            reason = await validation.preflight(runner, checkout, cmd, log_dir, seq)
            if reason is not None:
                raise RuntimeError(f"the sandbox is not usable: {reason}")
            ran = await validation.execute(
                runner.launch(checkout, cmd), cmd.timeout, log_dir / f"{seq}.log"
            )
            lines.append(_line(cmd.name, ran, cmd.timeout))
            if (ran.timed_out or ran.exit_code != 0) and first_failure is None:
                tail = "\n".join(ran.tail.splitlines()[-TAIL_LINES:])
                first_failure = (cmd.name, tail)
    finally:
        _record(core, row, started, len(lines))
        shutil.rmtree(log_dir, ignore_errors=True)
    cap = manager.config.settings.helpers.result_cap_chars
    text = "\n".join(lines)
    if first_failure is not None and first_failure[1]:
        name, tail = first_failure
        head = f"\n\nLast {TAIL_LINES} lines of {name}:\n"
        room = max(cap - len(text) - len(head), 0)
        text += head + (tail[-room:] if room else "")
    return text[:cap]


def _record(core: Core, row: HelperRow, started: float, commands: int) -> None:
    """The wall time, on success, failure or cancel; never raises."""
    try:
        with core.tx():
            core._event(
                "helper",
                row.id,
                "helper.test_finished",
                tokens=0,
                agent_seconds=0,
                wall_ms=round((time.monotonic() - started) * 1000),
                commands=commands,
            )
    except Exception:
        log.exception("recording helper test %s failed", row.id)


def log_dir_of(manager: Any, helper_id: str) -> Path:
    return Path(manager.config.settings.db_path).parent / "helper-checks" / helper_id
