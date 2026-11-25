import asyncio
import contextlib
import logging
import os  # M4R final fix S-B
import signal  # M4R final fix S-B
import sys  # M4R final fix S-B
import warnings  # skip permissions
from collections.abc import (  # M4S Task 19: Mapping
    Awaitable,  # 031 Task 5
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal

from claude_agent_sdk import (
    AssistantMessage,
    CanUseToolShadowedWarning,  # skip permissions
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolUseBlock,
)

# M4R final fix S-B: the laptop CLI leads its own session (pinned against the
# locked SDK by tests/test_claude_session_group.py).
from claude_agent_sdk._internal.transport.subprocess_cli import (
    SubprocessCLITransport,
)
from claude_agent_sdk.types import _configure_can_use_tool

# end M4R final fix S-B
from switchboard.config import Config, SandboxConfig
from switchboard.core import (
    agent_setup,
    mcp_pins,  # M4S Task 12
    workspace_env,  # Pair Task 7
    worktrees,
)
from switchboard.core.runs import RunClosed
from switchboard.runtimes import worker_tools  # M4 Task 13a
from switchboard.runtimes.base import RunSpec, RuntimeCallbacks
from switchboard.runtimes.claude_signals import ConnectionSignals, cli_pid  # M4R T2
from switchboard.runtimes.connector_session import (  # Connectors Task 5
    ConnectorsRefused,
    check_servers,
)
from switchboard.runtimes.connectors import CLAUDE_PREFIX  # Connectors Task 5

# M4S Task 11
from switchboard.runtimes.egress import EgressPlan, RunEgress, egress_for_run

# end M4S Task 11
from switchboard.runtimes.env import model_key_envs  # M4S Task 19
from switchboard.runtimes.home_confine import HomeConfinement, home_confinement
from switchboard.runtimes.policy import (  # Pair Task 7: PAIR_PUSH, Decision
    AGENT_PUSH,  # agents push
    AGENTS_NEVER_PUBLISH,  # 031 Task 5
    CORE_PUBLISHES,  # agents gh
    CREW_LANE_WRITE,  # 088 crew lane fix
    DENY_PAIR_OUTSIDE,
    DENY_PAIR_UNSANDBOXED,
    GH_WRITE,  # agents gh
    GRANT_ALLOWED,
    NATIVE_LANE_WRITE,  # 091 Task 3
    PAIR_PUSH,
    SB_TOOL,  # 012
    Decision,
    decide,
    excluded_programs,
)
from switchboard.runtimes.repo_context import (  # M4S Task 19
    CLAUDE_SETTING_SOURCES,
    CREW_LANE_SETTING_SOURCES,  # 088 crew lane fix
    NATIVE_LANE_SETTING_SOURCES,  # 091 Task 1
    claude_settings,  # 091 Task 2
)
from switchboard.runtimes.sandbox import (  # fullaccess: full_access_options
    full_access_options,
    isolation_options,
)
from switchboard.runtimes.tool_profiles import (  # M4S Task 5; P5a final: WEB_TOOLS
    PAIR_AUTHOR_TOOLS,  # Pair Task 8
    WEB_TOOLS,
    profile_for,
)

log = logging.getLogger(__name__)
# skip permissions (orchestrator/claude_brain spells the same text)
BYPASS_SHADOWING = (
    "can_use_tool will not be invoked: permission_mode 'bypassPermissions'"
)
# end skip permissions


@dataclass
class _Session:
    client: Any
    pump: asyncio.Task[None]
    # M4R final fix S-B: the process group the CLI leads (laptop), signalled
    # once when the session ends; None: no group of ours to end.
    pgid: int | None = None
    # end M4R final fix S-B
    # 030: the one background `get_context_usage` of the connection
    window: asyncio.Task[None] | None = None
    # end 030
    # 059 agents unblock: an interrupt is in flight (the CLI ends that turn
    # with an is_error result, never a crash), and whether a query followed
    # it (that query's own result ends the turn)
    interrupting: bool = False
    followed: bool = False
    # end 059 agents unblock


# M4R final fix S-B (finding 3): on the laptop there is no PID namespace per
# run, so the CLI leads its own session (setsid, then exec: pid == pgid ==
# sid) and the end of its session signals the whole group, SIGTERM first and
# SIGKILL after GROUP_GRACE, as codex_rpc's `_shutdown` does. A process the
# CLI left behind (a backgrounded command) cannot outlive the run and write
# hook files after the guard read them. `-I`: the operator's PYTHON*
# variables and user site never load into the launcher.
SESSION_LEADER = (
    sys.executable,
    "-I",
    "-c",
    "import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])",
)
GROUP_GRACE = 3.0


# 030: one `get_context_usage` per connection, in the background (030 spec
# §3.1): its `rawMaxTokens` is the model's window until a result names one.
# Bounded; any error (a client without the call, a CLI that never answers)
# leaves the window to the fallback.
WINDOW_CALL_TIMEOUT = 10.0


async def _learn_window(client: Any, signals: ConnectionSignals) -> None:
    try:
        usage = await asyncio.wait_for(client.get_context_usage(), WINDOW_CALL_TIMEOUT)
        raw = usage.get("rawMaxTokens") if isinstance(usage, Mapping) else None
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            signals.set_window(raw)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug("no context window from the CLI for %s", signals.run_id)


# end 030


class _SessionLeaderTransport(SubprocessCLITransport):
    """The SDK's subprocess transport, with the CLI command run through
    SESSION_LEADER: the same command, CLI resolution and environment."""

    def _build_command(self) -> list[str]:
        return [*SESSION_LEADER, *super()._build_command()]


def session_leader_client(options: ClaudeAgentOptions) -> ClaudeSDKClient:
    """A ClaudeSDKClient whose CLI leads its own session (the laptop's
    `client_factory`). The transport gets the options the client would give
    its own (`can_use_tool` routed over stdio)."""
    transport = _SessionLeaderTransport(
        prompt="", options=_configure_can_use_tool(options)
    )
    return ClaudeSDKClient(options=options, transport=transport)


def leader_pgid(pid: int | None) -> int | None:
    """`pid` when it leads its own process group (the launcher's setsid), and
    that group is not the daemon's; None otherwise (a fake, a process that is
    gone, a CLI spawned without its own session): never signalled."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        if os.getpgid(pid) != pid:
            return None
    except OSError:
        return None
    return None if pid == os.getpgrp() else pid


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def end_group(pgid: int, grace: float = GROUP_GRACE) -> None:
    """SIGTERM the group, SIGKILL what is left after `grace`. Never raises."""

    def signal_group(sig: int) -> None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, sig)

    async def gone(within: float) -> bool:
        deadline = asyncio.get_running_loop().time() + within
        while _group_alive(pgid):
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    if not _group_alive(pgid):
        return
    signal_group(signal.SIGTERM)
    if not await gone(grace):
        log.warning("process group %s outlived SIGTERM: killing it", pgid)
        signal_group(signal.SIGKILL)
        await gone(grace)


# end M4R final fix S-B


def _error_kind(msg: ResultMessage) -> str:
    if msg.api_error_status == 429:
        return "rate_limit"
    if msg.api_error_status in (401, 403):
        return "auth"
    return "crash"


def _stopped() -> PermissionResultDeny:
    return PermissionResultDeny(message="Run was stopped", interrupt=True)


PAIR_SHELL = "/bin/zsh"  # Pair Task 7 fix round 3


# Pair Task 7 (noise fix 4)
def _scratch(spec: RunSpec, session_id: str | None) -> tuple[Path, ...]:
    """The run's scratch dirs (core/workspace_env.scratch_dirs) plus any the
    spec names: what the policy lets the run read and write unasked."""
    return (
        *spec.scratch_dirs,
        *workspace_env.scratch_dirs(
            spec.cwd, spec.config_dir, session_id, workspace_env.claude_tmp_root()
        ),
    )


# end Pair Task 7


# agents gh (was Pair Task 8's block in ClaudeRuntime.isolation)
def _grant_gh(
    options: dict[str, Any], env: Mapping[str, str], allow_read: Sequence[Path]
) -> None:
    """A gh login for the run: `env` merged after the scrub, and the gh dir
    re-allowed inside the sandbox's denyRead (no sandbox: env only)."""
    options["env"] = {**options["env"], **env}
    if options["sandbox"] is not None:
        fs = options["sandbox"].setdefault("filesystem", {})
        allow = fs.setdefault("allowRead", [])
        for d in dict.fromkeys(str(p) for p in allow_read):
            if d not in allow:
                allow.append(d)


# end agents gh


# 012: the hook always answers an sb-tool line within this, inside the
# CLI's 60 s hook timeout
SB_TOOL_HOOK_TIMEOUT_S = 45.0


# M4S Task 6
def _capability_hooks(
    spec: RunSpec,
    allow_git: bool = True,
    own_servers: frozenset[str] = frozenset(),  # Connectors Task 5
    *,
    # 031 Task 5: a composed agent's publish deny, recorded once per call
    publish_refused: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    # 042 Task 3: Core makes the graph current before an allowed graph call
    graph_fresh: Callable[[], Awaitable[Any]] | None = None,
    # 012 hardening: Core's answer to an sb-tool line, given by the hook
    sb_tool: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
    # 088 crew lane fix: a crew loop's own push or gh write, recorded
    crew_wrote: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    # 091 Task 3: a native session's push scanned first (the deny reason or
    # None), then its own allowed publish recorded
    native_scan: Callable[[dict[str, Any]], Awaitable[str | None]] | None = None,
    native_wrote: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, list[HookMatcher]]:
    """Every capability: decide every tool call BEFORE the CLI's own
    permission rules, because a repo's `permissions.allow` must not approve a
    call before `decide` (M4S S5; audit 3c). Build runs loaded the repo's
    committed `.claude/settings.json` too (`setting_sources=["project"]`), so
    without this an allow rule such as `Bash(curl:*)` or `WebFetch` would skip
    `can_use_tool`. `deny` and `ask` here beat allow rules; an allowed call
    returns nothing and continues through the normal flow (and `can_use_tool`,
    which applies `decide` again). M4S Task 19: no setting source loads any
    more (runtimes/repo_context); the hook stays, defence in depth."""
    # end M4S Task 6

    async def pre_tool_use(
        input_data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        data = input_data if isinstance(input_data, dict) else {}
        d = decide(
            str(data.get("tool_name", "")),
            data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {},
            spec.cwd,
            spec.auto_allow_commands,
            spec.capability,
            allow_git=allow_git,
            worker_tool=spec.routine_tool,  # M4 Task 13a
            allowed_tools=tuple(spec.tools),  # P5a Task 5
            helper_tool=spec.helper_tool,  # P2c Task 2
            helper=spec.helper,  # P2c Task 3 fix round 1
            pair_tools=_pair_ids(spec),  # Pair Task 6
            # Pair Task 7
            pair=spec.pair,
            scratch=_scratch(spec, spec.session_id),
            # end Pair Task 7
            # Connectors Task 5
            connectors=spec.connectors,
            connector_read_tools=spec.connector_read_tools,
            own_servers=own_servers,
            # end Connectors Task 5
            compose_child=spec.compose_child,  # 031 Task 5
            full_access=spec.full_access,  # fullaccess
            skip_permissions=spec.skip_permissions,  # skip permissions
            gh=spec.gh,  # agents gh
            pair_role=spec.pair_role,  # agents gh: no Pair run's verdict changes
            installed_read=_installed_read(spec),  # 049 Task 9
            code_graph=spec.code_graph,  # 042 Task 3
            agents_push=spec.agents_push,  # agents push
            study=spec.study,  # 032 Task 3
            sb_tool=spec.sb_tool,  # 012
            crew_lane=spec.crew_lane,  # 088 crew lane fix
            native_lane=spec.native_lane,  # 091 Task 1
            native_default_branch=spec.native_default_branch,  # 091 Task 3
        )
        # skip permissions: under bypassPermissions the CLI calls
        # `can_use_tool` only for a hook `ask`: AskUserQuestion must come
        # back `ask` to reach the operator (a connector write already does).
        if (
            spec.skip_permissions
            and d.kind == "allow"
            and data.get("tool_name") == "AskUserQuestion"
        ):
            d = Decision("ask", "skip permissions: routed to the operator")
        # end skip permissions
        # 088 crew lane fix: the allowed write is recorded once, here
        if crew_wrote is not None and d.kind == "allow" and d.reason == CREW_LANE_WRITE:
            tool_input = data.get("tool_input")
            await crew_wrote(tool_input if isinstance(tool_input, dict) else {})
        # end 088 crew lane fix
        # 091 Task 3: the secret scan before an allowed push (here: the
        # native lane bypasses permissions, so `can_use_tool` is never asked),
        # then the allowed publish is recorded once. No callbacks: refused.
        if d.kind == "allow" and d.reason == NATIVE_LANE_WRITE:
            raw = data.get("tool_input")
            tool_input = raw if isinstance(raw, dict) else {}
            if native_scan is None or native_wrote is None:
                d = Decision("deny", "native floor: Core cannot record this publish")
            elif refused := await native_scan(tool_input):  # None: no push
                d = Decision("deny", refused)
            else:
                await native_wrote(tool_input)
        # end 091 Task 3
        # 031 Task 5: the deny ends the call here (can_use_tool never runs)
        # agents gh: Core's publish deny too
        if publish_refused is not None and d.reason in (
            AGENTS_NEVER_PUBLISH,
            CORE_PUBLISHES,
        ):
            tool_input = data.get("tool_input")
            await publish_refused(tool_input if isinstance(tool_input, dict) else {})
        # end 031 Task 5
        # Pair Task 7: an allowed push still goes to `can_use_tool`, which
        # runs the scan before it allows (an `ask` here makes the CLI call it).
        # The hook knows neither the sandbox's excluded programs nor a fresh
        # session's id (its scratch dirs): those Pair denials are
        # `can_use_tool`'s to make, which never asks a Pair agent either.
        if (d.kind == "allow" and d.reason == PAIR_PUSH) or (
            d.kind == "deny" and d.reason in (DENY_PAIR_UNSANDBOXED, DENY_PAIR_OUTSIDE)
        ):
            d = Decision("ask", "Pair: decided by can_use_tool")
        # end Pair Task 7
        # agents gh: an allowed gh write goes to `can_use_tool` the same way,
        # which asks Core to confirm it (never the operator)
        if d.kind == "allow" and d.reason == GH_WRITE:
            d = Decision("ask", "gh write: confirmed by Core in can_use_tool")
        # end agents gh
        # agents push: Core performs the push in `can_use_tool`
        if d.kind == "allow" and d.reason == AGENT_PUSH:
            d = Decision("ask", "agent push: performed by Core in can_use_tool")
        # end agents push
        # 012: Core answers an sb-tool line. 012 hardening: here, as the
        # hook's deny reason (the CLI shows it to the model, and the line
        # never runs whether or not `can_use_tool` is called); a hook built
        # without the callback still hands it to `can_use_tool`. The hook
        # always answers deny within SB_TOOL_HOOK_TIMEOUT_S (45 s).
        if d.kind == "allow" and d.reason == SB_TOOL:
            if sb_tool is not None:
                tool_input = data.get("tool_input")
                # Bounded: past the CLI's 60 s hook timeout the CLI does not
                # deny (and a skip-permissions run never reaches
                # `can_use_tool`), so the line would run. Always deny.
                try:
                    answer = await asyncio.wait_for(
                        sb_tool(tool_input if isinstance(tool_input, dict) else {}),
                        SB_TOOL_HOOK_TIMEOUT_S,
                    )
                except Exception:  # TimeoutError too; CancelledError propagates
                    log.exception("sb-tool hook of %s failed", spec.run_id)
                    from switchboard.gateway import registry

                    answer = registry.error_answer(
                        registry.GatewayError(
                            "unavailable", "the tool gateway failed; go on"
                        )
                    )
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": answer,
                    }
                }
            d = Decision("ask", "sb-tool: answered by Core in can_use_tool")
        # end 012
        # 042 Task 3
        if (
            graph_fresh is not None
            and d.kind == "allow"
            and str(data.get("tool_name", "")).startswith(GRAPH_PREFIX)
        ):
            try:
                await graph_fresh()
            except Exception:
                log.exception("code graph refresh failed for %s", spec.run_id)
        # end 042 Task 3
        if d.kind == "allow":
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": d.kind,
                "permissionDecisionReason": d.reason,
            }
        }

    return {"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use])]}


# Pair Task 6
def _pair_ids(spec: RunSpec) -> frozenset[str]:
    """The pair tool ids the run's server serves (decide's `pair_tools`)."""
    # 031 Task 6: a composed agent's are its capability's (B-R8)
    if spec.compose is not None:
        return worker_tools.compose_tool_ids(spec.compose.capability)
    # end 031 Task 6
    return worker_tools.pair_tool_ids(spec.pair_role) if spec.pair_role else frozenset()


# end Pair Task 6


class ClaudeRuntime:
    def __init__(
        self,
        client_factory: Callable[..., Any] = ClaudeSDKClient,
        *,
        cli_path: Path | None = None,
        sandbox: SandboxConfig | None = None,
        deny_read: Sequence[Path] = (),
        home_policy: Callable[[], HomeConfinement | None] | None = None,
        egress: RunEgress | None = None,  # M4S Task 11
        # M4S Task 19: {account config_dir: its model_key_env names}
        model_key_envs: Mapping[Path, Sequence[str]] | None = None,
        own_session: bool = False,  # M4R final fix S-B
        gh_config_dir: Path | None = None,  # Pair Task 8
    ) -> None:
        self.gh_config_dir = gh_config_dir  # Pair Task 8
        self.client_factory = client_factory
        self.model_key_envs = dict(model_key_envs or {})  # M4S Task 19
        # worker_cli: runs the CLI as worker_user through sudo (see deploy/).
        self.cli_path = cli_path
        self.sandbox = sandbox
        # Besides the run's own account: config dirs sandboxed commands may
        # not read (every account's, including the orchestrator's).
        self.deny_read = list(deny_read)
        # M3c Task 11: laptop-mode $HOME read confinement, evaluated on every
        # isolation() call so a repo registered later is readable by new runs.
        self.home_policy = home_policy
        # M4S Task 11: each run's egress (namespace, readiness, sandbox
        # domains); None (a runtime built in a test): the pre-M4S options.
        self.egress = egress
        self.callbacks: RuntimeCallbacks | None = None
        self._sessions: dict[str, _Session] = {}
        self._live_session_ids: dict[str, str] = {}  # Pair Task 7
        # M4R final fix S-B: True on the laptop (no PID namespace per run):
        # the CLI's process group ends with its session.
        self.own_session = own_session
        self.group_grace = GROUP_GRACE
        # end M4R final fix S-B

    @classmethod
    def for_config(
        cls,
        config: Config,
        client_factory: Callable[..., Any] = ClaudeSDKClient,
        *,
        home: Path | None = None,
        egress: RunEgress | None = None,  # M4S Task 11: tests pass temp dirs
    ) -> "ClaudeRuntime":
        """The worker runtime as the daemon builds it (app.build, doctor)."""
        s = config.settings
        # M4R final fix S-B: the laptop (no worker_user, so no sudo hop and no
        # PID namespace per run) runs the real client's CLI as a session
        # leader; a test's fake factory is kept.
        own_session = s.worker_user is None
        if own_session and client_factory is ClaudeSDKClient:
            client_factory = session_leader_client
        # end M4R final fix S-B
        return cls(
            client_factory,
            cli_path=s.worker_cli,
            sandbox=s.sandbox,
            # M3c Task 8: every account config dir, then the gh config dir.
            deny_read=config.sandbox_deny_read(),
            # M3c Task 11 (None in server mode: nothing changes there)
            home_policy=lambda: home_confinement(config, home),
            egress=egress or RunEgress(config),  # M4S Task 11
            model_key_envs=model_key_envs(config),  # M4S Task 19
            own_session=own_session,  # M4R final fix S-B
            gh_config_dir=s.gh_config_dir,  # Pair Task 8
        )

    def isolation(
        self,
        config_dir: Path,
        git_dir: Path | None,
        egress: EgressPlan | None = None,  # M4S Task 11
        pair_role: str | None = None,  # Pair Task 8
        gh: Any = None,  # agents gh: RunSpec.gh (core/agent_gh.GhAccess)
    ) -> dict[str, Any]:
        """`env` and `sandbox` options for a run on the account at config_dir
        (M4S Task 11: with the run's egress plan, its sandbox domains, proxy
        port and hop env; without one, exactly the pre-M4S options).
        agents gh: with `gh`, its credential's env (after the scrub) and its
        allowRead, the shape Pair Task 8 gives the Pair author."""
        options = isolation_options(
            config_dir,
            self.sandbox,
            git_dir=git_dir,
            deny_read=self.deny_read,
            home=self.home_policy() if self.home_policy else None,  # M3c Task 11
            egress=egress,  # M4S Task 11
            keep_env=self.model_key_envs.get(config_dir, ()),  # M4S Task 19
        )
        # Pair Task 8: the author alone gets the daemon's GitHub login, for
        # its own `git push` and `gh pr`. Every other role (builders included)
        # keeps the gh config dir in denyRead and out of its env.
        if pair_role == "author" and self.gh_config_dir is not None:
            d = self.gh_config_dir
            _grant_gh(options, {"GH_CONFIG_DIR": str(d)}, (d, d.resolve()))
        # end Pair Task 8
        # agents gh: every other role with gh: its credential (never a Pair
        # run's: RunSpec forces gh off there)
        elif gh is not None:
            cred = gh.credential
            _grant_gh(options, cred.env(), cred.allow_read())
        # end agents gh
        return options

    def has_session(self, run_id: str) -> bool:
        return run_id in self._sessions

    # M4R Task 2 (replaces Task 1's stub): the CLI child's pid through the
    # SDK transport; None means "pid unknown" (no session, or the SDK moved
    # it), and the heartbeat then judges open tools by tool_overrun only.
    def session_pid(self, run_id: str) -> int | None:
        session = self._sessions.get(run_id)
        return cli_pid(session.client) if session is not None else None

    # end M4R Task 2

    async def start(self, spec: RunSpec, prompt: str) -> None:
        await self._open(spec, resume=None)
        await self._sessions[spec.run_id].client.query(prompt)

    async def resume(self, spec: RunSpec, prompt: str) -> None:
        await self._open(spec, resume=spec.session_id)
        await self._sessions[spec.run_id].client.query(prompt)

    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None:
        session = self._sessions[run_id]
        client = session.client
        if mode == "interrupt":
            session.interrupting, session.followed = True, False  # 059
            await client.interrupt()
        session.followed = session.interrupting  # 059 agents unblock
        await client.query(text)

    async def interrupt(self, run_id: str) -> None:
        session = self._sessions[run_id]
        session.interrupting, session.followed = True, False  # 059
        await session.client.interrupt()

    async def close(self, run_id: str) -> None:
        self._live_session_ids.pop(run_id, None)  # Pair Task 7
        session = self._sessions.pop(run_id, None)
        if session is None:
            return
        try:
            await session.client.disconnect()
        finally:
            # close() can be reached from inside the pump (pump -> failed ->
            # close); disconnecting ends the stream, and cancelling ourselves
            # would abort the failure handling mid-way.
            if session.pump is not asyncio.current_task():
                session.pump.cancel()
            if session.window is not None:  # 030
                session.window.cancel()
            await self._end_group(session)  # M4R final fix S-B

    def _drop(self, run_id: str, client: Any) -> "_Session | None":
        """Forget the session only if it is still this client's (not a newer
        one). M4R final fix S-B: returns the session it forgot."""
        session = self._sessions.get(run_id)
        if session is not None and session.client is client:
            del self._sessions[run_id]
            return session
        return None

    # M4R final fix S-B
    async def _end_group(self, session: _Session) -> None:
        """The process group the session's CLI led, signalled once (laptop);
        nothing for a session without one."""
        pgid, session.pgid = session.pgid, None
        if pgid is not None:
            await end_group(pgid, self.group_grace)

    async def _stream_ended(self, session: "_Session | None", client: Any) -> None:
        """The CLI exited by itself: reap it (the SDK waits for it, so the
        group check never counts the exited CLI), then end what it left."""
        if session is None or session.pgid is None:
            return
        with contextlib.suppress(Exception):
            await client.disconnect()
        await self._end_group(session)

    # end M4R final fix S-B

    async def _open(self, spec: RunSpec, resume: str | None) -> None:
        if spec.run_id in self._sessions:
            return
        # The repo's .claude/settings.json `env` reaches the CLI and its Bash
        # commands on top of options.env, so it could undo the git pin below
        # (M3b final security review S1b). Checked at every open, resume too.
        # fullaccess: not on a full-access run (no setting source loads, and
        # nothing it could undo is confined there).
        if not spec.full_access and (
            problem := await asyncio.to_thread(
                agent_setup.claude_env_problem, spec.cwd
            )
        ):
            raise worktrees.WorktreeError(
                f"[switchboard] refused to start a Claude session: {problem}"
            )
        # M4S Task 11: the run's egress (spec §5.3, §5.4). On a server its
        # namespace must exist and hold the hosts `egress render` would write
        # now, else EgressNotReady fails the run `egress` before any client
        # (and so any CLI process) exists; checked at every open, resumes
        # included. The hop env names the namespace and the Bash sandbox gets
        # the run's hosts (and, on a server, the namespace proxy).
        # fullaccess: no egress plan and no sandbox; the operator's env
        if spec.full_access:
            isolation = full_access_options(
                spec.config_dir,
                self.model_key_envs.get(spec.config_dir, ()),
                spec.gh.credential.env() if spec.gh is not None else None,  # agents gh
            )
        else:
            egress = await egress_for_run(self.egress, self.callbacks, spec)
            isolation = self.isolation(
                spec.config_dir,
                spec.git_dir,
                egress,
                # Pair Task 8; 031 Task 10: never a composed agent's GitHub
                # login (R-A: Core publishes)
                None if spec.compose_child else spec.pair_role,
                **({"gh": spec.gh} if spec.gh is not None else {}),  # agents gh
            )
        # end fullaccess
        # end M4S Task 11
        # 091 Task 2: the user's hooks and env ride in --settings
        if spec.settings_extra:
            isolation["settings"] = claude_settings(spec.settings_extra)
        # end 091 Task 2
        allow_git = True
        if spec.capability == "build":
            # The CLI's own startup git and the agent's git commands stay on
            # the repo's real .git (M3b re-review A2); raises (the run fails
            # with the reason) when that cannot hold.
            # t_20436f1534d6: a full-access run gets the config pin only
            # (build_git_env says why)
            git_env = await asyncio.to_thread(
                partial(worktrees.build_git_env, full_access=spec.full_access),
                spec.git_dir,
                spec.cwd,
            )
            # end t_20436f1534d6
            isolation["env"] = {**isolation["env"], **git_env}
            # 091 Task 3 fix round 3: a native session's git runs Switchboard's
            # pre-push (and, through it, the repo's own hooks)
            if spec.native_lane and spec.native_hooks_dir is not None:
                from switchboard.native import push_hook

                isolation["env"] = push_hook.pin_hooks(
                    push_hook.operator_credentials(isolation["env"]),
                    spec.native_hooks_dir,
                )  # fix round 4: and the operator's credential helpers
            # end 091 Task 3 fix round 3
            # Pair Task 8: after the empty `credential.helper` that clears the
            # operator's helpers (last wins), the author's own: gh, signed in
            # by the daemon's GH_CONFIG_DIR above.
            if (
                spec.pair_role == "author"
                and self.gh_config_dir is not None
                and not spec.compose_child  # 031 Task 10 (R-A)
            ):
                n = int(isolation["env"].get("GIT_CONFIG_COUNT") or 0)
                isolation["env"] = {
                    **isolation["env"],
                    "GIT_CONFIG_COUNT": str(n + 1),
                    f"GIT_CONFIG_KEY_{n}": "credential.helper",
                    f"GIT_CONFIG_VALUE_{n}": "!gh auth git-credential",
                }
            # end Pair Task 8
        else:
            # Read-only: the CLI and its commands run git pinned to the repo's
            # real config, never a git dir a build run planted (M3b review I3);
            # if that cannot hold, no git command is auto-allowed.
            git_env, allow_git = await asyncio.to_thread(
                worktrees.readonly_git_env, spec.git_dir, spec.cwd
            )
            # 031 Task 10: a composed agent with no checkout (research): the
            # CLI's own git reads no global or system config either
            if spec.compose_child and spec.git_dir is None:
                git_env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
            # end 031 Task 10
            isolation["env"] = {**isolation["env"], **git_env}
        isolation["env"] = {**isolation["env"], **spec.env}  # P1 Task 1
        # Pair Task 7 fix round 3: a Pair agent's Bash runs in zsh, never
        # macOS /bin/bash 3.2, which misparses a here-document inside
        # "$(...)". The CLI honours CLAUDE_CODE_SHELL when it names an
        # executable bash or zsh.
        if spec.pair is not None and os.access(PAIR_SHELL, os.X_OK):
            isolation["env"]["CLAUDE_CODE_SHELL"] = PAIR_SHELL
        # end Pair Task 7
        # Persona (M3b): role text appended to Claude Code's own prompt,
        # effort, and operator plugins (each becomes --plugin-dir). Every new
        # session gets the claude_code preset: system_prompt=None makes the
        # SDK send `--system-prompt ""`, an EMPTY prompt, which is what M2 and
        # M3a workers ran with (M3b Task 6 review, ruling 3). A resumed
        # pre-M3b session (no stored setup: started by code that sent Claude
        # no persona text) keeps exactly that, so it is not changed mid-way.
        extra: dict[str, Any] = {}
        if not (resume and spec.legacy_setup):
            prompt: dict[str, Any] = {"type": "preset", "preset": "claude_code"}
            if spec.instructions:
                prompt["append"] = spec.instructions
            extra["system_prompt"] = prompt
        if spec.effort:
            extra["effort"] = spec.effort
        # P5a final (ruling R16): the CLI stops the session itself once it has
        # spent this much (an `error_max_budget_usd` result).
        if spec.max_budget_usd is not None:
            extra["max_budget_usd"] = spec.max_budget_usd
        # end P5a final
        # M4 Task 13a: a step run gets exactly one Switchboard server, the
        # in-process `switchboard_worker` (spec §10.2). strict_mcp_config below
        # is unchanged, so with it on only this server loads (repo .mcp.json,
        # user and plugin MCP config stay ignored).
        # P2c Task 2: `request_agent` on the same server.
        # Pair Task 6: and the pair tools of the run's role.
        if spec.routine_tool or spec.helper_tool or spec.pair_role:
            extra["mcp_servers"] = {
                worker_tools.SERVER: worker_tools.build_worker_server(
                    partial(self._routine, spec) if spec.routine_tool else None,
                    partial(self._request_agent, spec) if spec.helper_tool else None,
                    partial(self._pair_tool, spec) if spec.pair_role else None,
                    worker_tools.pair_tools_for(spec.pair_role)
                    if spec.pair_role
                    else (),
                )
            }
        # 031 Task 6: a composed agent's server serves its capability's
        # tools only (B-R8), through the same callback (RunManager.pair_tool)
        if spec.compose is not None:
            extra["mcp_servers"] = {
                worker_tools.SERVER: worker_tools.build_worker_server(
                    None,
                    None,
                    partial(self._pair_tool, spec),
                    compose_tools=worker_tools.compose_tools_for(
                        spec.compose.capability
                    ),
                )
            }
        # end 031 Task 6
        # 091 Task 4: a native session's server carries `park` only
        if spec.native_lane:
            extra["mcp_servers"] = {
                worker_tools.SERVER: worker_tools.build_worker_server(
                    None, park=partial(self._pair_tool, spec, worker_tools.PARK_TOOL)
                )
            }
        # end 091 Task 4
        # end Pair Task 6
        # end P2c Task 2
        # end M4 Task 13a
        # M4S Task 12: with allow_mcp, the worktree's .mcp.json servers load
        # only when each matches its pin (definition, env hash, command and
        # file-argument sha256), passed here by Switchboard itself; the CLI
        # never reads .mcp.json (strict below). McpRefused fails the run
        # (error_kind "mcp") before any client exists, at every open.
        if spec.allow_mcp:
            pins = spec.mcp_pins or mcp_pins.PinSet(repo="", runtime="claude")
            pinned = await asyncio.to_thread(mcp_pins.claude_servers, spec.cwd, pins)
            extra["mcp_servers"] = {**pinned, **extra.get("mcp_servers", {})}
        # end M4S Task 12
        # 049 Task 9: the scope's installs, each verified against its live
        # pin now; a mismatch skips that one server with a run note. A name
        # Switchboard or the repo already serves keeps theirs.
        if spec.installed_mcp:
            loaded = await self._installed_servers(spec)
            extra["mcp_servers"] = {**loaded, **extra.get("mcp_servers", {})}
        # end 049 Task 9
        # 042 Task 3: the graph loaded: one prompt line, and its first build
        # starts now (a graph call waits for it, bounded)
        graph = spec.code_graph is not None and GRAPH_SERVER in (
            extra.get("mcp_servers") or {}
        )
        if graph:
            assert spec.code_graph is not None
            sp = extra.get("system_prompt")
            if isinstance(sp, dict):
                line = graph_prompt_line(spec.code_graph)
                sp["append"] = f"{sp['append']}\n\n{line}" if sp.get("append") else line
            self._graph_warm(spec)
        # end 042 Task 3
        # M4S Task 5: the role's closed list of built-in tools (`--tools`),
        # from the persona snapshot: WebFetch, WebSearch and Task do not exist
        # in the session, whatever the repo's settings allow. MCP tools are
        # not built-ins (strict MCP decides those).
        extra["tools"] = list(
            spec.tools
            or (  # Pair Task 8
                PAIR_AUTHOR_TOOLS
                if spec.pair_role == "author" and spec.capability == "build"
                else profile_for(spec.capability)
            )
        )
        # end M4S Task 5
        # fullaccess: full network, like the operator's own Claude
        if spec.full_access:
            extra["tools"] += [t for t in sorted(WEB_TOOLS) if t not in extra["tools"]]
        # end fullaccess
        # 088 T13: a crew loop never asks in session
        if spec.no_ask:
            extra["tools"] = [t for t in extra["tools"] if t != "AskUserQuestion"]
            extra["disallowed_tools"] = ["AskUserQuestion"]
        # end 088 T13
        # 091 Task 1: a native task gets no list (no `--tools`): every
        # built-in loads, as in the operator's own session
        if spec.native_lane:
            extra.pop("tools", None)
            extra.pop("disallowed_tools", None)
        # end 091 Task 1
        # Connectors Task 5: the servers Switchboard passes; on a connector
        # run none may pose as a claude.ai connector (its tools would read
        # as the connector's).
        own = frozenset(extra.get("mcp_servers") or {})
        if spec.connectors:
            posing = sorted(n for n in own if n.startswith(CLAUDE_PREFIX))
            if posing:
                raise ConnectorsRefused(
                    f"a pinned MCP server is named like a claude.ai connector "
                    f"({', '.join(repr(n[:60]) for n in posing)})",
                    "rename it in the repo's .mcp.json and pin it again, or turn "
                    "connectors off for the repo",
                )
        # end Connectors Task 5
        options = ClaudeAgentOptions(
            cwd=spec.cwd,
            cli_path=self.cli_path,
            **isolation,
            model=spec.model,
            resume=resume,
            # skip permissions: what `--dangerously-skip-permissions` sets;
            # the hook's `ask` still reaches can_use_tool (tests/live pins it)
            permission_mode="bypassPermissions" if spec.skip_permissions else "default",
            # M4S Task 19: no setting source at all (was ["project"]): the
            # checkout's CLAUDE.md, rules, skills and settings (env,
            # permissions, hooks) never load; the repo's instructions arrive
            # as fenced data from a trusted commit instead. Operator plugins
            # below still load. Persona skills are never passed as `skills=`.
            # 088 crew lane fix: a crew loop loads the checkout's own setup
            # (CLAUDE.md, rules, skills), as the operator's `claude --bg` did
            # 091 Task 1: a native task loads the user, project and local setup
            setting_sources=list(NATIVE_LANE_SETTING_SOURCES)
            if spec.native_lane
            else list(CREW_LANE_SETTING_SOURCES)
            if spec.crew_lane
            else list(CLAUDE_SETTING_SOURCES),
            # end 091 Task 1
            # end M4S Task 19
            # M4R final fix R: the empty list is also the CLI's switch for
            # dynamic skill discovery (a `.claude/skills` below the cwd, found
            # once the agent touches a file there): CLI 2.1.285 skips it
            # unless `projectSettings` is an enabled source, so nested skills
            # never load in any session (tests/test_hook_guard_skills.py
            # pins the argv and the CLI's gate). Keep "project" out.
            # end M4R final fix R
            plugins=[{"type": "local", "path": p} for p in spec.plugins],
            # M4S Task 12: strict on every run (was `not spec.allow_mcp`): the
            # CLI loads only `mcp_servers` (the worker server and, with
            # allow_mcp, the pinned repo servers) and ignores .mcp.json,
            # user (~/.claude.json) and plugin MCP servers.
            # Connectors Task 5: but not on a connector run (the CLI drops
            # claude.ai connectors under strict MCP): what loaded is checked
            # right after connect instead (runtimes/connector_session).
            # 091 Task 1: nor on a native task's (the repo's .mcp.json and the
            # user's servers load, as in the operator's own session)
            strict_mcp_config=not spec.connectors and not spec.native_lane,
            # end 091 Task 1
            # end M4S Task 12
            can_use_tool=partial(
                self._can_use_tool, spec, allow_git=allow_git, own_servers=own
            )
            if spec.connectors  # Connectors Task 5 (as `hooks` below)
            else partial(self._can_use_tool, spec, allow_git=allow_git),
            # Connectors Task 5: the servers only on a connector run (every
            # other call, and a patched hook, keeps the pre-connector shape)
            hooks=_capability_hooks(spec, allow_git, own)
            if spec.connectors
            else _capability_hooks(spec, allow_git),
            **extra,
        )
        # The hook's callbacks, when the run needs any (012 hardening: built
        # once; was a rebuild per feature)
        hook_kw: dict[str, Any] = {}
        # 031 Task 5: a composed agent's hook records its publish refusals
        # agents gh: and a gh run's (Core publishes)
        if spec.compose_child or spec.gh is not None:
            hook_kw["publish_refused"] = partial(self._publish_refused, spec)
        # end 031 Task 5
        # 088 crew lane fix: a crew loop's hook records its own writes
        if spec.crew_lane:
            hook_kw["crew_wrote"] = partial(self._crew_wrote, spec)
        # end 088 crew lane fix
        # 091 Task 3: a native session's hook scans its pushes and records
        # its own publishes
        if spec.native_lane:
            hook_kw["native_scan"] = partial(self._native_scan, spec)
            hook_kw["native_wrote"] = partial(self._native_wrote, spec)
        # end 091 Task 3
        # 042 Task 3: and a graph run's hook refreshes the graph first
        if graph:
            hook_kw["graph_fresh"] = partial(self._graph_fresh, spec)
        # end 042 Task 3
        # 012 hardening: and an sb-tool run's hook answers the line itself
        if spec.sb_tool:
            hook_kw["sb_tool"] = partial(self._sb_tool, spec)
        # end 012 hardening
        if hook_kw:
            options.hooks = _capability_hooks(spec, allow_git, own, **hook_kw)
        # skip permissions: the SDK warns that bypassPermissions shadows
        # can_use_tool; the hook's `ask` still reaches it (tests/live)
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message=BYPASS_SHADOWING, category=CanUseToolShadowedWarning
            )
            client = self.client_factory(options=options)
            await client.connect()
        # end skip permissions
        # M4R final fix S-B: the group the CLI leads, read once it is up.
        pgid: int | None = None
        if self.own_session:
            pid = cli_pid(client)
            pgid = leader_pgid(pid)
            if pgid is None and pid is not None:
                log.warning(
                    "run %s: the Claude CLI (pid %s) does not lead its own process"
                    " group; what it spawns is not stopped with its session",
                    spec.run_id,
                    pid,
                )
        # end M4R final fix S-B
        # Connectors Task 5: Switchboard's servers and the run's connectors
        # only; anything else ends the session before its first turn (the
        # run fails `mcp`). Unlisted claude.ai connectors are switched off.
        if spec.connectors:

            async def end() -> None:
                with contextlib.suppress(Exception):
                    await client.disconnect()
                if pgid is not None:
                    await end_group(pgid, self.group_grace)

            try:
                await check_servers(client, own=own, connectors=spec.connectors)
            except ConnectorsRefused:
                await end()
                raise
            except asyncio.CancelledError:
                await end()
                raise
            except Exception as exc:
                await end()
                raise ConnectorsRefused(
                    f"the connector check failed ({type(exc).__name__})",
                    "start the run again; if it repeats, turn connectors off",
                ) from exc
        # end Connectors Task 5
        # M4R Task 2: one per connection. 030: made here, so the background
        # window call reaches it too.
        signals = ConnectionSignals(spec.run_id)
        pump = asyncio.create_task(self._pump(spec.run_id, client, signals))
        window = asyncio.create_task(_learn_window(client, signals))  # 030
        self._sessions[spec.run_id] = _Session(
            client=client, pump=pump, pgid=pgid, window=window
        )

    async def _pump(self, run_id: str, client: Any, signals: ConnectionSignals) -> None:
        assert self.callbacks
        cb = self.callbacks
        try:
            async for msg in client.receive_messages():
                # Tool-only turns carry no text; any message proves liveness.
                await cb.activity(run_id)
                # M4R Task 2: tool closes, usage (before turn_finished/failed),
                # a reset, a rate limit (runtimes/claude_signals); never raises.
                await signals.observe(cb, msg)
                # end M4R Task 2
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    if sid := msg.data.get("session_id"):
                        self._live_session_ids[run_id] = str(sid)  # Pair Task 7
                        await cb.session_started(run_id, sid)
                elif isinstance(msg, AssistantMessage):
                    text = "".join(
                        b.text for b in msg.content if isinstance(b, TextBlock)
                    )
                    if text:
                        await cb.message(run_id, text)
                    for block in msg.content:
                        if isinstance(block, ToolUseBlock):
                            await self._report_tool(cb, run_id, block)
                            await signals.opened(cb, block)  # M4R Task 2
                elif isinstance(msg, ResultMessage):
                    self._live_session_ids[run_id] = msg.session_id  # Pair Task 7
                    await cb.session_started(run_id, msg.session_id)
                    # 059 agents unblock: the interrupted turn's own result
                    s = self._sessions.get(run_id)
                    if (
                        msg.is_error
                        and s is not None
                        and s.client is client
                        and s.interrupting
                    ):
                        s.interrupting = False
                        if not s.followed:  # nothing queued: the turn ended
                            await cb.turn_finished(run_id, "")
                        s.followed = False
                        continue
                    if s is not None and s.client is client and not msg.is_error:
                        s.interrupting = s.followed = False  # nothing was cut
                    # end 059 agents unblock
                    if msg.is_error:
                        await cb.failed(run_id, _error_kind(msg), msg.result or "")
                    else:
                        await cb.turn_finished(run_id, msg.result or "")
            # The stream ended (CLI exited): the session is gone; the next
            # send reopens it by session id.
            # M4R final fix S-B: and what the CLI left behind ends with it.
            await self._stream_ended(self._drop(run_id, client), client)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            dropped = self._drop(run_id, client)
            with contextlib.suppress(Exception):
                await client.disconnect()
            if dropped is not None:  # M4R final fix S-B: reaped just above
                await self._end_group(dropped)
            # 059 agents unblock: a session closed or replaced already (a
            # crash retry closes it from inside this pump, then resumes) is
            # not the run's any more: its stream's error fails nothing
            if dropped is None:
                log.warning("run %s: a closed session's stream ended: %r", run_id, exc)
                return
            # end 059 agents unblock
            await cb.failed(run_id, "crash", repr(exc))

    @staticmethod
    async def _report_tool(cb: Any, run_id: str, block: ToolUseBlock) -> None:
        """Activity reporting must never break the agent's stream."""
        try:
            await cb.tool_use(run_id, block.name, block.input, tool_id=block.id)
        except Exception:
            log.exception("could not record a tool call for %s", run_id)

    async def _ask(
        self, spec: RunSpec, kind: str, body: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Ask the operator; None means the run stopped while we waited."""
        assert self.callbacks
        try:
            return await self.callbacks.question(spec.run_id, kind, body)
        except RunClosed:
            return None
        except asyncio.CancelledError:
            # RunManager cancels the question waiter when the run stops or fails;
            # that is not a cancellation of this task, so answer with a deny
            # instead of tearing down the SDK's control-request handler. A real
            # cancellation of this task must still propagate.
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return None

    # M4 Task 13a
    async def _routine(self, spec: RunSpec, body: dict[str, Any]) -> str:
        """The `ask_orchestrator` handler: a routine question through Core
        (`RunManager.question`); the answer's text, or STOPPED."""
        answer = await self._ask(spec, "routine", body)
        if answer is None:
            return worker_tools.STOPPED
        return str(answer.get("text", ""))

    # end M4 Task 13a

    # P2c Task 2
    async def _request_agent(self, spec: RunSpec, kind: str, brief: str) -> str:
        """The `request_agent` handler: Core decides (`RunManager.request_agent`);
        its text, or STOPPED when the run stopped while it waited."""
        assert self.callbacks
        try:
            return await self.callbacks.request_agent(spec.run_id, kind, brief)
        except RunClosed:
            return worker_tools.STOPPED
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return worker_tools.STOPPED

    # end P2c Task 2

    # Pair Task 6
    async def _pair_tool(self, spec: RunSpec, name: str, body: dict[str, Any]) -> str:
        """A pair tool call: Core answers (`RunManager.pair_tool`); STOPPED
        when the run stopped while it waited."""
        assert self.callbacks
        try:
            return await self.callbacks.pair_tool(spec.run_id, name, body)
        except RunClosed:
            return worker_tools.STOPPED
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return worker_tools.STOPPED

    # end Pair Task 6

    # yolo mode
    def _unsandboxed(self) -> frozenset[str] | None:
        """What would run outside the Bash sandbox: its excluded programs;
        None when there is no sandbox (no grant then covers a command)."""
        if self.sandbox is None or not self.sandbox.enabled:
            return None
        return excluded_programs(self.sandbox.excluded_commands)

    def _granted(self, spec: RunSpec) -> Callable[[str], str | None] | None:
        """Core's permission grants for this run (RunManager.permission_grant),
        or None when the callbacks have none (tests, the probe's fakes)."""
        lookup = getattr(self.callbacks, "permission_grant", None)
        if lookup is None:
            return None

        def granted(kind: str) -> str | None:
            try:
                return lookup(spec.run_id, kind)
            except Exception:  # fail closed: ask the operator
                log.exception("permission grants of %s unreadable", spec.run_id)
                return None

        return granted

    async def _audit_grant(
        self, spec: RunSpec, reason: str, tool_name: str, tool_input: dict[str, Any]
    ) -> None:
        """`permission.auto_allowed` (RunManager.permission_auto_allowed)."""
        record = getattr(self.callbacks, "permission_auto_allowed", None)
        if record is None:
            return
        try:
            await record(
                spec.run_id, reason.removeprefix(GRANT_ALLOWED), tool_name, tool_input
            )
        except Exception:
            log.exception("could not audit a granted call of %s", spec.run_id)

    # end yolo mode

    # Pair Task 7
    async def _push_scan(self, spec: RunSpec) -> str | None:
        """Core's scan of what the push would upload (RunManager.
        pair_push_scan): the deny reason, or None to allow. Fails closed."""
        try:
            assert self.callbacks is not None
            return await self.callbacks.pair_push_scan(spec.run_id)
        except Exception:
            log.exception("push scan of %s failed", spec.run_id)
            return "git push denied: Core could not scan what it would upload"

    # end Pair Task 7

    # agents push
    async def _agent_push(self, spec: RunSpec, tool_input: dict[str, Any]) -> str:
        """RunManager.agent_push: Core's push of the agent's branch, and
        what the agent is told. Fails closed (nothing pushed)."""
        try:
            assert self.callbacks is not None
            command = str(tool_input.get("command") or "")
            return await self.callbacks.agent_push(spec.run_id, command)
        except Exception:
            log.exception("agent push of %s failed", spec.run_id)
            return "not pushed: Core could not push your branch; report it"

    # end agents push

    # 012
    async def _sb_tool(self, spec: RunSpec, tool_input: dict[str, Any]) -> str:
        """RunManager.sb_tool: Core's answer to an sb-tool line. Fails
        closed: any error is the gateway's `unavailable` answer."""
        from switchboard.gateway import registry

        try:
            assert self.callbacks is not None
            command = str(tool_input.get("command") or "")
            return await self.callbacks.sb_tool(spec.run_id, command)
        except Exception:
            log.exception("sb-tool call of %s failed", spec.run_id)
            return registry.error_answer(
                registry.GatewayError("unavailable", "the tool gateway failed; go on")
            )

    # end 012

    # 031 Task 5
    async def _publish_refused(self, spec: RunSpec, tool_input: dict[str, Any]) -> None:
        """`run.runtime.publish_refused` on the run's timeline; Core records
        `compose.publish_refused` on the parent (RunManager). Never raises."""
        try:
            assert self.callbacks is not None
            command = str(tool_input.get("command") or "")[:200]
            await self.callbacks.record_runtime_event(
                spec.run_id, "run.runtime.publish_refused", {"command": command}
            )
        except Exception:
            log.exception("could not record the publish refusal of %s", spec.run_id)

    # end 031 Task 5

    # 088 crew lane fix
    async def _crew_wrote(self, spec: RunSpec, tool_input: dict[str, Any]) -> None:
        """`run.runtime.gh_write` (lane crew) for a crew loop's own push or gh
        write (088 §7: recorded, not denied). Never raises."""
        from switchboard.core import agent_gh

        try:
            assert self.callbacks is not None
            command = str(tool_input.get("command") or "")[:200]
            await self.callbacks.record_runtime_event(
                spec.run_id, agent_gh.WRITE_EVENT,
                {"lane": "crew", "what": "crew lane write", "command": command},
            )  # fmt: skip
        except Exception:
            log.exception("could not record the crew write of %s", spec.run_id)

    # end 088 crew lane fix

    # 091 Task 3
    async def _native_scan(
        self, spec: RunSpec, tool_input: dict[str, Any]
    ) -> str | None:
        """RunManager.native_push_scan: the deny reason, or None to allow.
        Fails closed."""
        try:
            assert self.callbacks is not None
            command = str(tool_input.get("command") or "")
            return await self.callbacks.native_push_scan(spec.run_id, command)
        except Exception:
            log.exception("native push scan of %s failed", spec.run_id)
            return "native floor: Core could not scan what the push would send"

    async def _native_wrote(self, spec: RunSpec, tool_input: dict[str, Any]) -> None:
        """`run.runtime.gh_write` (lane native) for a native session's own
        publish; Core records `native.wrote` on the task (the branches a push
        sent come from its result: RunManager, `native.pushed`). Never
        raises."""
        from switchboard.core import agent_gh

        try:
            assert self.callbacks is not None
            line = str(tool_input.get("command") or "")
            await self.callbacks.record_runtime_event(
                spec.run_id, agent_gh.WRITE_EVENT,
                {"lane": "native", "what": "native lane write",
                 "command": line[:200]},
            )  # fmt: skip
        except Exception:
            log.exception("could not record the native write of %s", spec.run_id)

    # end 091 Task 3

    # agents gh
    async def _gh_write_check(
        self, spec: RunSpec, tool_input: dict[str, Any]
    ) -> str | None:
        """RunManager.gh_write_check: the deny reason, or None to allow.
        Fails closed."""
        try:
            assert self.callbacks is not None
            command = str(tool_input.get("command") or "")
            return await self.callbacks.gh_write_check(spec.run_id, command)
        except Exception:
            log.exception("gh write check of %s failed", spec.run_id)
            return "gh write denied: Core could not confirm it; try again"

    # end agents gh

    # 042 Task 3
    async def _graph_fresh(self, spec: RunSpec) -> Any:
        assert self.callbacks is not None
        return await self.callbacks.code_graph_fresh(spec.run_id)

    def _graph_warm(self, spec: RunSpec) -> None:
        """The first build, in the background (a reference is kept)."""
        tasks = self.__dict__.setdefault("_graph_tasks", set())
        task = asyncio.ensure_future(self._graph_fresh(spec))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    # end 042 Task 3

    # 049 Task 9
    async def _installed_servers(self, spec: RunSpec) -> dict[str, dict[str, Any]]:
        from switchboard.core import mcp_installs

        ok, refused = await asyncio.to_thread(
            mcp_installs._check_loads,
            spec.installed_pins,
            [(x.server, x) for x in spec.installed_mcp],
        )
        # 042 Task 3: the graph is quiet either way (never a failed run)
        if spec.code_graph is not None:
            graph = [x for x in spec.installed_mcp if x.install_id == GRAPH_SERVER]
            lost = [what for x, what in refused if x.install_id == GRAPH_SERVER]
            refused = [(x, w) for x, w in refused if x.install_id != GRAPH_SERVER]
            if graph:
                kind, data = (
                    ("run.runtime.code_graph_unavailable",
                     {"reason": lost[0][:300], "fix": GRAPH_FIX})
                    if lost
                    else ("run.runtime.code_graph_loaded", {})
                )  # fmt: skip
                try:
                    assert self.callbacks is not None
                    await self.callbacks.record_runtime_event(spec.run_id, kind, data)
                except Exception:
                    log.exception("could not note the code graph of %s", spec.run_id)
        # end 042 Task 3
        for x, what in refused:
            try:
                assert self.callbacks is not None
                await self.callbacks.record_runtime_event(
                    spec.run_id, "run.runtime.mcp_install_refused",
                    {"name": x.server.name, "reason": what,
                     "fix": mcp_installs.FIX},
                )  # fmt: skip
            except Exception:
                log.exception("could not note the refused install of %s", spec.run_id)
        return {d.name: mcp_pins.to_sdk(d) for d, _ in ok}

    # end 049 Task 9

    async def _can_use_tool(
        self,
        spec: RunSpec,
        tool_name: str,
        tool_input: dict[str, Any],
        context: ToolPermissionContext,
        *,
        allow_git: bool = True,
        own_servers: frozenset[str] = frozenset(),  # Connectors Task 5
    ) -> PermissionResultAllow | PermissionResultDeny:
        # P5a final (ruling R15): a Scout run never asks the operator anything;
        # `decide` denies what its web-only profile lacks.
        # Pair Task 7: nor does a Pair agent (`decide` denies it).
        if (
            tool_name == "AskUserQuestion"
            and not WEB_TOOLS & set(spec.tools)
            and spec.pair is None  # Pair Task 7
            and not spec.compose_child  # 031 Task 6: `decide` denies it (F11)
            and not spec.study  # 032 Task 3: `decide` denies it
        ):
            answer = await self._ask(
                spec, "decision", {"questions": tool_input.get("questions", [])}
            )
            if answer is None:
                return _stopped()
            # Pair Task 14: a repeated decision is denied with the stuck text.
            if isinstance(answer.get("deny"), str):
                return PermissionResultDeny(message=answer["deny"])
            # end Pair Task 14
            return PermissionResultAllow(
                updated_input={**tool_input, "answers": answer.get("answers", {})}
            )
        decision = decide(
            tool_name,
            tool_input,
            spec.cwd,
            spec.auto_allow_commands,
            spec.capability,
            allow_git=allow_git,
            worker_tool=spec.routine_tool,  # M4 Task 13a
            allowed_tools=tuple(spec.tools),  # P5a Task 5
            helper_tool=spec.helper_tool,  # P2c Task 2
            helper=spec.helper,  # P2c Task 3 fix round 1
            pair_tools=_pair_ids(spec),  # Pair Task 6
            granted=self._granted(spec),  # yolo mode
            unsandboxed=self._unsandboxed(),  # yolo mode
            yolo=spec.yolo,  # Pair Task 20
            # Pair Task 7
            pair=spec.pair,
            scratch=_scratch(
                spec, self._live_session_ids.get(spec.run_id) or spec.session_id
            ),
            # end Pair Task 7
            # Connectors Task 5
            connectors=spec.connectors,
            connector_read_tools=spec.connector_read_tools,
            own_servers=own_servers,
            # end Connectors Task 5
            compose_child=spec.compose_child,  # 031 Task 5
            full_access=spec.full_access,  # fullaccess
            skip_permissions=spec.skip_permissions,  # skip permissions
            gh=spec.gh,  # agents gh
            pair_role=spec.pair_role,  # agents gh: no Pair run's verdict changes
            installed_read=_installed_read(spec),  # 049 Task 9
            code_graph=spec.code_graph,  # 042 Task 3
            agents_push=spec.agents_push,  # agents push
            study=spec.study,  # 032 Task 3
            sb_tool=spec.sb_tool,  # 012
            crew_lane=spec.crew_lane,  # 088 crew lane fix
            native_lane=spec.native_lane,  # 091 Task 1
            native_default_branch=spec.native_default_branch,  # 091 Task 3
        )
        # 031 Task 5: a call the hook let through (it never reaches both)
        if decision.kind == "deny" and decision.reason in (
            AGENTS_NEVER_PUBLISH,
            CORE_PUBLISHES,  # agents gh
        ):
            await self._publish_refused(spec, tool_input)
        # end 031 Task 5
        # agents gh: Core confirms an allowed gh write first (the thread or
        # run is the task's own PR's); never the operator's question
        if decision.kind == "allow" and decision.reason == GH_WRITE:
            refused = await self._gh_write_check(spec, tool_input)
            if refused:
                return PermissionResultDeny(message=refused)
            return PermissionResultAllow()
        # end agents gh
        # agents push: Core performs the agent's own-branch push (its checks
        # and scan, its credentials); the agent's command never runs and its
        # answer is Core's result
        if decision.kind == "allow" and decision.reason == AGENT_PUSH:
            return PermissionResultDeny(
                message=await self._agent_push(spec, tool_input)
            )
        # end agents push
        # 012: Core runs the sb-tool call on the host (its credentials, its
        # policy, its audit); the agent's line never runs and its answer is
        # Core's (the agents-push shape)
        if decision.kind == "allow" and decision.reason == SB_TOOL:
            return PermissionResultDeny(message=await self._sb_tool(spec, tool_input))
        # end 012
        # Pair Task 7: the scan before every allowed push (spec §4.3).
        if decision.kind == "allow" and decision.reason == PAIR_PUSH:
            refused = await self._push_scan(spec)
            if refused:
                return PermissionResultDeny(message=refused)
            return PermissionResultAllow()
        # end Pair Task 7
        # yolo mode: Core's audit trail, one event per call a grant answered
        # (here, where the question would have been raised).
        if decision.kind == "allow" and decision.reason.startswith(GRANT_ALLOWED):
            await self._audit_grant(spec, decision.reason, tool_name, tool_input)
        # end yolo mode
        if decision.kind == "allow":
            return PermissionResultAllow()
        if decision.kind == "deny":
            return PermissionResultDeny(message=decision.reason)
        answer = await self._ask(
            spec,
            "permission",
            {"tool": tool_name, "input": tool_input, "title": context.title},
        )
        if answer is None:
            return _stopped()
        if answer.get("allow"):
            return PermissionResultAllow()
        return PermissionResultDeny(message=answer.get("message", "Denied by operator"))


# 042 Task 3
GRAPH_SERVER = "code_graph"
GRAPH_PREFIX = "mcp__code_graph__"
GRAPH_FIX = "run `switchboard doctor` (its `code graph` line says what is missing)"


def graph_prompt_line(worktree: Path) -> str:
    """The one line a run with the graph gets (addendum A9)."""
    return (
        "A code graph of this checkout is served by the `code_graph` MCP tools "
        "(query_graph, get_node, get_neighbors, get_community, god_nodes, "
        f'graph_stats, shortest_path). Pass project_path "{worktree}" on every '
        "call. Use it before wide greps."
    )


# end 042 Task 3


# 049 Task 9
def _installed_read(spec: RunSpec) -> frozenset[str]:
    return frozenset(
        f"mcp__{x.server.name}__{t}" for x in spec.installed_mcp for t in x.read_only
    )


# end 049 Task 9
