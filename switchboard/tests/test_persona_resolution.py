from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import AccountConfig, Config
from switchboard.core import capacity, persona_store
from switchboard.core.persona_resolve import (
    PersonaMismatch,
    choose_for_new_task,
    effective_capability,
    legacy_snapshot,
    snapshot_for,
)
from switchboard.core.persona_seed import seed_personas
from switchboard.core.personas import PersonaSnapshot
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def duo(tmp_path: Path, config: Config) -> SimpleNamespace:
    """Claude + Codex fakes, three accounts, the four seeded personas."""
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa")
    )
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    seed_personas(core)
    capacity.sync_accounts(core, config.accounts)
    claude, codex = FakeRuntime(), FakeRuntime()
    manager = RunManager(core, config, {"claude": claude, "codex": codex})
    claude.callbacks = codex.callbacks = manager
    return SimpleNamespace(
        core=core,
        manager=manager,
        claude=claude,
        codex=codex,
        config=config,
        db=tmp_path / "db.sqlite",
    )


def pid(core: Core, name: str) -> str:
    return next(
        p.id
        for p in persona_store.list_personas(core, include_archived=True)
        if p.name == name
    )


def test_modes_pick_their_default_persona(duo) -> None:
    c = duo.core
    for mode, name, runtime in [
        ("code", "Builder", "claude"),
        ("deliver", "Builder", "claude"),
        ("plan", "Planner", "claude"),
        ("review", "Reviewer", "codex"),
        ("review_stack", "Stack Reviewer", "claude"),
    ]:
        persona, rt = choose_for_new_task(c, mode=mode, persona_id=None, runtime=None)
        assert (persona.name, rt) == (name, runtime), mode


@pytest.mark.parametrize(
    "mode, name, runtime, message",
    [
        ("plan", "Builder", None, "role"),  # wrong role for the mode
        ("code", "Planner", None, "role"),
        ("code", "Builder", "codex", "runs on claude"),
        ("review", "Reviewer", "claude", "runs on codex"),
    ],
)
def test_incompatible_choices_are_refused(duo, mode, name, runtime, message) -> None:
    with pytest.raises(PersonaMismatch, match=message):
        choose_for_new_task(
            duo.core, mode=mode, persona_id=pid(duo.core, name), runtime=runtime
        )


def test_unknown_mode_unknown_and_archived_persona(duo) -> None:
    with pytest.raises(ValueError, match="mode"):
        duo.core.create_task("t", "app", mode="yolo")
    with pytest.raises(PersonaMismatch, match="unknown persona"):
        choose_for_new_task(duo.core, mode="code", persona_id="p_nope", runtime=None)
    persona_store.set_archived(duo.core, pid(duo.core, "Builder"), True)
    with pytest.raises(PersonaMismatch, match="archived"):
        choose_for_new_task(
            duo.core, mode="code", persona_id=pid(duo.core, "Builder"), runtime=None
        )


def test_codex_code_task_without_a_codex_builder_uses_the_legacy_snapshot(
    duo,
) -> None:
    persona, rt = choose_for_new_task(
        duo.core, mode="code", persona_id=None, runtime="codex"
    )
    assert (persona, rt) == (None, "codex")
    snap = legacy_snapshot("codex", "build", "code")
    assert (snap.capability, snap.instructions, snap.persona_id) == ("build", "", None)


def test_read_only_mode_wins_over_whatever_the_row_says(duo) -> None:
    assert effective_capability("plan", "build") == "read_only"
    assert effective_capability("code", "read_only") == "read_only"
    assert effective_capability("code", "build") == "build"
    duo.core.conn.execute("UPDATE personas SET capability='build' WHERE name='Planner'")
    task = duo.core.create_task("t", "app", mode="plan")
    snap = snapshot_for(duo.core, task)
    assert snap.capability == "read_only"


async def test_a_run_keeps_the_persona_it_started_with(duo) -> None:
    task = duo.core.create_task("t", "app", mode="code")
    run = await duo.manager.start_task(task.id)
    before = duo.manager._spec(run)
    assert (run.role, before.capability, before.runtime) == ("build", "build", "claude")
    assert before.instructions.startswith("You are the Builder")
    assert before.model == duo.config.settings.default_model("claude")
    persona_store.patch_persona(
        duo.core,
        pid(duo.core, "Builder"),
        {"instructions": "NEW TEXT", "effort": "low", "model": "other-model"},
    )
    assert duo.manager._spec(duo.core.get_run(run.id)) == before
    reborn = RunManager(
        Core(connect(duo.db)), duo.config, {"claude": duo.claude}
    )  # restart
    assert reborn._spec(reborn.core.get_run(run.id)) == before
    later = await duo.manager.start_task(duo.core.create_task("u", "app").id)
    spec = duo.manager._spec(later)
    assert (spec.instructions, spec.effort, spec.model) == (
        "NEW TEXT",
        "low",
        "other-model",
    )


async def test_an_explicit_archived_persona_still_runs_its_existing_task(duo) -> None:
    task = duo.core.create_task(
        "t", "app", mode="code", persona_id=pid(duo.core, "Builder")
    )
    persona_store.set_archived(duo.core, pid(duo.core, "Builder"), True)
    run = await duo.manager.start_task(task.id)
    assert duo.manager._spec(run).instructions.startswith("You are the Builder")


async def test_read_only_mode_with_no_persona_is_parked_not_started(duo) -> None:
    for p in persona_store.list_personas(duo.core):
        if p.role == "plan":
            persona_store.set_archived(duo.core, p.id, True)
    task = duo.core.create_task("t", "app", mode="plan", queued=True)
    assert await duo.manager.pump_queue() == []
    assert duo.core.get_task(task.id).status == "draft"
    assert any(
        e["kind"] == "task.start_failed" for e in duo.core.events_for("task", task.id)
    )
    with pytest.raises(PersonaMismatch):
        await duo.manager.start_task(task.id)


async def test_preferred_account_first_then_fallback(duo) -> None:
    persona_store.patch_persona(
        duo.core,
        pid(duo.core, "Builder"),
        {"preferred_accounts": ["claude-b", "claude-a"]},
    )
    run = await duo.manager.start_task(duo.core.create_task("t", "app").id)
    assert run.account == "claude-b"
    capacity.mark_unusable(duo.core, "claude-b")
    run2 = await duo.manager.start_task(duo.core.create_task("u", "app").id)
    assert run2.account == "claude-a"


async def test_a_pre_m3b_run_has_a_legacy_snapshot(duo) -> None:
    task = duo.core.create_task("t", "app")
    run = await duo.manager.start_task(task.id)
    duo.core.conn.execute("UPDATE runs SET persona_json = NULL WHERE id = ?", (run.id,))
    spec = duo.manager._spec(duo.core.get_run(run.id))
    assert (spec.capability, spec.instructions) == ("build", "")


async def test_task_prompt_for_read_only_modes_forbids_commits(duo) -> None:
    run = await duo.manager.start_task(
        duo.core.create_task("Plan it", "app", mode="plan").id
    )
    prompt = duo.claude.started[-1][1]
    assert ".switchboard/" in prompt and "Commit your work" not in prompt
    assert run.role == "plan"


# Not in the plan: the seeded Builder names `superpowers`, which this host has
# no plugin directory for (and which the scan rejects as shipped). Resolution
# must not refuse to start the run over it; the snapshot keeps what the persona
# said, and the effective setup (Task 5) drops and reports the plugin.
async def test_a_persona_plugin_missing_on_this_host_does_not_stop_the_run(
    duo,
) -> None:
    assert duo.config.settings.plugin_dir is None
    task = duo.core.create_task("t", "app", mode="code")
    run = await duo.manager.start_task(task.id)
    assert run is not None and run.status == "running"
    snap = PersonaSnapshot.from_json(duo.core.get_run(run.id).persona_json)
    assert snap.plugins == ("superpowers",)
    assert duo.core.events_for("task", task.id)[0]["mode"] == "code"
