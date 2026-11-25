"""The operator's setup reaches a native task's session (091 Task 2; spec
2026-11-25-091 §5.2, §5.3).

Three things, all links or paths and never copies:
- the original checkout's `.claude` (and its ignored `.mcp.json` and
  `CLAUDE.local.md`) is linked into the task's worktree;
- the operator's user setup (`~/.claude`) is linked into the run's account
  directory, entry by entry, never replacing what the account has;
- named plugins are passed by path, and the user's `hooks` and `env` settings
  ride along in `--settings`.

Every failure is a `SetupLinkError` naming the path; the run does not start.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

# Never linked from the original's `.claude`: other worktrees' trees, logs
# and lock files.
SKIP_NAMES = frozenset({"worktrees", "logs"})
ROOT_FILES = (".mcp.json", "CLAUDE.local.md")
USER_ENTRIES = ("hooks", "agents", "commands", "rules", "CLAUDE.md")
USER_SETTING_KEYS = ("hooks", "env")


class SetupLinkError(Exception):
    """A setup that cannot be linked; `path` and `reason` are Switchboard's
    own words (the operator sees them in the question)."""

    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = path
        self.reason = reason


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def _target(entry: Path, label: str) -> Path:
    """The absolute path `entry` resolves to; a dangling link is an error."""
    if entry.is_symlink() and not entry.exists():
        raise SetupLinkError(label, "it is a link to a path that does not exist")
    return entry.resolve()


def _link(dst: Path, target: Path) -> bool:
    """`dst` -> `target`; False when `dst` is already there (left alone)."""
    if dst.is_symlink() or dst.exists():
        return False
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(target)
    except OSError as exc:
        raise SetupLinkError(str(dst), f"cannot link: {exc.strerror or exc}") from exc
    return True


def _no_dangling(directory: Path, label: str, seen: set[Path] | None = None) -> None:
    """A link below a linked directory that goes nowhere is an error too
    (the session would find a skill or rule that is not there). Links to
    directories are followed; a directory already scanned (a link cycle) is
    not scanned again."""
    seen = set() if seen is None else seen
    real = directory.resolve()
    if real in seen:
        return
    seen.add(real)
    try:
        children = sorted(directory.iterdir())
    except OSError as exc:
        raise SetupLinkError(label, f"cannot read it: {exc.strerror or exc}") from exc
    for child in children:
        rel = f"{label}/{child.name}"
        _target(child, rel)
        if child.is_dir():
            _no_dangling(child, rel, seen)


def link_repo_setup(source_root: Path, worktree: Path) -> list[str]:
    """Link the original checkout's `.claude` entries (not `worktrees`,
    `logs` or `*.lock`) and its ignored `.mcp.json` / `CLAUDE.local.md` into
    `worktree`; a path git tracks in the worktree is left alone. Returns the
    worktree-relative paths now linked (new or already there); each is added
    once to the worktree's `info/exclude`. Idempotent."""
    if not source_root.is_dir():
        raise SetupLinkError(str(source_root), "agent_setup_from is not a directory")
    claude = source_root / ".claude"
    if not claude.is_dir():
        raise SetupLinkError(str(claude), "agent_setup_from has no .claude directory")
    wanted: list[tuple[str, Path]] = []
    for entry in sorted(claude.iterdir()):
        if entry.name in SKIP_NAMES or entry.name.endswith(".lock"):
            continue
        rel = f".claude/{entry.name}"
        wanted.append((rel, _target(entry, rel)))
        if entry.is_dir():
            _no_dangling(entry, rel)
    for name in ROOT_FILES:
        src = source_root / name
        if not (src.exists() or src.is_symlink()):
            continue
        if _git(worktree, "check-ignore", "-q", name).returncode != 0:
            continue
        wanted.append((name, _target(src, name)))
    linked: list[str] = []
    for rel, target in wanted:
        if _git(worktree, "ls-files", "--error-unmatch", "--", rel).returncode == 0:
            continue
        dst = worktree / rel
        _link(dst, target)
        if dst.is_symlink() and dst.resolve() == target:
            linked.append(rel)
    _exclude(worktree, linked)
    return linked


def _exclude(worktree: Path, paths: list[str]) -> None:
    out = _git(worktree, "rev-parse", "--git-path", "info/exclude")
    if out.returncode != 0 or not paths:
        return
    file = (worktree / out.stdout.strip()).resolve()
    have = set(file.read_text().splitlines()) if file.exists() else set()
    add = [f"/{p}" for p in paths if f"/{p}" not in have and p not in have]
    if not add:
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    text = file.read_text() if file.exists() else ""
    sep = "" if not text or text.endswith("\n") else "\n"
    file.write_text(text + sep + "\n".join(add) + "\n")


def _source_dir(source: Path) -> None:
    if not source.is_dir():
        raise SetupLinkError(str(source), "user_setup_from is not a directory")


def link_user_setup(source: Path, account_dir: Path) -> list[str]:
    """Link the user setup into the run's account directory: `hooks`,
    `agents`, `commands`, `rules`, `CLAUDE.md`, each `@<file>` the CLAUDE.md
    names beside it, and each entry of `skills/`, when the account has no
    entry of that name. Nothing existing is replaced or removed. Returns the
    account-relative paths linked by this call."""
    _source_dir(source)
    names = list(USER_ENTRIES)
    claude_md = source / "CLAUDE.md"
    if claude_md.is_file():
        for ref in re.findall(r"(?<!\S)@([^\s/]+)", claude_md.read_text()):
            if (source / ref).exists() and ref not in names:
                names.append(ref)
    wanted = [(n, source / n) for n in names]
    skills = source / "skills"
    if skills.is_dir():
        wanted += [(f"skills/{e.name}", e) for e in sorted(skills.iterdir())]
    linked: list[str] = []
    for rel, src in wanted:
        if not (src.exists() or src.is_symlink()):
            continue
        target = _target(src, rel)
        if src.is_dir():
            _no_dangling(src, rel)
        if _link(account_dir / rel, target):
            linked.append(rel)
    return linked


def _version_key(version: str) -> tuple[tuple[int, str], ...]:
    return tuple(
        (int(p), "") if p.isdigit() else (-1, p) for p in re.split(r"[.\-+]", version)
    )


def plugin_paths(source: Path, ids: list[str]) -> tuple[str, ...]:
    """For each plugin id, the `installPath` of its highest `version` in
    `<source>/plugins/installed_plugins.json` whose path exists."""
    if not ids:
        return ()
    _source_dir(source)
    file = source / "plugins" / "installed_plugins.json"
    try:
        plugins = json.loads(file.read_text()).get("plugins", {})
    except (OSError, ValueError, AttributeError):
        plugins = {}
    out: list[str] = []
    for pid in ids:
        rows = plugins.get(pid) if isinstance(plugins, dict) else None
        usable = [
            r
            for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, dict)
            and isinstance(r.get("installPath"), str)
            and Path(r["installPath"]).exists()
        ]
        if not usable:
            raise SetupLinkError(pid, f"plugin {pid} is not installed under {source}")
        best = max(usable, key=lambda r: _version_key(str(r.get("version", ""))))
        out.append(best["installPath"])
    return tuple(out)


def user_settings(source: Path) -> dict[str, Any]:
    """Only the keys `hooks` and `env` of `<source>/settings.json`."""
    file = source / "settings.json"
    if not file.is_file():
        return {}
    try:
        data = json.loads(file.read_text())
    except ValueError as exc:
        raise SetupLinkError(str(file), f"it is not valid JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise SetupLinkError(str(file), "it is not a JSON object")
    return {k: data[k] for k in USER_SETTING_KEYS if k in data}
