"""INFRA-398: the Ponytail review gate as a Reviewer-role requirement.

The gate itself is unchanged -- ``codex_ponytail_guard`` already blocks
``git commit``/``git push`` until the current worktree snapshot has a
recorded review, already speaks Claude's PreToolUse payload shape, and
already prints its own clearing command. What these tests prove is the
BINDING, and the one rule that decides WHO it gates: every managed
profile carries exactly one review-gate entry (and keeps exactly one
across an interpreter-path change), while the seat's launch
ENVIRONMENT -- never its settings file -- decides whether that entry
gates anything.

Nothing here touches a real home directory, a real profile, or a real
settings.json: every profile is a ``tmp_path`` directory and every
repository is a scratch ``git init``.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from hermes_orchestrator.cells import REVIEW_LANE
from hermes_orchestrator.codex_ponytail_guard import (
    LANE_ROLE_ENV,
    REVIEW_LANE_ONLY_FLAG,
    REVIEW_LANE_ROLE,
    hook_command,
    record_command,
    record_review,
    review_lane_hook_command,
)
from hermes_orchestrator.codex_ponytail_guard import (
    main as guard_main,
)
from hermes_orchestrator.hook_install import (
    REVIEW_GATE_EVENT,
    REVIEW_GATE_FRAGMENT,
    REVIEW_GATE_MATCHER,
    REVIEW_GATE_REPORT_KEY,
    REVIEW_GATE_TIMEOUT,
    HookCommandSet,
    HookInstaller,
    _launcher_review_gate_command,
    is_review_gate_hook,
    ponytail_guard_command,
    verify_managed_registration,
)

BASE_FLAGS = "--repo-root /repo --state-dir /state review-gate"


def _commands(launcher: Path, **overrides: object) -> HookCommandSet:
    """The exact shape ``cli._hooks_install`` builds, over a scratch
    launcher path -- nothing is executed, only written."""

    base = f"{launcher} {BASE_FLAGS.rsplit(' review-gate', 1)[0]}"
    commands = HookCommandSet(
        stop=f"{base} stop-callback",
        subagent_stop=f"{base} child-stop",
        child_start=f"{base} child-start",
        subagent_gate=f"{base} subagent-gate --freeze-dir /state/freezes",
        resume_gate=f"{base} resume-gate",
        cmux_hook=base,
    )
    commands = dataclasses.replace(commands, **overrides)  # type: ignore[arg-type]
    if commands.review_gate is None:
        # What ``HookInstaller`` itself derives for a managed install.
        commands = dataclasses.replace(
            commands,
            review_gate=_launcher_review_gate_command(str(commands.cmux_hook)),
        )
    return commands


def _install(config_dir: Path, commands: HookCommandSet) -> object:
    return HookInstaller(
        profiles={"max-a": config_dir}, commands=commands, managed=True
    ).install()[0]


def _hooks(config_dir: Path) -> dict[str, list[dict[str, object]]]:
    settings = json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))
    return settings["hooks"]


def _strip_gate(config_dir: Path) -> None:
    """Remove the gate from an already-installed profile, leaving every
    other binding intact -- a profile installed before INFRA-398, or
    hand-edited since."""

    path = config_dir / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    for entries in settings["hooks"].values():
        for entry in entries:
            entry["hooks"] = [
                hook for hook in entry["hooks"] if not is_review_gate_hook(hook)
            ]
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")


def _gate_entries(config_dir: Path) -> list[dict[str, object]]:
    """Every review-gate hook object in a profile, under ANY event and
    ANY matcher -- read the way Claude Code itself would."""

    found = []
    for entries in _hooks(config_dir).values():
        for entry in entries:
            for hook in entry.get("hooks", []):
                if is_review_gate_hook(hook):
                    found.append({**hook, "matcher": entry.get("matcher")})
    return found


def test_the_lane_name_this_module_repeats_is_the_one_cells_owns() -> None:
    """``codex_ponytail_guard`` spells the review lane itself (``cells``
    imports ``cmux_surfaces``, so the reverse import would be a cycle);
    the two must never drift."""

    assert REVIEW_LANE_ROLE == REVIEW_LANE


# --- the binding: uniform, exactly one, and drift-proof --------------------


def test_every_managed_profile_carries_exactly_one_gate_under_its_own_key(
    tmp_path: Path,
) -> None:
    """The gate is an ordinary managed hook: no flag selects it, no lane
    is named at install time, and it reports under its OWN key -- never
    folded under ``PreToolUse``, which three bindings already share."""

    config_dir = tmp_path / "max-a"
    launcher = tmp_path / "launcher"
    commands = _commands(launcher)
    report = _install(config_dir, commands)

    entries = _gate_entries(config_dir)
    assert len(entries) == 1
    assert entries[0]["matcher"] == REVIEW_GATE_MATCHER
    assert entries[0]["timeout"] == REVIEW_GATE_TIMEOUT
    # Bound to the STABLE LAUNCHER, like every other hook this installer
    # writes -- never to the installing daemon's own interpreter, which
    # lives in a rotating runtime artifact.
    assert entries[0]["command"] == commands.review_gate
    assert str(entries[0]["command"]).endswith(f"{launcher} " + BASE_FLAGS)
    # Its own label, and the shared event label is still there for the
    # Agent/SendMessage bindings -- so this assertion cannot pass with
    # the gate removed.
    assert REVIEW_GATE_REPORT_KEY in report.installed
    assert "PreToolUse" in report.installed
    assert verify_managed_registration(config_dir / "settings.json") == ()

    # The negative that makes the assertion above non-vacuous: a profile
    # installed WITHOUT the gate still reports ``PreToolUse`` (the
    # Agent/SendMessage bindings), so the gate's own label must be the
    # only thing that disappears with it. A shared label would make both
    # reports identical and every assertion about the gate meaningless.
    assert REVIEW_GATE_REPORT_KEY != REVIEW_GATE_EVENT
    _strip_gate(config_dir)
    again = _install(config_dir, _commands(tmp_path / "launcher"))
    assert REVIEW_GATE_REPORT_KEY in again.installed
    assert "PreToolUse" not in again.installed


def test_reinstalling_the_same_gate_changes_nothing(tmp_path: Path) -> None:
    config_dir = tmp_path / "max-a"
    commands = _commands(tmp_path / "launcher")
    _install(config_dir, commands)
    before = (config_dir / "settings.json").read_text(encoding="utf-8")

    report = _install(config_dir, commands)

    assert not report.changed
    assert (config_dir / "settings.json").read_text(encoding="utf-8") == before


def test_an_interpreter_path_change_still_leaves_exactly_one_gate(
    tmp_path: Path,
) -> None:
    """The F1 drift scenario, which the settings-state design could not
    survive: the path the command names changes -- a rotated runtime
    checkout, a rebuilt venv, a relocated launcher. Matching by our own
    subcommand token (and by the guard module's own dotted path, the
    other spelling a gate can have) -- the rule ``LEGACY_HOOK_FRAGMENTS``
    and the stable-launcher work-guard sweep already use -- keeps the
    count at one instead of accumulating one entry per path ever
    used."""

    config_dir = tmp_path / "max-a"
    # The interpreter-pinned spelling an earlier candidate installed --
    # and the exact shape the Codex side still uses per session.
    old = ponytail_guard_command(
        "/old/runtime/.venv/bin/python -m "
        "hermes_orchestrator.codex_ponytail_guard hook --review-lane-only"
    )
    launcher = tmp_path / "launcher"
    _install(config_dir, _commands(launcher, review_gate=old))
    assert [entry["command"] for entry in _gate_entries(config_dir)] == [old]

    commands = _commands(launcher)
    new = commands.review_gate
    report = _install(config_dir, commands)

    assert [entry["command"] for entry in _gate_entries(config_dir)] == [new]
    assert REVIEW_GATE_REPORT_KEY in report.retired
    assert REVIEW_GATE_REPORT_KEY in report.repaired
    # The sibling PreToolUse bindings were NOT retired, and the report
    # no longer says they were.
    assert "PreToolUse" not in report.retired
    assert verify_managed_registration(config_dir / "settings.json") == ()


def test_a_second_install_never_ungates_a_profile(tmp_path: Path) -> None:
    """There is no retire path left to run by accident: a plain
    ``hooks-install``, the routine post-upgrade action, can only leave
    the gate in place."""

    config_dir = tmp_path / "max-a"
    commands = _commands(tmp_path / "launcher")
    _install(config_dir, commands)

    _install(config_dir, commands)

    assert len(_gate_entries(config_dir)) == 1


def test_installing_the_gate_preserves_a_foreign_bash_hook(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "max-a"
    config_dir.mkdir()
    foreign = {"type": "command", "command": "/usr/local/bin/notify"}
    (config_dir / "settings.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [foreign]}]}}
        ),
        encoding="utf-8",
    )

    _install(config_dir, _commands(tmp_path / "launcher"))

    bash_hooks = [
        hook
        for entry in _hooks(config_dir)["PreToolUse"]
        if entry.get("matcher") == "Bash"
        for hook in entry["hooks"]
    ]
    assert foreign in bash_hooks
    assert len(_gate_entries(config_dir)) == 1


def test_a_profile_whose_settings_lack_the_gate_is_reported_not_refused(
    tmp_path: Path,
) -> None:
    """A profile that never got the gate -- installed before this
    landed, or hand-edited since -- is a DIAGNOSTIC of
    ``verify_managed_registration``. Nothing here refuses anything."""

    config_dir = tmp_path / "max-a"
    _install(config_dir, _commands(tmp_path / "launcher"))
    _strip_gate(config_dir)

    assert _gate_entries(config_dir) == []
    diagnostics = verify_managed_registration(config_dir / "settings.json")
    assert any("ponytail review gate" in text for text in diagnostics)


@pytest.mark.parametrize("as_json", [False, True])
def test_hooks_verify_names_the_missing_gate_and_its_clearing_command(
    configured_repo: tuple[Path, Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    """``hooks-verify`` is the one command that answers "is this profile
    gated": it prints the managed-registration diagnostics and names
    ``hooks-install`` as the clearing command. Its exit code still
    answers only the Stop-callback count."""

    from hermes_orchestrator import cli

    config_dir = tmp_path / "max-a"
    _install(config_dir, _commands(tmp_path / "launcher"))
    settings_path = config_dir / "settings.json"
    repo_root, state_dir = configured_repo
    argv = [
        "--repo-root",
        str(repo_root),
        "--state-dir",
        str(state_dir),
        "hooks-verify",
        "--settings",
        str(settings_path),
    ]
    if as_json:
        argv.append("--json")

    assert cli.main(argv) == 0
    clean = capsys.readouterr().out
    assert "ponytail review gate" not in clean
    assert "hooks-install" not in clean

    _strip_gate(config_dir)

    assert cli.main(argv) == 0
    gateless = capsys.readouterr().out
    if as_json:
        payload = json.loads(gateless)
        [diagnostic] = payload["managed_diagnostics"]
        assert payload["clearing_command"] == "hooks-install"
    else:
        [diagnostic] = [
            line.removeprefix("managed_diagnostic=")
            for line in gateless.splitlines()
            if line.startswith("managed_diagnostic=")
        ]
        assert "clearing_command=hooks-install" in gateless.splitlines()
    assert "missing ponytail review gate" in diagnostic


# --- the run-time decision: the environment, never the settings file -------


def test_the_installed_command_gates_on_the_lane_variable(
    tmp_path: Path,
) -> None:
    """One command, two layers: a shell test that exits before anything
    else runs, and the same decision again inside the process."""

    gate = "/state/bin/hermes-orchestrator --repo-root /r --state-dir /s review-gate"
    command = review_lane_hook_command(gate)

    assert command.startswith(f'[ "${{{LANE_ROLE_ENV}:-}}" = {REVIEW_LANE_ROLE} ]')
    assert "|| exit 0" in command
    assert command.endswith(f"exec {gate}")
    assert is_review_gate_hook({"type": "command", "command": command})
    # The interpreter-pinned spelling -- what Codex installs per session,
    # and what an early candidate wrote into settings.json -- is
    # recognized too, so an install replaces one with the other instead
    # of leaving two live gates.
    pinned = review_lane_hook_command(
        f"{hook_command('/venv/bin/python')} {REVIEW_LANE_ONLY_FLAG}"
    )
    assert REVIEW_GATE_FRAGMENT in pinned
    assert is_review_gate_hook({"type": "command", "command": pinned})


def test_the_shell_test_in_the_installed_command_decides_the_same_way(
    tmp_path: Path,
) -> None:
    """Run the actual installed command string through a real shell, with
    a gate binary that would fail loudly if it were ever reached, and
    prove the non-review seat never reaches it."""

    loud = tmp_path / "gate-must-not-run"
    loud.write_text(
        "#!/bin/sh\necho REACHED >&2\nexit 9\n", encoding="utf-8"
    )
    loud.chmod(0o755)
    command = review_lane_hook_command(f"{loud} review-gate")

    for env, expected in (
        ({}, 0),
        ({LANE_ROLE_ENV: "development"}, 0),
        ({LANE_ROLE_ENV: REVIEW_LANE_ROLE}, 9),
    ):
        finished = subprocess.run(
            ["/bin/sh", "-c", command],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", **env},
            input="{}",
        )
        assert finished.returncode == expected, (env, finished.stderr)
        assert ("REACHED" in finished.stderr) is (expected == 9)


# --- the guard answering a Claude-shaped PreToolUse payload -----------------
#
# Every one of these runs the REAL entry point the installed command
# runs (``main(['hook', '--review-lane-only'])``) against a real
# ``git init`` repository.


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.email", "reviewer@example.invalid"],
        ["config", "user.name", "Reviewer"],
    ):
        subprocess.run(["git", *args], cwd=workspace, check=True)
    (workspace / "candidate.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=workspace, check=True)
    return workspace


def _payload(command: str, repo: Path) -> dict[str, object]:
    """Claude Code's PreToolUse payload for a Bash tool call."""

    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "commit the fix"},
        "cwd": str(repo),
    }


@pytest.fixture()
def review_seat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process environment that says this seat is the review lane --
    exactly what ``_managed_launch_env`` exports for that lane and what
    a hand-launched Reviewer exports itself."""

    monkeypatch.setenv(LANE_ROLE_ENV, REVIEW_LANE_ROLE)


def test_a_dirty_reviewer_worktree_blocks_the_commit_with_its_clearing_command(
    repo: Path, review_seat: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The one failure state, and it names its own way out."""

    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")

    exit_code = guard_main(
        ["hook", REVIEW_LANE_ONLY_FLAG],
        stdin=json.dumps(_payload("git commit -am fix", repo)),
    )

    assert exit_code == 2
    reason = capsys.readouterr().err
    assert "has not received @ponytail-review" in reason
    assert record_command() in reason


def test_the_installed_review_gate_subcommand_end_to_end(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The entry point the installed hook actually runs:
    ``<launcher> --repo-root R --state-dir S review-gate``, through
    ``cli.main`` with the payload on the real ``sys.stdin``. It needs
    neither a configured repository nor a state database."""

    import io

    from hermes_orchestrator import cli

    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")
    argv = [
        "--repo-root",
        str(tmp_path / "no-such-repo"),
        "--state-dir",
        str(tmp_path / "no-such-state"),
        "review-gate",
    ]
    payload = json.dumps(_payload("git commit -am fix", repo))

    def run(stdin: str) -> int:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        return cli.main(argv)

    monkeypatch.delenv(LANE_ROLE_ENV, raising=False)
    assert run(payload) == 0

    monkeypatch.setenv(LANE_ROLE_ENV, REVIEW_LANE_ROLE)
    capsys.readouterr()
    assert run(payload) == 2
    assert record_command() in capsys.readouterr().err
    # Fail open: a payload the guard cannot parse never blocks.
    assert run("not json {") == 0


def test_recording_the_review_clears_the_block(
    repo: Path, review_seat: None
) -> None:
    """The clearing command is runnable from the reviewer's own cwd --
    the repository root -- and the very next attempt passes."""

    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")
    payload = json.dumps(_payload("git commit -am fix", repo))
    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=payload) == 2

    record_review(repo)

    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=payload) == 0


def test_the_same_payload_is_allowed_instantly_on_any_other_seat(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole non-review path, at the real entry point: the identical
    dirty-worktree payload that blocks a Reviewer is allowed without the
    guard reading stdin or touching the repository at all.

    Proven, not asserted: ``subprocess.run`` -- every git call this
    module makes -- is replaced with a bomb, and the payload is never
    handed over."""

    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")
    payload = json.dumps(_payload("git commit -am fix", repo))

    def _bomb(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"the guard touched git on a non-review seat: {args}")

    monkeypatch.setattr(
        "hermes_orchestrator.codex_ponytail_guard.subprocess.run", _bomb
    )

    monkeypatch.delenv(LANE_ROLE_ENV, raising=False)
    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=payload) == 0
    monkeypatch.setenv(LANE_ROLE_ENV, "development")
    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=payload) == 0
    monkeypatch.setenv(LANE_ROLE_ENV, "harness")
    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=payload) == 0


def test_the_codex_binding_still_gates_without_any_lane_variable(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex binds the guard per THREAD (``session_guard_config``), so
    the bare ``hook`` mode already knows it is the review thread and
    must keep gating exactly as before -- the lane check is the Claude
    seat's, not the guard's."""

    monkeypatch.delenv(LANE_ROLE_ENV, raising=False)
    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")

    assert (
        guard_main(["hook"], stdin=json.dumps(_payload("git commit -am fix", repo)))
        == 2
    )


def test_a_clean_worktree_is_never_blocked(repo: Path, review_seat: None) -> None:
    """The gate is over the Reviewer's OWN uncommitted edits, so a merge
    and push of an already-committed candidate passes untouched."""

    commit = json.dumps(_payload("git commit -am x", repo))
    push = json.dumps(_payload("git push origin main", repo))

    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=commit) == 0
    assert guard_main(["hook", REVIEW_LANE_ONLY_FLAG], stdin=push) == 0


def test_a_non_commit_tool_call_is_never_blocked(
    repo: Path, review_seat: None
) -> None:
    (repo / "candidate.py").write_text("x = 2\n", encoding="utf-8")
    hook = ["hook", REVIEW_LANE_ONLY_FLAG]

    assert guard_main(hook, stdin=json.dumps(_payload("git status", repo))) == 0
    assert guard_main(hook, stdin=json.dumps(_payload("pytest -q", repo))) == 0
    # A tool that carries no command at all (Read, Edit, Agent, ...).
    assert (
        guard_main(
            hook,
            stdin=json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Read",
                    "tool_input": {"file_path": str(repo / "candidate.py")},
                    "cwd": str(repo),
                }
            ),
        )
        == 0
    )
