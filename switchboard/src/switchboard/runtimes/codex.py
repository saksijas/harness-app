"""Codex worker runtime: `codex app-server` over stdio JSON-RPC, one child per run.

Switchboard owns the process and the thread; it never attaches to desktop-owned
chats. The Codex sandbox (workspace-write, no network) and on-request approvals
are set on every thread and turn; approvals become the same permission
questions the Claude runtime raises. Pair Task 20: a yolo build run
(RunSpec.yolo) sets `approvalPolicy: "never"` instead (`approval_for`):
nothing is asked and no command leaves the sandbox.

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
install MCP servers of their own (`skill_mcp_dependency_install`). M4S Task
12: every layer's servers but the session flags', the account's own
included, on every run, unless the repo allows MCP and the server is pinned
(`mcp_overrides`, core/mcp_pins).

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
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

from switchboard.config import Config
from switchboard.core import (
    agent_gh,  # agents gh
    mcp_pins,  # M4S Task 12
    worktrees,
)
from switchboard.core.runs import RunClosed
from switchboard.runtimes import connectors as connector_rules  # Connectors T6
from switchboard.runtimes import (
    gh_guard,  # agents gh
    worker_tools,  # M4 Task 13b
)
from switchboard.runtimes.base import RunSpec, RuntimeCallbacks
from switchboard.runtimes.codex_rpc import (
    METHOD_NOT_FOUND,
    CodexConnection,
    CodexRpcError,
    CodexUnavailable,
)
from switchboard.runtimes.codex_signals import SessionSignals  # M4R Task 3

# M4S Task 11
from switchboard.runtimes.egress import RunEgress, egress_for_run, hop_env

# end M4S Task 11
from switchboard.runtimes.env import (
    codex_env,
    codex_full_access_env,  # fullaccess
    model_key_envs,  # M4S Task 19
)
from switchboard.runtimes.policy import (
    AGENTS_NEVER_PUBLISH,  # 031 Task 5
    CORE_PUBLISHES,  # agents gh
    DENY_COMPOSE_ASK,  # 031 Task 6
    GH_SECRET,  # agents gh
    is_auto_allowed,
    is_path_in_artifacts,
    publishes,  # 031 Task 5
)
from switchboard.runtimes.repo_context import (  # M4S Task 19
    AFTER_FIX,
    FIX,
    ContextRefused,
    codex_config,
    project_roots,
    trust_gained,
    trust_problem,
)

# M4S Task 5
from switchboard.runtimes.tool_profiles import (
    CODEX_APPS_KEY,  # Connectors Task 6
    CODEX_FEATURES_OFF,  # M4S final fix A
    CODEX_MEMORIES_OFF,  # M4S final fix A
    CODEX_SETTINGS,
    CODEX_WEB_SEARCH_KEY,
    CODEX_WEB_SEARCH_OFF,
    codex_apps_config,  # Connectors Task 6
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
# Pair Task 20: a yolo build run has approvals off: nothing is asked and no
# command leaves the sandbox (Codex returns the refusal to the model).
APPROVAL_YOLO = "never"


def approval_for(spec: RunSpec) -> str:
    """APPROVAL_YOLO for a yolo build run, else APPROVAL. A read-only role
    keeps on-request: its readOnly sandbox writes nothing, so its
    `.switchboard/` artifacts arrive only as file-change approvals (decided
    here, never asked). A Pair reviewer is never yolo (RunSpec).
    Connectors Task 6: a connector run keeps on-request too, so Codex asks
    before every app tool call (yolo never skips a connector write); its
    other escapes are still declined unasked (`_on_request`, `_decide`).
    031 Task 6 (F11): a composed agent never asks the operator: never.
    agents gh: unless it has gh: on-request, so its gh escapes reach
    `_on_request`, which accepts only the guard's allows (the rest is the
    compose refusal, never asked)."""
    if spec.compose_child:  # 031 Task 6
        return APPROVAL if spec.gh is not None else APPROVAL_YOLO  # agents gh
    # fullaccess: a full-access build run has approvals off too (connectors
    # keep on-request, as above)
    if full_access(spec) and not spec.connectors:
        return APPROVAL_FULL_ACCESS
    # end fullaccess
    if spec.yolo and spec.capability == "build" and not spec.connectors:
        return APPROVAL_YOLO
    return APPROVAL


# end Pair Task 20
# fullaccess: a full-access build run (RunSpec.full_access) runs with no
# sandbox (`dangerFullAccess`, codex-cli 0.159.3 SandboxPolicy / SandboxMode,
# from `codex app-server generate-json-schema`), approvals off and the
# operator's environment (runtimes/env.codex_full_access_env). Not for a
# composed agent: with nothing asked and no sandbox Codex would push for it,
# and 031's AGENTS_NEVER_PUBLISH is decided on approvals; it keeps today's
# workspaceWrite sandbox (no network) instead.
APPROVAL_FULL_ACCESS = "never"
FULL_ACCESS_SANDBOX_MODE = "danger-full-access"
FULL_ACCESS_SANDBOX_POLICY = {"type": "dangerFullAccess"}


def full_access(spec: RunSpec) -> bool:
    """The run gets Codex's full access (see above)."""
    return spec.full_access and spec.capability == "build" and not spec.compose_child


# end fullaccess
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
# M4S final fix A: UNUSED by the runtime (threads send CODEX_FEATURES_OFF,
# which holds it); kept, never deleted.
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
# 089: a crew loop's question (RunSpec.no_ask), declined unanswered
CREW_NO_ASK_NOTE = (
    "[switchboard] a crew loop never asks in session: Codex's question was "
    "declined unanswered"
)
# end 089
# P2c Task 2: `request_agent` (worker_tools.codex_helper_tool), registered
# with the routine tool on the same experimental opt-in and thread/start.
HELPER_EVENT = "run.runtime.helper_tool"  # {registered, thread}, new threads
HELPER_OFF_NOTE = (
    "[switchboard] helper requests are off for this run: the Codex app-server "
    "refused {what}"
)
# end P2c Task 2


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


# M4S final fix A (Important 3): connectors, plugins, browser and computer
# use, and memories are off on every thread (tool_profiles.CODEX_FEATURES_OFF
# and CODEX_MEMORIES_OFF). As for web search (Task 5), `config/read` never
# shows the thread's own flags, so the check before the thread refuses any
# layer (the account's config.toml, a managed or unknown layer) or the
# effective view that turns one of them on, and a shape it cannot read; the
# backstop after the thread is `_on_notification`: an `mcpToolCall` from a
# server that is not pinned (a connector is one) fails the run.
MCP_UNPINNED_RAN = (
    "Codex called a tool of an MCP server that is not pinned (a connector or "
    "a server Switchboard turned off; M4S)"
)
# Connectors Task 6: Codex connectors are read-only (tool_profiles.
# codex_apps_config): an allowlisted app's write that Codex reports anyway
# fails the run `policy` at its first notification.
CONNECTOR_WRITE_RAN = (
    "Codex called a connector write although connector writes are off for "
    "Codex runs (connectors)"
)
CONNECTOR_READ_ONLY_NOTE = (
    "[switchboard] Codex connectors are read-only in this run: every write is "
    "turned off, because whether Codex asks before an app call is not verified "
    "yet (deploy guide, connectors live checklist C5). "
)
APP_APPROVAL_KIND = "mcp_tool_call"  # codex-cli 0.159.3 `codex_approval_kind`


def features_problem(result: Any) -> str | None:
    """Why `config/read`'s answer may turn a connector, plugin, browser or
    computer use, or memories back on (None: nothing does). Names the layer
    type and the key only, never a path or a value."""
    if not isinstance(result, dict) or not isinstance(result.get("layers"), list):
        return "config/read returned no layers"
    sources: list[tuple[str, Any]] = [("the effective config", result.get("config"))]
    for layer in result["layers"]:
        name = layer.get("name") if isinstance(layer, dict) else None
        kind = name.get("type") if isinstance(name, dict) else None
        cfg = layer.get("config") if isinstance(layer, dict) else None
        label = "layer " + json.dumps(str(kind)[:40])
        sources.append((label, {} if cfg is None else cfg))
    for where, cfg in sources:
        if not isinstance(cfg, dict):
            return f"{where} is malformed"
        for table, keys in (
            ("features", CODEX_FEATURES_OFF),
            ("memories", CODEX_MEMORIES_OFF),
        ):
            value = cfg.get(table)
            if value is None:
                continue
            if not isinstance(value, dict):
                return f"{where} has a malformed {table} table"
            for key in keys:
                if value.get(key, False) is not False:
                    return f"{where} sets {table}.{key}"
    return None


# end M4S final fix A


# Connectors Task 6
def apps_problem(result: Any) -> str | None:
    """Why a connector run may not start: a `config/read` layer (or the
    effective view) has an `apps` table, which could turn on another app or
    change how a listed one asks (`approval_mode = "auto"` on one tool).
    Switchboard writes a connector thread's `apps` itself; nothing else may.
    Names the layer type only."""
    if not isinstance(result, dict) or not isinstance(result.get("layers"), list):
        return "config/read returned no layers"
    sources: list[tuple[str, Any]] = [("the effective config", result.get("config"))]
    for layer in result["layers"]:
        name = layer.get("name") if isinstance(layer, dict) else None
        kind = name.get("type") if isinstance(name, dict) else None
        cfg = layer.get("config") if isinstance(layer, dict) else None
        sources.append(("layer " + json.dumps(str(kind)[:40]), cfg))
    for where, cfg in sources:
        if cfg is not None and not isinstance(cfg, dict):
            return f"{where} is malformed"
        if isinstance(cfg, dict) and cfg.get(CODEX_APPS_KEY) not in (None, {}):
            return f"{where} has an {CODEX_APPS_KEY} table"
    return None


# end Connectors Task 6


# M4S Task 12: every MCP server of every config layer is turned off unless
# the repo allows MCP and the server is pinned (spec §6.1, S13; audit 4b: an
# account's own CODEX_HOME/config.toml servers used to load for every role).
# Switchboard's own session flags are the one layer left alone; a layer type
# this code does not know still refuses the run.
PIN_LAYERS = frozenset((OPERATOR_LAYERS - {"sessionFlags"}) | {"project"})
REFUSED_PREFIX = "[switchboard] refused to start Codex: "
# Run notes naming the servers turned off (the first is M3b's text).
NOTE_REPO_OFF = (
    "[switchboard] turned off this repository's Codex MCP servers "
    "(allow_mcp is false): "
)
NOTE_UNPINNED = (
    "[switchboard] turned off this repository's Codex MCP servers that are not "
    "pinned (switchboard repo mcp-pin): "
)
NOTE_ACCOUNT_OFF = (
    "[switchboard] turned off MCP servers from Codex's own configuration (the "
    "account's config.toml or a managed layer; M4S): "
)


def _layer_servers(result: Any) -> Iterator[tuple[str, str, Any]]:
    """(layer type, server name, definition) for every MCP server in every
    layer of `config/read` but the session flags. ValueError on any shape
    this code does not understand."""
    layers = result.get("layers") if isinstance(result, dict) else None
    if not isinstance(layers, list):
        raise ValueError("config/read returned no layers")
    for layer in layers:
        if not isinstance(layer, dict) or not isinstance(layer.get("name"), dict):
            raise ValueError("config/read returned a malformed layer")
        kind = layer["name"].get("type")
        if kind == "sessionFlags":
            continue  # Switchboard's own overrides
        known = isinstance(kind, str) and kind in OPERATOR_LAYERS
        if kind != "project" and not known:
            raise ValueError(f"config/read returned an unknown layer {kind!r}"[:200])
        config = layer.get("config")
        if config is None and kind != "project":
            config = {}  # an operator layer that sets nothing
        if not isinstance(config, dict):
            raise ValueError(f"config/read returned a {kind} layer without config")
        servers = config.get("mcp_servers", {})
        if not isinstance(servers, dict):
            raise ValueError("config/read returned malformed mcp_servers")
        for name, definition in servers.items():
            yield kind, str(name), definition


def mcp_overrides(
    result: Any, pinned: Collection[str] = ()
) -> dict[str, dict[str, Any]]:
    """`config/read` result -> a thread override turning off every MCP server
    of every layer but the session flags, except the `pinned` names (checked
    against their pins by the caller). Each override repeats the server's
    transport key: without a valid one Codex rejects the whole thread, which
    also fails closed. Raises ValueError on any shape it does not understand."""
    overrides: dict[str, dict[str, Any]] = {}
    for _kind, name, definition in _layer_servers(result):
        if name in pinned:
            continue
        off = overrides.setdefault(name, {})
        if isinstance(definition, dict):
            for key in ("command", "url"):
                if isinstance(definition.get(key), str):
                    off.setdefault(key, definition[key])
        off["enabled"] = False
    return overrides


# end M4S Task 12


def project_mcp_overrides(result: Any) -> dict[str, dict[str, Any]]:
    """UNUSED since M4S Task 12 (mcp_overrides turns off every layer's
    servers, not only the project's); kept, never deleted.

    `config/read` result -> a thread override turning off each project MCP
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


# 031 Task 5
def _publishes(command: str, spec: RunSpec) -> bool:
    """A composed agent's command pushes or runs gh pr create|ready|merge."""
    return publishes(command, spec.cwd, pair=spec.pair, scratch=spec.scratch_dirs)


# end 031 Task 5


# agents gh: the PreToolUse hook of a full-access Codex builder with gh (it
# has no approval to decide on). Only while core/agent_gh.CODEX_HOOKS_PROVEN
# (C0); the context file sits in the run's account dir, never the worktree.
GH_HOOK_MODULE = "switchboard.runtimes.gh_hook"


def gh_hook_context(spec: RunSpec) -> Path:
    return spec.config_dir / "switchboard-gh" / f"{spec.run_id}.json"


def gh_hook_config(ctx: Path) -> dict[str, Any]:
    """The thread `config.hooks` (codex-cli 0.159.3, the shape
    core/agent_setup parses)."""
    import sys

    command = " ".join(
        shlex.quote(a) for a in (sys.executable, "-I", "-m", GH_HOOK_MODULE, str(ctx))
    )
    return {
        "PreToolUse": [
            {"matcher": "shell", "hooks": [{"type": "command", "command": command}]}
        ]
    }


def _gh_escape(command: str, spec: RunSpec) -> gh_guard.GhVerdict:
    """The guard's strict answer for a Codex escape (the command without its
    `bash -lc '...'` wrapper)."""
    assert spec.gh is not None
    inner = gh_guard.unwrap_codex(command)
    scratch = (*spec.scratch_dirs, spec.cwd / ".switchboard")
    return gh_guard.check(inner, spec.gh, spec.cwd, scratch, strict=True)


# end agents gh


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
    helper: bool = False  # P2c Task 2: `request_agent` is served
    pair: tuple[str, ...] = ()  # Pair Task 6: the pair tools served
    # M4R Task 3: tool open/close and token usage (runtimes/codex_signals)
    signals: SessionSignals = field(default_factory=SessionSignals)
    # end M4R Task 3


def kind_of(params: dict[str, Any]) -> str:
    """A command approval's `kind` (M3: `writeStdin` is input to a running
    terminal, never a new command line)."""
    return str(params.get("kind") or "command")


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
        self,
        cli: Sequence[str],
        env_for: Callable[[Path], Mapping[str, str]],
        egress: RunEgress | None = None,  # M4S Task 11
    ) -> None:
        self.command = [*cli, *APP_SERVER_ARGS]
        self.env_for = env_for
        # fullaccess: a full-access run's env (for_config gives it the
        # accounts' model_key_env opt-ins); built here for a test's runtime
        self.full_access_env_for: Callable[[Path], Mapping[str, str]] = (
            codex_full_access_env
        )
        # end fullaccess
        # M4S Task 11: each run's egress (namespace and readiness, named to
        # the codex-worker-cli hop); None (a runtime built in a test): none.
        self.egress = egress
        self.callbacks: RuntimeCallbacks | None = None
        self._sessions: dict[str, _Session] = {}

    @classmethod
    def for_config(
        cls,
        config: Config,
        environ: Mapping[str, str] | None = None,
        *,
        egress: RunEgress | None = None,  # M4S Task 11: tests pass temp dirs
    ) -> "CodexRuntime":
        """The Codex runtime as the daemon builds it (app.build, doctor)."""
        keys = model_key_envs(config)  # M4S Task 19: the account's own opt-in
        rt = cls(
            config.codex_cli_prefix(),
            lambda config_dir: codex_env(
                config_dir, environ, keep=keys.get(config_dir, ())
            ),
            egress or RunEgress(config),  # M4S Task 11
        )
        # fullaccess
        rt.full_access_env_for = lambda config_dir: codex_full_access_env(
            config_dir, keys.get(config_dir, ()), environ
        )
        # end fullaccess
        return rt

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
            await self._fold_hook_audit(session.spec)  # agents gh

    # agents gh
    @staticmethod
    def _write_hook_context(spec: RunSpec) -> None:
        assert spec.gh is not None
        ctx = gh_hook_context(spec)
        ctx.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = {**spec.gh.to_json(), "cwd": str(spec.cwd)}
        tmp = ctx.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.chmod(0o600)
        tmp.replace(ctx)

    async def _fold_hook_audit(self, spec: RunSpec) -> None:
        """The hook's audit lines (`<ctx>.audit`), recorded as
        `run.runtime.gh_write` when the session ends. Never raises."""
        if spec.gh is None or self.callbacks is None:
            return
        audit = gh_hook_context(spec).with_suffix(".audit")
        try:
            lines = audit.read_text().splitlines() if audit.exists() else []
            audit.unlink(missing_ok=True)
        except OSError:
            return
        for line in lines:
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict):
                await self.callbacks.record_runtime_event(
                    spec.run_id, agent_gh.WRITE_EVENT, data
                )

    # end agents gh

    # --- session ---------------------------------------------------------

    @staticmethod
    def _thread_params(spec: RunSpec) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": str(spec.cwd),
            "approvalPolicy": approval_for(spec),  # Pair Task 20
            "sandbox": "workspace-write" if spec.capability == "build" else "read-only",
        }
        if full_access(spec):  # fullaccess
            params["sandbox"] = FULL_ACCESS_SANDBOX_MODE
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
        self,
        conn: Any,
        spec: RunSpec,
        git_env: Mapping[str, str],
        app_reads: dict[str, tuple[str, ...]] | None = None,  # Connectors T6
    ) -> tuple[dict[str, Any], dict[str, str], Any]:
        """The thread/start and thread/resume `config` ({} = none), the
        MCP servers it turns off (name -> "project" or "account") and Codex's
        view before the thread (M4S Task 19: the trust backstop compares the
        view after the thread with it; ContextRefused when a layer that may
        beat the thread's flags trusts the repository). M4S Task
        12: every server of every layer but the session flags is turned off
        unless the repo allows MCP and it is pinned (then checked against its
        pin), and skills may not install their own; the git pin is kept in
        every command's env. Codex's own view (`config/read`) is read once.
        Structured, never dotted `-c` keys: server names are raw repo data
        (`a.b` is one name)."""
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
        # M4S Task 12: for every run (was: only while allow_mcp is false).
        # Pins count only while the repo allows MCP. When Codex's view fails
        # both checks, both reasons are given (MCP first, then web search).
        pins = spec.mcp_pins if spec.allow_mcp else None
        pinned = frozenset(pins.by_name()) if pins is not None else frozenset()
        servers: dict[str, dict[str, Any]] = {}
        mcp_refused: CodexSetupRefused | None = None
        try:
            servers = self._mcp_config(result, error, pinned)
        except CodexSetupRefused as exc:
            mcp_refused = exc
        try:
            self._verify_web_search(result, error)  # M4S Task 5
        except CodexSetupRefused as exc:
            if mcp_refused is None:
                raise
            also = str(exc).removeprefix(REFUSED_PREFIX)
            raise CodexSetupRefused(f"{mcp_refused} Also: {also}") from exc
        if mcp_refused is not None:
            raise mcp_refused
        self._verify_features(result)  # M4S final fix A
        # M4S Task 19: the checkout and its repository untrusted, AGENTS.md
        # and the repository's skills off (runtimes/repo_context).
        roots = project_roots(spec.cwd, spec.git_dir)
        if problem := trust_problem(result, roots):
            raise ContextRefused(problem, FIX)
        # end M4S Task 19
        started: dict[str, dict[str, Any]] = {}  # M4S final fix D
        if pinned:
            checked = await asyncio.to_thread(
                self._verify_pins, result, spec, pins, pinned
            )
            # M4S final fix D: a pinned stdio server without its own cwd
            # starts in mcp_pins.FIXED_CWD, never in the worktree.
            started = mcp_pins.codex_cwd_overrides(checked or ())
        if servers or started:
            config["mcp_servers"] = {**servers, **started}
        # end M4S final fix D
        # M4S final fix A: connectors, plugins, browser and computer use and
        # memories off too (was: NO_SKILL_MCP_INSTALL only).
        config["features"] = dict(CODEX_FEATURES_OFF)
        config["memories"] = dict(CODEX_MEMORIES_OFF)
        # end M4S final fix A
        # Connectors Task 6: the run's apps, and only from these flags
        if spec.connectors:
            self._verify_connector_config(result, pinned)
            config["features"]["apps"] = True
            config[CODEX_APPS_KEY] = codex_apps_config(
                tuple(spec.connectors), app_reads
            )
        # end Connectors Task 6
        config.update(CODEX_SETTINGS)  # M4S Task 5
        config.update(codex_config(spec.cwd, spec.git_dir))  # M4S Task 19
        project = {n for kind, n, _ in _layer_servers(result) if kind == "project"}
        turned_off = {n: "project" if n in project else "account" for n in servers}
        # end M4S Task 12
        # agents gh: the credential reaches the commands through the thread,
        # never the app-server's own env
        if spec.gh is not None:
            git_env = {**git_env, **spec.gh.credential.env()}
        elif spec.gh_fallback:  # C0: no login, the token names blanked
            git_env = {**git_env, **{n: "" for n in agent_gh.TOKEN_ENVS}}
        if spec.gh is not None and full_access(spec) and agent_gh.CODEX_HOOKS_PROVEN:
            config["hooks"] = gh_hook_config(gh_hook_context(spec))
        # end agents gh
        if git_env:
            config["shell_environment_policy"] = pin_env_policy(result, git_env)
        return ({"config": config} if config else {}), turned_off, result

    @staticmethod
    def _mcp_config(
        result: Any, error: Exception | None, pinned: Collection[str] = ()
    ) -> dict[str, dict[str, Any]]:
        """The `mcp_servers` overrides turning off every MCP server but the
        `pinned` ones ({} = none), from `result` (config/read) or its
        `error`. Raises CodexSetupRefused when Codex's view cannot be read or
        understood, whether or not the worktree has a .codex/ (M3b Task 6
        review, ruling 6: Codex also reads config the worktree check never
        sees). M4S Task 12: every layer, and allow_mcp no longer skips it, so
        the fix line no longer offers allow_mcp."""
        try:
            if error is not None:
                raise error
            return mcp_overrides(result, pinned)  # M4S Task 12
        except (CodexRpcError, ValueError, TimeoutError) as exc:
            raise CodexSetupRefused(
                f"{REFUSED_PREFIX}its configuration could not be read "
                f"({str(exc)[:200] or type(exc).__name__}), so its MCP servers "
                "cannot be turned off. Fix the error, then start the run again."
            ) from exc

    # M4S Task 12
    @staticmethod
    def _verify_pins(
        result: Any, spec: RunSpec, pins: Any, pinned: Collection[str]
    ) -> list[Any]:
        """McpRefused unless every pinned server Codex would load (from any
        layer but the session flags) matches its pin: definition, env hash,
        command and file-argument sha256. Blocking (hashing): in a thread.
        Returns the checked definitions (M4S final fix D)."""
        try:
            defs = mcp_pins.read_codex_defs(result, layers=PIN_LAYERS, names=pinned)
        except ValueError as exc:
            raise mcp_pins.refused(
                pins.repo,
                pins.runtime,
                f"the Codex MCP servers pinned for repo {pins.repo} cannot be "
                f"checked ({exc})",
            ) from exc
        mcp_pins.verify(pins, defs, base=spec.cwd)
        return defs  # M4S final fix D

    # end M4S Task 12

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

    # M4S final fix A
    @staticmethod
    def _verify_features(result: Any) -> None:
        """Refuse the run (before any thread) when a layer or the effective
        view may turn a connector, plugin, browser or computer use, or
        memories back on (the thread's flags turn them off)."""
        problem = features_problem(result)
        if problem is None:
            return
        raise CodexSetupRefused(
            f"{REFUSED_PREFIX}Codex connectors, plugins, browser or computer use, "
            f"or memories may be on ({problem}). Set them to false there or "
            "remove the keys, then start the run again."
        )

    @staticmethod
    def _pinned_servers(spec: RunSpec) -> frozenset[str]:
        """The servers a run may call: pinned, and only while the repo
        allows MCP (as `_thread_config` turns the rest off)."""
        pins = spec.mcp_pins if spec.allow_mcp else None
        return frozenset(pins.by_name()) if pins is not None else frozenset()

    async def _unpinned_mcp_ran(
        self, session: _Session, call: dict[str, Any], problem: str | None = None
    ) -> None:
        """As `_web_search_ran`: stop the session, record the call, fail the
        run `policy`. The server name is repo or account data: quoted, cut.
        Connectors Task 6: `problem` names what was wrong (default: the
        server is not pinned)."""
        assert self.callbacks
        run_id = session.spec.run_id
        if self._sessions.get(run_id) is session:
            del self._sessions[run_id]
        session.turn_active, session.queued = False, []
        await session.conn.close()
        await self._report_tool(run_id, call)
        name = mcp_pins.q(str(call.get("server")))
        await self.callbacks.failed(
            run_id, "policy", problem or f"{MCP_UNPINNED_RAN}: {name}"
        )

    # Connectors Task 6
    @staticmethod
    def _verify_connector_config(result: Any, pinned: Collection[str]) -> None:
        """Refuse a connector run whose Codex configuration has its own
        `apps` table, or a pinned repo server named like the apps server."""
        problem = apps_problem(result)
        if problem is None and connector_rules.CODEX_APPS in pinned:
            problem = f"a pinned MCP server is named {connector_rules.CODEX_APPS}"
        if problem is None:
            return
        raise CodexSetupRefused(
            f"{REFUSED_PREFIX}this run gets subscription connectors, and "
            f"{problem}. Remove it (Switchboard sets a connector run's apps "
            "itself), or turn connectors off for the repo, then start the run "
            "again."
        )

    @staticmethod
    def _app_of(spec: RunSpec, call: dict[str, Any]) -> tuple[str, str] | None:
        """(allowlisted app, tool) of an `mcpToolCall` of the `codex_apps`
        server whose `appContext.connectorId` the run lists; None else."""
        if not spec.connectors or call.get("server") != connector_rules.CODEX_APPS:
            return None
        ctx = call.get("appContext")
        app = ctx.get("connectorId") if isinstance(ctx, dict) else None
        tool = call.get("tool")
        if not isinstance(app, str) or not isinstance(tool, str) or not tool:
            return None
        tool_id = connector_rules.codex_tool_id(app, tool)
        name = connector_rules.connector_of(tool_id, "codex", spec.connectors)
        return None if name is None else (name, tool)

    def _mcp_call_problem(
        self, session: _Session, call: dict[str, Any], method: str
    ) -> str | None:
        """Why an `mcpToolCall` fails the run (None: it may run): a server
        neither pinned nor an allowlisted app, or any write of an allowlisted
        app (Codex connector writes are off), at its first notification."""
        spec = session.spec
        if str(call.get("server")) in self._pinned_servers(spec):
            return None
        app = self._app_of(spec, call)
        if app is None:
            return f"{MCP_UNPINNED_RAN}: {mcp_pins.q(str(call.get('server')))}"
        name, tool = app
        if connector_rules.is_read(tool, spec.connector_read_tools):
            return None
        return f"{CONNECTOR_WRITE_RAN}: {mcp_pins.q(name)} {mcp_pins.q(tool)}"

    async def _app_approval(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Codex asks before an app's tool call: a read of an allowlisted app
        is accepted; anything else is declined, never asked (Codex connector
        writes are off; yolo does not change that)."""
        spec = session.spec
        meta = params.get("_meta")
        meta = meta if isinstance(meta, dict) else {}
        app, tool = meta.get("connector_id"), meta.get("tool_name")
        if not isinstance(app, str) or not isinstance(tool, str) or not tool:
            return {"action": "decline"}
        tool_id = connector_rules.codex_tool_id(app, tool)
        name = connector_rules.connector_of(tool_id, "codex", spec.connectors)
        if name is not None and connector_rules.is_read(
            tool, spec.connector_read_tools
        ):
            return {"action": "accept", "content": {}}
        if name is not None:
            assert self.callbacks
            await self.callbacks.message(
                spec.run_id,
                f"[switchboard] declined a connector write ({mcp_pins.q(name)} "
                f"{mcp_pins.q(tool)}): Codex connectors are read-only",
            )
        return {"action": "decline"}

    @staticmethod
    async def _app_reads(conn: Any, spec: RunSpec) -> dict[str, tuple[str, ...]] | None:
        """The read tools of each listed app, from Codex's own `app/read`
        (codex-cli 0.159.3, experimental): a tool counts when its name
        matches `connectors.read_tools` and Codex marks it read-only. None
        when the list cannot be read: every tool of every app stays off."""
        try:
            result = await conn.request(
                "app/read",
                {"appIds": list(spec.connectors), "includeTools": True},
                CONFIG_READ_TIMEOUT,
            )
        except (CodexRpcError, CodexUnavailable, TimeoutError):
            return None
        apps = result.get("apps") if isinstance(result, dict) else None
        if not isinstance(apps, list):
            return None
        listed = {n.casefold(): n for n in spec.connectors}
        out: dict[str, tuple[str, ...]] = {}
        for meta in apps:
            ident = meta.get("id") if isinstance(meta, dict) else None
            name = listed.get(str(ident).casefold()) if ident is not None else None
            tools = meta.get("toolSummaries") if name is not None else None
            if name is None or not isinstance(tools, list):
                continue
            out[name] = tuple(
                sorted(
                    t["name"]
                    for t in tools
                    if isinstance(t, dict)
                    and isinstance(t.get("name"), str)
                    and t.get("isReadOnly") is True
                    and connector_rules.is_read(t["name"], spec.connector_read_tools)
                )
            )
        return out

    @staticmethod
    def _read_only_note(
        spec: RunSpec, reads: dict[str, tuple[str, ...]] | None
    ) -> str:
        if reads is None:
            return CONNECTOR_READ_ONLY_NOTE + (
                "Codex could not list their tools (app/read), so their reads "
                "are off too."
            )
        shown = "; ".join(
            f"{mcp_pins.q(n)}: {', '.join(mcp_pins.q(t) for t in reads.get(n, ()))}"
            if reads.get(n)
            else f"{mcp_pins.q(n)}: none"
            for n in spec.connectors
        )
        return CONNECTOR_READ_ONLY_NOTE + f"Reads on: {shown}."

    # end Connectors Task 6

    # end M4S final fix A

    @staticmethod
    def _mcp_note(names: Sequence[str], prefix: str = "") -> str:
        """The run note naming the servers turned off: each name JSON-quoted
        (raw repo data: no newline or control character reaches the run) and
        cut, at most MAX_NOTE_NAMES of them. M4S Task 12: `prefix` (default:
        the repo's servers while allow_mcp is false, the M3b text)."""
        shown = ", ".join(
            json.dumps(n if len(n) <= MAX_NOTE_NAME else n[:MAX_NOTE_NAME] + "...")
            for n in names[:MAX_NOTE_NAMES]
        )
        more = len(names) - MAX_NOTE_NAMES
        return (
            (prefix or NOTE_REPO_OFF)
            + shown
            + (f" and {more} more" if more > 0 else "")
        )

    # M4S Task 12
    @classmethod
    def _mcp_notes(cls, turned_off: Mapping[str, str], allow_mcp: bool) -> list[str]:
        """One note for the repo's servers turned off, one for the account's
        (and managed layers') own."""
        repo = [n for n, kind in turned_off.items() if kind == "project"]
        account = [n for n, kind in turned_off.items() if kind != "project"]
        notes = []
        if repo:
            notes.append(cls._mcp_note(repo, NOTE_UNPINNED if allow_mcp else ""))
        if account:
            notes.append(cls._mcp_note(account, NOTE_ACCOUNT_OFF))
        return notes

    # end M4S Task 12

    # M4S Task 19
    async def _verify_untrusted(self, conn: Any, spec: RunSpec, before: Any) -> None:
        """The backstop once the thread exists: ContextRefused (the caller
        closes the connection, so no turn runs) when Codex wrote new trust
        for the repository while the thread started (it ignored the
        untrusted override) or its view cannot be read."""
        after: Any = None
        try:
            after = await conn.request(
                "config/read",
                {"cwd": str(spec.cwd), "includeLayers": True},
                CONFIG_READ_TIMEOUT,
            )
        except (CodexRpcError, TimeoutError) as exc:
            after = {"error": str(exc)[:200] or type(exc).__name__}
        roots = project_roots(spec.cwd, spec.git_dir)
        if problem := trust_gained(before, after, roots):
            unread = "could not be read" in problem
            raise ContextRefused(
                problem,
                "fix the error, then start the run again" if unread else AFTER_FIX,
            )

    # end M4S Task 19

    async def _probe_project_trust(self, session: _Session) -> None:
        """UNUSED since M4S Task 19 (every thread marks the repository
        untrusted by design, so "Codex did not load AGENTS.md" is no news;
        the repo's instructions reach agents from the base branch as data).
        Kept, never deleted.

        Say so when Codex skipped the repo's AGENTS.md / .codex/config.toml.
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
        # M4S final fix D (review Important 7): the worktree plus the .git
        # objects, refs, logs and the task's admin dir that a commit writes;
        # never .git itself (config, hooks, info/attributes).
        roots = worktrees.build_writable_roots(spec.git_dir, spec.cwd)
        # end M4S final fix D
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
            "cwd": str(spec.cwd),
            "approvalPolicy": approval_for(spec),  # Pair Task 20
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
        # Pair Task 8 (ruling R2/F9): the reviewer runs its validation commands
        # (they write caches and build output), so it gets workspaceWrite on
        # its own throwaway detached checkout and nothing else: no .git of the
        # author's, no /tmp, no network. Its edits are declined below.
        if spec.pair_role == "reviewer":
            params["sandboxPolicy"] = {
                "type": "workspaceWrite",
                "writableRoots": [str(spec.cwd)],
                "networkAccess": False,
                "excludeSlashTmp": True,
                "excludeTmpdirEnvVar": True,
            }
        # end Pair Task 8
        if full_access(spec):  # fullaccess
            params["sandboxPolicy"] = dict(FULL_ACCESS_SANDBOX_POLICY)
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
            # t_20436f1534d6: a full-access run gets the config pin only
            # (build_git_env says why); pin_env_policy then sets only that
            git_env = await asyncio.to_thread(
                partial(worktrees.build_git_env, full_access=full_access(spec)),
                spec.git_dir,
                spec.cwd,
            )
            # end t_20436f1534d6
        else:
            git_env = await asyncio.to_thread(self._readonly_git_env, spec)
        # M4S Task 11: the run's egress namespace must be installed and
        # current before anything is prepared or spawned (else the run fails
        # `egress`); on a server SB_EGRESS_NS tells the codex-worker-cli hop
        # which namespace to enter (the launcher's `env -i` drops it, so the
        # app-server never sees it). Laptop: nothing added.
        # fullaccess: no egress plan; the operator's environment
        fa = full_access(spec)
        egress = None if fa else await egress_for_run(self.egress, self.callbacks, spec)
        base = (self.full_access_env_for if fa else self.env_for)(spec.config_dir)
        # end fullaccess
        # agents gh: no operator token in a gh run's (or C0 fallback's) env
        if spec.gh is not None or spec.gh_fallback:
            base = {k: v for k, v in base.items() if k not in agent_gh.TOKEN_ENVS}
        if spec.gh is not None and fa and agent_gh.CODEX_HOOKS_PROVEN:
            await asyncio.to_thread(self._write_hook_context, spec)
        # end agents gh
        tmp = worktrees.private_tmp(spec.cwd, spec.git_dir)
        # TMPDIR only: TMP and TEMP are not in the env allowlist.
        env = {
            **base,  # fullaccess (was: self.env_for(spec.config_dir))
            "TMPDIR": str(tmp),
            **git_env,
            **spec.env,  # P1 Task 1
            **hop_env(egress),
        }
        # end M4S Task 11
        session = _Session(spec)
        # M4 Task 13b: the routine tool only when the spec says so (plan
        # review I7); a refusal of the experimental opt-in or of the tool
        # falls back to none, never fails the run.
        routine, refused = spec.routine_tool, None
        helper = spec.helper_tool  # P2c Task 2
        # Pair Task 6: a pair run cannot work without its tools, so a refusal
        # of the experimental API or of the tools fails the run, never falls
        # back (the tools are registered on thread/start only; a resumed
        # thread keeps them).
        pair = spec.pair_role is not None
        pair = pair or spec.compose is not None  # 031 Task 6: its own tools
        # Connectors Task 6: `app/read` (the apps' tools) is experimental too
        exp = routine or helper or pair or bool(spec.connectors)
        session.conn = self._connection(
            spec, env, session, EXPERIMENTAL if exp else None
        )
        # end Pair Task 6
        # end M4 Task 13b
        try:
            # M4 Task 13b
            try:
                await session.conn.start()
            except CodexRpcError:
                # P2c Task 2; Pair Task 6; Connectors Task 6
                if not (routine or helper or spec.connectors) or pair:
                    raise
                # start() closed the refused connection: a plain one instead
                routine, refused = False, "the experimental API"
                helper = False  # P2c Task 2
                session.conn = self._connection(spec, env, session, None)
                await session.conn.start()
            # end M4 Task 13b
            # M4S Task 19: and the view before the thread, for the backstop.
            # Connectors Task 6: the read tools the thread may call
            reads = (
                await self._app_reads(session.conn, spec) if spec.connectors else None
            )
            config, turned_off, before = await self._thread_config(
                session.conn,
                spec,
                {**git_env, **spec.env},  # P1 Task 1: the identity in the policy too
                **({"app_reads": reads} if spec.connectors else {}),
            )
            if resume:
                # ThreadResumeParams has no dynamicTools (codex-cli 0.159.3)
                params = {**self._thread_params(spec), **config, "threadId": resume}
                result = await session.conn.request("thread/resume", params)
            else:
                params = {**self._new_thread_params(spec), **config}
                # M4 Task 13b
                if routine or helper or pair:  # P2c Task 2; Pair Task 6
                    tools = [worker_tools.codex_dynamic_tool()] if routine else []
                    if helper:  # P2c Task 2
                        tools.append(worker_tools.codex_helper_tool())
                    if spec.compose is not None:  # 031 Task 6: never the pair's
                        cap = spec.compose.capability  # 031 Task 6
                        tools += worker_tools.codex_compose_tools(cap)  # 031 Task 6
                    elif spec.pair_role:  # Pair Task 6
                        tools += worker_tools.codex_pair_tools(spec.pair_role)
                    try:
                        result = await session.conn.request(
                            "thread/start", {**params, "dynamicTools": tools}
                        )
                    except CodexRpcError:
                        if pair:  # Pair Task 6
                            raise
                        routine, refused = False, "the dynamic tool"
                        helper = False  # P2c Task 2
                        result = await session.conn.request("thread/start", params)
                else:
                    result = await session.conn.request("thread/start", params)
                # end M4 Task 13b
            session.thread_id = result["thread"]["id"]
            # M4S Task 19: before any turn, on start and resume alike.
            await self._verify_untrusted(session.conn, spec, before)
        except BaseException:
            await session.conn.close()
            raise
        session.routine = routine  # M4 Task 13b
        session.helper = helper  # P2c Task 2
        if spec.pair_role:  # Pair Task 6
            session.pair = worker_tools.pair_tools_for(spec.pair_role)
        if spec.compose is not None:  # 031 Task 6
            session.pair = worker_tools.compose_tools_for(spec.compose.capability)
        self._sessions[spec.run_id] = session
        await self.callbacks.session_started(spec.run_id, session.thread_id)
        # only now: the thread accepted the overrides (M4S Task 12: two notes)
        for note in self._mcp_notes(turned_off, spec.allow_mcp):
            await self.callbacks.message(spec.run_id, note)
        if spec.connectors:  # Connectors Task 6
            await self.callbacks.message(
                spec.run_id, self._read_only_note(spec, reads)
            )
        # M4 Task 13b: what the thread got, for the run's timeline and for
        # the next prompt of a step that resumes this thread (AgentSteps).
        if refused is not None and spec.routine_tool:  # P2c Task 2: and asked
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
        # P2c Task 2
        if refused is not None and spec.helper_tool:
            await self.callbacks.message(
                spec.run_id, HELPER_OFF_NOTE.format(what=refused)
            )
        if spec.helper_tool and resume is None:
            await self.callbacks.record_runtime_event(
                spec.run_id,
                HELPER_EVENT,
                {"registered": helper, "thread": session.thread_id},
            )
        # end P2c Task 2
        # M4S Task 19: the probe of what Codex loaded (_probe_project_trust,
        # now UNUSED) is gone: _verify_untrusted above fails the run instead.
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
            # M4S final fix A: was only logged (`_report_tool`).
            # Connectors Task 6: an allowlisted app's call passes when it
            # reads, or writes with the operator's Allow (on completion).
            if searched.get("type") == "mcpToolCall":
                problem = self._mcp_call_problem(session, searched, method)
                if problem is not None:
                    await self._unpinned_mcp_ran(session, searched, problem)
                    return
            # end M4S final fix A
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
            # Connectors Task 6: an app's call names its app
            ctx = started.get("appContext")
            app = ctx.get("connectorId") if isinstance(ctx, dict) else None
            if started.get("server") == connector_rules.CODEX_APPS and app:
                name = connector_rules.codex_tool_id(
                    str(app), str(started.get("tool"))
                )
            # end Connectors Task 6
            tool_input = started.get("arguments") or {}
        elif kind == "webSearch":
            name, tool_input = "WebSearch", {"query": started.get("query") or ""}
        else:
            return
        try:  # activity reporting must never break the stream
            ident = started.get("id")
            await self.callbacks.tool_use(
                run_id,
                name,
                tool_input,
                tool_id=ident if isinstance(ident, str) and ident else None,
            )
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
        # 031 Task 6 (F11): a composed agent's request never reaches Core's
        # question (a second wall behind approval "never").
        if session.spec.compose_child:
            await self.callbacks.message(
                session.spec.run_id, f"[switchboard] {DENY_COMPOSE_ASK}"
            )
            return {
                "allow": False, "message": DENY_COMPOSE_ASK, "answers": {},
                "text": DENY_COMPOSE_ASK,
            }  # fmt: skip
        # end 031 Task 6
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

    # agents gh
    async def _gh_approval(
        self, session: _Session, command: str
    ) -> dict[str, Any] | None:
        """The answer to a gh escape: accept a whole-line allow (a write
        once Core confirms it), decline a token read or any other line that
        holds gh, None for a line without gh (today's rules)."""
        spec, cb = session.spec, self.callbacks
        assert cb is not None and spec.gh is not None
        inner = gh_guard.unwrap_codex(command)
        if gh_guard.reads_secret(inner, spec.gh):
            await cb.message(spec.run_id, f"[switchboard] declined: {GH_SECRET}")
            return {"decision": "decline"}
        got = _gh_escape(command, spec)
        if got.verdict == "allow":
            if not got.write:
                return {"decision": "accept"}
            refused = await self._gh_write_check(spec, inner)
            if refused is None:
                return {"decision": "accept"}
            await cb.message(spec.run_id, f"[switchboard] declined: {refused}")
            return {"decision": "decline"}
        if got.verdict == "deny":
            await cb.message(spec.run_id, f"[switchboard] declined: {got.reason}")
            return {"decision": "decline"}
        if got.gh_seen:
            await cb.message(
                spec.run_id,
                "[switchboard] declined: a gh command runs outside the sandbox"
                " only as a line of its own (optionally piped into jq, head,"
                " tail or grep), with no redirection or other command",
            )
            return {"decision": "decline"}
        return None

    async def _gh_write_check(self, spec: RunSpec, command: str) -> str | None:
        try:
            assert self.callbacks is not None
            return await self.callbacks.gh_write_check(spec.run_id, command)
        except Exception:
            log.exception("gh write check of %s failed", spec.run_id)
            return "gh write denied: Core could not confirm it; try again"

    # end agents gh

    async def _decide(self, session: _Session, auto: bool, body: dict[str, Any]) -> str:
        """accept / decline / cancel for a command or file-change approval."""
        # P2c Task 3 fix round 1 (ruling R5): a helper writes nothing (not
        # even an artifact file Codex would auto-accept), and its approvals
        # are never the operator's to give.
        if session.spec.helper:
            return "decline"
        # end P2c Task 3
        if auto:
            return "accept"
        # fullaccess: nothing is the operator's to allow on a full-access run
        # (a connector's app call is decided elsewhere, `_app_approval`)
        if full_access(session.spec):
            return "accept"
        # end fullaccess
        # Connectors Task 6: a yolo connector build run has approvals on (for
        # its app calls); what it would escape with is still nobody's to allow.
        if session.spec.yolo:
            return "decline"
        # end Connectors Task 6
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
            # 031 Task 5: a composed agent never publishes (F10)
            # agents gh: and no other non-Pair run does (Core publishes),
            # before any rule that could accept (full network included)
            pair_run = spec.pair is not None or spec.pair_role is not None
            # 088 crew lane fix: a crew loop publishes itself, recorded
            if (
                spec.crew_lane
                and not spec.compose_child
                and not pair_run
                and _publishes(command, spec)
            ):
                from switchboard.core import agent_gh

                assert self.callbacks
                await self.callbacks.record_runtime_event(
                    spec.run_id, agent_gh.WRITE_EVENT,
                    {"lane": "crew", "what": "crew lane write",
                     "command": command[:200]},
                )  # fmt: skip
                return {"decision": "accept"}
            # end 088 crew lane fix
            if not pair_run and _publishes(command, spec):
                assert self.callbacks
                await self.callbacks.record_runtime_event(
                    spec.run_id, "run.runtime.publish_refused",
                    {"command": command[:200]},
                )  # fmt: skip
                note = AGENTS_NEVER_PUBLISH if spec.compose_child else CORE_PUBLISHES
                await self.callbacks.message(spec.run_id, f"[switchboard] {note}")
                return {"decision": "decline"}
            # end 031 Task 5
            # fullaccess: full network (never a composed agent: full_access)
            if params.get("networkApprovalContext") and full_access(spec):
                return {"decision": "accept"}
            # end fullaccess
            # agents gh: a whole-line gh read (or an allowed write Core
            # confirms) runs outside the sandbox unasked, its network request
            # too; any other line that holds gh, and a read of the login, is
            # declined unasked
            got = None
            if spec.gh is not None and kind_of(params) == "command":
                got = await self._gh_approval(session, command)
            if got is not None:
                return got
            # end agents gh
            if params.get("networkApprovalContext"):
                # Network stays off in M3a: never auto-allowed, never asked.
                assert self.callbacks
                await self.callbacks.message(
                    spec.run_id,
                    "[switchboard] declined a network access request from Codex "
                    "(network is off for workers)",
                )
                return {"decision": "decline"}
            # Pair Task 8: the reviewer's escape is declined, never asked.
            if spec.pair_role == "reviewer":
                assert self.callbacks
                await self.callbacks.message(
                    spec.run_id,
                    "[switchboard] the Pair reviewer never leaves its sandbox",
                )
                return {"decision": "decline"}
            # end Pair Task 8
            # fullaccess: an approval that still arrives is accepted
            if full_access(spec):
                return {"decision": "accept"}
            # end fullaccess
            # Pair Task 20: a yolo run is never asked (a read-only role keeps
            # on-request for its artifacts): an escape is declined.
            if spec.yolo:
                assert self.callbacks
                await self.callbacks.message(
                    spec.run_id,
                    "[switchboard] declined a command outside the Codex sandbox "
                    "(yolo: nobody is asked)",
                )
                return {"decision": "decline"}
            # end Pair Task 20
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
            # Pair Task 8: the reviewer edits nothing, not even .switchboard/.
            if spec.pair_role == "reviewer":
                assert self.callbacks
                await self.callbacks.message(
                    spec.run_id, "[switchboard] the Pair reviewer never edits"
                )
                return {"decision": "decline"}
            # end Pair Task 8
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
            # Connectors Task 6: an app tool call Codex asks about first
            meta = params.get("_meta")
            if (
                spec.connectors
                and isinstance(meta, dict)
                and meta.get("codex_approval_kind") == APP_APPROVAL_KIND
            ):
                return await self._app_approval(session, params)
            # end Connectors Task 6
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
        # P2c Task 2: exactly `request_agent`, the same way.
        if (
            method == "item/tool/call"
            and session.helper
            and params.get("tool") == worker_tools.HELPER_TOOL
            and params.get("namespace") is None
        ):
            return await self._helper_call(session, params)
        # end P2c Task 2
        # Pair Task 6: exactly the role's pair tools, un-namespaced.
        if (
            method == "item/tool/call"
            and params.get("tool") in session.pair
            and params.get("namespace") is None
        ):
            return await self._pair_call(session, params)
        # end Pair Task 6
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

    # P2c Task 2
    async def _helper_call(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        """`request_agent`: Core decides; a malformed argument object is
        refused back to the worker and starts nothing."""

        def result(text: str, success: bool) -> dict[str, Any]:
            return {
                "contentItems": [{"type": "inputText", "text": text}],
                "success": success,
            }

        try:
            kind, brief = worker_tools.helper_body(params.get("arguments"))
        except ValueError as exc:
            return result(f"invalid request: {exc}", False)
        assert self.callbacks
        try:
            text = await self.callbacks.request_agent(session.spec.run_id, kind, brief)
        except RunClosed:
            return result(worker_tools.STOPPED, False)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return result(worker_tools.STOPPED, False)
        return result(text, True)

    # end P2c Task 2

    # Pair Task 6
    async def _pair_call(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        """A pair tool: Core answers; a malformed call is refused back to the
        agent and reaches nobody."""

        def result(text: str, success: bool) -> dict[str, Any]:
            return {
                "contentItems": [{"type": "inputText", "text": text}],
                "success": success,
            }

        name, role = str(params.get("tool")), session.spec.pair_role or "reviewer"
        try:
            body = worker_tools.pair_body(name, role, params.get("arguments"))
        except ValueError as exc:
            return result(f"invalid {name} call: {exc}", False)
        assert self.callbacks
        try:
            text = await self.callbacks.pair_tool(session.spec.run_id, name, body)
        except RunClosed:
            return result(worker_tools.STOPPED, False)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return result(worker_tools.STOPPED, False)
        return result(text, True)

    # end Pair Task 6

    async def _user_input(
        self, session: _Session, params: dict[str, Any]
    ) -> dict[str, Any]:
        questions = params.get("questions") or []
        asked = [q for q in questions if not q.get("isSecret")]
        answers: dict[str, Any] = {q["id"]: {"answers": []} for q in questions}
        # 089: a crew loop never asks in session (Claude's no AskUserQuestion):
        # its questions are declined unanswered, never put to the operator
        if session.spec.no_ask:
            assert self.callbacks
            await self.callbacks.message(session.spec.run_id, CREW_NO_ASK_NOTE)
            return {"answers": answers}
        # end 089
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
