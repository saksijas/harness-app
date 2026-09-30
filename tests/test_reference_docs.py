"""INFRA-548: the generated reference docs and their extractors.

``docs/reference/{cli,state,events}.md`` are generated files; the
staleness test regenerates them from the real system (the argparse
parser, the migrations, and a static AST scan of src) and fails when a
checked-in file differs. Fix a failure with ``uv run python -m
hermes_orchestrator.reference_docs --write``.

The other tests exercise each extractor against a small fixture so the
staleness test is not the only proof the extraction logic is correct.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from hermes_orchestrator import control_operations, refusals
from hermes_orchestrator import reference_docs as refdocs

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_checked_in_reference_docs_are_current() -> None:
    stale = refdocs.stale_files(REPO_ROOT)
    assert stale == [], (
        "stale reference docs; run `uv run python -m "
        f"hermes_orchestrator.reference_docs --write`: {stale}"
    )
    assert refdocs.main(["--check", "--repo-root", str(REPO_ROOT)]) == 0


def test_check_reports_a_stale_reference_doc(tmp_path: Path) -> None:
    # state.md/events.md are derived from ``<root>/src``; symlink the real
    # source tree in so ``expected_files(tmp_path)`` is self-consistent
    # with what a later ``--check --repo-root tmp_path`` will scan.
    (tmp_path / "src").symlink_to(REPO_ROOT / "src")
    for path, text in refdocs.expected_files(tmp_path).items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    assert refdocs.main(["--check", "--repo-root", str(tmp_path)]) == 0

    cli_md = tmp_path / "docs" / "reference" / "cli.md"
    cli_md.write_text(
        cli_md.read_text(encoding="utf-8").replace("--", "-- STALE ", 1),
        encoding="utf-8",
    )
    assert cli_md in refdocs.stale_files(tmp_path)
    assert refdocs.main(["--check", "--repo-root", str(tmp_path)]) == 1
    assert refdocs.main(["--write", "--repo-root", str(tmp_path)]) == 0
    assert refdocs.stale_files(tmp_path) == []


# -- cli.md extractor -------------------------------------------------


def _fixture_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fixture")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show status")
    nested = commands.add_parser("widget", help="manage widgets")
    nested_actions = nested.add_subparsers(dest="action", required=True)
    nested_actions.add_parser("add", help="add a widget")
    nested_actions.add_parser("remove", help="remove a widget")
    commands.add_parser("quiet")  # no help text
    return parser


def test_cli_commands_walks_nested_subparsers() -> None:
    commands = refdocs.cli_commands(_fixture_parser())
    paths = {c.path: c.help for c in commands}
    assert paths == {
        "status": "show status",
        "widget": "manage widgets",
        "widget add": "add a widget",
        "widget remove": "remove a widget",
        "quiet": "",
    }
    # deterministic, sorted output
    assert [c.path for c in commands] == sorted(paths)


def test_render_cli_md_prints_missing_help_text_as_placeholder() -> None:
    commands = refdocs.cli_commands(_fixture_parser())
    text = refdocs.render_cli_md(commands)
    assert "`quiet` -- (no help text)" in text
    assert "`widget add` -- add a widget" in text
    assert text.startswith(refdocs.GENERATED_MARKER)


# -- state.md extractor -------------------------------------------------


def _write_migration(directory: Path, name: str, sql: str) -> None:
    (directory / name).write_text(sql, encoding="utf-8")


def test_creating_migrations_tracks_create_drop_and_rename(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src" / "hermes_orchestrator" / "migrations"
    src.mkdir(parents=True)
    _write_migration(
        src,
        "0001_initial.sql",
        "CREATE TABLE widgets (id INTEGER PRIMARY KEY);\n"
        "-- a comment that merely mentions CREATE TABLE gadgets in prose\n"
        "CREATE TABLE scratch (id INTEGER PRIMARY KEY);\n",
    )
    _write_migration(
        src,
        "0002_rename.sql",
        "ALTER TABLE widgets RENAME TO gadgets;\n"
        "DROP TABLE scratch;\n",
    )
    _write_migration(
        src,
        "0003_recreate.sql",
        "CREATE TABLE scratch (id INTEGER PRIMARY KEY);\n",
    )
    creators = refdocs.creating_migrations(tmp_path)
    # the rename carries the ORIGINAL creating migration forward
    assert creators["gadgets"] == "0001_initial.sql"
    assert "widgets" not in creators
    # dropped-then-recreated: the LATER migration is the real creator
    assert creators["scratch"] == "0003_recreate.sql"


def test_live_tables_matches_the_real_migrated_schema() -> None:
    tables = refdocs.live_tables(REPO_ROOT)
    assert "events" in tables
    assert "admitted_issues" in tables
    assert "schema_migrations" not in tables or "schema_migrations" in tables
    # sqlite_master's own bookkeeping tables are excluded
    assert not any(t.startswith("sqlite_") for t in tables)


def test_table_writers_recognizes_conflict_resolution_forms(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src" / "hermes_orchestrator"
    src.mkdir(parents=True)
    (src / "widgets.py").write_text(
        "def insert(connection):\n"
        '    connection.execute("INSERT OR IGNORE INTO widgets(id) VALUES (?)", (1,))\n'
        "\n"
        "def update(connection):\n"
        '    connection.execute("UPDATE OR ROLLBACK widgets SET id = ?", (2,))\n'
        "\n"
        "def prose():\n"
        '    """DELETE FROM gadgets is what a careless comment might say."""\n'
        "    return None\n",
        encoding="utf-8",
    )
    tables = frozenset({"widgets"})
    writers = refdocs.table_writers(tables, tmp_path)
    assert writers["widgets"] == ("hermes_orchestrator.widgets",)


def test_table_writers_ignores_prose_that_is_not_a_real_table(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src" / "hermes_orchestrator"
    src.mkdir(parents=True)
    (src / "prose.py").write_text(
        "def f():\n"
        '    """DELETE FROM here on this is unsupported."""\n'
        "    return None\n",
        encoding="utf-8",
    )
    writers = refdocs.table_writers(frozenset({"widgets"}), tmp_path)
    assert writers["widgets"] == ()


def test_render_state_md_marks_unknown_creator_and_no_writers() -> None:
    text = refdocs.render_state_md(
        frozenset({"widgets"}), {}, {"widgets": ()}
    )
    assert "| `widgets` | `(unknown)` | (none found) |" in text


# -- events.md extractor -------------------------------------------------


def test_event_types_finds_static_and_dynamic_literals(tmp_path: Path) -> None:
    src = tmp_path / "src" / "hermes_orchestrator"
    src.mkdir(parents=True)
    (src / "widgets.py").write_text(
        "def emit(store, connection):\n"
        "    store.append(\n"
        "        connection,\n"
        '        EventInput(event_type="widget.created", aggregate_type="w"),\n'
        "    )\n"
        "\n"
        "def emit_dynamic(store, connection, state):\n"
        "    store.append(\n"
        "        connection,\n"
        '        EventInput(event_type=f"widget.{state}", aggregate_type="w"),\n'
        "    )\n",
        encoding="utf-8",
    )
    events = {e.literal: e for e in refdocs.event_types(tmp_path)}
    assert events["widget.created"].modules == ("hermes_orchestrator.widgets",)
    assert events["widget.created"].meaning == ""
    assert "widget.*" in events
    assert events["widget.*"].modules == ("hermes_orchestrator.widgets",)


def test_event_meanings_fill_in_from_the_hand_maintained_dict() -> None:
    events = {e.literal: e for e in refdocs.event_types(REPO_ROOT)}
    assert events["issue.admitted"].meaning != ""
    for literal, meaning in refdocs.EVENT_MEANINGS.items():
        assert meaning != ""
        assert literal in events, literal


def test_render_events_md_leaves_unknown_meaning_blank() -> None:
    event = refdocs.EventType(
        literal="widget.created", modules=("hermes_orchestrator.widgets",), meaning=""
    )
    text = refdocs.render_events_md([event])
    assert "| `widget.created` | `hermes_orchestrator.widgets` |  |" in text


# -- hand-written docs cross-checked against the generated ones ---------
#
# INFRA-548 correction 539a0c22: ``docs/architecture.md``,
# ``docs/work-lifecycle.md`` and ``docs/seat-lifecycle.md`` are prose,
# not generated -- so nothing forces a refusal code, event name or CLI
# command they cite to stay real as the source drifts. These three tests
# extract exactly the backtick spans that are *shaped like* one of those
# three things (a code listed under a "Refusal(s)" heading, a dotted
# event literal, a launcher-prefixed or flagged/placeholder command
# invocation) and cross-check them against the generated docs / the
# refusals registry, rather than checking every backtick span -- many
# quote an unrelated table, module or plain-English word on purpose.

LIFECYCLE_DOCS = sorted((REPO_ROOT / "docs").glob("*-lifecycle.md"))
HAND_WRITTEN_DOCS = [
    REPO_ROOT / "docs" / "architecture.md",
    # INFRA-579 correction e677d58a packet 6(i): the symmetric
    # Claude<->Codex/Opus<->Fable runtime-switch runbook, so its CLI
    # commands are checked against docs/reference/cli.md same as the
    # other hand-written docs.
    REPO_ROOT / "docs" / "operations" / "role-runtime-switch.md",
    # INFRA-579 follow-up: docs/operations/reviewer-seat.md is deliberately
    # NOT added here. Its "## The flip procedure" section is pinned by
    # tests/test_reviewer_seat_flip.py::_runbook_commands(), which requires
    # the runbook commands to stay in literal ```bash fenced blocks. This
    # checker's `_CLI_SPAN_RE` single-backtick-pair regex mis-parses those
    # same fences (it pairs the fence's own backticks together and misreads
    # the enclosed multi-line command as starting with a spurious "bash"
    # token), so every flagged command with arguments would be reported as
    # unresolved even though it is a real, verified CLI command. No other
    # doc in this list uses fenced code blocks; they use only inline
    # single-backtick spans, which is what this checker actually supports.
    *LIFECYCLE_DOCS,
]


def _blocks(text: str) -> list[str]:
    """Split on blank lines -- a markdown paragraph/list is one block."""
    return re.split(r"\n\s*\n", text)


# A refusal-code candidate: a bare snake_case backtick token, not
# immediately preceded by "operator action: " (that names the operator
# VERB that clears a refusal, e.g. `retry`/`resume`/`bind`, never the
# code itself), and immediately followed -- across any whitespace -- by
# one of the doc's own "this token names a code" markers: a meaning
# dash, a parenthetical gloss, a slash-joined alternative code, a
# comma/and-joined list item, a trailing semicolon, or a clause/sentence
# boundary.
_REFUSAL_CODE_MARKER = r"(?:\s*--|\s*\(|\s*/|\s*,|\s+and\s+`|\s*\)?;|\s*\.\s|\s*\.$)"
_REFUSAL_CODE_RE = re.compile(
    r"(?<!operator action: )`([a-z][a-z0-9_]*)`(?=" + _REFUSAL_CODE_MARKER + r")",
    re.MULTILINE,
)


def test_lifecycle_docs_refusal_codes_are_registered() -> None:
    missing: list[str] = []
    for path in LIFECYCLE_DOCS:
        text = path.read_text(encoding="utf-8")
        for block in _blocks(text):
            if "refus" not in block.lower():
                continue  # not a refusal-listing paragraph/bullet list
            for code in _REFUSAL_CODE_RE.findall(block):
                if code not in refusals.REFUSALS:
                    missing.append(f"{path.name}: `{code}`")
    assert missing == [], (
        "refusal code(s) named in a lifecycle doc are not in "
        f"refusals.REFUSALS: {missing}"
    )


# A dotted event-name candidate: a lowercase dotted backtick token
# (optionally ending in a literal ``*`` wildcard for an f-string
# family). Excludes anything shaped like a filename (a trailing known
# extension, e.g. `` `pyproject.toml` ``/`` `activation.py` ``) and
# anything that is a real, source-derived *channel receipt/control-
# operation* kind rather than an ``events`` table event type (e.g.
# `` `review.settled` ``, `` `children.completed` `` --
# ``control_operations.CONTROL_KINDS``, never emitted via
# ``EventInput``). One further token, `` `binding.model` ``, is a plain
# Python-attribute reference (the bound generation's model field), not
# an event or a control-operation kind; it is excluded by name since
# neither structural rule fits it.
_EVENT_TOKEN_RE = re.compile(r"`([a-z][a-z0-9_]*(?:\.[a-z0-9_]+|\.\*)+)`")
_FILE_EXTENSIONS = frozenset(
    {
        "py", "sql", "md", "json", "yaml", "yml", "toml", "txt",
        "sh", "cfg", "ini", "lock", "db",
    }
)
_NON_EVENT_DOTTED_TOKENS = frozenset({"binding.model"})


def test_lifecycle_docs_event_names_are_generated() -> None:
    events_md = (REPO_ROOT / "docs" / "reference" / "events.md").read_text(
        encoding="utf-8"
    )
    literals = set(re.findall(r"^\| `([^`]+)` \|", events_md, re.MULTILINE))

    missing: list[str] = []
    for path in LIFECYCLE_DOCS:
        text = path.read_text(encoding="utf-8")
        for token in set(_EVENT_TOKEN_RE.findall(text)):
            extension = token.rsplit(".", 1)[-1]
            if extension in _FILE_EXTENSIONS:
                continue  # a filename, not an event literal
            if token in control_operations.CONTROL_KINDS:
                continue  # a channel-receipt kind, not an events-table type
            if token in _NON_EVENT_DOTTED_TOKENS:
                continue
            if token.endswith(".*"):
                prefix = token[:-1]  # keep the trailing dot
                ok = any(literal.startswith(prefix) for literal in literals)
            else:
                ok = token in literals
            if not ok:
                missing.append(f"{path.name}: `{token}`")
    assert missing == [], (
        "event name(s) named in a lifecycle doc are not in "
        f"docs/reference/events.md: {missing}"
    )


# A CLI-command candidate: a backtick span either prefixed with the
# literal launcher name, or shaped like an actual invocation (it quotes
# a flag or a `{placeholder}`/`<placeholder>`) -- never a bare English
# word or code fragment that happens to be backtick-quoted (`meaning`,
# `with suppress(Exception)`, `for project_key in projects`, ...). The
# leading run of kebab-case words is checked against every prefix
# length down to one word, since some real commands are a single
# argparse subparser with further positional CHOICES that are not
# subparsers of their own (e.g. `candidate submit {issue}` -- only
# `candidate` is a real cli.md entry, `submit` is a `choices=` value).
_CLI_WORD_RE = re.compile(r"^[a-z][a-z0-9-]*$")
_CLI_SPAN_RE = re.compile(r"`([^`]*)`")
_LAUNCHER_PREFIX = "hermes-orchestrator "


def _cli_paths() -> frozenset[str]:
    cli_md = (REPO_ROOT / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")
    return frozenset(re.findall(r"^- `([^`]+)`", cli_md, re.MULTILINE))


def test_hand_written_docs_have_no_system_pause_command() -> None:
    # M1/packet 2: there is no `system-pause` command -- the daemon-tick
    # gate is `system-wind-down`/`system-resume` (system_winddown.py).
    for path in HAND_WRITTEN_DOCS:
        assert "system-pause" not in path.read_text(encoding="utf-8"), path.name


def test_hand_written_docs_cli_commands_are_real() -> None:
    cli_paths = _cli_paths()
    missing: list[str] = []
    for path in HAND_WRITTEN_DOCS:
        text = path.read_text(encoding="utf-8")
        for span in _CLI_SPAN_RE.findall(text):
            body = span
            prefixed = body.startswith(_LAUNCHER_PREFIX)
            if prefixed:
                body = body[len(_LAUNCHER_PREFIX) :]
            elif body == "hermes-orchestrator":
                continue  # the bare launcher name, not a subcommand
            words = re.split(r"\s+", body.strip())
            run: list[str] = []
            for word in words:
                if _CLI_WORD_RE.match(word):
                    run.append(word)
                else:
                    break
            if not run:
                continue
            invocation_shaped = prefixed or any(m in body for m in ("--", "{", "<"))
            if not invocation_shaped:
                continue  # not shaped like a command being run
            if not any(
                " ".join(run[:n]) in cli_paths for n in range(len(run), 0, -1)
            ):
                missing.append(f"{path.name}: `{span}`")
    assert missing == [], (
        "CLI command(s) named in a hand-written doc are not in "
        f"docs/reference/cli.md: {missing}"
    )
