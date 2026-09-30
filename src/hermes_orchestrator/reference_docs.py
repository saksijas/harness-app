"""INFRA-548: generated reference docs -- CLI commands, state, events.

Mirrors the INFRA-545 pattern (:mod:`hermes_orchestrator.capabilities`):
nothing here is hand-written except a tiny event-meaning dictionary.
Everything else comes from the real running system:

* ``docs/reference/cli.md`` walks the REAL argparse parser
  (``cli._parser()``) recursively and prints every subcommand path with
  its ``help=`` text -- never a parse of ``cli.py``'s source text.
* ``docs/reference/state.md`` derives every table from the migrations:
  a fresh database is opened with :meth:`Database.open` (every migration
  applied) and its ``sqlite_master`` is read for the authoritative table
  set; each table's creating migration is attributed by replaying every
  migration file's ``CREATE TABLE`` / ``DROP TABLE`` / ``ALTER TABLE ...
  RENAME TO`` statements in order (SQL comments stripped first, so a
  comment that merely mentions ``CREATE TABLE`` in prose is never
  mistaken for a statement). Writer modules come from a static AST scan
  of ``src/hermes_orchestrator/*.py`` for ``INSERT [OR ...] INTO`` /
  ``UPDATE`` / ``DELETE FROM`` inside the string literal argument of a
  ``.execute(...)`` call, restricted to names in the authoritative table
  set (so unrelated English prose that happens to contain a table-shaped
  word is never attributed as a writer). A table written only through
  generic migration-script replay (``db._install_journal_identity``) or
  through a dynamically built table name has no writer listed here --
  left empty rather than guessed; see the table's creating migration.
* ``docs/reference/events.md`` walks the same AST for every
  ``EventInput(event_type=...)`` call: a string constant is a fixed
  event type, an f-string is recorded as its static prefix plus ``*``.
  A meaning is filled in only from :data:`EVENT_MEANINGS` (hand
  maintained, small) or left blank -- never invented.

Regenerate with ``uv run python -m hermes_orchestrator.reference_docs
--write``; ``--check`` reports stale files and exits 1.
"""

from __future__ import annotations

import argparse
import ast
import re
import sqlite3
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator import command_aliases
from hermes_orchestrator.command_names import CLI_LAUNCHER

GENERATED_MARKER = (
    "<!-- generated: python -m hermes_orchestrator.reference_docs --write -->"
)

#: Directories under ``src/hermes_orchestrator`` never scanned as writer
#: source: the migration SQL lives in ``migrations/`` (read separately,
#: as SQL, not Python), and ``__pycache__`` is never source.
_EXCLUDED_DIR_PARTS = frozenset({"migrations", "__pycache__"})


def repo_root(root: Path | None = None) -> Path:
    return Path(__file__).resolve().parents[2] if root is None else root


def reference_dir(root: Path | None = None) -> Path:
    return repo_root(root) / "docs" / "reference"


def _src_root(root: Path | None = None) -> Path:
    return repo_root(root) / "src" / "hermes_orchestrator"


def _migrations_dir(root: Path | None = None) -> Path:
    return _src_root(root) / "migrations"


def _py_files(root: Path | None = None) -> list[Path]:
    src = _src_root(root)
    files = []
    for path in src.rglob("*.py"):
        relative_parts = path.relative_to(src).parts
        if _EXCLUDED_DIR_PARTS & set(relative_parts[:-1]):
            continue
        files.append(path)
    return sorted(files)


def _module_name(path: Path, root: Path | None = None) -> str:
    src = _src_root(root)
    parts = path.relative_to(src).with_suffix("").parts
    return ".".join(("hermes_orchestrator", *parts))


# -- cli.md --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CliCommand:
    """One subcommand path (``"scratch-worktree add"``) and its real
    argparse ``help=`` text."""

    path: str
    help: str


def _cli_parser() -> argparse.ArgumentParser:
    from hermes_orchestrator import cli

    return cli._parser()


def cli_commands(
    parser: argparse.ArgumentParser | None = None,
) -> tuple[CliCommand, ...]:
    """Every CLI command and subcommand, walked from the real parser."""

    parser = _cli_parser() if parser is None else parser
    commands: list[CliCommand] = []

    def walk(node: argparse.ArgumentParser, prefix: tuple[str, ...]) -> None:
        for action in node._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            # ``_choices_actions`` only has an entry for a subparser added
            # with ``help=`` (argparse's own behavior); a subparser added
            # without help, or an alias name, is still a real, invokable
            # command and must still be walked, just with empty help text.
            help_by_name = {
                **getattr(action, "hidden_help", {}),
                **{
                    choice_action.dest: choice_action.help or ""
                    for choice_action in action._choices_actions
                },
            }
            for name, child in action.choices.items():
                path = (*prefix, name)
                commands.append(CliCommand(" ".join(path), help_by_name.get(name, "")))
                walk(child, path)

    walk(parser, ())
    return tuple(sorted(commands, key=lambda c: c.path))


def render_cli_md(commands: Iterable[CliCommand]) -> str:
    lines = [
        GENERATED_MARKER,
        "# CLI command reference",
        "",
        f"Every subcommand of `{CLI_LAUNCHER} <command...>`, read from the "
        "real argparse parser (`cli._parser()`), sorted by command path. "
        "Regenerate with `uv run python -m hermes_orchestrator.reference_docs "
        "--write`; `--check` fails when this file is stale.",
        "",
    ]
    for command in commands:
        help_text = command.help.strip() or "(no help text)"
        lines.append(f"- `{command.path}` -- {help_text}")
    lines.extend(
        [
            "",
            "## Deprecated aliases",
            "",
            "Old spellings that still parse for one release "
            "(`command_aliases.aliases()`); each prints a one-line "
            "deprecation note on stderr, except hook names, which stay "
            "silent.",
            "",
        ]
    )
    for old, new in command_aliases.aliases():
        lines.append(f"- `{old}` -- alias of `{new}`")
    lines.append("")
    return "\n".join(lines)


# -- state.md --------------------------------------------------------------

#: Order of statement kinds matters: they are applied in the order they
#: occur in the file, not grouped by kind, so a create/drop/rename
#: sequence within one migration is attributed correctly.
_TABLE_STMT_RE = re.compile(
    r'CREATE TABLE\s+(?:IF NOT EXISTS\s+)?"?(?P<create>[A-Za-z_]\w*)"?'
    r'|DROP TABLE\s+(?:IF EXISTS\s+)?"?(?P<drop>[A-Za-z_]\w*)"?'
    r'|ALTER TABLE\s+"?(?P<rename_from>[A-Za-z_]\w*)"?\s+RENAME TO\s+'
    r'"?(?P<rename_to>[A-Za-z_]\w*)"?',
    re.IGNORECASE,
)

_SQL_COMMENT_RE = re.compile(r"--[^\n]*")


def _strip_sql_comments(text: str) -> str:
    return _SQL_COMMENT_RE.sub("", text)


def _migration_files(root: Path | None = None) -> list[Path]:
    return sorted(_migrations_dir(root).glob("[0-9][0-9][0-9][0-9]_*.sql"))


def creating_migrations(root: Path | None = None) -> dict[str, str]:
    """Every table's creating migration file name, replaying every
    migration's ``CREATE`` / ``DROP`` / ``ALTER ... RENAME TO`` in file
    order. A rename carries the ORIGINAL creating migration forward --
    renaming a table does not re-create it."""

    creators: dict[str, str] = {}
    for path in _migration_files(root):
        text = _strip_sql_comments(path.read_text(encoding="utf-8"))
        for match in _TABLE_STMT_RE.finditer(text):
            if match.group("create"):
                creators[match.group("create")] = path.name
            elif match.group("drop"):
                creators.pop(match.group("drop"), None)
            elif match.group("rename_from"):
                old, new = match.group("rename_from"), match.group("rename_to")
                prior = creators.pop(old, None)
                creators[new] = prior if prior is not None else path.name
    return creators


def live_tables(root: Path | None = None) -> frozenset[str]:
    """The authoritative current table set: every migration applied to a
    throwaway database, then read back from ``sqlite_master``. This is
    the real schema, not a text guess -- it is what
    :meth:`~hermes_orchestrator.db.Database.open` actually produces."""

    from hermes_orchestrator.db import Database

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "state.db"
        database = Database.open(db_path)
        database.close()
        connection = sqlite3.connect(db_path)
        try:
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        finally:
            connection.close()
    return frozenset(row[0] for row in rows)


#: DML the writer scan recognizes, including SQLite's ``INSERT OR ...``
#: and ``UPDATE OR ...`` conflict-resolution forms.
_DML_RE = re.compile(
    r"\b(?:INSERT\s+(?:OR\s+\w+\s+)?INTO"
    r"|UPDATE(?:\s+OR\s+\w+)?"
    r"|DELETE\s+FROM)\s+\"?(?P<table>[A-Za-z_]\w*)\"?",
    re.IGNORECASE,
)


def _sql_string_literals(tree: ast.AST) -> list[str]:
    """The string argument of every ``....execute(...)`` call in
    ``tree``: a plain constant in full, an f-string as its static
    prefix (dynamic table names are out of a static scan's reach)."""

    texts: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "execute"):
            continue
        if not node.args:
            continue
        argument = node.args[0]
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            texts.append(argument.value)
        elif isinstance(argument, ast.JoinedStr) and argument.values:
            first = argument.values[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                texts.append(first.value)
    return texts


def table_writers(
    tables: frozenset[str], root: Path | None = None
) -> dict[str, tuple[str, ...]]:
    """``table -> sorted writer module names``, from a static AST scan of
    ``src/hermes_orchestrator/*.py`` for DML inside a ``.execute(...)``
    call's SQL string, restricted to names already known to be real
    tables (so English prose that happens to contain a table-shaped word
    is never mistaken for a write site)."""

    writers: dict[str, set[str]] = {table: set() for table in tables}
    for path in _py_files(root):
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            continue
        module = _module_name(path, root)
        for sql in _sql_string_literals(tree):
            for match in _DML_RE.finditer(sql):
                table = match.group("table")
                if table in writers:
                    writers[table].add(module)
    return {table: tuple(sorted(modules)) for table, modules in writers.items()}


def render_state_md(
    tables: frozenset[str],
    creators: dict[str, str],
    writers: dict[str, tuple[str, ...]],
) -> str:
    lines = [
        GENERATED_MARKER,
        "# State reference",
        "",
        "Every durable table, from the migrations actually applied by "
        "`Database.open` (never a text guess): the creating migration is "
        "the file whose `CREATE TABLE` (or the earliest ancestor of a "
        "rename chain) produced it, and the writer modules are found by "
        "an AST scan of `src/hermes_orchestrator/*.py` for `INSERT` / "
        "`UPDATE` / `DELETE` inside an `.execute(...)` call's SQL "
        "string. A table with no writer listed is written only through "
        "generic migration-script replay or a dynamically built table "
        "name -- see its migration, not a writer module, for how. "
        "Regenerate with `uv run python -m hermes_orchestrator.reference_docs "
        "--write`; `--check` fails when this file is stale.",
        "",
        "| table | creating migration | writer module(s) |",
        "| --- | --- | --- |",
    ]
    for table in sorted(tables):
        migration = creators.get(table, "(unknown)")
        modules = ", ".join(f"`{m}`" for m in writers.get(table, ())) or "(none found)"
        lines.append(f"| `{table}` | `{migration}` | {modules} |")
    lines.append("")
    return "\n".join(lines)


# -- events.md -------------------------------------------------------------

#: A small, hand-maintained meaning for a handful of central event types.
#: Every other event type prints with an empty meaning rather than a
#: guessed one -- see the module docstring.
EVENT_MEANINGS: dict[str, str] = {
    "lead_child.returned_without_report": (
        "a child's stop carried no report (INFRA-606); surfaced once at the "
        "lead's next Stop"
    ),
    "lead_child.report_gap_surfaced": (
        "the lead's Stop surfaced (or retired) one returned-without-report mark"
    ),
    "lead_seat.worker_shortfall": (
        "a lead seat flipped between short and not short of its worker "
        "target (INFRA-606)"
    ),
    "issue.admitted": "an issue was admitted into the private queue",
    "acceptance.required": "an issue now has an active acceptance gate",
    "acceptance.satisfied": "an issue's acceptance gate predicates all hold",
    "reconciliation.deferred_completed": (
        "the daemon's first maintenance pass settled the startup stages "
        "left until after daemon.started (Linear, INFRA-616); findings "
        "appended to the startup run"
    ),
    "review.*": "a candidate review moved to a new state (`review.<state>`)",
    "reviewer_fix.*": (
        "a bounded reviewer-fix moved to a new state (`reviewer_fix.<state>`)"
    ),
    "runtime_activation.failed": "a runtime activation attempt failed",
    "activation.kickstarted": (
        "an activation apply is about to restart the fleet; payload "
        "`generation` and `rollback`. Startup timing starts here (INFRA-613)"
    ),
    "reconciliation.stage_completed": (
        "one startup reconciliation stage finished; payload `stage` and "
        "`seconds` (INFRA-613)"
    ),
    "seat_login.adopted": (
        "a manual /login in a seat was adopted as that seat's grant (INFRA-608)"
    ),
    "seat_login.observed": (
        "the census recorded a seat's stored-login baseline under its grant"
    ),
    "subagent_packet.*": (
        "a subagent packet moved to a new state "
        "(`subagent_packet.<target_state>`)"
    ),
    "context.*": "a seat's context pressure moved to a new state",
    "process.*": "a leased process moved to a new phase or state",
}


@dataclass(frozen=True, slots=True)
class EventType:
    """One event type: ``literal`` (a fixed type) or ``prefix.*`` (an
    f-string whose static prefix is known but whose suffix is chosen at
    runtime), the modules that emit it, and its meaning when known."""

    literal: str
    modules: tuple[str, ...]
    meaning: str


def _call_target_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _module_string_constants(tree: ast.AST) -> dict[str, str]:
    """Every module-level ``NAME = "literal"`` assignment -- the fixed
    vocabulary a thin forwarding call (``self._commit(event_type=X)``)
    draws its argument from."""

    constants: dict[str, str] = {}
    for node in getattr(tree, "body", ()):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if (
            isinstance(target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            constants[target.id] = node.value.value
    return constants


_FuncDef = ast.FunctionDef | ast.AsyncFunctionDef


def _enclosing_functions(tree: ast.AST) -> dict[int, _FuncDef | None]:
    """Every ``Call`` node's innermost enclosing function/method, keyed by
    ``id(call)`` -- used to trace a forwarded ``event_type`` argument back
    to its real callers."""

    mapping: dict[int, _FuncDef | None] = {}

    def visit(node: ast.AST, current: _FuncDef | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            current = node
        elif isinstance(node, ast.Call):
            mapping[id(node)] = current
        for child in ast.iter_child_nodes(node):
            visit(child, current)

    visit(tree, None)
    return mapping


def _positional_params(func: _FuncDef) -> list[str]:
    return [a.arg for a in func.args.args if a.arg not in ("self", "cls")]


def _bound_argument(call: ast.Call, params: list[str], param: str) -> ast.expr | None:
    for keyword in call.keywords:
        if keyword.arg == param:
            return keyword.value
    if param in params:
        index = params.index(param)
        if index < len(call.args):
            return call.args[index]
    return None


def _forwarded_literals(
    param: str,
    func: _FuncDef,
    tree: ast.AST,
    constants: dict[str, str],
    enclosing: dict[int, _FuncDef | None],
    depth: int,
) -> set[str]:
    """Every literal string that can flow into parameter ``param`` of
    ``func``, tracing a bare-Name argument back through same-module
    callers -- a thin wrapper (``_commit`` / ``_commit_outcome`` in
    :mod:`hermes_orchestrator.role_drift_reconcile`) that forwards its own
    ``event_type`` parameter to ``EventInput`` rather than passing a
    literal directly. ``depth`` bounds the trace so an unrelated
    same-named method elsewhere in the file cannot spin the scan."""

    if depth <= 0:
        return set()
    params = _positional_params(func)
    literals: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_target_name(node) != func.name:
            continue
        argument = _bound_argument(node, params, param)
        if argument is None:
            continue
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            literals.add(argument.value)
        elif isinstance(argument, ast.Name):
            if argument.id in constants:
                literals.add(constants[argument.id])
                continue
            caller = enclosing.get(id(node))
            if caller is not None and caller is not func:
                literals |= _forwarded_literals(
                    argument.id, caller, tree, constants, enclosing, depth - 1
                )
    return literals


def _event_type_literals(tree: ast.AST) -> list[tuple[str, bool]]:
    """``(text, is_dynamic)`` for every ``EventInput(event_type=...)``
    call in ``tree``. ``is_dynamic`` marks an f-string, whose ``text`` is
    only its static leading prefix. A bare Name is resolved first against
    this module's own string constants, then -- for a thin wrapper that
    only forwards its own parameter -- traced back through same-module
    callers (see :func:`_forwarded_literals`)."""

    constants = _module_string_constants(tree)
    enclosing = _enclosing_functions(tree)
    found: list[tuple[str, bool]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _call_target_name(node) != "EventInput":
            continue
        for keyword in node.keywords:
            if keyword.arg != "event_type":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found.append((value.value, False))
            elif isinstance(value, ast.JoinedStr) and value.values:
                first = value.values[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.append((first.value + "*", True))
            elif isinstance(value, ast.Name):
                if value.id in constants:
                    found.append((constants[value.id], False))
                    continue
                func = enclosing.get(id(node))
                if func is not None:
                    for literal in _forwarded_literals(
                        value.id, func, tree, constants, enclosing, 4
                    ):
                        found.append((literal, False))
    return found


def event_types(root: Path | None = None) -> tuple[EventType, ...]:
    emitters: dict[str, set[str]] = {}
    for path in _py_files(root):
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            continue
        module = _module_name(path, root)
        for literal, _dynamic in _event_type_literals(tree):
            emitters.setdefault(literal, set()).add(module)
    return tuple(
        EventType(
            literal=literal,
            modules=tuple(sorted(modules)),
            meaning=EVENT_MEANINGS.get(literal, ""),
        )
        for literal, modules in sorted(emitters.items())
    )


def render_events_md(events: Iterable[EventType]) -> str:
    lines = [
        GENERATED_MARKER,
        "# Event reference",
        "",
        "Every event type, from a static AST scan of "
        "`src/hermes_orchestrator/*.py` for `EventInput(event_type=...)`. "
        "A type ending `*` is an f-string's static prefix (the suffix is "
        "chosen at runtime); meaning is filled in only from a small "
        "hand-maintained dictionary in the generator and left blank "
        "otherwise -- never invented. Regenerate with `uv run python -m "
        "hermes_orchestrator.reference_docs --write`; `--check` fails when "
        "this file is stale.",
        "",
        "| event_type | emitter module(s) | meaning |",
        "| --- | --- | --- |",
    ]
    for event in events:
        modules = ", ".join(f"`{m}`" for m in event.modules)
        lines.append(f"| `{event.literal}` | {modules} | {event.meaning} |")
    lines.append("")
    return "\n".join(lines)


# -- generation driver -------------------------------------------------


def expected_files(root: Path | None = None) -> dict[Path, str]:
    directory = reference_dir(root)
    commands = cli_commands()
    tables = live_tables(root)
    creators = creating_migrations(root)
    writers = table_writers(tables, root)
    events = event_types(root)
    return {
        directory / "cli.md": render_cli_md(commands),
        directory / "state.md": render_state_md(tables, creators, writers),
        directory / "events.md": render_events_md(events),
    }


def stale_files(root: Path | None = None) -> list[Path]:
    stale = []
    for path, text in expected_files(root).items():
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            stale.append(path)
    return stale


def write_files(root: Path | None = None) -> list[Path]:
    written = []
    for path, text in expected_files(root).items():
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m hermes_orchestrator.reference_docs"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--repo-root", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.write:
        for path in write_files(args.repo_root):
            print(f"wrote {path}")
        return 0
    stale = stale_files(args.repo_root)
    for path in stale:
        print(f"stale reference doc: {path}", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
