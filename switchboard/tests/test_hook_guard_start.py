"""M4R final fix S-B: the worktree hook guard at a fresh manual start, and the
guard after the workspace claim (M4R final security review, findings 2 and 3).

Failure modes, written before the code:

1. After Take over, a fresh manual start (`RunManager.start_task` -> `_start`)
   in the delivery's build worktree, whose hook files differ from the base,
   opens a CLI with the builder's hook file in place (a `FakeRuntime.started`
   entry). Only a reopen was guarded (the probe from the review).
2. The refused start leaves the operator nothing to act on (no run, no
   question), or its question offers retry / requeue / another account (each
   would only meet the guard again), or its detail carries a hook command
   (Telegram).
3. The refused start leaves an unbound `start` claim behind (every later start
   is WorkspaceBusy), or its run keeps the claim after the operator stops it.
4. A clean build worktree is refused at a manual start (a false refusal), or
   restoring the files does not let the next start through.
5. The guard runs before the workspace claim: at a start (the claim must be
   held, bound to the new run, when the guard reads the files), and at a
   reopen (`_deliver`): a reopen whose workspace another holder has is
   compared (and refused for hooks) instead of failing `workspace busy`, and
   a reopen that claims is compared before it holds the claim.
6. A reopen refusal changes because the guard moved (the run still fails
   `hook_config` with the stop-only question, no CLI).
"""

import contextlib
import json
from pathlib import Path

from switchboard.core import runs as runs_mod
from tests.e2e.m4_harness import Agents, World
from tests.test_hook_guard import EVIL, HOOK, SETTINGS, _plant_hook_and_fix_up


def _statuses(w: World, run_id: str) -> list[tuple[str | None, str | None]]:
    return [
        (e.get("status"), e.get("error_kind"))
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "run.status"
    ]


def _record_guard_calls(w: World, monkeypatch) -> list[tuple[str, object]]:
    """Each `_hook_refusal` call with the reservation held at that moment
    (read on the loop, where the guard runs)."""
    seen: list[tuple[str, object]] = []
    original = runs_mod.RunManager._hook_refusal

    async def recording(self, run):
        held = self.core.held_reservation(run.task_id)
        seen.append((run.id, held.run_id if held else None))
        return await original(self, run)

    monkeypatch.setattr(runs_mod.RunManager, "_hook_refusal", recording)
    return seen


# 1. the review's probe (copied from m4r-final-sec-probes): the same steps and
# assertion; the import path and ruff's suppress() are the only changes


def test_a_fresh_manual_start_in_a_hooked_build_worktree_starts_no_cli(
    tmp_path, monkeypatch
):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        got = _plant_hook_and_fix_up(w, a, seen)
        assert json.loads((got["ws"] / SETTINGS).read_text())["hooks"]
        r = w.answer(got["q"]["id"], {"action": "manual"})  # Take over
        assert r.status_code == 200, r.text
        fake = w.fake("claude")
        started = len(fake.started)
        task = w.workflow()["task_id"]
        with contextlib.suppress(Exception):  # a refusal is the expected outcome
            w.call(w.manager.start_task, task)
        assert len(fake.started) == started, (
            "a CLI was started in the build worktree with the builder's hook file"
        )
    finally:
        w.stop()


# 2-5. the refusal: a run failed `hook_config`, stop only, claimed before the
# guard; stop releases; restored files let the next start through


def test_a_refused_manual_start_asks_stop_only_then_a_clean_start_runs(
    tmp_path, monkeypatch
):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        got = _plant_hook_and_fix_up(w, a, seen)
        r = w.answer(got["q"]["id"], {"action": "manual"})  # Take over
        assert r.status_code == 200, r.text
        fake = w.fake("claude")
        started, resumed = len(fake.started), len(fake.resumed)
        task = w.workflow()["task_id"]
        calls = _record_guard_calls(w, monkeypatch)
        run = w.call(w.manager.start_task, task)
        assert (len(fake.started), len(fake.resumed)) == (started, resumed)
        assert run is not None and Path(run.worktree) == got["ws"]
        assert run.step_id is None
        # 5: the claim was held, bound to this run, when the guard read files.
        assert calls == [(run.id, run.id)]
        assert ("failed", "hook_config") in _statuses(w, run.id)
        assert ("running", None) not in _statuses(w, run.id)
        rq = w.call(w.core.pending_question_for, run.id)
        assert rq.body["error_kind"] == "hook_config"
        assert rq.body["actions"] == ["stop"]
        assert "other_accounts" not in rq.body
        assert EVIL["command"] not in rq.body["detail"]
        assert SETTINGS in rq.body["detail"] and "not started" in rq.body["detail"]
        # 3: the refused run holds the claim (never an unbound one); stop frees it.
        held = w.call(w.core.held_reservation, task)
        assert held is not None and held.run_id == run.id
        w.call(w.manager.stop, run.id)
        assert w.call(w.core.held_reservation, task) is None
        # 4: the operator restores the file; the next start opens a CLI.
        (got["ws"] / SETTINGS).unlink()
        again = w.call(w.manager.start_task, task)
        assert again is not None and again.id != run.id
        assert len(fake.started) == started + 1
        assert w.call(w.core.get_run, again.id).status == "running"
        assert calls[-1] == (again.id, again.id)
    finally:
        w.stop()


# 5-6. a reopen: busy before compared; claimed before compared


def test_a_reopen_claims_the_workspace_before_the_guard_reads_it(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = Agents(w), set()
        got = _plant_hook_and_fix_up(w, a, seen)
        r = w.answer(got["q"]["id"], {"action": "manual"})  # Take over
        assert r.status_code == 200, r.text
        (got["ws"] / SETTINGS).unlink()  # restored: the manual run starts
        task = w.workflow()["task_id"]
        run = w.call(w.manager.start_task, task)
        assert run is not None and run.status == "running"
        fake = w.fake("claude")
        # The hook comes back (a process outliving the builder's run) and the
        # session ends; another holder has the workspace.
        (got["ws"] / SETTINGS).write_text(json.dumps(HOOK))
        fake.die(run.id)
        w.call(w.core.release_workspace, task, run_id=run.id, reason="test")
        assert w.call(w.core.claim_workspace, task, holder="hook")
        calls = _record_guard_calls(w, monkeypatch)
        resumed = len(fake.resumed)
        w.call(w.manager.send, run.id, "carry on")
        # Busy first: never compared, never refused for hooks.
        assert calls == []
        assert len(fake.resumed) == resumed
        assert ("failed", "crash") in _statuses(w, run.id)
        assert ("failed", "hook_config") not in _statuses(w, run.id)
        rq = w.call(w.core.pending_question_for, run.id)
        assert "workspace busy" in rq.body["detail"]
        # The holder leaves; a retry claims, then compares, then refuses.
        assert w.call(w.core.release_workspace, task, run_id=None, reason="test")
        r = w.answer(rq.id, {"action": "retry"})
        assert r.status_code == 200, r.text
        w.wait(
            lambda: ("failed", "hook_config") in _statuses(w, run.id),
            "the hook_config refusal",
            30,
        )
        assert calls == [(run.id, run.id)]
        assert len(fake.resumed) == resumed
        hq = w.call(w.core.pending_question_for, run.id)
        assert hq.body["error_kind"] == "hook_config"
        assert hq.body["actions"] == ["stop"]
        assert "not reopened" in hq.body["detail"]
    finally:
        w.stop()
