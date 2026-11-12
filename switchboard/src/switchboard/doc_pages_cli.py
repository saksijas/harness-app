"""087 T8: `switchboard doc-pages export PAGE_ID --out DIR` and
`switchboard doc-pages list [--task T | --jam J]` (spec §8, R36, R37).

Switchboard never publishes outward. Export is the one way a page leaves the
state dir: it re-reads the stored bytes (`store.read_verified`, the sha256
re-checked), re-runs the scan with today's config (`handoff.rescan`), and
writes the page (and a brief's `questions.md`) into DIR. It refuses a page
that is not ready, a `withheld` page, a questions brief with any finding
(stored or found again), and bytes that are not the row's. The operator then
asks Claude Code to publish the file. Opens Core like `switchboard spend`.
"""

import argparse
import contextlib
import os
import sys
import uuid
from pathlib import Path

from switchboard.config import Config, add_config_argument, repo_doc_pages

ASK = (
    "Ask Claude Code to publish {path} as a claude.ai artifact"
    " (the page has no script and loads nothing)."
)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("doc-pages", help="087: doc pages (export to share, list)")
    cmds = top.add_subparsers(dest="doc_pages_command", required=True)
    exp = cmds.add_parser(
        "export", help="write a page into a folder for Claude Code to publish"
    )
    exp.add_argument("page_id")
    exp.add_argument("--out", type=Path, required=True, help="the folder to write into")
    add_config_argument(exp)
    lst = cmds.add_parser("list", help="the doc pages of a task or a jam")
    which = lst.add_mutually_exclusive_group()
    which.add_argument("--task", default=None, help="a composed task id")
    which.add_argument("--jam", default=None, help="a jam id")
    add_config_argument(lst)


def _refuse(reason: str, code: int = 1) -> int:
    print(f"refused: {reason}", file=sys.stderr)
    return code


def _write(directory: Path, name: str, data: bytes) -> Path:
    """`directory/name`, whole or not at all; never through a symlink."""
    target = directory / name
    if target.is_symlink():
        raise OSError(f"{target} is a symlink")
    part = directory / f".{name}.{uuid.uuid4().hex[:8]}.part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(part, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(part)
    return target


def export(args: argparse.Namespace, config: Config) -> int:
    from switchboard.docpages import handoff, leak_scan, store
    from switchboard.grants_cli import _core

    if not config.settings.doc_pages.enabled:
        return _refuse(handoff.REFUSE_FLAG, 2)
    core = _core(config)
    if isinstance(core, str):
        return _refuse(core, 2)
    try:
        conn = core.conn
        row = store.get(conn, args.page_id)
        if row is None:
            return _refuse(f"no doc page {args.page_id[:40]!r}", 2)
        why = handoff.export_refusal(row)
        if why is not None:
            return _refuse(why)
        root = config.settings.doc_pages_dir
        meta = handoff.brief(conn, row.id) if row.page == "questions" else None
        try:
            html = store.read_verified(conn, root, row)
            md = None
            if row.page == "questions":
                if meta is None:
                    raise store.Unverified("this brief has no stored Markdown")
                md = store.read_verified(
                    conn, root, row, "questions.md", sha256=meta.md_sha256
                )
        except store.Unverified as exc:
            return _refuse(f"the stored page cannot be trusted: {exc}")
        repo = next((r for r in config.repos if r.alias == row.repo), None)
        # fail closed: without the repo's entry (and its opt-in) there are no
        # customers or deny terms to scan against
        if repo is None:
            return _refuse(handoff.REFUSE_REPO_GONE.format(repo=row.repo))
        if not repo_doc_pages(config, row.repo):
            return _refuse(handoff.REFUSE_REPO_OFF.format(repo=row.repo))
        try:
            found = handoff.rescan(
                row,
                html,
                md,
                repo=repo.doc_pages,
                hosts=leak_scan.brief_hosts(
                    config.settings.web_base_url, repo.egress.hosts
                ),
                audience_customer=meta.audience_customer if meta else None,
            )
        except Exception:  # fail closed: a scan that breaks is a refusal
            return _refuse("the scan did not finish; nothing was written")
        if found:
            kinds = ", ".join(f.label() for f in found[:10])
            return _refuse(f"the scan found {len(found)} (kind and place: {kinds})")
        out = args.out.expanduser()
        names = [(f"{row.id}-{row.page}.html", html)]
        if md is not None:  # the Markdown first: a failed page write removes it
            names.insert(0, (f"{row.id}-questions.md", md))
        written: list[Path] = []
        try:
            out.mkdir(parents=True, exist_ok=True)
            for name, data in names:
                written.append(_write(out, name, data))
        except OSError as exc:
            for path in written:
                with contextlib.suppress(OSError):
                    path.unlink()
            return _refuse(f"cannot write into {out}: {exc.strerror or exc}")
        written.reverse()  # the page first
        for path in written:
            print(f"wrote {path}")
        print(ASK.format(path=written[0]))
        return 0
    finally:
        core.conn.close()


def list_pages(args: argparse.Namespace, config: Config) -> int:
    from switchboard.docpages import handoff, store
    from switchboard.grants_cli import _core

    core = _core(config)
    if isinstance(core, str):
        return _refuse(core, 2)
    try:
        conn = core.conn
        if args.task:
            rows = store.for_task(conn, args.task)
        elif args.jam:
            rows = store.for_jam(conn, args.jam)
        else:
            got = conn.execute(
                "SELECT id FROM doc_pages ORDER BY created_at DESC, rowid DESC"
                " LIMIT 200"
            ).fetchall()
            rows = [r for r in (store.get(conn, str(g["id"])) for g in got) if r]
            rows.sort(key=lambda p: (p.created_at, store.PAGES.index(p.page)))
        if not rows:
            print("no doc pages")
            return 0
        doc = None
        for r in rows:
            if r.doc_id != doc:
                doc = r.doc_id
                print(f"{doc}  {r.title}")
            why = handoff.export_refusal(r)
            share = "export: yes" if why is None else f"export: no ({why})"
            reason = f"  {r.reason}" if r.reason and r.state != "ready" else ""
            print(f"  {r.id}  {r.page:<9} {r.state:<8} {share}{reason}")
        return 0
    finally:
        core.conn.close()


def run(args: argparse.Namespace, config: Config) -> int:
    if args.doc_pages_command == "export":
        return export(args, config)
    return list_pages(args, config)
