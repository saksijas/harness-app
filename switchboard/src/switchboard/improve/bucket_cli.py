"""`switchboard improve bucket show|edit|sync` (P5a Task 2)."""

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from switchboard.config import Config, add_config_argument
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.improve import bucket


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("improve", help="the self-improvement helpers")
    cmds = top.add_subparsers(dest="improve_command", required=True)
    b = cmds.add_parser("bucket", help="the operator's markdown bucket list")
    bc = b.add_subparsers(dest="bucket_command", required=True)
    for name, text in (
        ("show", "print the bucket list file"),
        ("edit", "open the file in $EDITOR, then sync it"),
        ("sync", "make the open lines backlog items"),
    ):
        add_config_argument(bc.add_parser(name, help=text))
    # P5a Task 5
    ing = cmds.add_parser(
        "ingest", help="turn pasted ideas (a file, or - for stdin) into findings"
    )
    ing.add_argument("source")
    add_config_argument(ing)
    # end P5a Task 5


# P5a Task 5: `improve ingest <file|->`
def _ingest(config: Config, source: str) -> int:
    from switchboard.improve import scout

    text = (
        sys.stdin.read()
        if source == "-"
        else Path(source).read_text("utf-8", "replace")
    )
    if len(text.encode()) > scout.PASTE_MAX_BYTES:
        print(f"error: over {scout.PASTE_MAX_BYTES} bytes", file=sys.stderr)
        return 2
    db_path = config.settings.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(db_path))
    try:
        added = scout.ingest(core, text)
    finally:
        core.conn.close()
    print(f"added {added} findings")
    return 0


# end P5a Task 5


def _sync(config: Config) -> int:
    db_path = config.settings.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(db_path))
    try:
        res = bucket.sync(core, config, bucket.bucket_path(config))
    finally:
        core.conn.close()
    print(
        f"added {len(res.added)}, unchanged {res.unchanged}, "
        f"removed {len(res.removed)}, refused {len(res.refused)}"
    )
    for note in res.refused:
        print(f"refused: {note}", file=sys.stderr)
    return 0


def run(args: argparse.Namespace, config: Config) -> int:
    if args.improve_command == "ingest":  # P5a Task 5
        return _ingest(config, args.source)
    path = bucket.bucket_path(config)
    cmd = args.bucket_command
    if cmd == "show":
        text = bucket.read(path)
        print(text if text else f"(empty: {path})", end="" if text else "\n")
        return 0
    if cmd == "edit":
        path.parent.mkdir(parents=True, exist_ok=True)
        opened = bucket.read(path)
        editing = path.with_name(path.name + ".edit")
        bucket.write(editing, opened)
        editor = shlex.split(os.environ.get("EDITOR") or "vi")
        try:
            if subprocess.run([*editor, str(editing)]).returncode != 0:
                print("error: the editor failed; nothing was saved", file=sys.stderr)
                return 2
            edited = bucket.read(editing)
        finally:
            editing.unlink(missing_ok=True)
        with bucket.locked(path):
            if bucket.etag(bucket.read(path)) != bucket.etag(opened):
                print(
                    "error: the bucket list changed while you edited it; "
                    "nothing was saved. Edit again.",
                    file=sys.stderr,
                )
                return 2
            bucket.write(path, edited)
    return _sync(config)
