"""`switchboard repo add` and `switchboard repo list` (M3c Task 9)."""

import argparse
import asyncio
import json  # M4S Task 12
import sys
from typing import Any  # M4S Task 12

from switchboard.config import Config, add_config_argument  # M3c Task 6 fixes
from switchboard.core import repo_guard
from switchboard.core.github import github_auth
from switchboard.core.repo_registry import AddProgress, RepoError, add_repo
from switchboard.core.service import Core
from switchboard.core.store import connect

# M3c github login: one command signs the daemon in and sets gh_config_dir.
NO_GITHUB = (
    "GitHub is not set up: gh_config_dir is missing from switchboard.yaml. "
    "fix: switchboard github login (on a server as the daemon user: sudo -u "
    "switchboard switchboard github login)"
)
# end M3c github login


def add_parsers(repo: argparse._SubParsersAction) -> None:
    radd = repo.add_parser("add", help="clone a GitHub repo and register it")
    radd.add_argument("slug", help="owner/name on github.com")
    radd.add_argument("--alias", default=None, help="default: the repo name")
    radd.add_argument(
        "--default-branch", default=None, help="default: the remote's HEAD"
    )
    rlist = repo.add_parser("list", help="show registered repos")
    for p in (radd, rlist):
        add_config_argument(p)  # M3c Task 6 fixes
    add_mcp_pin_parser(repo)  # M4S Task 12


def run(args: argparse.Namespace, config: Config) -> int:
    if args.repo_command == "list":
        for r in config.repos:
            print(f"{r.alias:<20} {r.default_branch:<16} {r.path}")
        return 0
    auth = github_auth(config)
    if auth is None:
        print(NO_GITHUB, file=sys.stderr)
        return 2
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    progress = AddProgress()  # M3c Task 9 fixes
    try:
        result = asyncio.run(
            add_repo(
                config,
                auth,
                args.slug,
                alias=args.alias,
                default_branch=args.default_branch,
                core=core,
                progress=progress,
            )
        )
    except RepoError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    # M3c Task 9 fixes: Ctrl-C: say what was kept, no traceback.
    except KeyboardInterrupt:
        where = (
            f"clone kept at {progress.kept}"
            if progress.kept is not None
            else "nothing was kept"
        )
        print(f"interrupted; {where}; the repo list was not changed", file=sys.stderr)
        return 130
    # end M3c Task 9 fixes
    repo = result.repo
    print(
        f"registered {repo.alias} at {repo.path} (default branch {repo.default_branch})"
    )
    if config.settings.worker_user and result.root_steps:
        # M3c Task 9 fixes: on Linux no task starts until root ran these.
        if repo_guard.enforced(config):
            print(
                f"tasks on {repo.alias} will not start (and doctor fails `repo "
                "permissions`) until root runs:"
            )
        else:
            print("as root:")
        for step in result.root_steps:
            print(f"  {step}")
    # M3c Task 9 fixes: Codex skips an untrusted repo's AGENTS.md and .codex/.
    if any(a.provider == "codex" for a in config.accounts):
        cfg = getattr(args, "config", None) or "<config dir>"
        print(
            f"Codex accounts: trust {repo.path} in each account's config.toml: "
            f"`switchboard codex-trust --config {cfg}` prints the blocks (as the "
            "Codex user on a server; Codex also trusts it after a first build run)"
        )
    # end M3c Task 9 fixes
    print("a running daemon picks it up within 10 seconds")
    return 0


# M4S Task 12: `switchboard repo mcp-pin <alias> [--runtime claude|codex]
# [--yes] [--list] [--unpin NAME]` (spec §6.2, §13). Writes through the CLI's
# own Core on the daemon's database (WAL), like `repo add` and `task add`.
MCP_PIN_HELP = (
    "pin a repo's MCP servers (definition, env hash, command and file sha256) "
    "as its default branch defines them; only pinned servers load (M4S)"
)
MCP_PIN_DESCRIPTION = (
    MCP_PIN_HELP + ". Reads .mcp.json (claude) and .codex/config.toml (codex) "
    "at refs/remotes/origin/<default branch> (else the local branch), never a "
    "worktree; prints each server with its hashes and asks before writing. A "
    "re-pin supersedes the old row; nothing is deleted. Exit codes: 0 done, 1 "
    "refused, declined or nothing to unpin, 2 unknown repo or database."
)
NO_MCP = (
    "repo {alias} has allow_mcp: false, so its MCP servers never load: set "
    "allow_mcp: true in repos.yaml first"
)


def add_mcp_pin_parser(repo: argparse._SubParsersAction) -> None:
    p = repo.add_parser("mcp-pin", help=MCP_PIN_HELP, description=MCP_PIN_DESCRIPTION)
    p.add_argument("alias")
    p.add_argument(
        "--runtime",
        choices=("claude", "codex"),
        default=None,
        help="claude (.mcp.json) or codex (.codex/config.toml); default: both",
    )
    what = p.add_mutually_exclusive_group()
    what.add_argument("--list", action="store_true", help="show the live pins")
    what.add_argument(
        "--unpin",
        metavar="NAME",
        default=None,
        help="supersede one server's live pin (the row is kept); it stops loading",
    )
    p.add_argument("--yes", action="store_true", help="pin without asking")
    add_config_argument(p)
    p.set_defaults(repo_handler=run_mcp_pin)


def _shown(text: str | None) -> str:
    """Repo-written text for the terminal: JSON-quoted, so no control or
    bidi character reaches it."""
    return json.dumps(text)


def _describe(runtime: str, d: Any, hashed: tuple[Any, ...]) -> list[str]:
    from switchboard.core import mcp_pins

    _path, digest, files = hashed
    target = [d.command, *d.args] if d.transport == "stdio" else [d.url]
    lines = [
        f"  {runtime:<6} {mcp_pins.q(d.name)}  {d.transport}  "
        + " ".join(_shown(t) for t in target)
    ]
    facts = []
    if digest:
        facts.append(f"command sha256 {digest[:12]}")
    if d.env or d.headers:  # names only: the values are hashed, never shown
        keys = [*sorted(d.env), *sorted(d.headers)]
        facts.append("env keys " + " ".join(_shown(k) for k in keys))
    facts += [f"file {_shown(f['path'])} sha256 {f['sha256'][:12]}" for f in files]
    if d.extra:
        facts.append("other keys " + " ".join(_shown(k) for k, _ in d.extra))
    if facts:
        lines.append("         " + "; ".join(facts))
    return lines


def run_mcp_pin(args: argparse.Namespace, config: Config) -> int:
    import sqlite3

    from switchboard.core import mcp_pins
    from switchboard.core.worktrees import WorktreeError

    try:
        repo = config.repo(args.alias)
    except KeyError:
        print(f"unknown repo: {args.alias}", file=sys.stderr)
        return 2
    runtimes = (args.runtime,) if args.runtime else mcp_pins.RUNTIMES
    try:
        config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        core = Core(connect(config.settings.db_path))
    except (sqlite3.Error, PermissionError) as exc:
        print(
            f"cannot open the database {config.settings.db_path}: {exc}. Run "
            "repo commands as the daemon user (sudo -u switchboard ...).",
            file=sys.stderr,
        )
        return 2
    if args.list:
        return _list_pins(core, repo.alias, runtimes)
    if args.unpin is not None:
        name = mcp_pins.q(args.unpin)
        gone = [
            rt
            for rt in runtimes
            if mcp_pins.unpin(core, repo.alias, rt, args.unpin, "cli") is not None
        ]
        if not gone:
            print(f"no live pin for {name} of {repo.alias}", file=sys.stderr)
            return 1
        for rt in gone:
            print(
                f"unpinned {rt} MCP server {name} of {repo.alias} (superseded, "
                "kept in the database); it no longer loads"
            )
        return 0
    if not repo.allow_mcp:
        print(NO_MCP.format(alias=repo.alias), file=sys.stderr)
        return 1
    readers = {
        "claude": mcp_pins.read_claude_defs_at,
        "codex": mcp_pins.read_codex_defs_at,
    }
    try:
        ref, sha = mcp_pins.default_rev(repo)
        roots = mcp_pins.forbidden_roots(config)
        found = {rt: readers[rt](repo, sha) for rt in runtimes}
        hashed = {
            rt: [mcp_pins.hash_files(d, roots, base=repo.path) for d in defs]
            for rt, defs in found.items()
        }
    except (ValueError, WorktreeError) as exc:  # PinProblem is a ValueError
        print(f"nothing pinned: {exc}", file=sys.stderr)
        return 1
    print(f"MCP servers of {repo.alias} at {ref} ({sha[:12]}):")
    total = 0
    for rt in runtimes:
        for d, h in zip(found[rt], hashed[rt], strict=True):
            print("\n".join(_describe(rt, d, h)))
            total += 1
    stale = [
        (rt, name)
        for rt in runtimes
        for name in mcp_pins.live_pins(core, repo.alias, rt)
        if name not in {d.name for d in found[rt]}
    ]
    for rt, name in stale:
        print(f"  {rt:<6} {mcp_pins.q(name)}  no longer defined: its pin is superseded")
    if total == 0 and not stale:
        print("  (none): nothing to pin")
        return 0
    if not args.yes:
        try:
            answer = input(f"Pin these {total} MCP servers for {repo.alias}? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing pinned", file=sys.stderr)
            return 1
    try:
        for rt in runtimes:
            mcp_pins.pin(
                core, repo.alias, rt, found[rt], "cli", roots=roots, base=repo.path
            )
    except ValueError as exc:  # a file changed since it was shown
        print(f"not pinned: {exc}", file=sys.stderr)
        return 1
    print(
        f"pinned {total} MCP servers for {repo.alias}; runs check them at every "
        "start and resume"
    )
    return 0


def _list_pins(core: Core, alias: str, runtimes: tuple[str, ...]) -> int:
    from switchboard.core import mcp_pins

    pins = [p for rt in runtimes for p in mcp_pins.live_pins(core, alias, rt).values()]
    if not pins:
        print(f"no live MCP pins for {alias}")
        return 0
    print(f"live MCP pins for {alias}:")
    for p in pins:
        target = p.command_path or json.loads(p.definition_json).get("url")
        digest = (
            f"command sha256 {p.command_sha256[:12]}" if p.command_sha256 else "url"
        )
        print(
            f"  {p.runtime:<6} {mcp_pins.q(p.name)}  {_shown(target)}  {digest}  "
            f"{len(p.file_args)} file arg(s)  pinned {p.pinned_at} by {p.pinned_by}"
        )
    return 0


# end M4S Task 12
