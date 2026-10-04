"""`switchboard repo add` and `switchboard repo list` (M3c Task 9)."""

import argparse
import asyncio
import sys

from switchboard.config import Config, add_config_argument  # M3c Task 6 fixes
from switchboard.core.github import github_auth
from switchboard.core.repo_registry import RepoError, add_repo
from switchboard.core.service import Core
from switchboard.core.store import connect

NO_GITHUB = (
    "GitHub is not set up: gh_config_dir is missing from switchboard.yaml. "
    "fix: set it (deploy/README.md, GitHub), then `gh auth login` as the "
    "daemon user with GH_CONFIG_DIR pointing at it"
)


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
    try:
        result = asyncio.run(
            add_repo(
                config,
                auth,
                args.slug,
                alias=args.alias,
                default_branch=args.default_branch,
                core=core,
            )
        )
    except RepoError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    repo = result.repo
    print(
        f"registered {repo.alias} at {repo.path} (default branch {repo.default_branch})"
    )
    if config.settings.worker_user and result.root_steps:
        print("as root:")
        for step in result.root_steps:
            print(f"  {step}")
    print("a running daemon picks it up within 10 seconds")
    return 0
