"""INFRA-606 outcome 1: one source for the helper-agent definitions.

Every seat directory here is a ``tmp_path`` directory; no test reads or
writes a real seat, ``~/.claude*`` or the live config root.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hermes_orchestrator import hook_install
from hermes_orchestrator.agent_definitions import (
    MANIFEST_NAME,
    install_agent_definitions,
    source_dir,
)
from hermes_orchestrator.hook_install import (
    HookInstaller,
    managed_hook_commands,
    managed_settings_installer,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HELPERS = (
    "critic-opus",
    "implementer-opus",
    "implementer-sonnet",
    "inspector-haiku",
    "planner-fable",
)
FOREGROUND_RULE = "Never end your turn while a command you started is still running."


def _source(tmp_path: Path, **definitions: str) -> Path:
    source = tmp_path / "source" / "prompts" / "agents"
    source.mkdir(parents=True, exist_ok=True)
    for name, text in definitions.items():
        (source / f"{name}.md").write_text(text, encoding="utf-8")
    return source


def test_the_repo_carries_every_helper_definition_with_the_foreground_rule() -> None:
    directory = REPO_ROOT / "prompts" / "agents"
    assert sorted(path.stem for path in directory.glob("*.md")) == sorted(HELPERS)
    for name in HELPERS:
        text = (directory / f"{name}.md").read_text(encoding="utf-8")
        assert text.startswith("---\nname: "), name
        assert f"name: {name}\n" in text, name
        assert FOREGROUND_RULE in text, name
        assert "say exactly what is unfinished and what command resumes it" in text


@pytest.fixture(autouse=True)
def _fresh_seed_dedupe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_install, "_REPORTED_AGENT_PROBLEMS", set())


def test_every_helper_definition_tells_a_helper_to_commit_and_push() -> None:
    """The Coordinator's 2026-09-29 rule: commit and push after each
    meaningful step and before stopping."""

    for path in sorted((REPO_ROOT / "prompts" / "agents").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert "commit and push there after each meaningful step" in text, path
        assert "first commit and push what you have, then say" in text, path
        assert "uncommitted" not in text, path


def test_the_2026_09_29_seat_copies_are_adopted_not_updated(
    tmp_path: Path,
) -> None:
    """The live seats hold the 2026-09-29 hand copies and no manifest:
    they are byte-identical to the source, so install adopts them and
    rewrites nothing."""

    source = REPO_ROOT / "prompts" / "agents"
    agents = tmp_path / "seat" / "agents"
    agents.mkdir(parents=True)
    for name in HELPERS:
        (agents / f"{name}.md").write_bytes((source / f"{name}.md").read_bytes())
    inodes = {name: (agents / f"{name}.md").stat().st_ino for name in HELPERS}

    report = install_agent_definitions(tmp_path / "seat", source)

    assert report is not None
    assert sorted(report.adopted) == sorted(HELPERS)
    assert not report.updated and not report.drifted and not report.installed
    assert inodes == {
        name: (agents / f"{name}.md").stat().st_ino for name in HELPERS
    }
    again = install_agent_definitions(tmp_path / "seat", source)
    assert again is not None and not again.changed


def test_a_manifestless_prior_digest_copy_is_updated(tmp_path: Path) -> None:
    """A copy whose digest is a listed prior text is a Harness copy."""

    source = _source(tmp_path, alpha="A2\n")
    agents = tmp_path / "seat" / "agents"
    agents.mkdir(parents=True)
    (agents / "alpha.md").write_text("A1\n")
    prior = {"alpha": frozenset({hashlib.sha256(b"A1\n").hexdigest()})}

    report = install_agent_definitions(
        tmp_path / "seat", source, prior_digests=prior
    )

    assert report is not None and report.updated == ("alpha",)
    assert (agents / "alpha.md").read_text() == "A2\n"


def test_a_fresh_seat_gets_every_definition_and_a_manifest(tmp_path: Path) -> None:
    source = _source(tmp_path, alpha="A\n", beta="B\n")
    seat = tmp_path / "seat"

    report = install_agent_definitions(seat, source)

    assert report is not None
    assert report.installed == ("alpha", "beta")
    assert (seat / "agents" / "alpha.md").read_text() == "A\n"
    manifest = json.loads((seat / "agents" / MANIFEST_NAME).read_text())
    assert set(manifest) == {"alpha", "beta"}


def test_a_second_install_writes_nothing(tmp_path: Path) -> None:
    source = _source(tmp_path, alpha="A\n")
    seat = tmp_path / "seat"
    install_agent_definitions(seat, source)
    target = seat / "agents" / "alpha.md"
    manifest = seat / "agents" / MANIFEST_NAME
    before = (target.stat().st_mtime_ns, target.stat().st_ino, manifest.stat().st_ino)

    report = install_agent_definitions(seat, source)

    assert report is not None and not report.changed and report.drifted == ()
    assert (
        target.stat().st_mtime_ns,
        target.stat().st_ino,
        manifest.stat().st_ino,
    ) == before


def test_an_identical_hand_copy_is_adopted_then_updated(tmp_path: Path) -> None:
    """The live seats hold hand copies identical to the source: the first
    install adopts them without rewriting, and a later source change then
    reaches them as Harness-owned copies."""

    source = _source(tmp_path, alpha="A\n")
    agents = tmp_path / "seat" / "agents"
    agents.mkdir(parents=True)
    (agents / "alpha.md").write_text("A\n")
    inode = (agents / "alpha.md").stat().st_ino

    first = install_agent_definitions(tmp_path / "seat", source)
    assert first is not None and first.adopted == ("alpha",)
    assert (agents / "alpha.md").stat().st_ino == inode

    (source / "alpha.md").write_text("A2\n")
    second = install_agent_definitions(tmp_path / "seat", source)
    assert second is not None and second.updated == ("alpha",)
    assert (agents / "alpha.md").read_text() == "A2\n"


def test_a_hand_edited_copy_is_reported_and_never_clobbered(tmp_path: Path) -> None:
    source = _source(tmp_path, alpha="A\n", beta="B\n")
    seat = tmp_path / "seat"
    install_agent_definitions(seat, source)
    (seat / "agents" / "alpha.md").write_text("A plus a local edit\n")
    (source / "alpha.md").write_text("A2\n")
    (source / "beta.md").write_text("B2\n")

    report = install_agent_definitions(seat, source)

    assert report is not None
    assert report.drifted == ("alpha",)
    assert report.updated == ("beta",)
    assert (seat / "agents" / "alpha.md").read_text() == "A plus a local edit\n"
    [line] = report.drift_lines()
    assert str(seat / "agents" / "alpha.md") in line
    # Drift persists (reported every run) until the operator reconciles.
    again = install_agent_definitions(seat, source)
    assert again is not None and again.drifted == ("alpha",)
    # Deleting the edited copy is the repair: the next run writes source.
    (seat / "agents" / "alpha.md").unlink()
    repaired = install_agent_definitions(seat, source)
    assert repaired is not None and repaired.installed == ("alpha",)
    assert (seat / "agents" / "alpha.md").read_text() == "A2\n"


def test_a_foreign_definition_of_another_name_is_untouched(tmp_path: Path) -> None:
    source = _source(tmp_path, alpha="A\n")
    agents = tmp_path / "seat" / "agents"
    agents.mkdir(parents=True)
    (agents / "mine.md").write_text("operator's own\n")

    install_agent_definitions(tmp_path / "seat", source)

    assert (agents / "mine.md").read_text() == "operator's own\n"


def test_no_source_directory_touches_nothing(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    assert install_agent_definitions(seat, tmp_path / "absent") is None
    assert not seat.exists()


def test_the_source_resolves_through_the_active_runtime(tmp_path: Path) -> None:
    repo_root, state_dir = tmp_path / "repo", tmp_path / "state"
    assert source_dir(repo_root=repo_root, state_dir=state_dir) == (
        repo_root / "prompts" / "agents"
    )
    runtime = state_dir / "runtimes" / "abc123"
    (runtime / "prompts" / "agents").mkdir(parents=True)
    (state_dir / "runtimes" / "ACTIVE").write_text(str(runtime))
    assert source_dir(repo_root=repo_root, state_dir=state_dir) == (
        runtime / "prompts" / "agents"
    )


def test_hook_installer_carries_the_definitions_in_its_report(tmp_path: Path) -> None:
    source = _source(tmp_path, alpha="A\n")
    seat = tmp_path / "seat"
    installer = HookInstaller(
        profiles={"max-a": seat},
        managed=True,
        commands=managed_hook_commands(
            repo_root=tmp_path / "repo", state_dir=tmp_path / "state"
        ),
        agent_source=source,
    )

    [report] = installer.install()

    assert report.agents is not None and report.agents.installed == ("alpha",)
    assert report.as_dict()["agents"]["installed"] == ["alpha"]
    [again] = installer.install()
    assert not again.changed


def test_hook_installer_without_a_source_leaves_agents_alone(tmp_path: Path) -> None:
    seat = tmp_path / "seat"
    [report] = HookInstaller(
        profiles={"max-a": seat},
        managed=True,
        commands=managed_hook_commands(
            repo_root=tmp_path / "repo", state_dir=tmp_path / "state"
        ),
    ).install()

    assert report.agents is None and "agents" not in report.as_dict()
    assert not (seat / "agents").exists()


def test_the_seat_store_seed_installs_definitions_and_reports_drift(
    tmp_path: Path, capsys
) -> None:
    repo_root, state_dir = tmp_path / "repo", tmp_path / "state"
    (state_dir / "bin").mkdir(parents=True)
    (state_dir / "bin" / "hermes-orchestrator").write_text("#!/bin/sh\n")
    source = repo_root / "prompts" / "agents"
    source.mkdir(parents=True)
    (source / "alpha.md").write_text("A\n")
    seat = tmp_path / "seats" / "max-a"
    seat.mkdir(parents=True)
    install = managed_settings_installer(repo_root=repo_root, state_dir=state_dir)

    assert install(seat) is True
    assert (seat / "agents" / "alpha.md").read_text() == "A\n"

    (seat / "agents" / "alpha.md").write_text("edited\n")
    (source / "alpha.md").write_text("A2\n")
    assert install(seat) is True
    assert (seat / "agents" / "alpha.md").read_text() == "edited\n"
    assert "alpha.md differs from the Harness source" in capsys.readouterr().err
    # The seed runs every maintenance tick, each with a fresh closure:
    # the same drift is said once per process.
    assert install(seat) is True
    again = managed_settings_installer(repo_root=repo_root, state_dir=state_dir)
    assert again(seat) is True
    assert "differs from the Harness source" not in capsys.readouterr().err
    # A different edit of the same file is new drift: said once more.
    (seat / "agents" / "alpha.md").write_text("edited again\n")
    assert again(seat) is True
    assert "alpha.md differs from the Harness source" in capsys.readouterr().err


def test_an_agent_install_failure_is_reported_and_never_breaks_the_seed(
    tmp_path: Path, capsys
) -> None:
    repo_root, state_dir = tmp_path / "repo", tmp_path / "state"
    (state_dir / "bin").mkdir(parents=True)
    (state_dir / "bin" / "hermes-orchestrator").write_text("#!/bin/sh\n")
    source = repo_root / "prompts" / "agents"
    source.mkdir(parents=True)
    (source / "alpha.md").write_text("A\n")
    seat = tmp_path / "seats" / "max-a"
    seat.mkdir(parents=True)
    (seat / "agents").write_text("a file where the directory belongs\n")

    install = managed_settings_installer(repo_root=repo_root, state_dir=state_dir)

    assert install(seat) is True
    assert (seat / "settings.json").is_file()
    assert "could not install helper definitions" in capsys.readouterr().err


def test_hooks_install_writes_definitions_and_reports_drift_with_exit_zero(
    configured_repo: tuple[Path, Path],
) -> None:
    """Through the real command (``cli.main`` -> ``_hooks_install``)."""

    from tests.test_cli import base_arguments, invoke, render_launcher

    repo_root, state_dir = configured_repo
    render_launcher(state_dir)
    source = repo_root / "prompts" / "agents"
    source.mkdir(parents=True)
    for name in HELPERS:
        (source / f"{name}.md").write_text(f"# {name}\n")
    seat = state_dir / "profiles" / "max-a"
    seat.mkdir(parents=True)
    (repo_root / "config" / "profiles.yaml").write_text(
        f"profiles:\n  - alias: max-a\n    config_dir: {seat}\n", encoding="utf-8"
    )

    first = invoke([*base_arguments(configured_repo), "hooks-install", "--json"])
    assert first.exit_code == 0, first.output
    [profile] = json.loads(first.stdout)["profiles"]
    assert sorted(profile["agents"]["installed"]) == sorted(HELPERS)

    (seat / "agents" / "critic-opus.md").write_text("hand edit\n")
    (source / "critic-opus.md").write_text("# critic-opus v2\n")
    second = invoke([*base_arguments(configured_repo), "hooks-install"])
    assert second.exit_code == 0, second.output
    assert "critic-opus.md differs from the Harness source" in second.stderr
    assert (seat / "agents" / "critic-opus.md").read_text() == "hand edit\n"
