"""INFRA-582: the one rule that anchors a CLI invocation's two paths.

Every command needs a state directory and most need a config root (the
checkout whose ``config/*.yaml`` it loads). Both used to default
independently: the state dir to ``~/.local/share/hermes-orchestrator``
in several copies, the config root to ``Path.cwd()`` -- wrong whenever
the cwd is not the config checkout (an issue worktree, ``$HOME``, a
seat folder). :func:`resolve` is the single rule, in order:

1. explicit ``--state-dir`` / ``--repo-root`` (before or after the
   subcommand);
2. ``HARNESS_STATE_DIR`` / ``HARNESS_CONFIG_ROOT``, falling back to the
   ``HERMES_`` spellings (:func:`command_names.env`);
3. the state dir default, :func:`config.default_state_dir`;
4. the config root the installed launcher for that state dir was
   rendered with (its ``PROJECT="..."`` line) -- by construction the root
   the daemon and every launchd job run with;
5. only when that launcher is absent: the cwd, if it holds
   ``config/projects.yaml`` and is not a linked worktree.

Otherwise the config root is unresolved. Resolution itself never
raises: a command that never reads configuration (``env``, the hook
gates' fast paths) still runs, and only :meth:`ResolvedPaths.require_config_root`
refuses, with ``config_root_unresolved``.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator import command_names
from hermes_orchestrator.config import default_state_dir

#: The flags :func:`resolve` reads. Both are optional overrides.
STATE_DIR_FLAG = "--state-dir"
REPO_ROOT_FLAG = "--repo-root"

#: The refusal code when no rule yields a config root.
CONFIG_ROOT_UNRESOLVED = "config_root_unresolved"

_LAUNCHER_CONFIG_ROOT = re.compile(r'^PROJECT="([^"\n]*)"$', re.M)


class ConfigRootUnresolved(RuntimeError):
    """No rule of :func:`resolve` yielded a config root."""

    code = CONFIG_ROOT_UNRESOLVED


@dataclass(frozen=True, slots=True)
class ResolvedPaths:
    """The anchored paths of one invocation, and which rule chose each.

    ``config_root`` is ``None`` when unresolved; ``unresolved_reason``
    then says why. Sources are ``flag``, ``env``, ``default`` (state
    dir), ``launcher`` or ``cwd`` (config root).
    """

    state_dir: Path
    state_dir_source: str
    config_root: Path | None
    config_root_source: str | None
    unresolved_reason: str | None = None

    def require_config_root(self) -> Path:
        if self.config_root is None:
            raise ConfigRootUnresolved(self.unresolved_reason or "no config root")
        return self.config_root


def launcher_config_root(state_dir: Path) -> str | None:
    """The ``PROJECT="..."`` line of the installed launcher for
    ``state_dir``, or ``None`` when it is missing, unreadable or has no
    such line (``deploy/launchd.render_bootstrap`` writes it)."""

    from hermes_orchestrator.db import stable_launcher_for

    try:
        text = stable_launcher_for(state_dir).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _LAUNCHER_CONFIG_ROOT.search(text)
    return None if match is None else match.group(1)


def scan_flags(argv: Sequence[str]) -> tuple[Path | None, Path | None]:
    """``(repo_root, state_dir)`` named anywhere in ``argv`` before ``--``.

    For callers that must run before argparse (the INFRA-536 re-exec).
    The last occurrence wins, as argparse's subparser value overrides the
    top-level one. A token swallowed by a REMAINDER positional is still
    seen here; ``cli._main`` uses argparse's own result instead.
    """

    repo_root: Path | None = None
    state_dir: Path | None = None
    tokens = list(argv)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        for flag in (STATE_DIR_FLAG, REPO_ROOT_FLAG):
            value: str | None = None
            if token == flag and index + 1 < len(tokens):
                value = tokens[index + 1]
                index += 1
            elif token.startswith(flag + "="):
                value = token.split("=", 1)[1]
            if value is not None:
                if flag == STATE_DIR_FLAG:
                    state_dir = Path(value)
                else:
                    repo_root = Path(value)
                break
        index += 1
    return repo_root, state_dir


def _env_path(suffix: str, environ: Mapping[str, str]) -> Path | None:
    value = command_names.env(suffix, environ)
    if value is None or not value.strip():
        return None
    return Path(value.strip()).expanduser()


def _is_linked_worktree(path: Path) -> bool:
    return (path / ".git").is_file()


def _state_dir_with_source(
    state_dir: Path | None, environ: Mapping[str, str]
) -> tuple[Path, str]:
    if state_dir is not None:
        return state_dir, "flag"
    from_env = _env_path("STATE_DIR", environ)
    if from_env is not None:
        return from_env, "env"
    return default_state_dir(), "default"


def resolve_state_dir(
    state_dir: Path | None, environ: Mapping[str, str] | None = None
) -> Path:
    """Rules 1-3 alone: the state dir, which always resolves."""

    return _state_dir_with_source(
        state_dir, os.environ if environ is None else environ
    )[0]


def resolve_paths(
    *,
    repo_root: Path | None,
    state_dir: Path | None,
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> ResolvedPaths:
    """Apply the five rules to already-parsed explicit values."""

    source = os.environ if environ is None else environ
    resolved_state, state_source = _state_dir_with_source(state_dir, source)

    if repo_root is not None:
        return ResolvedPaths(resolved_state, state_source, repo_root, "flag")
    if (root_env := _env_path("CONFIG_ROOT", source)) is not None:
        return ResolvedPaths(resolved_state, state_source, root_env, "env")
    launcher_root = launcher_config_root(resolved_state.expanduser())
    if launcher_root is not None:
        return ResolvedPaths(
            resolved_state, state_source, Path(launcher_root), "launcher"
        )
    here = Path.cwd() if cwd is None else cwd
    if (here / "config" / "projects.yaml").is_file() and not _is_linked_worktree(here):
        return ResolvedPaths(resolved_state, state_source, here, "cwd")
    if _is_linked_worktree(here):
        why = f"the cwd {here} is a linked git worktree"
    else:
        why = f"the cwd {here} holds no config/projects.yaml"
    return ResolvedPaths(
        resolved_state,
        state_source,
        None,
        None,
        unresolved_reason=(
            f"no --repo-root, no {command_names.ENV_PREFIX}CONFIG_ROOT, no "
            f"installed launcher under {resolved_state}, and {why}"
        ),
    )


def resolve(
    argv: Sequence[str],
    *,
    environ: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> ResolvedPaths:
    """The anchored paths for one raw CLI ``argv`` (see the module doc)."""

    repo_root, state_dir = scan_flags(argv)
    return resolve_paths(
        repo_root=repo_root, state_dir=state_dir, environ=environ, cwd=cwd
    )
