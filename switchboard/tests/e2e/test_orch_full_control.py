"""The orchestrator's full control (t_89d034dd7471, Part 2): on the
operator's own chat message the orchestrator does the chores itself instead
of asking the operator, and every one is audited (`operator_ask.acted`,
with the operator's exact stored message):

- `host_command`: a shell command on the host, as the daemon user;
- `trust_git_config`: review a repo's changed `.git/config`, then record it
  with the sha256 it showed;
- `restart_daemon`: restart now when idle, else once idle (`cancel` drops
  the pending restart);
- `answer_question` on a routine question it escalated;
- `amend_delivery` with `cancel_question`: a re-plan past a pending
  question, which is dismissed (never answered); the plan gate stays;
- `integrations_status` (ungated, read-only): Core's integration words.

Pushes and PRs stay with Core's `push_branch` and `open_pr`: `host_command`
refuses `git push` and `gh pr create|ready|merge`.

The real daemon (M4's world: real orchestrator tools under the scripted
brain, FakeRuntime agents, the fake gh). A tool runs in the operator's wake
either through the chat (`w.chat`, the brain's `user` script) or through
`user_tool`, which stores the operator's message first and calls the tool in
that message's wake; other wakes go through `call_in_wake`.

Failure modes written down before the code:
1. a chore runs outside the operator's own message (run_idle, routine,
   task-event wakes), or runs without its audit row, or the audit row holds
   the orchestrator's words instead of the operator's;
2. host_command: a publish slips through; a timeout leaves children; a
   daemon secret (SWITCHBOARD_TELEGRAM_TOKEN) reaches the output; two run
   at once; the output is unbounded or unfenced; the log on disk keeps a
   secret the output prints (the operator's session reads it);
3. trust_git_config records without the reviewed sha256, or records a
   stale one; the review changes something;
4. restart_daemon restarts while a run is mid-turn, never restarts once
   idle, execs twice, cannot be cancelled, or the next start forgets it;
   restarts during the orchestrator's own turn (the reply lost, the message
   replayed into another restart), or during a Core push outside a step;
5. answer_question answers an escalated question in its own routine wake
   (a worker's text answering itself);
6. amend_delivery dismisses a question without the flag, answers it instead
   of dismissing it, or a re-plan skips the operator's plan gate;
7. integrations_status leaks a token, a token file path or the chat id.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from typing import Any

from switchboard.core import restart, worktrees
from switchboard.orchestrator import operator_ask, push_branch
from switchboard.orchestrator.agent import LAST_USER_MSG_KEY
from switchboard.workflow import control, routine
from tests.e2e.m4_harness import (
    CHAT,
    Agents,
    World,
    asked,
    to_build_gated,
    write_world_artifact,
)

ART = "orch_full_control"
SECRET = "424242:telegram-token-must-not-leak"
GH_FAKE = "gho_fake_token_must_not_leak"
LINEAR_FAKE = "lin_api_fake_key_must_not_leak"


def text_of(result: dict) -> str:
    return result["content"][0]["text"]


def ok(result: dict) -> dict:
    assert not result.get("is_error"), text_of(result)
    return json.loads(text_of(result))


def err(result: dict) -> str:
    assert result.get("is_error") is True, text_of(result)
    return text_of(result)


def user_tool(w: World, text: str, name: str, args: dict[str, Any]) -> dict:
    """The operator's message `text` (stored as the chat stores it), and the
    orchestrator's call of `name` in that message's wake."""
    assert w.brain is not None
    msg = w.call(w.core.record_message, "user_to_orch", "api", text)

    async def go() -> dict:
        with w.brain.tools.in_wake("user_message", msg.id):
            return await w.brain.call(name, args)

    return w.call(go)


def acted(w: World, action: str) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = ? ORDER BY id",
            (operator_ask.ACTED,),
        ).fetchall()
    )
    out = [json.loads(r[0]) for r in rows]
    return [r for r in out if r["action"] == action]


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return not out or out.startswith("Z")


# --- host_command -----------------------------------------------------------------


def test_host_command(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", SECRET)
    w = World(tmp_path, monkeypatch)
    work = tmp_path / "chores"
    work.mkdir()
    w.start()
    try:
        # 1. the operator asks in chat; the orchestrator runs it, audited
        ask = "please run printf hi in the chores dir"
        w.brain_script["user"] = {
            "printf hi": (
                "host_command",
                {"command": "printf hi", "cwd": str(work), "reason": "asked"},
            )
        }
        w.chat(ask)
        call = w.wait(
            lambda: next(
                (c for c in w.brain_calls if c["tool"] == "host_command"), None
            ),
            "the host command",
        )
        assert not call["is_error"], call
        got = json.loads(call["result"])
        assert got["exit_code"] == 0 and got["timed_out"] is False
        assert "<<<DATA host_command_output" in got["output_tail"]
        assert "hi" in got["output_tail"]
        logs = w.config.settings.db_path.parent / "host-commands"
        log = logs / f"{got['id']}.log"
        assert log.read_text() == "hi" and (log.stat().st_mode & 0o777) == 0o600
        [row] = acted(w, "host_command")
        assert row["message_text"] == ask and row["task_id"] is None
        assert row["detail"]["command"] == "printf hi"
        finished = [
            e for e in w.call(w.core.events_for, "orchestrator", "orchestrator")
            if e["kind"] == "orchestrator.host_command.finished"
        ]  # fmt: skip
        assert [f["exit_code"] for f in finished] == [0]
        assert finished[0]["bytes"] == 2
        w.record(
            "1 the operator's message runs it; audited with their words; output"
            " fenced and logged 0600",
            exit=got["exit_code"],
            fenced=got["output_tail"].splitlines()[0],
            acted=[row["action"], row["message_text"]],
            finished=[finished[0]["exit_code"], finished[0]["bytes"]],
        )

        # 2. other wakes are refused, nothing runs
        args = {"command": "touch should-not-exist", "cwd": str(work)}
        refused = {}
        for wake in ("run_idle", "routine_question", "task_event"):
            got_r = w.call(w.brain.call_in_wake, wake, "host_command", args)
            refused[wake] = got_r.get("is_error") is True
        assert all(refused.values()), refused
        assert not (work / "should-not-exist").exists()
        w.record("2 refused outside the operator's message", refused=refused)

        # 3. publishing goes through Core: refused
        pushes = {}
        for cmd in ("git push origin x", "gh pr create --fill", "gh pr merge 3"):
            got_p = err(user_tool(w, f"run {cmd}", "host_command",
                                  {"command": cmd, "cwd": str(work)}))  # fmt: skip
            assert "push_branch" in got_p, got_p
            pushes[cmd] = "refused"
        w.record("3 git push and gh pr are refused (push_branch, open_pr)",
                 pushes=pushes)  # fmt: skip

        # 4. a daemon secret never reaches the output
        got_s = ok(user_tool(w, "print the token var", "host_command", {
            "command": 'printf "[%s]" "$SWITCHBOARD_TELEGRAM_TOKEN"',
            "cwd": str(work)}))  # fmt: skip
        assert SECRET not in json.dumps(got_s)
        assert "[]" in got_s["output_tail"]
        w.record("4 the daemon's secret env is blanked", tail_has_secret=False)

        # 5. a timeout kills the process group (its sleep child too)
        pidfile = work / "child.pid"
        got_t = ok(user_tool(w, "run the slow one", "host_command", {
            "command": f"sleep 300 & echo $! > {pidfile}; wait",
            "cwd": str(work), "timeout_seconds": 1}))  # fmt: skip
        assert got_t["timed_out"] is True
        pid = int(pidfile.read_text().strip())
        w.wait(lambda: gone(pid), "the timed-out sleep child gone")
        # fullaccess fixes: never longer than the turn it runs in
        too_long = err(user_tool(w, "run it for 20 minutes", "host_command", {
            "command": "true", "cwd": str(work), "timeout_seconds": 1200}))  # fmt: skip
        assert "1 to 540" in too_long, too_long
        w.record("5 a timeout kills the group", timed_out=got_t["timed_out"],
                 child_gone=True, over_540="refused")  # fmt: skip

        # 6. one at a time
        msg = w.call(w.core.record_message, "user_to_orch", "api", "two at once")

        async def two() -> tuple[dict, dict]:
            assert w.brain is not None
            with w.brain.tools.in_wake("user_message", msg.id):
                first = asyncio.create_task(w.brain.tools.host_command(
                    {"command": "sleep 2", "cwd": str(work)}))  # fmt: skip
                await asyncio.sleep(0.5)
                second = await w.brain.tools.host_command(
                    {"command": "printf two", "cwd": str(work)}
                )
                return await first, second

        first, second = w.call(two)
        assert not first.get("is_error"), text_of(first)
        assert "one is running" in err(second)
        w.record("6 a second command while one runs is refused",
                 second=err(second).split(" (")[0])  # fmt: skip

        # 7. fullaccess fixes: the log on disk is redacted too (the operator's
        # session reads host-commands/): a token past a 64 KB chunk edge, a
        # private key, a NAME=value secret
        script = work / "leak.py"
        script.write_text(
            "import sys\n"
            "sys.stdout.write('a' * 70000 + ' ' + 'ghp_' + 'A' * 36 + '\\n')\n"
            "sys.stdout.write('-----BEGIN RSA ' + 'PRIVATE KEY-----\\n')\n"
            "sys.stdout.write('MIIEsecretkeybody\\n' * 5000)\n"
            "sys.stdout.write('-----END RSA ' + 'PRIVATE KEY-----\\n')\n"
            "sys.stdout.write('DB_PASSWORD=hunter2-secret\\nafter\\n')\n"
        )
        got_l = ok(user_tool(w, "run the leaky one", "host_command", {
            "command": f"{sys.executable} {script}", "cwd": str(work)}))  # fmt: skip
        logged = (logs / f"{got_l['id']}.log").read_text()
        for leak in ("ghp_" + "A" * 36, "MIIEsecretkeybody", "hunter2-secret"):
            assert leak not in logged, leak
        assert "***" in logged and logged.endswith("after\n")
        w.record("7 the log on disk is redacted (a token past a chunk edge, a"
                 " private key, a password)", redacted=True)  # fmt: skip
    finally:
        w.stop()
    write_world_artifact(w, ART, "host_command")


# --- trust_git_config -------------------------------------------------------------


def test_trust_git_config(tmp_path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        before = w.call(worktrees.guard_row, w.core, "app")
        with (w.repo_path / ".git" / "config").open("a") as f:
            f.write("[core]\n\tfsmonitor = false\n")
        review = ok(user_tool(w, "review app's git config", "trust_git_config",
                              {"alias": "app"}))  # fmt: skip
        assert review["recorded"] is False and len(review["sha256"]) == 64
        assert "fsmonitor" in review["review"]
        assert "<<<DATA" in review["review"]
        assert w.call(worktrees.guard_row, w.core, "app") == before
        assert acted(w, "trust_git_config") == []
        stale = review["sha256"]
        confirm = {"alias": "app", "sha256": review["sha256"]}
        trusted = ok(user_tool(w, "trust it", "trust_git_config", confirm))
        row = w.call(worktrees.guard_row, w.core, "app")
        assert trusted["recorded"] is True and row.recorded_by == "orchestrator"
        assert row.sha256 == review["sha256"]
        [audit] = acted(w, "trust_git_config")
        assert audit["message_text"] == "trust it"
        assert audit["detail"] == {"alias": "app", "sha256": review["sha256"]}
        # the file changes again: the old sha256 is refused, nothing recorded
        with (w.repo_path / ".git" / "config").open("a") as f:
            f.write("[core]\n\tsparseCheckout = false\n")
        why = err(user_tool(w, "trust it again", "trust_git_config",
                            {"alias": "app", "sha256": stale}))  # fmt: skip
        assert "changed since" in why
        assert w.call(worktrees.guard_row, w.core, "app").sha256 == stale
        w.record(
            "1 review shows the change and records nothing; confirm with its"
            " sha256 records `orchestrator`, audited; a stale sha256 is refused",
            reviewed=[review["recorded"], "fsmonitor" in review["review"]],
            trusted=[trusted["recorded"], row.recorded_by],
            stale="changed since" in why,
        )
    finally:
        w.stop()
    write_world_artifact(w, ART, "trust_git_config")


# --- restart_daemon ---------------------------------------------------------------


def test_restart_daemon(tmp_path, monkeypatch) -> None:
    execs: list[list[str]] = []
    at_exec: list[dict] = []  # fullaccess fixes: what held when it exec'd
    monkeypatch.setattr(restart, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(restart, "DELAY_SECONDS", 0.0)

    def exec_(exe: str, argv: list[str]) -> None:
        execs.append(list(argv))
        at_exec.append({
            "in_flight": sorted(restart._IN_FLIGHT),
            "replay_marker": int(w.core.get_kv(LAST_USER_MSG_KEY) or 0),
        })  # fmt: skip

    monkeypatch.setattr(restart, "EXEC", exec_)
    # in tests "uvicorn exits" is the restarter's own exec step
    monkeypatch.setattr(restart, "STOP", lambda r: r.exec_if_requested())
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        _, run = start_manual(w, "Busy run")
        # 1. busy: pending, with the running run listed
        got = ok(user_tool(w, "restart the daemon when you can", "restart_daemon", {}))
        assert got["status"] == "pending"
        assert any(run["id"] in b for b in got["busy"]), got
        pending = w.config.settings.db_path.parent / "restart.pending"
        assert pending.exists() and execs == []
        # cancel clears it
        cancelled = ok(user_tool(w, "never mind", "restart_daemon", {"cancel": True}))
        assert cancelled["status"] == "cancelled" and not pending.exists()
        time.sleep(0.3)
        assert execs == []
        # ask again; the run ends; the watcher restarts once
        again = ok(user_tool(w, "restart once idle", "restart_daemon", {}))
        assert again["status"] == "pending"
        w.call(w.manager.turn_finished, run["id"], "done")
        w.wait(lambda: execs, "the exec")
        time.sleep(0.3)
        assert len(execs) == 1
        marker = w.config.settings.db_path.parent / "restart.marker"
        request = json.loads(marker.read_text())["request_id"]
        assert [r["action"] for r in acted(w, "restart_daemon")] == [
            "restart_daemon", "restart_daemon", "restart_daemon",
        ]  # fmt: skip
        w.record(
            "1 busy: pending with the run listed; cancel clears it; once idle the"
            " watcher execs the same serve argv once",
            first=[got["status"], len(got["busy"])],
            cancelled=cancelled["status"],
            execs=len(execs),
            marker=bool(request),
        )

        # 2. the next start records daemon.restarted and says so
        w.restart()
        events = [
            e for e in w.call(w.core.events_for, "daemon", "daemon")
            if e["kind"] == "daemon.restarted"
        ]  # fmt: skip
        assert [e["request_id"] for e in events] == [request]
        assert not marker.exists()
        said = w.wait(
            lambda: w.call(
                lambda: w.core.conn.execute(
                    "SELECT text FROM messages WHERE text = 'Restarted.'"
                ).fetchall()
            ),
            "Restarted. in chat",
        )
        assert len(said) == 1

        # 3. idle now: restarts at once
        before = len(execs)
        now = ok(user_tool(w, "restart now", "restart_daemon", {}))
        assert now["status"] == "restarting"
        w.wait(lambda: len(execs) == before + 1, "the immediate exec")
        w.record(
            "2 the next start records daemon.restarted and says Restarted.; idle"
            " restarts at once",
            restarted=len(events),
            said=len(said),
            idle=now["status"],
        )
        # 4. refused outside the operator's message
        refused = w.call(w.brain.call_in_wake, "run_idle", "restart_daemon", {})
        assert refused.get("is_error") is True

        # 5. fullaccess fixes: asked in chat, the restart waits for the
        # orchestrator's turn to end (the message marked handled first), and
        # a replay of that message restarts nothing
        w.restart()
        before = len(execs)
        w.brain_script["user"] = {"restart yourself": ("restart_daemon", {})}
        mid = w.chat("please restart yourself")
        w.wait(lambda: len(execs) == before + 1, "the exec after the turn")
        call = next(c for c in w.brain_calls if c["tool"] == "restart_daemon"
                    and "this turn ends" in c["result"])  # fmt: skip
        assert json.loads(call["result"])["status"] == "restarting"
        rowid = w.call(w.core.message_rowid, mid)
        assert restart.ORCH_TURN not in at_exec[-1]["in_flight"], at_exec
        assert at_exec[-1]["replay_marker"] >= rowid, (at_exec, rowid)
        w.restart()
        [last] = [
            e for e in w.call(w.core.events_for, "daemon", "daemon")
            if e["kind"] == "daemon.restarted"
        ][-1:]  # fmt: skip
        assert last["message_id"] == mid

        async def replay() -> dict:
            assert w.brain is not None
            with w.brain.tools.in_wake("user_message", mid):
                return await w.brain.call("restart_daemon", {})

        again = ok(w.call(replay))
        assert again["status"] == "already restarted", again
        time.sleep(0.3)
        assert len(execs) == before + 1
        w.record(
            "3 asked in chat: restarts once the orchestrator's turn ends (the"
            " message already marked handled); a replay of the message"
            " restarts nothing",
            during_turn=json.loads(call["result"])["status"],
            turn_in_flight_at_exec=False,
            message_handled_at_exec=True,
            replay=again["status"],
        )

        # 6. fullaccess fixes: a Core push outside a workflow step is busy
        _, run2 = start_manual(w, "Push me")
        w.call(w.manager.turn_finished, run2["id"], "done")
        task2 = w.call(w.core.get_run, run2["id"]).task_id
        held: dict[str, Any] = {}

        async def slow_push(*a: Any, **k: Any) -> dict:
            held["busy"] = w.manager.restarter.busy()
            return {"pushed": "stand-in"}

        monkeypatch.setattr(push_branch, "_push", slow_push)
        got_p = w.call(
            push_branch.push_task_branch, w.core, w.config,
            w.call(w.core.get_task, task2), None, operator=True, runner=None,
        )  # fmt: skip
        assert got_p == {"pushed": "stand-in"}
        assert f"Core pushing sb/{task2}" in held["busy"], held
        assert f"Core pushing sb/{task2}" not in w.manager.restarter.busy()
        w.record("4 a Core push outside a step counts as busy",
                 busy_during_push=True)  # fmt: skip
    finally:
        w.stop()
    write_world_artifact(w, ART, "restart_daemon")


def start_manual(w: World, title: str) -> tuple[dict, dict]:
    r = w.api(
        "POST", "/api/tasks", json={"title": title, "repo": "app", "start": True}
    )
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    runs = w.wait(lambda: w.api("GET", f"/api/tasks/{tid}").json()["runs"], title)
    w.wait(
        lambda: w.call(w.core.get_run, runs[0]["id"]).status == "running",
        "the run running",
    )
    return r.json(), runs[0]


# --- answer_question (escalated) and amend_delivery (cancel_question) ----------


def test_answer_escalated_and_amend_cancel_question(tmp_path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(w, a, "Queue 409 (full control)")
        brun = f["build_run"]
        # 1. a routine question the orchestrator escalated
        _, qid = asked(w, brun["id"], "routine", {"question": "Which status code?"})
        w.call(routine.escalate_routine, w.manager, qid, "not sure", by="orchestrator")
        own = w.call(
            lambda: _in_routine_wake(w, qid, "answer_question",
                                     {"question_id": qid, "text": "409"})
        )  # fmt: skip
        assert "escalated" in err(own)
        got = ok(user_tool(w, "answer it: 409", "answer_question",
                           {"question_id": qid, "text": "409"}))  # fmt: skip
        assert got["status"] == "answered"
        [audit] = acted(w, "answer_question")
        assert audit["message_text"] == "answer it: 409"
        assert audit["detail"]["question_id"] == qid
        w.record(
            "1 an escalated routine question: refused in its routine wake,"
            " answered on the operator's message, audited",
            own_wake="escalated" in text_of(own),
            answered=got["status"],
        )

        # 2. a re-plan past the builder's pending decision question
        decision = {"questions": [{"question": "Which?", "options": []}]}
        _, dq = asked(w, brun["id"], "decision", decision)
        note = {"task_id": f["task"], "note": "Return JSON too.", "then": "replan"}
        no_flag = err(user_tool(w, "replan with JSON", "amend_delivery", note))
        assert "answers it first" in no_flag
        assert control.CANCEL_HINT in no_flag
        assert w.call(w.core.get_question, dq).status == "pending"
        replace = {**note, "cancel_question": True}
        done = ok(user_tool(w, "replace it: replan", "amend_delivery", replace))
        assert done["then"] == "replan"
        q = w.call(w.core.get_question, dq)
        assert q.status == "cancelled", q.status
        dismissed = [
            e for e in w.call(w.core.events_for, "question", dq)
            if e["kind"] == "question.dismissed"
        ]  # fmt: skip
        assert [d["by"] for d in dismissed] == ["operator_ask"]
        [amend] = acted(w, "amend_delivery")
        assert amend["detail"]["dismissed"] == [dq]
        # the new plan waits for the operator's gate
        plan = w.wait(lambda: w.step("plan", "running"), "the re-plan run")
        prun = w.wait(lambda: w.run_of(plan), "the re-plan run row")
        a.plan(prun, criteria=["POST /queue answers 409 with JSON"])
        a.finish(prun)
        gate = w.wait(w.question, "the new plan gate")
        assert gate["kind"] == "approval" and gate["status"] == "pending"
        w.record(
            "2 a re-plan with a pending decision: refused without the flag; with"
            " cancel_question dismissed by operator_ask; the new plan waits at"
            " the plan gate",
            no_flag="answers it first" in no_flag,
            question=q.status,
            dismissed_by=[d["by"] for d in dismissed],
            gate=[gate["kind"], gate["status"]],
        )
    finally:
        w.stop()
    write_world_artifact(w, ART, "questions")


async def _in_routine_wake(w: World, qid: str, name: str, args: dict) -> dict:
    assert w.brain is not None
    with w.brain.tools.in_wake("routine_question", None, (qid,)):
        return await w.brain.call(name, args)


# --- integrations_status ----------------------------------------------------------


def test_integrations_status(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GH_TOKEN", GH_FAKE)
    monkeypatch.setenv("LINEAR_API_KEY", LINEAR_FAKE)
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", SECRET)
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        got = w.call(w.brain.call_in_wake, "run_idle", "integrations_status", {})
        data = ok(got)
        assert set(data) >= {"github", "telegram", "mcp", "connectors", "linear"}
        assert data["telegram"]["configured"] is True
        assert data["linear"]["status"] in ("off", "on", "error")
        blob = json.dumps(data)
        for leak in (GH_FAKE, LINEAR_FAKE, SECRET, str(CHAT), str(w.gh_dir)):
            assert leak not in blob, leak
        w.record(
            "1 ungated: GitHub, Telegram, MCP, connector and Linear words; no"
            " token, token path or chat id",
            keys=sorted(data),
            telegram=data["telegram"],
            linear=data["linear"]["status"],
        )
    finally:
        w.stop()
    write_world_artifact(w, ART, "integrations")
