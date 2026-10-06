"""CLI for M3b: persona list, repo setup, codex-trust, task add --mode/--persona.

Failure modes pinned here:
1. `persona list` on a database that never ran the daemon (no personas yet):
   it must seed, not print nothing.
2. Archived personas mixed into the default list (they cannot be chosen).
3. `repo setup` with an alias that does not exist: exit 2, not a traceback.
4. `codex-trust` output that is not valid TOML for the account's
   config.toml, or that mixes the explanation into stdout (the operator
   appends stdout to the file): the note goes to stderr.
5. `task add --persona` matching on raw case only, or picking an archived
   persona over an active one of the same name; a persona whose role does
   not fit the mode; an unknown persona; a mode whose default persona runs
   on a runtime with no configured account (the task would park at once).
   Each is exit 2 with a reason on stderr and creates no task.
"""

import tomllib

from switchboard.cli import main
from switchboard.core import persona_store
from switchboard.core.service import Core
from switchboard.core.store import connect
from tests.test_cli import write_config


def core_of(tmp_path) -> Core:
    return Core(connect(tmp_path / "sb.db"))


def test_persona_list_seeds_and_lists(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["persona", "list", "--config", str(d)]) == 0
    out = capsys.readouterr().out
    for name in ("Planner", "Builder", "Reviewer", "Stack Reviewer"):
        assert name in out
    assert "read_only" in out and "archived" not in out


def test_persona_list_all_shows_archived_ones_flagged(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["persona", "list", "--config", str(d)]) == 0
    capsys.readouterr()
    core = core_of(tmp_path)
    planner = next(p for p in persona_store.list_personas(core) if p.name == "Planner")
    persona_store.set_archived(core, planner.id, True)
    assert main(["persona", "list", "--config", str(d)]) == 0
    assert "Planner" not in capsys.readouterr().out
    assert main(["persona", "list", "--config", str(d), "--all"]) == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if "Planner" in x)
    assert line.endswith("archived")


def test_repo_setup_prints_the_report_and_rejects_unknown_aliases(
    tmp_path, capsys
) -> None:
    d = write_config(tmp_path)
    assert main(["repo", "setup", "--config", str(d)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("app: ") and "MCP off" in out
    assert main(["repo", "setup", "app", "--config", str(d)]) == 0
    assert capsys.readouterr().out.startswith("app: ")
    assert main(["repo", "setup", "nope", "--config", str(d)]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "unknown repo: nope" in captured.err


def test_codex_trust_prints_one_block_per_repo(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main(["codex-trust", "--config", str(d)]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        f'[projects."{tmp_path / "repo"}"]\ntrust_level = "trusted"\n'
    )
    parsed = tomllib.loads(captured.out)
    assert parsed["projects"][str(tmp_path / "repo")]["trust_level"] == "trusted"
    # The explanation goes to stderr. M4S Task 19 (deliberate change; was:
    # Codex writes this itself on a build run): the blocks are not needed.
    assert "Not needed" in captured.err and "untrusted" in captured.err


def test_task_add_takes_mode_and_persona(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main([
        "task", "add", "--config", str(d), "--repo", "app", "--title", "Plan",
        "--mode", "plan", "--persona", "  planner ",
    ]) == 0  # fmt: skip
    task_id = capsys.readouterr().out.strip()
    task = core_of(tmp_path).get_task(task_id)
    planner = persona_store.get_persona(core_of(tmp_path), task.persona_id)
    assert task.mode == "plan" and planner.name == "Planner"
    assert task.default_runtime == "claude"


def test_task_add_without_mode_is_code_with_the_builder(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    assert main([
        "task", "add", "--config", str(d), "--repo", "app", "--title", "X",
    ]) == 0  # fmt: skip
    task = core_of(tmp_path).get_task(capsys.readouterr().out.strip())
    builder = persona_store.get_persona(core_of(tmp_path), task.persona_id)
    assert task.mode == "code" and builder.name == "Builder"


def test_task_add_refusals_create_nothing(tmp_path, capsys) -> None:
    d = write_config(tmp_path)
    base = ["task", "add", "--config", str(d), "--repo", "app", "--title", "X"]
    # wrong role for the mode
    assert main([*base, "--mode", "plan", "--persona", "Builder"]) == 2
    assert "role" in capsys.readouterr().err
    # unknown persona
    assert main([*base, "--persona", "Nobody"]) == 2
    assert "unknown persona" in capsys.readouterr().err
    # review's default persona (Reviewer) runs on codex; no codex account here
    assert main([*base, "--mode", "review"]) == 2
    assert "codex" in capsys.readouterr().err
    assert core_of(tmp_path).list_tasks() == []


def test_task_add_prefers_an_active_persona_and_refuses_an_archived_one(
    tmp_path, capsys
) -> None:
    d = write_config(tmp_path)
    assert main(["persona", "list", "--config", str(d)]) == 0
    capsys.readouterr()
    core = core_of(tmp_path)
    planner = next(p for p in persona_store.list_personas(core) if p.name == "Planner")
    persona_store.set_archived(core, planner.id, True)
    base = ["task", "add", "--config", str(d), "--repo", "app", "--title", "X"]
    assert main([*base, "--mode", "plan", "--persona", "PLANNER"]) == 2
    assert "archived" in capsys.readouterr().err
    assert core_of(tmp_path).list_tasks() == []


# M3b final review P2: `task add` prefers a persona whose runtime has a
# configured account (no Codex account here), as the API does.
def test_task_add_review_prefers_a_persona_with_a_configured_account(
    tmp_path, capsys
) -> None:
    from switchboard.core.personas import PersonaSpec

    d = write_config(tmp_path)
    assert main(["persona", "list", "--config", str(d)]) == 0
    capsys.readouterr()
    mine = persona_store.create_persona(
        core_of(tmp_path),
        PersonaSpec(
            name="Claude Reviewer",
            role="review",
            runtime="claude",
            capability="read_only",
            instructions="Review it.",
        ),
    )
    base = ["task", "add", "--config", str(d), "--repo", "app", "--title", "X"]
    assert main([*base, "--mode", "review"]) == 0
    task = core_of(tmp_path).get_task(capsys.readouterr().out.strip())
    assert task.persona_id == mine.id and task.default_runtime == "claude"


# M3b final review P8: a configured repo whose path is gone says so instead
# of printing an empty-looking setup line.
def test_repo_setup_reports_a_missing_path(tmp_path, capsys) -> None:
    import shutil

    d = write_config(tmp_path)
    shutil.move(tmp_path / "repo", tmp_path / "moved")  # never deleted
    assert main(["repo", "setup", "--config", str(d)]) == 0
    out = capsys.readouterr().out
    assert out == f"app: path does not exist ({tmp_path / 'repo'})\n"


# M3b final review P9.
def test_persona_list_help_says_it_seeds(capsys) -> None:
    import pytest

    with pytest.raises(SystemExit):
        main(["persona", "--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "list personas (seeds the presets on a new database)" in out
