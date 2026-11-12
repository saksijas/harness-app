"""079: `switchboard wiki init | check | commit -m MSG | select`.

The wiki is `<state dir>/pr-review/data/wiki`, its own git repository.
`commit` is the only way a change reaches a prompt: it runs the gate and
commits, or sets the change aside under `refs/wiki/rejected/` and says why. `select`
prints what a PR (`--path`, `--text`) or a brief would get.
"""

from __future__ import annotations

import argparse
import json
import sys

from switchboard.config import Config, add_config_argument


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("wiki", help="the reviewer wiki: dated, sourced fact pages")
    inner = top.add_subparsers(dest="wiki_command", required=True)
    add_config_argument(inner.add_parser("init", help="create the wiki repository"))
    check = inner.add_parser("check", help="run the gate on the working tree")
    add_config_argument(check)
    commit = inner.add_parser("commit", help="gate and commit the working tree")
    commit.add_argument("-m", "--message", required=True, help="one line: what changed")
    add_config_argument(commit)
    sel = inner.add_parser("select", help="the pages a PR or brief would get")
    sel.add_argument(
        "--repo", required=True, help="repository (alias, owner/name or name)"
    )
    sel.add_argument(
        "--path", action="append", default=[], help="a changed path (repeatable)"
    )
    sel.add_argument("--text", default="", help="PR title and body, or a brief")
    sel.add_argument("--json", action="store_true")
    add_config_argument(sel)


def _print_verdict(result) -> None:
    if result.verdict is None:
        print(result.note)
        return
    for c in result.verdict.checks:
        print(f"{'ok  ' if c.ok else 'FAIL'} {c.n} {c.name}")
        for problem in c.problems:
            print(f"       {problem}")


def run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.wiki import select, store

    root = store.wiki_dir(config.settings.db_path.parent)
    try:
        if args.wiki_command == "init":
            sha = store.init(root)
            print(f"wiki started at {root} ({sha[:12]})")
            return 0
        if args.wiki_command == "check":
            result = store.check(root)
            _print_verdict(result)
            return 0 if result.ok else 1
        if args.wiki_command == "commit":
            result = store.commit(root, args.message)
            _print_verdict(result)
            if result.ok and result.sha:
                print(f"committed {result.sha[:12]}")
            elif not result.ok:
                print(
                    "rejected: the tree is back at HEAD; the change is kept at "
                    f"{result.rejected_ref} (`git -C {root} checkout "
                    f"{(result.rejected or '')[:12]} -- .` to fix it)",
                    file=sys.stderr,
                )
            return 0 if result.ok else 1
        block = select.pick(root, paths=args.path, text=args.text, repos=[args.repo])
        if args.json:
            print(
                json.dumps(
                    {
                        "injected": list(block.injected),
                        "chars": len(block.text),
                        "skipped": [list(s) for s in block.skipped],
                    }
                )
            )
        else:
            print("\n".join(block.injected) or "(nothing picked)")
            for name, why in block.skipped:
                print(f"skipped {name}: {why}", file=sys.stderr)
        return 0
    except store.WikiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
