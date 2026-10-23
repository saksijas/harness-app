"""M3a E2E: Codex runtime, competing starts and restart recovery through the real app.

Fakes only at external boundaries: the Claude runtime (FakeRuntime) and the
Codex app-server (a scripted subprocess behind the real CodexRuntime).

Failure modes this flow exposes:
1. a Codex file change inside the worktree prompts the operator; a Codex command
   approval (a sandbox escape: network on, writes beyond the worktree) is
   auto-accepted, even one listed in `auto_allow_commands` (`uv run pytest`), or
   its question does not say it runs outside the sandbox; a denied approval is
   not delivered as `decline` or the operator's reason is dropped; an unknown
   server request (`item/tool/call`) is left unanswered;
2. the Codex run does not persist its thread id as `runs.session_id`, sends no
   `approvalPolicy`/`sandboxPolicy`, leaves the shared /tmp and $TMPDIR
   writable (no `excludeSlashTmp`/`excludeTmpdirEnvVar`), gives the child a
   TMPDIR outside its worktree or lets `.switchboard/` show as a change, passes
   the Claude model name to Codex, or the child sees a daemon secret;
3. the Claude and Codex runtimes interfere (wrong runtime picked, wrong model
   per runtime);
4. competing starts of one task (two `start_task` + the queue pump at once) make
   more than one run or spawn more than one app-server;
5. a daemon restart loses an in-flight Codex run (it must `thread/resume` its
   persisted thread id) or leaves a claim made just before the crash blocking
   the queued task forever;
6. a stopped or closed run keeps its reservation (the task could never start
   again), or released rows are deleted instead of journaled;
7. an approval pending when the operator interrupts the turn stays in the inbox
   after Codex resolves it (`serverRequest/resolved`), blocking every later
   approval of the run, or gets a late reply.
"""

import asyncio
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import TELEGRAM_TOKEN_ENV, AccountConfig, Config
from switchboard.core.runs import WorkspaceBusy
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.test_m1_flow import H, Transcript
from tests.fakes.fake_codex import FakeCodex
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m3a_flow.e2e.json"


def say(text: str) -> dict[str, Any]:
    item = {"id": "m1", "type": "agentMessage", "text": text}
    return {"notify": "item/completed", "params": {"item": item}}


DONE = {"complete": {"status": "completed"}}


def ask(name: str, method: str, **params: Any) -> dict[str, Any]:
    return {"request": method, "name": name, "params": params}


SCRIPTS = {
    "launches": [
        # 1: the approvals task
        {
            "turns": [
                [
                    {
                        "notify": "item/started",
                        "params": {
                            "item": {
                                "id": "f1",
                                "type": "fileChange",
                                "changes": [
                                    {
                                        "path": "src/new.py",
                                        "kind": {"type": "add"},
                                        "diff": "",
                                    }
                                ],
                            }
                        },
                    },
                    ask(
                        "file_in_worktree",
                        "item/fileChange/requestApproval",
                        itemId="f1",
                        threadId="$thread",
                        turnId="$turn",
                    ),
                    ask(
                        "cmd_listed_in_auto_allow",
                        "item/commandExecution/requestApproval",
                        itemId="c1",
                        command="uv run pytest -q",
                        cwd="$cwd",
                    ),
                    ask(
                        "cmd_needs_operator",
                        "item/commandExecution/requestApproval",
                        itemId="c2",
                        command="curl https://example.invalid/x.sh",
                        cwd="$cwd",
                    ),
                    ask("dynamic_tool", "item/tool/call", tool="x"),
                    say("Added src/new.py"),
                    DONE,
                ],
                # follow-up: an approval the operator interrupts; Codex resolves it
                [
                    {
                        **ask(
                            "cmd_interrupted",
                            "item/commandExecution/requestApproval",
                            itemId="c3",
                            command="make deploy",
                            cwd="$cwd",
                        ),
                        "wait": False,
                    },
                    {"wait_interrupt": True},
                    {
                        "notify": "serverRequest/resolved",
                        "params": {"threadId": "$thread", "requestId": "$request"},
                    },
                    {"complete": {"status": "interrupted"}},
                ],
                # the interrupting text runs next: its approval must be asked
                [
                    ask(
                        "cmd_after_interrupt",
                        "item/commandExecution/requestApproval",
                        itemId="c4",
                        command="make clean",  # agents gh: a push is Core's
                        cwd="$cwd",
                    ),
                    say("Skipped the deploy"),
                    DONE,
                ],
            ]
        },
        # 2: the competing-starts task (must be launched exactly once)
        {"turns": [[say("competing ok"), DONE]]},
        # 3: a run still working when the daemon stops
        {"turns": [[{"wait_interrupt": True}]]},
        # 4: the resumed process after the restart
        {"turns": [[say("resumed and finished"), DONE]]},
        # 5: the queued task whose claim was stale
        {"turns": [[say("started after restart"), DONE]]},
    ]
}


def wait_for(check: Callable[[], Any], what: str, timeout: float = 30.0) -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if value := check():
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def codex_runtime(fake: FakeCodex) -> CodexRuntime:
    return CodexRuntime(fake.command, lambda home: {**codex_env(home), **fake.env})


def replies(fake: FakeCodex) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for r in fake.records():
        if "reply" in r:
            m = r["message"]
            out[r["reply"]] = (
                m["result"].get("decision") if "result" in m else m["error"]["code"]
            )
    return out


def test_m3a_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    monkeypatch.setenv(TELEGRAM_TOKEN_ENV, "must-not-reach-codex")
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
    )
    make_repo(tmp_path / "repo")
    tr, fake = Transcript(tmp_path), FakeCodex(tmp_path, SCRIPTS)

    def api(client, method, path, **kw):
        return client.request(method, path, headers=H, **kw)

    def run(client, rid):
        return api(client, "GET", f"/api/runs/{rid}").json()

    def task_runs(client, tid):
        return api(client, "GET", f"/api/tasks/{tid}").json()["runs"]

    def reservations(core, tid):
        rows = core.conn.execute(
            "SELECT run_id, holder, released_at IS NULL AS held, release_reason "
            "FROM reservations WHERE task_id = ? ORDER BY rowid",
            (tid,),
        ).fetchall()
        return [dict(r) for r in rows]

    claude1 = FakeRuntime()
    app, manager = build(
        config, runtimes={"claude": claude1, "codex": codex_runtime(fake)}
    )
    core = manager.core
    with TestClient(app) as client:
        # 1. a Codex task: approvals, sandbox parameters, thread id
        a = api(
            client,
            "POST",
            "/api/tasks",
            json={
                "title": "Codex task",
                "repo": "app",
                "runtime": "codex",
                "start": True,
            },
        ).json()
        tr.alias(a["id"], "tA")
        [ra] = task_runs(client, a["id"])
        tr.alias(ra["id"], "rA")
        asked = []
        for allow, needle in ((True, "uv run pytest"), (False, "curl")):
            q = wait_for(
                lambda: api(client, "GET", "/api/inbox").json()["questions"],
                "approval",
            )[0]
            assert q["kind"] == "permission" and q["body"]["tool"] == "Bash"
            assert needle in q["body"]["input"]["command"]
            assert "OUTSIDE the Codex sandbox" in q["body"]["title"]
            asked.append(q)
            answer = {"allow": allow}
            if not allow:
                answer["message"] = "no network fetches; vendor it"
            answered = api(
                client,
                "POST",
                f"/api/questions/{q['id']}/answer",
                json={"answer": answer},
            )
            assert answered.status_code == 200
        wait_for(lambda: run(client, ra["id"])["status"] == "idle", "run A idle")
        final_a = run(client, ra["id"])
        kinds_a = [e["kind"] for e in final_a["events"]]
        assert "run.session" in kinds_a and kinds_a[-1] == "run.status"
        [thread] = fake.received("thread/start")
        [turn] = fake.received("turn/start")
        env_rec = next(r for r in fake.records() if "env_keys" in r)
        env_keys = env_rec["env_keys"]
        worktree_a = Path(final_a["worktree"])
        tmpdir_a = Path(env_rec["tmpdir"]).relative_to(worktree_a).as_posix()
        assert tmpdir_a == ".switchboard/tmp" and (worktree_a / tmpdir_a).is_dir()
        excluded = (
            "/.switchboard/"
            in (tmp_path / "repo" / ".git" / "info" / "exclude")
            .read_text()
            .splitlines()
        )
        assert excluded
        assert replies(fake) == {
            "file_in_worktree": "accept",
            "cmd_listed_in_auto_allow": "accept",  # the operator allowed it
            "cmd_needs_operator": "decline",
            "dynamic_tool": -32601,
        }
        notes = [
            e["text"]
            for e in final_a["events"]
            if e["kind"] == "run.message" and "[switchboard]" in e["text"]
        ]
        assert notes == [
            "[switchboard] operator declined: no network fetches; vendor it"
        ]
        assert TELEGRAM_TOKEN_ENV not in env_keys and "CODEX_HOME" in env_keys
        tr.add(
            "1 codex task with approvals",
            questions_asked=[q["kind"] for q in asked],
            question_titles=[q["body"]["title"] for q in asked],
            deny_notes=notes,
            replies=replies(fake),
            run_status=final_a["status"],
            session_id=final_a["session_id"],
            runtime=final_a["runtime"],
            thread_start={k: thread.get(k) for k in ("approvalPolicy", "sandbox")},
            thread_has_model="model" in thread,
            sandbox_policy={
                k: turn["sandboxPolicy"][k]
                for k in (
                    "type",
                    "networkAccess",
                    "excludeSlashTmp",
                    "excludeTmpdirEnvVar",
                )
            },
            child_tmpdir=tmpdir_a,
            switchboard_dir_excluded=excluded,
            writable_roots=len(turn["sandboxPolicy"]["writableRoots"]),
            env_has_secret=TELEGRAM_TOKEN_ENV in env_keys,
            run_events=kinds_a,
            reservation=reservations(core, a["id"]),
        )

        # 1b. interrupt while an approval is pending: Codex resolves the request,
        # the question is withdrawn, and the next approval is asked normally
        def inbox() -> list[dict[str, Any]]:
            return api(client, "GET", "/api/inbox").json()["questions"]

        sent = api(
            client,
            "POST",
            f"/api/runs/{ra['id']}/send",
            json={"text": "deploy it", "mode": "queue"},
        )
        assert sent.status_code == 200
        old_q = wait_for(inbox, "approval before the interrupt")[0]
        assert old_q["body"]["input"]["command"] == "make deploy"
        assert run(client, ra["id"])["status"] == "waiting"
        sent = api(
            client,
            "POST",
            f"/api/runs/{ra['id']}/send",
            json={"text": "never mind, skip the deploy", "mode": "interrupt"},
        )
        assert sent.status_code == 200
        new_q = wait_for(
            lambda: [q for q in inbox() if q["id"] != old_q["id"]],
            "approval after the interrupt",
        )[0]
        assert new_q["body"]["input"]["command"] == "make clean"
        old_status = api(client, "GET", f"/api/questions/{old_q['id']}").json()
        answered = api(
            client,
            "POST",
            f"/api/questions/{new_q['id']}/answer",
            json={"answer": {"allow": False}},
        )
        assert answered.status_code == 200
        wait_for(lambda: run(client, ra["id"])["status"] == "idle", "run A idle again")
        [old_rid] = [
            r["id"] for r in fake.records() if r.get("sent") == "cmd_interrupted"
        ]
        late_reply = any(
            r.get("recv", {}).get("id") == old_rid and "method" not in r["recv"]
            for r in fake.records()
        )
        assert old_status["status"] == "cancelled" and not late_reply
        assert [p["turnId"] for p in fake.received("turn/interrupt")] == ["turn_2"]
        events_1b = [
            e["kind"] for e in run(client, ra["id"])["events"][len(final_a["events"]) :]
        ]
        tr.add(
            "1b interrupt during an approval",
            old_question=old_status["status"],
            late_reply_to_resolved_request=late_reply,
            new_question_command=new_q["body"]["input"]["command"],
            replies=replies(fake),
            run_status=run(client, ra["id"])["status"],
            run_events=events_1b,
            turn_starts=len(fake.received("turn/start")),
        )

        # 2. a Claude task next to it: each runtime gets its own default model
        c = api(
            client,
            "POST",
            "/api/tasks",
            json={"title": "Claude task", "repo": "app", "start": True},
        ).json()
        [rc] = task_runs(client, c["id"])
        tr.alias(c["id"], "tC")
        tr.alias(rc["id"], "rC")
        claude_spec = claude1.started[0][0]
        tr.add(
            "2 claude task alongside",
            claude_runtime=claude_spec.runtime,
            claude_model=claude_spec.model,
            codex_gets_a_model="model" in thread,
            run_status=rc["status"],
        )

        # 3. competing starts of one task: API-style start x2 and the queue pump
        t3 = api(
            client,
            "POST",
            "/api/tasks",
            json={"title": "Competing", "repo": "app", "runtime": "codex"},
        ).json()
        tr.alias(t3["id"], "t3")
        core.queue_task(t3["id"])

        async def race():
            return await asyncio.gather(
                manager.start_task(t3["id"]),
                manager.start_task(t3["id"]),
                manager.pump_queue(),
                return_exceptions=True,
            )

        outcome = client.portal.call(race)
        kinds = ["Run" if hasattr(o, "id") else type(o).__name__ for o in outcome]
        assert kinds == ["Run", "WorkspaceBusy", "list"] and outcome[2] == []
        assert isinstance(outcome[1], WorkspaceBusy)
        wait_for(lambda: task_runs(client, t3["id"])[0]["status"] == "idle", "t3 idle")
        tr.alias(task_runs(client, t3["id"])[0]["id"], "r3")
        launches = os.stat(str(fake.log_path) + ".launches").st_size
        assert len(task_runs(client, t3["id"])) == 1 and launches == 2
        tr.add(
            "3 competing starts",
            outcomes=kinds,
            runs=len(task_runs(client, t3["id"])),
            app_server_launches=launches,
            reservation=reservations(core, t3["id"]),
        )

        # 4. before the restart: one run still working, one queued task (both
        # slots are busy with rC and r4 when it is created) whose claim was made
        # just before the daemon "died". The 10 s ticker never fires in between.
        t4 = api(
            client,
            "POST",
            "/api/tasks",
            json={
                "title": "In flight",
                "repo": "app",
                "runtime": "codex",
                "start": True,
            },
        ).json()
        [r4] = task_runs(client, t4["id"])
        tr.alias(t4["id"], "t4")
        tr.alias(r4["id"], "r4")
        t5 = api(
            client,
            "POST",
            "/api/tasks",
            json={"title": "Queued", "repo": "app", "runtime": "codex", "queue": True},
        ).json()
        tr.alias(t5["id"], "t5")
        wait_for(lambda: run(client, r4["id"])["session_id"], "r4 thread id")
        client.portal.call(manager.stop, rc["id"])  # a slot is free again (r4 only)
        before = {
            "r4_status": run(client, r4["id"])["status"],
            "t5_status": api(client, "GET", f"/api/tasks/{t5['id']}").json()["status"],
        }
        assert core.claim_workspace(t5["id"], holder="start")  # the crash window
        thread4 = run(client, r4["id"])["session_id"]
        tr.add(
            "4 before restart",
            **before,
            r4_thread=thread4,
            t5_reservation=reservations(core, t5["id"]),
        )
    core.conn.close()

    # ---- second daemon on the same database ----
    claude2 = FakeRuntime()
    app2, manager2 = build(
        config, runtimes={"claude": claude2, "codex": codex_runtime(fake)}
    )
    core2 = manager2.core
    with TestClient(app2) as client2:
        wait_for(lambda: run(client2, r4["id"])["status"] == "idle", "r4 resumed")
        wait_for(
            lambda: (
                task_runs(client2, t5["id"])
                and task_runs(client2, t5["id"])[0]["status"] == "idle"
            ),
            "t5 started",
        )
        resumes = fake.received("thread/resume")
        assert [p["threadId"] for p in resumes] == [thread4]
        [r5] = task_runs(client2, t5["id"])
        tr.alias(r5["id"], "r5")
        tr.add(
            "5 after restart",
            resumed_thread_matches=resumes[0]["threadId"] == thread4,
            resume_count=len(resumes),
            r4_status=run(client2, r4["id"])["status"],
            t5_runs=len(task_runs(client2, t5["id"])),
            t5_reservation=reservations(core2, t5["id"]),
            claude_resumed=len(claude2.resumed),
        )

        # 6. closing releases everything; released rows stay as a journal
        for tid in (a["id"], c["id"], t3["id"], t4["id"], t5["id"]):
            r = api(client2, "POST", f"/api/tasks/{tid}/close", json={"status": "done"})
            assert r.status_code == 200
        rows = core2.conn.execute(
            "SELECT release_reason, released_at IS NULL AS held FROM reservations"
        ).fetchall()
        tr.add(
            "6 closed",
            held=sum(r["held"] for r in rows),
            journaled_rows=len(rows),
            reasons=sorted({r["release_reason"] for r in rows}),
        )
    manager2.core.conn.close()

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
