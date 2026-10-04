"""`switchboard repo add` and `switchboard repo list` (M3c Task 9)."""

import argparse
import asyncio
import sys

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
