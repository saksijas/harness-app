"""Isolation options (env + bash sandbox) for Claude agent sessions.

Shared by the worker runtime and the orchestrator brain so both build the CLI
environment and sandbox the same way.
"""

from collections.abc import Mapping, Sequence  # agents gh: Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.config import SandboxConfig
from switchboard.runtimes.egress import EgressPlan, hop_env, proxy_port  # M4S Task 11

# M4S Task 19
from switchboard.runtimes.env import (
    MODEL_CREDENTIAL_ENVS,
    SECURESTORAGE_ENV,  # Fix accounts-live
    full_access_overrides,  # fullaccess
    scrubbed_overrides,
)
from switchboard.runtimes.repo_context import claude_env, claude_settings

# end M4S Task 19

# M3c Task 11
if TYPE_CHECKING:
    from switchboard.runtimes.home_confine import HomeConfinement


def sandbox_settings(
    cfg: SandboxConfig,
    *,
    git_dir: Path | None = None,
    deny_read: Sequence[Path] = (),
    allow_read: Sequence[Path] = (),  # M3c Task 11
    allowed_domains: Sequence[str] | None = None,  # M4S Task 11
    http_proxy_port: int | None = None,  # M4S Task 11
) -> dict[str, Any] | None:
    """The `sandbox` settings object for ClaudeAgentOptions, or None if disabled.

    Passed verbatim into the CLI's --settings JSON, so it may use settings keys
    the SDK's SandboxSettings TypedDict does not list (failIfUnavailable,
    filesystem, filesystem.denyRead); all are in the Claude Code 2.1.285
    settings schema.

    `deny_read`: paths sandboxed commands may not read - the accounts'
    CLAUDE_CONFIG_DIRs (OAuth credentials, session transcripts). It covers
    sandboxed Bash only; the CLI itself and its non-Bash tools are not
    sandboxed (see deploy/README.md, accepted risks).

    `allow_read` (M3c Task 11, laptop mode): paths re-allowed inside a
    `deny_read` region (`filesystem.allowRead`, Claude Code >= 2.1.246; the
    narrower rule wins), see runtimes/home_confine.py.

    `allowed_domains`, `http_proxy_port` (M4S Task 11): the run's own
    `network.allowedDomains` (runtimes/egress.EgressPlan.sandbox_domains,
    which already adds `network_allowed_domains` for builders) and, on a
    server, `network.httpProxyPort`: the namespace proxy becomes the
    sandbox's upstream (spec §5.3). Neither given: the pre-M4S settings.
    """
    if not cfg.enabled:
        return None
    settings: dict[str, Any] = {
        "enabled": True,
        # Otherwise the CLI only warns and runs commands unsandboxed when
        # bubblewrap (Linux) or sandbox-exec (macOS) is unavailable.
        "failIfUnavailable": True,
        # True would approve every sandboxed Bash call before can_use_tool runs.
        "autoAllowBashIfSandboxed": False,
        "allowUnsandboxedCommands": False,
        "excludedCommands": list(cfg.excluded_commands),
        "network": {"allowedDomains": list(cfg.network_allowed_domains)},
    }
    # M4S Task 11
    if allowed_domains is not None:
        settings["network"]["allowedDomains"] = list(allowed_domains)
    if http_proxy_port is not None:
        settings["network"]["httpProxyPort"] = http_proxy_port
    # end M4S Task 11
    # Local binding: listen on localhost ports (macOS only); no new host.
    if cfg.allow_local_binding:
        settings["network"]["allowLocalBinding"] = True
    # end local binding
    filesystem: dict[str, list[str]] = {}
    if git_dir is not None:
        # A worktree's commits write objects and refs into the main repo's .git,
        # outside the worktree. Hooks and config stay read-only: the daemon runs
        # git in that repo as its own user (and with hooks/fsmonitor disabled,
        # see core/worktrees.py).
        filesystem["allowWrite"] = [str(git_dir)]
        filesystem["denyWrite"] = [str(git_dir / "hooks"), str(git_dir / "config")]
    if deny_read:
        filesystem["denyRead"] = list(dict.fromkeys(str(p) for p in deny_read))
    # M3c Task 11
    if allow_read:
        filesystem["allowRead"] = list(dict.fromkeys(str(p) for p in allow_read))
    if filesystem:
        settings["filesystem"] = filesystem
    return settings


def isolation_options(
    config_dir: Path,
    sandbox: SandboxConfig | None,
    *,
    git_dir: Path | None = None,
    deny_read: Sequence[Path] = (),
    home: "HomeConfinement | None" = None,  # M3c Task 11
    egress: EgressPlan | None = None,  # M4S Task 11
    keep_env: Sequence[str] = (),  # M4S Task 19: the account's model_key_env
) -> dict[str, Any]:
    """`env` and `sandbox` keyword arguments for ClaudeAgentOptions.

    The SDK builds the CLI environment as {**os.environ, **options.env}, so
    every daemon secret (config.SECRET_ENVS: bot token, Google client secret,
    VAPID private key) is blanked here. That is defence in depth only and
    depends on app.build popping them from os.environ at startup, plus sudo's
    env_reset for worker_cli. Never copy SWITCHBOARD_* values into this env.

    The session's own `config_dir` is always denied to sandboxed commands,
    first, followed by `deny_read`.

    `home` (M3c Task 11, laptop mode): $HOME and the narrower denies are
    appended to denyRead and its allow list becomes allowRead.

    `egress` (M4S Task 11, runtimes/egress): the run's sandbox domains and
    proxy port, and SB_EGRESS_NS for the sudo hop on a server. None: the
    pre-M4S options (callers that pass nothing are unchanged).

    M4S Task 19 (runtimes/repo_context): auto-memory off in the env
    (`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, set, so an inherited `0` cannot
    force it on) and in `settings` (argv, so it survives sudo's env_reset);
    every model credential is blanked like the other scrubbed names, except
    the `keep_env` names that are model credentials (the account's own
    `model_key_env`): left out of `env`, so the SDK's merge passes the
    daemon's value through. Any other name there is ignored.
    """
    denied = [config_dir, *deny_read]
    # M3c Task 11: `allow_read` is passed only when there is a policy, so the
    # server-mode call is exactly what it was.
    home_kw: dict[str, Any] = {}
    if home is not None:
        denied += home.deny
        home_kw["allow_read"] = home.allow
    # M4S Task 11: home_kw carries every optional sandbox_settings keyword.
    if egress is not None:
        home_kw["allowed_domains"] = egress.sandbox_domains
        home_kw["http_proxy_port"] = proxy_port(egress)
    # end M4S Task 11
    env = {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        SECURESTORAGE_ENV: str(config_dir),  # Fix accounts-live
        **scrubbed_overrides(),
        **hop_env(egress),  # M4S Task 11: {} without a server plan
    }
    # M4S Task 19
    env.update(claude_env())
    for name in keep_env:
        if name in MODEL_CREDENTIAL_ENVS:
            env.pop(name, None)
    # end M4S Task 19
    return {
        "env": env,
        "sandbox": (
            sandbox_settings(sandbox, git_dir=git_dir, deny_read=denied, **home_kw)
            if sandbox is not None
            else None
        ),
        "settings": claude_settings(),  # M4S Task 19
    }


# fullaccess
def full_access_options(
    config_dir: Path,
    keep_env: Sequence[str] = (),
    gh_env: Mapping[str, str] | None = None,  # agents gh
) -> dict[str, Any]:
    """`env`, `sandbox` and `settings` for a full-access build run: no Bash
    sandbox, the operator's environment (only the daemon's secrets and the
    non-kept model credentials blanked), the CLI pinned to the run's account
    (CLAUDE_CONFIG_DIR and the Keychain key), and M4S Task 19's auto-memory
    switch (env and settings) as on every run. `gh_env` (agents gh): the
    run's gh credential env (core/agent_gh.GhCredential.env), last, so the
    daemon's login replaces any operator token."""
    env = {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        SECURESTORAGE_ENV: str(config_dir),
        **full_access_overrides(keep_env),
        **claude_env(),
        **(gh_env or {}),  # agents gh
    }
    return {"env": env, "sandbox": None, "settings": claude_settings()}


# end fullaccess
