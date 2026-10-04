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

How Claude Code combines the rules (read from the 2.1.287 macOS sandbox code,
M3c security review): allow all reads, deny every denyRead path, allow every
allowRead path, then deny again every plain denyRead path inside or equal to
an allowRead path. So a deny inside an allow wins, and an allow strictly
inside a deny re-opens that subtree. Hence:

- every credential location (CREDENTIAL_PATHS, which includes the
  DENY_INSIDE_ALLOW files inside default toolchain dirs) and the state
  directory (the database) are explicit denies, so they stay denied inside
  any allow;
- no allow (`home_read_allow`, a repo, `worktree_root`) may be $HOME or above
  it, overlap a credential location (contain it or lie inside it), or overlap
  a `Config.sandbox_deny_read()` path (an account config dir, the gh config
  dir). Such a setting is refused at startup with the reason;
  `check_read_allow` vets a single path the same way (repo registration).
  A default toolchain path inside one of those is simply not allowed.

`allowRead` needs Claude Code >= 2.1.246; `switchboard doctor --canary`
proves the re-allow on this machine with one real sandboxed `cat`.

What this does NOT cover: the Claude CLI itself and its non-Bash tools are
outside the sandbox (README "accepted risks"); Codex's sandbox has no read
restriction at all (doctor reports it); a project toolchain outside the
defaults must be added to `home_read_allow`, or its commands fail to read it.
The macOS Keychain is not confined by denyRead: Claude Code keeps its OAuth
token there (via `/usr/bin/security`) and the sandbox allows `mach-lookup
com.apple.SecurityServer`, so denying ~/Library/Keychains does not stop a
sandboxed `security find-generic-password -w`; `doctor --canary` reports
whether such an item exists.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import Config

DEFAULT_ALLOW = (
    *(".local/bin", ".local/share/uv", ".local/share/mise", ".cache/uv"),
    *(".config/uv", ".cargo", ".rustup", ".nvm", ".npm", ".pyenv", ".asdf"),
    *(".gitconfig", ".config/git"),
)
# Credential files inside DEFAULT_ALLOW directories. uv's plaintext store is
# `$XDG_DATA_HOME/uv/credentials`, by default `~/.local/share/uv/credentials`
# (uv 0.12 `uv auth dir --help`; `UV_CREDENTIALS_DIR` moves it); git's
# `store` helper also writes `~/.config/git/credentials`.
DENY_INSIDE_ALLOW = (
    *(".cargo/credentials", ".cargo/credentials.toml"),
    *(".config/git/credentials", ".local/share/uv/credentials"),
)
CREDENTIAL_PATHS = (
    *(".ssh", ".aws", ".gnupg", ".netrc", ".kube", ".docker", ".azure"),
    *(".npmrc", ".pypirc", ".config/gh", ".config/gcloud"),
    # M3c security review: agent logins, the Keychain files, git and others.
    *(".claude", ".claude.json", ".codex", "Library/Keychains"),
    *(".git-credentials", ".config/glab-cli", ".config/hub", ".config/op"),
    *(".gem/credentials", ".m2/settings.xml", ".gradle/gradle.properties"),
    *(".pgpass", ".my.cnf", ".mylogin.cnf", ".terraformrc", ".terraform.d"),
    *(".boto", ".s3cfg", ".vault-token", ".password-store", ".oci"),
    *(".yarnrc", ".yarnrc.yml", ".config/rclone"),
    *DENY_INSIDE_ALLOW,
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


def _overlaps(a: Path, b: Path) -> bool:
    return _covers(a, b) or _covers(b, a)


def _expand(entry: Path, home: Path) -> Path:
    """`~` / `~/x` against `home`; anything else must be absolute."""
    if entry.parts and entry.parts[0] == "~":
        entry = home.joinpath(*entry.parts[1:])
    if not entry.is_absolute():
        raise ValueError(
            f"home_read_allow entry {entry} must be an absolute path or ~/..."
        )
    return Path(os.path.normpath(entry))


def _problem(path: Path, home: Path, never_read: Sequence[Path]) -> str | None:
    """Why re-allowing `path` would undo the confinement, or None (the
    predicate of "<subject> <problem>")."""
    homes = _forms(home)
    for form in _forms(path):
        if any(_covers(form, h) for h in homes):
            return "is $HOME or a parent of it: it would undo the confinement"
        for cred in CREDENTIAL_PATHS:
            for target in (t for h in homes for t in _forms(h / cred)):
                if _overlaps(form, target):
                    return f"overlaps {target}, a credential location"
        for target in (t for p in never_read for t in _forms(p)):
            if _overlaps(form, target):
                return (
                    f"overlaps {target}, which sandboxed commands may never read "
                    "(an account config dir or gh_config_dir)"
                )
    return None


def _active(config: Config) -> bool:
    s = config.settings
    return not s.worker_user and s.sandbox.enabled and s.home_confinement != "off"


def check_read_allow(
    config: Config, path: Path, *, home: Path | None = None
) -> str | None:
    """Why `path` (an absolute repo or worktree path) may not be re-allowed
    for sandboxed reads, or None when it may, or when nothing is confined
    (server mode, sandbox disabled, `home_confinement: off`). For repo
    registration (M3c Task 9): such a path would re-open a credential
    location, an account config dir or the gh config dir to every run."""
    if not _active(config):
        return None
    home = (home or Path.home()).absolute()
    problem = _problem(path, home, config.sandbox_deny_read())
    return f"{path} {problem}" if problem else None


def home_confinement(
    config: Config, home: Path | None = None
) -> HomeConfinement | None:
    """The laptop-mode read policy, or None (server mode, sandbox disabled,
    `home_confinement: off`). Evaluated per run, so a repo registered after
    startup is readable by the next run. Raises ValueError for a setting that
    would undo it (app.build calls it once so that happens at startup)."""
    s = config.settings
    if not _active(config):
        return None
    home = (home or Path.home()).absolute()
    state_dir = s.db_path.parent
    never_read = config.sandbox_deny_read()
    allow: list[Path] = []
    for extra in s.home_read_allow:
        entry = _expand(extra, home)
        if problem := _problem(entry, home, never_read):
            raise ValueError(f"home_read_allow entry {entry} {problem}")
        if any(_covers(f, d) for f in _forms(entry) for d in _forms(state_dir)):
            raise ValueError(
                f"home_read_allow entry {entry} contains the state directory "
                f"{state_dir} (the database)"
            )
        allow.append(entry)
    # A default inside a credential location or a never-read dir would
    # re-open it, so it is left out (one that contains a credential file is
    # fine: the file is an explicit deny).
    closed = [
        *(t for rel in CREDENTIAL_PATHS for t in _forms(home / rel)),
        *(t for p in never_read for t in _forms(p)),
    ]
    for rel in DEFAULT_ALLOW:
        default = home / rel
        if default.exists() and not any(
            _covers(t, f) for f in _forms(default) for t in closed
        ):
            allow.append(default)
    if problem := _problem(s.worktree_root, home, never_read):
        raise ValueError(
            f"worktree_root {s.worktree_root} {problem}; home read confinement "
            "cannot work: move it or set home_confinement: off"
        )
    allow.append(s.worktree_root)
    for repo in config.repos:
        if problem := _problem(repo.path, home, never_read):
            raise ValueError(
                f"repo {repo.alias} path {repo.path} {problem}; home read "
                "confinement cannot work: move the repo or set "
                "home_confinement: off"
            )
        # Every repo, not only those under $HOME: the state directory denied
        # below may contain one (an allow outside every deny is a no-op).
        allow.append(repo.path)
    deny = [home, *(home / rel for rel in CREDENTIAL_PATHS), state_dir]

    def expand(paths: list[Path]) -> tuple[Path, ...]:
        return tuple(dict.fromkeys(f for p in paths for f in _forms(p)))

    return HomeConfinement(home, expand(deny), expand(allow))
