import asyncio
import contextlib
import logging
import os
import time  # M4 Task 11b
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    MutableMapping,
    Sequence,  # attachments Task 2
)
from datetime import timedelta
from typing import Any

import httpx  # M4L Task 10
from fastapi import Depends, FastAPI  # Pair Task 3: Depends

from switchboard import attention_store  # Pair Task 3
from switchboard.channels.telegram import TelegramChannel
from switchboard.channels.telegram_api import TelegramApi
from switchboard.config import (
    GOOGLE_CLIENT_SECRET_ENV,
    TELEGRAM_TOKEN_ENV,
    VAPID_PRIVATE_KEY_ENV,
    Config,
    pop_secret,
    telegram_token,
)
from switchboard.core import (  # M4S T13; P1 Task 2: workspace_sweep
    capacity,
    job_store,  # 075d
    mockup_render,  # mockups Task 5
    persona_seed,
    workspace_sweep,
    worktrees,
)
from switchboard.core.account_health import AccountProber  # M3c Task 3
from switchboard.core.connector_approvals import ConnectorApprovals  # Connectors 3
from switchboard.core.github import github_auth  # M3c Task 10
from switchboard.core.health_monitor import HealthMonitor  # M3c Task 3
from switchboard.core.heartbeat import Verdict  # M4R Task 9
from switchboard.core.procprobe import ProcessProbe, probe_for_host  # M4R Task 5
from switchboard.core.repo_registry import aliases_in_use  # M3c Task 9 fixes
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.orchestrator.agent import Orchestrator, OrchestratorBrain
from switchboard.orchestrator.tools import (
    OrchestratorTools,
    allowed_tool_names,
    build_server,
)
from switchboard.runtimes.env import model_key_envs  # M4S Task 19
from switchboard.runtimes.home_confine import home_confinement  # M3c Task 11
from switchboard.web.api import api_router, install_error_handlers
from switchboard.web.dashboard import dashboard_built, dashboard_router
from switchboard.web.github_api import RepoAdds  # M3c Task 10
from switchboard.web.pages import pages_router
from switchboard.web.stream import EventStreams

TICK_SECONDS = 10
# M3c Task 3: how often the health loop asks the monitor whether a check is
# due (health_interval_minutes decides when one actually runs).
HEALTH_TICK_SECONDS = 10
log = logging.getLogger(__name__)

BrainFactory = Callable[[OrchestratorTools], OrchestratorBrain]


def claude_brain_factory(config: Config) -> BrainFactory:
    def factory(tools: OrchestratorTools) -> OrchestratorBrain:
        from switchboard.orchestrator import policy as orch_policy  # fullaccess
        from switchboard.orchestrator.claude_brain import ClaudeBrain
        from switchboard.runtimes.egress import RunEgress, plan_for  # M4S T11

        s = config.settings
        # Connectors Task 4: the user's own session loads `connectors.claude`
        # (in sb-mcp on a server); every other session keeps sb-ro.
        on = s.connectors.on("claude")
        egress = (
            plan_for("read_only", None, config, connectors=True)
            if on
            else plan_for("read_only", None, config)
        )
        # end Connectors Task 4
        return ClaudeBrain(
            model=s.orchestrator_model,
            config_dir=config.orchestrator_account_config().config_dir,
            cwd=s.orchestrator_dir,
            server=build_server(tools),
            allowed_tools=allowed_tool_names(),
            repos=config.repos,
            cli_path=s.worker_cli,
            sandbox=s.sandbox,
            on_tool=tools.record_tool,
            # M3c Task 8: every account dir and the gh config dir.
            deny_read=config.sandbox_deny_read(),
            # M3c Task 11
            home_policy=lambda: home_confinement(config),
            # M4S Task 11: the read-only namespace (sb-ro) on a server.
            # Connectors Task 4: sb-mcp for the user's connector session.
            egress=egress,
            # M4S Task 19: the account's own model_key_env only.
            keep_env=model_key_envs(config).get(
                config.orchestrator_account_config().config_dir, ()
            ),
            # attachments Task 3: Read (only) of the chat's attachments.
            attachments_dir=s.attachments_dir,
            # Connectors Task 4
            connectors=s.connectors if on else None,
            approvals=getattr(
                getattr(tools, "manager", None), "connector_approvals", None
            ),
            egress_ro=plan_for("read_only", None, config) if on else None,
            egress_check=RunEgress(config).check if on else None,
            # end Connectors Task 4
            # fullaccess: config, worktrees and logs for the user's session
            operator_read_roots=lambda: orch_policy.operator_read_roots(config),
            read_denied=orch_policy.operator_read_denied(config),
            # end fullaccess
            compose=s.compose.enabled,  # 031 Task 10
            skip_permissions=s.skip_permissions,  # skip permissions
            installed=_installed_loader(tools),  # 049 Task 8
        )

    return factory


# 049 Task 8
def _installed_loader(tools: OrchestratorTools) -> Any:
    """The brain's `installed`: the `@orchestrator` installs, verified at
    each open (None when the daemon has no installer)."""
    from switchboard.core import mcp_installs

    manager = getattr(tools, "manager", None)
    installer = getattr(manager, "mcp_installer", None)
    if installer is None:
        return None

    async def load() -> list[mcp_installs.Loaded]:
        loaded, _notes = await mcp_installs.load(
            installer.core, installer.config, mcp_installs.SCOPE_ORCHESTRATOR
        )
        return loaded

    return load


# end 049 Task 8


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception:
        log.exception("background task failed")


def build(
    config: Config,
    runtimes: dict[str, Any] | None = None,
    *,
    telegram_api: TelegramApi | None = None,
    brain_factory: BrainFactory | None = None,
    environ: MutableMapping[str, str] | None = None,
    telegram_min_interval: float = 1.0,
    streams: EventStreams | None = None,
    prober: AccountProber | None = None,  # M3c Task 3
    # M4 Task 11b: the delivery engine's injectable boundaries (tests: a
    # direct check runner, the fake gh's runner, a fixed monotonic clock).
    check_runner: Any | None = None,
    gh_runner: Any | None = None,
    monotonic: Callable[[], float] | None = None,
    # end M4 Task 11b
    # M4L Task 10: the Linear API's transport (tests: FakeLinear's) and
    # whether the Linear loop runs (tests drive polls themselves).
    linear_transport: httpx.AsyncBaseTransport | None = None,
    linear_autopoll: bool = True,
    # end M4L Task 10
    # M4R Task 5: the heartbeat's process probe (tests: scripted CPU per
    # pid); None: the host's (/proc on Linux, ps on macOS, else none).
    process_probe: ProcessProbe | None = None,
    # end M4R Task 5
    # M5 Task 8: the graph saves store's saver class (tests: a crashing one);
    # None: AsyncSqliteSaver.
    saver_factory: Any | None = None,
    # end M5 Task 8
    # P2 Task 7: the PR judge's model boundary (tests: a FakeJudge); None:
    # the real tool-less Claude call.
    judge_client: Any | None = None,
    # end P2 Task 7
    # P2b Task 8: whether the `github_issues` job is registered (worlds that
    # drive polls themselves pass False).
    github_issues_autopoll: bool = True,
    # end P2b Task 8
    # P3 Task 3: told the Core as soon as it exists, so a caller can close
    # its database when the rest of build() raises (the eval instance).
    on_core: Callable[[Core], None] | None = None,
    # end P3 Task 3
    # mockups Task 5: the SVG/HTML rasteriser for Telegram (tests: a fake);
    # None: ChromeRenderer when a browser is found.
    mockup_renderer: Any | None = None,
    # end mockups Task 5
) -> tuple[FastAPI, RunManager]:
    settings = config.settings
    env = os.environ if environ is None else environ
    # Taken out of the environment before any runtime or orchestrator brain
    # exists, so no agent CLI subprocess can inherit them.
    # M4 final security review (I4): or from telegram_token_file.
    try:
        token = telegram_token(settings, env)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    google_secret = pop_secret(env, GOOGLE_CLIENT_SECRET_ENV)
    vapid_key = pop_secret(env, VAPID_PRIVATE_KEY_ENV)
    if settings.push is not None and vapid_key is None:
        raise RuntimeError(f"push is configured but {VAPID_PRIVATE_KEY_ENV} is empty")
    # 086 T8: web push is on with both; a key that is not the config's
    # public key refuses startup (the message never carries the key)
    pusher = None
    if settings.push is not None and vapid_key is not None:
        from switchboard.core import web_push

        try:
            pusher = web_push.Pusher.from_settings(
                settings.push, vapid_key, base_url=settings.base_url
            )
        except web_push.PushKeyError as exc:
            raise RuntimeError(str(exc)) from None
    del vapid_key
    # end 086 T8
    if settings.auth is not None and google_secret is None:
        raise RuntimeError(
            f"auth is configured but {GOOGLE_CLIENT_SECRET_ENV} is empty"
        )
    if settings.telegram_chat_id is not None and telegram_api is None:
        if token is None:
            raise RuntimeError(
                f"telegram_chat_id is set but {TELEGRAM_TOKEN_ENV} is empty "
                "and telegram_token_file is not set"
            )
        telegram_api = TelegramApi(token)

    # M3c Task 11: a home_read_allow entry (or a repo / worktree_root) that
    # would undo laptop-mode home read confinement refuses startup, instead of
    # failing every run later. ValueError names the setting.
    home_confinement(config)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(settings.db_path))
    # P3 Task 3
    if on_core is not None:
        on_core(core)
    # end P3 Task 3
    capacity.sync_accounts(core, config.accounts)
    persona_seed.seed_personas(core)
    # M4S Task 13: laptop mode: a .git/config guard (`upgrade`) for every
    # repo registered before M4S; a repo that has one is never touched.
    worktrees.record_missing_guards(core, config)
    # end M4S Task 13
    # M3c Task 3: probing is on in production (no injected runtimes) or when a
    # prober is injected; a test with injected runtimes never runs `claude`.
    probing = runtimes is None or prober is not None
    if runtimes is None:
        from switchboard.runtimes.claude import ClaudeRuntime

        runtimes = {"claude": ClaudeRuntime.for_config(config)}
        if any(a.provider == "codex" for a in config.accounts):
            from switchboard.runtimes.codex import CodexRuntime

            runtimes["codex"] = CodexRuntime.for_config(config)
    manager = RunManager(core, config, runtimes)
    manager.linear_transport = linear_transport  # Pair Task 6
    # Connectors Task 3: one approvals store per daemon; a write still
    # pending from before this start can no longer be allowed.
    connector_approvals = ConnectorApprovals(
        core, settings.connectors.approval_timeout_seconds
    )
    connector_approvals.expire_pending()
    manager.connector_approvals = connector_approvals
    # end Connectors Task 3
    # 049 Task 6: MCP servers installed from chat; a check that was running
    # when the daemon stopped fails (Retry on the card).
    from switchboard.core.mcp_installs import McpInstaller

    mcp_installer = McpInstaller(core, config)
    mcp_installer.expire_on_start()
    manager.mcp_installer = mcp_installer
    # end 049 Task 6
    # 042 Task 1: each graph-mode repo's code_graph server pinned (a repo
    # that cannot be is noted and runs without the graph; doctor says why)
    from switchboard.core import code_graph

    try:
        code_graph.pin_repos(core, config)
    except Exception:
        log.exception("code graph pins could not be written")
    # end 042 Task 1
    # M4R Task 5: the heartbeat (check_stalls in the tick) measures process
    # CPU with the host's probe unless one is injected.
    manager.heartbeat.probe = (
        process_probe if process_probe is not None else probe_for_host()
    )
    # end M4R Task 5
    live = streams or EventStreams(core)
    # workspace Task 2: the per-run transcript streams, their own 16 slots
    run_live = EventStreams(core, max_streams=16)
    # Pair Task 3: the daemon's one Presence (which task each dashboard
    # stream shows). Bound to Core, so every gate call decides with it.
    presence = attention_store.Presence()
    attention_store.bind_presence(core, presence)
    # end Pair Task 3
    repo_adds = RepoAdds()  # M3c Task 10
    # 083 S2: Integrations' and Issues' snapshots, refreshed in the background
    from switchboard.web.snapshots import Snapshots

    snapshots = Snapshots()
    # end 083 S2
    for runtime in runtimes.values():
        runtime.callbacks = manager

    telegram: TelegramChannel | None = None
    if telegram_api is not None and settings.telegram_chat_id is not None:
        telegram = TelegramChannel(
            manager,
            telegram_api,
            chat_id=settings.telegram_chat_id,
            base_url=settings.base_url,
            min_interval=telegram_min_interval,
            presence=presence,  # Pair Task 3
            # mockups Task 5
            mockups_dir=settings.mockups_dir,
            renderer=(
                mockup_renderer
                if mockup_renderer is not None
                else mockup_render.for_settings(settings)
            ),
            mockup_photos=settings.mockups.telegram,
            # end mockups Task 5
        )
        manager.listeners.append(telegram.listener)
        # Connectors Task 3: cards out, `c:` buttons in
        telegram.connector_approvals = connector_approvals
        connector_approvals.on_raised.append(telegram.post_connector_card)
        # end Connectors Task 3
        # Orchestrator push_branch: the `pc:` buttons' push uses this gh
        from switchboard.core.github import run_cmd as _run_cmd

        telegram.gh_runner = gh_runner or _run_cmd
        # end Orchestrator push_branch

    # Pair Task 3: a task nobody looks at any more (the focus moved or the
    # stream closed) gets what Telegram held for it.
    def blur(task_ids: list[str]) -> None:
        if telegram is None:
            return
        for task_id in task_ids:
            telegram.flush_held(task_id)

    live.presence = presence
    live.on_blur = blur
    # end Pair Task 3

    # M4 Task 11b: the delivery engine drives deliver tasks (RunManager's
    # workflow guard). Validation never runs unsandboxed: runner_for gives a
    # sandbox or a runner that refuses with the reason.
    # fullaccess: but per repo: with no runner injected the validate step,
    # hooks and test helpers pick `runner_for(config, repo=...)` each time (a
    # full-access repo's runs unsandboxed); None here is that.
    from switchboard.core.github import run_cmd
    from switchboard.workflow.engine import DeliveryEngine

    engine = DeliveryEngine(
        core,
        manager,
        config,
        github=github_auth(config),
        check_runner=check_runner,  # fullaccess (was: or runner_for(config))
        gh_runner=gh_runner or run_cmd,
        monotonic=monotonic or time.monotonic,
        notify_operator=telegram.post_recorded if telegram is not None else None,
    )
    manager.workflow_guard = engine
    # end M4 Task 11b
    # M5 Task 8
    engine.saver_factory = saver_factory
    # end M5 Task 8

    # M4R Task 9: the stall policy takes every heartbeat verdict (spec §4):
    # a manual run's stall is Task 10's, a step run's its workflow's
    # (restart once, then one question). Here, not in RunManager: a bare
    # RunManager keeps M4's `stalled` failure question.
    async def on_stall(verdict: Verdict) -> None:
        # Pair Task 11: run_recovery routes it (a manual run to Task 10's
        # policy, a step run to its workflow; a run waiting for a limit's
        # reset is left alone)
        from switchboard.core import run_recovery

        await run_recovery.on_stall(manager, core.get_run(verdict.run_id), verdict)
        # end Pair Task 11

    manager.stall_handler = on_stall
    manager.notify_operator = telegram.post_recorded if telegram is not None else None
    # end M4R Task 9

    # M4L Task 10: Linear intake (spec §2, §6). Off unless linear_config_dir
    # is set (decided here, at startup); the key is read per poll, never
    # here. SOURCES is process-global: this app's LinearSource replaces any
    # earlier one and is taken out again when the lifespan ends.
    from dataclasses import replace

    from switchboard.linear import intake as linear_intake
    from switchboard.linear.outbox import LinearOutbox
    from switchboard.workflow import intake as workflow_intake

    linear: linear_intake.LinearIntake | None = None
    linear_source: linear_intake.LinearSource | None = None
    if settings.linear_config_dir is not None:
        linear = linear_intake.LinearIntake(
            engine,
            transport=linear_transport,
            # M4S final fix A: a write-back held for a possible leak is posted.
            outbox=LinearOutbox(core, config, notify=engine.notify_operator),
        )
        linear_source = linear_intake.LinearSource(linear.kick)
        workflow_intake.register_source(linear_source)
    else:
        # A record from when Linear was on must not tell the orchestrator
        # it still is (the snapshot reads `on` from it).
        st = linear_intake.PollStatus.from_json(core.get_kv(linear_intake.POLL_KEY))
        if st.on:
            core.set_kv(linear_intake.POLL_KEY, replace(st, on=False).to_json())
    # end M4L Task 10

    # P2b Task 8: GitHub issues intake. Off unless github_issues.enabled (decided
    # here, at startup). Its source is registered for this app's life like
    # LinearSource; the job (poll, then pump the outbox) is registered below
    # with the others. The api is built per call from the daemon's own gh login.
    from switchboard.github_issues import intake as gh_intake
    from switchboard.github_issues.api import IssuesApi

    github_issues: gh_intake.GitHubIssuesIntake | None = None
    github_issues_source: gh_intake.GitHubIssueSource | None = None
    if settings.github_issues.enabled:

        def issues_api() -> IssuesApi | None:
            auth = github_auth(config)
            return None if auth is None else IssuesApi(auth, gh_runner or run_cmd)

        github_issues = gh_intake.GitHubIssuesIntake(core, config, engine, issues_api)
        github_issues_source = gh_intake.GitHubIssueSource(github_issues.kick)
        workflow_intake.register_source(github_issues_source)
        github_issues.refresh_status()
    else:
        # A record from when it was on must not tell the orchestrator it
        # still is (the snapshot reads `on` from it).
        gst = gh_intake.PollStatus.from_json(core.get_kv(gh_intake.POLL_KEY))
        if gst.on:
            core.set_kv(gh_intake.POLL_KEY, replace(gst, on=False).to_json())
    # end P2b Task 8

    # M4b Task 11: stack review tasks carry a `stack_review` task source;
    # registered for this app's life like M4L's LinearSource.
    from switchboard.workflow.stack import intake as stack_intake

    stack_source = stack_intake.StackSource()
    workflow_intake.register_source(stack_source)
    # end M4b Task 11

    # M4R Task 7: operator event hooks (spec §9.5, R19). Each command is
    # checked here (a refusal is logged and the daemon still starts) and
    # again before every run; the pool's workers start with the lifespan and
    # are drained when it ends. Task 11 hands the pool to the engine and sets
    # its on_fatal.
    from switchboard.core import hooks as operator_hooks

    for hook_name, problem in operator_hooks.event_hook_problems(config):
        log.warning(
            "event hook %s is refused until fixed (switchboard.yaml hooks.events): %s",
            hook_name,
            problem,
        )
    event_hooks = operator_hooks.EventHookPool(core, config)
    # end M4R Task 7
    # M4R Task 11: the engine fires the event hooks (question, failed,
    # delivered, cancelled; Tasks 9 and 12 stalled and cap_reached), and a
    # fatal one that fails while its step is open raises hook_failed there.
    engine.event_hooks = event_hooks
    event_hooks.on_fatal = engine.hooks.event_hook_failed
    # end M4R Task 11

    # Pair Task 3: the orchestrator's wake (set below when it is on): a
    # reply to the operator's own message sends, other wakes' text is Unread.
    wake_ctx: Any = None

    async def send_to_user(text: str) -> None:
        if telegram is not None:
            wake_kind = wake_ctx.kind if wake_ctx is not None else None
            await telegram.send_to_user(text, wake=wake_kind)
        else:
            core.record_message("orch_to_user", "web", text)

    # repolish Task 18: notices are not replies (spec §13.2).
    async def send_notice(text: str, *, event: str | None = None) -> None:
        # Pair Task 4: `event` names the notice's attention kind
        if telegram is not None:
            await telegram.send_to_user(text, kind="notice", event=event)
        else:
            core.record_message("orch_to_user", "web", text, kind="notice")

    # end repolish Task 18

    # M3c Task 3: account health. Notices go where the orchestrator's go
    # (Telegram, else the web messages); a recovery pumps the queue.
    # M3c Task 6 fixes: fix lines name this config dir (--config); M3c Task
    # 10 fixes: the dashboard's too.
    config_hint = os.path.abspath(config.config_dir) if config.config_dir else None
    monitor: HealthMonitor | None = None
    if probing:
        monitor = HealthMonitor(
            core,
            config.accounts,
            prober or AccountProber(config),
            interval=timedelta(minutes=settings.health_interval_minutes),
            notify=send_notice,  # repolish Task 18
            on_recovered=manager.pump_queue,
            config_hint=config_hint,
        )
        manager.health = monitor  # M3c Task 4: auth vs limit on a run failure

    async def health_forever(hm: HealthMonitor) -> None:
        # Its own loop, not the queue tick: a check can take up to its cap,
        # and the queue and stall checks must not wait for it. The first
        # check runs at once, so startup never waits for a probe.
        while True:
            try:
                await hm.tick()
            except Exception:
                log.exception("account health check failed; will retry")
            await asyncio.sleep(HEALTH_TICK_SECONDS)

    # end M3c Task 3

    orchestrator: Orchestrator | None = None
    chat: Callable[..., Awaitable[None]] | None = None  # 051 Task 3: session=
    if settings.orchestrator_on:
        factory = brain_factory or claude_brain_factory(config)
        # M4 Task 16: one wake context, set by the Orchestrator around each
        # turn and read by the tools (create_delivery starts only in a user
        # message wake).
        from switchboard.orchestrator.agent import WakeContext

        wake = WakeContext()
        wake_ctx = wake  # Pair Task 3
        brain = factory(
            OrchestratorTools(
                manager,
                send_to_user,
                engine=engine,
                wake=wake,
                linear=linear,  # M4L Task 10
                github_issues=github_issues,  # P2b Task 8
                gh_runner=gh_runner,  # Orchestrator repo tools
            )
        )
        # orchestrator failover: each wake runs on the configured account
        # while it is ready, else on another ready Claude account.
        from switchboard.orchestrator.account import OrchestratorAccounts

        def use_account(account: Any) -> None:
            switch = getattr(brain, "use_account", None)
            if switch is not None:
                keep = model_key_envs(config).get(account.config_dir, ())
                switch(account.config_dir, keep)

        # Default close timeout: it must cover ClaudeBrain's close budget.
        orch = orchestrator = Orchestrator(
            core,
            brain,
            warn_user=send_notice,  # repolish Task 18
            repos=lambda: config.repos,  # M3c Task 10: repos added mid-session
            wake=wake,
            accounts=OrchestratorAccounts(core, config, use_account),
            attachments_dir=settings.attachments_dir,  # attachments Task 3
            replay_after_limit=settings.orchestrator_replay_after_limit,  # 078
        )
        # end M4 Task 16
        manager.listeners.append(orch.listener)
        # One ordered path for user messages: every producer records its row
        # and calls Orchestrator.user_message with its id in the same
        # event-loop step, so the wake queue is in rowid order.
        if telegram is not None:
            telegram.on_user_text = orch.user_message
            telegram.on_new_session = orch.new_session  # 051 Task 3: /new

        # attachments Task 2: the staged files the message sends are claimed
        # with its row (ValueError: an id refused, nothing recorded). Empty by
        # default: the Issues page's "Start work" message carries no files.
        async def chat_to_orchestrator(
            text: str,
            attachment_ids: Sequence[str] = (),
            session: str | None = None,  # 051 Task 3
        ) -> None:
            # 051 Task 3: the session on screen becomes current first (§4)
            # (NotFound for an unknown one; waits for a running turn)
            if session is not None:
                await orch.switch_session(session)
            # end 051 Task 3
            row = core.record_message(
                "user_to_orch", "api", text, attachment_ids=attachment_ids
            )
            await orch.user_message(text, row.id)

        chat = chat_to_orchestrator

    # 031 Task 7: a composed task's wakes (compose/wakes.py): only with compose
    # on and an orchestrator to wake; None keeps every path as it was.
    compose_waker: Any = None
    if orchestrator is not None and settings.compose.enabled:
        from switchboard.compose.wakes import ComposeWaker

        compose_waker = ComposeWaker(
            core,
            orchestrator,
            core.clock,
            settings.compose,  # 057
        )
        orchestrator.compose = compose_waker
        manager.compose_waker = compose_waker
        engine.compose_waker = compose_waker
        # 031 Task 8: it notifies the questions a turn's end raises
        compose_waker.engine = engine
        # end 031 Task 8
        # 057 D5, D6: a routine task wake's session (model, slim)
        from switchboard.compose.wakes import wake_choice

        orchestrator.wake_choice = lambda event: wake_choice(core, settings, event)
        compose_waker.repos = config.repos
    # end 031 Task 7

    # M4 Task 11b: after the orchestrator's listener (never awaits advance).
    manager.listeners.append(engine.listener)
    # end M4 Task 11b

    # M4 Task 13a: routine questions go to the operator at once while the
    # orchestrator is off or degraded, else after routine_answer_minutes
    # (the tick below). The router only schedules; it never awaits.
    from switchboard.workflow import routine

    def orchestrator_up() -> bool:
        return orchestrator is not None and orchestrator.available

    routine_router = routine.RoutineRouter(manager, orchestrator_up)
    manager.listeners.append(routine_router.listener)
    # orchestrator first: a run's decision and failure questions too, while
    # the orchestrator is up (core/runs.RunManager._first)
    manager.orchestrator_first = orchestrator_up

    async def escalate_routine_questions() -> None:
        await routine.escalate_overdue(
            manager,
            minutes=settings.delivery.routine_answer_minutes,
            orchestrator_up=orchestrator_up(),
        )

    # end M4 Task 13a

    # 075c: question deadlines (workflow/deadlines.py). The reminder is a
    # task-less interrupt (it never replaces the question's own item); the
    # auto-answer notice is a quiet item on the question's task. Both name
    # the question, so a Telegram reply to them answers (or corrects) it.
    from switchboard.workflow import deadlines as question_deadlines

    async def question_notice(
        text: str,
        *,
        event: str,
        task_id: str | None = None,
        question_id: str | None = None,
    ) -> None:
        quiet = event == question_deadlines.NOTICE_EVENT
        if telegram is not None:
            await telegram.send_to_user(
                text, kind="notice", event=event, question_id=question_id,
                task_id=task_id if quiet else None,
            )  # fmt: skip
        else:
            core.record_message(
                "orch_to_user", "web", text, kind="notice", question_id=question_id
            )

    # end 075c

    # P1 Task 7: the job runner (jobs/runner.py); spare_quota is its one job
    # for now. Its tick has its own try, after the other work.
    from switchboard.jobs import spare_quota
    from switchboard.jobs.runner import Job, JobRunner

    job_runner = JobRunner(core)
    # 056 Task 3: the config's budget mode and frugal model, for every reader
    from switchboard.core import spend

    spend.remember_config(core, config.settings)
    # end 056 Task 3
    # 056 Task 4: the expensive-task notes and the spend caps, every minute
    from switchboard.core import spend_watch

    async def run_spend_watch(job_core: Any, now: Any) -> None:
        await spend_watch.check(job_core, config.settings, manager)

    job_runner.register(Job("spend_watch", spend_watch.EVERY, run_spend_watch))
    # end 056 Task 4

    async def run_spare_quota(job_core: Any, now: Any) -> None:
        await spare_quota.run(job_core, now, manager=manager, config=config)

    job_runner.register(Job("spare_quota", spare_quota.EVERY, run_spare_quota))
    # end P1 Task 7

    # P1 Task 8: the monthly prompt-cache TTL check
    from switchboard.jobs import cache_ttl_job

    async def run_cache_ttl(job_core: Any, now: Any) -> None:
        # Pair Task 4 (noise fix 11): advice to change a setting
        async def advise(text: str) -> None:
            await send_notice(text, event=cache_ttl_job.EVENT)

        await cache_ttl_job.run(job_core, now, notify=advise, config=config)

    job_runner.register(Job("cache_ttl", cache_ttl_job.EVERY, run_cache_ttl))
    # end P1 Task 8

    # P1 Task 2: a workspace kept after a failed removal is swept without a
    # restart (the startup sweep covers the daemon dying mid-close).
    async def run_workspace_sweep(job_core: Any, now: Any) -> None:
        await workspace_sweep.sweep_closed_workspaces(job_core, engine.hooks, now)

    job_runner.register(
        Job("workspace_sweep", workspace_sweep.EVERY, run_workspace_sweep)
    )
    # end P1 Task 2

    # P2 Task 3: the PR watcher (sb/prwatch). Its notices are recorded rows
    # posted after the commit: through Telegram (with buttons) when it is
    # on, else the web messages alone. `poll_one` ("check now") uses the
    # binding; the job polls every due watch, one at a time.
    from switchboard.prwatch import delta as prwatch_delta  # P2 Task 8
    from switchboard.prwatch import notices as prwatch_notices
    from switchboard.prwatch import poller as prwatch_poller

    def post_watch_notice(message_id: str, buttons: list[tuple[str, str]]) -> None:
        assert telegram is not None
        # Pair Task 3: the item notify_once_tx recorded with the row
        item = attention_store.item_for_message(core, message_id)
        if not buttons or item is None:
            telegram.post_recorded(message_id)  # gates a row with no item
            return
        # end Pair Task 3
        from switchboard.text import truncate

        row = core.get_message(message_id)
        telegram.post(
            truncate(row.text, f"{telegram.base_url}/"),
            item=item,  # Pair Task 3
            buttons=[[{"text": t, "callback_data": d} for t, d in buttons]],
            message_id=message_id,
        )

    prwatch_notices.bind_poster(
        core, post_watch_notice if telegram is not None else None
    )
    # fullaccess: the .git/config warning's notice reaches the phone too, and
    # the orchestrator's chores (host commands, the restart) get their homes
    from switchboard.core import restart as core_restart
    from switchboard.orchestrator.host_command import HostCommands

    worktrees.bind_notice_poster(
        core, telegram.post_recorded if telegram is not None else None
    )
    manager.telegram_configured = telegram is not None
    host_commands = manager.host_commands = HostCommands(settings.db_path.parent)
    restarter = manager.restarter = core_restart.Restarter(
        core, config, manager, hosts=host_commands
    )
    restarted = core_restart.on_start(core, config)
    # end fullaccess
    # 060 self-restart: the daemon pulls its checkout and restarts itself
    from switchboard.config import self_update_enabled
    from switchboard.core import self_update as core_self_update

    updater = (
        core_self_update.build(core, config, restarter)
        if self_update_enabled(settings)
        else None
    )
    # end 060 self-restart
    # 077 Task 9: the PR reviewer, only with pr-review.yaml `enabled: true`;
    # a bad file or a missing Slack token is one Home notice, never a failed
    # start
    from switchboard.pr_review import service as pr_review_service

    pr_reviewer, pr_review_notice = pr_review_service.from_config(
        core, config, restarter=restarter
    )
    manager.pr_reviewer = pr_reviewer  # 077 F2: GET /api/pr-reviews reads it
    # end 077 Task 9
    prwatch_delta.bind(core, config)  # P2 Task 8
    # 055 Task 5: the review conversation on GitHub
    from switchboard.review_gh import flow as review_flow

    review_flow.bind(core, manager, config, gh_runner or run_cmd)
    # end 055 Task 5
    # 073 Human QA: the tester's answer reaches the builder and the orchestrator
    from switchboard.compose import qa as compose_qa

    compose_qa.bind(core, manager)
    # end 073
    manager.gh_runner = gh_runner or run_cmd  # agents push
    # 013: Core runs an approved plan's tasks (compose/plan_run.py)
    from switchboard.compose import plan_run

    plan_run.bind(
        core, manager, config, gh_runner or run_cmd, engine=engine,
        waker=compose_waker,
    )  # fmt: skip
    # end 013
    prwatch_poller.bind(
        core,
        settings=lambda: config.settings.pr_watch,
        auth=github_auth(config),
        runner=gh_runner or run_cmd,
    )
    # 081: the CI watcher reads the live settings and the repos' ci rules
    from switchboard.prwatch import ci_watch as prwatch_ci

    prwatch_ci.bind(core, config)
    # end 081

    # P2 Task 9: the merge hook drafts builds through the delivery engine.
    from switchboard.prwatch import merge_next as prwatch_merge_next

    prwatch_merge_next.bind(core, engine)
    # end P2 Task 9

    async def run_pr_watch(job_core: Any, now: Any) -> None:
        await prwatch_poller.poll_due(
            job_core,
            config.settings.pr_watch,
            github_auth(config),
            now=now,
            runner=gh_runner or run_cmd,
        )

    job_runner.register(Job("pr_watch", prwatch_poller.EVERY, run_pr_watch))
    # 091 Task 5: native sessions get their waiting wakes when idle
    from switchboard.native import wakes as native_wakes

    native_wakes.bind(core, manager, config)

    async def run_native_wakes(job_core: Any, now: Any) -> None:
        await native_wakes.deliver_due(manager)

    job_runner.register(Job("native_wakes", native_wakes.EVERY, run_native_wakes))
    # end 091 Task 5
    # end P2 Task 3
    # P2 Task 7: the judge, one queued judgement per run (FIFO); a judgement
    # left running by a stopped daemon is queued again first.
    from switchboard.prwatch import judge as prwatch_judge

    prwatch_judge.requeue_running(core)
    judge = judge_client or prwatch_judge.ClaudeSdkJudge(core, config)

    async def run_pr_judge(job_core: Any, now: Any) -> None:
        if config.settings.pr_watch.judge_enabled:
            from switchboard.core import knobs  # 054 Task 2: the review model

            await prwatch_judge.run_next(
                job_core,
                judge,
                knobs.section(job_core, config.settings, "pr_watch"),
                now=now,
            )

    job_runner.register(Job("pr_watch_judge", prwatch_judge.EVERY, run_pr_judge))
    # end P2 Task 7

    # P2b Task 8: poll GitHub issues, then pump their comments. `kick()` clears
    # the job's last_run, so a delivery milestone runs it on the next tick.
    if github_issues is not None and github_issues_autopoll:
        from switchboard.github_issues import job as gh_job
        from switchboard.github_issues.outbox import GhIssueOutbox

        gh_outbox = GhIssueOutbox(core, config)

        async def run_github_issues(job_core: Any, now: Any) -> None:
            await gh_job.poll_and_pump(job_core, github_issues, gh_outbox, now)

        job_runner.register(
            Job(
                "github_issues",
                timedelta(seconds=settings.github_issues.poll_seconds),
                run_github_issues,
            )
        )
    # end P2b Task 8
    # P5a Task 9: the improvement jobs (miner, scout, ux, bucket list).
    from switchboard.improve.schedule import ImproveJobs

    improve_jobs = ImproveJobs(core, engine, config)
    improve_jobs.register(job_runner)
    # end P5a Task 9
    # 054 Task 3: the nightly scorecard report and the knob sync (crew on only)
    from switchboard.jobs import crew_jobs

    crew_rules_start = crew_jobs.register(
        job_runner, config, gh_runner=gh_runner or run_cmd
    )
    # end 054 Task 3
    # 088 T7: the platform crew snapshot job and its sitting refresh
    from switchboard.jobs import crew_platform_jobs

    crew_platform_jobs.register(
        job_runner,
        config,
        gh_runner=manager.gh_runner,  # 088 T9
        manager=manager,  # 088 T17
    )
    # end 088 T7
    # 086 T7: the notification monitor, every minute; its one notice (on a
    # change to fail while sends go out) is a Core notice to Telegram
    from switchboard.core import notify_watch

    notify_watch.mark_started(core, core.clock())  # the GET's monitor window

    def post_monitor_notice(text: str) -> None:
        with core.tx():
            message_id = prwatch_notices.record_notice_tx(core, text)
        prwatch_notices.post(core, message_id)

    async def run_notify_watch(job_core: Any, now: Any) -> None:
        notify_watch.run_job(
            job_core,
            now,
            presence=presence,
            configured=telegram is not None,
            base_url=settings.base_url,
            post=post_monitor_notice,
        )

    job_runner.register(Job(notify_watch.JOB, notify_watch.EVERY, run_notify_watch))
    # end 086 T7
    # 086 T8: web push as a pointer, every 30 s, only while push is on
    if pusher is not None:
        from switchboard.core import web_push

        web_push.bind(core, pusher)
        bound_pusher = pusher

        async def run_push_notify(job_core: Any, now: Any) -> None:
            await web_push.run_job(
                job_core, now, presence=presence, pusher=bound_pusher
            )

        job_runner.register(Job(web_push.JOB, web_push.EVERY, run_push_notify))
    # end 086 T8
    # 087 T7: doc pages, one page per 30 s run, only while the flag is on
    # (R24). The model boundary is bound as the judge's is (tests: a fake on
    # `manager.doc_pages_model`); the figure renderer is found on first use.
    if settings.doc_pages.enabled:
        from switchboard.core.model_call import ModelClient
        from switchboard.docpages import job as doc_pages_job

        doc_pages_job.recover(core)
        manager.doc_pages_model = ModelClient(core, config)

        async def run_doc_pages(job_core: Any, now: Any) -> None:
            await doc_pages_job.run_job(manager, now)

        job_runner.register(Job(doc_pages_job.JOB, doc_pages_job.EVERY, run_doc_pages))
    # end 087 T7
    # 088 T13: `switchboard crew-loop` writes requests; this consumes them
    if settings.crew_platform.enabled:
        from switchboard.core import crew_loops

        async def run_crew_loop_pump(job_core: Any, now: Any) -> None:
            await crew_loops.pump(manager)

        job_runner.register(
            Job("crew_platform.pump", timedelta(seconds=1), run_crew_loop_pump)
        )
    # end 088 T13

    async def tick_forever() -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                # M3c Task 9: pick up `repo add` (CLI, API) and hand edits of
                # repos.yaml; an invalid file keeps the current list.
                # M3c Task 9 fixes: additive while open tasks use an alias.
                config.reload_repos(in_use=aliases_in_use(core))
                # end M3c Task 9
                # 016 salvage: host memory, before anything starts a worker
                hp = settings.host_pressure
                if (
                    hp.red_free_gib
                    or hp.yellow_free_gib
                    or hp.red_free_disk_gib
                    or hp.yellow_free_disk_gib
                    or hp.red_load_ratio
                    or hp.yellow_load_ratio
                ):
                    from switchboard.core import host_pressure

                    free = disk = load = None
                    if hp.red_free_gib or hp.yellow_free_gib:
                        free = await asyncio.to_thread(host_pressure.read_free_bytes)
                    if hp.red_free_disk_gib or hp.yellow_free_disk_gib:
                        disk = await asyncio.to_thread(
                            host_pressure.read_free_disk,
                            config.db_path.parent,
                            config.worktree_root,
                        )
                    if hp.red_load_ratio or hp.yellow_load_ratio:
                        load = host_pressure.read_load_ratio()
                    host_pressure.observe(core, hp, free, disk, load)
                    if hp.checkpoint_on_red:
                        await host_pressure.request_checkpoints(core, manager)
                # end 016 salvage
                await manager.pump_queue()
                await manager.check_stalls()
                # M4R Task 4: agent time (spec §7.2), after the stall check so
                # a run it stopped adds nothing, before the caps (Task 12).
                from switchboard.core import usage as task_usage

                task_usage.add_agent_seconds(core, core.clock())
                # end M4R Task 4
                # M4R Task 12: the caps (spec §7.4), on the time just added;
                # a run reaching one is stopped in the background.
                await engine.check_budgets()
                # end M4R Task 12
                # M5 Task 18: a workflow parked on an executor problem whose
                # executor changed (`workflow executor <id> python`) is kicked.
                engine.rekick_executor_waits()
                # end M5 Task 18
            except Exception:
                log.exception("switchboard tick failed; will retry")
            # 052 Task 3: crew stops not sent yet, and stop-all from outside
            try:
                await manager.crew_tick()
            except Exception:
                log.exception("crew tick failed; will retry")
            # end 052 Task 3
            # P2c Task 3: helper requests waiting for capacity are retried;
            # one past its wait or timeout (from its created_at) ends.
            try:
                await manager.tick_helpers()
            except Exception:
                log.exception("helper tick failed; will retry")
            # end P2c Task 3
            # 047 Task 3: a jam quiet for a week has its idle run stopped
            try:
                from switchboard.jams import service as jam_service

                await jam_service.tick(manager)
            except Exception:
                log.exception("jam tick failed; will retry")
            # end 047 Task 3
            # M4 Task 13a: its own try, so a failed tick above never keeps a
            # routine question from the operator (and vice versa).
            try:
                await escalate_routine_questions()
            except Exception:
                log.exception("routine question escalation failed; will retry")
            # end M4 Task 13a
            # 075c: question deadlines (reminders, low-risk auto-answers)
            try:
                await question_deadlines.sweep(
                    manager, settings, notify=question_notice
                )
            except Exception:
                log.exception("the question deadline sweep failed; will retry")
            # end 075c
            # yolo mode: a grant made outside the daemon (`switchboard grants
            # add`, a repos.yaml yolo turned on) answers the permission
            # questions already waiting that it covers.
            try:
                await manager.apply_grants()
            except Exception:
                log.exception("applying permission grants failed; will retry")
            # end yolo mode
            # P1 Task 7: due jobs; a failing job never stops the tick.
            try:
                await job_runner.tick(core.clock())
            except Exception:
                log.exception("job runner tick failed; will retry")
            # end P1 Task 7
            # Orchestrator push_branch: push questions whose task closed or
            # whose branch moved on close themselves
            try:
                from switchboard.orchestrator import push_ci

                await push_ci.sweep(core, config)
            except Exception:
                log.exception("closing stale push questions failed; will retry")
            # end Orchestrator push_branch
            # 031 Task 7: composed tasks' waits past their deadline wake once
            if compose_waker is not None:
                try:
                    await compose_waker.tick()
                except Exception:
                    log.exception("composed task wait timeouts failed; will retry")
            # end 031 Task 7
            # 013 D3: running plans start what capacity now allows
            await plan_run.tick(core)
            # end 013
            # Pair Task 3: held Telegram texts whose burst or focus ended (the
            # channel's own timers do this too; the tick is the backstop)
            if telegram is not None:
                try:
                    telegram.recheck_held()
                except Exception:
                    log.exception("re-checking held Telegram texts failed")
            # end Pair Task 3

    async def close_live_sessions() -> None:
        # Leave DB statuses alone so recover() resumes these runs on next boot.
        for run in core.list_runs(statuses=("running", "waiting", "idle")):
            runtime = runtimes.get(run.runtime)
            try:
                if runtime is not None and runtime.has_session(run.id):
                    await runtime.close(run.id)
            except Exception:
                log.exception("closing session of run %s failed", run.id)

    # attachments Task 2
    async def sweep_attachments_once() -> None:
        from switchboard.core import attachments

        try:
            await attachments.sweep_staged(core, settings.attachments_dir, core.clock())
        except Exception:
            log.exception("the staged attachments sweep failed")

    # end attachments Task 2

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # 031 Task 14 (D3): open Deliver workflows are retired (work kept)
        # before anything recovers: no run of theirs is resumed
        from switchboard.compose.retire_deliver import retire_open_deliveries

        retire_open_deliveries(engine)
        # end 031 Task 14
        # Orchestrator control: a paused delivery's run is held before
        # recovery resumes live runs (its turn ended with the old daemon).
        from switchboard.workflow import control as delivery_control

        delivery_control.hold_on_restart(core)
        # end Orchestrator control
        await manager.recover()
        # M4R Task 5: running runs resume their heartbeat from its snapshot
        # with every clock at now: a restart never fires a stall by itself.
        manager.heartbeat.resume_from_snapshots(core.clock())
        # end M4R Task 5
        # M5 Task 8: LangGraph's acceptance, only when needed (E25), before
        # any workflow is kicked; engine.stop() closes its store.
        await engine.start_executors(env=env)
        # end M5 Task 8
        # M4 Task 11b: only kicks (plan review I11); never awaits advance.
        engine.recover()
        # end M4 Task 11b
        # 075c: a deadline that passed while the daemon was down gets a
        # reminder and a fresh grace period, never an answer at startup
        try:
            await question_deadlines.on_startup(
                manager, settings, notify=question_notice
            )
        except Exception:
            log.exception("the question deadline startup grace failed")
        # end 075c
        # P5a Task 9 (ruling R10): findings a crash left `starting`.
        try:
            from switchboard.improve.schedule import recover_starting

            recover_starting(core)
        except Exception:
            log.exception("resetting starting improvement findings failed")
        # end P5a Task 9
        # 075d: jobs the old daemon was running end `failed`
        try:
            job_store.fail_interrupted(core)
        except Exception:
            log.exception("failing the interrupted jobs failed")
        # 048 Task 2: agent sessions a crash left running end `failed`
        try:
            from switchboard.core import agent_sessions

            agent_sessions.recover(core)
        except Exception:
            log.exception("ending the agent sessions left running failed")
        # end 048 Task 2
        # P1 Task 2: closed tasks' leftover worktrees and port blocks.
        try:
            await workspace_sweep.sweep_closed_workspaces(
                core, engine.hooks, core.clock()
            )
        except Exception:
            log.exception("the startup workspace sweep failed")
        # end P1 Task 2
        await manager.pump_queue()
        # 031 Task 9: composed tasks resume from their notebooks (B-R18),
        # after the agents' runs are re-attached and before the operator's
        # messages are replayed; the orchestrator's queue is not running yet
        if compose_waker is not None:
            try:
                from switchboard.compose import recover as compose_recover

                await compose_recover.recover(core, compose_waker, core.clock())
            except Exception:
                log.exception("the composed tasks were not recovered")
        # end 031 Task 9
        # Before anything polls: replayed user messages go ahead of new ones,
        # and questions lost from the in-memory outbox are queued again.
        if orchestrator is not None:
            await orchestrator.recover()
        if telegram is not None:
            telegram.resend_undelivered()
        background = [asyncio.create_task(tick_forever())]
        # 054 v1.2: Switchboard's rule files registered with crew at start
        # (crew on only); a failure is tried again at each knob sync
        if crew_rules_start is not None:
            background.append(asyncio.create_task(crew_rules_start()))
        # end 054 v1.2
        # 052 v1.1: crew's stop-all file, one stat() a second, so a stop-all
        # from the operator's shell interrupts at once, not at the next tick
        if manager.crew is not None:
            background.append(asyncio.create_task(manager.crew.watch_forever(manager)))
        # end 052 v1.1
        # fullaccess: a pending restart goes once idle; a restart says so
        background.append(asyncio.create_task(restarter.watch_forever()))
        if restarted is not None:
            try:
                # 060 self-restart: what changed, when the restart says
                await send_to_user(core_restart.restarted_text(core))
            except Exception:
                log.exception("could not say the daemon restarted")
        # end fullaccess
        if updater is not None:  # 060 self-restart
            background.append(asyncio.create_task(updater.forever()))
        # attachments Task 2: staged uploads a day old (never sent) go, once,
        # beside the startup work (it never delays recovery or the queue).
        background.append(asyncio.create_task(sweep_attachments_once()))
        # end attachments Task 2
        if monitor is not None:  # M3c Task 3; cancelled (probes killed) on exit
            background.append(asyncio.create_task(health_forever(monitor)))
        if telegram is not None:
            background.append(asyncio.create_task(telegram.send_loop()))
            background.append(asyncio.create_task(telegram.poll_loop()))
            # 086 T7: the monitor sees a reader task that ended
            poll_task = app.state.telegram_poll_task = background[-1]
            notify_watch.bind_reader(core, lambda: not poll_task.done())
            # end 086 T7
        if orchestrator is not None:
            background.append(asyncio.create_task(orchestrator.run_forever()))
        # M4L Task 10: poll, then pump the outbox; a kick pumps sooner.
        if linear is not None and linear_autopoll:
            background.append(asyncio.create_task(linear.forever()))
        # end M4L Task 10
        # 077 Task 9: a reviewer that cannot start is off, said once
        reviewer_on = False
        review_notice = pr_review_notice
        if pr_reviewer is not None:
            try:
                await pr_reviewer.start()
                reviewer_on = True
            except Exception as error:
                log.warning("the PR reviewer did not start: %s", type(error).__name__)
                review_notice = pr_review_service.start_failed_text(error)
                with contextlib.suppress(Exception):
                    await pr_reviewer.stop()
        if review_notice is not None:
            try:
                await send_notice(review_notice)
            except Exception:
                log.exception("could not send the PR review notice")
        # end 077 Task 9
        # 083 S2: the snapshots read since start, every 5 min
        background.append(asyncio.create_task(snapshots.forever()))
        # end 083 S2
        # 090 final fix: the jobs beside the snapshots (My PRs' settle), read or not
        background.append(asyncio.create_task(snapshots.jobs_forever()))
        # end 090 final fix
        event_hooks.start()  # M4R Task 7
        try:
            yield
        finally:
            # 077 Task 9: no Slack socket or review outlives the loop
            if pr_reviewer is not None and reviewer_on:
                try:
                    await pr_reviewer.stop()
                except Exception:
                    log.exception("stopping the PR reviewer failed")
            # end 077 Task 9
            live.stop()
            run_live.stop()  # workspace Task 2
            await host_commands.stop()  # fullaccess: its group is killed
            for task in background:
                await _stop(task)
            await snapshots.stop()  # 083 S2: no fetch outlives the loop
            # Pair Task 3: no held-text timer outlives the loop
            if telegram is not None:
                telegram.cancel_timers()
            # end Pair Task 3
            await job_runner.shutdown()  # final-fix 6: jobs in flight end
            # M4R Task 5: heartbeat probes still in flight are dropped.
            try:
                await manager.heartbeat.stop()
            except Exception:
                log.exception("stopping the heartbeat probes failed")
            # end M4R Task 5
            # M4L Task 10: no kick may reach this app's loop after it stops.
            if linear_source is not None:
                workflow_intake.unregister_source(linear_source)
            # end M4L Task 10
            # P2b Task 8
            if github_issues_source is not None:
                workflow_intake.unregister_source(github_issues_source)
            # end P2b Task 8
            # M4b Task 11
            workflow_intake.unregister_source(stack_source)
            # end M4b Task 11
            # M3c Task 10: a clone in flight is cancelled (moved aside, and
            # recorded as failed), not left running past shutdown; M3c Task 10
            # fixes: "Check now" probes and the picker's listing too.
            await repo_adds.stop()
            await job_store.stop(core)  # 075d
            if orchestrator is not None:
                await orchestrator.close()
            # M4 Task 11b: kicked workflow work stops before sessions close.
            await engine.stop()
            # end M4 Task 11b
            # M4R Task 7: hooks the engine fired get a moment, then are killed.
            await event_hooks.drain(operator_hooks.DRAIN_SECONDS)
            # end M4R Task 7
            await close_live_sessions()
            if telegram_api is not None:
                try:
                    await telegram_api.close()
                except Exception:
                    log.exception("closing the Telegram client failed")

    # No /docs, /redoc or /openapi.json on the daemon: the schema is exported
    # offline (`switchboard openapi`, app.openapi() still works) and the
    # interactive docs would be an unauthenticated page on the tailnet.
    app = FastAPI(
        title="Switchboard",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    install_error_handlers(app)
    app.include_router(
        api_router(
            manager,
            chat=chat,
            streams=live,
            transcript_streams=run_live,  # workspace Task 2
            # M3c Task 10: "Check now", the GitHub picker and POST /repos.
            health=monitor,
            github=github_auth(config),
            repo_adds=repo_adds,
            config_hint=config_hint,  # M3c Task 10 fixes
            engine=engine,  # M4 Task 17
            linear=lambda: getattr(app.state, "linear", None),  # M4L Task 11
            ask_client=lambda: getattr(app.state, "ask_client", None),  # 048 Task 4
            # 083 S2
            snapshots=snapshots,
            issues_sources=lambda: getattr(app.state, "issues_sources", None),
            # end 083 S2
        ),
        prefix="/api",
    )
    # Pair Task 3: POST /api/focus (+ Task 5's ack), behind the API's guards
    from switchboard.web.attention_api import attention_router
    from switchboard.web.auth import require_login, require_same_origin

    app.include_router(
        attention_router(core, presence, blur),
        prefix="/api",
        dependencies=[Depends(require_login(settings)), Depends(require_same_origin)],
    )
    # end Pair Task 3
    # Connectors Task 3: the connector write approvals, behind the same guards
    from switchboard.web.connector_approvals_api import connector_approvals_router

    app.include_router(
        connector_approvals_router(connector_approvals),
        prefix="/api",
        dependencies=[Depends(require_login(settings)), Depends(require_same_origin)],
    )
    # end Connectors Task 3
    # 049 Task 6: the MCP install cards, behind the same guards
    from switchboard.web.mcp_installs_api import mcp_installs_router

    app.include_router(
        mcp_installs_router(mcp_installer),
        prefix="/api",
        dependencies=[Depends(require_login(settings)), Depends(require_same_origin)],
    )
    # end 049 Task 6
    # Orchestrator push_branch: the agent/CI push question's Allow / Deny
    from switchboard.web.push_ci_api import push_ci_router

    app.include_router(
        push_ci_router(core, config, gh_runner or run_cmd),
        prefix="/api",
        dependencies=[Depends(require_login(settings)), Depends(require_same_origin)],
    )
    # end Orchestrator push_branch
    # 051 Task 3: the chat's sessions, behind the same guards
    from switchboard.web.chat_sessions_api import chat_sessions_router

    app.include_router(
        chat_sessions_router(core, orchestrator),
        prefix="/api",
        dependencies=[Depends(require_login(settings)), Depends(require_same_origin)],
    )
    # end 051 Task 3
    dist = settings.dashboard_path
    built = dashboard_built(dist)
    if built:
        app.include_router(dashboard_router(dist, settings))
    else:
        log.info("no dashboard build at %s; / serves the M1 pages", dist)
    app.include_router(pages_router(manager, dashboard=built))
    app.state.dashboard = built
    app.state.telegram = telegram
    app.state.restarter = restarter  # fullaccess: cli serve re-execs
    app.state.orchestrator = orchestrator
    app.state.compose_waker = compose_waker  # 031 Task 7
    app.state.streams = live
    app.state.transcript_streams = run_live  # workspace Task 2
    app.state.presence = presence  # Pair Task 3
    app.state.connector_approvals = connector_approvals  # Connectors Task 3
    app.state.mcp_installer = mcp_installer  # 049 Task 6
    app.state.health = monitor  # M3c Task 3
    # P1 Task 7: later tasks register their jobs on it
    app.state.jobs = job_runner
    # end P1 Task 7
    # P5a Task 9
    app.state.improve_jobs = improve_jobs
    # end P5a Task 9
    app.state.engine = engine  # M4 Task 11b
    app.state.snapshots = snapshots  # 083 S2
    app.state.routine_router = routine_router  # M4 Task 13a
    app.state.linear = linear  # M4L Task 10 (None: Linear is off)
    # P2b Task 8 (None: GitHub issues are off)
    app.state.github_issues = github_issues
    app.state.github_issues_source = github_issues_source
    # end P2b Task 8
    app.state.event_hooks = event_hooks  # M4R Task 7
    app.state.send_to_user = send_to_user  # repolish Task 18
    app.state.send_notice = send_notice  # repolish Task 18
    return app, manager
