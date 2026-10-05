"""`switchboard repo add` and `switchboard repo list` (M3c Task 9);
`switchboard repo trust-git-config` (M4S Task 13)."""

import argparse
import asyncio
import difflib  # M4S Task 13
import sys
from collections.abc import Callable  # M4S Task 13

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
