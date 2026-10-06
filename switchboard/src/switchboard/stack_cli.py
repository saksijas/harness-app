"""`switchboard stack-review add|list|export` (M4b Task 14).

The CLI creates drafts and exports; it never contacts GitHub (plan
decision, spec U17). `add` writes a draft only: the operator starts it from
the dashboard or chat, which reads the PRs and checks the order (as `task
add` refuses `--mode deliver`). Like `task add`, it writes through its own
`Core` on the daemon's database (WAL); `create_draft` is the one write, in
one transaction.

Everything printed is plain text with control and bidi characters dropped:
refusals echo operator input, and an export carries PR titles and
agent-written text (already neutralised Markdown, stripped again here)."""

import argparse
import re
import sqlite3
import sys
from pathlib import Path

from switchboard.config import Config, add_config_argument
from switchboard.core import persona_seed, persona_store
from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect
from switchboard.workflow.stack import intake as stack_intake
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack.export import (
    gate,  # M4S final fix A
    linear_keys,
    render_markdown,
)
from switchboard.workflow.stack.types import StackRefused, StackView

# C0 controls except \t and \n, DEL, C1 controls, and the bidirectional
# marks, overrides and isolates (body._CONTROL's set).
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‎‏؜‪-‮⁦-⁩]")
FRESHNESS_LINE = (
    "_Freshness as last recorded: {freshness} (checked {checked}). "
    "Exported by the CLI, which does not contact GitHub._"
)


def plain(text: str, *, one_line: bool = False) -> str:
    """Untrusted text, safe for a terminal."""
    text = _CONTROL.sub("", text)
    return " ".join(text.split()) if one_line else text


def add_parsers(sub: argparse._SubParsersAction) -> None:
    group = sub.add_parser(
        "stack-review",
        help="review a stack of PRs: drafts, list, export (read-only on GitHub)",
    ).add_subparsers(dest="stack_command", required=True)
    add = group.add_parser(
        "add",
        help="create a draft stack review (start it from the dashboard or chat)",
        description=(
            "Creates a draft only and contacts nothing: no gh, no git fetch. "
            "Starting it (dashboard or chat) reads the PRs and checks the order. "
            "Exit 2 when the request is refused; nothing is written then."
        ),
    )
    add.add_argument("urls", nargs="+", metavar="URL", help="PR URLs, bottom first")
    add.add_argument("--repo", default=None, help="registered repo alias")
    add.add_argument(
        "--persona-pr",
        default=None,
        metavar="NAME",
        help="per-PR reviewer persona (default: Stack Reviewer)",
    )
    add.add_argument(
        "--persona-stack",
        default=None,
        metavar="NAME",
        help="combined reviewer persona (default: Stack Reviewer)",
    )
    lst = group.add_parser("list", help="stack reviews, newest first")
    lst.add_argument("--limit", type=int, default=50)
    exp = group.add_parser(
        "export",
        help="a review as Markdown, from stored rows (freshness as last recorded)",
    )
    exp.add_argument("review_id")
    exp.add_argument("--snapshot", default=None, metavar="SS_ID")
    exp.add_argument("--pr", type=int, default=None, metavar="N")
    exp.add_argument("--out", type=Path, default=None, help="write to a file")
    # M4S final fix A
    exp.add_argument(
        "--allow-findings",
        action="store_true",
        help="export even when the leak scan flags something (only if every "
        "finding is expected)",
    )
    # end M4S final fix A
    for p in (add, lst, exp):
        add_config_argument(p)


def _error(reason: str, fix: str = "") -> int:
    print(f"error: {plain(reason, one_line=True)}", file=sys.stderr)
    if fix:
        print(f"fix: {plain(fix, one_line=True)}", file=sys.stderr)
    return 2


def run(args: argparse.Namespace, config: Config) -> int:
    try:
        config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        core = Core(connect(config.settings.db_path))
        if args.stack_command == "add":
            return _add(args, config, core)
        if args.stack_command == "list":
            return _list(args, core)
        return _export(args, core, linear_keys(config))
    except (sqlite3.Error, PermissionError) as exc:
        return _error(
            f"cannot use the database {config.settings.db_path}: {exc}",
            "try again; run as the daemon user (deploy/README.md, step 5)",
        )


# --- add ---------------------------------------------------------------------------


class _UnknownPersona(Exception):
    pass


def _persona_id(core: Core, name: str | None) -> str | None:
    """`task add --persona`'s lookup: any case; an active persona wins over
    an archived one. Role and archive checks are `create_draft`'s."""
    if name is None:
        return None
    wanted = persona_store.name_key(name.strip())
    named = [
        p
        for p in persona_store.list_personas(core, include_archived=True)
        if persona_store.name_key(p.name) == wanted
    ]
    match = next((p for p in named if not p.archived), named[0] if named else None)
    if match is None:
        raise _UnknownPersona(name)
    return match.id


def _add(args: argparse.Namespace, config: Config, core: Core) -> int:
    persona_seed.seed_personas(core)  # as `task add`: a new database has none
    try:
        personas = stack_intake.StackPersonas(
            pr=_persona_id(core, args.persona_pr),
            stack=_persona_id(core, args.persona_stack),
        )
    except _UnknownPersona as exc:
        return _error(
            f"unknown persona: {exc.args[0]}",
            "switchboard persona list (role review_stack), or leave it out",
        )
    try:
        created = stack_intake.create_draft(
            core,
            config,
            args.urls,
            repo_alias=args.repo,
            personas=personas,
            by="operator",
            via="cli",
        )
    except StackRefused as exc:
        code = _error(exc.reason, exc.fix)
        if exc.suggestion:
            order = " ".join(f"#{n}" for n in exc.suggestion)
            print(f"suggested order: {order}", file=sys.stderr)
        return code
    rv = srec.get_review(core, created.review_id)
    nums = ", ".join(f"#{int(p['number'])}" for p in rv.prs)
    line = f"created stack review {rv.id} (draft): {rv.repo_slug} {nums}"
    print(plain(line, one_line=True))
    link = f"{config.settings.base_url}/app/stack-reviews/{rv.id}"
    print(f"start it: {plain(link, one_line=True)}")
    return 0


# --- list --------------------------------------------------------------------------


def _list_line(view: StackView) -> str:
    rv, snap = view.review, view.snapshot
    nums = " ".join(f"#{int(p['number'])}" for p in rv.prs)
    status = view.workflow_status or "-"
    freshness = snap.freshness if snap is not None else "-"
    packets = [f for f in view.findings if f.kind == "packet"]
    critical = sum(f.severity == "Critical" for f in packets)
    fields = (rv.id, rv.repo_slug, nums, status, freshness)
    counts = f"{len(packets)} findings ({critical} critical)"
    return "  ".join(plain(f, one_line=True) for f in (*fields, counts))


def _list(args: argparse.Namespace, core: Core) -> int:
    for rv in srec.reviews_page(core, limit=max(1, args.limit)):
        print(_list_line(srec.load_stack_view(core, rv.id)))
    return 0


# --- export ------------------------------------------------------------------------


def _export(args: argparse.Namespace, core: Core, keys: tuple[str, ...] = ()) -> int:
    try:
        view = srec.load_stack_view(core, args.review_id, args.snapshot)
    except NotFound as exc:
        return _error(str(exc), "switchboard stack-review list")
    snap = view.snapshot
    if (
        args.pr is not None
        and snap is not None
        and all(p.number != args.pr for p in view.prs)
    ):
        return _error(
            f"snapshot {snap.id} has no PR #{args.pr}",
            "name one of: " + " ".join(f"#{p.number}" for p in view.prs),
        )
    text = render_markdown(view, pr=args.pr, linear_keys=keys)
    if snap is not None:
        text = (
            text.rstrip("\n")
            + "\n\n"
            + FRESHNESS_LINE.format(
                freshness=snap.freshness, checked=snap.checked_at or "never"
            )
            + "\n"
        )
    text = plain(text)
    # M4S final fix A: withheld (exit 1) when the leak scan flags something,
    # unless the operator allows it.
    withheld = False
    if not getattr(args, "allow_findings", False):
        shown, scan = gate(text)
        withheld = bool(scan.findings)
        text = plain(shown)
    # end M4S final fix A
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8")
    # M4S final fix A
    if withheld:
        print(
            "Possible secret or data leak: the export was withheld; read the "
            "review on the dashboard, or export it with --allow-findings if "
            "every finding is expected",
            file=sys.stderr,
        )
        return 1
    # end M4S final fix A
    return 0
