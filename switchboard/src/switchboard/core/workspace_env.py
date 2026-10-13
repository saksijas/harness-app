"""The run identity a workspace's commands and agents see (roadmap 018 W1).

One task, one slug: `sb_<repo alias>_<task id>`. The same value names the
compose project and the database of the task's sandbox stack, so two tasks of
one repo never share either. The variables travel as argv through a `sh -c
'export ...; exec "$@"'` prefix, the way `core/hooks.HOOK_ENV_SH` does:
sudo's env_reset and bubblewrap's --clearenv drop anything the daemon sets
in an environment, and the wrappers take no variables. Agents get the same
names through `RunSpec.env`.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from switchboard.core import port_lease  # P1 Task 2
from switchboard.core.service import Core

SLUG_MAX = 48
_BAD = re.compile(r"[^a-z0-9_]")
_RUNS = re.compile(r"_+")


def _clean(text: str) -> str:
    return _RUNS.sub("_", _BAD.sub("_", text.lower()))


def slug_for(alias: str, task_id: str) -> str:
    """`sb_<alias>_<task id>`: lowercase, only [a-z0-9_], runs of `_`
    collapsed, at most SLUG_MAX characters. The alias is cut to fit; the
    task id never is."""
    tid = _clean(task_id)
    room = SLUG_MAX - len("sb_") - len(tid) - 1
    part = _clean(alias)[: max(room, 0)].strip("_")
    return f"sb_{part}_{tid}" if part else f"sb_{tid}"


@dataclass(frozen=True)
class WorkspaceIdentity:
    task_id: str
    slug: str
    worktree: Path
    repo_root: Path
    port_base: int | None = None


def identity_for(
    core: Core, task_id: str, *, repo_root: Path, worktree: Path | None = None
) -> WorkspaceIdentity:
    """The identity of `task_id`'s workspace. `worktree` is where the command
    runs (a check's checkout, a hook's workspace); the task's own build
    worktree when omitted. `port_base` is the task's port lease (roadmap 018
    W2), None before the task builds."""
    task = core.get_task(task_id)
    where = worktree if worktree is not None else Path(task.worktree or "")
    return WorkspaceIdentity(
        task_id=task.id,
        slug=slug_for(task.repo, task.id),
        worktree=where,
        repo_root=repo_root,
        # P1 Task 2
        port_base=port_lease.leased_base(core.conn, task.id),
        # end P1 Task 2
    )


def identity_env(ident: WorkspaceIdentity) -> dict[str, str]:
    env = {
        "SB_RUN_SLUG": ident.slug,
        "SB_WORKTREE": str(ident.worktree),
        "SB_REPO_ROOT": str(ident.repo_root),
        "SB_DB_NAME": ident.slug,
        "COMPOSE_PROJECT_NAME": ident.slug,
    }
    if ident.port_base is not None:
        env["SB_PORT_BASE"] = str(ident.port_base)
    return env


# Every name identity_env can set: the sudoers env_keep lists and
# deploy/sb-netns-exec keep exactly these (pinned by tests/test_deploy.py).
IDENTITY_NAMES = (
    "SB_RUN_SLUG",
    "SB_WORKTREE",
    "SB_REPO_ROOT",
    "SB_DB_NAME",
    "COMPOSE_PROJECT_NAME",
    "SB_PORT_BASE",
)


def identity_argv_prefix(env: dict[str, str]) -> list[str]:
    """`sh -c 'export K="$1" ...; shift N; exec "$@"' sh <values>`, keys
    sorted so the argv is deterministic. The values are positional arguments,
    never interpolated into the script; the command follows them untouched."""
    keys = sorted(env)
    if not keys:
        return []
    exports = " ".join(f'{k}="${i}"' for i, k in enumerate(keys, start=1))
    script = f'export {exports}; shift {len(keys)}; exec "$@"'
    return ["/bin/sh", "-c", script, "sh", *(env[k] for k in keys)]
