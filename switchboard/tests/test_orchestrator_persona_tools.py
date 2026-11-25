"""The orchestrator's create_task/start_run with task modes and personas.

Failure modes pinned here:
1. An unknown or archived persona name creates a task anyway, or the error
   does not name the valid personas, so the model guesses again.
2. A persona of the wrong role for the mode (Builder for plan) is accepted.
3. A non-string `persona`/`mode`, or an unknown mode, raises or creates a task.
4. A mode whose default persona was archived silently runs without a role.
5. A Codex persona while no Codex runtime is registered creates a task that
   can never start.
6. An explicit `runtime` that contradicts the persona is silently overridden.
7. A tool-created task does not store the resolved persona id, or keeps a
   `default_runtime` different from the persona's runtime.
8. Old-style calls (no mode/persona) break, with or without personas seeded.
9. start_run checks `task.default_runtime` instead of the runtime the persona
   resolves to: a task whose default runtime is unavailable but whose persona's
   is gets refused; one whose persona's runtime is unavailable gets past the
   check.
10. A PersonaMismatch at start comes back as a generic "failed: PersonaMismatch"
    crash text instead of a readable tool error, or leaves a run behind.
11. The tool list grows a persona CRUD tool, or the persona schema carries an
    enum that goes stale when a persona is created.
12. The status snapshot does not list the live personas (the model would
    invent names), or lists archived ones.
"""

import json  # M4 Task 16

import pytest

from switchboard.core import persona_resolve, persona_store
from switchboard.core.persona_resolve import PersonaMismatch
from switchboard.core.persona_seed import seed_personas
from switchboard.core.personas import MODES
from switchboard.core.snapshot import status_snapshot
from switchboard.orchestrator.prompt import system_prompt
from switchboard.orchestrator.tools import TOOL_SPECS, OrchestratorTools
from tests.test_orchestrator_tools import (  # noqa: F401
    env,
    error_text,
    new_task,
    payload,
)
from tests.test_persona_resolution import duo, pid  # noqa: F401
from tests.workflow_fixtures import user_wake_context


@pytest.fixture
def seeded(env):  # noqa: F811
    seed_personas(env.core)
    return env


@pytest.fixture
def both(duo):  # noqa: F811
    """Claude and Codex runtimes registered, personas seeded."""

    async def send(text: str) -> None:
        return None

    # M4 final security review (I2), a deliberate change: a user-message wake.
    duo.tools = OrchestratorTools(duo.manager, send, wake=user_wake_context())
    return duo


def is_error(result) -> bool:
    return result.get("is_error") is True


def test_the_status_snapshot_lists_active_personas(seeded) -> None:
    rows = status_snapshot(seeded.core)["personas"]
    assert [r["name"] for r in rows] == [
        "Planner",
        "Builder",
        "Reviewer",
        "Stack Reviewer",
        "Helper Reviewer",  # P2c Task 3
        "Helper Researcher",  # P2c Task 3
        "Jam",  # 047: the Jam preset
    ]  # 087 final fix: never the Diagrammer (R8: it never runs as an agent)
    assert rows[0] == {
        "name": "Planner",
        "role": "plan",
        "runtime": "claude",
        "capability": "read_only",
    }
    builder = next(
        p for p in persona_store.list_personas(seeded.core) if p.name == "Builder"
    )
    persona_store.set_archived(seeded.core, builder.id, True)
    names = [r["name"] for r in status_snapshot(seeded.core)["personas"]]
    assert "Builder" not in names


def test_the_status_snapshot_without_personas(env) -> None:  # noqa: F811
    assert status_snapshot(env.core)["personas"] == []


def test_the_schema_has_mode_and_persona_and_the_list_is_still_closed() -> None:
    schema = dict((n, s) for n, _, s in TOOL_SPECS)["create_task"]
    assert schema["properties"]["mode"]["enum"] == list(MODES)
    assert schema["properties"]["persona"]["type"] == "string"
    assert "enum" not in schema["properties"]["persona"]
    assert schema["additionalProperties"] is False and "mode" not in schema["required"]
    assert "persona" not in schema["required"]
    # M4L Task 10, a deliberate change: + deliver_linear_issue.
    # M4b Task 13, a deliberate change: + create/rerun_stack_review.
    # yolo mode, a deliberate change: + propose_grant.
    # P2b Task 8, a deliberate change: + deliver_github_issue.
    # Orchestrator repo tools, a deliberate change: + sync_repo, github_read.
    # Orchestrator control, a deliberate change: + five control tools.
    # config changes, a deliberate change: + change_config.
    # Orchestrator push_branch, a deliberate change: + push_branch.
    # 031 Task 2, a deliberate change: + note, notebook_read.
    # 031 Task 3, a deliberate change: + request_plan_approval, ask_operator.
    # 031 Task 4, a deliberate change: + open_task, linear_read.
    # 031 Task 5, a deliberate change: + open_pr, finish.
    # 031 Task 6, a deliberate change: + spawn_agent, message_agent, stop_agent.
    # 031 Task 7, a deliberate change: + wait_for.
    # fullaccess, a deliberate change: + the chores and the two reads.
    # 041, a deliberate change: + add_repo.
    # 031 Task 14, a deliberate change: - create_delivery,
    # deliver_linear_issue, deliver_github_issue, amend_delivery.
    # orchestrator first, a deliberate change: + fetch_ref, gh_api, place_file.
    # 034 Task 5, a deliberate change: + record_gate_result.
    # M4 Task 16: + the three delivery tools; 050: + retry_task, resume_task,
    # start_over_task; 049: + install_mcp, remove_mcp
    # 052 Task 5, a deliberate change: + crew_drain, crew_undrain, crew_stop_all
    # direct mode, a deliberate change: + waive_plan
    # 032 Task 2, a deliberate change: + queue_study
    # 088 T15, a deliberate change: + crew_host_pause, crew_host_stop,
    # crew_host_resume
    # 088 T17, a deliberate change: + crew_loops, crew_fleet, crew_needs
    # 091 Task 7, a deliberate change: + create_issue
    assert len(TOOL_SPECS) == 63
    # end 031 Task 7
    # end 031 Task 6
    # end 031 Task 5
    # end 031 Task 4
    # end 031 Task 3
    # end 031 Task 2
    assert not any("persona" in name for name, _, _ in TOOL_SPECS)


def test_the_prompt_explains_mode_and_persona() -> None:
    text = system_prompt([])
    assert "mode" in text and "persona" in text
    assert "cannot change product source" in text


async def test_a_plan_task_gets_the_planner_and_a_read_only_run(seeded) -> None:
    call = new_task(title="Plan it", mode="plan", start=True)
    out = payload(await seeded.tools.create_task(call))
    assert (out["mode"], out["persona"]) == ("plan", "Planner")
    assert out["run_status"] == "running"
    spec, prompt = seeded.fake.started[0]
    assert spec.capability == "read_only" and ".switchboard/" in prompt
    task = seeded.core.get_task(out["task_id"])
    assert task.mode == "plan" and task.persona_id == pid(seeded.core, "Planner")
    assert task.default_runtime == "claude"


async def test_persona_names_are_matched_loosely(seeded) -> None:
    out = payload(await seeded.tools.create_task(new_task(persona="  builder ")))
    assert out["persona"] == "Builder"
    assert out == {
        "task_id": out["task_id"],
        "status": "draft",
        "mode": "code",
        "persona": "Builder",
    }
    assert seeded.core.get_task(out["task_id"]).persona_id == pid(
        seeded.core, "Builder"
    )


async def test_unknown_archived_and_wrong_role_personas_name_the_options(
    seeded,
) -> None:
    text = error_text(await seeded.tools.create_task(new_task(persona="Wizard")))
    assert "Wizard" in text and "Planner" in text and "Builder" in text
    assert "role" in error_text(
        await seeded.tools.create_task(new_task(persona="Builder", mode="plan"))
    )
    planner = pid(seeded.core, "Planner")
    persona_store.set_archived(seeded.core, planner, True)
    archived = error_text(
        await seeded.tools.create_task(new_task(persona="Planner", mode="plan"))
    )
    assert "Planner" in archived and "archived" in archived
    # The mode's only default persona is archived: refused, not run role-less.
    assert "plan" in error_text(await seeded.tools.create_task(new_task(mode="plan")))
    assert "mode" in error_text(await seeded.tools.create_task(new_task(mode="yolo")))
    assert seeded.core.list_tasks() == []


async def test_bad_argument_types_are_tool_errors(seeded) -> None:
    for bad in (
        {"persona": 7},
        {"mode": 7},
        {"persona": ["Planner"]},
        {"persona": "x" * 61},
    ):
        assert is_error(await seeded.tools.create_task(new_task(**bad)))
    assert seeded.core.list_tasks() == []


async def test_a_codex_persona_without_a_codex_runtime_is_refused(seeded) -> None:
    text = error_text(await seeded.tools.create_task(new_task(mode="review")))
    assert "codex" in text
    assert seeded.core.list_tasks() == []


async def test_a_runtime_that_contradicts_the_persona_is_refused(seeded) -> None:
    text = error_text(
        await seeded.tools.create_task(new_task(persona="Builder", runtime="codex"))
    )
    assert "Builder" in text and "codex" in text
    assert seeded.core.list_tasks() == []


async def test_a_tool_created_task_syncs_its_runtime_to_the_persona(both) -> None:
    out = payload(await both.tools.create_task(new_task(mode="review", start=True)))
    assert (out["mode"], out["persona"]) == ("review", "Reviewer")
    task = both.core.get_task(out["task_id"])
    assert task.persona_id == pid(both.core, "Reviewer")
    assert task.default_runtime == "codex"
    assert both.core.get_run(out["run_id"]).runtime == "codex"
    assert both.codex.started[0][0].capability == "read_only"
    assert both.claude.started == []


async def test_old_style_calls_keep_working_with_and_without_personas(
    env,  # noqa: F811
) -> None:
    unseeded = payload(await env.tools.create_task(new_task()))  # no personas
    assert unseeded == {
        "task_id": unseeded["task_id"],
        "status": "draft",
        "mode": "code",
        "persona": None,
    }
    assert env.core.get_task(unseeded["task_id"]).persona_id is None
    seed_personas(env.core)
    seeded_call = payload(await env.tools.create_task(new_task(title="B", start=True)))
    assert (seeded_call["mode"], seeded_call["persona"]) == ("code", "Builder")
    assert seeded_call["run_status"] == "running"
    queued = payload(await env.tools.create_task(new_task(title="C", queue=True)))
    assert queued["status"] == "queued" and queued["persona"] == "Builder"


async def test_start_run_uses_the_personas_runtime_not_default_runtime(
    seeded,
) -> None:
    """Reverse case: default_runtime is codex (not registered) but the task's
    persona runs on Claude, so start_run must start it."""
    task = seeded.core.create_task(
        "X", "app", runtime="codex", persona_id=pid(seeded.core, "Builder")
    )
    out = payload(await seeded.tools.start_run({"task_id": task.id}))
    assert out["run_status"] == "running"
    assert seeded.core.get_run(out["run_id"]).runtime == "claude"


async def test_start_run_refuses_a_persona_whose_runtime_is_unavailable(
    seeded,
) -> None:
    """default_runtime is claude (available) but the persona runs on Codex."""
    task = seeded.core.create_task(
        "X", "app", mode="review", persona_id=pid(seeded.core, "Reviewer")
    )
    text = error_text(await seeded.tools.start_run({"task_id": task.id}))
    assert "codex" in text and "failed:" not in text
    assert seeded.core.list_runs(task_id=task.id) == []
    assert seeded.core.get_task(task.id).status == "draft"


async def test_a_persona_mismatch_on_start_run_is_a_readable_error(seeded) -> None:
    # No review persona on claude (the Reviewer is Codex) and none chosen.
    task = seeded.core.create_task("X", "app", mode="review")
    text = error_text(await seeded.tools.start_run({"task_id": task.id}))
    assert "could not start" in text and "no persona for mode review" in text
    assert "PersonaMismatch" not in text
    # An explicit persona of the wrong role for the task's mode.
    wrong = seeded.core.create_task(
        "Y", "app", mode="plan", persona_id=pid(seeded.core, "Builder")
    )
    text = error_text(await seeded.tools.start_run({"task_id": wrong.id}))
    assert "could not start" in text and "role" in text
    assert seeded.core.list_runs() == []
    assert seeded.fake.started == []


async def test_a_persona_mismatch_inside_start_is_a_readable_error(
    seeded, monkeypatch
) -> None:
    """Even if resolution changes between create and start (a persona edited
    concurrently), `_start` answers with a tool error, not a crash text."""

    def refuse(*args, **kwargs):
        raise PersonaMismatch("persona Builder has role plan; mode code needs build")

    monkeypatch.setattr(persona_resolve, "snapshot_for", refuse)
    result = await seeded.tools.create_task(new_task(start=True))
    # M4 Task 16 (spec §11.5 carry-over): the task exists, so the refused
    # start comes back with its id and the readable error, not a tool error.
    # M4 final product: pinned explicitly (the pre-M4 `error_text` asserted
    # the opposite).
    assert is_error(result) is False
    body = json.loads(result["content"][0]["text"])
    text = body["error"]
    assert "could not start" in text and "has role plan" in text
    assert "create_task failed" not in text
    assert body["status"] == "draft" and "do not create it again" in body["note"]
    assert seeded.core.list_runs() == []


async def test_the_default_persona_prefers_a_runtime_that_can_run(seeded) -> None:
    """M3b final review P2: no Codex runtime or account here, so a default
    review task picks an operator-created Claude review persona over the
    seeded Codex Reviewer (created first)."""
    from switchboard.core.personas import PersonaSpec

    persona_store.create_persona(
        seeded.core,
        PersonaSpec(
            name="Claude Reviewer",
            role="review",
            runtime="claude",
            capability="read_only",
            instructions="Review it.",
        ),
    )
    out = payload(await seeded.tools.create_task(new_task(mode="review")))
    assert out["persona"] == "Claude Reviewer"


# M3b final review P5 (and the Task 8 minors).
async def test_persona_names_use_the_stores_name_key(seeded) -> None:
    """NFKC then casefold, as the store's clash check, the API and the CLI:
    a fullwidth P (U+FF30) names the Planner."""
    out = payload(
        await seeded.tools.create_task(new_task(mode="plan", persona="\uff30lanner"))
    )
    assert out["persona"] == "Planner"


async def test_a_huge_mode_is_refused_without_echoing_it(seeded) -> None:
    text = error_text(await seeded.tools.create_task(new_task(mode="m" * 20000)))
    assert len(text) < 200 and "mode" in text
    assert seeded.core.list_tasks() == []


async def test_the_unknown_persona_error_lists_at_most_20_names(seeded) -> None:
    from switchboard.core.personas import PersonaSpec

    for i in range(25):
        persona_store.create_persona(
            seeded.core,
            PersonaSpec(
                name=f"Builder {i:02d}",
                role="build",
                runtime="claude",
                capability="build",
                instructions="",
            ),
        )
    text = error_text(await seeded.tools.create_task(new_task(persona="Wizard")))
    names = text.split("personas: ", 1)[1]
    assert names.count(", ") == 19  # 20 names
    # P2c Task 3: six presets (the two helper personas); 047: seven (Jam)
    # 087 final fix: still seven, the Diagrammer is never listed
    assert "Planner" in names and "Builder 12" in names
    assert "Builder 13" not in names and "Diagrammer" not in names
    assert names.endswith("…and 12 more")  # 32 nameable personas


async def test_the_diagrammer_is_never_spawnable(seeded) -> None:
    """087 R8: the doc-pages job reads the Diagrammer's instructions; it never
    runs as an agent, so create_task cannot name it."""
    text = error_text(await seeded.tools.create_task(new_task(persona="Diagrammer")))
    assert "unknown persona 'Diagrammer'" in text
    assert "Diagrammer" not in text.split("personas: ", 1)[1]
    assert seeded.core.list_tasks() == []
    seeded_keys = {p.seed_key for p in persona_store.list_personas(seeded.core)}
    assert "diagrammer" in seeded_keys  # still seeded


# M3b final review P7: the snapshot says what each queued task and run is
# for (mode, persona), and how many personas there are beyond the cap.
async def test_the_snapshot_shows_mode_and_persona_of_queue_and_runs(
    seeded,
) -> None:
    run = payload(
        await seeded.tools.create_task(new_task(title="P", mode="plan", start=True))
    )
    queued = payload(await seeded.tools.create_task(new_task(title="Q", queue=True)))
    old = seeded.core.create_task("Old", "app", queued=True)  # pre-M3b shape
    snap = status_snapshot(seeded.core)
    by_task = {r["task_id"]: r for r in snap["runs"]}
    assert by_task[run["task_id"]]["mode"] == "plan"
    assert by_task[run["task_id"]]["persona"] == "Planner"
    queue = {t["task_id"]: t for t in snap["queue"]}
    assert (queue[queued["task_id"]]["mode"], queue[queued["task_id"]]["persona"]) == (
        "code",
        "Builder",
    )
    assert (queue[old.id]["mode"], queue[old.id]["persona"]) == ("code", None)
    assert snap["personas_total"] == 7  # P2c, 047 (087: never the Diagrammer)


def test_the_snapshot_caps_personas_and_the_prompt_says_so(seeded) -> None:
    from switchboard.core.personas import PersonaSpec
    from switchboard.core.snapshot import LIST_CAP

    for i in range(LIST_CAP):
        persona_store.create_persona(
            seeded.core,
            PersonaSpec(
                name=f"Builder {i:02d}",
                role="build",
                runtime="claude",
                capability="build",
                instructions="",
            ),
        )
    snap = status_snapshot(seeded.core)
    assert len(snap["personas"]) == LIST_CAP
    assert snap["personas_total"] == LIST_CAP + 7  # 087: never the Diagrammer
    text = " ".join(system_prompt([]).split())
    assert f"at most {LIST_CAP} personas" in text and "personas_total" in text
