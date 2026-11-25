import dataclasses  # agents gh
from dataclasses import dataclass, field  # M4R Task 1: field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol  # 031 Task 6

from switchboard.runtimes.pair_context import PairContext  # Pair Task 1

# 031 Task 6: typing only (compose imports core, which imports runtimes)
if TYPE_CHECKING:
    from switchboard.compose.ceiling import AgentCeiling
    from switchboard.core.agent_gh import GhAccess  # agents gh
# end 031 Task 6

# Cancel message for a question() call whose request the agent withdrew (Codex
# `serverRequest/resolved`). Only this cancellation withdraws the question; any
# other (daemon shutdown, a dying session) leaves it pending, to be restated on
# answer after a restart.
REQUEST_WITHDRAWN = "switchboard: request withdrawn by the agent"


# M4R Task 1: the runtime signal protocol (M4R spec §2.3, §7.1).
ToolState = Literal["open", "closed"]


@dataclass(frozen=True)
class UsageSample:
    """One usage report from a runtime's structured messages, never agent
    text. `segment` is one connection (Claude) or thread (Codex) lifetime;
    `seq` counts within it. A `running_total` is turned into a delta
    against the previous sample of its segment by Core (Task 4)."""

    segment: str
    seq: int
    kind: Literal["running_total", "delta"]
    input_tokens: int = 0  # uncached
    output_tokens: int = 0  # reasoning included
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None  # Claude only; None for Codex
    raw: dict[str, Any] = field(default_factory=dict)  # the runtime's numbers


# end M4R Task 1


# 030: how full the agent's context window is at its last model call (030
# spec §3). Not a running total: each report stands alone.
@dataclass(frozen=True)
class ContextUse:
    used_tokens: int  # tokens in the window at the last model call
    window_tokens: int  # the model's context window

    @property
    def percent(self) -> float:
        return 100 * self.used_tokens / self.window_tokens


# end 030


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    cwd: Path
    config_dir: Path  # CLAUDE_CONFIG_DIR or CODEX_HOME of the run's account
    model: str | None  # None = the runtime's own default
    session_id: str | None  # Claude session id or Codex thread id
    auto_allow_commands: tuple[str, ...]
    git_dir: Path | None = None  # the repo's .git: writable by sandboxed commits
    runtime: str = "claude"
    effort: str | None = None
    # Persona snapshot (filled by M3b; M3a runtimes read only `instructions`
    # in Codex and ignore the rest):
    instructions: str = ""
    skills: tuple[str, ...] = ()
    plugins: tuple[str, ...] = ()  # absolute plugin directories (M3b Task 5)
    capability: str = "build"
    # P1 Task 1: the run identity env (core/workspace_env.identity_env): sudo
    # and the sandbox drop the daemon's env, so each runtime carries it itself.
    env: dict[str, str] = field(default_factory=dict)
    # end P1 Task 1
    # Repo MCP servers: Claude runs with strict_mcp_config unless allow_mcp;
    # Codex turns off every server in the project layer of its own config
    # unless allow_mcp (runtimes/codex.py) and posts the names it turned
    # off to the run. disable_mcp is what detection found (core/agent_setup.py,
    # "detected" in the setup report), not what was turned off; Codex does not
    # send it, since a name Codex cannot resolve fails the whole thread.
    allow_mcp: bool = False
    disable_mcp: tuple[str, ...] = ()
    # The run has no stored setup (started before M3b Task 5). A resumed
    # Claude session of such a run keeps its old system-prompt options.
    legacy_setup: bool = False
    # M4 Task 13a: the `ask_orchestrator` worker tool (runtimes/worker_tools).
    # Only step runs of a delivery get it in M4: Claude always, Codex only
    # with `delivery.codex_routine_tool` on (plan review I7; RunManager._spec).
    routine_tool: bool = False
    # end M4 Task 13a
    # P2c Task 2: the `request_agent` worker tool on the same server (Claude)
    # or as a Codex dynamic tool: plan and build step runs and plain task runs
    # of a task with no parent, while `helpers.enabled` (RunManager._spec).
    helper_tool: bool = False
    # end P2c Task 2
    # P2c Task 3 fix round 1 (ruling R5): the run is a helper child: the
    # policy denies every write and every command that may write.
    helper: bool = False
    # M4S Task 5: the Claude tool profile from the persona snapshot
    # (runtimes/tool_profiles); () = the capability's profile.
    tools: tuple[str, ...] = ()
    # end M4S Task 5
    # M4S Task 11: the task's repo, which picks a build run's egress
    # namespace (runtimes/egress.plan_for). None (tests, an unknown repo):
    # the read-only namespace, model hosts only.
    repo_alias: str | None = None
    # end M4S Task 11
    # M4S Task 12: a core.mcp_pins.PinSet (the repo's live pins for this
    # runtime and the roots no pinned file may live under), set by
    # RunManager._spec while allow_mcp; None otherwise. This supersedes the
    # allow_mcp comment above: Claude is always strict and gets only pinned
    # servers; Codex turns off every server of every config layer but its
    # session flags, unless allow_mcp and the server is pinned.
    mcp_pins: Any = None
    # end M4S Task 12
    # 049 Task 9: the run's scope's active MCP installs (core/mcp_installs.
    # Loaded: the server with its values, its read-only tool names) and the
    # scope's live pins; the runtime verifies each at open and loads those
    # that match (Claude only; RunManager._spec).
    installed_mcp: tuple[Any, ...] = ()
    installed_pins: Any = None
    # end 049 Task 9
    # 042 Task 2: the worktree the `code_graph` server (one more entry of
    # installed_mcp) answers for; None: the run is offered no graph.
    # policy.decide allows its graph tools for this path only.
    code_graph: Path | None = None
    # end 042 Task 2
    # P5a final (ruling R16): the SDK's hard spend limit for this session
    # (`ClaudeAgentOptions.max_budget_usd`); None = no limit. Only Scout's
    # runs carry one: what is left of its weekly budget.
    max_budget_usd: float | None = None
    # end P5a final
    # Pair Task 1: inert until Tasks 6-8 (spec 2026-10-19): the run's pair
    # role, its pair context and the scratch dirs its policy lets it write.
    pair_role: Literal["author", "reviewer"] | None = None
    pair: PairContext | None = None
    scratch_dirs: tuple[Path, ...] = ()
    # end Pair Task 1
    # Pair Task 7: `pair` turns on the guards in policy.decide (runtimes/
    # pair_guard); `scratch_dirs` add to the dirs every Claude run may use
    # unasked (core/workspace_env.scratch_dirs, computed by the runtime with
    # the live session id).
    # end Pair Task 7
    # Pair Task 20: the run's repo is yolo (config.repo_yolo): a Claude run
    # is never asked (policy.decide denies what no grant covers) and a Codex
    # build run has approvals off. A Pair run never is (L13), however its
    # spec was built.
    yolo: bool = False
    # Connectors Task 5: the subscription connectors this run may load (the
    # names `connectors.<runtime>` lists) and the read globs. Set only for a
    # planner or builder run of a repo with `connectors: true` (RunManager.
    # _spec); () everywhere else. Yolo never applies to a connector write:
    # it is always asked (policy.connector_rule, the Codex elicitation).
    connectors: tuple[str, ...] = ()
    connector_read_tools: tuple[str, ...] = ()
    # end Connectors Task 5
    # 031 Task 1: the run is a composed task's agent (a child of a composed
    # task). Task 6's RunManager._spec sets it; Task 5's publish denial and
    # Task 6's never-ask rule read it. False everywhere until then.
    compose_child: bool = False
    # end 031 Task 1
    # 031 Task 6: the agent's ceiling (compose/ceiling.AgentCeiling), the
    # only source of a composed child's spec; it also picks the agent's
    # worker tools (worker_tools.compose_tools_for). None for every other run.
    compose: "AgentCeiling | None" = None
    # end 031 Task 6
    # fullaccess: the run's repo is full access (config.repo_full_access) and
    # this is a build run: no Bash sandbox, full network, the operator's env,
    # nothing asked but AskUserQuestion and connector writes (runtimes/
    # policy.decide, claude.py, codex.py). Never a Pair run, a read-only
    # role or a helper, however the spec was built.
    full_access: bool = False
    # end fullaccess
    # skip permissions: the run's repo has `skip_permissions` on (config.
    # repo_skip_permissions): the Claude CLI starts in `bypassPermissions`
    # (what `--dangerously-skip-permissions` sets) and policy.decide allows
    # everything but AskUserQuestion and connector writes, which still reach
    # the operator. Every role, Pair and composed agents too; Codex ignores it.
    skip_permissions: bool = False
    # end skip permissions
    # agents gh: the run's gh (core/agent_gh.access_for): `read` or `act`,
    # its credential and its own PR. Never a Pair run's; `read` at most for
    # a helper or a read-only role, however the spec was built (fail
    # closed). `gh_fallback`: C0's switch took gh away from a full-access
    # Codex builder: no daemon login, the token names blanked.
    gh: "GhAccess | None" = None
    gh_fallback: bool = False
    # end agents gh
    # agents push: a composed build agent's own-branch `git push` is Core's
    # push of its branch (config.repo_agents_push; runtimes/policy.
    # AGENT_PUSH). Never any other run's, however the spec was built.
    agents_push: bool = False
    # end agents push
    # 032 Task 3: a Research Scout study run (sb/improve/study.py): its tools
    # are its profile only and every path stays in its sandbox (`cwd`);
    # policy.decide checks this before any rule that could widen it.
    study: bool = False
    # end 032 Task 3
    # 012: the run may call `sb-tool` (gateway/; policy.SB_TOOL): Core runs
    # the call on the host. Claude only, never a helper, a study or a jam.
    sb_tool: bool = False
    # end 012
    # 088 T13: a crew loop (core/crew_loops.py): AskUserQuestion is taken
    # away (protocol 9 loops never ask in session). 089: on Codex, its
    # requestUserInput is declined unanswered (runtimes/codex.py).
    no_ask: bool = False
    # end 088 T13
    # 088 crew lane fix: the run is a crew loop in the crew lane (088 §7).
    # Core's publish denies do not apply (its pushes and gh writes are
    # recorded, `crew.loop.wrote`), and a Claude session loads the
    # checkout's own agent setup (setting source "project").
    crew_lane: bool = False
    # end 088 crew lane fix
    # 091 Task 1: the run is a native task's session (native/lane.py, spec
    # 2026-11-25-091 §5.1): a Claude session loads the user, project and
    # local setup, every built-in tool, and MCP without strict mode.
    native_lane: bool = False
    # end 091 Task 1
    # 091 Task 2: the user's `hooks` and `env` settings (native/setup_link.py),
    # merged into the run's `--settings`
    settings_extra: dict[str, Any] = field(default_factory=dict)
    # end 091 Task 2
    # 091 Task 3: the repo's default branch, for the native floor's "no push
    # to the default branch" (RepoConfig.default_branch; set with native_lane).
    # Empty: unknown, and the floor refuses every publish (no fallback).
    native_default_branch: str = ""
    # fix round 3: the hooks directory whose pre-push enforces the floor
    # (native/push_hook.py); the runtime points git's core.hooksPath at it
    native_hooks_dir: Path | None = None
    # end 091 Task 3

    def __post_init__(self) -> None:
        # 012
        if self.sb_tool and (self.helper or self.study or self.runtime != "claude"):
            object.__setattr__(self, "sb_tool", False)
        # end 012
        # 032 Task 3: nothing widens a study run
        if self.study:
            for name in ("skip_permissions", "full_access", "yolo", "agents_push"):
                object.__setattr__(self, name, False)
            object.__setattr__(self, "gh", None)
        # end 032 Task 3
        # agents push
        if self.agents_push and not (
            self.compose_child and self.capability == "build" and not self.helper
        ):
            object.__setattr__(self, "agents_push", False)
        # end agents push
        if self.yolo and self.pair_role is not None:
            object.__setattr__(self, "yolo", False)
        # fullaccess
        if self.full_access and (
            self.pair_role is not None or self.capability != "build" or self.helper
        ):
            object.__setattr__(self, "full_access", False)
        # end fullaccess
        # Connectors Task 5: never a Pair run's or a helper's
        if self.connectors and (self.pair_role is not None or self.helper):
            object.__setattr__(self, "connectors", ())
            object.__setattr__(self, "connector_read_tools", ())
        # end Connectors Task 5
        # 031 Task 6: nor a composed agent's (B-R33)
        if self.compose is not None:
            object.__setattr__(self, "connectors", ())
            object.__setattr__(self, "connector_read_tools", ())
        # end 031 Task 6
        # agents gh
        if self.gh is not None and self.pair_role is not None:
            object.__setattr__(self, "gh", None)
        if (
            self.gh is not None
            and self.gh.level != "read"
            and (self.capability != "build" or self.helper)
        ):
            read = dataclasses.replace(self.gh, level="read", own_pr=None)
            object.__setattr__(self, "gh", read)
        # end agents gh

    # end Pair Task 20


# M4S Task 11
class RunRefused(Exception):
    """A runtime refused to open a session for a reason the operator must
    fix, not a crash: RunManager fails the run with `error_kind` (never
    "crash") and the message, which carries the reason and the fix line.
    Subclasses name their kind: runtimes/egress.EgressNotReady is "egress"
    (Task 12's MCP refusal can be "mcp" the same way)."""

    error_kind = "refused"

    def __init__(self, reason: str, fix: str) -> None:
        self.reason, self.fix = reason, fix
        super().__init__(
            f"[switchboard] refused to start the run: {reason}. Fix: {fix}"
        )


# end M4S Task 11


class RuntimeCallbacks(Protocol):
    async def activity(self, run_id: str) -> None:
        """The session produced something (any stream message): not stalled."""
        ...

    async def session_started(self, run_id: str, session_id: str) -> None: ...
    async def message(self, run_id: str, text: str) -> None: ...
    # P2e Task 8 fix round 1: `tool_id` is the runtime's own id for the call
    # (Claude ToolUseBlock.id, Codex item id), so a later
    # `run.runtime.tool_result` event can name the row it belongs to.
    async def tool_use(
        self,
        run_id: str,
        tool: str,
        tool_input: dict[str, Any],
        tool_id: str | None = None,
    ) -> None:
        """The agent called a tool (before any permission decision)."""
        ...

    async def question(
        self, run_id: str, kind: str, body: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def turn_finished(self, run_id: str, summary: str) -> None: ...
    async def failed(self, run_id: str, error_kind: str, detail: str) -> None: ...

    # M4 Task 13a: a note on the run's timeline from the runtime itself (Task
    # 13b: "the dynamic tool was refused, questions go to the operator").
    # `event_kind` must start with "run.runtime."; never raises.
    async def record_runtime_event(
        self, run_id: str, event_kind: str, data: dict[str, Any]
    ) -> None: ...

    # end M4 Task 13a

    # P2c Task 2: a `request_agent` call; the text the worker is told (Core
    # decides; the call blocks while the run is `waiting` on the helper).
    async def request_agent(self, run_id: str, kind: str, brief: str) -> str: ...

    # end P2c Task 2
    # 042 Task 2: before a graph call, Core makes the run's graph current
    # (bounded wait); the outcome word. Never raises.
    async def code_graph_fresh(self, run_id: str) -> str: ...

    # end 042 Task 2
    # M4R Task 1: tool open/close and usage (spec §2.3). Both never raise.
    # `tool_use` stays as it is (M4's timeline); `tool_state` carries the
    # runtime's own tool id (Claude ToolUseBlock.id, Codex item id), and a
    # close whose id the runtime never saw open is named "unknown".
    async def tool_state(
        self, run_id: str, tool_id: str, state: ToolState, name: str
    ) -> None: ...
    async def usage(self, run_id: str, sample: UsageSample) -> None: ...

    # end M4R Task 1

    # workspace Task 1: a tool's result for the transcript, after its
    # `run.runtime.tool_result` event. `content` is text (Claude) or the
    # item's JSON-able result (Codex); never raises. A callbacks object
    # without it is not told.
    async def tool_result(
        self, run_id: str, tool_id: str, content: Any, is_error: bool
    ) -> None: ...

    # end workspace Task 1

    # 030: the context window's use after a main-loop model call (spec §3).
    # Never raises; a callbacks object without it is not told.
    async def context_use(self, run_id: str, use: ContextUse) -> None: ...

    # end 030

    # Pair Task 1: the pair server's tools and the push scan (Tasks 6-8 fill
    # them in; a callbacks object that does not override them refuses).
    async def pair_tool(self, run_id: str, name: str, body: dict[str, Any]) -> str:
        raise NotImplementedError

    async def pair_push_scan(self, run_id: str) -> str | None:
        # Pair Task 7: the scan before an allowed push (RunManager); the deny
        # reason, or None to allow. The Claude runtime denies if it raises.
        raise NotImplementedError

    # end Pair Task 1

    # 091 Task 3: the scan before a native session's allowed push
    # (RunManager.native_push_scan): the deny reason, or None to allow. A
    # callbacks object that does not override it refuses the push.
    async def native_push_scan(self, run_id: str, command: str = "") -> str | None:
        return "native floor: Core cannot scan this push here"

    # end 091 Task 3

    # agents gh: Core's check of an allowed gh write (RunManager): the run's
    # access read again, the guard again, then the thread or workflow run
    # confirmed with the daemon's login. None allows; else the deny reason.
    # A callbacks object that does not override it refuses every write.
    async def gh_write_check(self, run_id: str, command: str) -> str | None:
        return "Core cannot check GitHub writes here"

    # end agents gh

    # agents push: Core pushes a composed build agent's branch for its own
    # `git push` (RunManager); the text the agent is told. A callbacks
    # object that does not override it pushes nothing.
    async def agent_push(self, run_id: str, command: str) -> str:
        return "not pushed: Core cannot push agents' branches here"

    # end agents push

    # 012: Core answers an `sb-tool` line (gateway/service.Gateway): the text
    # the agent is told. A callbacks object that does not override it runs
    # no tool.
    async def sb_tool(self, run_id: str, command: str) -> str:
        from switchboard.gateway import registry

        return registry.error_answer(
            registry.GatewayError("unavailable", "the tool gateway is not running here")
        )

    # end 012


class WorkerRuntime(Protocol):
    async def start(self, spec: RunSpec, prompt: str) -> None: ...
    async def resume(self, spec: RunSpec, prompt: str) -> None: ...
    async def send(
        self, run_id: str, text: str, mode: Literal["queue", "interrupt"]
    ) -> None: ...
    async def interrupt(self, run_id: str) -> None: ...
    async def close(self, run_id: str) -> None: ...
    def has_session(self, run_id: str) -> bool: ...
    # M4R Task 1: the pid of the session's CLI process (its tools are it or
    # its descendants); None when unknown or the session is closed.
    def session_pid(self, run_id: str) -> int | None: ...

    # end M4R Task 1
