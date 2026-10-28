"""M4 Task 1: migration 4, model fields, Core helpers and delivery config.

Failure modes pinned here (written before the code, AGENTS.md):
1. a pre-M4 database (version 3: a task, a run, a run question, a held
   reservation) loses a row on migration, or a new column without a dataclass
   field makes every `Task.from_row`/`Run.from_row` raise `TypeError`;
2. a second process that already migrated to 4 migrates again;
3. two open steps, or two pending workflow questions, for one workflow;
4. `create_task` without `workflow` writes anything but `manual`;
   `_insert_task` runs outside a transaction;
5. `_set_run_status_tx(..., "done")` releases more (or less) than the run's
   own claim; `_set_task_status_tx`/`_record_message_tx` run outside a
   transaction or survive its rollback;
6. `get_question` misses a workflow question or stops raising `NotFound`;
   `pending_questions()` returns a workflow question (its callers dereference
   `run_id`);
7. config: argv given as a shell string, a cwd outside the checkout, a zero
   timeout, duplicate command names, unknown keys under `validation`, a
   malformed GitHub slug, or a server-mode validation without the check-worker
   hop, are accepted; a repo without the new keys stops loading.
"""

import sqlite3

import pytest
from pydantic import ValidationError

from switchboard.config import Config, RepoConfig, ValidationCommand
from switchboard.core.migrations import MIGRATIONS, migrate
from switchboard.core.models import (
    QUESTION_KINDS,
    WORKFLOW_KINDS,
    WORKFLOW_KINDS_STARTABLE,
    Run,
    Task,
)
from switchboard.core.service import Core, NotFound
from switchboard.core.store import SCHEMA, connect


def _old_db(path):
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrate(conn, [m for m in MIGRATIONS if m[0] <= 3])  # a build before M4
    conn.execute(
        "INSERT INTO tasks (id, title, body, repo, status, phase, default_runtime,"
        " created_at, mode) VALUES ('t_old', 'old', '', 'app', 'active',"
        " 'brainstorm', 'claude', '2026-10-01T00:00:00+00:00', 'deliver')"
    )
    conn.execute(
        "INSERT INTO runs (id, task_id, runtime, role, status, last_activity_at,"
        " created_at) VALUES ('r_old', 't_old', 'claude', 'build', 'running',"
        " '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO questions (id, run_id, kind, body_json, status, created_at)"
        " VALUES ('q_old', 'r_old', 'decision', '{}', 'pending',"
        " '2026-10-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO reservations (id, task_id, run_id, holder, claimed_at)"
        " VALUES ('rsv_old', 't_old', 'r_old', 'start', '2026-10-01T00:00:00+00:00')"
    )
    return conn


def test_pre_m4_database_keeps_every_row_and_reads_manual(tmp_path):
    _old_db(tmp_path / "db.sqlite").close()
    core = Core(connect(tmp_path / "db.sqlite"))  # this build migrates to 4
    task = core.get_task("t_old")
    assert (task.workflow, task.mode) == ("manual", "deliver")
    assert core.get_run("r_old").step_id is None
    assert core.get_question("q_old").run_id == "r_old"
    assert isinstance(task, Task) and isinstance(core.get_run("r_old"), Run)
    held = core.held_reservation("t_old")
    assert held is not None and held.run_id == "r_old"
    assert [q.id for q in core.pending_questions()] == ["q_old"]


def test_migrating_twice_is_a_no_op(tmp_path):
    # M4L Task 1: migration 5 exists now; this pins M4's build (versions up
    # to 4) on a raw connection, since `connect` migrates to the latest.
    m4 = [m for m in MIGRATIONS if m[0] <= 4]

    def raw():
        conn = sqlite3.connect(tmp_path / "db.sqlite", isolation_level=None)
        conn.executescript(SCHEMA)
        return conn

    conn = raw()
    assert migrate(conn, m4) == m4[-1][0] == 4
    conn.close()
    conn = raw()  # a second process: already at 4
    assert migrate(conn, m4) == 4
    # end M4L Task 1


def test_kind_constants():
    assert QUESTION_KINDS[-1] == "routine"
    assert set(QUESTION_KINDS) >= {"permission", "approval", "decision", "failure"}
    # M4b Task 1 (deliberate): M4b appends `review_stack`; M4's two kinds
    # stay first and unchanged.
    assert WORKFLOW_KINDS[:2] == ("manual", "deliver")
    # Pair Task 1
    # 031 Task 1: design B appends `composed`
    # 031 Task 14: Pair is retired (migration 27); `deliver` stays a kind its
    # history rows carry, never one a new task gets
    assert WORKFLOW_KINDS == ("manual", "deliver", "review_stack", "composed")
    assert WORKFLOW_KINDS_STARTABLE == ("manual", "review_stack", "composed")
    # end 031 Task 1
    # end M4b Task 1


def _workflow(core: Core, task_id: str) -> str:
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflows (id, task_id, kind, version, status, personas_json,"
            " cycle_cap, branch, base_ref, repo_slug, created_at, updated_at)"
            " VALUES ('wf_1', ?, 'deliver', 1, 'active', '{}', 5, 'sb/x', 'main',"
            " 'o/r', 'now', 'now')",
            (task_id,),
        )
    return "wf_1"


def test_one_open_step_and_one_pending_workflow_question(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.create_task("t", "app")
    wf = _workflow(core, task.id)
    ins = (
        "INSERT INTO workflow_steps (id, workflow_id, seq, kind, state, created_at)"
        " VALUES (?, ?, ?, 'plan', ?, 'now')"
    )
    with core.tx():
        core.conn.execute(ins, ("st_1", wf, 1, "running"))
    with pytest.raises(sqlite3.IntegrityError), core.tx():
        core.conn.execute(ins, ("st_2", wf, 2, "pending"))
    with core.tx():
        core.conn.execute(ins, ("st_3", wf, 3, "succeeded"))  # closed steps: fine
    q = (
        "INSERT INTO workflow_questions (id, workflow_id, kind, body_json, status,"
        " created_at) VALUES (?, ?, 'approval', '{}', 'pending', 'now')"
    )
    with core.tx():
        core.conn.execute(q, ("q_w1", wf))
    with pytest.raises(sqlite3.IntegrityError), core.tx():
        core.conn.execute(q, ("q_w2", wf))


def test_workflow_questions_are_found_but_not_in_pending_questions(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.create_task("t", "app")
    wf = _workflow(core, task.id)
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind, body_json,"
            " status, created_at) VALUES ('q_w', ?, NULL, 'approval',"
            " '{\"gate\": \"plan\"}', 'pending', '2026-10-04T00:00:00+00:00')",
            (wf,),
        )
    q = core.get_question("q_w")
    assert (q.run_id, q.workflow_id, q.body["gate"]) == (None, wf, "plan")
    assert core.pending_questions() == []
    assert [x.id for x in core.pending_workflow_questions()] == ["q_w"]
    assert [x.id for x in core.all_pending_questions()] == ["q_w"]
    with pytest.raises(NotFound):
        core.get_question("q_nope")


def test_all_pending_questions_merges_both_tables_oldest_first(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.create_task("t", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    wf = _workflow(core, task.id)
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, kind, body_json,"
            " status, created_at) VALUES ('q_w', ?, 'failure', '{}', 'pending',"
            " '2000-01-01T00:00:00+00:00')",
            (wf,),
        )
    rq = core.raise_question(run.id, "decision", {"text": "?"})
    assert [q.id for q in core.all_pending_questions()] == ["q_w", rq.id]
    assert [q.id for q in core.pending_questions()] == [rq.id]


def test_create_task_defaults_to_manual_and_insert_needs_a_transaction(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    assert core.create_task("t", "app").workflow == "manual"
    with pytest.raises(AssertionError):
        core._insert_task(
            "t_x", "t", "app", body="", linear_id=None, runtime="claude",
            queued=False, mode="deliver", persona_id=None, workflow="deliver",
        )  # fmt: skip
    with core.tx():
        core._insert_task(
            "t_y", "t", "app", body="", linear_id=None, runtime="claude",
            queued=False, mode="review_stack", persona_id=None,
            workflow="review_stack",
        )  # fmt: skip
    assert core.get_task("t_y").workflow == "review_stack"
    with pytest.raises(ValueError):
        core.create_task("t", "app", workflow="bogus")
    # 031 Task 14: Deliver's rows load, but no new one is written
    with pytest.raises(ValueError, match="replaced by composed tasks"), core.tx():
        core._insert_task(
            "t_z", "t", "app", body="", linear_id=None, runtime="claude",
            queued=False, mode="deliver", persona_id=None, workflow="deliver",
        )  # fmt: skip
    with pytest.raises(NotFound):
        core.get_task("t_z")
    created = [e for e in core.events_for("task", "t_y") if e["kind"] == "task.created"]
    assert created[0]["workflow"] == "review_stack"


def test_set_run_status_tx_releases_only_the_runs_claim(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.create_task("t", "app")
    other = core.create_task("u", "app")
    assert core.claim_workspace(task.id, holder="start")
    assert core.claim_workspace(other.id, holder="start")
    run = core.create_run(
        task.id, "claude", "plan", "claude-a", "/w", "sb/x",
        bind_reservation=True, step_id="st_9",
    )  # fmt: skip
    assert run.step_id == "st_9"
    created = [e for e in core.events_for("run", run.id) if e["kind"] == "run.created"]
    assert created[0]["step_id"] == "st_9"
    with pytest.raises(AssertionError):
        core._set_run_status_tx(run.id, "done")
    with core.tx():
        core._set_run_status_tx(run.id, "done", reason="output accepted")
    assert core.held_reservation(task.id) is None
    assert core.held_reservation(other.id) is not None
    assert core.get_run(run.id).status == "done"


def test_run_created_event_has_no_step_id_for_manual_runs(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.create_task("t", "app")
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "sb/x")
    assert run.step_id is None
    created = [e for e in core.events_for("run", run.id) if e["kind"] == "run.created"]
    assert "step_id" not in created[0]


def test_task_status_and_message_tx_roll_back_together(tmp_path):
    # Plan review I10/I13: the manual action and deliver_tx write these inside
    # their own transaction; a failure later in it leaves neither behind.
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.create_task("t", "app")
    with pytest.raises(AssertionError):
        core._record_message_tx("core_to_user", "telegram", "PR opened")
    with pytest.raises(AssertionError):
        core._set_task_status_tx(task.id, "queued")
    with pytest.raises(RuntimeError), core.tx():
        core._set_task_status_tx(task.id, "queued")
        core._record_message_tx("core_to_user", "telegram", "PR opened")
        raise RuntimeError("later step failed")
    assert core.get_task(task.id).status == "draft"
    assert core.undelivered_messages("core_to_user", "telegram") == []
    with core.tx():
        mid = core._record_message_tx("core_to_user", "telegram", "PR opened")
    assert core.get_message(mid).text == "PR opened"


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "unit", "run": "uv run pytest"},
        {"name": "unit", "run": ["pytest"], "cwd": "../x"},
        {"name": "unit", "run": ["pytest"], "cwd": "/abs"},
        {"name": "unit", "run": ["pytest"], "timeout_seconds": 0},
        {"name": "Unit!", "run": ["pytest"]},
        {"name": "unit", "run": ["pytest"], "shell": True},
        {"name": "unit", "run": []},
        {"name": "unit", "run": ["py\0test"]},
    ],
)
def test_validation_command_refusals(bad):
    with pytest.raises(ValidationError):
        ValidationCommand(**bad)


def test_repo_config_new_keys(tmp_path):
    base = {"alias": "app", "path": str(tmp_path)}
    plain = RepoConfig(**base)
    assert plain.validation is None and plain.github is None
    assert plain.publish.draft is False and plain.review.checklist is None
    r = RepoConfig(
        **base,
        github="Octo/App.git",
        validation={"commands": [{"name": "unit", "run": ["pytest"]}]},
        publish={"draft": True},
    )
    assert (r.github, r.validation.commands[0].cwd, r.publish.draft) == (
        "Octo/App",
        ".",
        True,
    )
    assert r.validation.macos_network is False
    for slug in ("a/b/c", "-/.", "a", "a/..", "a/."):
        with pytest.raises(ValidationError, match="github"):
            RepoConfig(**base, github=slug)
    with pytest.raises(ValidationError, match="unique"):
        RepoConfig(
            **base,
            validation={
                "commands": [
                    {"name": "unit", "run": ["a"]},
                    {"name": "unit", "run": ["b"]},
                ]
            },
        )
    with pytest.raises(ValidationError, match="extra"):
        RepoConfig(**base, validation={"commands": [], "extra": 1})
    with pytest.raises(ValidationError, match="checklist"):
        RepoConfig(**base, review={"checklist": "../secret"})


def _config(tmp_path, *, settings=None, validation=None) -> dict:
    repo = {"alias": "app", "path": str(tmp_path)}
    if validation is not None:
        repo["validation"] = validation
    return {
        "settings": {
            "db_path": str(tmp_path / "db.sqlite"),
            "worktree_root": str(tmp_path / "wt"),
            "tailscale_login": "op@example.com",
            **(settings or {}),
        },
        "accounts": [],
        "repos": [repo],
    }


def test_check_worker_cli_required_in_server_mode_with_validation(tmp_path):
    server = {"worker_user": "sbwork", "worker_cli": "/usr/local/bin/worker-cli"}
    checks = {"commands": [{"name": "unit", "run": ["pytest"]}]}
    cfg = Config.model_validate(_config(tmp_path))
    assert cfg.settings.delivery.max_correction_cycles == 5
    assert cfg.settings.delivery.codex_routine_tool is False
    assert cfg.settings.delivery.check_worker_cli is None
    Config.model_validate(_config(tmp_path, settings=server))  # no validation: ok
    Config.model_validate(_config(tmp_path, validation=checks))  # laptop: ok
    with pytest.raises(ValidationError, match="check_worker_cli"):
        Config.model_validate(_config(tmp_path, settings=server, validation=checks))
    hop = {**server, "delivery": {"check_worker_cli": "/usr/local/bin/cw-cli"}}
    Config.model_validate(_config(tmp_path, settings=hop, validation=checks))
    with pytest.raises(ValidationError, match="absolute"):
        Config.model_validate(
            _config(tmp_path, settings={"delivery": {"check_worker_cli": "cw"}})
        )
    with pytest.raises(ValidationError):
        Config.model_validate(
            _config(tmp_path, settings={"delivery": {"max_correction_cycles": 0}})
        )
