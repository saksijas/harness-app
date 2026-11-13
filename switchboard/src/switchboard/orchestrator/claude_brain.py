"""The orchestrator's model session: one ClaudeSDKClient, closed tool list."""

import asyncio
import copy  # M4S final fix C
import logging
import re
import warnings
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    CanUseToolShadowedWarning,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    HookMatcher,  # skip permissions
    McpSdkServerConfig,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    ToolPermissionContext,
)

from switchboard.activity import summarize_tool
from switchboard.config import ConnectorsSettings, RepoConfig, SandboxConfig
from switchboard.core import connector_approvals  # Connectors Task 4
from switchboard.core.account_health import LOGIN_REFUSED_TEXT  # 084
from switchboard.core.mcp_pins import to_sdk  # 049 Task 8
from switchboard.orchestrator import operator_ask  # 031 Task 4
from switchboard.orchestrator import policy as orch_policy  # Connectors Task 4
from switchboard.orchestrator.agent import (
    BrainReply,
    WakeContext,  # 031 Task 4
)
from switchboard.orchestrator.policy import (
    MCP_PREFIX,
    READ_ONLY_TOOLS,
    SERVER_NAME,
    orchestrator_allows,
    session_tools,  # M4S final fix C
)
from switchboard.orchestrator.prompt import session_system_prompt  # M4S fix C

# Connectors Task 4
from switchboard.runtimes import connectors as connector_rules
from switchboard.runtimes.connector_session import ConnectorsRefused, check_servers

# end Connectors Task 4
from switchboard.runtimes.egress import EgressPlan  # M4S Task 11
from switchboard.runtimes.home_confine import HomeConfinement
from switchboard.runtimes.sandbox import isolation_options

log = logging.getLogger(__name__)

DENIED = (
    "The orchestrator may only read configured repos (absolute paths) and use "
    "its switchboard tools."
)
# Connectors Task 4
CONNECTOR_DENIED = (
    "The operator did not allow this connector write (denied, or no answer in "
    "time). Do not retry it unless the operator asks you to."
)
REFUSED_EVENT = "orchestrator.connectors_refused"
# 031 Task 4: the non-user wakes that load connectors (reads recorded, a
# write waits for the operator's tap); orchestrator first: a question's too
_CONNECTOR_WAKES = (orch_policy.TASK_WAKE, orch_policy.ROUTINE_WAKE)
# end Connectors Task 4

# The SDK warns at connect() that allowed_tools entries skip can_use_tool. For
# our own MCP tools that is intended; the pattern matches only a warning that
# names nothing but switchboard tools, so any other shadowing still surfaces.
_P = re.escape(MCP_PREFIX)
_INTENDED_SHADOWING = rf"can_use_tool will not be invoked for: {_P}\w+(, {_P}\w+)*\. "
# skip permissions: under bypassPermissions the SDK warns that can_use_tool
# is never called; a PreToolUse `ask` still calls it (tests/live pins it).
BYPASS_SHADOWING = (
    "can_use_tool will not be invoked: permission_mode 'bypassPermissions'"
)
# end skip permissions


# Private SDK attributes from a ClaudeSDKClient to its CLI process; see
# _cli_process. `switchboard doctor` checks them via sdk_process_canary().
CLI_PROCESS_PATH = ("_transport", "_process")


def _cli_process(client: Any) -> Any:
    """The CLI subprocess behind a ClaudeSDKClient, or None.

    Reaches into SDK internals (claude-agent-sdk 0.2.162):
    ClaudeSDKClient._transport is the SubprocessCLITransport while connected
    (set in connect, cleared by disconnect), and its _process is the anyio
    Process of the CLI (or of worker_cli, i.e. sudo, which relays SIGTERM to
    the CLI). Kept in this one helper so an SDK upgrade breaks one place; a
    missing attribute means there is nothing we can reach, not an error.
    """
    obj = client
    for name in CLI_PROCESS_PATH:
        obj = getattr(obj, name, None)
    return obj


def sdk_process_canary() -> str | None:
    """None if this SDK still has the attributes _cli_process walks, else why not.

    Both attributes are set in the owners' __init__ (to None until connect), so
    fresh, unconnected instances show whether an SDK upgrade renamed them.
    """
    try:
        from claude_agent_sdk._internal.transport.subprocess_cli import (
            SubprocessCLITransport,
        )

        owners = (
            ClaudeSDKClient(),
            SubprocessCLITransport(prompt="", options=ClaudeAgentOptions()),
        )
    except Exception as exc:
        return f"cannot inspect the SDK: {exc!r}"
    for owner, name in zip(owners, CLI_PROCESS_PATH, strict=True):
        if not hasattr(owner, name):
            return f"{type(owner).__name__}.{name} no longer exists"
    return None


# plan-approval wake tools
class McpNotReady(RuntimeError):
    """Switchboard's own MCP server did not list a session's tools in time:
    the session closes before its first turn."""


def _missing_tools(status: Any, want: set[str]) -> list[str]:
    """The names of `want` that Switchboard's server does not list as a
    `connected` server in a `get_mcp_status()` reply (each, if it is not
    connected or the reply cannot be read). The CLI may list a tool by its
    short or its mcp__switchboard__ name."""
    servers = status.get("mcpServers") if isinstance(status, dict) else None
    for server in servers if isinstance(servers, list) else ():
        if not isinstance(server, dict) or server.get("name") != SERVER_NAME:
            continue
        if server.get("status") != "connected":
            break
        tools = server.get("tools")
        listed = {
            str(t.get("name", "")).removeprefix(MCP_PREFIX)
            for t in (tools if isinstance(tools, list) else ())
            if isinstance(t, dict)
        }
        return sorted(want - listed)
    return sorted(want)


def _shown(names: Sequence[str], most: int = 5) -> str:
    more = len(names) - most
    return ", ".join(names[:most]) + (f" and {more} more" if more > 0 else "")


# end plan-approval wake tools


async def _kill_cli(process: Any, grace: float) -> None:
    """SIGTERM, then SIGKILL, a CLI process that is still running."""
    if process is None or process.returncode is not None:
        return
    for name, send in (("SIGTERM", process.terminate), ("SIGKILL", process.kill)):
        try:
            send()
        except ProcessLookupError:
            return
        except OSError:
            log.exception("could not send %s to the orchestrator CLI", name)
            continue
        try:
            async with asyncio.timeout(grace):
                await process.wait()
            log.warning("orchestrator CLI stopped with %s", name)
            return
        except TimeoutError:
            continue
    log.error("orchestrator CLI did not exit after SIGKILL")


class ClaudeBrain:
    # Close budget: interrupt + disconnect + 2 * kill_grace must stay below
    # agent.CLOSE_TIMEOUT_SECONDS, or the orchestrator's own timeout cancels
    # close() before the kill step runs.
    interrupt_timeout = 5.0
    disconnect_timeout = 15.0
    kill_grace = 3.0
    # plan-approval wake tools: how long `open` waits, and how often it
    # reads the MCP status, for Switchboard's server to list this session's
    # tools before the first prompt
    mcp_ready_timeout = 20.0
    mcp_ready_poll = 0.2

    def __init__(
        self,
        *,
        model: str,
        config_dir: Path,
        cwd: Path,
        server: McpSdkServerConfig,
        allowed_tools: list[str],
        repos: list[RepoConfig],
        cli_path: Path | None = None,
        sandbox: SandboxConfig | None = None,
        client_factory: Callable[..., Any] = ClaudeSDKClient,
        on_tool: Callable[[str, str, bool], None] | None = None,
        # M3c Task 8: besides its own config dir, paths sandboxed commands may
        # not read (every account dir, the gh config dir).
        deny_read: Sequence[Path] = (),
        home_policy: Callable[[], HomeConfinement | None] | None = None,
        # M4S Task 11: the read-only egress (`sb-ro` on a server, through
        # the same worker-cli hop as workers); None: the pre-M4S options.
        egress: EgressPlan | None = None,
        # M4S Task 19: the account's own model_key_env (doctor WARNs).
        keep_env: Sequence[str] = (),
        # attachments Task 3: the chat's attachments, Read-only (policy).
        attachments_dir: Path | None = None,
        # Connectors Task 4: the subscription connectors of the user's own
        # session (None or an empty `claude` list: none), the operator's
        # approvals of their writes (core/connector_approvals), the egress of
        # every other session (None: `egress`) and the readiness check of a
        # connector session's namespace (runtimes/egress.check_ready).
        connectors: ConnectorsSettings | None = None,
        approvals: Any = None,
        egress_ro: EgressPlan | None = None,
        egress_check: Callable[[EgressPlan], None] | None = None,
        # end Connectors Task 4
        # fullaccess: the operator's own session also reads the config, the
        # worktrees and the logs (orchestrator/policy.operator_read_roots),
        # never `read_denied`
        # (a callable: read at each call, so a repo added later is in)
        operator_read_roots: Sequence[Path] | Callable[[], Sequence[Path]] = (),
        read_denied: Sequence[Path] = (),
        # 031 Task 10: compose.enabled: the chat's prompt carries the
        # composition rules (copies for other wakes keep it)
        compose: bool = False,
        # skip permissions: switchboard.yaml `skip_permissions`: the session
        # starts in bypassPermissions; reads go anywhere, a connector write
        # still asks (or runs on the operator's own message)
        skip_permissions: bool = False,
        # 049 Task 8: the `@orchestrator` installs, read and verified at each
        # open (mcp_installs.load); None: none.
        installed: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self.skip_permissions = skip_permissions  # skip permissions
        self.installed = installed  # 049 Task 8
        self._installed: list[Any] = []  # 049 Task 8: this session's
        self.read_roots = (attachments_dir,) if attachments_dir else ()
        self.operator_read_roots = operator_read_roots  # fullaccess
        self.read_denied = tuple(read_denied)  # fullaccess
        # Connectors Task 4
        self.connectors = connectors
        self.approvals = approvals
        self.egress_ro = egress_ro
        self.egress_check = egress_check
        # end Connectors Task 4
        self.keep_env = tuple(keep_env)  # M4S Task 19
        self.deny_read = list(deny_read)  # M3c Task 8
        self.egress = egress  # M4S Task 11
        self.model = model
        self.config_dir = config_dir
        self.cwd = cwd
        self.server = server
        self.allowed_tools = allowed_tools
        self.repos = repos
        self.cli_path = cli_path
        self.sandbox = sandbox
        self.client_factory = client_factory
        # (tool name, summary, allowed) for each built-in tool call (the MCP
        # tools record themselves in OrchestratorTools).
        self.on_tool = on_tool
        # M3c Task 11: laptop-mode $HOME read confinement (as for workers).
        self.home_policy = home_policy
        self._client: Any = None
        # M4S final fix C: None for the user's own session; else the kind of
        # the one non-user wake this brain's session serves (`ephemeral`).
        self.session_kind: str | None = None
        # 031 Task 4: the Orchestrator's shared wake (agent.Orchestrator sets
        # it; `ephemeral` copies share it): a connector write on the
        # operator's own message runs and is audited (operator_ask, F7).
        self.wake: WakeContext = WakeContext()
        # end 031 Task 4
        self.compose = compose  # 031 Task 10
        # 048 Task 2: set by the Orchestrator around one turn (an
        # agent_sessions.Recorder); None records nothing.
        self.recorder: Any = None
        # 057 D5: a routine task wake's session: no connectors, no
        # `@orchestrator` installs, the read-only egress (`ephemeral`)
        self.slim = False

    # fullaccess
    def _operator_roots(self) -> tuple[Path, ...]:
        roots = self.operator_read_roots
        return tuple(roots() if callable(roots) else roots)

    # end fullaccess

    def use_account(self, config_dir: Path, keep_env: Sequence[str] = ()) -> None:
        """Orchestrator failover: the account the next session opens on (an
        open session keeps the account it started on)."""
        self.config_dir = config_dir
        self.keep_env = tuple(keep_env)

    # M4S final fix C
    def ephemeral(
        self, kind: str, *, model: str | None = None, slim: bool = False
    ) -> "ClaudeBrain":
        """A brain for one non-user wake of `kind`: the same account,
        sandbox, egress and repos, its own client (the user's stays
        connected; the conversation is never shared), shown only
        `policy.session_tools(kind)` and, for a routine question, its own
        system prompt. The Orchestrator opens it fresh and closes it after
        the wake."""
        twin = copy.copy(self)
        twin._client = None
        twin._installed = []  # 049 Task 8: its own open loads them
        twin.session_kind = kind
        # 057 D5, D6: a routine task wake's model and slim session
        twin.model = model or self.model
        twin.slim = slim
        # Connectors Task 4: no connector, and the read-only egress
        # 031 Task 4: but an agent (task-event) wake loads them, so it keeps
        # the user egress (sb-mcp on a server reaches the connector hosts).
        # orchestrator first: so does a question's wake (connector reads)
        keeps = kind in _CONNECTOR_WAKES and twin.connectors_on()
        if self.egress_ro is not None and not keeps:
            twin.egress = self.egress_ro
        # end Connectors Task 4
        return twin

    # 031 Task 7
    def fresh_user(self) -> "ClaudeBrain":
        """A brain for one fresh user session (F6, B-R12): a user session
        (`session_kind` None) as the chat's, so its connectors, the user
        egress (never `egress_ro`) and every tool, but its own client: the
        chat session stays as it is. It shares the WakeContext. The
        Orchestrator opens it with no session id and closes it after the
        wake."""
        twin = copy.copy(self)
        twin._client = None
        twin._installed = []  # 049 Task 8
        twin.session_kind = None
        twin.slim = False  # 057: a user session is never slim
        twin.egress = self.egress
        return twin

    # end 031 Task 7

    # Connectors Task 4
    def connectors_on(self) -> bool:
        """This session loads connectors: the user's own (031 Task 4: or an
        agent wake's, F7), with a connector listed and a way to ask the
        operator about writes."""
        return (
            not self.slim  # 057 D5
            and self.session_kind in (None, *_CONNECTOR_WAKES)  # 031 Task 4
            and self.connectors is not None
            and self.connectors.on("claude")
            and self.approvals is not None
        )

    # end Connectors Task 4

    def _visible(self) -> list[str]:
        """The switchboard MCP tools this session is shown."""
        if self.session_kind is None:
            return list(self.allowed_tools)
        names = set(session_tools(self.session_kind))
        return [t for t in self.allowed_tools if t.removeprefix(MCP_PREFIX) in names]

    # end M4S final fix C

    def options(self, session_id: str | None) -> ClaudeAgentOptions:
        visible = self._visible()  # M4S final fix C
        on = self.connectors_on()  # Connectors Task 4
        names = self.connectors.claude if on and self.connectors else []
        return ClaudeAgentOptions(
            model=self.model,
            cwd=self.cwd,
            # Same wrapper as workers: the account's config dir belongs to
            # worker_user, and the orchestrator never runs as the daemon user.
            cli_path=self.cli_path,
            # env (account, blanked bot token) and the bash sandbox, built the
            # same way as for workers. No git_dir: the orchestrator writes nothing.
            # The sandbox denies reading its own config dir (it has no Bash
            # today; defence in depth if a sandboxed tool is ever added).
            **isolation_options(
                self.config_dir,
                self.sandbox,
                deny_read=self.deny_read,  # M3c Task 8
                home=self.home_policy() if self.home_policy else None,  # M3c Task 11
                # M4S Task 11: SB_EGRESS_NS=sb-ro on a server; no sandbox
                # domains (it has no Bash: plan, spec points 2).
                egress=self.egress,
                keep_env=self.keep_env,  # M4S Task 19
            ),
            # Constant for a given config, so the prompt prefix caches.
            # M4S final fix C: a routine question's session has its own.
            system_prompt=session_system_prompt(
                self.session_kind, self.repos, names,  # Connectors Task 4
                compose=self.compose,  # 031 Task 10
            ),
            # The only built-in tools that exist in this session.
            tools=list(READ_ONLY_TOOLS),
            # Only the MCP tools skip can_use_tool: an allowed_tools entry is
            # approved before the callback runs, so Read/Glob/Grep stay out.
            allowed_tools=visible,  # M4S final fix C: this session's
            # M4S final fix C: the switchboard tools this session is not
            # shown are removed from the model's context.
            disallowed_tools=[t for t in self.allowed_tools if t not in visible],
            # 049 Task 8: plus this session's verified installs (their tools
            # are never in allowed_tools: can_use_tool decides each call)
            mcp_servers={
                SERVER_NAME: self.server,
                **{x.server.name: to_sdk(x.server) for x in self._installed},
            },
            # Connectors Task 4: the CLI drops claude.ai connectors under
            # strict MCP, so the user's connector session runs without it and
            # `open` checks what loaded (runtimes/connector_session).
            strict_mcp_config=not on,
            # No filesystem settings: their allow rules would shadow can_use_tool.
            # M4S Task 19: and auto-memory is off (isolation_options).
            setting_sources=[],
            # skip permissions: what `--dangerously-skip-permissions` sets;
            # the hook below is then the only gate before a call runs
            permission_mode="bypassPermissions"
            if self.skip_permissions
            else "default",
            hooks=self._hooks(),
            # end skip permissions
            can_use_tool=self._can_use_tool,
            resume=session_id,
        )

    async def open(self, session_id: str | None) -> None:
        if self._client is not None:
            await self.close()
        # Connectors Task 4: a connector session's namespace (sb-mcp) must be
        # installed and current, before any CLI exists.
        on = self.connectors_on()
        if on and self.egress is not None and self.egress_check is not None:
            await asyncio.to_thread(self.egress_check, self.egress)
        # end Connectors Task 4
        # 049 Task 8: the operator's own session and the connector wakes load
        # the `@orchestrator` installs, each verified against its pin now.
        self._installed = []
        if self.installed is not None and not self.slim and self.session_kind in (
            None, *_CONNECTOR_WAKES,
        ):  # fmt: skip
            try:
                self._installed = list(await self.installed())
            except Exception:
                log.exception("could not load the installed MCP servers; none")
        # end 049 Task 8
        self.cwd.mkdir(parents=True, exist_ok=True)
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=_INTENDED_SHADOWING,
                category=CanUseToolShadowedWarning,
            )
            warnings.filterwarnings(  # skip permissions
                "ignore", message=BYPASS_SHADOWING, category=CanUseToolShadowedWarning
            )
            client = self.client_factory(options=self.options(session_id))
            # Stored before connecting: a connect cancelled by the wake timeout
            # may already have spawned the CLI, and close() must reach it.
            self._client = client
            await client.connect()
        # plan-approval wake tools: no turn starts before Switchboard's tools
        # have loaded (a first turn without them called tools that did not
        # exist yet); a server that never loads fails this attempt.
        try:
            status = await self._wait_for_tools(client)
        except Exception:
            await self.close()
            raise
        # end plan-approval wake tools
        # Connectors Task 4: what loaded is Switchboard's server and listed
        # connectors only; anything else closes the session before a turn.
        if on:
            assert self.connectors is not None
            try:
                await check_servers(
                    client,
                    own={SERVER_NAME, *self.installed_names()},  # 049 Task 8
                    connectors=self.connectors.claude,
                    status=status,  # plan-approval wake tools: read once
                )
            except ConnectorsRefused as exc:
                self._refused(exc)
                await self.close()
                raise
        # end Connectors Task 4

    # plan-approval wake tools
    async def _wait_for_tools(self, client: Any) -> Any:
        """The MCP status once Switchboard's server is `connected` and lists
        every tool this session is shown, read every `mcp_ready_poll`
        seconds; None for a client without `get_mcp_status` (a test fake).
        Raises McpNotReady after `mcp_ready_timeout`."""
        read = getattr(client, "get_mcp_status", None)
        if read is None:
            return None
        want = {t.removeprefix(MCP_PREFIX) for t in self._visible()}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.mcp_ready_timeout
        while True:
            status = await read()
            missing = _missing_tools(status, want)
            if not missing:
                return status
            if loop.time() >= deadline:
                raise McpNotReady(
                    f"the {SERVER_NAME} MCP server did not load its tools within "
                    f"{self.mcp_ready_timeout:g}s (missing: {_shown(missing)})"
                )
            await asyncio.sleep(self.mcp_ready_poll)

    # end plan-approval wake tools

    # Connectors Task 4
    def _refused(self, exc: ConnectorsRefused) -> None:
        log.error("orchestrator connector session refused: %s", exc)
        core = getattr(self.approvals, "core", None)
        if core is None:
            return
        try:
            core.record_event(
                "orchestrator", "orchestrator", REFUSED_EVENT,
                reason=exc.reason, fix=exc.fix,
            )  # fmt: skip
        except Exception:
            log.exception("could not record the refused connector session")

    async def _approve(self, tool_name: str, tool_input: dict[str, Any]) -> bool:
        """The operator's answer to a connector write; False on any error."""
        try:
            assert self.connectors is not None and self.approvals is not None
            name = connector_rules.connector_of(
                tool_name, "claude", self.connectors.claude
            )
            return bool(
                await self.approvals.request(tool_name, tool_input, name or "?")
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("connector approval of %s failed; denied", tool_name)
            return False

    # end Connectors Task 4

    # 031 Task 4
    def _operator_asked(self, tool_name: str, tool_input: dict[str, Any]) -> bool:
        """On the operator's own message (B-R33): the write's audit row, with
        their stored message; True when it is written (the write runs with
        no tap). False on any other wake, or when the row cannot be written
        (a message that is not stored): the tap decides then."""
        if not operator_ask.asked(self.wake):
            return False
        try:
            assert self.connectors is not None
            core = self.approvals.core
            name = connector_rules.connector_of(
                tool_name, "claude", self.connectors.claude
            )
            detail = {
                "tool": tool_name[:200],
                "connector": name or "?",
                "input_sha256": connector_approvals.input_sha256(tool_input),
            }
            operator_ask.record(
                core, self.wake, action="connector_write", task_id=None,
                detail=detail,
            )  # fmt: skip
        except Exception:
            log.exception("no operator_ask row for %s; asking the tap", tool_name)
            return False
        return True

    # end 031 Task 4

    # 049 Task 8
    def installed_names(self) -> list[str]:
        return [x.server.name for x in self._installed]

    def _installed_tool(self, tool_name: str) -> tuple[str, bool] | None:
        """(server, read-only at probe) for a tool of a loaded install."""
        for x in self._installed:
            prefix = f"mcp__{x.server.name}__"
            if tool_name.startswith(prefix):
                return x.server.name, tool_name[len(prefix) :] in x.read_only
        return None

    async def _installed_write(
        self, tool_name: str, tool_input: dict[str, Any], server: str
    ) -> bool:
        """A call of an installed tool the probe did not see as read-only:
        on the operator's own message it runs, audited (031 Task 4 rule);
        otherwise the operator's Allow on the connector card decides."""
        if operator_ask.asked(self.wake) and self.approvals is not None:
            try:
                operator_ask.record(
                    self.approvals.core, self.wake, action="mcp_tool", task_id=None,
                    detail={
                        "tool": tool_name[:200], "server": server,
                        "input_sha256": connector_approvals.input_sha256(tool_input),
                    },
                )  # fmt: skip
                return True
            except Exception:
                log.exception("no operator_ask row for %s; asking", tool_name)
        if self.approvals is None:
            return False
        try:
            return bool(await self.approvals.request(tool_name, tool_input, server))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("approval of %s failed; denied", tool_name)
            return False

    # end 049 Task 8

    async def ask(self, prompt: str) -> BrainReply:
        if self._client is None:
            raise RuntimeError("orchestrator session is not open")
        await self._client.query(prompt)
        async for msg in self._client.receive_response():
            # 048 Task 2: the turn into the agent registry; never raises
            if self.recorder is not None:
                self.recorder.message(msg)
            if isinstance(msg, ResultMessage):
                return BrainReply(
                    session_id=msg.session_id,
                    is_error=msg.is_error,
                    text=msg.result or "",
                    limited=_limited(msg),  # limit failover
                    login_failed=_login_failed(msg),  # 084
                )
        raise RuntimeError("orchestrator stream ended without a result")

    async def close(self) -> None:
        """Stop the session; never raises, never leaves the CLI running."""
        client, self._client = self._client, None
        if client is None:
            return
        # Taken first: disconnect() drops the transport even when it fails.
        process = _cli_process(client)
        try:
            async with asyncio.timeout(self.interrupt_timeout):
                await client.interrupt()  # stop a turn that may still be running
        except Exception as exc:
            log.debug("orchestrator interrupt failed: %r", exc)
        try:
            async with asyncio.timeout(self.disconnect_timeout):
                await client.disconnect()
        except Exception:
            log.exception("orchestrator disconnect failed")
        # A cancelled disconnect skips the SDK's own terminate/kill escalation.
        await _kill_cli(process, self.kill_grace)

    # skip permissions
    def _hidden(self, tool_name: str) -> bool:
        """M4S final fix C's second wall: a switchboard tool a non-user
        wake's session is not shown (disallowed_tools hides it first)."""
        return (
            self.session_kind is not None
            and tool_name.startswith(MCP_PREFIX)
            and tool_name not in self._visible()
        )

    def _hooks(self) -> dict[str, list[HookMatcher]] | None:
        if not self.skip_permissions:
            return None
        return {"PreToolUse": [HookMatcher(matcher=None, hooks=[self._pre_tool_use])]}

    def _record(
        self, tool_name: str, tool_input: dict[str, Any], allowed: bool
    ) -> None:
        """`on_tool` for one built-in or connector call; never raises."""
        if self.on_tool is None:
            return
        try:
            # Connectors Task 4: a connector call's input is recorded as its
            # sha256 only (it may be workspace text).
            summary = (
                "input sha256 " + connector_approvals.input_sha256(tool_input)[:12]
                if connector_rules.is_connector_tool(tool_name)
                else summarize_tool(tool_name, tool_input)
            )
            self.on_tool(tool_name[:100], summary, allowed)
        except Exception:
            log.exception("could not record orchestrator tool %s", tool_name)

    async def _pre_tool_use(
        self, input_data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        """Under skip permissions, the gate the CLI still consults: a
        connector write comes back `ask` (the CLI then calls `_can_use_tool`,
        which runs it on the operator's message or asks Allow); a hidden
        switchboard tool is denied; everything else runs, recorded here (a
        switchboard tool records itself in OrchestratorTools)."""
        data = input_data if isinstance(input_data, dict) else {}
        name = str(data.get("tool_name", ""))
        raw = data.get("tool_input")
        tool_input = raw if isinstance(raw, dict) else {}
        try:
            kind = (
                orch_policy.connector_decision(name, self.connectors)
                if self.connectors_on()
                else None
            )
            hidden = self._hidden(name)
        except Exception:
            log.exception("orchestrator hook failed for %s; asked", name)
            kind, hidden = "write", False  # fail closed: _can_use_tool decides
        if kind == "write":
            return _hook_output("ask", "a connector write: the operator decides")
        # 049 Task 8: an installed tool not read-only at probe asks too
        inst = self._installed_tool(name)
        if inst is not None and not inst[1]:
            return _hook_output("ask", "an installed MCP tool: the operator decides")
        if hidden:
            self._record(name, tool_input, False)
            return _hook_output("deny", DENIED)
        if not name.startswith(MCP_PREFIX):
            self._record(name, tool_input, True)
        return {}

    # end skip permissions

    async def _can_use_tool(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: ToolPermissionContext,
    ) -> PermissionResultAllow | PermissionResultDeny:
        kind = None  # Connectors Task 4
        try:
            # skip permissions: reads anywhere (no confinement)
            allowed = self.skip_permissions or orchestrator_allows(
                tool_name,
                tool_input,
                [r.path for r in self.repos],
                read_roots=self.read_roots,  # attachments Task 3
                # fullaccess: the user's own session only
                operator_roots=self._operator_roots()
                if self.session_kind is None
                else (),
                denied=self.read_denied,
                # end fullaccess
            )
            # Connectors Task 4: only in the user's own connector session
            if self.connectors_on():
                kind = orch_policy.connector_decision(tool_name, self.connectors)
            # end Connectors Task 4
            # M4S final fix C: in a non-user wake's session, a switchboard
            # tool it is not shown (disallowed_tools hides it; this is the
            # second wall). The user's own session is unchanged.
            if self._hidden(tool_name):
                allowed = False
        except Exception:
            log.exception("orchestrator policy failed for %s; denied", tool_name)
            allowed = False
            kind = None  # Connectors Task 4
        # Connectors Task 4: a read runs; a write waits for the operator.
        if kind == "read":
            allowed = True
        elif kind == "write":
            # 031 Task 4: the operator's own message runs it (audited); any
            # other wake (the orchestrator's own write) asks Allow, as before
            allowed = self._operator_asked(tool_name, tool_input) or (
                await self._approve(tool_name, tool_input)
            )
        # end Connectors Task 4
        # 049 Task 8: an installed server's tool (D11)
        inst = None
        try:
            inst = self._installed_tool(tool_name)
        except Exception:
            log.exception("installed tool check failed for %s; denied", tool_name)
        if inst is not None:
            kind = "write"  # the connector card's denial text
            allowed = inst[1] or await self._installed_write(
                tool_name, tool_input, inst[0]
            )
        # end 049 Task 8
        self._record(tool_name, tool_input, allowed)
        if allowed:
            return PermissionResultAllow()
        if kind == "write":  # Connectors Task 4
            return PermissionResultDeny(message=CONNECTOR_DENIED)
        return PermissionResultDeny(message=DENIED)


# limit failover: the CLI's usage-limit end of a turn (a 429, or its own
# words when the status is missing)
_LIMIT_WORDS = re.compile(
    r"hit your (?:session|weekly|usage|monthly spend|\w+) limit|limit reached",
    re.I,
)


def _limited(msg: ResultMessage) -> bool:
    if not msg.is_error:
        return False
    if getattr(msg, "api_error_status", None) == 429:
        return True
    return bool(_LIMIT_WORDS.search(msg.result or ""))


# end limit failover


# 084: a turn the API refused for the account's login (expired or revoked),
# which a usage limit is not.
def _login_failed(msg: ResultMessage) -> bool:
    if not msg.is_error or _limited(msg):
        return False
    if getattr(msg, "api_error_status", None) in (401, 403):
        return True
    return bool(LOGIN_REFUSED_TEXT.search(msg.result or ""))


# end 084


# skip permissions
def _hook_output(kind: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": kind,
            "permissionDecisionReason": reason,
        }
    }


# end skip permissions
