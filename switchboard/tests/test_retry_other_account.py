"""The operator-chosen "retry on another account" failure action (M3c Task 7).

A run is bound to one account for its life; this answer is the only way it
moves, and every move (or refusal) is an event.

Failure modes pinned here:
1. The action is offered when it cannot work: for a crash, with no other
   eligible account, or with an account of another provider (the run would
   leave its runtime: M3b runtime lock). Or it is hidden when the only other
   account is merely over its usage limit (usage is a preference).
2. The old account has no session file yet (or no session id): a broken
   `--resume` instead of a fresh session with the task restated.
3. The chosen target became disabled, cooling down or a flagged login after
   the question was raised: the run moves anyway. Expected: refused with the
   reason, account unchanged, a new failure question.
4. The answer arrives twice (two channels, a double click): two moves.
5. The copy fails half way: the run moves to an account without its
   history, the old files change, the workspace reservation is lost or
   doubled.
6. The run changes while the copy is in flight (stopped, or its session
   reopened by a message): it is switched anyway.
7. The retried run loses its M3b state: persona snapshot, setup, worktree,
   branch, git pin, model.
8. Codex: a thread id from the old CODEX_HOME is resumed on the new one
   (threads live in the home that created them); expected a fresh thread and
   a handoff prompt with the last summary.
9. Anything happens without the operator's answer.
"""

import asyncio
import dataclasses
from datetime import timedelta
from types import SimpleNamespace

import pytest

from switchboard.config import AccountConfig
from switchboard.core import account_state as st
from switchboard.core import capacity, persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.runs import RunManager
from switchboard.core.service import AlreadyAnswered, Core
from switchboard.core.session_move import SessionMoveError
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

SID = "0b0f8c5e-6d0a-4a54-9d3a-4f9d2b0c1e11"
PROJECT = "-wt"


def transcript(account: AccountConfig) -> object:
    return account.config_dir / "projects" / PROJECT / f"{SID}.jsonl"


@pytest.fixture
def env(harness, config):
    for a in config.accounts:
        a.config_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(**vars(harness), config=config)


async def failed_run(env, kind="rate_limit", detail="429", with_session=True):
    core, manager = env.core, env.manager
    run = await manager.start_task(core.create_task("A", "app").id)
    assert run is not None
    if with_session:
        core.set_session(run.id, SID)
        src = transcript(env.config.accounts[0])
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("history\n")
    else:  # the CLI died before it reported a session (FakeRuntime always does)
        with core.tx():
            core.conn.execute(
                "UPDATE runs SET session_id = NULL WHERE id = ?", (run.id,)
            )
    await manager.failed(run.id, kind, detail)
    return core.get_run(run.id)


def question(core, run):
    return core.pending_question_for(run.id)


def events(core, run, kind):
    return [e for e in core.events_for("run", run.id) if e["kind"] == kind]


def held(core, run):
    return core.conn.execute(
        "SELECT id FROM reservations WHERE task_id = ? AND released_at IS NULL",
        (run.task_id,),
    ).fetchall()


def old_files(env):
    root = env.config.accounts[0].config_dir
    return {
        str(p): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in root.rglob("*")
        if p.is_file()
    }


# --- offering --------------------------------------------------------------


@pytest.mark.parametrize("kind", ["rate_limit", "auth"])
async def test_offered_for_rate_limit_and_auth_with_another_account(env, kind):
    run = await failed_run(
        env, kind=kind, detail="429" if kind == "rate_limit" else "401"
    )
    q = question(env.core, run)
    assert q.body["actions"] == ["retry", "requeue", "stop", "retry_other_account"]
    assert q.body["other_accounts"] == ["claude-b"]
    # Not automatic: the run stays where it is until the operator answers.
    assert env.core.get_run(run.id).account == "claude-a"
    assert events(env.core, run, "run.account_switched") == []


async def test_not_offered_for_a_crash(env):
    run = await failed_run(env, kind="crash", detail="boom")
    q = question(env.core, run)
    assert "retry_other_account" not in q.body["actions"]
    assert "other_accounts" not in q.body


async def test_hidden_when_no_other_account_is_eligible(env):
    st.set_disabled(env.core, "claude-b", True)
    run = await failed_run(env)
    q = question(env.core, run)
    assert "retry_other_account" not in q.body["actions"]
    assert "other_accounts" not in q.body


async def test_offered_when_the_only_other_account_is_over_its_usage_limit(env):
    later = env.core.clock() + timedelta(hours=2)
    st.record_usage(env.core, "claude-b", [st.UsageWindow("session", 97, later)])
    run = await failed_run(env)
    assert question(env.core, run).body["other_accounts"] == ["claude-b"]


async def test_another_providers_account_is_never_offered(tmp_path, config):
    # The run stays on its runtime (M3b runtime lock): a Codex account is not
    # "another account" for a Claude run, even when it is the only usable one.
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa")
    )
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    claude, codex = FakeRuntime(), FakeRuntime()
    manager = RunManager(core, config, {"claude": claude, "codex": codex})
    claude.callbacks = codex.callbacks = manager
    st.set_disabled(core, "claude-b", True)
    run = await manager.start_task(core.create_task("A", "app").id)
    await manager.failed(run.id, "rate_limit", "429")
    q = core.pending_question_for(run.id)
    assert "retry_other_account" not in q.body["actions"]
    st.set_disabled(core, "claude-b", False)
    run2 = await manager.start_task(core.create_task("B", "app").id)
    assert run2.account == "claude-b"
    await manager.failed(run2.id, "rate_limit", "429")
    # claude-a is cooling and busy: still never codex-a.
    assert (
        "retry_other_account" not in core.pending_question_for(run2.id).body["actions"]
    )


async def test_an_account_outside_other_accounts_is_a_validation_error(env):
    run = await failed_run(env)
    q = question(env.core, run)
    for bad in ("claude-a", "codex-a", "", 7, ["claude-b"]):
        with pytest.raises(ValueError):
            env.manager.validate_answer(
                q, {"action": "retry_other_account", "account": bad}
            )
    env.manager.validate_answer(q, {"action": "retry_other_account"})
    env.manager.validate_answer(
        q, {"action": "retry_other_account", "account": "claude-b"}
    )
    assert question(env.core, run).status == "pending"  # validation wrote nothing


# --- moving ----------------------------------------------------------------


@pytest.mark.parametrize("answer", [{}, {"account": "claude-b"}])
async def test_answering_moves_the_session_and_resumes_on_the_other_account(
    env, answer
):
    core, manager, fake = env.core, env.manager, env.fake
    run = await failed_run(env)
    started_spec = fake.started[-1][0]
    reservation = held(core, run)
    before = old_files(env)
    q = question(core, run)
    await manager.answer(q.id, {"action": "retry_other_account", **answer}, via="api")
    moved = core.get_run(run.id)
    assert (moved.account, moved.session_id, moved.status) == (
        "claude-b",
        SID,
        "running",
    )
    assert transcript(env.config.accounts[1]).read_text() == "history\n"
    assert old_files(env) == before  # the original is kept, untouched
    spec, prompt = fake.resumed[-1]
    assert spec.config_dir == env.config.accounts[1].config_dir
    assert spec.session_id == SID
    assert "claude-a" in prompt and "claude-b" in prompt
    # Same run, same worktree, persona snapshot, setup and git pin (M3b).
    keep = {"config_dir", "session_id"}
    assert {k: v for k, v in dataclasses.asdict(spec).items() if k not in keep} == {
        k: v for k, v in dataclasses.asdict(started_spec).items() if k not in keep
    }
    assert (moved.persona_json, moved.setup_json, moved.worktree, moved.branch) == (
        run.persona_json,
        run.setup_json,
        run.worktree,
        run.branch,
    )
    switched = events(core, run, "run.account_switched")
    assert len(switched) == 1
    assert {k: switched[0][k] for k in ("from", "to", "mode", "reason")} == {
        "from": "claude-a",
        "to": "claude-b",
        "mode": "session_copy",
        "reason": "rate_limit",
    }
    # One reservation, the same one, bound to the run; no second run row.
    assert held(core, run) == reservation and len(reservation) == 1
    assert len(core.list_runs(task_id=run.task_id)) == 1


async def test_a_run_with_no_session_yet_restarts_clean_on_the_other_account(env):
    run = await failed_run(env, with_session=False)
    await env.manager.answer(
        question(env.core, run).id, {"action": "retry_other_account"}, via="api"
    )
    moved = env.core.get_run(run.id)
    assert (moved.account, moved.session_id) == ("claude-b", None)
    spec, prompt = env.fake.resumed[-1]
    assert spec.session_id is None and "# Task: A" in prompt  # restated
    assert events(env.core, run, "run.account_switched")[0]["mode"] == "handoff"


async def test_a_session_with_no_file_restarts_clean_instead_of_a_broken_resume(env):
    run = await failed_run(env)
    transcript(env.config.accounts[0]).rename(
        transcript(env.config.accounts[0]).with_suffix(".moved-by-test")
    )
    await env.manager.answer(
        question(env.core, run).id, {"action": "retry_other_account"}, via="api"
    )
    moved = env.core.get_run(run.id)
    assert (moved.account, moved.session_id) == ("claude-b", None)
    spec, prompt = env.fake.resumed[-1]
    assert spec.session_id is None and "# Task: A" in prompt
    assert "git status" in prompt  # the handoff: check what exists
    note = events(env.core, run, "run.session_not_copied")
    assert len(note) == 1 and "not found" in note[0]["reason"]


async def test_a_different_copy_in_the_target_is_kept_and_the_task_restated(env):
    theirs = transcript(env.config.accounts[1])
    theirs.parent.mkdir(parents=True)
    theirs.write_text("a stale history from an earlier move\n")
    run = await failed_run(env)
    await env.manager.answer(
        question(env.core, run).id, {"action": "retry_other_account"}, via="api"
    )
    assert theirs.read_text() == "a stale history from an earlier move\n"
    moved = env.core.get_run(run.id)
    assert (moved.account, moved.session_id) == ("claude-b", None)
    assert "# Task: A" in env.fake.resumed[-1][1]


# --- refusing --------------------------------------------------------------


def disable(core):
    st.set_disabled(core, "claude-b", True)


def cool(core):
    st.set_typed_cooldown(
        core, "claude-b", core.clock() + timedelta(hours=3), "session", "429"
    )


def flag(core):
    st.record_health(core, "claude-b", "duplicate", "same login as claude-a")


@pytest.mark.parametrize(
    ("change", "word"),
    [(disable, "disabled"), (cool, "cooldown"), (flag, "same login")],
)
@pytest.mark.parametrize("answer", [{}, {"account": "claude-b"}])
async def test_a_target_that_became_unavailable_is_refused_with_a_new_question(
    env, change, word, answer
):
    core = env.core
    run = await failed_run(env)
    q = question(core, run)
    reservation = held(core, run)
    before = old_files(env)
    change(core)  # after the question was raised
    await env.manager.answer(
        q.id, {"action": "retry_other_account", **answer}, via="api"
    )
    after = core.get_run(run.id)
    assert (after.account, after.session_id, after.status) == (
        "claude-a",
        SID,
        "waiting",
    )
    new = question(core, run)
    assert new.id != q.id and new.body["error_kind"] == "crash"
    assert "refused" in new.body["detail"] and word in new.body["detail"]
    assert events(core, run, "run.account_switched") == []
    refused = events(core, run, "run.account_switch_refused")
    assert len(refused) == 1 and word in refused[0]["reason"]
    assert not transcript(env.config.accounts[1]).exists()
    assert old_files(env) == before
    assert held(core, run) == reservation
    assert env.fake.resumed == []


async def test_a_copy_that_fails_does_not_switch(env):
    core = env.core
    run = await failed_run(env)
    reservation = held(core, run)
    before = old_files(env)

    async def broken(run, old, new):
        raise SessionMoveError("copying the session failed (exit 1)")

    env.manager.move_session = broken
    await env.manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    after = core.get_run(run.id)
    assert (after.account, after.session_id) == ("claude-a", SID)
    new = question(core, run)
    assert "refused" in new.body["detail"] and "exit 1" in new.body["detail"]
    assert old_files(env) == before and held(core, run) == reservation
    assert events(core, run, "run.account_switched") == []
    # The new question still works: retry on the same account.
    await env.manager.answer(new.id, {"action": "retry"}, via="api")
    assert core.get_run(run.id).account == "claude-a"
    assert env.fake.resumed[-1][0].config_dir == env.config.accounts[0].config_dir


async def test_an_unexpected_error_still_leaves_a_question(env):
    core = env.core
    run = await failed_run(env)

    async def crashing(run, old, new):
        raise RuntimeError("/srv/secret/path")

    env.manager.move_session = crashing
    await env.manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    after = core.get_run(run.id)
    assert (after.account, after.status) == ("claude-a", "waiting")
    detail = question(core, run).body["detail"]
    assert "RuntimeError" in detail and "/srv" not in detail


async def test_a_real_copy_that_fails_half_way_does_not_switch(env):
    core = env.core
    run = await failed_run(env)
    blocked = env.config.accounts[1].config_dir / "projects" / PROJECT / SID
    (transcript(env.config.accounts[0]).parent / SID).mkdir()
    (transcript(env.config.accounts[0]).parent / SID / "r.txt").write_text("r")
    before = old_files(env)
    blocked.mkdir(parents=True)
    blocked.chmod(0o500)
    try:
        await env.manager.answer(
            question(core, run).id, {"action": "retry_other_account"}, via="api"
        )
    finally:
        blocked.chmod(0o700)
    assert core.get_run(run.id).account == "claude-a"
    assert not transcript(env.config.accounts[1]).exists()
    assert "refused" in question(core, run).body["detail"]
    assert old_files(env) == before


# --- exactly once ----------------------------------------------------------


async def test_answering_twice_moves_once(env):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    q = question(core, run)
    await manager.answer(q.id, {"action": "retry_other_account"}, via="api")
    with pytest.raises(AlreadyAnswered):
        await manager.answer(q.id, {"action": "retry_other_account"}, via="telegram")
    assert len(events(core, run, "run.account_switched")) == 1
    assert len(env.fake.resumed) == 1


async def test_two_answers_at_once_move_once(env):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    q = question(core, run)
    real = manager.move_session

    async def slow(run, old, new):
        await asyncio.sleep(0.05)
        return await real(run, old, new)

    manager.move_session = slow
    results = await asyncio.gather(
        manager.answer(q.id, {"action": "retry_other_account"}, via="api"),
        manager.answer(q.id, {"action": "retry_other_account"}, via="telegram"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, AlreadyAnswered) for r in results) == 1
    assert len(events(core, run, "run.account_switched")) == 1
    assert len(env.fake.resumed) == 1


async def test_a_run_stopped_while_copying_is_not_switched(env):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    real = manager.move_session

    async def stop_meanwhile(r, old, new):
        mode = await real(r, old, new)
        await manager.stop(r.id)
        return mode

    manager.move_session = stop_meanwhile
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    after = core.get_run(run.id)
    assert (after.account, after.status) == ("claude-a", "stopped")
    assert events(core, run, "run.account_switched") == []
    assert question(core, run) is None and env.fake.resumed == []
    assert len(events(core, run, "run.account_switch_refused")) == 1


async def test_a_session_reopened_while_copying_is_not_switched(env):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    real = manager.move_session

    async def message_meanwhile(r, old, new):
        mode = await real(r, old, new)
        await manager.send(r.id, "are you there?")  # reopens on claude-a
        return mode

    manager.move_session = message_meanwhile
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    after = core.get_run(run.id)
    assert after.account == "claude-a"
    assert events(core, run, "run.account_switched") == []
    # Only the operator's message resumed the session, on the old account.
    assert [s.config_dir for s, _ in env.fake.resumed] == [
        env.config.accounts[0].config_dir
    ]


# --- Codex: a handoff, never a cross-home thread resume ----------------------


@pytest.fixture
def codex(tmp_path, config):
    config.accounts[:] = [
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa"),
        AccountConfig(alias="codex-b", provider="codex", config_dir=tmp_path / "xb"),
    ]
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"codex": fake})
    fake.callbacks = manager
    spec = PersonaSpec(name="Cx", role="build", runtime="codex", capability="build")
    persona = persona_store.create_persona(core, spec).id
    return SimpleNamespace(
        core=core, manager=manager, fake=fake, config=config, persona=persona
    )


async def test_codex_moves_by_handoff_with_the_last_summary(codex):
    core, manager = codex.core, codex.manager
    task = core.create_task(
        "Add changelog", "app", runtime="codex", persona_id=codex.persona
    )
    run = await manager.start_task(task.id)
    assert run is not None and run.account == "codex-a"
    started_spec = codex.fake.started[-1][0]
    core.set_run_status(run.id, "idle", summary="wrote the header")
    core.set_run_status(run.id, "running")
    await manager.failed(run.id, "rate_limit", "429 usage limit reached")
    q = core.pending_question_for(run.id)
    assert q.body["other_accounts"] == ["codex-b"]
    thread = core.get_run(run.id).session_id
    assert thread  # the thread on codex-a
    await manager.answer(q.id, {"action": "retry_other_account"}, via="api")
    moved = core.get_run(run.id)
    assert (moved.account, moved.session_id, moved.runtime) == (
        "codex-b",
        None,
        "codex",
    )
    spec, prompt = codex.fake.resumed[-1]
    assert spec.config_dir == codex.config.accounts[1].config_dir
    assert spec.session_id is None  # a fresh thread in codex-b's CODEX_HOME
    assert "# Task: Add changelog" in prompt and "wrote the header" in prompt
    assert "codex-a" in prompt and "codex-b" in prompt and "git status" in prompt
    assert (spec.instructions, spec.model, spec.git_dir, spec.cwd) == (
        started_spec.instructions,
        started_spec.model,
        started_spec.git_dir,
        started_spec.cwd,
    )
    switched = events(core, run, "run.account_switched")
    assert len(switched) == 1 and switched[0]["mode"] == "handoff"
