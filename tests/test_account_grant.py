"""INFRA-587 S587-A: named account credentials, ``grant``, and the launch
that hands a granted seat its token.

Every secret store is a fake, every exec is captured, and every launch
goes through a schema-shaped fake cmux port. No Keychain, no ``claude``,
no real seat directory -- everything lives under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import account_credentials
from hermes_orchestrator.account_bindings import latest_bindings
from hermes_orchestrator.account_credentials import (
    ACCOUNT_CREDENTIAL_SERVICE,
    CREDENTIAL_UNAVAILABLE_EXIT,
    NO_LAUNCH_ID,
    OAUTH_TOKEN_ENV,
    current_grant,
    grant_event,
    seat_credential_exec,
    seat_credential_prefix_for,
)
from hermes_orchestrator.account_grant import launch_status
from hermes_orchestrator.cmux import (
    apply_seat_credential,
    managed_claude_argv,
    managed_credential_prefix_length,
    parse_seat_credential_prefix,
    seat_credential_prefix,
)
from hermes_orchestrator.cmux_surfaces import (
    CmuxLeadSeater,
    CmuxSurfaceBindings,
    classic_resume_command,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.keychain import Keychain, KeychainItemMissing
from hermes_orchestrator.work_claims import WorkerBindings
from tests.test_cli import base_arguments, invoke
from tests.test_cmux_surfaces import LEAD, SESSION, FakePort, FakeProfileDirs

TOKEN_A = "sk-ant-oat01-" + "A1b2C3d4E5f6G7h8I9j0" * 4 + "-FAKEa"
TOKEN_A2 = "sk-ant-oat01-" + "Z9y8X7w6V5u4T3s2R1q0" * 4 + "-FAKEb"
TOKEN_B = "sk-ant-oat01-" + "Bb" * 40 + "-FAKEc"
NOW = datetime(2026, 9, 27, 18, 0, tzinfo=UTC).isoformat()
GRANT_ID = "01234567-89ab-7cde-8f01-23456789abcd"
#: The interpreter, ``-I`` and ``-m hermes_orchestrator`` the wrapper
#: starts with; what follows is the CLI's own argv.
_MODULE_RUN = 4


def record_grant(database: Any, **fields: Any) -> Any:
    """Append one grant in its own transaction (:func:`grant_event`'s
    fields) -- a test seeding helper; ``run_grant`` is the production
    writer and appends inside its own read transaction."""

    with database.transaction() as connection:
        return EventStore(database).append(connection, grant_event(**fields))


def _run_pane(command: str) -> Any:
    """Run a composed pane command's wrapper through the real CLI parser:
    the interpreter and ``-m hermes_orchestrator`` are this process."""

    tokens = shlex.split(command)
    start = tokens.index(sys.executable)
    assert tokens[start : start + _MODULE_RUN] == [
        sys.executable,
        "-I",
        "-m",
        "hermes_orchestrator",
    ]
    return invoke(tokens[start + _MODULE_RUN :])


class FakeCredentials:
    """:class:`account_credentials.AccountCredentialStore` over a dict."""

    def __init__(self) -> None:
        self.items: dict[str, str] = {}
        self.reads: list[str] = []

    def exists(self, alias: str) -> bool:
        return alias in self.items

    def read(self, alias: str) -> str:
        self.reads.append(alias)
        try:
            return self.items[alias]
        except KeyError as error:
            raise KeychainItemMissing("missing") from error

    def replace(self, alias: str, token: str) -> None:
        self.items[alias] = token


class World:
    def __init__(self, configured_repo: tuple[Path, Path]) -> None:
        self.repo_root, self.state_dir = configured_repo
        self.arguments = base_arguments(configured_repo)
        config = self.repo_root / "config"
        profiles, accounts = ["profiles:"], ["accounts:"]
        for alias in ("max-a", "max-b"):
            seat = self.repo_root / f".claude-{alias}"
            seat.mkdir()
            profiles.append(f"  - {{alias: {alias}, config_dir: {seat}}}")
        for alias in ("a", "b"):
            canonical = self.repo_root / "canonical" / alias
            canonical.mkdir(parents=True)
            accounts.append(f"  - {{alias: {alias}, config_dir: {canonical}}}")
        (config / "profiles.yaml").write_text("\n".join(profiles) + "\n", "utf-8")
        (config / "accounts.yaml").write_text("\n".join(accounts) + "\n", "utf-8")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.database = Database.open(self.state_dir / "state.db")
        self.store = FakeCredentials()
        with self.database.transaction() as connection:
            for cell_id, state, lane in (
                ("cell-demo", "active", "development"),
                ("cell-old", "retired", "development"),
                ("cell-harness", "paused", "harness"),
            ):
                connection.execute(
                    "INSERT INTO project_cells(cell_id, project_key, state, "
                    "lane_role, created_at, updated_at) VALUES (?, 'demo', ?, ?, ?, ?)",
                    (cell_id, state, lane, NOW, NOW),
                )

    def enroll(self, token: str, account: str = "a") -> Any:
        stdin = sys.stdin
        sys.stdin = io.StringIO(token)
        try:
            return invoke(
                [
                    *self.arguments,
                    "credential",
                    "enroll",
                    "--account",
                    account,
                    "--json",
                ]
            )
        finally:
            sys.stdin = stdin

    def grant(self, *target: str, account: str = "a") -> tuple[int, dict[str, Any]]:
        result = invoke(
            [
                *self.arguments,
                "grant",
                "--project",
                "demo",
                *target,
                "--account",
                account,
                "--json",
            ]
        )
        return result.exit_code, json.loads(result.stdout)


@pytest.fixture
def world(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> Iterator[World]:
    value = World(configured_repo)
    monkeypatch.setattr(
        account_credentials, "KeychainAccountCredentials", lambda: value.store
    )
    try:
        yield value
    finally:
        value.database.close()


def _snapshot(database: Database) -> str:
    """Every row of every table, for a byte-level zero-write check."""

    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()
    ]
    dump: list[str] = []
    for table in tables:
        for row in database.execute(f'SELECT * FROM "{table}"').fetchall():
            dump.append(f"{table}:{tuple(row)!r}")
    return "\n".join(dump)


def _events(database: Database, event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (event_type,),
        ).fetchall()
    ]


def _assert_no_secret(*texts: str) -> None:
    for text in texts:
        for token in (TOKEN_A, TOKEN_A2, TOKEN_B):
            assert token not in text
            # Nor any recognisable fragment of one.
            assert token[13:40] not in text


# -- enrolment ------------------------------------------------------------------


def test_enroll_then_list_never_shows_the_secret(world: World) -> None:
    enrolled = world.enroll(TOKEN_A + "\n")

    assert enrolled.exit_code == 0, enrolled.output
    receipt = json.loads(enrolled.stdout)
    assert receipt["ok"] is True and receipt["replaced"] is False
    assert world.store.items == {"a": TOKEN_A}
    [event] = _events(world.database, "account_credential.enrolled")
    assert event == {
        "alias": "a",
        "credential_version": hashlib.sha256(TOKEN_A.encode()).hexdigest()[:16],
        "replaced": False,
    }
    # The version marker is journal-only: never in the operator output.
    assert event["credential_version"] not in enrolled.output

    as_json = invoke([*world.arguments, "credential", "list", "--json"])
    as_text = invoke([*world.arguments, "credential", "list"])

    assert as_json.exit_code == 0 and as_text.exit_code == 0
    rows = {
        row["account_alias"]: row for row in json.loads(as_json.stdout)["credentials"]
    }
    assert rows["a"]["enrolled"] is True
    assert rows["a"]["enrolled_at"] == receipt["enrolled_at"]
    assert rows["b"] == {"account_alias": "b", "enrolled": False, "enrolled_at": None}
    assert "a: enrolled yes (enrolled_at " in as_text.stdout
    assert "b: enrolled no" in as_text.stdout
    _assert_no_secret(
        enrolled.output, as_json.output, as_text.output, _snapshot(world.database)
    )


def test_re_enrolling_replaces_the_stored_value(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    again = world.enroll(TOKEN_A2)

    assert again.exit_code == 0
    assert json.loads(again.stdout)["replaced"] is True
    assert world.store.items == {"a": TOKEN_A2}
    assert [
        e["replaced"] for e in _events(world.database, "account_credential.enrolled")
    ] == [
        False,
        True,
    ]
    _assert_no_secret(again.output, _snapshot(world.database))


@pytest.mark.parametrize(
    ("account", "token", "reason"),
    [
        ("nope", TOKEN_A, "destination_unknown_alias"),
        ("max-a", TOKEN_A, "destination_unknown_alias"),  # a seat, not an account
        ("a", "not-a-token", "malformed_token"),  # zero tokens
        ("a", "", "malformed_token"),
        ("a", "sk-ant-oat01-" + "x" * 9000, "malformed_token"),  # over-long
        ("a", TOKEN_A + " " + TOKEN_B, "malformed_token"),  # two tokens
        ("a", f"export X={TOKEN_A}\nagain: {TOKEN_A}\n", "malformed_token"),
        # Hard-wrapped: the part before the break alone is token-shaped.
        ("a", f"{TOKEN_A[:60]}\n{TOKEN_A[60:]}\n", "malformed_token"),
    ],
)
def test_enroll_refusals_write_nothing(
    world: World, account: str, token: str, reason: str
) -> None:
    before = _snapshot(world.database)

    result = world.enroll(token, account=account)

    assert result.exit_code == 1
    assert json.loads(result.stdout)["reason"] == reason
    assert _snapshot(world.database) == before
    assert world.store.items == {}
    _assert_no_secret(result.output)


@pytest.mark.parametrize(
    "argv",
    [
        ["--account", "a", TOKEN_A],
        ["--account", "a", f"--token={TOKEN_A}"],
        ["--account", "a", f"-x{TOKEN_A}"],
        ["--account", "a", f"--json={TOKEN_A}"],
        ["--account", "a", "--json", f"--json={TOKEN_A}"],
        ["--account", "a", f"--account={TOKEN_A}"],
        [f"--account={TOKEN_A}", "--json"],
        ["--account", TOKEN_A, "--json"],
        [TOKEN_A],
    ],
)
def test_enroll_never_takes_or_echoes_a_token_from_argv(
    world: World, argv: list[str]
) -> None:
    """Correction 760829dc packet 11(1) and the security critique: a token
    on argv -- positional, ``--token=``, ``-x<TOK>``, as an option's value,
    or as the ``--account`` alias -- is refused without echo. argparse's
    own usage error ("unrecognized arguments: ...") would have printed
    it; nothing is written."""

    before = _snapshot(world.database)
    stdin = sys.stdin
    sys.stdin = io.StringIO(TOKEN_B)
    try:
        result = invoke([*world.arguments, "credential", "enroll", *argv])
    finally:
        sys.stdin = stdin

    assert result.exit_code != 0
    assert world.store.items == {} and _snapshot(world.database) == before
    _assert_no_secret(result.stdout, result.stderr)


@pytest.mark.parametrize(
    "argv",
    [
        [TOKEN_A],
        [TOKEN_A, "--json"],
        ["--json", TOKEN_A],
        # Security critique B2: an unknown option spelling carrying the
        # token, left over by the ``credential`` parser itself, would have
        # been echoed by the top-level "unrecognized arguments" error.
        ["--token=" + TOKEN_A, "enroll", "--account", "a"],
        ["-x" + TOKEN_A, "list"],
    ],
)
def test_the_credential_parser_itself_never_echoes_a_token(
    world: World, argv: list[str]
) -> None:
    """Correction 57590d49 packet 2: ``credential <TOK>`` with no
    subcommand fails in the ``credential`` parser, whose argparse error
    ("invalid choice: '<TOK>'") would have echoed it; so does a token in
    an unknown option the ``credential`` parser leaves over."""

    before = _snapshot(world.database)

    result = invoke([*world.arguments, "credential", *argv])

    assert result.exit_code == 2
    # Refused by the ``credential`` parser ("... not echoed") or, once it
    # parsed, by the handler ("... neither stored nor echoed").
    assert "echoed" in result.stderr
    assert world.store.items == {} and _snapshot(world.database) == before
    _assert_no_secret(result.stdout, result.stderr)


#: ``claude setup-token`` 2.1.283's piped output, rebuilt from the
#: Reviewer's evidence (correction 760829dc packet 5): an Ink banner with
#: terminal control codes around the token, several lines, and the
#: ``export CLAUDE_CODE_OAUTH_TOKEN=<token>`` hint naming a placeholder.
#: The token is a fake.
_SETUP_TOKEN_BANNER = (
    "\x1b[?25l\x1b[32m\u2713\x1b[39m Long-lived authentication token created "
    "successfully!\x1b[K\n"
    "\n"
    "\x1b[1mYour OAuth token (valid for 1 year):\x1b[22m\n"
    "\n"
    f"\x1b[33m{TOKEN_A}\x1b[39m\n"
    "\n"
    "\x1b[2mStore this token securely. You won't be able to see it again."
    "\x1b[22m\n"
    "\n"
    "Use this token by setting: export CLAUDE_CODE_OAUTH_TOKEN=<token>\n"
    "\x1b]0;\x07\x1b[?25h"
)


def test_enroll_takes_the_one_token_from_the_setup_token_banner(
    world: World,
) -> None:
    """The documented pipe (``claude setup-token | credential enroll``)
    enrols the one token in the multi-line, ANSI-coloured banner."""

    result = world.enroll(_SETUP_TOKEN_BANNER)

    assert result.exit_code == 0, result.output
    assert world.store.items == {"a": TOKEN_A}
    _assert_no_secret(result.output, _snapshot(world.database))


class _TtyStdin(io.StringIO):
    """A terminal-shaped stdin: ``isatty`` is true, and a read counts as
    no-echo only while the (monkeypatched) termios settings have ECHO
    off."""

    def __init__(self, text: str, echo: list[bool]) -> None:
        super().__init__(text)
        self._echo = echo
        self.reads_with_echo: list[bool] = []

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 0

    def read(self, size: int | None = -1) -> str:
        self.reads_with_echo.append(self._echo[-1])
        return super().read(size)


def _enroll_at_a_tty(
    world: World, monkeypatch: pytest.MonkeyPatch, pasted: str
) -> tuple[Any, _TtyStdin]:
    """``credential enroll`` through ``cli.main`` with ``pasted`` typed at
    a terminal prompt; termios is faked, recording each echo change."""

    import termios

    echo = [True]
    lflag = termios.ECHO | termios.ICANON

    def tcgetattr(fd: int) -> list[Any]:
        assert fd == 0
        return [0, 0, 0, lflag if echo[-1] else lflag & ~termios.ECHO, 0, 0, []]

    def tcsetattr(fd: int, when: int, attributes: list[Any]) -> None:
        assert fd == 0 and when == termios.TCSAFLUSH
        echo.append(bool(attributes[3] & termios.ECHO))

    monkeypatch.setattr(termios, "tcgetattr", tcgetattr)
    monkeypatch.setattr(termios, "tcsetattr", tcsetattr)
    tty = _TtyStdin(pasted, echo)
    monkeypatch.setattr(sys, "stdin", tty)
    result = invoke(
        [*world.arguments, "credential", "enroll", "--account", "a", "--json"]
    )
    # Echo off for the read, restored after it.
    assert tty.reads_with_echo == [False] and echo == [True, False, True]
    # Every pasted line was consumed: none is left for the shell.
    assert tty.read() == ""
    return result, tty


def test_the_prompt_reads_the_whole_pasted_banner(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 57590d49 packet 2: at a terminal the no-echo prompt
    reads to EOF, not one line (``getpass``), so the whole pasted banner
    reaches the same extraction as the pipe and enrols its one token."""

    result, _ = _enroll_at_a_tty(world, monkeypatch, _SETUP_TOKEN_BANNER)

    assert result.exit_code == 0, result.output
    assert world.store.items == {"a": TOKEN_A}
    assert "Ctrl-D" in result.stderr
    _assert_no_secret(result.output, _snapshot(world.database))


def test_a_token_wrapped_at_the_prompt_is_refused_never_stored_cut_short(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token hard-wrapped at the terminal width: its first part alone
    passes the shape check, so a one-line read would store it truncated.
    Read whole, it is refused ``malformed_token`` and nothing is
    written."""

    before = _snapshot(world.database)
    wrapped = f"{TOKEN_A[:48]}\n{TOKEN_A[48:]}\n"

    result, _ = _enroll_at_a_tty(world, monkeypatch, wrapped)

    assert result.exit_code == 1
    assert json.loads(result.stdout)["reason"] == "malformed_token"
    assert world.store.items == {} and _snapshot(world.database) == before
    _assert_no_secret(result.output)


def test_a_real_terminal_prompt_reads_to_eof_with_echo_off(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same prompt on a real pseudo-terminal: the paste is written only
    once the prompt has turned echo off, is read through Ctrl-D, and the
    terminal echoes none of it."""

    import pty
    import select
    import termios

    master, slave = pty.openpty()
    tty = os.fdopen(slave, "r", encoding="utf-8", closefd=True)
    monkeypatch.setattr(sys, "stdin", tty)
    outcome: dict[str, Any] = {}

    def run() -> None:
        outcome["result"] = invoke(
            [*world.arguments, "credential", "enroll", "--account", "a", "--json"]
        )

    thread = threading.Thread(target=run)
    try:
        thread.start()
        for _ in range(500):
            if not termios.tcgetattr(slave)[3] & termios.ECHO:
                break
            thread.join(0.01)
        else:
            pytest.fail("the prompt never turned echo off")
        # The banner, Enter, then Ctrl-D at the start of a line: EOF.
        os.write(master, _SETUP_TOKEN_BANNER.encode("utf-8") + b"\n\x04")
        thread.join(15)
        assert not thread.is_alive(), "the prompt did not stop at Ctrl-D"
        echoed = b""
        while select.select([master], [], [], 0)[0]:
            chunk = os.read(master, 4096)
            if not chunk:
                break
            echoed += chunk
    finally:
        # Closing the master first ends a read still blocked on the slave.
        os.close(master)
        thread.join(15)
        tty.close()

    result = outcome["result"]
    assert result.exit_code == 0, result.output
    assert world.store.items == {"a": TOKEN_A}
    _assert_no_secret(echoed.decode("utf-8", "replace"), result.output)


def test_keychain_replace_and_exists_keep_the_secret_out_of_argv() -> None:
    calls: list[tuple[list[str], str | None]] = []

    class Done:
        def __init__(self, returncode: int) -> None:
            self.returncode, self.stdout, self.stderr = returncode, "", ""

    def runner(argv: list[str], **kwargs: Any) -> Done:
        calls.append((argv, kwargs.get("input")))
        return Done(44 if "find-generic-password" in argv else 0)

    keychain = Keychain(runner=runner)  # type: ignore[arg-type]
    assert keychain.exists(ACCOUNT_CREDENTIAL_SERVICE, "a") is False
    keychain.replace(ACCOUNT_CREDENTIAL_SERVICE, "a", TOKEN_A)

    [(probe, _), (add, stdin)] = calls
    assert "-w" not in probe
    assert add == ["security", "-i"]
    assert stdin is not None and TOKEN_A in stdin and "-U" in stdin
    assert all(TOKEN_A not in " ".join(argv) for argv, _ in calls)


# -- grant ------------------------------------------------------------------------


def test_grant_records_one_row_for_the_next_launch(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    # Enrolment reads the stored value back (its replay check); only
    # the grant's own reads count below.
    world.store.reads.clear()

    exit_code, receipt = world.grant("--cell", "cell-demo")

    assert exit_code == 0, receipt
    assert receipt["ok"] is True and receipt["replay"] is False
    assert receipt["effective_at"] == "next_launch"
    assert receipt["relaunch"] == "hermes-orchestrator rotate-lead --cell cell-demo"
    assert receipt["cell_id"] == "cell-demo" and receipt["role"] == "builder"
    # A cell grant is keyed by this cell's own id: it does not follow a
    # replacement cell.
    assert "does NOT survive cell replacement" in receipt["next_launch_via"]
    [event] = _events(world.database, "account_grant.recorded")
    assert event == {
        "project_key": "demo",
        "cell_id": "cell-demo",
        "role": "builder",
        "account_alias": "a",
        "target": "cell",
        "previous_account_alias": None,
    }
    # Nothing read the credential: a grant only records.
    assert world.store.reads == []
    _assert_no_secret(json.dumps(receipt), _snapshot(world.database))


def test_grant_by_role_resolves_the_live_lane_cell(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    WorkerBindings(world.database, events=EventStore(world.database)).bind(
        cell_id="reviewer-seat:demo", session_id=SESSION, profile_alias="max-b"
    )

    builder = world.grant("--role", "builder")
    harness = world.grant("--role", "harness")
    reviewer = world.grant("--role", "reviewer")

    assert builder[1]["cell_id"] == "cell-demo"
    assert harness[1]["cell_id"] == "cell-harness"
    assert reviewer[1]["cell_id"] == "reviewer-seat:demo"
    # No command replaces a live Reviewer; the receipt says what does.
    assert reviewer[1]["relaunch"] is None
    assert "No command replaces a live Reviewer" in reviewer[1]["next_launch_via"]
    assert "start-lane --project demo --lane review" in (reviewer[1]["next_launch_via"])
    # A role grant follows the role onto whatever cell holds it next --
    # a replacement included.
    assert (
        "follows the role onto whatever cell holds it next"
        in (builder[1]["next_launch_via"])
    )
    assert (
        "follows the role onto whatever cell holds it next"
        in (harness[1]["next_launch_via"])
    )
    events = _events(world.database, "account_grant.recorded")
    # Keyed on (project, role), never on the cell of the moment.
    assert [event["target"] for event in events] == ["role", "role", "role"]
    assert [event["cell_id"] for event in events] == [None, None, None]
    assert [event["role"] for event in events] == ["builder", "harness", "reviewer"]


@pytest.mark.parametrize(
    ("target", "account", "reason"),
    [
        (("--cell", "cell-missing"), "a", "cell_not_found"),
        (("--cell", "cell-old"), "a", "cell_not_found"),  # retired
        (("--cell", "reviewer-seat:demo"), "a", "cell_not_found"),  # never seated
        (("--role", "reviewer"), "a", "cell_not_found"),
        (("--cell", "cell-demo"), "zzz", "destination_unknown_alias"),
        (("--cell", "cell-demo"), "max-a", "destination_unknown_alias"),
        (("--cell", "cell-demo"), "b", "credential_not_enrolled"),
    ],
)
def test_grant_refusals_write_zero_rows(
    world: World, target: tuple[str, str], account: str, reason: str
) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    before = _snapshot(world.database)

    exit_code, receipt = world.grant(*target, account=account)

    assert exit_code == 1
    assert receipt["ok"] is False and receipt["reason"] == reason
    assert receipt["origin"] == "grant" and receipt["effective_at"] is None
    assert _snapshot(world.database) == before


def test_replaying_a_grant_is_a_no_op_and_a_new_account_supersedes(
    world: World,
) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.enroll(TOKEN_B, account="b").exit_code == 0

    # Each scope replays against its OWN previous grant.
    assert world.grant("--cell", "cell-demo")[0] == 0
    before = _snapshot(world.database)
    exit_code, replay = world.grant("--cell", "cell-demo")
    assert exit_code == 0 and replay["replay"] is True
    assert replay["effective_at"] == "next_launch"
    assert _snapshot(world.database) == before

    assert world.grant("--role", "builder")[1]["replay"] is False
    before = _snapshot(world.database)
    assert world.grant("--role", "builder")[1]["replay"] is True
    assert _snapshot(world.database) == before

    # A role grant for another account never overrides the cell's own.
    exit_code, shadowed = world.grant("--role", "builder", account="b")
    assert exit_code == 0 and shadowed["replay"] is False
    assert shadowed["previous_account_alias"] == "a"
    assert shadowed["shadowed_by_cell_grant"] == "a"
    grant = account_credentials.current_grant(world.database, "cell-demo")
    assert grant is not None and grant.account_alias == "a"
    assert grant.scope == "cell"

    exit_code, moved = world.grant("--cell", "cell-demo", account="b")

    assert exit_code == 0 and moved["replay"] is False
    assert moved["previous_account_alias"] == "a"
    grant = account_credentials.current_grant(world.database, "cell-demo")
    assert grant is not None and grant.account_alias == "b"


def _replace_lane_cell(world: World, new_cell: str) -> None:
    """The lead's cell is replaced: the old one retires, a new active
    development cell takes the lane."""

    with world.database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'retired' WHERE cell_id = 'cell-demo'"
        )
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "lane_role, created_at, updated_at) "
            "VALUES (?, 'demo', 'active', 'development', ?, ?)",
            (new_cell, NOW, NOW),
        )


@pytest.mark.asyncio
async def test_a_role_grant_survives_cell_replacement(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--role", "builder")[0] == 0
    _replace_lane_cell(world, "cell-next")
    port = FakePort(next_refs=[LEAD])

    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-next",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )

    command = str(port.created[0]["command"])
    wrapper = _wrapper(world, "cell-next")
    assert command.startswith(f"{shlex.join(wrapper)} claude --session-id {SESSION}")
    captured = CapturedExec()
    monkeypatch.setattr(os, "execvpe", captured)
    result = _run_pane(command)

    assert result.exit_code == 0, result.output
    [(_, _, env)] = captured.calls
    assert env[OAUTH_TOKEN_ENV] == TOKEN_A
    _assert_no_secret(command, result.output, _snapshot(world.database))


def test_a_cell_grant_overrides_the_role_grant_for_that_cell_only(
    world: World,
) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.enroll(TOKEN_B, account="b").exit_code == 0
    assert world.grant("--role", "builder")[0] == 0
    assert world.grant("--cell", "cell-demo", account="b")[0] == 0

    own = account_credentials.current_grant(world.database, "cell-demo")
    assert own is not None and (own.account_alias, own.scope) == ("b", "cell")
    _replace_lane_cell(world, "cell-next")
    # The replacement cell has no cell grant: the role grant applies.
    role = account_credentials.current_grant(world.database, "cell-next")
    assert role is not None and (role.account_alias, role.scope) == ("a", "role")
    # A harness cell is another role: no grant at all.
    assert account_credentials.current_grant(world.database, "cell-harness") is None


def test_an_identical_concurrent_grant_writes_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The previous-grant read and the append share one BEGIN IMMEDIATE,
    so a second, identical, concurrent grant waits for the first to
    commit and then replays (correction 760829dc packet 6).

    Event-gated, never sleep-timed, with two holds on this call:

    - At its previous-grant read (``cell_scoped_grant``, the first
      statement inside its transaction) it starts the competitor, waits
      until the competitor has reached its own transaction
      (``reached_txn``, set by the competitor's ``store.exists``, the
      last step before ``database.transaction()``), then gives the
      competitor a full second to perform its own read
      (``competitor_read``). Catches the read moved to autocommit ahead
      of the write transaction.
    - At the commit boundary (correction 57590d49 packet 3): each of
      this call's transactions that contained the read, once committed,
      waits until the competitor has read before this call goes on.
      Catches the read and the append in two transactions (a
      ``with database.transaction() as connection:`` added before the
      replay decision): the competitor then reads "no grant" between
      them and both calls append. With the one shared transaction the
      append has already committed at that boundary, so the competitor
      reads the grant and replays."""

    from types import SimpleNamespace

    from hermes_orchestrator import account_grant
    from hermes_orchestrator.account_grant import run_grant

    assert world.enroll(TOKEN_A).exit_code == 0
    accounts = SimpleNamespace(accounts=[SimpleNamespace(alias="a")])
    real_cell_scoped_grant = account_grant.cell_scoped_grant
    reached_txn, competitor_read = threading.Event(), threading.Event()
    competitor: dict[str, Any] = {}
    read_before_commit: list[bool] = []
    main_thread = threading.get_ident()

    def gated_cell_scoped_grant(connection: Any, cell_id: str) -> Any:
        if threading.get_ident() != main_thread:
            competitor_read.set()
            return real_cell_scoped_grant(connection, cell_id)
        thread.start()
        assert reached_txn.wait(5), "the competitor never reached its transaction"
        read_before_commit.append(competitor_read.wait(1))
        read_seen.set()
        return real_cell_scoped_grant(connection, cell_id)

    def exists(alias: str) -> bool:
        reached_txn.set()
        return world.store.exists(alias)

    def other() -> None:
        database = Database.open(world.state_dir / "state.db", busy_timeout_ms=10000)
        try:
            competitor["receipt"] = run_grant(
                database,
                SimpleNamespace(exists=exists),
                accounts,
                project_key="demo",
                account_alias="a",
                cell_id="cell-demo",
            )
        except BaseException as error:  # surfaced by the assertion below
            competitor["error"] = error
        finally:
            database.close()

    real_transaction = world.database.transaction
    read_seen = threading.Event()

    @contextmanager
    def held_at_commit() -> Iterator[Any]:
        with real_transaction() as connection:
            yield connection
        if read_seen.is_set():
            assert competitor_read.wait(10), "the competitor never read"

    thread = threading.Thread(target=other)
    monkeypatch.setattr(account_grant, "cell_scoped_grant", gated_cell_scoped_grant)
    monkeypatch.setattr(world.database, "transaction", held_at_commit)

    receipt = run_grant(
        world.database,
        world.store,
        accounts,
        project_key="demo",
        account_alias="a",
        cell_id="cell-demo",
    )
    thread.join(15)

    assert not thread.is_alive() and "error" not in competitor, competitor
    # The competitor was held off its read until this call committed.
    assert read_before_commit == [False] and competitor_read.is_set()
    assert receipt["ok"] is True and receipt["replay"] is False
    assert competitor["receipt"]["ok"] is True
    assert competitor["receipt"]["replay"] is True
    assert len(_events(world.database, "account_grant.recorded")) == 1


def test_re_enrolling_the_same_token_is_a_replay(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    writes: list[str] = []
    replace = world.store.replace

    def counted(alias: str, token: str) -> None:
        writes.append(alias)
        replace(alias, token)

    world.store.replace = counted  # type: ignore[method-assign]
    before = _snapshot(world.database)

    result = world.enroll(TOKEN_A)

    assert result.exit_code == 0, result.output
    receipt = json.loads(result.stdout)
    assert receipt["ok"] is True and receipt["replay"] is True
    assert receipt["replaced"] is False
    assert writes == [] and _snapshot(world.database) == before
    _assert_no_secret(result.output)
    # A different token is a real re-enrolment.
    assert json.loads(world.enroll(TOKEN_A2).stdout)["replay"] is False
    assert writes == ["a"]


def test_board_and_grant_list_show_the_grant_and_its_launch_status(
    world: World,
) -> None:
    from hermes_orchestrator.explain import load_seats

    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--role", "builder")[0] == 0

    [seat] = [s for s in load_seats(world.database, "demo") if s.cell_id == "cell-demo"]
    assert seat.grant is not None
    assert (seat.grant.account_alias, seat.grant.scope) == ("a", "role")
    assert seat.grant.status == "pending_relaunch"

    listed = invoke([*world.arguments, "grant", "list", "--project", "demo", "--json"])
    assert listed.exit_code == 0, listed.output
    [row] = json.loads(listed.stdout)["grants"]
    assert (row["scope"], row["role"], row["account_alias"]) == ("role", "builder", "a")
    assert row["applies_to"] == [
        {
            "cell_id": "cell-demo",
            "status": "pending_relaunch",
            "clear": "relaunch the seat: "
            "`hermes-orchestrator rotate-lead --cell cell-demo`",
        }
    ]

    # Until a launch carries the grant, the Seats: line never shows the
    # granted account as the one the seat runs as (packet 11(4)).
    pending = invoke([*world.arguments, "board", "--project", "demo"])
    [seats] = [
        line for line in pending.stdout.splitlines() if line.startswith("Seats:")
    ]
    assert "[grant a pending relaunch]" in seats
    assert "/a " not in seats
    assert "clear: relaunch the seat: `hermes-orchestrator rotate-lead --cell " in (
        pending.stdout
    )

    # The seat relaunches behind its wrapper: the grant is effective.
    wrapper = _wrapper(world, "cell-demo", "launch-1")
    later = datetime(2099, 1, 1, tzinfo=UTC).isoformat()
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, command, launched_at) "
            "VALUES ('launch-1', 'cell-demo', ?, 1, ?, ?)",
            (SESSION, shlex.join([*wrapper, "claude", "--resume", SESSION]), later),
        )
    # A launch row alone is no evidence the wrapper ran (INFRA-587 B1):
    # until the seat registers, the grant is unverified, never effective.
    [seat] = [s for s in load_seats(world.database, "demo") if s.cell_id == "cell-demo"]
    assert seat.grant is not None and seat.grant.status == "unverified"
    unverified = invoke([*world.arguments, "board", "--project", "demo"])
    assert "/a " not in _seats_line(unverified.stdout)
    _mark_registered(world, "launch-1")
    [seat] = [s for s in load_seats(world.database, "demo") if s.cell_id == "cell-demo"]
    assert seat.grant is not None and seat.grant.status == "effective"

    text = invoke([*world.arguments, "grant", "list", "--project", "demo"])
    assert text.exit_code == 0 and "effective" in text.stdout
    board = invoke([*world.arguments, "board", "--project", "demo"])
    assert board.exit_code == 0, board.output
    assert "granted a (role grant, effective)" in board.stdout
    _assert_no_secret(listed.output, text.output, board.output)


def test_grant_requires_exactly_one_target(world: World) -> None:
    both = invoke(
        [
            *world.arguments,
            "grant",
            "--project",
            "demo",
            "--cell",
            "cell-demo",
            "--role",
            "builder",
            "--account",
            "a",
        ]
    )
    neither = invoke([*world.arguments, "grant", "--project", "demo", "--account", "a"])

    assert both.exit_code == 2 and neither.exit_code == 2


def _seats_line(stdout: str) -> str:
    [line] = [line for line in stdout.splitlines() if line.startswith("Seats:")]
    return line


def _mark_registered(world: World, launch_id: str, pid: int = 4242) -> None:
    """The column the channel hub fills when the launched seat registers
    (``managed_launches.associate_seat_pid``): the positive evidence
    ``launch_status`` needs before it reports ``effective``."""

    with world.database.transaction() as connection:
        updated = connection.execute(
            "UPDATE managed_launches SET seat_pid = ? WHERE launch_id = ?",
            (pid, launch_id),
        ).rowcount
    assert updated == 1


# -- the launch -------------------------------------------------------------------


def _wrapper(
    world: World, cell_id: str, launch_id: str | None = None
) -> tuple[str, ...]:
    """The wrapper a launch of ``cell_id`` carries under its current grant,
    for the launch row ``launch_id`` (default: the cell's newest row, the
    one the seater just recorded under the id it put in the wrapper)."""

    grant = current_grant(world.database, cell_id)
    assert grant is not None
    if launch_id is None:
        [*_, launch_id] = _launch_ids(world, cell_id)
    return seat_credential_prefix(
        repo_root=world.repo_root,
        state_dir=world.state_dir,
        cell_id=cell_id,
        grant_id=grant.event_id,
        launch_id=launch_id,
    )


def _seater(world: World, port: FakePort) -> CmuxLeadSeater:
    counter = iter(range(1, 100))
    bindings = CmuxSurfaceBindings(
        database=world.database,
        events=EventStore(world.database),
        ids=lambda: f"binding-{next(counter)}",
    )
    return CmuxLeadSeater(
        bindings=bindings,
        port=port,
        project_paths={"demo": Path("/repos/demo")},
        profile_dirs=FakeProfileDirs({"max-a": Path("/profiles/max-a")}),
        seat_credential_prefix=seat_credential_prefix_for(
            world.database, repo_root=world.repo_root, state_dir=world.state_dir
        ),
    )


class CapturedExec:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], dict[str, str]]] = []

    def __call__(self, file: str, argv: Sequence[str], env: Mapping[str, str]) -> None:
        self.calls.append((file, list(argv), dict(env)))


@pytest.mark.asyncio
async def test_a_granted_launch_carries_the_token_in_the_child_env_only(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    port = FakePort(next_refs=[LEAD])

    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )

    [created] = port.created
    command = str(created["command"])
    wrapper = _wrapper(world, "cell-demo")
    grant_id, launch_id = wrapper[12], wrapper[14]
    # The pane command names the CELL; the environment cmux is handed
    # (``--env K=V`` on its argv) carries no token either.
    assert command.startswith(f"{shlex.join(wrapper)} claude --session-id {SESSION}")
    assert OAUTH_TOKEN_ENV not in dict(created["env"] or {})
    stored = _snapshot(world.database)
    assert (
        f"seat-credential-exec --cell cell-demo --grant {grant_id} "
        f"--launch {launch_id} -- claude --resume {SESSION}"
    ) in stored
    _assert_no_secret(command, json.dumps(created["env"]), stored)

    # What the pane runs: the wrapper, through the real CLI parser.
    captured = CapturedExec()
    monkeypatch.setattr(os, "execvpe", captured)
    monkeypatch.setenv(OAUTH_TOKEN_ENV, "inherited-must-not-pass")
    world.store.reads.clear()  # enrolment's own read-back
    tokens = shlex.split(command)
    result = _run_pane(command)

    assert result.exit_code == 0, result.output
    [(file, argv, env)] = captured.calls
    assert file == "claude" and argv[0] == "claude"
    assert argv == tokens[len(wrapper) :]
    assert env[OAUTH_TOKEN_ENV] == TOKEN_A
    assert world.store.reads == ["a"]
    _assert_no_secret(" ".join(argv), result.output)


@pytest.mark.asyncio
async def test_an_ungranted_launch_is_unwrapped_and_drops_an_inherited_token(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = FakePort(next_refs=[LEAD])

    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )

    assert str(port.created[0]["command"]).startswith("claude --session-id ")
    captured = CapturedExec()
    code = seat_credential_exec(
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=GRANT_ID,
        launch_id=NO_LAUNCH_ID,
        command=["--", "claude", "--resume", SESSION],
        store=world.store,
        environ={OAUTH_TOKEN_ENV: "stale", "PATH": "/usr/bin"},
        execvpe=captured,
    )
    assert code == 0
    [(_, argv, env)] = captured.calls
    assert argv == ["claude", "--resume", SESSION]
    assert OAUTH_TOKEN_ENV not in env and env["PATH"] == "/usr/bin"


def test_the_wrapper_fails_closed_without_the_credential(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    world.store.items.clear()
    captured, stderr = CapturedExec(), io.StringIO()

    code = seat_credential_exec(
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=GRANT_ID,
        launch_id=NO_LAUNCH_ID,
        command=["claude", "--resume", SESSION],
        store=world.store,
        environ={},
        execvpe=captured,
        stderr=stderr,
    )

    assert code == CREDENTIAL_UNAVAILABLE_EXIT
    assert captured.calls == []
    assert "has no enrolled credential" in stderr.getvalue()


@pytest.mark.parametrize(
    "command",
    [
        ["bash", "-c", "env"],
        [],
        ["/usr/bin/env", "claude"],
        ["bin/claude"],  # relative: resolved against an unknown cwd
    ],
)
def test_the_wrapper_execs_only_a_claude_launch(
    world: World, command: list[str]
) -> None:
    world.store.items["a"] = TOKEN_A
    captured = CapturedExec()

    code = seat_credential_exec(
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=GRANT_ID,
        launch_id=NO_LAUNCH_ID,
        command=command,
        store=world.store,
        environ={},
        execvpe=captured,
        stderr=io.StringIO(),
    )

    assert code == CREDENTIAL_UNAVAILABLE_EXIT and captured.calls == []
    assert world.store.reads == []


def _route_launcher(state_dir: Path, repo_root: Path) -> list[str]:
    return [
        str(state_dir / "bin" / "hermes-orchestrator"),
        "--repo-root",
        str(repo_root),
        "--state-dir",
        str(state_dir),
        "claude-launch",
        "--route",
        "max-a",
        "--",
    ]


def test_the_wrapper_refuses_another_state_dirs_route_launcher(
    world: World, tmp_path: Path
) -> None:
    world.store.items["a"] = TOKEN_A
    captured = CapturedExec()
    other = tmp_path / "other-state"

    code = seat_credential_exec(
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=GRANT_ID,
        launch_id=NO_LAUNCH_ID,
        command=[*_route_launcher(other, world.repo_root), "--resume", SESSION],
        store=world.store,
        environ={},
        execvpe=captured,
        stderr=io.StringIO(),
    )

    assert code == CREDENTIAL_UNAVAILABLE_EXIT and captured.calls == []


def test_a_routed_granted_launch_admits_and_carries_the_token(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """INFRA-587 critique: route + grant end to end. The route's
    admission probe must run WITHOUT the granted token (it reports
    ``oauth_token``, never ``claude.ai``, when the token is present);
    the launched claude must run WITH it."""

    from hermes_orchestrator import provider_routes

    executable = tmp_path / "fake-bin" / "claude"
    executable.parent.mkdir()
    executable.write_text("", "utf-8")
    (world.repo_root / "config" / "providers.yaml").write_text(
        f"default_max_alias: max-a\nclaude_executable: {executable}\n", "utf-8"
    )
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    wrapper = _wrapper(world, "cell-demo", NO_LAUNCH_ID)
    route = _route_launcher(world.state_dir, world.repo_root)

    # 1. The pane runs the credential wrapper around the route launcher.
    captured = CapturedExec()
    monkeypatch.setattr(os, "execvpe", captured)
    first = invoke([*wrapper[_MODULE_RUN:], *route, "--resume", SESSION])
    assert first.exit_code == 0, first.output
    [(file, argv, env)] = captured.calls
    assert file == route[0] and argv == [*route, "--resume", SESSION]
    assert env[OAUTH_TOKEN_ENV] == TOKEN_A

    # 2. The route launcher runs in that environment.
    probes: list[dict[str, str]] = []

    def fake_run_json(
        self: object, command: list[str], env: dict[str, str]
    ) -> dict[str, object]:
        probes.append(dict(env))
        return {
            "loggedIn": True,
            "authMethod": "oauth_token" if OAUTH_TOKEN_ENV in env else "claude.ai",
            "apiProvider": "firstParty",
            "subscriptionType": "max",
        }

    execs: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(
        provider_routes.SubprocessJsonCommand, "run_json", fake_run_json
    )
    monkeypatch.setattr(
        provider_routes.os,
        "execve",
        lambda path, args, environment: execs.append(
            (path, list(args), dict(environment))
        ),
    )
    monkeypatch.setenv(OAUTH_TOKEN_ENV, env[OAUTH_TOKEN_ENV])
    second = invoke(argv[1:])

    assert second.exit_code == 0, second.output
    assert probes and all(OAUTH_TOKEN_ENV not in probe for probe in probes)
    [(path, launched, child_env)] = execs
    assert path == str(executable)
    assert launched == [str(executable), "--resume", SESSION]
    assert child_env[OAUTH_TOKEN_ENV] == TOKEN_A
    _assert_no_secret(first.output, second.output)


def test_the_wrapper_grammar_is_closed(tmp_path: Path) -> None:
    state = tmp_path / "state"
    wrapper = seat_credential_prefix(
        repo_root=tmp_path,
        state_dir=state,
        cell_id="reviewer-seat:demo",
        grant_id=GRANT_ID,
        launch_id="0123456789abcdef0123456789abcdef",
    )
    assert len(wrapper) == 16 and wrapper[0] == sys.executable
    assert wrapper[1] == "-I"  # isolated: no cwd, PYTHONPATH or user site
    # Never the stable launcher: its ``export PATH`` and ``uv run`` would
    # rewrite the seat's environment (correction 760829dc packet 1).
    assert not any(token.endswith("bin/hermes-orchestrator") for token in wrapper)
    assert managed_credential_prefix_length([*wrapper, "claude"]) == len(wrapper)
    parsed = parse_seat_credential_prefix([*wrapper, "claude"])
    assert parsed is not None
    assert (parsed.cell_id, parsed.grant_id, parsed.launch_id) == (
        "reviewer-seat:demo",
        GRANT_ID,
        "0123456789abcdef0123456789abcdef",
    )
    assert managed_claude_argv([*wrapper, "claude", "--resume", SESSION]) == (
        "claude",
        "--resume",
        SESSION,
    )
    for drift in (
        (0, "/elsewhere/bin/hermes-orchestrator"),  # the old launcher spelling
        (0, "python3"),  # not absolute
        (0, "/usr/bin/bash"),
        (1, "-E"),  # not isolated: the current directory is importable
        (1, "-m"),
        (3, "other_module"),
        (5, "relative/repo"),
        (10, "cell demo"),
        (10, "$(id)"),
        (12, "not-a-grant-id"),
        (13, "--grant"),
        (14, "$(id)"),  # the launch id is an id, never shell text
        (14, "-x"),
        (15, "claude"),
    ):
        tokens = [*wrapper, "claude"]
        tokens[drift[0]] = drift[1]
        assert managed_credential_prefix_length(tokens) is None
    # The pre-``-I`` spelling is no wrapper either.
    unisolated = [wrapper[0], *wrapper[2:], "claude"]
    assert managed_credential_prefix_length(unisolated) is None
    # Nothing after the ``--`` is no launch at all.
    assert managed_credential_prefix_length(wrapper) is None
    with pytest.raises(ValueError):
        seat_credential_prefix(
            repo_root=tmp_path,
            state_dir=state,
            cell_id="a b",
            grant_id=GRANT_ID,
            launch_id=NO_LAUNCH_ID,
        )
    with pytest.raises(ValueError):
        seat_credential_prefix(
            repo_root=tmp_path,
            state_dir=state,
            cell_id="cell-demo",
            grant_id="x",
            launch_id=NO_LAUNCH_ID,
        )
    with pytest.raises(ValueError):
        seat_credential_prefix(
            repo_root=tmp_path,
            state_dir=state,
            cell_id="cell-demo",
            grant_id=GRANT_ID,
            launch_id="a b",
        )


def test_the_wrapper_hands_claude_exactly_the_callers_environment(
    world: World,
) -> None:
    """Correction 760829dc packet 1: the exec'd claude gets the caller's
    environment unchanged -- PATH included, no ``VIRTUAL_ENV`` added --
    plus the granted token, and nothing else."""

    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None
    captured = CapturedExec()
    caller = {"PATH": "/caller/bin:/usr/bin", "FOO": "bar", OAUTH_TOKEN_ENV: "stale"}

    code = seat_credential_exec(
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=grant.event_id,
        launch_id=NO_LAUNCH_ID,
        command=["--", "claude", "--resume", SESSION],
        store=world.store,
        environ=caller,
        execvpe=captured,
    )

    assert code == 0
    [(_, _, env)] = captured.calls
    assert env == {
        "PATH": "/caller/bin:/usr/bin",
        "FOO": "bar",
        OAUTH_TOKEN_ENV: TOKEN_A,
    }


def test_the_real_wrapper_process_keeps_the_callers_environment(
    world: World, tmp_path: Path
) -> None:
    """The composed prefix, run as a real process (an UNGRANTED cell, so
    no credential store is ever touched): the interpreter-direct
    ``-m hermes_orchestrator`` adds no ``VIRTUAL_ENV`` and rewrites no
    PATH -- the old stable-launcher spelling did both."""

    fake_bin = tmp_path / "caller-bin"
    fake_bin.mkdir()
    dump = tmp_path / "env.txt"
    claude = fake_bin / "claude"
    claude.write_text(f'#!/bin/sh\nenv > "{dump}"\n', "utf-8")
    claude.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    # A pane's environment names its locale (cmux sets LANG). Without
    # one, CPython's PEP 538 locale coercion would add LC_CTYPE for its
    # children -- the interpreter's, not the wrapper's, doing; see the
    # env contract in docs/infra-587-grant.md.
    caller = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "FOO": "bar",
    }
    wrapper = seat_credential_prefix(
        repo_root=world.repo_root,
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=GRANT_ID,
        launch_id=NO_LAUNCH_ID,
    )

    completed = subprocess.run(
        [*wrapper, str(claude), "--resume", SESSION],
        env=caller,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    seen = dict(
        line.split("=", 1)
        for line in dump.read_text("utf-8").splitlines()
        if "=" in line
    )
    shell_added = {"PWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING", "OLDPWD"}
    assert {k: v for k, v in seen.items() if k not in shell_added} == caller
    assert "VIRTUAL_ENV" not in seen and OAUTH_TOKEN_ENV not in seen


@pytest.mark.asyncio
async def test_a_refused_granted_launch_is_named_with_its_clear(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 760829dc packet 3: a wrapper refusal (exit 78) is
    recorded through ``lead.launch_failed`` keyed by the launch's
    identity, and ``grant list``/``board`` name it with its clear instead
    of calling the grant effective."""

    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.enroll(TOKEN_B, account="b").exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    port = FakePort(next_refs=[LEAD])
    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None
    assert launch_status(world.database, grant)["status"] == "unverified"

    world.store.items.pop("a")
    captured = CapturedExec()
    monkeypatch.setattr(os, "execvpe", captured)
    refused = _run_pane(str(port.created[0]["command"]))

    assert refused.exit_code == CREDENTIAL_UNAVAILABLE_EXIT and captured.calls == []
    assert "credential_missing" in refused.stderr
    listed = invoke([*world.arguments, "grant", "list", "--project", "demo", "--json"])
    [row] = json.loads(listed.stdout)["grants"]
    [applied] = row["applies_to"]
    assert applied["status"] == "credential_missing"
    assert "credential enroll --account a" in applied["clear"]
    assert "rotate-lead --cell cell-demo" in applied["clear"]
    board = invoke([*world.arguments, "board", "--project", "demo"])
    assert board.exit_code == 0, board.output
    assert "credential missing" in board.stdout
    assert "credential enroll --account a" in board.stdout
    # A refused pane again is the same launch: one record, not two.
    assert _run_pane(str(port.created[0]["command"])).exit_code == 78
    failures = world.database.execute(
        "SELECT COUNT(*) FROM control_operations WHERE kind = 'lead.launch_failed'"
    ).fetchone()[0]
    assert failures == 1
    _assert_no_secret(refused.output, listed.output, board.output)

    # A new grant is a new identity: the old refusal no longer applies.
    assert world.grant("--cell", "cell-demo", account="b")[0] == 0
    regrant = current_grant(world.database, "cell-demo")
    assert regrant is not None and regrant.event_id != grant.event_id
    assert launch_status(world.database, regrant)["status"] == "pending_relaunch"


def test_launch_status_is_decided_by_grant_identity_not_time(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None

    def launch(launch_id: str, grant_id: str, launched_at: str) -> None:
        wrapper = seat_credential_prefix(
            repo_root=world.repo_root,
            state_dir=world.state_dir,
            cell_id="cell-demo",
            grant_id=grant_id,
            launch_id=launch_id,
        )
        with world.database.transaction() as connection:
            connection.execute(
                "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
                "generation, command, launched_at) VALUES (?, 'cell-demo', ?, 1, ?, ?)",
                (
                    launch_id,
                    SESSION,
                    shlex.join([*wrapper, "claude", "--resume", SESSION]),
                    launched_at,
                ),
            )

    # Stamped long BEFORE the grant, yet it carries the grant: effective.
    launch("launch-1", grant.event_id, "1999-01-01T00:00:00+00:00")
    _mark_registered(world, "launch-1")
    assert launch_status(world.database, grant) == {
        "status": "effective",
        "clear": None,
    }
    # Stamped long AFTER, but for another grant: not this grant's launch.
    launch("launch-2", GRANT_ID, "2099-01-01T00:00:00+00:00")
    assert launch_status(world.database, grant)["status"] == "pending_relaunch"


async def _refusable_seat(world: World) -> tuple[FakePort, Any]:
    """A granted ``cell-demo`` seat launched through the real seater."""

    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    port = FakePort(next_refs=[LEAD])
    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None
    return port, grant


def _launch_failures(world: World) -> int:
    return int(
        world.database.execute(
            "SELECT COUNT(*) FROM control_operations WHERE kind = 'lead.launch_failed'"
        ).fetchone()[0]
    )


class _WriteLock:
    """Another connection holding the database's write lock, the way the
    daemon's long write transactions do."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._held = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._hold)

    def _hold(self) -> None:
        import sqlite3

        connection = sqlite3.connect(self._path, timeout=30)
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        self._held.set()
        self._release.wait(60)
        connection.execute("ROLLBACK")
        connection.close()

    def __enter__(self) -> _WriteLock:
        self._thread.start()
        assert self._held.wait(10)
        return self

    def release_after(self, seconds: float) -> None:
        threading.Timer(seconds, self._release.set).start()

    def __exit__(self, *_: object) -> None:
        self._release.set()
        self._thread.join()


@pytest.mark.asyncio
async def test_a_refusal_whose_record_is_lost_is_never_reported_effective(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security critique B1 (ported repro): the refusal record can still be
    lost -- here the write lock outlasts the busy timeout. The status must
    not read as ``effective``: that needs positive evidence the seat is
    running (its registration's ``seat_pid``), not the absence of a
    refusal."""

    port, grant = await _refusable_seat(world)
    world.store.items.pop("a")
    monkeypatch.setattr(os, "execvpe", CapturedExec())
    monkeypatch.setenv("HARNESS_DB_BUSY_TIMEOUT_MS", "200")

    with _WriteLock(world.state_dir / "state.db"):
        refused = _run_pane(str(port.created[0]["command"]))

    assert refused.exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    assert _launch_failures(world) == 0  # the record was lost
    status = launch_status(world.database, grant)
    assert status["status"] == "unverified"
    assert "rotate-lead --cell cell-demo" in str(status["clear"])
    board = invoke([*world.arguments, "board", "--project", "demo"])
    assert "/a " not in _seats_line(board.stdout)


@pytest.mark.asyncio
async def test_a_refusal_waits_out_a_long_write_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security critique B1: the refusal record waits the resolved busy
    timeout, not a private 5 s one, so a write lock held past 5 s (the
    daemon holds it 15-47 s) delays the record instead of dropping it."""

    port, grant = await _refusable_seat(world)
    world.store.items.pop("a")
    monkeypatch.setattr(os, "execvpe", CapturedExec())
    monkeypatch.setenv("HARNESS_DB_BUSY_TIMEOUT_MS", "30000")

    with _WriteLock(world.state_dir / "state.db") as lock:
        lock.release_after(6.0)
        refused = _run_pane(str(port.created[0]["command"]))

    assert refused.exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    assert _launch_failures(world) == 1
    assert launch_status(world.database, grant)["status"] == "credential_missing"


@pytest.mark.asyncio
async def test_a_recovered_same_session_relaunch_is_no_longer_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security critique B2 (ported repro): a refusal belongs to the launch
    it refused. After the operator re-enrols, a resume of the SAME session
    is a new launch: the old refusal no longer names it, and once its
    seat registers the grant is effective."""

    port, grant = await _refusable_seat(world)
    world.store.items.pop("a")
    captured = CapturedExec()
    monkeypatch.setattr(os, "execvpe", captured)
    assert _run_pane(str(port.created[0]["command"])).exit_code == 78
    assert launch_status(world.database, grant)["status"] == "credential_missing"

    # The operator clears: re-enrol, then a same-session resume relaunch.
    assert world.enroll(TOKEN_A).exit_code == 0
    wrapper = _wrapper(world, "cell-demo", "relaunch-2")
    command = shlex.join([*wrapper, "claude", "--resume", SESSION])
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, command, launched_at) VALUES "
            # Stamped BEFORE the refusal: order is by row, never by clock.
            "('relaunch-2', 'cell-demo', ?, 2, ?, '1999-01-01T00:00:00+00:00')",
            (SESSION, command),
        )
    ran = _run_pane(command)
    assert ran.exit_code == 0 and len(captured.calls) == 1

    assert launch_status(world.database, grant)["status"] == "unverified"
    _mark_registered(world, "relaunch-2")
    assert launch_status(world.database, grant) == {
        "status": "effective",
        "clear": None,
    }


def _command_launch_id(command: str) -> str:
    tokens = shlex.split(command)
    parsed = parse_seat_credential_prefix(tokens[tokens.index(sys.executable) :])
    assert parsed is not None
    return parsed.launch_id


def _relaunch(world: World, stored: str, cell_id: str = "cell-demo") -> str:
    """``stored`` recomposed the way ``restart-stalled-lead`` (and so
    ``adopt-hooks``) and ``restore-channel`` do before a respawn: the
    production resolver with no launch id of its own, then
    ``apply_seat_credential`` over the stored launch."""

    resolve = seat_credential_prefix_for(
        world.database, repo_root=world.repo_root, state_dir=world.state_dir
    )
    wrapped = apply_seat_credential(shlex.split(stored), resolve(cell_id))
    assert wrapped is not None
    return shlex.join(wrapped)


def _launch_ids(world: World, cell_id: str = "cell-demo") -> list[str]:
    return [
        str(row["launch_id"])
        for row in world.database.execute(
            "SELECT launch_id FROM managed_launches WHERE cell_id = ? ORDER BY rowid",
            (cell_id,),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_a_refused_restart_of_a_registered_seat_is_never_effective(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 57590d49 packet 1 (the Reviewer's probe shape): a granted
    seat launched through the real seater registers (``seat_pid`` set);
    its credential is removed; the same wrapped command runs again, as
    ``restart-stalled-lead`` does -- which adds a launch row only after a
    VERIFIED respawn, so the refused wrapper adds none and its refusal is
    keyed to the registered row. The refusal wins over that row's pid."""

    port, grant = await _refusable_seat(world)
    [launch_id] = _launch_ids(world)
    # The seater put the id it recorded its row under in the wrapper.
    assert _command_launch_id(str(port.created[0]["command"])) == launch_id
    _mark_registered(world, launch_id)
    assert launch_status(world.database, grant) == {
        "status": "effective",
        "clear": None,
    }

    world.store.items.pop("a")
    monkeypatch.setattr(os, "execvpe", CapturedExec())
    refused = _run_pane(_relaunch(world, str(port.created[0]["command"])))

    assert refused.exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    assert _launch_ids(world) == [launch_id] and _launch_failures(world) == 1
    before = _snapshot(world.database)
    status = launch_status(world.database, grant)
    assert status["status"] == "credential_missing"
    assert "credential enroll --account a" in str(status["clear"])
    assert "rotate-lead --cell cell-demo" in str(status["clear"])
    listed = invoke([*world.arguments, "grant", "list", "--project", "demo", "--json"])
    [row] = json.loads(listed.stdout)["grants"]
    [applied] = row["applies_to"]
    assert applied["status"] == "credential_missing"
    board = invoke([*world.arguments, "board", "--project", "demo"])
    assert "credential missing" in board.stdout
    assert "/a " not in _seats_line(board.stdout)
    # Reading the status writes nothing.
    assert _snapshot(world.database) == before
    _assert_no_secret(refused.output, listed.output, board.output)


@dataclass
class _PaneRunsAtCreate(FakePort):
    """cmux runs the pane as soon as the workspace exists -- before the
    seater's later awaits and its ``managed_launches`` row."""

    panes: list[tuple[Any, int]] = field(default_factory=list)
    count_rows: Callable[[], int] | None = None

    async def create_workspace(self, **kwargs: Any) -> Any:
        ref = await super().create_workspace(**kwargs)
        assert self.count_rows is not None
        rows = self.count_rows()
        self.panes.append((_run_pane(str(kwargs["command"])), rows))
        return ref


@pytest.mark.asyncio
@pytest.mark.parametrize("previous", ["none", "ungranted", "registered_same_grant"])
async def test_a_pane_refused_before_its_launch_row_exists_is_still_named(
    world: World, monkeypatch: pytest.MonkeyPatch, previous: str
) -> None:
    """Correction 57590d49 packet 1: the seater records its launch row only
    after ``create_workspace`` and several awaits, so a pane may refuse
    before that row exists. The seater allocates the row's id first and
    puts it in the wrapper, so the refusal is keyed to THIS launch however
    early it runs, and ``grant list`` names it ``credential_missing``
    whatever row came before -- none, an ungranted one, or a registered
    one for the same grant."""

    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None
    if previous != "none":
        command = (
            shlex.join(["claude", "--resume", SESSION])
            if previous == "ungranted"
            else shlex.join(
                [
                    *_wrapper(world, "cell-demo", "launch-before"),
                    "claude",
                    "--resume",
                    SESSION,
                ]
            )
        )
        with world.database.transaction() as connection:
            connection.execute(
                "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
                "generation, command, seat_pid, launched_at) VALUES "
                "('launch-before', 'cell-demo', ?, 1, ?, 4141, ?)",
                (SESSION, command, NOW),
            )
    world.store.items.pop("a")
    monkeypatch.setattr(os, "execvpe", CapturedExec())
    port = _PaneRunsAtCreate(
        next_refs=[LEAD], count_rows=lambda: len(_launch_ids(world))
    )

    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )

    [(pane, rows_at_refusal)] = port.panes
    assert pane.exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    assert rows_at_refusal == (0 if previous == "none" else 1)
    [*_, launch_id] = _launch_ids(world)
    assert len(_launch_ids(world)) == rows_at_refusal + 1
    assert _command_launch_id(str(port.created[0]["command"])) == launch_id
    listed = invoke([*world.arguments, "grant", "list", "--project", "demo", "--json"])
    [row] = json.loads(listed.stdout)["grants"]
    [applied] = row["applies_to"]
    assert applied["status"] == "credential_missing"
    assert "credential enroll --account a" in applied["clear"]
    # The refusal is this launch's own, so a pid on its row does not
    # outvote it: only the next launch row (after the operator clears)
    # moves the status on.
    _mark_registered(world, launch_id)
    assert launch_status(world.database, grant)["status"] == "credential_missing"


def test_an_unregistered_same_grant_row_keeps_its_own_refusal(world: World) -> None:
    """A refusal keyed to one row is that row's only: it is never lent to
    the newer launch, which reads ``unverified`` until it registers."""

    assert world.enroll(TOKEN_A).exit_code == 0
    assert world.grant("--cell", "cell-demo")[0] == 0
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None
    command = shlex.join(
        [*_wrapper(world, "cell-demo", "launch-1"), "claude", "--resume", SESSION]
    )
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, command, launched_at) VALUES "
            "('launch-1', 'cell-demo', ?, 1, ?, ?)",
            (SESSION, command, NOW),
        )
    world.store.items.pop("a")
    assert _run_pane(command).exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    assert launch_status(world.database, grant)["status"] == "credential_missing"

    world.store.items["a"] = TOKEN_A
    second = shlex.join(
        [*_wrapper(world, "cell-demo", "launch-2"), "claude", "--resume", SESSION]
    )
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, command, launched_at) VALUES "
            "('launch-2', 'cell-demo', ?, 2, ?, ?)",
            (SESSION, second, NOW),
        )
    assert launch_status(world.database, grant)["status"] == "unverified"


@pytest.mark.asyncio
async def test_repro_old_restart_refusal_lent_to_a_fresh_launch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security critique B1 (ported repro): a restart of a registered seat
    is refused and keyed to that registered row A. The operator re-enrols
    and relaunches: the seater records a NEW row B carrying the same
    grant, its seat still starting (no pid) and its wrapper not refused.
    A's refusal is never lent to B by row position: B reads
    ``unverified``."""

    port, grant = await _refusable_seat(world)
    [launch_a] = _launch_ids(world)
    _mark_registered(world, launch_a)
    world.store.items.pop("a")
    monkeypatch.setattr(os, "execvpe", CapturedExec())
    refused = _run_pane(_relaunch(world, str(port.created[0]["command"])))
    assert refused.exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    assert launch_status(world.database, grant)["status"] == "credential_missing"

    world.store.items["a"] = TOKEN_A
    command = shlex.join(
        [*_wrapper(world, "cell-demo", "launch-b"), "claude", "--resume", SESSION]
    )
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, command, seat_pid, launched_at) VALUES "
            "('launch-b', 'cell-demo', ?, 1, ?, NULL, ?)",
            (SESSION, command, NOW),
        )
    status = launch_status(world.database, grant)
    assert status["status"] == "unverified", status
    # And a later restart refusal is keyed to B, the row it relaunches.
    world.store.items.pop("a")
    assert _run_pane(_relaunch(world, command)).exit_code == (
        CREDENTIAL_UNAVAILABLE_EXIT
    )
    assert launch_status(world.database, grant)["status"] == "credential_missing"


@pytest.mark.asyncio
async def test_a_restart_refused_under_a_new_grant_is_named_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Security critique N2: the registered row carries the OLD grant; the
    operator grants the cell another account whose credential is then
    missing; the restart recomposes the stored launch behind the NEW
    grant's wrapper and is refused. The status names the refusal
    (``credential_missing``), never ``pending_relaunch``: a refusal for
    the newest row is checked before whether that row carries the
    grant."""

    port, _old = await _refusable_seat(world)
    [launch_id] = _launch_ids(world)
    _mark_registered(world, launch_id)
    assert world.enroll(TOKEN_B, account="b").exit_code == 0
    assert world.grant("--cell", "cell-demo", account="b")[0] == 0
    grant = current_grant(world.database, "cell-demo")
    assert grant is not None and grant.event_id != _old.event_id
    assert launch_status(world.database, grant)["status"] == "pending_relaunch"

    world.store.items.pop("b")
    monkeypatch.setattr(os, "execvpe", CapturedExec())
    relaunch = _relaunch(world, str(port.created[0]["command"]))
    assert grant.event_id in relaunch and _old.event_id not in relaunch
    refused = _run_pane(relaunch)

    assert refused.exit_code == CREDENTIAL_UNAVAILABLE_EXIT
    status = launch_status(world.database, grant)
    assert status["status"] == "credential_missing"
    assert "credential enroll --account b" in str(status["clear"])
    _assert_no_secret(refused.output)


def test_the_wrapper_ignores_a_shadow_package_in_cwd_and_pythonpath(
    world: World, tmp_path: Path
) -> None:
    """Security critique I1: the wrapper runs ``python -I``, so neither a
    ``hermes_orchestrator`` package in the pane's working directory nor
    one on ``PYTHONPATH`` can stand in for the real wrapper."""

    marker = tmp_path / "shadow-ran"
    shadows = []
    for name in ("cwd", "pythonpath"):
        package = tmp_path / name / "hermes_orchestrator"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", "utf-8")
        (package / "__main__.py").write_text(
            f"open({str(marker)!r}, 'a').write({name!r})\nraise SystemExit(99)\n",
            "utf-8",
        )
        shadows.append(package.parent)
    cwd, pythonpath = shadows
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    ran = tmp_path / "claude-ran"
    claude = fake_bin / "claude"
    claude.write_text(f'#!/bin/sh\ntouch "{ran}"\n', "utf-8")
    claude.chmod(0o755)
    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LANG": "en_US.UTF-8",
        "PYTHONPATH": str(pythonpath),
    }
    wrapper = seat_credential_prefix(
        repo_root=world.repo_root,
        state_dir=world.state_dir,
        cell_id="cell-demo",
        grant_id=GRANT_ID,  # ungranted cell: no credential store is touched
        launch_id=NO_LAUNCH_ID,
    )

    # Control: without ``-I`` the cwd shadow would have won.
    unisolated = subprocess.run(
        [sys.executable, "-m", "hermes_orchestrator"],
        env=env,
        cwd=cwd,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert unisolated.returncode == 99 and marker.read_text("utf-8") == "cwd"
    marker.unlink()

    completed = subprocess.run(
        [*wrapper, str(claude), "--resume", SESSION],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert not marker.exists() and ran.exists()


@pytest.mark.asyncio
async def test_a_role_grant_needs_no_live_cell(world: World) -> None:
    """Correction 760829dc packet 4: a role grant recorded while the lane
    has no live cell succeeds and applies to the next cell that holds
    the role."""

    assert world.enroll(TOKEN_A).exit_code == 0
    with world.database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'retired' WHERE cell_id = 'cell-demo'"
        )

    exit_code, receipt = world.grant("--role", "builder")

    assert exit_code == 0, receipt
    assert receipt["ok"] is True and receipt["cell_id"] is None
    [event] = _events(world.database, "account_grant.recorded")
    assert (event["target"], event["role"], event["cell_id"]) == (
        "role",
        "builder",
        None,
    )
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "lane_role, created_at, updated_at) "
            "VALUES ('cell-next', 'demo', 'active', 'development', ?, ?)",
            (NOW, NOW),
        )
    port = FakePort(next_refs=[LEAD])
    await _seater(world, port).ensure(
        project_key="demo",
        cell_id="cell-next",
        session_id=SESSION,
        profile_alias="max-a",
        classic_command=classic_resume_command(SESSION, resume=False),
    )
    assert str(port.created[0]["command"]).startswith(
        shlex.join(_wrapper(world, "cell-next"))
    )


def test_an_unknown_project_role_grant_writes_nothing(world: World) -> None:
    assert world.enroll(TOKEN_A).exit_code == 0
    before = _snapshot(world.database)

    result = invoke(
        [
            *world.arguments,
            "grant",
            "--project",
            "nope",
            "--role",
            "builder",
            "--account",
            "a",
            "--json",
        ]
    )

    assert result.exit_code == 1
    assert json.loads(result.stdout)["reason"] == "unknown_project"
    assert _snapshot(world.database) == before


# -- the binding record ----------------------------------------------------------


def test_a_pre_infra_587_binding_row_still_parses(world: World) -> None:
    """A seat binding written before INFRA-587 names no account alias;
    it still parses, and its account is derived from the one canonical
    binding holding the same account fingerprint."""

    events = EventStore(world.database)
    with world.database.transaction() as connection:
        for kind, alias in (("canonical", "b"), ("seat", "max-b")):
            events.append(
                connection,
                EventInput(
                    event_type="account_alias.bound",
                    aggregate_type="account_alias",
                    aggregate_id=f"account_alias:{kind}:{alias}",
                    payload={
                        "kind": kind,
                        "alias": alias,
                        "account_uuid_fingerprint": "f" * 16,
                        "account_fingerprint": None,
                        "config_dir_fingerprint": "0" * 16,
                        "reason": "verified_login",
                        "previous_account_uuid_fingerprint": None,
                    },
                ),
            )

    binding = latest_bindings(world.database)["max-b"]

    assert binding.account_alias == "b"
    assert binding.account_alias_source == "derived"
    assert binding.cell_id is None and binding.session_id is None


def test_the_wrapper_runs_ahead_of_config_root_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Correction a48cb7d2: the launch wrapper runs under ``python -I``
    with only ``--state-dir``; it must exit through seat_credential_exec
    before INFRA-582's path resolution, so an unresolvable config root
    never refuses it with config_root_unresolved."""

    from hermes_orchestrator import cli
    from hermes_orchestrator import paths as paths_module

    calls: list[dict[str, object]] = []

    def fake_exec(**kwargs: object) -> int:
        calls.append(kwargs)
        return 0

    def no_resolution(**_kwargs: object) -> object:
        raise AssertionError("resolve_paths ran before the wrapper")

    monkeypatch.setattr(account_credentials, "seat_credential_exec", fake_exec)
    monkeypatch.setattr(paths_module, "resolve_paths", no_resolution)
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    assert (
        cli.main(
            [
                "--state-dir",
                str(state),
                "seat-credential-exec",
                "--cell",
                "cell-demo",
                "--grant",
                "grant-1",
                "--launch",
                "launch-1",
                "--",
                "claude",
            ]
        )
        == 0
    )
    assert "config_root_unresolved" not in capsys.readouterr().err
    assert len(calls) == 1
    assert calls[0]["state_dir"] == state
    assert calls[0]["cell_id"] == "cell-demo"
    assert calls[0]["launch_id"] == "launch-1"
