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

M3c Task 7 fixes (review findings):
10. A message sent during the copy opens the old session after the
    `has_session()` check: two live sessions, one untracked. Expected: the
    message is held and delivered after the move, on the new account; a
    session already mid-open when the move would switch refuses the switch.
    Either way exactly one live session, on the account the DB names.
11. The target is checked before the copy only: it becomes disabled,
    flagged, cooling down or full during the copy and the run moves anyway.
12. After a refused move the new question offers no second choice
    (`retry_other_account` is gone because the new kind is "crash").
13. A -> B -> A loses the history added on B (A holds an older prefix).
14. The daemon restarts mid-move: the run silently resumes on the old
    account, as if the operator had never answered.
"""

import asyncio
import contextlib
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
    # P1 Task 6: these tests are the operator's "retry on another account"
    config.settings.auto_move_on_limit = False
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


async def test_a_message_sent_while_copying_waits_for_the_new_account(env):
    # M3c Task 7 fixes (ruling 1): this test pinned "a message reopens the
    # session on the old account and the switch is skipped". A message sent
    # during the move no longer opens anything: it is held and delivered
    # after the move, on the new account.
    core, manager = env.core, env.manager
    run = await failed_run(env)
    real = manager.move_session

    async def message_meanwhile(r, old, new):
        mode = await real(r, old, new)
        await manager.send(r.id, "are you there?")  # held, not opened on claude-a
        return mode

    manager.move_session = message_meanwhile
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    after = core.get_run(run.id)
    assert after.account == "claude-b"
    assert len(events(core, run, "run.account_switched")) == 1
    # Only the move resumed the session, on the new account; the message
    # went into that session afterwards.
    assert [s.config_dir for s, _ in env.fake.resumed] == [
        env.config.accounts[1].config_dir
    ]
    assert env.fake.sent == [(run.id, "are you there?", "queue")]


# --- M3c Task 7 fixes --------------------------------------------------------


def opened(env, run):
    """The account dirs the run's session was (re)opened on, in order.
    FakeRuntime records an open when it completes, like a real session that
    only counts once it is connected."""
    return [s.config_dir for s, _ in env.fake.resumed if s.run_id == run.id]


def slow_open_on(env, account):
    """Make opening a session on `account` slow (ClaudeRuntime._open connects
    before the session is registered, so `has_session()` is False for that
    long). Returns an event set when such an open begins."""
    real = env.fake.resume
    began = asyncio.Event()

    async def slow(spec, prompt):
        if spec.config_dir == account.config_dir:
            began.set()
            await asyncio.sleep(0.2)
        return await real(spec, prompt)

    env.fake.resume = slow
    return began


async def test_the_reviewers_race_a_message_during_the_copy_is_held(env):
    # The review's race probe: a steer message sent during the copy opened
    # the old session after the `has_session()` check, and the run switched
    # anyway: two live sessions, the one on claude-a untracked.
    core, manager = env.core, env.manager
    run = await failed_run(env)
    a, b = env.config.accounts
    began = slow_open_on(env, a)
    real = manager.move_session
    sends = []

    async def move(r, old, new):
        sends.append(asyncio.create_task(manager.send(r.id, "steer")))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(began.wait(), 0.1)  # an open on claude-a
        return await real(r, old, new)

    manager.move_session = move
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    await sends[0]
    await asyncio.sleep(0.3)  # any open on claude-a would have finished
    assert not began.is_set()
    # Exactly one live session, on the account the DB names.
    assert core.get_run(run.id).account == "claude-b"
    assert opened(env, run) == [b.config_dir] and env.fake.has_session(run.id)
    assert len(events(core, run, "run.account_switched")) == 1
    # The message reached the new session, after the move's own prompt.
    assert env.fake.sent == [(run.id, "steer", "queue")]
    assert events(core, run, "run.message")[-1]["text"] == "[operator] steer"


async def test_a_session_mid_open_refuses_the_switch(env):
    # A message reopened the session on claude-a just before the answer; the
    # open is still connecting when the move would switch.
    core, manager = env.core, env.manager
    run = await failed_run(env)
    a = env.config.accounts[0]
    began = slow_open_on(env, a)
    send = asyncio.create_task(manager.send(run.id, "are you there?"))
    await began.wait()
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    await send
    after = core.get_run(run.id)
    assert (after.account, after.session_id, after.status) == (
        "claude-a",
        SID,
        "running",
    )
    assert opened(env, run) == [a.config_dir] and env.fake.has_session(run.id)
    assert events(core, run, "run.account_switched") == []
    refused = events(core, run, "run.account_switch_refused")
    assert len(refused) == 1 and "reopen" in refused[0]["reason"]
    assert not transcript(env.config.accounts[1]).exists()  # nothing copied


def fill(core):
    task = core.create_task("B", "app")
    core.create_run(task.id, "claude", "build", "claude-b", "/wt-b", "b")


@pytest.mark.parametrize(
    ("change", "word"),
    [(disable, "disabled"), (cool, "cooldown"), (flag, "same login"), (fill, "busy")],
)
async def test_a_target_that_became_unavailable_during_the_copy_is_refused(
    env, change, word
):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    reservation = held(core, run)
    real = manager.move_session

    async def change_meanwhile(r, old, new):
        mode = await real(r, old, new)
        change(core)  # while the session was being copied
        return mode

    manager.move_session = change_meanwhile
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    after = core.get_run(run.id)
    assert (after.account, after.session_id, after.status) == (
        "claude-a",
        SID,
        "waiting",
    )
    assert events(core, run, "run.account_switched") == []
    refused = events(core, run, "run.account_switch_refused")
    assert len(refused) == 1 and word in refused[0]["reason"]
    new = question(core, run)
    assert "refused" in new.body["detail"] and word in new.body["detail"]
    assert held(core, run) == reservation and env.fake.resumed == []


async def test_a_refused_move_still_offers_another_account(env):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    real = manager.move_session

    async def broken(r, old, new):
        raise SessionMoveError("copying the session timed out")

    manager.move_session = broken
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    new = question(core, run)
    assert "refused" in new.body["detail"]
    assert "retry_other_account" in new.body["actions"]
    assert new.body["other_accounts"] == ["claude-b"]
    # The second choice works.
    manager.move_session = real
    await manager.answer(new.id, {"action": "retry_other_account"}, via="api")
    assert core.get_run(run.id).account == "claude-b"
    assert len(events(core, run, "run.account_switched")) == 1


async def test_moving_back_to_an_earlier_account_keeps_the_newer_history(env):
    core, manager = env.core, env.manager
    a, b = env.config.accounts
    run = await failed_run(env)
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    assert core.get_run(run.id).account == "claude-b"
    with transcript(b).open("a") as f:  # the agent works on claude-b
        f.write("more on b\n")
    stamp = transcript(a).stat()
    capacity.enable_account(core, "claude-a")  # its cooldown is over
    await manager.failed(run.id, "rate_limit", "429")
    q = question(core, run)
    assert q.body["other_accounts"] == ["claude-a"]
    await manager.answer(q.id, {"action": "retry_other_account"}, via="api")
    back = core.get_run(run.id)
    assert (back.account, back.session_id) == ("claude-a", SID)
    # The tail was appended to claude-a's older copy, in place.
    assert transcript(a).read_text() == "history\nmore on b\n"
    assert transcript(a).stat().st_ino == stamp.st_ino
    switched = events(core, run, "run.account_switched")
    assert [e["mode"] for e in switched] == ["session_copy", "session_copy"]
    assert opened(env, run)[-1] == a.config_dir


async def test_a_daemon_restart_mid_move_raises_a_new_question(env, tmp_path):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    never = asyncio.Event()

    async def hung(r, old, new):
        await never.wait()  # the daemon dies during the copy
        return "session_copy"

    manager.move_session = hung
    answering = asyncio.create_task(
        manager.answer(
            question(core, run).id, {"action": "retry_other_account"}, via="api"
        )
    )
    await asyncio.sleep(0.01)
    assert core.get_run(run.id).status == "running"
    try:
        core2 = Core(connect(tmp_path / "db.sqlite"))  # the restarted daemon
        fake2 = FakeRuntime()
        manager2 = RunManager(core2, env.config, {"claude": fake2})
        fake2.callbacks = manager2
        await manager2.recover()
    finally:
        answering.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await answering
    after = core2.get_run(run.id)
    assert (after.account, after.session_id, after.status) == (
        "claude-a",
        SID,
        "waiting",
    )
    assert fake2.resumed == []  # not silently resumed on claude-a
    refused = events(core2, run, "run.account_switch_refused")
    assert [e["reason"] for e in refused] == ["daemon restarted during the move"]
    new = core2.pending_question_for(run.id)
    assert "daemon restarted during the move" in new.body["detail"]
    assert "retry_other_account" in new.body["actions"]
    assert new.body["other_accounts"] == ["claude-b"]


async def test_a_restart_after_the_switch_resumes_on_the_new_account(env, tmp_path):
    core, manager = env.core, env.manager
    run = await failed_run(env)
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    core2 = Core(connect(tmp_path / "db.sqlite"))
    fake2 = FakeRuntime()
    manager2 = RunManager(core2, env.config, {"claude": fake2})
    fake2.callbacks = manager2
    await manager2.recover()
    spec, prompt = fake2.resumed[0]
    assert spec.config_dir == env.config.accounts[1].config_dir
    assert prompt.startswith("The daemon restarted")
    assert events(core2, run, "run.account_switch_refused") == []


# end M3c Task 7 fixes


# --- Codex: a handoff, never a cross-home thread resume ----------------------


@pytest.fixture
def codex(tmp_path, config):
    config.accounts[:] = [
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "xa"),
        AccountConfig(alias="codex-b", provider="codex", config_dir=tmp_path / "xb"),
    ]
    make_repo(config.repos[0].path)
    config.settings.auto_move_on_limit = False  # P1 Task 6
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


# --- M3c final fixes: a chain of refused moves keeps the original failure ----
# Failure modes (written before the code; repro from both final reviews):
# 15. a second refused move drops "retry on another account": the refusal's
#     question says "crash", and the kind it answered was kept in memory only
#     for the first refusal;
# 16. a move that finally succeeds after a refusal records reason "crash"
#     (run.account_switched) and tells the agent it "stopped with crash";
# 17. a restart during a move answered from a refusal's question re-asks
#     without "retry on another account".


@pytest.fixture
def env3(env, tmp_path):
    third = AccountConfig(
        alias="claude-c", provider="claude", config_dir=tmp_path / "cc"
    )
    third.config_dir.mkdir(parents=True, exist_ok=True)
    env.config.accounts.append(third)
    capacity.sync_accounts(env.core, env.config.accounts)
    return env


async def test_the_reviewers_chain_second_refusal_keeps_retry(env3):
    core, mgr = env3.core, env3.manager
    run = await failed_run(env3)
    q1 = question(core, run)
    assert q1.body["other_accounts"] == ["claude-b", "claude-c"]
    st.set_disabled(core, "claude-b", True)
    await mgr.answer(
        q1.id, {"action": "retry_other_account", "account": "claude-b"}, via="api"
    )
    q2 = question(core, run)
    assert (q2.body["error_kind"], q2.body["move_kind"]) == ("crash", "rate_limit")
    assert "retry_other_account" in q2.body["actions"]
    real = mgr.move_session

    async def boom(*a, **k):
        raise SessionMoveError("copy timed out")

    mgr.move_session = boom
    await mgr.answer(
        q2.id, {"action": "retry_other_account", "account": "claude-c"}, via="api"
    )
    q3 = question(core, run)
    assert q3.body["move_kind"] == "rate_limit"
    assert "retry_other_account" in q3.body["actions"], "lost after the 2nd refusal"
    assert q3.body["other_accounts"] == ["claude-c"]
    # The third answer moves the run, for the original failure.
    mgr.move_session = real
    await mgr.answer(
        q3.id, {"action": "retry_other_account", "account": "claude-c"}, via="api"
    )
    assert core.get_run(run.id).account == "claude-c"
    switched = events(core, run, "run.account_switched")
    assert [e["reason"] for e in switched] == ["rate_limit"]
    _, prompt = env3.fake.resumed[-1]
    assert "rate_limit" in prompt and "crash" not in prompt


async def test_a_restart_during_a_move_from_a_refusal_keeps_retry(env, tmp_path):
    core, manager = env.core, env.manager
    run = await failed_run(env)

    async def boom(*a, **k):
        raise SessionMoveError("copy timed out")

    manager.move_session = boom
    await manager.answer(
        question(core, run).id, {"action": "retry_other_account"}, via="api"
    )
    never = asyncio.Event()

    async def hung(r, old, new):
        await never.wait()
        return "session_copy"

    manager.move_session = hung
    answering = asyncio.create_task(
        manager.answer(
            question(core, run).id, {"action": "retry_other_account"}, via="api"
        )
    )
    await asyncio.sleep(0.01)
    try:
        core2 = Core(connect(tmp_path / "db.sqlite"))
        fake2 = FakeRuntime()
        manager2 = RunManager(core2, env.config, {"claude": fake2})
        fake2.callbacks = manager2
        await manager2.recover()
    finally:
        answering.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await answering
    new = core2.pending_question_for(run.id)
    assert "daemon restarted during the move" in new.body["detail"]
    assert new.body["move_kind"] == "rate_limit"
    assert "retry_other_account" in new.body["actions"]
    assert new.body["other_accounts"] == ["claude-b"]
