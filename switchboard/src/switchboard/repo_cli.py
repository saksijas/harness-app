"""`switchboard repo add` and `switchboard repo list` (M3c Task 9);
`switchboard repo trust-git-config` (M4S Task 13)."""

import argparse
import asyncio
import difflib  # M4S Task 13
import json  # M4S Task 12
import sys
from collections.abc import Callable  # M4S Task 13
from typing import Any  # M4S Task 12

from switchboard.config import Config, add_config_argument  # M3c Task 6 fixes
from switchboard.core import repo_guard, worktrees  # M4S Task 13: worktrees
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
    # M4S Task 13
    rtrust = repo.add_parser(
        "trust-git-config",
        help="show what changed in a repo's .git/config, then trust it (laptop)",
        description=TRUST_HELP,
    )
    rtrust.add_argument("alias")
    rtrust.add_argument(
        "--yes", action="store_true", help="record without asking (after review)"
    )
    add_config_argument(rtrust)
    # end M4S Task 13


def run(args: argparse.Namespace, config: Config) -> int:
    # M4S Task 13
    if args.repo_command == "trust-git-config":
        config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        core = Core(connect(config.settings.db_path))
        return trust_git_config(config, core, args.alias, yes=args.yes)
    # end M4S Task 13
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
    # M4S Task 19 (was: "trust {path} in each account's config.toml:
    # `switchboard codex-trust` prints the blocks"): untrusted is the design
    # now (runtimes/repo_context), so the hint says no entry is needed.
    if any(a.provider == "codex" for a in config.accounts):
        print(
            f"Codex accounts: no trust entry is needed for {repo.path}: every "
            "Codex thread marks it untrusted, so its checkout's AGENTS.md, "
            ".codex/ and skills never load; agents get the base branch's "
            "AGENTS.md as data"
        )
    # end M4S Task 19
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


# M4S final fix D (review minor): `mcp-pin` read refs/remotes/origin/<b>,
# which a worker can move (it can write .git/refs). With GitHub configured
# it pins what GitHub holds: the SHA from `ls-remote` through the protected
# remote path, that commit fetched into refs/switchboard/target/<b> and
# checked against it (M4's target ref, gitops.fetch_target). Without GitHub,
# the local default branch, and the output says it is not verified.
def _pin_rev(config: Config, repo: Any) -> tuple[str, str, bool]:
    """(ref, commit SHA, verified against GitHub) of what `mcp-pin` reads.
    Blocking (network with GitHub)."""
    from switchboard.core import mcp_pins
    from switchboard.workflow import gitops

    auth = github_auth(config)
    if auth is None or not repo.github:
        ref, sha = mcp_pins.default_rev(repo)
        return ref, sha, False
    remote = gitops.remote_auth(auth, config.settings.db_path.parent)
    fetched = gitops.fetch_target(remote, repo, repo.github, repo.default_branch)
    return fetched.target_ref, fetched.target_sha, True


# end M4S final fix D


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
        ref, sha, verified = _pin_rev(config, repo)  # M4S final fix D
        roots = mcp_pins.forbidden_roots(config)
        found = {rt: readers[rt](repo, sha) for rt in runtimes}
        hashed = {
            rt: [mcp_pins.hash_files(d, roots, base=repo.path) for d in defs]
            for rt, defs in found.items()
        }
    except (ValueError, WorktreeError) as exc:  # PinProblem is a ValueError
        print(f"nothing pinned: {exc}", file=sys.stderr)
        return 1
    # M4S final fix D: say where the definitions come from.
    if verified:
        print(f"MCP servers of {repo.alias} at {ref} ({sha[:12]}), as GitHub holds it:")
    else:
        print(
            f"MCP servers of {repo.alias} at {ref} ({sha[:12]}) (not verified "
            "against GitHub: no GitHub auth or `github:` for this repo, and a "
            "worker can move this ref; compare the commit with GitHub):"
        )
    # end M4S final fix D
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


# M4S Task 13
TRUST_HELP = (
    "Laptop mode: Switchboard records the sha256 of each repo's .git/config "
    "and refuses new worktrees and agent starts once it changed (a build run "
    "may have written a filter or hook setting into it). This shows what "
    "changed since the recorded copy (or the whole file when no copy is "
    "kept), asks, and records the file as it is now. Servers keep .git/config "
    "immutable (chattr +i) instead."
)


def _stderr(text: str) -> None:
    print(text, file=sys.stderr)


def trust_git_config(
    config: Config,
    core: Core,
    alias: str,
    *,
    yes: bool = False,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    err: Callable[[str], None] = _stderr,
) -> int:
    """`switchboard repo trust-git-config <alias>` (M4S spec §8, §13).

    Shows the operator the change (a unified diff against the copy saved
    when the hash was recorded; the whole file without one), notes M4's
    remote-config refusals that trusting does not lift, asks, re-reads the
    file and records it (`operator`) only if it is still what was shown.
    0: recorded, or nothing to do; 1: declined or refused (nothing
    recorded); 2: unknown alias, or server mode."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        err(f"unknown repo: {alias}")
        return 2
    if not worktrees.guard_applies(config):
        err(
            "server mode (worker_user is set): .git/config stays immutable with "
            "chattr +i (doctor checks it), so the laptop guard does not apply; "
            "nothing was recorded"
        )
        return 2
    state = worktrees.read_config_state(repo)
    if state.unusable is not None:
        err(
            f"{state.unusable}; fix: put back a plain .git/config file, then run "
            "this again (nothing was recorded)"
        )
        return 1
    if state.data is None or state.sha256 is None:
        err(f"{state.path} does not exist: nothing to trust (nothing was recorded)")
        return 1
    if state.extra is not None:
        refusal = worktrees._refusal(repo, state, state.extra[0])
        err(f"{refusal} (nothing was recorded)")
        return 1
    row = worktrees.guard_row(core, alias)
    if row is not None and row.sha256 == state.sha256:
        out(
            f"{state.path} matches what Switchboard recorded ({row.recorded_by}, "
            f"{row.recorded_at}): nothing to do"
        )
        return 0
    now = state.data.decode(errors="replace")
    old = worktrees.trusted_copy(config, row.sha256) if row is not None else None
    if row is None:
        out(f"no .git/config is recorded for {alias} yet; {state.path} now:")
        out(now)
    elif old is None:
        out(
            f"{state.path} changed since Switchboard recorded it "
            f"({row.recorded_by}, {row.recorded_at}); no saved copy matches the "
            "recorded hash, so here is the whole file now:"
        )
        out(now)
    else:
        out(
            f"{state.path} changed since Switchboard recorded it "
            f"({row.recorded_by}, {row.recorded_at}):"
        )
        diff = difflib.unified_diff(
            old.decode(errors="replace").splitlines(keepends=True),
            now.splitlines(keepends=True),
            fromfile=f"trusted ({row.recorded_by}, {row.recorded_at})",
            tofile="now",
        )
        out("".join(line if line.endswith("\n") else line + "\n" for line in diff))
    # M4's remote-config refusals (M4 final security review M7) stay: a
    # trusted file is not a whitelist for keys that steer fetch and push.
    from switchboard.workflow import gitops

    if problem := gitops.remote_config_problem(repo):
        out(
            "note: trusting it does not lift this; fetch and push still refuse: "
            + problem
        )
    if not yes:
        try:
            answer = ask(
                f"Trust this .git/config for {alias}? Switchboard's git and its "
                "agents will run with it. [y/N] "
            )
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            out("not trusted: nothing was recorded")
            return 1
    again = worktrees.read_config_state(repo)
    if again.sha256 != state.sha256 or again.unusable or again.extra:
        err(
            f"{state.path} changed while you were reviewing it: nothing was "
            "recorded; run the command again"
        )
        return 1
    worktrees.record_git_config(core, alias, state.sha256, "operator")
    worktrees.save_trusted_copy(config, state.data)
    out(
        f"trusted {state.path} for {alias} (sha256 {state.sha256[:12]}); a step "
        "or start the guard refused can be retried now"
    )
    return 0


# end M4S Task 13
