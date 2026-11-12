"""Seeded persona presets (M3b Task 2).

Failure modes pinned here: the committed seed is invalid (caught here, never
in production); seeding twice duplicates presets; reseeding recreates or
overwrites a preset the operator renamed, edited or archived; an operator
persona already holding a preset name (in any case) is overwritten or makes
startup fail, including when "<name> (preset)" is taken too; a malformed seed
(bad persona, duplicate or missing seed_key, wrong shape) passes silently.
"""

from pathlib import Path

import pytest

from switchboard.core import persona_store
from switchboard.core.persona_seed import SEED_PATH, load_seed, seed_personas
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core

PRESETS = ["Planner", "Builder", "Reviewer", "Stack Reviewer"]
# P2c Task 3: the two helper personas (decision H7), seeded after the four.
HELPERS = ["Helper Reviewer", "Helper Researcher"]
PRESETS = [*PRESETS, *HELPERS]
# end P2c Task 3
PRESETS = [*PRESETS, "Scout"]  # P5a Task 5: Scout, seeded last
PAIR = ["Pair Author", "Pair Reviewer"]  # Pair Task 8
PRESETS = [*PRESETS, *PAIR]
PRESETS = [*PRESETS, "Jam"]  # 047 Task 2: the jam agent, seeded last
PRESETS = [*PRESETS, "Diagrammer"]  # 087 T1: doc pages, seeded last


def test_the_committed_seed_is_valid_and_has_the_four_presets() -> None:
    seed = load_seed()
    assert [s.name for _, s in seed] == PRESETS
    by_key = {k: s for k, s in seed}
    assert by_key["planner"].capability == "read_only"
    assert by_key["planner"].role == "plan"
    assert by_key["builder"].capability == "build"
    # builders decide: the Builder makes routine choices itself
    builder = " ".join(by_key["builder"].instructions.split())
    assert "Decide routine choices yourself" in builder
    assert "ask only for scope, risk, money or taste" in builder
    assert by_key["reviewer"].runtime == "codex" and by_key["reviewer"].plugins == []
    assert by_key["stack_reviewer"].role == "review_stack"
    assert all(s.model is None for s in by_key.values())  # runtime default
    assert all(s.instructions for s in by_key.values())
    # P2c Task 3
    assert (by_key["helper-reviewer"].role, by_key["helper-researcher"].role) == (
        "review",
        "plan",
    )
    assert {by_key[k].capability for k in ("helper-reviewer", "helper-researcher")} == {
        "read_only"
    }
    # end P2c Task 3


def test_seeding_is_idempotent(core: Core) -> None:
    assert seed_personas(core) == PRESETS
    assert seed_personas(core) == []
    personas = persona_store.list_personas(core)
    assert (
        len(personas) == 11
    )  # 087 T1: Diagrammer; P2c Task 3; P5a Task 5: Scout; Pair Task 8; 047
    assert {p.seed_key for p in personas} == {
        "planner",
        "builder",
        "reviewer",
        "stack_reviewer",
        "helper-reviewer",  # P2c Task 3
        "helper-researcher",  # P2c Task 3
        "scout",  # P5a Task 5
        "pair-author",  # Pair Task 8
        "pair-reviewer",  # Pair Task 8
        "jam",  # 047 Task 2
        "diagrammer",  # 087 T1
    }


def test_operator_edits_renames_and_archives_survive_reseeding(core: Core) -> None:
    seed_personas(core)
    planner = next(p for p in persona_store.list_personas(core) if p.name == "Planner")
    persona_store.patch_persona(
        core, planner.id, {"name": "Architect", "effort": "low"}
    )
    builder = next(p for p in persona_store.list_personas(core) if p.name == "Builder")
    persona_store.set_archived(core, builder.id, True)
    assert seed_personas(core) == []
    names = {
        p.name: p for p in persona_store.list_personas(core, include_archived=True)
    }
    assert set(names) == {
        "Architect", "Builder", "Reviewer", "Stack Reviewer", *HELPERS,  # P2c T3
        "Scout",  # P5a Task 5
        "Pair Author", "Pair Reviewer",  # Pair Task 8
        "Jam",  # 047 Task 2
        "Diagrammer",  # 087 T1
    }  # fmt: skip
    assert names["Architect"].effort == "low" and names["Builder"].archived


def test_an_operator_persona_with_a_preset_name_is_not_overwritten(core: Core) -> None:
    mine = persona_store.create_persona(
        core,
        PersonaSpec(
            name="planner",
            role="plan",
            runtime="claude",
            capability="read_only",
            instructions="mine",
        ),
    )
    assert "Planner (preset)" in seed_personas(core)
    assert persona_store.get_persona(core, mine.id).instructions == "mine"
    assert persona_store.get_persona(core, mine.id).seed_key is None


def test_a_taken_preset_fallback_name_does_not_stop_startup(core: Core) -> None:
    for name in ("Planner", "Planner (preset)"):
        persona_store.create_persona(
            core,
            PersonaSpec(
                name=name, role="plan", runtime="claude", capability="read_only"
            ),
        )
    assert "Planner (preset 2)" in seed_personas(core)
    assert seed_personas(core) == []


@pytest.mark.parametrize(
    "text, match",
    [
        (
            "personas:\n  - seed_key: x\n    name: X\n    role: plan\n"
            "    runtime: claude\n    capability: build\n",
            "x",
        ),
        (
            "personas:\n"
            "  - {seed_key: a, name: A, role: build, runtime: claude,"
            " capability: build}\n"
            "  - {seed_key: a, name: B, role: build, runtime: claude,"
            " capability: build}\n",
            "twice",
        ),
        (
            "personas:\n"
            "  - {name: A, role: build, runtime: claude, capability: build}\n",
            "seed_key",
        ),
        ("personas: nope\n", "list"),
        ("- just a list\n", "personas"),
        ("personas:\n  - just a string\n", "mapping"),
        ("personas: [\n", "YAML"),
    ],
)
def test_a_malformed_seed_fails_loudly(tmp_path: Path, text: str, match: str) -> None:
    bad = tmp_path / "seed.yaml"
    bad.write_text(text)
    with pytest.raises(ValueError, match=match):
        load_seed(bad)


def test_the_seed_ships_as_package_data() -> None:
    assert SEED_PATH.is_file()
    pyproject = Path(__file__).parent.parent / "pyproject.toml"
    assert '"personas_seed.yaml"' in pyproject.read_text()


def test_a_concurrent_seeder_does_not_crash_startup(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another daemon seeds "planner" after this one read the seed_keys but
    before it creates the preset: the unique seed_key index fires and this
    seeder skips the preset instead of failing startup."""
    real_create = persona_store.create_persona
    raced: list[str] = []

    def racing_create(core_, spec, *, seed_key=None):
        if seed_key == "planner" and not raced:
            raced.append(seed_key)
            core_.conn.execute(
                "INSERT INTO personas (id, name, role, runtime, capability,"
                " seed_key, created_at, updated_at)"
                " VALUES ('p_other', 'Planner', 'plan', 'claude', 'read_only',"
                " 'planner', '2026-10-02T00:00:00Z', '2026-10-02T00:00:00Z')"
            )
        return real_create(core_, spec, seed_key=seed_key)

    monkeypatch.setattr(persona_store, "create_persona", racing_create)
    created = seed_personas(core)
    assert raced == ["planner"]
    assert created == [
        "Builder", "Reviewer", "Stack Reviewer", *HELPERS, "Scout", *PAIR, "Jam",  # 047
        "Diagrammer",  # 087 T1
    ]  # fmt: skip
    planners = [p for p in persona_store.list_personas(core) if p.seed_key == "planner"]
    assert [p.id for p in planners] == ["p_other"]
    assert seed_personas(core) == []


def test_every_fallback_name_taken_skips_the_preset_with_a_warning(
    core: Core, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ["Planner", "Planner (preset)"] + [
        f"Planner (preset {n})" for n in range(2, 11)
    ]:
        persona_store.create_persona(
            core,
            PersonaSpec(
                name=name, role="plan", runtime="claude", capability="read_only"
            ),
        )
    with caplog.at_level("WARNING"):
        assert seed_personas(core) == [  # P2c Task 3: *HELPERS
            "Builder", "Reviewer", "Stack Reviewer", *HELPERS, "Scout", *PAIR,
            "Jam",  # 047 Task 2
            "Diagrammer",  # 087 T1
        ]  # fmt: skip
    assert any("planner" in r.getMessage() for r in caplog.records), caplog.records
    assert not any(p.seed_key == "planner" for p in persona_store.list_personas(core))


# 015: manual runs get the ported Harness lines too (composed agents get them
# from compose/agents.py, which ignores persona instructions)
def test_the_seeds_carry_the_ported_harness_lines() -> None:
    by_key = {k: " ".join(s.instructions.split()) for k, s in load_seed()}
    for phrase in ("foreground with a timeout", "smallest correct fix",
                   "name the cases you skipped"):  # fmt: skip
        assert phrase in by_key["builder"], phrase
    for phrase in ("root cause or the requirement", "end-to-end first",
                   "never broaden"):  # fmt: skip
        assert phrase in by_key["planner"], phrase
    for phrase in ("hypothetical callers", "target documents"):
        assert phrase in by_key["reviewer"], phrase


# end 015
