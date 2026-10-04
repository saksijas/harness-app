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

Case (M3c final fixes): macOS APFS is case-insensitive by default, and so is
what the sandbox denies: `~/.SSH` IS `~/.ssh`. Every check compares
case-folded paths when the home volume is case-insensitive
(`case_insensitive`: `pathconf(PC_CASE_SENSITIVE)` where the platform has
it, else assumed on darwin), so a differently-cased allow, repo or
worktree_root is refused like the original spelling.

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

import fnmatch
import os
import sys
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
# M3c final fixes: a Node installed by nvm, mise or asdf reads a global
# npmrc (registry tokens) at <prefix>/etc/npmrc, one per version: a glob.
# Claude Code's sandbox takes globs in denyRead (macOS: a regex that is
# re-denied inside every literal allowRead; Linux: expanded against the real
# paths), and the allow checks below match glob parts with fnmatch.
DENY_INSIDE_ALLOW = (
    *(".cargo/credentials", ".cargo/credentials.toml"),
    *(".config/git/credentials", ".local/share/uv/credentials"),
    ".nvm/versions/node/*/etc/npmrc",
    ".local/share/mise/installs/node/*/etc/npmrc",
    ".asdf/installs/nodejs/*/etc/npmrc",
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


# M3c final fixes
def case_insensitive(path: Path) -> bool:
    """Whether the volume holding `path` (its nearest existing ancestor)
    ignores case: `pathconf(PC_CASE_SENSITIVE)` where available, else True
    on darwin (APFS default), else False. Erring towards True only refuses
    more allow paths."""
    if "PC_CASE_SENSITIVE" in getattr(os, "pathconf_names", {}):
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            return os.pathconf(probe, "PC_CASE_SENSITIVE") == 0
        except (OSError, ValueError):
            pass
    return sys.platform == "darwin"


def _parts(p: Path, fold: bool) -> tuple[str, ...]:
    return tuple(x.casefold() for x in p.parts) if fold else p.parts


def _glob(part: str) -> bool:
    return any(c in part for c in "*?[")


def _same_part(x: str, y: str) -> bool:
    """Equal, or one side is a glob part (DENY_INSIDE_ALLOW) the other fits."""
    return (
        x == y
        or (_glob(y) and fnmatch.fnmatchcase(x, y))
        or (_glob(x) and fnmatch.fnmatchcase(y, x))
    )


def _covers(a: Path, b: Path, fold: bool = False) -> bool:
    """a is b or one of its parents (allowing a re-exposes b); compared
    case-folded when `fold` (a case-insensitive volume), a glob part
    matching any name."""
    pa, pb = _parts(a, fold), _parts(b, fold)
    return len(pa) <= len(pb) and all(map(_same_part, pa, pb))


def _overlaps(a: Path, b: Path, fold: bool = False) -> bool:
    return _covers(a, b, fold) or _covers(b, a, fold)


# end M3c final fixes


def _expand(entry: Path, home: Path) -> Path:
    """`~` / `~/x` against `home`; anything else must be absolute."""
    if entry.parts and entry.parts[0] == "~":
        entry = home.joinpath(*entry.parts[1:])
    if not entry.is_absolute():
        raise ValueError(
            f"home_read_allow entry {entry} must be an absolute path or ~/..."
        )
    return Path(os.path.normpath(entry))


def _problem(
    path: Path, home: Path, never_read: Sequence[Path], fold: bool = False
) -> str | None:
    """Why re-allowing `path` would undo the confinement, or None (the
    predicate of "<subject> <problem>"). `fold`: compare case-folded."""
    homes = _forms(home)
    for form in _forms(path):
        if any(_covers(form, h, fold) for h in homes):
            return "is $HOME or a parent of it: it would undo the confinement"
        for cred in CREDENTIAL_PATHS:
            for target in (t for h in homes for t in _forms(h / cred)):
                if _overlaps(form, target, fold):
                    return f"overlaps {target}, a credential location"
        for target in (t for p in never_read for t in _forms(p)):
            if _overlaps(form, target, fold):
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
    fold = case_insensitive(home)  # M3c final fixes
    problem = _problem(path, home, config.sandbox_deny_read(), fold)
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
    fold = case_insensitive(home)  # M3c final fixes
    state_dir = s.db_path.parent
    never_read = config.sandbox_deny_read()
    allow: list[Path] = []
    for extra in s.home_read_allow:
        entry = _expand(extra, home)
        if problem := _problem(entry, home, never_read, fold):
            raise ValueError(f"home_read_allow entry {entry} {problem}")
        if any(_covers(f, d, fold) for f in _forms(entry) for d in _forms(state_dir)):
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
            _covers(t, f, fold) for f in _forms(default) for t in closed
        ):
            allow.append(default)
    if problem := _problem(s.worktree_root, home, never_read, fold):
        raise ValueError(
            f"worktree_root {s.worktree_root} {problem}; home read confinement "
            "cannot work: move it or set home_confinement: off"
        )
    allow.append(s.worktree_root)
    for repo in config.repos:
        if problem := _problem(repo.path, home, never_read, fold):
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
