"""Atomic, matcher-exact Hermes hook installation (INFRA-195,
Sol correction 032cd4a5)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from hermes_orchestrator.hook_install import (
    CMUX_EQUIVALENT_HOOKS,
    MANAGED_AUTO_COMPACT_WINDOW_KEY,
    MANAGED_PREFERRED_NOTIF_CHANNEL,
    CmuxEquivalentHook,
    HookCommandSet,
    HookInstaller,
    effective_hook_registration,
    review_gate_diagnostics,
    stop_conflict_diagnostics,
    verify_managed_registration,
)

COMMANDS = HookCommandSet(
    stop="uv run hermes-orchestrator intake-poll",
    subagent_stop="uv run hermes-orchestrator child-stop",
    child_start="uv run hermes-orchestrator child-start",
)

# INFRA-215: the fourth, optional hook -- PreToolUse on the exact
# "Agent" matcher, running subagent-gate -- that gates every subagent
# launch through the durable packet ledger. Kept as a separate constant
# (rather than folded into COMMANDS) so every test that does not care
# about it keeps exercising the plain three-hook default unchanged.
COMMANDS_WITH_GATE = dataclasses.replace(
    COMMANDS,
    subagent_gate=(
        "uv run hermes-orchestrator subagent-gate --freeze-dir /var/hermes/freezes"
    ),
)

# INFRA-291 Slice B: a managed profile's commands -- `stop` is already
# the caller's `stop-callback` subcommand (never `intake-poll`), and
# `auto_name` folds `--auto-name` onto it to make the composite.
# Reviewer correction (packet 2): every cmux-equivalent non-Stop
# binding now invokes the self-gating `cmux_hook` adapter base command,
# never a raw shell-out to cmux -- required whenever `managed=True`.
MANAGED_COMMANDS = dataclasses.replace(
    COMMANDS_WITH_GATE,
    stop="uv run hermes-orchestrator stop-callback",
    auto_name=True,
    cmux_hook="uv run hermes-orchestrator",
)
MANAGED_STOP_CALLBACK = "uv run hermes-orchestrator stop-callback --auto-name"

# Correction d1dc74cc (INFRA-359 section 7.1 "Resume"): the fifth,
# also-optional hook -- PreToolUse on the exact "SendMessage" matcher,
# running resume-gate -- that gates a Claude Code RESUME through the
# same durable worker ledger the Agent launch boundary uses. Kept
# separate from COMMANDS_WITH_GATE (rather than folded into it) so
# every existing subagent-gate-only test above keeps exercising exactly
# the four-hook shape it always has.
COMMANDS_WITH_RESUME_GATE = dataclasses.replace(
    COMMANDS_WITH_GATE,
    resume_gate="uv run hermes-orchestrator resume-gate",
)

MANAGED_COMMANDS_WITH_RESUME_GATE = dataclasses.replace(
    MANAGED_COMMANDS,
    resume_gate="uv run hermes-orchestrator resume-gate",
)


def managed_installer(profiles: dict[str, Path]) -> HookInstaller:
    return HookInstaller(profiles=profiles, commands=MANAGED_COMMANDS, managed=True)


def installer(profiles: dict[str, Path]) -> HookInstaller:
    return HookInstaller(profiles=profiles, commands=COMMANDS)


def read_settings(config_dir: Path) -> dict[str, object]:
    return json.loads(
        (config_dir / "settings.json").read_text(encoding="utf-8")
    )


def bindings_for(
    settings: dict[str, object], event: str
) -> list[tuple[str, str]]:
    return [
        (entry.get("matcher"), hook["command"])
        for entry in settings.get("hooks", {}).get(event, [])
        for hook in entry.get("hooks", [])
        if hook.get("type") == "command"
    ]


def test_a_fresh_profile_with_no_gate_command_gets_only_three_bindings(
    tmp_path: Path,
) -> None:
    """``subagent_gate`` defaults to ``None``: a caller that has not
    wired a real gate command (it needs a ``--freeze-dir``, unlike the
    other three) keeps installing exactly the prior three hooks."""

    config_dir = tmp_path / "max-a"
    config_dir.mkdir()

    [report] = installer({"max-a": config_dir}).install()

    assert report.installed == ("Stop", "SubagentStop", "SubagentStart")
    assert report.repaired == ()
    settings = read_settings(config_dir)
    assert bindings_for(settings, "Stop") == [("*", COMMANDS.stop)]
    assert bindings_for(settings, "SubagentStop") == [
        ("*", COMMANDS.subagent_stop)
    ]
    assert bindings_for(settings, "SubagentStart") == [
        ("*", COMMANDS.child_start)
    ]
    assert "PreToolUse" not in settings.get("hooks", {})


def test_a_fresh_profile_gets_all_four_exact_bindings(
    tmp_path: Path,
) -> None:
    """INFRA-215: with a real gate command wired, a fresh classic
    profile installs all four hooks -- including the PreToolUse hook,
    matched exactly on ``Agent``, that runs ``subagent-gate``. Without
    it, classic seats never reach ``PacketAdmission.admit`` and packets
    never leave ``planned`` -- the observed live six-child cap
    failure."""

    config_dir = tmp_path / "max-a4"
    config_dir.mkdir()

    [report] = HookInstaller(
        profiles={"max-a4": config_dir}, commands=COMMANDS_WITH_GATE
    ).install()

    assert report.installed == (
        "Stop",
        "SubagentStop",
        "SubagentStart",
        "PreToolUse",
    )
    assert report.repaired == ()
    settings = read_settings(config_dir)
    assert bindings_for(settings, "Stop") == [("*", COMMANDS_WITH_GATE.stop)]
    assert bindings_for(settings, "SubagentStop") == [
        ("*", COMMANDS_WITH_GATE.subagent_stop)
    ]
    assert bindings_for(settings, "SubagentStart") == [
        ("*", COMMANDS_WITH_GATE.child_start)
    ]
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_GATE.subagent_gate)
    ]


def test_the_subagent_gate_hook_reinstalls_idempotently(
    tmp_path: Path,
) -> None:
    """A second install with the same gate command changes nothing and
    never duplicates the PreToolUse binding."""

    config_dir = tmp_path / "max-a5"
    config_dir.mkdir()
    gated_installer = HookInstaller(
        profiles={"max-a5": config_dir}, commands=COMMANDS_WITH_GATE
    )

    first = gated_installer.install()[0]
    second = gated_installer.install()[0]

    assert first.changed
    assert not second.changed
    settings = read_settings(config_dir)
    for event in ("Stop", "SubagentStop", "SubagentStart", "PreToolUse"):
        assert len(bindings_for(settings, event)) == 1
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_GATE.subagent_gate)
    ]


def test_installer_installs_no_work_guard_hook(
    tmp_path: Path,
) -> None:
    """INFRA-245: the work-guard hook was removed. A fresh classic
    profile installs no hook command containing ``work-guard``, and the
    only PreToolUse entry is the Agent subagent-gate."""

    config_dir = tmp_path / "max-a9"
    config_dir.mkdir()

    HookInstaller(
        profiles={"max-a9": config_dir}, commands=COMMANDS_WITH_GATE
    ).install()

    settings = read_settings(config_dir)
    for hooks in settings.get("hooks", {}).values():
        for entry in hooks:
            for hook in entry["hooks"]:
                assert "work-guard" not in hook["command"]
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_GATE.subagent_gate)
    ]


def test_a_command_under_the_wrong_event_or_matcher_is_repaired(
    tmp_path: Path,
) -> None:
    """A Hermes command parked under another event (a stale child-start
    on PreToolUse) or another matcher does not satisfy the
    requirement: it is moved into the one exact home binding."""

    config_dir = tmp_path / "max-b"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Agent",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": COMMANDS.child_start,
                                },
                                {
                                    "type": "command",
                                    "command": "/usr/local/bin/audit.sh",
                                },
                            ],
                        }
                    ],
                    "Stop": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {"type": "command", "command": COMMANDS.stop}
                            ],
                        }
                    ],
                    "SubagentStop": [
                        {
                            "matcher": "Agent",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": COMMANDS.subagent_stop,
                                }
                            ],
                        }
                    ],
                }
            }
        )
    )

    [report] = installer({"max-b": config_dir}).install()

    assert sorted(report.repaired) == [
        "Stop",
        "SubagentStart",
        "SubagentStop",
    ]
    settings = read_settings(config_dir)
    # The foreign PreToolUse hook survives; the stale Hermes one is gone.
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", "/usr/local/bin/audit.sh"),
    ]
    assert bindings_for(settings, "SubagentStart") == [
        ("*", COMMANDS.child_start)
    ]
    assert bindings_for(settings, "Stop") == [("*", COMMANDS.stop)]
    assert bindings_for(settings, "SubagentStop") == [
        ("*", COMMANDS.subagent_stop)
    ]


def test_duplicates_and_misplacements_collapse_to_one_binding(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "max-c"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "SubagentStop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": COMMANDS.subagent_stop,
                                },
                                {
                                    "type": "command",
                                    "command": COMMANDS.subagent_stop,
                                },
                            ],
                        },
                        {
                            "matcher": "Agent",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": COMMANDS.subagent_stop,
                                }
                            ],
                        },
                    ]
                }
            }
        )
    )

    [report] = installer({"max-c": config_dir}).install()

    assert "SubagentStop" in report.repaired
    settings = read_settings(config_dir)
    assert bindings_for(settings, "SubagentStop") == [
        ("*", COMMANDS.subagent_stop)
    ]


def test_interrupted_replacement_leaves_the_original_parseable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "max-d"
    config_dir.mkdir()
    original = {"theme": "auto", "hooks": {}}
    (config_dir / "settings.json").write_text(json.dumps(original))

    import os as os_module

    def refuse_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError("interrupted during replacement")

    monkeypatch.setattr(
        "hermes_orchestrator.hook_install.os.replace", refuse_replace
    )
    with pytest.raises(OSError, match="interrupted"):
        installer({"max-d": config_dir}).install()
    monkeypatch.undo()

    # The original file is byte-complete and parseable, and no
    # temporary residue was published in its place.
    assert read_settings(config_dir) == original
    assert os_module.listdir(config_dir) == ["settings.json"]

    def refuse_write(*_args: object, **_kwargs: object) -> int:
        raise OSError("interrupted before replacement")

    monkeypatch.setattr(
        "hermes_orchestrator.hook_install.os.write", refuse_write
    )
    with pytest.raises(OSError, match="before replacement"):
        installer({"max-d": config_dir}).install()
    monkeypatch.undo()
    assert read_settings(config_dir) == original


def test_atomic_replacement_preserves_permissions_and_foreign_hooks(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "max-e"
    config_dir.mkdir()
    path = config_dir / "settings.json"
    path.write_text(
        json.dumps(
            {
                "theme": "auto",
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/usr/local/bin/presentation.sh",
                                }
                            ],
                        }
                    ]
                },
            }
        )
    )
    path.chmod(0o600)

    first = installer({"max-e": config_dir}).install()
    second = installer({"max-e": config_dir}).install()

    assert first[0].changed
    assert not second[0].changed
    assert (path.stat().st_mode & 0o777) == 0o600
    settings = read_settings(config_dir)
    assert settings["theme"] == "auto"
    assert bindings_for(settings, "Stop") == [
        ("*", "/usr/local/bin/presentation.sh"),
        ("*", COMMANDS.stop),
    ]


def test_a_legacy_shim_entry_is_retired_without_touching_neighbours(
    tmp_path: Path,
) -> None:
    """INFRA-204: the superseded ``.hermes/intake-poll-hook.sh`` entry
    is removed wherever a profile still references it — under our own
    events and under foreign ones — while every unrelated hook in the
    same profile (including one sharing the very same entry) survives,
    and exactly one hook per event remains."""

    config_dir = tmp_path / "max-g"
    config_dir.mkdir()
    legacy = "/Users/someone/.hermes/intake-poll-hook.sh"
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {"type": "command", "command": legacy}
                            ],
                        }
                    ],
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f"bash {legacy}",
                                },
                                {
                                    "type": "command",
                                    "command": "/usr/local/bin/audit.sh",
                                },
                            ],
                        }
                    ],
                    "Notification": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {"type": "command", "command": legacy}
                            ],
                        }
                    ],
                }
            }
        )
    )

    [report] = installer({"max-g": config_dir}).install()

    assert sorted(report.retired) == ["Notification", "PreToolUse", "Stop"]
    assert report.changed
    settings = read_settings(config_dir)
    # The unrelated hook that shared the legacy entry survives intact.
    assert bindings_for(settings, "PreToolUse") == [
        ("Bash", "/usr/local/bin/audit.sh"),
    ]
    # Nothing anywhere still references the retired shim.
    everything = [
        command
        for event in settings["hooks"]
        for _matcher, command in bindings_for(settings, event)
    ]
    assert not [c for c in everything if "intake-poll-hook.sh" in c]
    # Exactly one canonical hook per event, and the event whose only
    # content was the shim is gone rather than left empty.
    assert bindings_for(settings, "Stop") == [("*", COMMANDS.stop)]
    assert bindings_for(settings, "SubagentStop") == [
        ("*", COMMANDS.subagent_stop)
    ]
    assert bindings_for(settings, "SubagentStart") == [
        ("*", COMMANDS.child_start)
    ]
    assert "Notification" not in settings["hooks"]
    for event in settings["hooks"]:
        assert len(bindings_for(settings, event)) == 1

    # A second run finds nothing left to retire.
    [again] = installer({"max-g": config_dir}).install()
    assert not again.changed


def test_installer_retires_an_installed_work_guard_binding(
    tmp_path: Path,
) -> None:
    """INFRA-245 Sol correction: an upgrade that drops ``work_guard``
    from ``_HOOK_SPECS`` must still retire an already-installed
    stable-launcher work-guard PreToolUse binding -- ``_is_legacy_hook``
    only ever recognized the old intake shim, so this exact obsolete
    binding survived past the upgrade even though its CLI/module is
    gone. Seed that exact binding alongside the Agent subagent-gate
    entry and an unrelated foreign hook whose command merely mentions
    ``my-work-guard-tool``; only the Hermes work-guard hook is
    removed."""

    config_dir = tmp_path / "max-h"
    config_dir.mkdir()
    work_guard_command = (
        "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
        "--state-dir /state work-guard"
    )
    # The configured launcher must be the exact same absolute path as
    # the seeded obsolete hook's argv[0] for retirement to be able to
    # identify it -- there is no shape-only fallback.
    absolute_commands = dataclasses.replace(
        COMMANDS_WITH_GATE,
        stop=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state intake-poll"
        ),
        subagent_stop=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state child-stop"
        ),
        child_start=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state child-start"
        ),
        subagent_gate=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state subagent-gate --freeze-dir /var/hermes/freezes"
        ),
    )
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Read|Grep|Glob",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": work_guard_command,
                                },
                                {
                                    "type": "command",
                                    "command": (
                                        "/usr/local/bin/my-work-guard-tool"
                                    ),
                                },
                            ],
                        },
                        {
                            "matcher": "Agent",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": absolute_commands.subagent_gate,
                                }
                            ],
                        },
                    ]
                }
            }
        )
    )

    gated_installer = HookInstaller(
        profiles={"max-h": config_dir}, commands=absolute_commands
    )
    [report] = gated_installer.install()

    assert report.changed
    assert "PreToolUse" in report.retired
    settings = read_settings(config_dir)
    everything = [
        command for _matcher, command in bindings_for(settings, "PreToolUse")
    ]
    assert work_guard_command not in everything
    assert "/usr/local/bin/my-work-guard-tool" in everything
    assert absolute_commands.subagent_gate in everything
    assert bindings_for(settings, "PreToolUse") == [
        ("Bash|Read|Grep|Glob", "/usr/local/bin/my-work-guard-tool"),
        ("Agent", absolute_commands.subagent_gate),
    ]

    [again] = gated_installer.install()
    assert not again.changed


def test_installer_ignores_a_foreign_hook_ending_in_work_guard_without_our_launcher(
    tmp_path: Path,
) -> None:
    """A hook whose command ends in the literal token ``work-guard``
    but never invokes our launcher is a foreign hook, not our obsolete
    binding, and must survive untouched -- matching by a bare
    ``work-guard`` substring would wrongly retire it."""

    config_dir = tmp_path / "max-i"
    config_dir.mkdir()
    foreign_command = "/usr/local/bin/some-other-tool --mode work-guard"
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Read|Grep|Glob",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": foreign_command,
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )

    [report] = installer({"max-i": config_dir}).install()

    settings = read_settings(config_dir)
    everything = [
        command for _matcher, command in bindings_for(settings, "PreToolUse")
    ]
    assert foreign_command in everything
    assert "PreToolUse" not in report.retired


def test_installer_preserves_a_foreign_executable_named_like_the_launcher(
    tmp_path: Path,
) -> None:
    """A foreign executable whose *name* merely contains
    ``hermes-orchestrator`` and ends with ``work-guard`` -- but is not
    our exact launcher -- must survive untouched. A whole-command
    substring match on ``/bin/hermes-orchestrator`` would wrongly
    retire this: the executable token is
    ``hermes-orchestrator-wrapper``, not ``hermes-orchestrator``."""

    config_dir = tmp_path / "max-j"
    config_dir.mkdir()
    wrapper_command = "/usr/local/bin/hermes-orchestrator-wrapper --mode work-guard"
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Read|Grep|Glob",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": wrapper_command,
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )

    [report] = installer({"max-j": config_dir}).install()

    settings = read_settings(config_dir)
    everything = [
        command for _matcher, command in bindings_for(settings, "PreToolUse")
    ]
    assert wrapper_command in everything
    assert "PreToolUse" not in report.retired


def test_installer_preserves_a_foreign_command_carrying_the_launcher_path_as_an_argument(  # noqa: E501
    tmp_path: Path,
) -> None:
    """A foreign command whose executable is something else entirely,
    but which happens to carry our stable launcher path as a later
    *argument*, must survive untouched -- only the executable token
    (``argv[0]``), never a later argument, may identify our launcher."""

    config_dir = tmp_path / "max-k"
    config_dir.mkdir()
    carrying_command = (
        "/usr/bin/env some-tool "
        "/Users/x/.local/share/hermes-orchestrator/bin/hermes-orchestrator "
        "work-guard"
    )
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Read|Grep|Glob",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": carrying_command,
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )

    [report] = installer({"max-k": config_dir}).install()

    settings = read_settings(config_dir)
    everything = [
        command for _matcher, command in bindings_for(settings, "PreToolUse")
    ]
    assert carrying_command in everything
    assert "PreToolUse" not in report.retired


def test_installer_preserves_a_foreign_bin_hermes_orchestrator_work_guard_hook(
    tmp_path: Path,
) -> None:
    """A foreign work-guard hook shaped exactly like the stable
    launcher -- an absolute path whose basename is
    ``hermes-orchestrator`` and whose parent directory's basename is
    ``bin`` -- but under a different absolute path than the *actually
    configured* launcher, must survive untouched. Sol correction:
    matching by path shape rather than the exact configured launcher
    identity wrongly retired this."""

    config_dir = tmp_path / "max-l"
    config_dir.mkdir()
    foreign_command = (
        "/foreign/bin/hermes-orchestrator --repo-root r --state-dir s "
        "work-guard"
    )
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Read|Grep|Glob",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": foreign_command,
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )

    absolute_commands = dataclasses.replace(
        COMMANDS,
        stop=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state intake-poll"
        ),
        subagent_stop=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state child-stop"
        ),
        child_start=(
            "/opt/stable/bin/hermes-orchestrator --repo-root /repo "
            "--state-dir /state child-start"
        ),
    )
    installer_with_launcher = HookInstaller(
        profiles={"max-l": config_dir}, commands=absolute_commands
    )
    [report] = installer_with_launcher.install()

    settings = read_settings(config_dir)
    everything = [
        command for _matcher, command in bindings_for(settings, "PreToolUse")
    ]
    assert foreign_command in everything
    assert "PreToolUse" not in report.retired


def test_installer_retires_nothing_when_no_launcher_can_be_inferred(
    tmp_path: Path,
) -> None:
    """When the configured commands' ``argv[0]`` is not an absolute
    path (test-fixture-shaped ``uv run hermes-orchestrator ...``
    commands), no launcher can be inferred, so the installer must fail
    closed and retire nothing -- even a hook that looks exactly like
    our historically-installed stable-launcher binding."""

    config_dir = tmp_path / "max-m"
    config_dir.mkdir()
    seeded_command = (
        "/Users/x/.local/share/hermes-orchestrator/bin/hermes-orchestrator "
        "--repo-root /repo --state-dir /state work-guard"
    )
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash|Read|Grep|Glob",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": seeded_command,
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )

    [report] = installer({"max-m": config_dir}).install()

    settings = read_settings(config_dir)
    everything = [
        command for _matcher, command in bindings_for(settings, "PreToolUse")
    ]
    assert seeded_command in everything
    assert "PreToolUse" not in report.retired


def test_a_missing_settings_file_is_created_privately(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "max-f"

    [report] = installer({"max-f": config_dir}).install()

    assert report.changed
    path = config_dir / "settings.json"
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600


# --------------------------------------------------------------------
# INFRA-291 Slice B: managed profiles.
# --------------------------------------------------------------------


def test_managed_settings_register_exactly_one_stop_callback(
    tmp_path: Path,
) -> None:
    """A managed install's Stop event carries exactly the composite
    ``stop-callback --auto-name`` command -- never the classic
    ``intake-poll`` shape, and never more than one binding."""

    config_dir = tmp_path / "managed-a"
    config_dir.mkdir()

    [report] = managed_installer({"managed-a": config_dir}).install()

    settings_path = config_dir / "settings.json"
    registration = effective_hook_registration(settings_path)
    assert registration.stop_callbacks == (MANAGED_STOP_CALLBACK,)
    assert len(registration.stop_callbacks) == 1
    assert bindings_for(read_settings(config_dir), "Stop") == [
        ("*", MANAGED_STOP_CALLBACK)
    ]
    assert "Stop" in report.installed


def test_managed_settings_omit_auto_name_when_not_requested(
    tmp_path: Path,
) -> None:
    """``auto_name=False`` (the default): the Stop callback is the bare
    ``stop-callback`` command, with no ``--auto-name`` appended."""

    config_dir = tmp_path / "managed-no-auto-name"
    config_dir.mkdir()
    commands = dataclasses.replace(MANAGED_COMMANDS, auto_name=False)

    HookInstaller(
        profiles={"managed-no-auto-name": config_dir},
        commands=commands,
        managed=True,
    ).install()

    registration = effective_hook_registration(config_dir / "settings.json")
    assert registration.stop_callbacks == ("uv run hermes-orchestrator stop-callback",)


def test_managed_settings_install_every_cmux_equivalent_hook(
    tmp_path: Path,
) -> None:
    """Every non-Stop lifecycle hook cmux's wrapper would otherwise
    have injected is present under its exact event, matcher, timeout,
    and async flag -- verbatim from ``CMUX_EQUIVALENT_HOOKS``."""

    config_dir = tmp_path / "managed-b"
    config_dir.mkdir()

    managed_installer({"managed-b": config_dir}).install()

    settings = read_settings(config_dir)
    for cmux_hook in CMUX_EQUIVALENT_HOOKS:
        entries = settings["hooks"][cmux_hook.event]
        [entry] = [e for e in entries if e["matcher"] == cmux_hook.matcher]
        expected_command = cmux_hook.command(MANAGED_COMMANDS.cmux_hook)
        [hook] = [
            h for h in entry["hooks"] if h.get("command") == expected_command
        ]
        assert hook["timeout"] == cmux_hook.timeout
        assert bool(hook.get("async", False)) == cmux_hook.is_async
    # Harness's own SubagentStop/SubagentStart/PreToolUse-Agent bindings
    # are untouched by the cmux additions -- both SubagentStop entries
    # (Harness's child-stop and cmux's feed) coexist under different
    # matchers.
    assert bindings_for(settings, "SubagentStop") == [
        ("*", MANAGED_COMMANDS.subagent_stop),
        (
            "",
            f"{MANAGED_COMMANDS.cmux_hook} cmux-hook --timeout 10 "
            "feed --source claude",
        ),
    ]
    assert (
        f"{MANAGED_COMMANDS.cmux_hook} cmux-hook --timeout 10 "
        "feed --source claude"
        == CmuxEquivalentHook(
            "SubagentStop", "", ("feed", "--source", "claude"), 10, True
        ).command(MANAGED_COMMANDS.cmux_hook)
    )
    assert ("Agent", MANAGED_COMMANDS.subagent_gate) in bindings_for(
        settings, "PreToolUse"
    )


def test_managed_settings_set_preferred_notif_channel(tmp_path: Path) -> None:
    config_dir = tmp_path / "managed-c"
    config_dir.mkdir()

    [report] = managed_installer({"managed-c": config_dir}).install()

    settings = read_settings(config_dir)
    assert settings["preferredNotifChannel"] == MANAGED_PREFERRED_NOTIF_CHANNEL
    assert "preferredNotifChannel" in report.installed


def test_managed_install_is_idempotent(tmp_path: Path) -> None:
    config_dir = tmp_path / "managed-d"
    config_dir.mkdir()
    installer = managed_installer({"managed-d": config_dir})

    first = installer.install()[0]
    before = read_settings(config_dir)
    second = installer.install()[0]
    after = read_settings(config_dir)

    assert first.changed
    assert not second.changed
    assert before == after
    assert verify_managed_registration(config_dir / "settings.json") == ()


def test_managed_install_retires_the_legacy_direct_intake_poll_stop_entry(
    tmp_path: Path,
) -> None:
    """A profile previously installed as classic (or by an older
    managed run) carries the direct ``... intake-poll`` Stop command --
    migrating it to managed retires that exact binding and installs
    the composite in its place, wherever it sat."""

    config_dir = tmp_path / "managed-e"
    config_dir.mkdir()
    legacy_stop = "uv run hermes-orchestrator intake-poll"
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": legacy_stop}],
                        }
                    ]
                }
            }
        )
    )

    [report] = managed_installer({"managed-e": config_dir}).install()

    assert "Stop" in report.retired
    settings = read_settings(config_dir)
    assert bindings_for(settings, "Stop") == [("*", MANAGED_STOP_CALLBACK)]
    everything = [
        command
        for event in settings["hooks"]
        for _matcher, command in bindings_for(settings, event)
    ]
    assert legacy_stop not in everything


def test_managed_install_preserves_unrelated_user_hooks(tmp_path: Path) -> None:
    """A user's own foreign hooks -- sharing an event with a Harness or
    cmux-equivalent binding, or under an event Harness never touches --
    survive a managed install untouched."""

    config_dir = tmp_path / "managed-f"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "theme": "auto",
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/usr/local/bin/my-stop.sh",
                                }
                            ],
                        }
                    ],
                    "SessionStart": [
                        {
                            "matcher": "",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/usr/local/bin/my-session-start.sh",
                                }
                            ],
                        }
                    ],
                    "UserDefinedEvent": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {"type": "command", "command": "/usr/local/bin/x.sh"}
                            ],
                        }
                    ],
                },
            }
        )
    )

    managed_installer({"managed-f": config_dir}).install()

    settings = read_settings(config_dir)
    assert settings["theme"] == "auto"
    assert ("*", "/usr/local/bin/my-stop.sh") in bindings_for(settings, "Stop")
    assert ("", "/usr/local/bin/my-session-start.sh") in bindings_for(
        settings, "SessionStart"
    )
    assert bindings_for(settings, "UserDefinedEvent") == [
        ("*", "/usr/local/bin/x.sh")
    ]


def test_verify_managed_registration_flags_zero_stop_callbacks(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "managed-g"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(json.dumps({"hooks": {}}))

    diagnostics = verify_managed_registration(config_dir / "settings.json")

    assert len(diagnostics) >= 1
    assert any("found 0" in message for message in diagnostics)


def test_verify_managed_registration_flags_two_stop_callbacks(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "managed-h"
    config_dir.mkdir()
    managed_installer({"managed-h": config_dir}).install()
    settings = read_settings(config_dir)
    settings["hooks"]["Stop"][0]["hooks"].append(
        {"type": "command", "command": "/usr/local/bin/second-stop.sh"}
    )
    (config_dir / "settings.json").write_text(json.dumps(settings))

    diagnostics = verify_managed_registration(config_dir / "settings.json")

    assert any("found 2" in message for message in diagnostics)


def test_verify_managed_registration_flags_a_missing_non_stop_hook(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "managed-i"
    config_dir.mkdir()
    managed_installer({"managed-i": config_dir}).install()
    settings = read_settings(config_dir)
    del settings["hooks"]["SessionStart"]
    (config_dir / "settings.json").write_text(json.dumps(settings))

    diagnostics = verify_managed_registration(config_dir / "settings.json")

    assert any(
        "missing cmux-equivalent hook: SessionStart" in message
        for message in diagnostics
    )


def test_verify_managed_registration_is_clean_after_a_fresh_managed_install(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "managed-j"
    config_dir.mkdir()

    managed_installer({"managed-j": config_dir}).install()

    assert verify_managed_registration(config_dir / "settings.json") == ()


# --------------------------------------------------------------------
# Reviewer correction (packet 2): managed scoping; every Stop hook type
# counted.
# --------------------------------------------------------------------


def test_verify_managed_registration_counts_a_foreign_prompt_stop_hook(
    tmp_path: Path,
) -> None:
    """A pre-existing foreign ``prompt``-type Stop hook is NOT a
    command hook, so a naive command-only count would miss it entirely
    and report a false-clean diagnostic even though the effective Stop
    registration actually carries two entries."""

    config_dir = tmp_path / "managed-prompt"
    config_dir.mkdir()
    managed_installer({"managed-prompt": config_dir}).install()
    settings = read_settings(config_dir)
    settings["hooks"]["Stop"][0]["hooks"].append(
        {"type": "prompt", "prompt": "Ask the operator before stopping."}
    )
    (config_dir / "settings.json").write_text(json.dumps(settings))

    registration = effective_hook_registration(config_dir / "settings.json")
    diagnostics = verify_managed_registration(config_dir / "settings.json")

    assert len(registration.stop_callbacks) == 2
    assert any("found 2" in message for message in diagnostics)
    assert any("prompt" in message for message in diagnostics)


def test_verify_managed_registration_counts_a_foreign_agent_stop_hook(
    tmp_path: Path,
) -> None:
    """Same as the prompt case, for the ``agent`` hook type."""

    config_dir = tmp_path / "managed-agent"
    config_dir.mkdir()
    managed_installer({"managed-agent": config_dir}).install()
    settings = read_settings(config_dir)
    settings["hooks"]["Stop"][0]["hooks"].append(
        {"type": "agent", "agent": "safety-reviewer"}
    )
    (config_dir / "settings.json").write_text(json.dumps(settings))

    registration = effective_hook_registration(config_dir / "settings.json")
    diagnostics = verify_managed_registration(config_dir / "settings.json")

    assert len(registration.stop_callbacks) == 2
    assert any("found 2" in message for message in diagnostics)


def test_stop_conflict_diagnostics_flags_a_lone_foreign_stop_hook(
    tmp_path: Path,
) -> None:
    """A settings.json seeded with only a foreign, non-owned Stop hook
    (never installed through this module) is a conflict on its own --
    not our composite, so ``stop_conflict_diagnostics`` -- the check
    ``hooks-install`` fails closed on -- is non-empty even though the
    naive "exactly one entry" count alone would look clean."""

    config_dir = tmp_path / "managed-foreign-only"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/usr/local/bin/my-stop.sh",
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )

    diagnostics = stop_conflict_diagnostics(config_dir / "settings.json")

    assert diagnostics
    assert any("does not invoke stop-callback" in message for message in diagnostics)


def test_stop_conflict_diagnostics_clean_after_a_fresh_managed_install(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "managed-clean"
    config_dir.mkdir()

    managed_installer({"managed-clean": config_dir}).install()

    assert stop_conflict_diagnostics(config_dir / "settings.json") == ()


def test_auto_name_off_on_off_leaves_exactly_one_owned_stop_callback(
    tmp_path: Path,
) -> None:
    """Reviewer correction (packet 2): an auto-name off -> on -> off
    cycle, each pass a repeated ``hooks-install``, must never leave two
    owned composite variants stacked under Stop -- the stale
    ``--auto-name`` (or bare) command from an earlier pass is retired
    before today's canonical one is written."""

    config_dir = tmp_path / "managed-toggle"
    config_dir.mkdir()

    off_commands = dataclasses.replace(MANAGED_COMMANDS, auto_name=False)
    on_commands = dataclasses.replace(MANAGED_COMMANDS, auto_name=True)

    HookInstaller(
        profiles={"managed-toggle": config_dir}, commands=off_commands, managed=True
    ).install()
    HookInstaller(
        profiles={"managed-toggle": config_dir}, commands=on_commands, managed=True
    ).install()
    HookInstaller(
        profiles={"managed-toggle": config_dir}, commands=off_commands, managed=True
    ).install()

    settings = read_settings(config_dir)
    assert bindings_for(settings, "Stop") == [("*", off_commands.stop)]
    assert verify_managed_registration(config_dir / "settings.json") == ()


def test_auto_name_toggle_from_stale_table_and_toggle_both_retire(
    tmp_path: Path,
) -> None:
    """A profile carrying BOTH a superseded cmux-equivalent binding
    (from an older table) AND a stale auto-name Stop variant is healed
    to the exact current shape by one install."""

    config_dir = tmp_path / "managed-stale-both"
    config_dir.mkdir()
    HookInstaller(
        profiles={"managed-stale-both": config_dir},
        commands=dataclasses.replace(MANAGED_COMMANDS, auto_name=False),
        managed=True,
    ).install()
    settings = read_settings(config_dir)
    # Simulate a stale auto-name variant left by an older run.
    settings["hooks"]["Stop"][0]["hooks"][0] = {
        "type": "command",
        "command": f"{MANAGED_COMMANDS.stop} --auto-name",
    }
    (config_dir / "settings.json").write_text(json.dumps(settings))

    [report] = HookInstaller(
        profiles={"managed-stale-both": config_dir},
        commands=dataclasses.replace(MANAGED_COMMANDS, auto_name=False),
        managed=True,
    ).install()

    assert "Stop" in report.retired
    settings = read_settings(config_dir)
    assert bindings_for(settings, "Stop") == [
        ("*", "uv run hermes-orchestrator stop-callback")
    ]


def test_managed_installer_refuses_without_a_cmux_hook_base(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cmux_hook"):
        HookInstaller(
            profiles={"x": tmp_path},
            commands=dataclasses.replace(MANAGED_COMMANDS, cmux_hook=None),
            managed=True,
        )


def _raw_cmux_command(*args: str) -> str:
    """The exact verbatim raw invocation the PREVIOUS managed
    candidate shape (before the self-gating ``cmux-hook`` adapter
    existed) wrote directly, reconstructed from the SAME public
    ``CmuxEquivalentHook.args`` tuples the current adapter-based table
    uses -- so this test can never silently drift from the real
    shape."""

    return " ".join(('"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}"', "hooks", *args))


def test_managed_install_upgrades_the_previous_raw_cmux_candidate_shape(
    tmp_path: Path,
) -> None:
    """Reviewer correction (5c86b7d6 packet 2): a profile installed
    under the PREVIOUS managed candidate shape -- before the
    self-gating ``cmux-hook`` adapter existed -- wrote the nine
    non-Stop cmux-equivalent bindings AND cmux's own three separate
    Stop hooks (stop/feed/auto-name) as raw
    ``"${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}" hooks ...`` invocations.
    Upgrading it to today's adapter/composite shape must retire every
    one of those twelve raw bindings -- never leaving a stale raw hook
    running ALONGSIDE its new adapter replacement (a duplicate
    lifecycle effect) -- and ``verify_managed_registration`` must then
    report the upgraded shape clean, never an empty-but-wrong
    diagnostic over a hidden duplicate."""

    config_dir = tmp_path / "managed-raw-upgrade"
    config_dir.mkdir()

    raw_hooks: dict[str, list[dict[str, object]]] = {}
    for cmux_hook in CMUX_EQUIVALENT_HOOKS:
        entry: dict[str, object] = {
            "matcher": cmux_hook.matcher,
            "hooks": [
                {
                    "type": "command",
                    "command": _raw_cmux_command(*cmux_hook.args),
                    "timeout": cmux_hook.timeout,
                    **({"async": True} if cmux_hook.is_async else {}),
                }
            ],
        }
        raw_hooks.setdefault(cmux_hook.event, []).append(entry)
    raw_hooks["Stop"] = [
        {
            "matcher": "",
            "hooks": [
                {
                    "type": "command",
                    "command": _raw_cmux_command("claude", "stop"),
                    "timeout": 10,
                }
            ],
        },
        {
            "matcher": "",
            "hooks": [
                {
                    "type": "command",
                    "command": _raw_cmux_command("feed", "--source", "claude"),
                    "timeout": 10,
                    "async": True,
                }
            ],
        },
        {
            "matcher": "",
            "hooks": [
                {
                    "type": "command",
                    "command": _raw_cmux_command("claude", "auto-name"),
                    "timeout": 10,
                    "async": True,
                }
            ],
        },
    ]
    (config_dir / "settings.json").write_text(json.dumps({"hooks": raw_hooks}))

    [report] = managed_installer({"managed-raw-upgrade": config_dir}).install()

    settings = read_settings(config_dir)
    cmux_hook_base = MANAGED_COMMANDS.cmux_hook
    assert cmux_hook_base is not None
    for cmux_hook in CMUX_EQUIVALENT_HOOKS:
        bindings = bindings_for(settings, cmux_hook.event)
        raw_command = _raw_cmux_command(*cmux_hook.args)
        assert raw_command not in [command for _matcher, command in bindings]
        adapter_commands = [
            command
            for matcher, command in bindings
            if matcher == cmux_hook.matcher
            and command.startswith(f"{cmux_hook_base} cmux-hook")
        ]
        # Exactly once: never the stale raw hook AND the new adapter
        # both firing for the same lifecycle event.
        assert adapter_commands == [cmux_hook.command(cmux_hook_base)]
    stop_bindings = bindings_for(settings, "Stop")
    assert stop_bindings == [("*", MANAGED_STOP_CALLBACK)]
    assert "Stop" in report.retired
    assert verify_managed_registration(config_dir / "settings.json") == ()


def test_foreign_tool_naming_stop_callback_as_an_argument_is_preserved_and_flagged(
    tmp_path: Path,
) -> None:
    """Reviewer correction (5c86b7d6 packet 2): ownership of an owned
    ``stop-callback`` Stop variant requires the command to START WITH
    the caller's own launcher identity -- a foreign command that
    merely carries ``stop-callback`` as one argument among others (not
    our own launcher, not our own subcommand shape) must never be
    treated as ours. It survives a managed install byte-for-byte, and
    the resulting Stop conflict (two Stop hooks where exactly one
    composite is expected) is reported by
    ``verify_managed_registration``, never silently resolved by
    deleting the foreign command."""

    config_dir = tmp_path / "managed-foreign-stop-callback"
    config_dir.mkdir()
    foreign_command = "/foreign/tool stop-callback"
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {"type": "command", "command": foreign_command}
                            ],
                        }
                    ]
                }
            }
        )
    )

    [report] = managed_installer(
        {"managed-foreign-stop-callback": config_dir}
    ).install()

    settings = read_settings(config_dir)
    stop_bindings = bindings_for(settings, "Stop")
    assert ("*", foreign_command) in stop_bindings
    assert ("*", MANAGED_STOP_CALLBACK) in stop_bindings
    assert len(stop_bindings) == 2
    assert "Stop" not in report.retired

    diagnostics = verify_managed_registration(config_dir / "settings.json")
    assert diagnostics
    assert any("expected exactly one Stop callback" in d for d in diagnostics)


def test_permission_request_adapter_command_carries_its_125s_timeout() -> None:
    """Reviewer correction (packet 2c): the adapter must not impose its
    own fixed internal deadline -- ``PermissionRequest``'s 125s
    registered timeout is passed straight through as ``--timeout 125``
    in the installed command, never silently truncated to a shared
    constant like the other events' shorter timeouts."""

    [permission_request] = [
        hook for hook in CMUX_EQUIVALENT_HOOKS if hook.event == "PermissionRequest"
    ]
    assert permission_request.timeout == 125
    command = permission_request.command("uv run hermes-orchestrator")
    assert command == (
        "uv run hermes-orchestrator cmux-hook --timeout 125 feed --source claude"
    )


# --- Correction d1dc74cc: the SendMessage resume-gate hook ---------------
#
# Mirrors the subagent-gate (Agent) test group above: fresh install,
# idempotent reinstall, cross-event/matcher repair, and presence in a
# managed install -- for the SendMessage matcher instead of Agent, and
# always alongside (never instead of) the Agent binding.


def test_a_fresh_profile_gets_the_resume_gate_binding_alongside_agent(
    tmp_path: Path,
) -> None:
    """With both gate commands wired, a fresh classic profile installs
    the SendMessage resume-gate binding under PreToolUse ALONGSIDE the
    Agent subagent-gate binding -- two distinct matchers under the same
    event, neither replacing the other."""

    config_dir = tmp_path / "max-resume-a"
    config_dir.mkdir()

    [report] = HookInstaller(
        profiles={"max-resume-a": config_dir},
        commands=COMMANDS_WITH_RESUME_GATE,
    ).install()

    assert report.installed == (
        "Stop",
        "SubagentStop",
        "SubagentStart",
        "PreToolUse",
    )
    assert report.repaired == ()
    settings = read_settings(config_dir)
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_RESUME_GATE.subagent_gate),
        ("SendMessage", COMMANDS_WITH_RESUME_GATE.resume_gate),
    ]


def test_a_profile_with_no_resume_gate_command_gets_no_sendmessage_binding(
    tmp_path: Path,
) -> None:
    """``resume_gate`` defaults to ``None``, exactly like
    ``subagent_gate`` did before INFRA-215: a caller that has not wired
    the real command leaves the SendMessage matcher entirely untouched,
    even while the Agent binding installs normally."""

    config_dir = tmp_path / "max-resume-b"
    config_dir.mkdir()

    HookInstaller(
        profiles={"max-resume-b": config_dir}, commands=COMMANDS_WITH_GATE
    ).install()

    settings = read_settings(config_dir)
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_GATE.subagent_gate)
    ]


def test_the_resume_gate_hook_reinstalls_idempotently(tmp_path: Path) -> None:
    """A second install with the same resume-gate command changes
    nothing and never duplicates either PreToolUse binding."""

    config_dir = tmp_path / "max-resume-c"
    config_dir.mkdir()
    gated_installer = HookInstaller(
        profiles={"max-resume-c": config_dir},
        commands=COMMANDS_WITH_RESUME_GATE,
    )

    first = gated_installer.install()[0]
    second = gated_installer.install()[0]

    assert first.changed
    assert not second.changed
    settings = read_settings(config_dir)
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_RESUME_GATE.subagent_gate),
        ("SendMessage", COMMANDS_WITH_RESUME_GATE.resume_gate),
    ]


def test_a_resume_gate_command_under_the_wrong_matcher_is_repaired(
    tmp_path: Path,
) -> None:
    """A resume-gate command already present but parked under the wrong
    matcher (or the wrong event) does not satisfy the requirement: it
    is moved into the one exact "SendMessage" home binding, and the
    sibling Agent binding survives untouched."""

    config_dir = tmp_path / "max-resume-d"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Agent",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": COMMANDS_WITH_RESUME_GATE.subagent_gate,
                                }
                            ],
                        },
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": COMMANDS_WITH_RESUME_GATE.resume_gate,
                                }
                            ],
                        },
                    ]
                }
            }
        )
    )

    [report] = HookInstaller(
        profiles={"max-resume-d": config_dir},
        commands=COMMANDS_WITH_RESUME_GATE,
    ).install()

    assert "PreToolUse" in report.repaired
    settings = read_settings(config_dir)
    assert bindings_for(settings, "PreToolUse") == [
        ("Agent", COMMANDS_WITH_RESUME_GATE.subagent_gate),
        ("SendMessage", COMMANDS_WITH_RESUME_GATE.resume_gate),
    ]

    [again] = HookInstaller(
        profiles={"max-resume-d": config_dir},
        commands=COMMANDS_WITH_RESUME_GATE,
    ).install()
    assert not again.changed


def test_managed_install_adds_the_resume_gate_binding_alongside_agent(
    tmp_path: Path,
) -> None:
    """A managed profile installs the SendMessage resume-gate binding
    exactly like a classic one does -- alongside the Agent binding and
    every cmux-equivalent hook, never in place of any of them."""

    config_dir = tmp_path / "managed-resume-a"
    config_dir.mkdir()

    HookInstaller(
        profiles={"managed-resume-a": config_dir},
        commands=MANAGED_COMMANDS_WITH_RESUME_GATE,
        managed=True,
    ).install()

    settings = read_settings(config_dir)
    assert (
        "Agent",
        MANAGED_COMMANDS_WITH_RESUME_GATE.subagent_gate,
    ) in bindings_for(settings, "PreToolUse")
    assert (
        "SendMessage",
        MANAGED_COMMANDS_WITH_RESUME_GATE.resume_gate,
    ) in bindings_for(settings, "PreToolUse")


def test_managed_install_adds_the_checkout_guard_binding_alongside_review_gate(
    tmp_path: Path,
) -> None:
    """INFRA-558: ``checkout_guard`` is a SECOND PreToolUse hook on the
    exact "Bash" matcher, alongside (never instead of) the auto-derived
    review gate -- both coexist as separate hook objects under the same
    binding, each recognized by its own command string."""

    config_dir = tmp_path / "managed-checkout-guard-a"
    config_dir.mkdir()
    commands = dataclasses.replace(
        MANAGED_COMMANDS,
        checkout_guard="uv run hermes-orchestrator checkout-guard",
    )

    HookInstaller(
        profiles={"managed-checkout-guard-a": config_dir},
        commands=commands,
        managed=True,
    ).install()

    settings = read_settings(config_dir)
    bash_bindings = bindings_for(settings, "PreToolUse")
    assert ("Bash", commands.checkout_guard) in bash_bindings
    # The review gate is auto-derived (not set on `commands` above) and
    # still installs -- the two "Bash" entries are independent.
    review_gate_commands = [
        command for matcher, command in bash_bindings if matcher == "Bash"
    ]
    assert commands.checkout_guard in review_gate_commands
    assert len(review_gate_commands) == 2


def test_a_fresh_managed_profile_with_no_checkout_guard_command_omits_it(
    tmp_path: Path,
) -> None:
    """``checkout_guard`` defaults to ``None`` and is never auto-derived
    (unlike ``review_gate``): a managed ``HookCommandSet`` that has not
    wired it keeps installing exactly the review gate alone on Bash."""

    config_dir = tmp_path / "managed-checkout-guard-b"
    config_dir.mkdir()

    HookInstaller(
        profiles={"managed-checkout-guard-b": config_dir},
        commands=MANAGED_COMMANDS,
        managed=True,
    ).install()

    settings = read_settings(config_dir)
    bash_bindings = bindings_for(settings, "PreToolUse")
    assert len([m for m, _c in bash_bindings if m == "Bash"]) == 1


def test_managed_hook_commands_wires_the_checkout_guard(tmp_path: Path) -> None:
    from hermes_orchestrator.hook_install import managed_hook_commands

    commands = managed_hook_commands(
        repo_root=tmp_path / "repo", state_dir=tmp_path / "state"
    )
    assert commands.checkout_guard is not None
    assert commands.checkout_guard.endswith("checkout-guard")


def test_hooks_verify_style_registration_reports_the_sendmessage_binding(
    tmp_path: Path,
) -> None:
    """``effective_hook_registration`` -- the read ``hooks-verify`` uses
    -- reports the installed SendMessage resume-gate command under
    ``events["PreToolUse"]`` exactly as it reports the Agent one, with
    no code change needed in the read path itself: it reads whatever is
    on disk, generically, across every matcher."""

    config_dir = tmp_path / "max-resume-e"
    config_dir.mkdir()

    HookInstaller(
        profiles={"max-resume-e": config_dir},
        commands=COMMANDS_WITH_RESUME_GATE,
    ).install()

    registration = effective_hook_registration(config_dir / "settings.json")
    assert COMMANDS_WITH_RESUME_GATE.subagent_gate in registration.events["PreToolUse"]
    assert COMMANDS_WITH_RESUME_GATE.resume_gate in registration.events["PreToolUse"]


def test_a_reseed_never_rewrites_an_unchanged_settings_file(
    tmp_path: Path,
) -> None:
    """INFRA-406 second critique, finding 7: the seed's settings
    installer runs on EVERY maintenance tick for every slot, and a
    rewrite under a running seat makes ``hook_adoption`` report
    ``seat_predates_settings`` until an operator runs ``adopt-hooks``.
    An unchanged document must therefore not be rewritten at all --
    same bytes, same mtime, same inode, tick after tick."""

    from hermes_orchestrator.hook_install import managed_settings_installer

    state_dir = tmp_path / "state"
    (state_dir / "bin").mkdir(parents=True)
    (state_dir / "bin" / "hermes-orchestrator").write_text("#!/bin/sh\n")
    install = managed_settings_installer(
        repo_root=tmp_path / "repo", state_dir=state_dir
    )
    config_dir = tmp_path / "seats" / "max-a"
    config_dir.mkdir(parents=True)

    assert install(config_dir) is True
    settings_path = config_dir / "settings.json"
    before = (
        settings_path.read_bytes(),
        settings_path.stat().st_mtime_ns,
        settings_path.stat().st_ino,
    )

    for _ in range(3):  # three more maintenance ticks
        assert install(config_dir) is True

    assert (
        settings_path.read_bytes(),
        settings_path.stat().st_mtime_ns,
        settings_path.stat().st_ino,
    ) == before


def test_an_operator_reformatted_settings_file_is_not_rewritten(
    tmp_path: Path,
) -> None:
    """INFRA-406 final critique, A-4: change detection is SEMANTIC, not
    bytes. An installer-written ``settings.json`` the operator then
    re-serialized compactly, with a top-level key and a Stop hook of
    their own, is left exactly alone by the next managed install -- same
    bytes, same inode -- and both operator entries survive."""

    from hermes_orchestrator.hook_install import managed_settings_installer

    state_dir = tmp_path / "state"
    (state_dir / "bin").mkdir(parents=True)
    (state_dir / "bin" / "hermes-orchestrator").write_text("#!/bin/sh\n")
    install = managed_settings_installer(
        repo_root=tmp_path / "repo", state_dir=state_dir
    )
    config_dir = tmp_path / "seats" / "max-a"
    config_dir.mkdir(parents=True)
    assert install(config_dir) is True
    settings_path = config_dir / "settings.json"

    document = json.loads(settings_path.read_text(encoding="utf-8"))
    operator_hook = {
        "hooks": [{"type": "command", "command": "/usr/bin/true operator-stop"}]
    }
    document["operatorNote"] = "kept"
    document["hooks"]["Stop"].append(operator_hook)
    settings_path.write_text(
        json.dumps(document, separators=(",", ":")), encoding="utf-8"
    )
    before = (
        settings_path.read_bytes(),
        settings_path.stat().st_mtime_ns,
        settings_path.stat().st_ino,
    )

    assert install(config_dir) is True

    assert (
        settings_path.read_bytes(),
        settings_path.stat().st_mtime_ns,
        settings_path.stat().st_ino,
    ) == before
    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after["operatorNote"] == "kept"
    assert operator_hook in after["hooks"]["Stop"]


def test_the_managed_settings_installer_reports_no_stable_launcher(
    tmp_path: Path,
) -> None:
    """INFRA-406 second critique, finding 6: with no launcher to bind a
    hook command to there is nothing safe to install, and the caller is
    told so rather than being handed a hookless directory that looks
    installed."""

    from hermes_orchestrator.hook_install import managed_settings_installer

    config_dir = tmp_path / "seats" / "max-a"
    config_dir.mkdir(parents=True)
    install = managed_settings_installer(
        repo_root=tmp_path / "repo", state_dir=tmp_path / "state"
    )

    assert install(config_dir) is False
    assert not (config_dir / "settings.json").exists()


# --- the install set vs. the profiles that can hold a review seat -----------
# Reviewer correction 7aab5ce7 (packet 1). ``hooks-install`` iterates
# ``config/profiles.yaml``; the live ``agent-orchestration`` Reviewer ran
# on ``max-e``, which that file never listed, so the one seat the
# Ponytail gate exists for was the one seat without it. These two tests
# drive the REAL command (``cli.main`` -> ``cli._hooks_install``) against
# a real migrated state database whose reviewer-seat worker binding is
# the durable record of which profile holds that seat.

SEAT_PROJECT = "demo"
SEAT_ALIAS = "max-e"
SEAT_SESSION = "5eaf0001-0000-4000-8000-00000000e5ea"


def _write_profile_registry(
    repo_root: Path, config_root: Path, aliases: tuple[str, ...]
) -> dict[str, Path]:
    """``config/profiles.yaml`` exactly as a host carries it: one real
    directory per alias, nothing else."""

    directories = {alias: config_root / alias for alias in aliases}
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    (repo_root / "config" / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: {alias}\n    config_dir: {directory}\n"
            for alias, directory in directories.items()
        ),
        encoding="utf-8",
    )
    return directories


def _seed_reviewer_seat(state_dir: Path, alias: str) -> None:
    """The one durable row a registered Reviewer seat leaves behind: the
    ACTIVE ``worker_bindings`` row of that project's reviewer-seat cell,
    written on the package's own migrated schema."""

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.reviewer_seats import reviewer_seat_cell_id

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, 1, ?, ?, 'active', ?)",
                (
                    "wb-reviewer-seat-1",
                    reviewer_seat_cell_id(SEAT_PROJECT),
                    SEAT_SESSION,
                    alias,
                    "2026-09-21T00:00:00+00:00",
                ),
            )
    finally:
        database.close()


def test_hooks_install_reports_a_review_seat_profile_outside_profiles_yaml(
    configured_repo: tuple[Path, Path],
) -> None:
    """The live defect, exactly: four listed profiles are installed and
    the Reviewer's own profile is not in the file at all. The command
    names the alias, the seat that holds it and the whole repair -- and
    invents nothing: no directory is guessed for an alias the
    configuration does not map.

    Critique F7 (operator decision): it exits 0. ``hooks-install`` is
    itself the clearing command other fail-closed states name
    (``hook_relaunch``, ``lane_intent``'s ``next_command``), so it has to
    exit clean once everything it manages installed; the seat finding is
    a report about a profile it cannot touch. Exit 1 stays for a Stop
    conflict, which is a failure of what this command wrote, and the
    enforcement half is the seat-bind refusal."""

    from tests.test_cli import base_arguments, invoke, render_launcher

    repo_root, state_dir = configured_repo
    render_launcher(state_dir)
    listed = _write_profile_registry(
        repo_root, state_dir / "profiles", ("max-a", "max-b", "max-c", "max-d")
    )
    _seed_reviewer_seat(state_dir, SEAT_ALIAS)

    result = invoke([*base_arguments(configured_repo), "hooks-install"])

    assert result.exit_code == 0, result.output
    assert f"reviewer-seat:{SEAT_PROJECT}" in result.stderr
    for fragment in (
        f"{SEAT_ALIAS}: holds a review seat",
        "no config_dir for it",
        "Ponytail review gate was NOT installed",
        f"hooks-verify --profile {SEAT_ALIAS}",
    ):
        assert fragment in result.stderr, result.stderr
    # Every listed profile was still installed, and the unlisted alias
    # got no invented directory anywhere.
    for directory in listed.values():
        assert verify_managed_registration(directory / "settings.json") == ()
    assert not (state_dir / "profiles" / SEAT_ALIAS).exists()

    as_json = invoke([*base_arguments(configured_repo), "hooks-install", "--json"])

    payload = json.loads(as_json.stdout)
    assert as_json.exit_code == 0, as_json.output
    [finding] = payload["ungated_review_seats"]
    assert finding.startswith(f"{SEAT_ALIAS}: holds a review seat")
    assert sorted(report["alias"] for report in payload["profiles"]) == sorted(listed)


def test_hooks_install_gates_a_review_seat_profile_once_it_is_listed(
    configured_repo: tuple[Path, Path],
) -> None:
    """The repair the report names, run: with the alias listed,
    ``hooks-install`` installs the review gate into the Reviewer's own
    profile like any other, reports nothing and exits 0."""

    from tests.test_cli import base_arguments, invoke, render_launcher

    repo_root, state_dir = configured_repo
    render_launcher(state_dir)
    directories = _write_profile_registry(
        repo_root,
        state_dir / "profiles",
        ("max-a", "max-b", "max-c", "max-d", SEAT_ALIAS),
    )
    _seed_reviewer_seat(state_dir, SEAT_ALIAS)

    result = invoke([*base_arguments(configured_repo), "hooks-install", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ungated_review_seats"] == []
    seat_settings = directories[SEAT_ALIAS] / "settings.json"
    assert verify_managed_registration(seat_settings) == ()
    assert review_gate_diagnostics(seat_settings) == ()


# Critique F4: a settings.json that exists but is not valid JSON used to
# raise JSONDecodeError out of review_gate_diagnostics ->
# refuse_missing_review_gate -> `reviewer-seat register`, past the one
# `except ReviewerSeatRefused`, so the operator got a traceback instead
# of the typed refusal that names hooks-install. Unparseable IS
# "the gate is not registered here".
def test_an_unparseable_settings_file_reports_the_gate_missing(
    tmp_path: Path,
) -> None:
    from hermes_orchestrator.reviewer_seats import (
        ReviewerSeatRefused,
        refuse_missing_review_gate,
    )

    config_dir = tmp_path / "profile"
    config_dir.mkdir()
    settings_path = config_dir / "settings.json"
    for malformed in ('{"hooks": {"PreToolUse": [', "not json at all", ""):
        settings_path.write_text(malformed, encoding="utf-8")

        diagnostics = review_gate_diagnostics(settings_path)

        assert diagnostics, malformed
        assert "missing ponytail review gate" in diagnostics[0], malformed
        with pytest.raises(ReviewerSeatRefused) as refusal:
            refuse_missing_review_gate(config_dir, "max-e")
        assert refusal.value.reason == "review_gate_missing", malformed
        assert "hooks-install" in str(refusal.value.detail), malformed
    # A document that parses but is not an object is the same answer.
    settings_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert review_gate_diagnostics(settings_path)


# --- INFRA-435: the context ceiling as a profile setting ---------------------
# INFRA-436 caps a MANAGED lead through its launch env; the Coordinator and
# hand-launched Reviewers never pass that boundary and ran at ~455k context
# per message. ``hooks-install`` now writes Claude Code's own
# ``autoCompactWindow`` setting from the SAME policy field, which the binary
# consults only when the launch env carries no window -- so it reaches
# exactly the seats the env does not.

CEILING = 200_000


def ceiling_installer(
    profiles: dict[str, Path], ceiling: int | None
) -> HookInstaller:
    return HookInstaller(
        profiles=profiles,
        commands=MANAGED_COMMANDS,
        managed=True,
        context_ceiling_tokens=ceiling,
    )


def test_managed_install_writes_the_context_ceiling_once(tmp_path: Path) -> None:
    config_dir = tmp_path / "managed-ceiling"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({"model": "opus", "hooks": {}}), encoding="utf-8"
    )

    [first] = ceiling_installer({"p": config_dir}, CEILING).install()
    written = read_settings(config_dir)
    [second] = ceiling_installer({"p": config_dir}, CEILING).install()

    assert written[MANAGED_AUTO_COMPACT_WINDOW_KEY] == CEILING
    assert MANAGED_AUTO_COMPACT_WINDOW_KEY in first.installed
    # A foreign top-level setting survives the merge.
    assert written["model"] == "opus"
    # Replay: byte-identical document, nothing reported, nothing written.
    assert not second.changed
    assert read_settings(config_dir) == written


def test_a_changed_policy_ceiling_repairs_the_setting(tmp_path: Path) -> None:
    config_dir = tmp_path / "managed-repair"
    config_dir.mkdir()
    ceiling_installer({"p": config_dir}, CEILING).install()

    [report] = ceiling_installer({"p": config_dir}, 300_000).install()

    assert read_settings(config_dir)[MANAGED_AUTO_COMPACT_WINDOW_KEY] == 300_000
    assert report.repaired == (MANAGED_AUTO_COMPACT_WINDOW_KEY,)


def test_a_disabled_policy_ceiling_retires_the_setting(tmp_path: Path) -> None:
    """``0`` is the policy's own "no ceiling": the one field clears the
    launch env (INFRA-436) and, on the next ``hooks-install``, this
    setting, so Claude Code's default window applies again."""

    config_dir = tmp_path / "managed-retire"
    config_dir.mkdir()
    ceiling_installer({"p": config_dir}, CEILING).install()

    [report] = ceiling_installer({"p": config_dir}, 0).install()
    [again] = ceiling_installer({"p": config_dir}, 0).install()

    assert MANAGED_AUTO_COMPACT_WINDOW_KEY not in read_settings(config_dir)
    assert report.retired == (MANAGED_AUTO_COMPACT_WINDOW_KEY,)
    assert not again.changed


def test_no_ceiling_argument_leaves_the_setting_alone(tmp_path: Path) -> None:
    """Every caller that names no ceiling (the seat-store seed, a classic
    install) writes exactly what it wrote before -- an operator's own
    ``/autocompact`` choice is untouched."""

    config_dir = tmp_path / "managed-untouched"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(
        json.dumps({MANAGED_AUTO_COMPACT_WINDOW_KEY: 400_000}), encoding="utf-8"
    )
    classic_dir = tmp_path / "classic"
    classic_dir.mkdir()

    managed_installer({"p": config_dir}).install()
    HookInstaller(
        profiles={"c": classic_dir}, commands=COMMANDS, context_ceiling_tokens=CEILING
    ).install()

    assert read_settings(config_dir)[MANAGED_AUTO_COMPACT_WINDOW_KEY] == 400_000
    assert MANAGED_AUTO_COMPACT_WINDOW_KEY not in read_settings(classic_dir)


@pytest.mark.parametrize("bad", [-1, True, 1.5, "200000"])
def test_a_malformed_ceiling_is_refused_before_any_write(
    tmp_path: Path, bad: object
) -> None:
    config_dir = tmp_path / "managed-bad"
    config_dir.mkdir()

    with pytest.raises(ValueError, match="context_ceiling_tokens"):
        ceiling_installer({"p": config_dir}, bad)  # type: ignore[arg-type]

    assert not (config_dir / "settings.json").exists()


def test_hooks_install_writes_the_policy_ceiling_into_every_profile(
    configured_repo: tuple[Path, Path],
) -> None:
    """The real entry point (``cli.main`` -> ``cli._hooks_install``): the
    value is the policy's own ``lead_context_ceiling_tokens`` -- the one
    INFRA-436 already puts in a managed launch env -- and a re-run is a
    no-op."""

    from hermes_orchestrator.config import load_settings
    from tests.test_cli import base_arguments, invoke, render_launcher

    repo_root, state_dir = configured_repo
    render_launcher(state_dir)
    directories = _write_profile_registry(
        repo_root, state_dir / "profiles", ("max-a", "max-b")
    )
    policy_ceiling = load_settings(
        repo_root, state_dir
    ).policy.lead_context_ceiling_tokens
    assert policy_ceiling == CEILING  # the shipped default

    result = invoke([*base_arguments(configured_repo), "hooks-install", "--json"])
    rerun = invoke([*base_arguments(configured_repo), "hooks-install", "--json"])

    assert result.exit_code == 0, result.output
    for report in json.loads(result.stdout)["profiles"]:
        assert MANAGED_AUTO_COMPACT_WINDOW_KEY in report["installed"], report
    for directory in directories.values():
        settings_path = directory / "settings.json"
        assert (
            read_settings(directory)[MANAGED_AUTO_COMPACT_WINDOW_KEY]
            == policy_ceiling
        )
        # The hooks are still exactly the managed registration.
        assert verify_managed_registration(settings_path) == ()
    assert rerun.exit_code == 0, rerun.output
    assert not any(
        report["changed"] for report in json.loads(rerun.stdout)["profiles"]
    )


def test_hooks_install_with_the_ceiling_disabled_removes_it(
    configured_repo: tuple[Path, Path],
) -> None:
    from tests.test_cli import base_arguments, invoke, render_launcher

    repo_root, state_dir = configured_repo
    render_launcher(state_dir)
    directories = _write_profile_registry(
        repo_root, state_dir / "profiles", ("max-a",)
    )
    assert (
        invoke([*base_arguments(configured_repo), "hooks-install"]).exit_code == 0
    )
    policies = repo_root / "config" / "policies.yaml"
    policies.write_text(
        policies.read_text(encoding="utf-8") + "lead_context_ceiling_tokens: 0\n",
        encoding="utf-8",
    )

    result = invoke([*base_arguments(configured_repo), "hooks-install", "--json"])

    assert result.exit_code == 0, result.output
    [report] = json.loads(result.stdout)["profiles"]
    assert report["retired"] == [MANAGED_AUTO_COMPACT_WINDOW_KEY]
    assert MANAGED_AUTO_COMPACT_WINDOW_KEY not in read_settings(directories["max-a"])
