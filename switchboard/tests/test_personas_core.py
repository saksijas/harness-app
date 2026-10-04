import sqlite3
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.core import migrations, persona_store
from switchboard.core.migrations import migrate, schema_version
from switchboard.core.persona_store import PersonaConflict
from switchboard.core.personas import (
    PersonaInvalid,
    PersonaSnapshot,
    PersonaSpec,
    check_context,
)
from switchboard.core.service import Core, NotFound
from switchboard.core.store import SCHEMA, connect

GOOD = {
    "name": "Planner",
    "role": "plan",
    "runtime": "claude",
    "capability": "read_only",
    "instructions": "Plan only.",
}


def spec(**over) -> PersonaSpec:
    return PersonaSpec(**{**GOOD, **over})


def test_pre_m3b_database_migrates_and_keeps_rows(tmp_path: Path) -> None:
    raw = sqlite3.connect(tmp_path / "old.db", isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.executescript(SCHEMA)
    migrate(raw, migrations.MIGRATIONS[:1])  # what an M3a daemon left behind
    raw.execute(
        "INSERT INTO tasks (id,title,body,repo,status,phase,"
        "default_runtime,created_at) VALUES "
        "('t1','old','','app','draft','brainstorm','claude','n')"
    )
    raw.execute(
        "INSERT INTO runs (id,task_id,runtime,role,status,last_activity_at,"
        "created_at) VALUES ('r1','t1','claude','build','done','n','n')"
    )
    raw.close()
    core = Core(connect(tmp_path / "old.db"))
    assert schema_version(core.conn) == migrations.LATEST_VERSION >= 2
    row = core.conn.execute("SELECT mode, persona_id FROM tasks").fetchone()
    assert (row["mode"], row["persona_id"]) == ("code", None)
    runs = core.conn.execute(
        "SELECT id, status, persona_json, setup_json FROM runs"
    ).fetchall()
    assert [tuple(r) for r in runs] == [("r1", "done", None, None)]
    assert core.get_task("t1").mode == "code"


@pytest.mark.parametrize(
    "bad",
    [
        {"skills": ["all"]},
        {"skills": ["*"]},
        {"skills": ["a b"]},
        {"skills": ["x", "x"]},
        {"skills": ["../x"]},
        {"plugins": ["../../etc"]},
        {"plugins": ["a/b"]},
        {"plugins": [".hidden"]},
        {"name": "   "},
        {"name": "x" * 61},
        {"name": "bad\nname"},
        {"instructions": "x" * 200_000},
        {"capability": "root"},
        {"role": "boss"},
        {"runtime": "gemini"},
        {"effort": "ludicrous"},
        {"runtime": "codex", "plugins": ["superpowers"]},
        {"runtime": "codex", "effort": "max"},
        {"role": "plan", "capability": "build"},
        {"role": "review", "capability": "build"},
        {"role": "build", "capability": "read_only"},
        {"model": "has space"},
        {"unknown_field": 1},
        {"id": "p_x"},
        {"created_at": "now"},
        {"instructions": "a\x00b"},
        {"instructions": "bell\x07"},
        {"description": "esc\x1b[31m"},
        {"description": "nul\x00"},
    ],
)
def test_hostile_or_sloppy_input_is_rejected(bad: dict) -> None:
    with pytest.raises(ValidationError):
        spec(**bad)


def test_context_checks_plugins_and_accounts() -> None:
    s = spec(
        role="build",
        capability="build",
        plugins=["superpowers"],
        preferred_accounts=["codex-a"],
    )
    with pytest.raises(PersonaInvalid) as e:
        check_context(s, plugins_available=set(), accounts={"codex-a": "codex"})
    assert any("plugin 'superpowers'" in p for p in e.value.problems)
    assert any("codex-a" in p and "claude" in p for p in e.value.problems)
    check_context(s, plugins_available={"superpowers"}, accounts={"codex-a": "claude"})


def test_create_get_list_and_case_insensitive_name_clash(core: Core) -> None:
    p = persona_store.create_persona(core, spec())
    assert persona_store.get_persona(core, p.id).name == "Planner"
    for clash in ("planner", "PLANNER", "\uff30lanner", "\uff50\uff4c\uff41nner"):
        with pytest.raises(PersonaConflict):
            persona_store.create_persona(core, spec(name=clash))
    assert [x.name for x in persona_store.list_personas(core)] == ["Planner"]
    assert core.events_for("persona", p.id)[0]["kind"] == "persona.created"
    with pytest.raises(NotFound):
        persona_store.get_persona(core, "p_missing")


def test_patch_revalidates_the_merged_row_and_ignores_nothing(core: Core) -> None:
    p = persona_store.create_persona(core, spec())
    q = persona_store.patch_persona(core, p.id, {"effort": "high", "skills": ["a:b"]})
    assert (q.effort, q.skills, q.name) == ("high", ["a:b"], "Planner")
    with pytest.raises(ValidationError):  # merged row would be plan + build
        persona_store.patch_persona(core, p.id, {"capability": "build"})
    with pytest.raises(ValidationError):
        persona_store.patch_persona(core, p.id, {"id": "p_other"})
    assert persona_store.get_persona(core, p.id).capability == "read_only"
    assert core.events_for("persona", p.id)[-1]["fields"] == ["effort", "skills"]


@pytest.mark.parametrize(
    "noop", [{}, {"effort": None}, {"name": "Planner", "skills": []}]
)
def test_a_patch_that_changes_nothing_writes_nothing(core: Core, noop: dict) -> None:
    p = persona_store.create_persona(core, spec())
    events = len(core.events_for("persona", p.id))
    assert persona_store.patch_persona(core, p.id, noop) == p
    assert persona_store.get_persona(core, p.id).updated_at == p.updated_at
    assert len(core.events_for("persona", p.id)) == events


def test_concurrent_patches_of_different_fields_both_land(tmp_path: Path) -> None:
    path = tmp_path / "c.db"
    a, b = Core(connect(path)), Core(connect(path))
    p = persona_store.create_persona(a, spec())
    barrier = threading.Barrier(2)

    def patch(core: Core, changes: dict) -> None:
        barrier.wait()
        persona_store.patch_persona(core, p.id, changes)

    threads = [
        threading.Thread(target=patch, args=(a, {"effort": "low"})),
        threading.Thread(target=patch, args=(b, {"description": "d"})),
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    got = persona_store.get_persona(a, p.id)
    assert (got.effort, got.description) == ("low", "d")


def test_archive_hides_from_default_list_but_row_and_history_stay(core: Core) -> None:
    p = persona_store.create_persona(core, spec())
    assert persona_store.set_archived(core, p.id, True).archived is True
    assert persona_store.list_personas(core) == []
    assert [x.id for x in persona_store.list_personas(core, include_archived=True)] == [
        p.id
    ]
    assert persona_store.set_archived(core, p.id, False).archived is False
    with pytest.raises(PersonaConflict):  # an archived name stays reserved
        persona_store.set_archived(core, p.id, True)
        persona_store.create_persona(core, spec())


def test_snapshot_round_trips_as_json() -> None:
    s = PersonaSnapshot(
        None, "Legacy", "build", "claude", None, None, "", (), (), "build", (), "code"
    )
    assert PersonaSnapshot.from_json(s.to_json()) == s


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_model_means_the_runtime_default(blank: str) -> None:
    assert spec(model=blank).model is None
