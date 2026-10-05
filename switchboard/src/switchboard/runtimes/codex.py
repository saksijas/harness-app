"""Codex worker runtime: `codex app-server` over stdio JSON-RPC, one child per run.

Switchboard owns the process and the thread; it never attaches to desktop-owned
chats. The Codex sandbox (workspace-write, no network) and on-request approvals
are set on every thread and turn; approvals become the same permission
questions the Claude runtime raises.

Unlike Claude, a Codex command approval is a sandbox escape: the command would
run outside the workspace-write sandbox, with network and writes beyond the
worktree. Command approvals are therefore never auto-accepted (the repo's
`auto_allow_commands` does not apply to Codex); only file changes contained in
the worktree are.

A read-only role (M3b: plan/review) runs in the `read-only` sandbox: no command
can write. Its only writes are `.switchboard/` artifacts through file-change
approvals, accepted only when every path resolves inside `.switchboard/` and
declined (never asked) otherwise. Command approvals stay the operator's call.

Repo MCP servers (M3b): unless the repo allows them, every server in the
project layer of Codex's own configuration is turned off on the thread. The
names come from `config/read` before the thread starts (Codex parses the
repo's .codex/config.toml itself, whatever Switchboard's detection made of
it), and each override repeats the server's transport key, because Codex
rejects an override for a server it cannot resolve to a transport, and a
`workspace-write` thread trusts the project, and loads its servers, only
while it starts (codex-cli 0.159.3). If that view cannot be read, or has a
layer type or shape this code does not know, the run is refused (fails
closed). The run is told which servers were turned off, and skills may not
install MCP servers of their own (`skill_mcp_dependency_install`).

Routine questions (M4 Task 13b, plan review I7): only when the run's spec
carries `routine_tool` (a delivery step run while
`delivery.codex_routine_tool` is on; off by default) does the connection opt
into `experimentalApi` and `thread/start` register the one dynamic tool
`ask_orchestrator`; `item/tool/call` for exactly that tool (no namespace) is
a routine question, everything else stays METHOD_NOT_FOUND. A refusal of
either falls back to no tool (fail closed): the run goes on, with a run note
and a line to the agent. `thread/resume` takes no `dynamicTools`
(codex-cli 0.159.3): a resumed thread has the tool only if its start
registered it.
"""

import asyncio
import contextlib
import json
import logging
import shlex
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

from switchboard.config import Config
from switchboard.core import worktrees
from switchboard.core.runs import RunClosed
from switchboard.runtimes import worker_tools  # M4 Task 13b
from switchboard.runtimes.base import RunSpec, RuntimeCallbacks
from switchboard.runtimes.codex_rpc import (
    METHOD_NOT_FOUND,
    CodexConnection,
    CodexRpcError,
    CodexUnavailable,
)
from switchboard.runtimes.codex_signals import SessionSignals  # M4R Task 3
from switchboard.runtimes.env import codex_env
from switchboard.runtimes.policy import is_auto_allowed, is_path_in_artifacts

# M4S Task 5
from switchboard.runtimes.tool_profiles import (
    CODEX_SETTINGS,
    CODEX_WEB_SEARCH_KEY,
    CODEX_WEB_SEARCH_OFF,
)

# end M4S Task 5

log = logging.getLogger(__name__)

APP_SERVER_ARGS = ("app-server", "--listen", "stdio://")
RATE_LIMIT_INFOS = {"usageLimitExceeded", "rateLimitExceeded"}
SHELL_NAMES = ("bash", "sh", "zsh")
# UNUSED since the M3a final review (C1): command approvals are never
# auto-accepted, so nothing unwraps shells for the auto-allow check any more.
# Kept (never delete) with its tests. Only these spellings were unwrapped: a
# relative or arbitrary path could be an agent-written script.
SHELLS = {
    *SHELL_NAMES,
    *(f"/bin/{n}" for n in SHELL_NAMES),
    *(f"/usr/bin/{n}" for n in SHELL_NAMES),
}
APPROVAL = "on-request"
ESCAPE = "OUTSIDE the Codex sandbox (network on, writes beyond the worktree)"
# A read-only role's sandbox writes nothing, so an approved escape is the one
# way its command could change product source: the title says so (M3b M3).
ESCAPE_READ_ONLY = "OUTSIDE the Codex sandbox (network on, can write product source)"
CONFIG_READ_TIMEOUT = 30.0
TRUST_PROBE_TIMEOUT = 10.0
# The config layers of codex-cli 0.159.3 that are not the repo's (schema
# ConfigLayerSource; `project` is the repo's). Any other type may be repo
# config under a new name: project_mcp_overrides raises on it.
OPERATOR_LAYERS = frozenset(
    {
        "packagedDefaults",
        "mdm",
        "system",
        "enterpriseManaged",
        "user",
        "sessionFlags",
        "legacyManagedConfigTomlFromFile",
        "legacyManagedConfigTomlFromMdm",
    }
)
# Thread `config` while repo MCP servers are off: a skill may not install the
# MCP servers it depends on (stable, on by default in codex-cli 0.159.3).
NO_SKILL_MCP_INSTALL = {"skill_mcp_dependency_install": False}
MAX_NOTE_NAMES = 20  # server names listed in the run note
MAX_NOTE_NAME = 40  # characters of each
# M4 Task 13b: the routine tool (worker_tools.codex_dynamic_tool).
EXPERIMENTAL = {"experimentalApi": True}
ROUTINE_EVENT = "run.runtime.routine_tool"  # {registered, thread}, new threads
ROUTINE_OFF_NOTE = (
    "[switchboard] routine questions are off for this run: the Codex app-server "
    "refused {what}; the worker's questions go to the operator"
)
ROUTINE_OFF_AGENT = (
    "[switchboard] The ask_orchestrator tool is not available in this run: ignore "
    "any instruction to use it, and use AskUserQuestion for anything you need to "
    "ask.\n\n"
)
# end M4 Task 13b


class CodexSetupRefused(Exception):
    """The run would start with repo MCP servers Switchboard cannot turn off
    (M4S Task 5: or with web search that cannot be shown to be off)."""


# M4S Task 5: Codex web search off (spec §4; audit 4d, 5c). Every thread's
# `config` sets CODEX_SETTINGS. `config/read` never shows a thread's own
# overrides (verified on codex-cli 0.159.3: its view stays the on-disk
# layers after thread/start), so the check below cannot confirm the override
# took; it refuses any layer, or the effective view (a profile), that turns
# web search on, since that layer might beat the thread's override, and a
# view it cannot read. A Codex that ignores the key is caught by the
# `webSearch` backstop in `_on_notification`: the run fails.
WEB_SEARCH_RAN = "Codex ran a web search although it is disabled (M4S)"


def web_search_problem(result: Any) -> str | None:
    """Why `config/read`'s answer may turn Codex web search on (None: no
    layer and not the effective view sets it, or each sets it off). Names
    only the layer type, never a path or a raw value beyond 40 characters."""
    if not isinstance(result, dict):
        return "config/read returned no object"
    layers = result.get("layers")
    if not isinstance(result.get("config"), dict) or not isinstance(layers, list):
        return "config/read returned no effective config or no layers"
    sources: list[tuple[str, Any]] = [("the effective config", result["config"])]
    for layer in layers:
        if not isinstance(layer, dict):
            return "config/read returned a malformed layer"
        name = layer.get("name")
        kind = name.get("type") if isinstance(name, dict) else None
        label = "layer " + json.dumps(str(kind)[:40])
        sources.append((label, {} if layer.get("config") is None else layer["config"]))
    for where, cfg in sources:
        if not isinstance(cfg, dict):
            return f"{where} is malformed"
        if cfg.get(CODEX_WEB_SEARCH_KEY, CODEX_WEB_SEARCH_OFF) not in (
            None,
            CODEX_WEB_SEARCH_OFF,
        ):
            shown = json.dumps(cfg[CODEX_WEB_SEARCH_KEY])[:40]
            return f"{where} sets {CODEX_WEB_SEARCH_KEY} = {shown}"
        tools = cfg.get("tools")
        if tools is not None and not isinstance(tools, dict):
            return f"{where} has a malformed tools table"
        if isinstance(tools, dict) and tools.get("web_search") is True:
            return f"{where} sets tools.web_search = true"
    return None


# end M4S Task 5


def project_mcp_overrides(result: Any) -> dict[str, dict[str, Any]]:
    """`config/read` result -> a thread override turning off each project MCP
    server. Raises ValueError on any shape it does not understand."""
    layers = result.get("layers") if isinstance(result, dict) else None
    if not isinstance(layers, list):
        raise ValueError("config/read returned no layers")
    overrides: dict[str, dict[str, Any]] = {}
    for layer in layers:
        if not isinstance(layer, dict) or not isinstance(layer.get("name"), dict):
            raise ValueError("config/read returned a malformed layer")
        kind = layer["name"].get("type")
        if isinstance(kind, str) and kind in OPERATOR_LAYERS:
            continue  # the operator's (or Switchboard's own session flags)
        if kind != "project":
            raise ValueError(f"config/read returned an unknown layer {kind!r}"[:200])
        config = layer.get("config")
        if not isinstance(config, dict):
            raise ValueError("config/read returned a project layer without config")
        servers = config.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("config/read returned malformed mcp_servers")
        for name, definition in servers.items():
            off: dict[str, Any] = {}
            if isinstance(definition, dict):
                # Without a valid transport Codex rejects the whole thread:
                # that also fails closed.
                for key in ("command", "url"):
                    if isinstance(definition.get(key), str):
                        off[key] = definition[key]
            overrides[str(name)] = {**off, "enabled": False}
    return overrides


def pin_env_policy(result: Any, git_env: Mapping[str, str]) -> dict[str, Any]:
    """The thread's `shell_environment_policy` keeping the git pin in every
    command's env (M3b Task 6 review, ruling 1).

    Codex builds a command's env from that policy, not from its own: with
    `ignore_default_excludes = false` (operator or repo config) it drops
    every *KEY* name, so GIT_CONFIG_KEY_n go while GIT_CONFIG_COUNT stays and
    every git command fails; `exclude`/`include_only` can drop the whole pin
    (codex-cli 0.159.3). `set` is applied after the excludes and, sent as a
    table, merges into the operator's own; `include_only` is applied last
    and an array replaces the configured one, so it is only sent when one is
    in effect (`result`: config/read, None when unread), extended by the pin's
    names. Nothing else is widened."""
    policy: dict[str, Any] = {"set": dict(git_env)}
    config = result.get("config") if isinstance(result, dict) else None
    current = (
        config.get("shell_environment_policy") if isinstance(config, dict) else None
    )
    include = current.get("include_only") if isinstance(current, dict) else None
    if isinstance(include, list) and include:
        policy["include_only"] = [
            *include,
            *(name for name in sorted(git_env) if name not in include),
        ]
    return policy


@dataclass
class _Session:
    spec: RunSpec
    conn: Any = None  # CodexConnection, set right after construction
    thread_id: str = ""
    turn_id: str | None = None
    turn_active: bool = False
    queued: list[str] = field(default_factory=list)
    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_text: str = ""
    error: dict[str, Any] | None = None
    interrupt_pending: bool = False
    # M4 Task 13b: `ask_orchestrator` is served on this session; the line
    # telling the agent it is not (sent once, before the first turn's text).
    routine: bool = False
    routine_notice: str = ""
    # end M4 Task 13b
    # M4R Task 3: tool open/close and token usage (runtimes/codex_signals)
    signals: SessionSignals = field(default_factory=SessionSignals)
    # end M4R Task 3


def error_kind(error: dict[str, Any] | None) -> str:
    info = (error or {}).get("codexErrorInfo")
    names = {info} if isinstance(info, str) else set()
    status = None
    if isinstance(info, dict):
        for value in info.values():
            if isinstance(value, dict):
                status = value.get("httpStatusCode")
    if names & RATE_LIMIT_INFOS or status == 429:
        return "rate_limit"
    if "unauthorized" in names or status in (401, 403):
        return "auth"
    return "crash"


def unwrap_shell(command: str) -> str:  # UNUSED (see SHELL_NAMES)
    """`bash -lc "x"` -> `x`: exactly that shape, bare or system-path shell only."""
    try:
        words = shlex.split(command)
    except ValueError:
        return command
    if len(words) == 3 and words[0] in SHELLS and words[1] in ("-c", "-lc"):
        return words[2]
    return command


class CodexRuntime:
    def __init__(
        self, cli: Sequence[str], env_for: Callable[[Path], Mapping[str, str]]
    ) -> None:
        self.command = [*cli, *APP_SERVER_ARGS]
        self.env_for = env_for
        self.callbacks: RuntimeCallbacks | None = None
        self._sessions: dict[str, _Session] = {}

    @classmethod
    def for_config(
        cls, config: Config, environ: Mapping[str, str] | None = None
    ) -> "CodexRuntime":
        """The Codex runtime as the daemon builds it (app.build, doctor)."""
        return cls(
            config.codex_cli_prefix(),
            lambda config_dir: codex_env(config_dir, environ),
        )

    def has_session(self, run_id: str) -> bool:
        session = self._sessions.get(run_id)
        return session is not None and session.conn.alive

    # M4R Task 3 (replaces Task 1's stub): the app-server's process group id,
    # which is its pid (it starts its own session); Codex's commands are it
    # or its descendants. None for an unknown run and once the session is
    # closed or its app-server gone (the heartbeat then judges open tools by
    # tool_overrun only).
    def session_pid(self, run_id: str) -> int | None:
        session = self._sessions.get(run_id)
        pgid = getattr(session.conn, "pgid", None) if session is not None else None
        return pgid if isinstance(pgid, int) and pgid > 0 else None

    # end M4R Task 3

    # --- WorkerRuntime ---------------------------------------------------

    async def start(self, spec: RunSpec, prompt: str) -> None:
        session = await self._open(spec, resume=None)
        await self._begin_turn(session, self._first_text(session, prompt))

    async def resume(self, spec: RunSpec, prompt: str) -> None:
        session = await self._open(spec, resume=spec.session_id)
        await self._begin_turn(session, self._first_text(session, prompt))

    @staticmethod
    def _first_text(session: _Session, prompt: str) -> str:
        """M4 Task 13b: the prompt, after the line saying the routine tool
        was refused (once): the composed prompt may have offered it."""
        notice, session.routine_notice = session.routine_notice, ""
        return notice + prompt

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None:
        session = self._sessions[run_id]
        if not session.turn_active:
            await self._begin_turn(session, text)
        elif mode == "interrupt":
            session.queued.insert(0, text)  # queued exactly once, whatever follows
            await self._interrupt(session)
        else:
            session.queued.append(text)

    async def interrupt(self, run_id: str) -> None:
        # Same as ClaudeRuntime.interrupt(): ends the current turn only. Text
        # already queued is not discarded; it runs as the next turn.
        await self._interrupt(self._sessions[run_id])

    async def close(self, run_id: str) -> None:
        session = self._sessions.pop(run_id, None)
        if session is not None:
            await session.conn.close()

    # --- session ---------------------------------------------------------

    @staticmethod
    def _thread_params(spec: RunSpec) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": str(spec.cwd),
            "approvalPolicy": APPROVAL,
            "sandbox": "workspace-write" if spec.capability == "build" else "read-only",
        }
        if spec.model:
            params["model"] = spec.model
        if spec.instructions:
            params["developerInstructions"] = spec.instructions
        return params

    @classmethod
    def _new_thread_params(cls, spec: RunSpec) -> dict[str, Any]:
        # serviceName is in ThreadStartParams only, not ThreadResumeParams
        return {**cls._thread_params(spec), "serviceName": "switchboard"}

    async def _thread_config(
        self, conn: Any, spec: RunSpec, git_env: Mapping[str, str]
    ) -> tuple[dict[str, Any], list[str]]:
        """The thread/start and thread/resume `config` ({} = none) and the
        names of the MCP servers it turns off. Unless the repo allows MCP
        servers, its servers are turned off and skills may not install their
        own; the git pin is kept in every command's env. Codex's own view
        (`config/read`) is read once, when either needs it. Structured, never
        dotted `-c` keys: server names are raw repo data (`a.b` is one name)."""
        result: Any = None
        error: Exception | None = None
        # M4S Task 5: read for every run (was: only for MCP or the git pin);
        # web search is checked whatever the repo allows.
        try:
            result = await conn.request(
                "config/read",
                {"cwd": str(spec.cwd), "includeLayers": True},
                CONFIG_READ_TIMEOUT,
            )
        except (CodexRpcError, TimeoutError) as exc:
            error = exc
        # end M4S Task 5
        config: dict[str, Any] = {}
        servers: dict[str, dict[str, Any]] = {}
        if not spec.allow_mcp:
            if servers := self._mcp_config(result, error):
                config["mcp_servers"] = servers
            config["features"] = dict(NO_SKILL_MCP_INSTALL)
        # M4S Task 5
        self._verify_web_search(result, error)
        config.update(CODEX_SETTINGS)
        # end M4S Task 5
        if git_env:
            config["shell_environment_policy"] = pin_env_policy(result, git_env)
        return ({"config": config} if config else {}), list(servers)

    @staticmethod
    def _mcp_config(result: Any, error: Exception | None) -> dict[str, dict[str, Any]]:
        """The `mcp_servers` overrides turning off the repo's MCP servers
        ({} = none), from `result` (config/read) or its `error`. Raises
        CodexSetupRefused when Codex's view cannot be read or understood,
        whether or not the worktree has a .codex/ (M3b Task 6 review, ruling
        6: Codex also reads config the worktree check never sees)."""
        try:
            if error is not None:
                raise error
            return project_mcp_overrides(result)
        except (CodexRpcError, ValueError, TimeoutError) as exc:
            raise CodexSetupRefused(
                "[switchboard] refused to start Codex: its configuration could "
                f"not be read ({str(exc)[:200] or type(exc).__name__}), so this "
                "repository's MCP servers cannot be turned off. Fix the error, "
                "or set allow_mcp: true for the repo in repos.yaml."
            ) from exc

    # M4S Task 5
    @staticmethod
    def _verify_web_search(result: Any, error: Exception | None) -> None:
        """Refuse the run (before any thread or turn) unless Codex's own view
        of its configuration leaves web search to the thread's override."""
        if error is not None:
            problem = (
                "its configuration could not be read "
                f"({str(error)[:200] or type(error).__name__})"
            )
        else:
            problem = web_search_problem(result)
        if problem is None:
            return
        raise CodexSetupRefused(
            "[switchboard] refused to start Codex: Codex web search is not "
            f"disabled ({problem}). Set {CODEX_WEB_SEARCH_KEY} = "
            f'"{CODEX_WEB_SEARCH_OFF}" there or remove the key (and any '
            "tools.web_search = true), then start the run again."
        )

    # end M4S Task 5

    @staticmethod
    def _mcp_note(names: Sequence[str]) -> str:
        """The run note naming the servers turned off: each name JSON-quoted
        (raw repo data: no newline or control character reaches the run) and
        cut, at most MAX_NOTE_NAMES of them."""
        shown = ", ".join(
            json.dumps(n if len(n) <= MAX_NOTE_NAME else n[:MAX_NOTE_NAME] + "...")
            for n in names[:MAX_NOTE_NAMES]
        )
        more = len(names) - MAX_NOTE_NAMES
        return (
            "[switchboard] turned off this repository's Codex MCP servers "
            f"(allow_mcp is false): {shown}" + (f" and {more} more" if more > 0 else "")
        )

    async def _probe_project_trust(self, session: _Session) -> None:
        """Say so when Codex skipped the repo's AGENTS.md / .codex/config.toml.
        Best effort: never fails a run."""
        assert self.callbacks
        try:
            result = await session.conn.request(
                "config/read",
                {"cwd": str(session.spec.cwd), "includeLayers": True},
                TRUST_PROBE_TIMEOUT,
            )
            for layer in result.get("layers") or []:
                name = layer.get("name") or {}
                if name.get("type") == "project" and layer.get("disabledReason"):
                    await self.callbacks.message(
                        session.spec.run_id,
                        "[switchboard] Codex did not load this repository's "
                        "AGENTS.md / .codex/config.toml: "
                        f"{str(layer['disabledReason'])[:300]}",
                    )
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug(
                "config/read probe failed for %s", session.spec.run_id, exc_info=True
            )

    @staticmethod
    def _turn_params(spec: RunSpec, thread_id: str, text: str) -> dict[str, Any]:
        roots = [str(spec.cwd)] + ([str(spec.git_dir)] if spec.git_dir else [])
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
            "cwd": str(spec.cwd),
            "approvalPolicy": APPROVAL,
            "sandboxPolicy": {
                "type": "workspaceWrite",
                "writableRoots": roots,
                "networkAccess": False,
                # /tmp and $TMPDIR default to writable: on the server they are
                # shared across runs and users. The run's TMPDIR is its own
                # <worktree>/.switchboard/tmp instead (inside the worktree).
                "excludeSlashTmp": True,
                "excludeTmpdirEnvVar": True,
            },
        }
        if spec.capability != "build":
            # Read-only role (M3b): the kernel sandbox writes nothing at all;
            # .switchboard/ artifacts arrive as file-change approvals instead.
            # readOnly has no writable roots (schema 0.159.3): the run's private
            # TMPDIR is still set but not writable; tools that need a temp dir
            # fail in the sandbox and their escalation goes to the operator.
            params["sandboxPolicy"] = {"type": "readOnly", "networkAccess": False}
        if spec.model:
            params["model"] = spec.model
        if spec.effort:
            params["effort"] = spec.effort
        return params

    @staticmethod
    def _readonly_git_env(spec: RunSpec) -> dict[str, str]:
        """The read-only pin; WorktreeError when it cannot hold in a real
        repository ({} when `git_dir` is not one: tests and fakes)."""
        git_dir = spec.git_dir
        if git_dir is None or not (git_dir / "config").is_file():
            return {}
        env, pinned = worktrees.readonly_git_env(git_dir, spec.cwd)
        if not pinned:
            problem = worktrees.pin_problem(git_dir.absolute(), spec.cwd.absolute())
            raise worktrees.WorktreeError(
                f"[switchboard] refused to start a read-only Codex run: {problem}, "
                "so git cannot be pinned to the repository's real .git. Fix it "
                "(for a planted commondir: remove it, or write `../..` into the "
                "task's), review the task, then start the run again."
            )
        return env

    async def _open(self, spec: RunSpec, resume: str | None) -> _Session:
        assert self.callbacks
        if (existing := self._sessions.get(spec.run_id)) is not None:
            return existing
        # The app-server runs git itself, outside the sandbox, and its
        # commands inherit its env: the same git pin as a Claude run of this
        # capability (M3b re-review A4). Codex has no per-command git gate to
        # fall back on, so a read-only run whose pin cannot hold is refused
        # like a build run (build_git_env raises). The commands get the pin
        # through the thread's shell_environment_policy too (pin_env_policy),
        # whatever the operator's or the repo's policy would drop.
        if spec.capability == "build":
            git_env = await asyncio.to_thread(
                worktrees.build_git_env, spec.git_dir, spec.cwd
            )
        else:
            git_env = await asyncio.to_thread(self._readonly_git_env, spec)
        tmp = worktrees.private_tmp(spec.cwd, spec.git_dir)
        # TMPDIR only: TMP and TEMP are not in the env allowlist.
        env = {**self.env_for(spec.config_dir), "TMPDIR": str(tmp), **git_env}
        session = _Session(spec)
        # M4 Task 13b: the routine tool only when the spec says so (plan
        # review I7); a refusal of the experimental opt-in or of the tool
        # falls back to none, never fails the run.
        routine, refused = spec.routine_tool, None
        session.conn = self._connection(
            spec, env, session, EXPERIMENTAL if routine else None
        )
        # end M4 Task 13b
        try:
            # M4 Task 13b
            try:
                await session.conn.start()
            except CodexRpcError:
                if not routine:
                    raise
                # start() closed the refused connection: a plain one instead
                routine, refused = False, "the experimental API"
                session.conn = self._connection(spec, env, session, None)
                await session.conn.start()
            # end M4 Task 13b
            config, turned_off = await self._thread_config(session.conn, spec, git_env)
            if resume:
                # ThreadResumeParams has no dynamicTools (codex-cli 0.159.3)
                params = {**self._thread_params(spec), **config, "threadId": resume}
                result = await session.conn.request("thread/resume", params)
            else:
                params = {**self._new_thread_params(spec), **config}
                # M4 Task 13b
                if routine:
                    tools = [worker_tools.codex_dynamic_tool()]
                    try:
                        result = await session.conn.request(
                            "thread/start", {**params, "dynamicTools": tools}
                        )
                    except CodexRpcError:
                        routine, refused = False, "the dynamic tool"
                        result = await session.conn.request("thread/start", params)
                else:
                    result = await session.conn.request("thread/start", params)
                # end M4 Task 13b
            session.thread_id = result["thread"]["id"]
        except BaseException:
            await session.conn.close()
            raise
        session.routine = routine  # M4 Task 13b
        self._sessions[spec.run_id] = session
        await self.callbacks.session_started(spec.run_id, session.thread_id)
        if turned_off:  # only now: the thread accepted the overrides
            await self.callbacks.message(spec.run_id, self._mcp_note(turned_off))
        # M4 Task 13b: what the thread got, for the run's timeline and for
        # the next prompt of a step that resumes this thread (AgentSteps).
        if refused is not None:
            session.routine_notice = ROUTINE_OFF_AGENT
            await self.callbacks.message(
                spec.run_id, ROUTINE_OFF_NOTE.format(what=refused)
            )
        if spec.routine_tool and resume is None:
            await self.callbacks.record_runtime_event(
                spec.run_id,
                ROUTINE_EVENT,
                {"registered": routine, "thread": session.thread_id},
            )
        # end M4 Task 13b
        # After the thread exists: a workspace-write thread trusts the project
        # while it starts, so only now does config/read say what was loaded.
        # A new thread only: a resumed one was reported when it started.
        if resume is None:
            await self._probe_project_trust(session)
        return session

    # M4 Task 13b
    def _connection(
        self,
        spec: RunSpec,
        env: Mapping[str, str],
        session: _Session,
        capabilities: dict[str, Any] | None,
    ) -> CodexConnection:
        return CodexConnection(
            self.command,
            env,
            spec.cwd,
            on_notification=partial(self._on_notification, session),
            on_request=partial(self._on_request, session),
            on_exit=partial(self._on_exit, session),
            capabilities=capabilities,
        )

    # end M4 Task 13b

    async def _begin_turn(self, session: _Session, text: str) -> None:
        if session.turn_active:  # a start/resume on an already-open session
            session.queued.append(text)
            return
        session.turn_active = True
        await self._start_turn(session, text)

    async def _start_turn(self, session: _Session, text: str) -> None:
        session.last_text, session.error = "", None
        session.turn_id = None
        session.interrupt_pending = False
        try:
            result = await session.conn.request(
                "turn/start",
                self._turn_params(session.spec, session.thread_id, text),
            )
        except BaseException:
            session.turn_active = False
            raise
        if session.turn_active:
            session.turn_id = (result.get("turn") or {}).get("id") or session.turn_id
            if session.interrupt_pending:
                await self._interrupt(session)

    async def _interrupt(self, session: _Session) -> None:
        if not session.turn_active:
            return
        if not session.turn_id:
            session.interrupt_pending = True  # sent once the turn id arrives
            return
        session.interrupt_pending = False
        # An error means the turn already finished, or the child is gone (the
        # exit handler reports that).
        with contextlib.suppress(CodexRpcError, CodexUnavailable):
            await session.conn.request(
                "turn/interrupt",
                {"threadId": session.thread_id, "turnId": session.turn_id},
            )

    # --- notifications -----------------------------------------------------

    async def _on_notification(
        self, session: _Session, method: str, params: dict[str, Any]
    ) -> None:
        assert self.callbacks
        cb, run_id = self.callbacks, session.spec.run_id
        if self._sessions.get(run_id) is not session:
            return  # a closed or replaced session
        if method == "item/started":
            # Before any await: an approval request is served concurrently and
            # must find the item even if it races this notification.
            started = params.get("item") or {}
            session.items[str(started.get("id"))] = started
        # M4S Task 5: the backstop. Web search is off on every thread; a
        # Codex that ran one anyway (an ignored key) fails the run, closed.
        if method in ("item/started", "item/completed"):
            searched = params.get("item") or {}
            if searched.get("type") == "webSearch":
                await self._web_search_ran(session, searched)
                return
        # end M4S Task 5
        await cb.activity(run_id)
        # M4R Task 3: tool closes, token usage, and the tools a turn's end
        # left open, before the branches below report that end.
        await session.signals.observe(cb, run_id, method, params, session.thread_id)
        # end M4R Task 3
        if method == "turn/started":
            session.turn_id = (params.get("turn") or {}).get("id") or session.turn_id
            if session.interrupt_pending:
                await self._interrupt(session)
        elif method == "item/started":
            started = params.get("item") or {}
            await self._report_tool(run_id, started)
            # M4R Task 3: a tool item opens, after M4's tool_use row
            await session.signals.opened(cb, run_id, started)
            # end M4R Task 3
        elif method == "item/completed":
            done = params.get("item") or {}
            session.items.pop(str(done.get("id")), None)
            if done.get("type") == "agentMessage" and done.get("text"):
                session.last_text = done["text"]
                await cb.message(run_id, done["text"])
        elif method == "error":
            if not params.get("willRetry"):
                session.error = params.get("error")
        elif method == "turn/completed":
            await self._turn_done(session, params.get("turn") or {})
        # everything else (rate limits, plans, warnings): ignored; token
        # usage goes to M4R Task 3's signals above

    # M4S Task 5
    async def _web_search_ran(
        self, session: _Session, searched: dict[str, Any]
    ) -> None:
        """Stop the session first (the process group goes), then record the
        search and fail the run `policy`. Runs inside the notifier, as the
        exit handler does."""
        assert self.callbacks
        run_id = session.spec.run_id
        if self._sessions.get(run_id) is session:
            del self._sessions[run_id]
        session.turn_active, session.queued = False, []
        await session.conn.close()
        await self._report_tool(run_id, searched)
        await self.callbacks.failed(run_id, "policy", WEB_SEARCH_RAN)

    # end M4S Task 5

    async def _report_tool(self, run_id: str, started: dict[str, Any]) -> None:
        assert self.callbacks
        kind = started.get("type")
        if kind == "commandExecution":
            name, tool_input = "Bash", {"command": started.get("command") or ""}
        elif kind == "fileChange":
            changes = started.get("changes") or []
            path = changes[0].get("path", "") if changes else ""
            name, tool_input = "Edit", {"file_path": path}
        elif kind == "mcpToolCall":
            name = f"mcp__{started.get('server')}__{started.get('tool')}"
            tool_input = started.get("arguments") or {}
        elif kind == "webSearch":
            name, tool_input = "WebSearch", {"query": started.get("query") or ""}
        else:
            return
        try:  # activity reporting must never break the stream
            await self.callbacks.tool_use(run_id, name, tool_input)
        except Exception:
            log.exception("could not record a tool call for %s", run_id)

    async def _turn_done(self, session: _Session, turn: dict[str, Any]) -> None:
        assert self.callbacks
        cb, run_id = self.callbacks, session.spec.run_id
        status = turn.get("status")
        if status == "failed":
            session.turn_active, session.turn_id = False, None
            error = turn.get("error") or session.error or {}
            await cb.failed(run_id, error_kind(error), str(error.get("message", "")))
            return
        if session.queued:
            # turn_active stays set: a concurrent send() must queue, not race us
            try:
                await self._start_turn(session, session.queued.pop(0))
            except Exception as exc:
                session.turn_active = False
                await cb.failed(run_id, "crash", str(exc) or repr(exc))
            return
        session.turn_active, session.turn_id = False, None
        summary = session.last_text if status == "completed" else "Interrupted."
        await cb.turn_finished(run_id, summary)

    async def _on_exit(self, session: _Session, reason: str) -> None:
        assert self.callbacks
        run_id = session.spec.run_id
        if self._sessions.get(run_id) is not session:
            return
        del self._sessions[run_id]
        await session.conn.close()
        await self.callbacks.failed(run_id, "crash", reason)

    # --- server requests (approvals, questions) -----------------------------

    async def _ask(
        self, session: _Session, kind: str, body: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Ask the operator; None means the run stopped while we waited."""
        assert self.callbacks
        try:
            return await self.callbacks.question(session.spec.run_id, kind, body)
        except RunClosed:
            return None
        except asyncio.CancelledError:
            # RunManager cancels the waiter when the run stops or fails: that is
            # not a cancellation of this task. A real one (the connection is
            # closing) must propagate.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return None

    async def _decide(self, session: _Session, auto: bool, body: dict[str, Any]) -> str:
        """accept / decline / cancel for a command or file-change approval."""
        if auto:
            return "accept"
        answer = await self._ask(session, "permission", body)
        if answer is None:
            return "cancel"
        if answer.get("allow"):
            return "accept"
        # The approval response has no message field (codex-cli 0.159.3
        # schema): the operator's reason goes to the run as a note instead.
        if message := str(answer.get("message") or "").strip():
            assert self.callbacks
            await self.callbacks.message(
                session.spec.run_id, f"[switchboard] operator declined: {message}"
            )
        return "decline"

    async def _on_request(
        self, session: _Session, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        spec = session.spec
        if method == "item/commandExecution/requestApproval":
            command = str(params.get("command") or "")
            cwd = params.get("cwd")
            if params.get("networkApprovalContext"):
                # Network stays off in M3a: never auto-allowed, never asked.
                assert self.callbacks
                await self.callbacks.message(
                    spec.run_id,
                    "[switchboard] declined a network access request from Codex "
                    "(network is off for workers)",
                )
                return {"decision": "decline"}
            # A command approval is a sandbox escape: always the operator's
            # call, whatever the command, its cwd or `kind` (M3: `writeStdin`
            # is input to a terminal already running outside the sandbox).
            kind = params.get("kind") or "command"
            escape = ESCAPE if spec.capability == "build" else ESCAPE_READ_ONLY
            if kind == "command":
                title = f"Run {escape}: {command}"
            else:
                title = f"Send input ({kind}) to a running terminal {escape}"
            if reason := params.get("reason"):
                title = f"{title} — Codex says: {reason}"
            body = {
                "tool": "Bash",
                "input": {"command": command, "cwd": cwd, "kind": kind},
                "title": title,
            }
            return {"decision": await self._decide(session, False, body)}
        if method == "item/fileChange/requestApproval":
            changes = (session.items.get(str(params.get("itemId"))) or {}).get(
                "changes"
            ) or []
            paths = [c["path"] for c in changes if isinstance(c.get("path"), str)]
            touched, well_formed = list(paths), len(paths) == len(changes)
            for change in changes:
                kind = change.get("kind")
                move = kind.get("move_path") if isinstance(kind, dict) else None
                if not isinstance(kind, dict) or not (
                    move is None or isinstance(move, str)
                ):
                    well_formed = False  # unexpected shape: fail closed
                elif move is not None:
                    touched.append(move)
            if spec.capability != "build":
                # Read-only role: only .switchboard/ artifacts, decided here and
                # never asked (an edit to source is not the operator's to grant).
                ok = (
                    bool(paths)
                    and well_formed
                    and not params.get("grantRoot")
                    and all(is_path_in_artifacts(spec.cwd, p) for p in touched)
                )
                if not ok:
                    assert self.callbacks
                    await self.callbacks.message(
                        spec.run_id,
                        "[switchboard] declined a file change outside .switchboard/ "
                        "(read-only role)",
                    )
                return {"decision": "accept" if ok else "decline"}
            auto = (
                bool(paths)
                and well_formed
                and not params.get("grantRoot")
                and all(
                    is_auto_allowed("Edit", {"file_path": p}, spec.cwd, ())
                    for p in touched
                )
            )
            body = {
                "tool": "Edit",
                "input": {"files": touched, "grant_root": params.get("grantRoot")},
                "title": params.get("reason") or "Change files",
            }
            return {"decision": await self._decide(session, auto, body)}
        if method == "item/tool/requestUserInput":
            return await self._user_input(session, params)
        if method == "item/permissions/requestApproval":
            assert self.callbacks
            await self.callbacks.message(
                spec.run_id,
                "[switchboard] declined a request to widen the Codex sandbox: "
                f"{params.get('reason') or 'no reason given'}",
            )
            return {"permissions": {}}
        if method == "mcpServer/elicitation/request":
            return {"action": "decline"}
        # M4 Task 13b: exactly `ask_orchestrator`, un-namespaced, and only on
        # a session that registered it; any other dynamic tool call is
        # METHOD_NOT_FOUND like every unknown request.
        if (
            method == "item/tool/call"
            and session.routine
            and params.get("tool") == worker_tools.TOOL
            and params.get("namespace") is None
        ):
            return await self._routine_call(session, params)
        # end M4 Task 13b
        raise CodexRpcError(METHOD_NOT_FOUND, f"{method} is not supported")

    # M4 Task 13b
    async def _routine_call(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        """`ask_orchestrator`: a routine question through Core; a malformed
        argument object is refused back to the worker and asks nobody."""

        def result(text: str, success: bool) -> dict[str, Any]:
            return {
                "contentItems": [{"type": "inputText", "text": text}],
                "success": success,
            }

        try:
            body = worker_tools.routine_body(params.get("arguments"))
        except ValueError as exc:
            return result(f"invalid question: {exc}", False)
        answer = await self._ask(session, "routine", body)
        if answer is None:
            return result(worker_tools.STOPPED, False)
        return result(str(answer.get("text", "")), True)

    # end M4 Task 13b

    async def _user_input(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        questions = params.get("questions") or []
        asked = [q for q in questions if not q.get("isSecret")]
        answers: dict[str, Any] = {q["id"]: {"answers": []} for q in questions}
        if asked:
            body = {
                "questions": [
                    {
                        "header": q.get("header", ""),
                        "question": q["question"],
                        "options": q.get("options") or [],
                        "multiSelect": False,
                    }
                    for q in asked
                ]
            }
            reply = await self._ask(session, "decision", body)
            given = (reply or {}).get("answers", {})
            for q in asked:
                label = given.get(q["question"])
                answers[q["id"]] = {"answers": [str(label)] if label else []}
        return {"answers": answers}
