"""Laptop mode: sandboxed Bash may not read $HOME except what a run needs.

Best effort, by design (M3c Task 11). In server mode the worker OS user
(`sbworker`, `sbcodex`) is the read boundary and nothing here applies. In
laptop mode agents run as the operator, so the Claude sandbox gets
`filesystem.denyRead: [$HOME]` plus `filesystem.allowRead` for:

- `worktree_root` (every run's cwd, the orchestrator's too),
- each registered repo (a worktree's `.git` file points into it),
- `home_read_allow` (the operator's extra toolchain paths),
- the default toolchain paths that exist (DEFAULT_ALLOW: uv, mise, cargo,
  rustup, nvm, npm, pyenv, asdf, and git's global config, which build runs
  read for user.name / user.email).

Narrower denies inside those stay denied (DENY_INSIDE_ALLOW, and the state
directory: the database). Claude Code applies the narrower rule when read
rules overlap (`allowRead` needs Claude Code >= 2.1.246); `switchboard doctor
--canary` proves it on this machine with one real sandboxed `cat`.

What this does NOT cover: the Claude CLI itself and its non-Bash tools are
outside the sandbox (README "accepted risks"); Codex's sandbox has no read
restriction at all (doctor reports it); a project toolchain outside the
defaults must be added to `home_read_allow`, or its commands fail to read it.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import Config

DEFAULT_ALLOW = (
    *(".local/bin", ".local/share/uv", ".local/share/mise", ".cache/uv"),
    *(".config/uv", ".cargo", ".rustup", ".nvm", ".npm", ".pyenv", ".asdf"),
    *(".gitconfig", ".config/git"),
)
DENY_INSIDE_ALLOW = (".cargo/credentials", ".cargo/credentials.toml")
CREDENTIAL_PATHS = (
    *(".ssh", ".aws", ".gnupg", ".netrc", ".kube", ".docker", ".azure"),
    *(".npmrc", ".pypirc", ".config/gh", ".config/gcloud"),
)


@dataclass(frozen=True)
class HomeConfinement:
    home: Path
    deny: tuple[Path, ...]
    allow: tuple[Path, ...]


def _forms(p: Path) -> list[Path]:
    """The path as given and, when different, its real path (macOS /var is
    /private/var; a symlink names its target)."""
    real = p.resolve()
    return [p] if real == p else [p, real]


def _covers(a: Path, b: Path) -> bool:
    """a is b or one of its parents (allowing a re-exposes b)."""
    return a == b or a in b.parents


def _expand(entry: Path, home: Path) -> Path:
    """`~` / `~/x` against `home`; anything else must be absolute."""
    if entry.parts and entry.parts[0] == "~":
        entry = home.joinpath(*entry.parts[1:])
    if not entry.is_absolute():
        raise ValueError(
            f"home_read_allow entry {entry} must be an absolute path or ~/..."
        )
    return Path(os.path.normpath(entry))


def _check_allow(entry: Path, home: Path, state_dir: Path) -> None:
    homes = _forms(home)
    for form in _forms(entry):
        if any(_covers(form, h) for h in homes):
            raise ValueError(
                f"home_read_allow entry {entry} is $HOME or a parent of it: "
                "it would undo the confinement"
            )
        for cred in CREDENTIAL_PATHS:
            for target in (t for h in homes for t in _forms(h / cred)):
                if _covers(form, target) or _covers(target, form):
                    raise ValueError(
                        f"home_read_allow entry {entry} overlaps {target}, a "
                        "credential location"
                    )
        if any(_covers(form, s) for s in _forms(state_dir)):
            raise ValueError(
                f"home_read_allow entry {entry} contains the state directory "
                f"{state_dir} (the database)"
            )


def home_confinement(
    config: Config, home: Path | None = None
) -> HomeConfinement | None:
    """The laptop-mode read policy, or None (server mode, sandbox disabled,
    `home_confinement: off`). Evaluated per run, so a repo registered after
    startup is readable by the next run. Raises ValueError for a setting that
    would undo it (app.build calls it once so that happens at startup)."""
    s = config.settings
    if s.worker_user or not s.sandbox.enabled or s.home_confinement == "off":
        return None
    home = (home or Path.home()).absolute()
    homes = _forms(home)
    state_dir = s.db_path.parent
    allow: list[Path] = []
    for extra in s.home_read_allow:
        entry = _expand(extra, home)
        _check_allow(entry, home, state_dir)
        allow.append(entry)
    for rel in DEFAULT_ALLOW:
        if (home / rel).exists():
            allow.append(home / rel)
    if any(_covers(f, h) for f in _forms(s.worktree_root) for h in homes):
        raise ValueError(
            f"worktree_root {s.worktree_root} is $HOME or a parent of it: "
            "home read confinement cannot work; move it or set home_confinement: off"
        )
    allow.append(s.worktree_root)
    for repo in config.repos:
        forms = _forms(repo.path)
        if any(_covers(f, h) for f in forms for h in homes):
            raise ValueError(
                f"repo {repo.alias} path {repo.path} is $HOME or a parent of it: "
                "home read confinement cannot work; move the repo or set "
                "home_confinement: off"
            )
        # Every repo, not only those under $HOME: the state directory denied
        # below may contain one (an allow outside every deny is a no-op).
        allow.append(repo.path)
    deny = [home, *(home / rel for rel in DENY_INSIDE_ALLOW), state_dir]

    def expand(paths: list[Path]) -> tuple[Path, ...]:
        return tuple(dict.fromkeys(f for p in paths for f in _forms(p)))

    return HomeConfinement(home, expand(deny), expand(allow))
