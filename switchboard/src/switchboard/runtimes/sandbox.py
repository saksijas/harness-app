"""Isolation options (env + bash sandbox) for Claude agent sessions.

Shared by the worker runtime and the orchestrator brain so both build the CLI
environment and sandbox the same way.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from switchboard.config import SandboxConfig
from switchboard.runtimes.env import scrubbed_overrides


def sandbox_settings(
    cfg: SandboxConfig,
    *,
    git_dir: Path | None = None,
    deny_read: Sequence[Path] = (),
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
    if filesystem:
        settings["filesystem"] = filesystem
    return settings


def isolation_options(
    config_dir: Path,
    sandbox: SandboxConfig | None,
    *,
    git_dir: Path | None = None,
    deny_read: Sequence[Path] = (),
) -> dict[str, Any]:
    """`env` and `sandbox` keyword arguments for ClaudeAgentOptions.

    The SDK builds the CLI environment as {**os.environ, **options.env}, so
    every daemon secret (config.SECRET_ENVS: bot token, Google client secret,
    VAPID private key) is blanked here. That is defence in depth only and
    depends on app.build popping them from os.environ at startup, plus sudo's
    env_reset for worker_cli. Never copy SWITCHBOARD_* values into this env.

    The session's own `config_dir` is always denied to sandboxed commands,
    first, followed by `deny_read`.
    """
    denied = [config_dir, *deny_read]
    return {
        "env": {
            "CLAUDE_CONFIG_DIR": str(config_dir),
            **scrubbed_overrides(),
        },
        "sandbox": (
            sandbox_settings(sandbox, git_dir=git_dir, deny_read=denied)
            if sandbox is not None
            else None
        ),
    }
