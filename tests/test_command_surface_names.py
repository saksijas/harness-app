"""INFRA-394 stage 3: both command names, one operation -- printed and
trusted only as ``hermes-orchestrator`` until stage 5.

Until stage 5 installs one dispatching ``harness`` program, bare
``harness`` on this host and on every seat is the INFRA-341 bring-up
script (it restarts the orchestrator and ignores its arguments), and
``<state-dir>/bin/harness`` is the same bring-up program (critique of
16181e8e, F1/F2). So:

* what this package PRINTS for an agent to type says
  ``hermes-orchestrator``, never bare ``harness``;
* what it TRUSTS as the launcher is ``hermes-orchestrator`` and the exact
  stable launcher path only; ``harness`` is never admitted or counted;
* the one exception is the review gate, where recognising ``harness`` as
  the launcher can only turn "safe" into "gated" (a pure tightening);
* the ``harness`` console script and the ``harness-command`` intent alias
  stay: they live in the venv, not on PATH, and are harmless.
"""

from __future__ import annotations

import ast
import json
import re
import sqlite3
import tomllib
from pathlib import Path

import pytest

from hermes_orchestrator import cli, command_aliases, command_names
from tests.test_cli import base_arguments, invoke

REPO_ROOT = Path(__file__).resolve().parents[1]

#: One stand-in state dir for the path-shaped matchers.
STATE_DIR = "/Users/x/.local/share/hermes-orchestrator"
HARNESS_LAUNCHER = f"{STATE_DIR}/bin/harness"
LEGACY_LAUNCHER = f"{STATE_DIR}/bin/hermes-orchestrator"
FOREIGN_LAUNCHER = "/foreign/bin/hermes-orchestrator"


# --------------------------------------------------------------------
# 1. The console scripts and the parser
# --------------------------------------------------------------------


def test_both_console_scripts_are_the_same_entry_point() -> None:
    """The venv-only ``harness`` console script and ``hermes-orchestrator``
    are the SAME callable, so there is no second CLI to keep in step."""

    scripts = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["scripts"]

    assert scripts[command_names.LEGACY_LAUNCHER] == (
        "hermes_orchestrator.cli:entrypoint"
    )
    assert (
        scripts[command_names.HARNESS_LAUNCHER]
        == (scripts[command_names.LEGACY_LAUNCHER])
    )


def test_the_usage_line_names_the_launcher_an_agent_can_type() -> None:
    """Both console scripts produce one parser whose usage line says
    ``hermes-orchestrator`` -- never bare ``harness`` before stage 5."""

    first = cli._parser()
    second = cli._parser()
    assert first.prog == command_names.CLI_LAUNCHER == "hermes-orchestrator"
    assert first.format_help() == second.format_help()
    help_text = first.format_help()
    assert help_text.startswith("usage: hermes-orchestrator ")
    assert "usage: harness" not in help_text


def test_the_intent_entry_answers_to_both_names() -> None:
    """One subparser, two spellings: the alias is argparse's, so there is
    no second handler that could drift."""

    parser = cli._parser()
    harness = parser.parse_args([command_names.HARNESS_INTENT_COMMAND, "--json", "{}"])
    legacy = parser.parse_args([command_names.LEGACY_INTENT_COMMAND, "--json", "{}"])
    assert harness.request_json == legacy.request_json == "{}"
    # ``dest`` carries the spelling that was typed; the dispatch accepts
    # both, which is what the durable test below proves end to end.
    assert harness.command == command_names.HARNESS_INTENT_COMMAND
    assert legacy.command == command_names.LEGACY_INTENT_COMMAND


@pytest.mark.parametrize(
    "order",
    [
        (command_names.HARNESS_INTENT_COMMAND, command_names.LEGACY_INTENT_COMMAND),
        (command_names.LEGACY_INTENT_COMMAND, command_names.HARNESS_INTENT_COMMAND),
    ],
)
def test_one_request_replayed_through_both_intent_names_is_one_row(
    configured_repo: tuple[Path, Path], order: tuple[str, str]
) -> None:
    """The SAME request (same issue, same operator instruction) sent
    through one intent name and then the other: the same handler, the
    same result code, and exactly ONE admitted row -- an alias must never
    double-handle a request (critique of 16181e8e, F7)."""

    _, state_dir = configured_repo
    request = json.dumps(
        {
            "intent": "queue_issue",
            "issue_id": "ENG-901",
            "project_key": "demo",
            "priority": 1,
            "operator_instruction_id": "chat-ENG-901",
        }
    )

    for subcommand in order:
        result = invoke(
            [*base_arguments(configured_repo), subcommand, "--json", request]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["code"] == "queued"

    connection = sqlite3.connect(state_dir / "state.db")
    try:
        rows = connection.execute(
            "SELECT COUNT(*) FROM admitted_issues WHERE issue_id = ?", ("ENG-901",)
        ).fetchone()
    finally:
        connection.close()
    assert rows[0] == 1


def test_both_intent_spellings_produce_the_same_durable_shape(
    configured_repo: tuple[Path, Path],
) -> None:
    """Run both names against one state dir: two admitted rows whose
    every column but the issue id and its timestamps is identical."""

    _, state_dir = configured_repo
    for subcommand, issue_id in (
        (command_names.HARNESS_INTENT_COMMAND, "ENG-801"),
        (command_names.LEGACY_INTENT_COMMAND, "ENG-802"),
    ):
        request = json.dumps(
            {
                "intent": "queue_issue",
                "issue_id": issue_id,
                "project_key": "demo",
                "priority": 1,
                "operator_instruction_id": f"chat-{issue_id}",
            }
        )
        result = invoke(
            [*base_arguments(configured_repo), subcommand, "--json", request]
        )
        assert result.exit_code == 0, result.output

    connection = sqlite3.connect(state_dir / "state.db")
    connection.row_factory = sqlite3.Row
    try:
        rows = {
            row["issue_id"]: dict(row)
            for row in connection.execute(
                "SELECT * FROM admitted_issues WHERE issue_id IN (?, ?)",
                ("ENG-801", "ENG-802"),
            )
        }
    finally:
        connection.close()

    assert set(rows) == {"ENG-801", "ENG-802"}
    volatile = {"issue_id", "admitted_at", "updated_at", "instruction_id"}

    def stable(row: dict[str, object]) -> dict[str, object]:
        return {key: value for key, value in row.items() if key not in volatile}

    assert stable(rows["ENG-801"]) == stable(rows["ENG-802"])


# --------------------------------------------------------------------
# 2. Printing: only the launcher that resolves
# --------------------------------------------------------------------


def test_is_launcher_trusts_only_the_legacy_name_until_stage_5() -> None:
    for token in ("hermes-orchestrator", LEGACY_LAUNCHER, FOREIGN_LAUNCHER):
        assert command_names.is_launcher(token), token
    for token in (
        "harness",
        HARNESS_LAUNCHER,
        "/x/bin/harness",
        "git",
        "uv",
        "hermes-orchestrator2",
        "",
    ):
        assert not command_names.is_launcher(token), token


def test_a_recorded_transition_reference_is_the_legacy_name() -> None:
    reference = command_names.command_ref("candidate-ready")
    assert reference == "hermes-orchestrator candidate-ready"
    assert command_names.is_command_ref(reference)
    assert not command_names.is_command_ref("harness candidate-ready")
    assert not command_names.is_command_ref("git commit")


def test_render_and_argv_print_the_launcher_that_resolves() -> None:
    assert command_names.render("adopt-hooks", "--project", "demo") == (
        "hermes-orchestrator adopt-hooks --project demo"
    )
    assert command_names.argv("adopt-hooks") == ["hermes-orchestrator", "adopt-hooks"]


def _cli_subcommands() -> frozenset[str]:
    parser = cli._parser()
    names: set[str] = set()
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if isinstance(choices, dict):
            names.update(choices)
    # INFRA-582 slice 2: an old top-level name still parses as an alias.
    names.update(old.split()[0] for old, _new in command_aliases.aliases())
    return frozenset(names)


def _printed_strings(tree: ast.AST) -> list[tuple[int, str]]:
    """Every string literal (and f-string literal part) that is not a
    docstring: what the package can print or send."""

    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                docstrings.add(id(body[0].value))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            found.append((node.lineno, node.value))
    return found


def test_no_printed_command_starts_with_bare_harness() -> None:
    """F1: bare ``harness`` on every seat is the daemon-restarting bring-up
    script, so no string this package can print may tell an agent to type
    ``harness <subcommand>``. Every string literal outside docstrings in
    ``src/`` is scanned for ``harness`` followed by a real CLI subcommand
    at a command-starting position."""

    subcommands = _cli_subcommands()
    assert "seat-store" in subcommands and "candidate-ready" in subcommands
    pattern = re.compile(r"(?:^|[\s`(:'\"])harness ([a-z][a-z-]*)")
    offenders: list[str] = []
    for path in sorted((REPO_ROOT / "src").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for lineno, text in _printed_strings(tree):
            for match in pattern.finditer(text):
                if match.group(1) in subcommands:
                    where = path.relative_to(REPO_ROOT)
                    offenders.append(f"{where}:{lineno}: {text!r}")
    assert offenders == []


def test_the_account_switch_clearing_commands_name_the_legacy_launcher() -> None:
    source = (REPO_ROOT / "src/hermes_orchestrator/account_switch.py").read_text(
        encoding="utf-8"
    )
    assert "Clears with: hermes-orchestrator seat-store reseed" in source
    assert "harness seat-store" not in source
    assert "harness account-switch" not in source


# --------------------------------------------------------------------
# 3. Trusting: exact launcher only (F2); the review gate tightens
# --------------------------------------------------------------------


def _hook(command: str) -> dict[str, str]:
    return {"type": "command", "command": command}


def test_an_installed_hook_is_ours_only_by_exact_command() -> None:
    from hermes_orchestrator.hook_install import _is_our_hook

    configured = f"{LEGACY_LAUNCHER} --state-dir {STATE_DIR} stop-callback"
    assert _is_our_hook(_hook(configured), configured)
    assert not _is_our_hook(
        _hook(f"{HARNESS_LAUNCHER} --state-dir {STATE_DIR} stop-callback"),
        configured,
    )
    assert not _is_our_hook({"type": "prompt"}, configured)


def test_a_review_gate_hook_is_recognized_under_either_launcher_name() -> None:
    from hermes_orchestrator.hook_install import (
        REVIEW_GATE_SUBCOMMAND,
        is_review_gate_hook,
    )

    for launcher in (HARNESS_LAUNCHER, LEGACY_LAUNCHER):
        command = f"{launcher} --state-dir {STATE_DIR} {REVIEW_GATE_SUBCOMMAND}"
        assert is_review_gate_hook(_hook(command)), command
    assert not is_review_gate_hook(_hook(f"{LEGACY_LAUNCHER} stop-callback"))


def test_an_obsolete_work_guard_hook_is_retired_only_at_the_exact_launcher() -> None:
    from hermes_orchestrator.hook_install import _is_stable_launcher_work_guard_hook

    assert _is_stable_launcher_work_guard_hook(
        _hook(f"{LEGACY_LAUNCHER} --state-dir {STATE_DIR} work-guard"), LEGACY_LAUNCHER
    )
    # ``bin/harness`` is the bring-up script: never "ours" to retire.
    assert not _is_stable_launcher_work_guard_hook(
        _hook(f"{HARNESS_LAUNCHER} --state-dir {STATE_DIR} work-guard"),
        LEGACY_LAUNCHER,
    )
    assert not _is_stable_launcher_work_guard_hook(
        _hook(f"{FOREIGN_LAUNCHER} work-guard"), LEGACY_LAUNCHER
    )
    assert not _is_stable_launcher_work_guard_hook(
        _hook(f"{LEGACY_LAUNCHER} work-guard"), None
    )


def test_the_ponytail_guard_gates_reviewer_fix_under_either_name() -> None:
    """Kept because it is a pure tightening: recognising the launcher can
    only turn an ordinary (safe) program call into a gated one."""

    from hermes_orchestrator.codex_ponytail_guard import (
        REVIEWER_FIX_COMMAND,
        guarded_subcommand,
    )

    for launcher in (
        "harness",
        "hermes-orchestrator",
        HARNESS_LAUNCHER,
        LEGACY_LAUNCHER,
    ):
        command = f"{launcher} --repo-root /r reviewer-fix --issue INFRA-1"
        assert guarded_subcommand(command) == REVIEWER_FIX_COMMAND, command
    # Any other subcommand still touches no worktree snapshot.
    assert guarded_subcommand("harness status --json") is None
    assert guarded_subcommand("hermes-orchestrator status --json") is None
    # "harness" is an ordinary English word here and is NOT a trigger on
    # its own -- the regression the `fish` measurement warns about.
    assert guarded_subcommand("echo 'the test harness passed'") is None


def test_a_mutating_transition_is_classified_only_at_command_position() -> None:
    from hermes_orchestrator.claude import classify_bash_mutation

    ref = command_names.command_ref("candidate-ready")
    for command in (
        "hermes-orchestrator candidate-ready --json",
        f"{LEGACY_LAUNCHER} candidate-ready --json",
        "uv run hermes-orchestrator candidate-ready --json",
        "uv run --project /r hermes-orchestrator candidate-ready --json",
        "env FOO=1 hermes-orchestrator candidate-ready --json",
        "FOO=1 hermes-orchestrator candidate-ready --json",
        "cd /r && hermes-orchestrator candidate-ready --json",
        # INFRA-394 Reviewer correction, packet 2: the transparent
        # wrappers run the command after them HERE, unchanged, so the
        # transition behind one is still the transition -- this label is
        # the rotation's began-execution evidence (INFRA-184), and main
        # classified every one of these.
        "timeout 600 hermes-orchestrator candidate-ready --json",
        "exec hermes-orchestrator candidate-ready --json",
        "nohup hermes-orchestrator candidate-ready --json",
        "command hermes-orchestrator candidate-ready --json",
        # The wrappers' own options and operands are theirs, not the
        # command's, and they nest with the assignments and each other.
        "timeout -k 5 600 hermes-orchestrator candidate-ready --json",
        "nice -n 10 hermes-orchestrator candidate-ready --json",
        "nohup timeout 600 env FOO=1 hermes-orchestrator candidate-ready --json",
    ):
        assert classify_bash_mutation(command) == ref, command
    # F4: a launcher word that is an ARGUMENT is not the transition, and
    # bare ``harness`` (the bring-up script) is never it.
    for command in (
        "echo harness candidate-ready",
        "ls hermes-orchestrator candidate-ready",
        "echo hermes-orchestrator candidate-ready",
        "harness candidate-ready --json",
        f"{HARNESS_LAUNCHER} candidate-ready --json",
        "hermes-orchestrator status --json",
        # Skipping the transparent wrappers does not widen this: the
        # launcher word is still only the transition in command
        # position, inside quoted prose as much as bare.
        "echo timeout 600 hermes-orchestrator candidate-ready",
        "echo 'timeout 600 hermes-orchestrator candidate-ready'",
        "timeout 600 echo hermes-orchestrator candidate-ready",
        "exec echo hermes-orchestrator candidate-ready",
        # ``sudo`` and ``xargs`` run the verb somewhere this snapshot
        # cannot answer for; they are NOT transparent wrappers.
        "sudo hermes-orchestrator candidate-ready --json",
        "xargs hermes-orchestrator candidate-ready",
    ):
        assert classify_bash_mutation(command) is None, command


def _targets(state_dir: str):
    from hermes_orchestrator.handoff_permits import BashTargets

    return BashTargets(
        launchers=frozenset({f"{state_dir}/bin/hermes-orchestrator"}),
        repo_roots=frozenset({"/r"}),
        state_dirs=frozenset({state_dir}),
    )


def test_a_provisional_bash_permit_admits_only_the_legacy_launcher() -> None:
    from hermes_orchestrator.handoff_permits import classify_provisional_bash

    session = "a" * 32
    targets = _targets(STATE_DIR)
    for launcher in (LEGACY_LAUNCHER, "hermes-orchestrator"):
        ruling = classify_provisional_bash(
            f"{launcher} candidate-ready --json",
            session_id=session,
            lease_path=None,
            targets=targets,
        )
        assert ruling.allowed, (launcher, ruling.reason)
        assert ruling.counted == command_names.command_ref("candidate-ready")
    # F2: bare ``harness`` is the daemon-restarting bring-up script on
    # seats and ``<state>/bin/harness`` is the bring-up program: neither
    # is allowed, and neither is counted as the transition.
    for launcher in ("harness", HARNESS_LAUNCHER, FOREIGN_LAUNCHER):
        ruling = classify_provisional_bash(
            f"{launcher} candidate-ready --json",
            session_id=session,
            lease_path=None,
            targets=targets,
        )
        assert not ruling.allowed, launcher
        assert ruling.counted is None, launcher


def test_the_gate_trusts_exactly_the_stable_launcher() -> None:
    """The set ``cli`` hands the permit gate is the stable launcher path,
    and nothing else (no ``bin/harness`` sibling)."""

    import inspect

    source = inspect.getsource(cli)
    assert "launchers=frozenset({str(stable_launcher_path(state_dir))})" in source
    assert "launcher_paths" not in source
    assert not hasattr(command_names, "launcher_paths")
    assert not hasattr(command_names, "same_launcher_path")
    assert not hasattr(command_names, "is_launcher_in")


def test_a_stored_managed_route_is_parsed_only_under_the_stable_launcher(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.cmux import managed_route_prefix_length

    state_dir = tmp_path / "state"
    repo_root = tmp_path / "repo"
    tail = ["claude", "--dangerously-skip-permissions"]

    def base(launcher: str) -> list[str]:
        return [
            launcher,
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "claude-launch",
            "--route",
            "max-a",
        ]

    legacy = base(str(state_dir / "bin" / "hermes-orchestrator"))
    assert managed_route_prefix_length([*legacy, "--", *tail]) == 9
    assert (
        managed_route_prefix_length([*legacy, "--cwd", str(repo_root), "--", *tail])
        == 11
    )
    for other in (
        str(state_dir / "bin" / "harness"),
        "/foreign/bin/hermes-orchestrator",
    ):
        assert managed_route_prefix_length([*base(other), "--", *tail]) is None, other


def test_the_installed_launcher_file_name_has_one_spelling(tmp_path: Path) -> None:
    """Deliberately still the Hermes one: live settings.json hooks,
    launchd jobs and journaled deploy claims all name that file, and
    ``<state-dir>/bin/harness`` is already the INFRA-341 service-bringup
    launcher, a different program."""

    from hermes_orchestrator.deploy.launchd import HARNESS_FILENAME
    from hermes_orchestrator.hook_install import stable_launcher_path

    assert stable_launcher_path(tmp_path) == tmp_path / "bin" / "hermes-orchestrator"
    assert stable_launcher_path(tmp_path).name != HARNESS_FILENAME


# --------------------------------------------------------------------
# 4. Environment
# --------------------------------------------------------------------


def test_harness_env_wins_over_hermes_env() -> None:
    assert command_names.env_names("MMDFLUX_BIN") == (
        "HARNESS_MMDFLUX_BIN",
        "HERMES_MMDFLUX_BIN",
    )
    assert (
        command_names.env("X", environ={"HARNESS_X": "new", "HERMES_X": "old"}) == "new"
    )
    assert command_names.env("X", environ={"HERMES_X": "old"}) == "old"
    assert command_names.env("X", environ={}, default="fallback") == "fallback"
    # A deliberate blank is a setting, not an absence.
    assert command_names.env("X", environ={"HARNESS_X": "", "HERMES_X": "old"}) == ""


def test_setting_an_environment_variable_writes_both_spellings() -> None:
    assert command_names.export("ORCH_SEAT", "orch") == {
        "HARNESS_ORCH_SEAT": "orch",
        "HERMES_ORCH_SEAT": "orch",
    }


@pytest.mark.parametrize("name", ["HARNESS_MMDFLUX_BIN", "HERMES_MMDFLUX_BIN"])
def test_the_mmdflux_override_is_read_under_either_name(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from hermes_orchestrator.work_graph_cli import mmdflux_binary_from_env

    monkeypatch.delenv("HARNESS_MMDFLUX_BIN", raising=False)
    monkeypatch.delenv("HERMES_MMDFLUX_BIN", raising=False)
    assert mmdflux_binary_from_env() == "mmdflux"
    monkeypatch.setenv(name, "/opt/bin/mmdflux")
    assert mmdflux_binary_from_env() == "/opt/bin/mmdflux"


def test_the_mmdflux_harness_name_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    from hermes_orchestrator.work_graph_cli import mmdflux_binary_from_env

    monkeypatch.setenv("HERMES_MMDFLUX_BIN", "/old/mmdflux")
    monkeypatch.setenv("HARNESS_MMDFLUX_BIN", "/new/mmdflux")
    assert mmdflux_binary_from_env() == "/new/mmdflux"


def test_the_pane_marker_is_written_and_read_under_both_names() -> None:
    from hermes_orchestrator.orchestrator_workspace import (
        SEAT_ENV,
        SEAT_ENV_NAMES,
        SEAT_ENV_SUFFIX,
    )

    assert SEAT_ENV == "HERMES_ORCH_SEAT"
    assert SEAT_ENV_NAMES == ("HARNESS_ORCH_SEAT", "HERMES_ORCH_SEAT")
    # A pane created before this stage carries only the Hermes spelling
    # and is still recognized as marked.
    assert command_names.env(SEAT_ENV_SUFFIX, environ={SEAT_ENV: "orch"}) == "orch"
    assert (
        command_names.env(SEAT_ENV_SUFFIX, environ={"HARNESS_ORCH_SEAT": "orch"})
        == "orch"
    )
    assert command_names.env(SEAT_ENV_SUFFIX, environ={}) is None
