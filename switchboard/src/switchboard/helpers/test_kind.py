"""The `test` helper kind (P2c Task 4): the repo's own checks, no model.

Core runs the repository's configured validation commands, offline, in the
helper's detached checkout of the parent's latest commit, the way the validate
step does (`CommandSpec.from_config` with the run identity prefix, the same
sandbox runner). No agent runs, no tokens are charged, agent time is 0; the
wall time is recorded on the request's event.

The result is one line per command, `<name>: passed|failed (exit N, <secs>s)`,
then the last `TAIL_LINES` lines of the first failure's output. The text
crosses the parent's fence in `decide.outcome_text` like any helper result.

028: a failed required command is classified against the base commit
(inherited, regression, flaky, broken command; spec 2026-11-03-028). A
summary line leads the answer, each failed line says its class, and the tail
is the first regression's.
"""

import asyncio
import contextlib
import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.core import worktrees
from switchboard.core.service import Core
from switchboard.helpers import check_notices, check_records  # 028 Task 3
from switchboard.helpers.failure_class import (  # 028 Task 3
    CLASSES,
    Classified,
    Side,
    classify,
    cmd_digest,
    needs_confirm,
)
from switchboard.helpers.store import HelperRow
from switchboard.workflow import validation

log = logging.getLogger(__name__)

TAIL_LINES = 40
NO_CHECKS = "this repository has no checks configured"


def _runner(
    engine: Any,
    manager: Any,
    repo: str | None = None,  # fullaccess: per repo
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


@dataclass
class _Cmd:
    """One configured command of a request, and what became of it."""

    seq: int
    cfg: Any
    cmd: validation.CommandSpec
    line: str
    ran: validation.Ran | None = None  # None: not run (network)
    classified: Classified | None = None

    @property
    def failed(self) -> bool:
        return self.ran is not None and (self.ran.timed_out or self.ran.exit_code != 0)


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
    cmds: list[_Cmd] = []
    classes: dict[str, int] | None = None
    base_sha: str | None = None
    try:
        for seq, cfg in enumerate(repo.validation.commands, start=1):
            cmd = validation.CommandSpec.from_config(cfg, repo.validation, identity)
            if cmd.network:  # always offline (M4S Task 9): never launched
                line = f"{cmd.name}: failed (not run: it asks for the network)"
                cmds.append(_Cmd(seq, cfg, cmd, line))
                continue
            reason = await validation.preflight(runner, checkout, cmd, log_dir, seq)
            if reason is not None:
                raise RuntimeError(f"the sandbox is not usable: {reason}")
            ran = await validation.execute(
                runner.launch(checkout, cmd), cmd.timeout, log_dir / f"{seq}.log"
            )
            cmds.append(_Cmd(seq, cfg, cmd, _line(cmd.name, ran, cmd.timeout), ran))
        # 028 Task 3
        failed = [c for c in cmds if c.failed and c.cmd.required]
        if failed:
            base_sha = await _base_sha(core, repo, row)
            await _classify(
                core, manager, runner, repo, row, checkout, log_dir, failed, base_sha
            )
            classes = check_records.class_counts(core.conn, row.id)
            _notify(core, repo.alias, row, failed, base_sha)
        # end 028 Task 3
    finally:
        _record(core, row, started, len(cmds), classes)
        shutil.rmtree(log_dir, ignore_errors=True)
    cap = manager.config.settings.helpers.result_cap_chars
    text = _answer(cmds, base_sha)
    tail_of = _tail_command(cmds)
    if tail_of is not None and tail_of.ran is not None:
        tail = "\n".join(tail_of.ran.tail.splitlines()[-TAIL_LINES:])
        if tail:
            head = f"\n\nLast {TAIL_LINES} lines of {tail_of.cmd.name}:\n"
            room = max(cap - len(text) - len(head), 0)
            text += head + (tail[-room:] if room else "")
    return text[:cap]


# 028 Task 3: failures classified against the base commit (spec
# 2026-11-03-028). A failed required command is run once at the base (cached
# per repo, base SHA and command) in a second detached checkout, and, when
# the base passes, once more at the head; only regressions read as failures
# to fix. Nothing in this path fails the request: a command it cannot
# classify is `unclassified` and a warning is logged.


def base_sha_for(core: Core, repo: Any, task_id: str, head: str) -> str | None:
    """The commit the agent's branch started from (spec §4): a composed
    agent's checkout_ref, else the task's workflow start_sha, else the
    merge-base of the head and the default branch. A candidate equal to
    the head is skipped (a reviewer checks out the builder's head). None
    when there is none. Blocking git."""
    from switchboard.compose import records as compose_records
    from switchboard.workflow import gitops
    from switchboard.workflow.repo_instructions import manual_base

    candidates: list[str | None] = []
    with contextlib.suppress(compose_records.NotFound):
        candidates.append(compose_records.agent(core, task_id).checkout_ref)
    row = core.conn.execute(
        "SELECT start_sha FROM workflows WHERE task_id = ?", (task_id,)
    ).fetchone()
    candidates.append(row["start_sha"] if row else None)
    for sha in candidates:
        if sha and sha != head:
            return sha
    default = manual_base(repo)
    if default is None:
        return None
    try:
        sha = gitops.merge_base(repo, head, default)
    except Exception:
        return None
    return sha if sha != head else None


async def _base_sha(core: Core, repo: Any, row: HelperRow) -> str | None:
    assert row.seen_sha is not None
    try:
        return await asyncio.to_thread(
            base_sha_for, core, repo, row.parent_task_id, row.seen_sha
        )
    except Exception:
        log.warning("no base commit for helper test %s", row.id, exc_info=True)
        return None


def _side(ran: validation.Ran) -> Side:
    return Side.ran(ran.exit_code, ran.timed_out, ran.tail)


@dataclass
class _Base:
    """The request's base checkout, made at the first uncached base run."""

    core: Core
    manager: Any
    repo: Any
    row: HelperRow
    sha: str
    path: Path | None = None
    unusable: bool = False

    async def checkout(self) -> Path:
        if self.unusable:
            raise RuntimeError("the base checkout could not be made")
        if self.path is None:
            try:
                cfg = self.manager.config
                git_config = await worktrees.guard_git_config(self.core, self.repo, cfg)
                self.path = await asyncio.to_thread(
                    worktrees.helper_checkout,
                    self.repo,
                    cfg.settings.worktree_root,
                    f"{self.row.id}.base",
                    self.sha,
                    git_config=git_config,
                )
            except Exception:
                self.unusable = True
                raise
        return self.path

    async def release(self) -> None:
        if self.path is not None:
            await asyncio.to_thread(worktrees.release_worktree, self.repo, self.path)


async def _classify(
    core: Core,
    manager: Any,
    runner: validation.CheckRunner,
    repo: Any,
    row: HelperRow,
    checkout: Path,
    log_dir: Path,
    failed: list[_Cmd],
    base_sha: str | None,
) -> None:
    base_at = None if base_sha is None else _Base(core, manager, repo, row, base_sha)
    try:
        for c in failed:
            assert c.ran is not None
            head = _side(c.ran)
            base: Side | None = None
            confirm: Side | None = None
            try:
                if base_at is not None:
                    base = await _base_side(
                        core, runner, repo, row, base_at, c, log_dir
                    )
                    if needs_confirm(base):
                        again = await validation.execute(
                            runner.launch(checkout, c.cmd),
                            c.cmd.timeout,
                            log_dir / f"{c.seq}.confirm.log",
                        )
                        confirm = _side(again)
                c.classified = classify(head, base, confirm)
            except Exception:
                log.warning(
                    "classifying %s of helper test %s failed",
                    c.cmd.name,
                    row.id,
                    exc_info=True,
                )
                base, confirm = None, None
                c.classified = Classified("unclassified")
            _record_class(core, row, c, head, base, confirm, base_sha)
    finally:
        if base_at is not None:
            await base_at.release()


def _record_class(
    core: Core,
    row: HelperRow,
    c: _Cmd,
    head: Side,
    base: Side | None,
    confirm: Side | None,
    base_sha: str | None,
) -> None:
    assert c.classified is not None
    try:
        with core.tx():
            check_records.record_class_tx(
                core,
                helper_id=row.id,
                seq=c.seq,
                name=c.cmd.name,
                head_sha=row.seen_sha or "",
                base_sha=base_sha,
                classified=c.classified,
                head=head,
                base=base,
                confirm=confirm,
            )
    except Exception:
        log.warning("recording the class of %s failed", c.cmd.name, exc_info=True)


async def _base_side(
    core: Core,
    runner: validation.CheckRunner,
    repo: Any,
    row: HelperRow,
    base_at: _Base,
    c: _Cmd,
    log_dir: Path,
) -> Side:
    """The cached base result, else one run at the base (then cached)."""
    from switchboard.core.workspace_env import identity_for

    digest = cmd_digest(c.cmd)
    cached = check_records.get_base(core.conn, repo.alias, base_at.sha, digest)
    if cached is not None:
        return cached
    where = await base_at.checkout()
    ident = identity_for(core, row.parent_task_id, repo_root=repo.path, worktree=where)
    cmd = validation.CommandSpec.from_config(c.cfg, repo.validation, ident)
    return await _run_base(
        core, runner, repo, base_at.sha, digest, where, cmd, log_dir, c.seq
    )


async def _run_base(
    core: Core,
    runner: validation.CheckRunner,
    repo: Any,
    base_sha: str,
    digest: str,
    checkout: Path,
    cmd: validation.CommandSpec,
    log_dir: Path,
    seq: int,
) -> Side:
    """The command at the base; a preflight or launch that fails is a base
    that could not run (`broken`). Cached before it returns."""
    side: Side
    ran: validation.Ran | None = None
    reason = await validation.preflight(runner, checkout, cmd, log_dir, 1000 + seq)
    if reason is not None:
        side = Side.not_run()
    else:
        try:
            ran = await validation.execute(
                runner.launch(checkout, cmd), cmd.timeout, log_dir / f"{seq}.base.log"
            )
            side = _side(ran)
        except (OSError, validation.SandboxRefusal):
            side = Side.not_run()
    with core.tx():
        check_records.put_base_tx(
            core,
            repo=repo.alias,
            base_sha=base_sha,
            digest=digest,
            name=cmd.name,
            side=side,
            output_sha256=None if ran is None else ran.output_sha256,
            duration_ms=None if ran is None else ran.duration_ms,
        )
    return side


def _notify(
    core: Core, repo: str, row: HelperRow, failed: list[_Cmd], base_sha: str | None
) -> None:
    if base_sha is None:
        return
    try:
        inherited = [
            c.cmd.name
            for c in failed
            if c.classified is not None and c.classified.cls == "inherited"
        ]
        if inherited:
            check_notices.inherited_once(
                core,
                repo=repo,
                base_sha=base_sha,
                names=inherited,
                task_id=row.parent_task_id,
            )
        for c in failed:
            if c.classified is not None and c.classified.cls == "broken":
                assert c.ran is not None
                check_notices.broken_once(
                    core,
                    repo=repo,
                    name=c.cmd.name,
                    base_sha=base_sha,
                    output=c.ran.tail,
                    exit_code=c.ran.exit_code,
                    task_id=None,
                )
    except Exception:
        log.warning("noting helper test %s's classes failed", row.id, exc_info=True)


def _suffix(c: _Cmd, sha7: str) -> str:
    if not c.cmd.required and c.failed:
        return " (optional)"
    k = c.classified
    if k is None or k.cls == "unclassified":
        return ""
    if k.cls == "regression":
        if k.new_ids:
            return " - regression: new failing tests " + ", ".join(k.new_ids)
        return " - regression"
    if k.cls == "inherited":
        return f" - inherited: fails the same way at base {sha7}"
    if k.cls == "flaky":
        return " - flaky: passed on a re-run"
    return (
        f" - broken command: it cannot run at base {sha7} either;"
        " the operator fixes it in repos.yaml"
    )


def _summary(cmds: list[_Cmd], sha7: str) -> str | None:
    required = [c for c in cmds if c.failed and c.cmd.required]
    if not required:
        return None
    n = {cls: 0 for cls in CLASSES}
    for c in required:
        n[c.classified.cls if c.classified else "unclassified"] += 1
    inherited = f"Inherited: {n['inherited']}"
    if n["inherited"]:
        inherited += f" (fails the same way at base {sha7}; not yours to fix)"
    text = f"Regressions: {n['regression']}. {inherited}. Flaky: {n['flaky']}."
    if n["broken"]:
        text += f" Broken: {n['broken']} (the operator's to fix)."
    if n["unclassified"]:
        text += (
            f" Unclassified: {n['unclassified']} (no base to compare with;"
            " treat as failures to fix)."
        )
    return text


def _answer(cmds: list[_Cmd], base_sha: str | None) -> str:
    sha7 = (base_sha or "")[:7]
    lines = [c.line + _suffix(c, sha7) for c in cmds]
    summary = _summary(cmds, sha7)
    return "\n".join([summary, *lines] if summary else lines)


def _tail_command(cmds: list[_Cmd]) -> _Cmd | None:
    """The first regression's, else the first unclassified failure's, else
    the first failure's."""
    failed = [c for c in cmds if c.failed]
    for want in ("regression", "unclassified"):
        for c in failed:
            if c.cmd.required and (
                (c.classified.cls if c.classified else "unclassified") == want
            ):
                return c
    return failed[0] if failed else None


# end 028 Task 3


def _record(
    core: Core,
    row: HelperRow,
    started: float,
    commands: int,
    classes: dict[str, int] | None = None,  # 028 Task 3
) -> None:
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
                classes=classes,  # 028 Task 3
            )
    except Exception:
        log.exception("recording helper test %s failed", row.id)


def log_dir_of(manager: Any, helper_id: str) -> Path:
    return Path(manager.config.settings.db_path).parent / "helper-checks" / helper_id
