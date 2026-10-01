"""End-to-end M1 flow through the real app; the only fake is the agent runtime.

Approach: the real app from `build()` runs inside `TestClient` used as a
context manager, so the lifespan (recover + pump + ticker) runs on the
client's anyio portal event loop. Everything the operator does goes through
HTTP. The fake *agent's* actions (asking a question, finishing a turn) must run
on that same loop, so they are executed with `client.portal.call(...)`.

The ordered transcript of observable facts is compared with the committed
`artifacts/m1_flow.e2e.json`; set SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it.
"""

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import Config
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m1_flow.e2e.json"
H = {"Tailscale-User-Login": "me@example.com"}


class Transcript:
    def __init__(self, tmp_path: Path) -> None:
        self.steps: list[dict[str, Any]] = []
        self._ids: dict[str, str] = {}
        self._tmp = str(tmp_path)

    def alias(self, real: str, placeholder: str) -> None:
        self._ids[real] = placeholder

    def clean(self, value: Any) -> Any:
        if isinstance(value, str):
            for real, placeholder in self._ids.items():
                value = value.replace(real, placeholder)
            return value.replace(self._tmp, "<tmp>")
        if isinstance(value, list | tuple):
            return [self.clean(v) for v in value]
        if isinstance(value, dict):
            return {k: self.clean(v) for k, v in value.items()}
        return value

    def add(self, step: str, **facts: Any) -> None:
        self.steps.append({"step": step, **self.clean(facts)})


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=_ENV,
    ).stdout.strip()


def kinds(events: list[dict[str, Any]]) -> list[str]:
    return [e["kind"] for e in events]


def runtime_calls(fake: FakeRuntime) -> dict[str, Any]:
    return {
        "started": [p for _, p in fake.started],
        "resumed": [p for _, p in fake.resumed],
        "sent": [[text, mode] for _, text, mode in fake.sent],
        "closed": len(fake.closed),
    }


def test_m1_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    repo = make_repo(tmp_path / "repo")
    tr = Transcript(tmp_path)

    def http(client, method, template, real_path=None, **kw):
        r = client.request(method, real_path or template, headers=H, **kw)
        return r

    # ---- first daemon ----
    fake = FakeRuntime()
    app, manager = build(config, runtimes={"claude": fake})
    core = manager.core
    with TestClient(app) as client:
        # 1. create + start
        r = http(
            client,
            "POST",
            "/api/tasks",
            json={"title": "E2E task", "repo": "app", "start": True},
        )
        task = r.json()
        tid = task["id"]
        tr.alias(tid, "t1")
        runs = http(client, "GET", "/api/tasks/{task_id}", f"/api/tasks/{tid}")
        rid = runs.json()["runs"][0]["id"]
        tr.alias(rid, "r1")
        branches = git(
            "branch", "--list", "sb/*", "--format=%(refname:short)", cwd=repo.path
        ).split()
        tr.add(
            "1 create and start task",
            http="POST /api/tasks",
            status=r.status_code,
            task={k: task[k] for k in ("status", "repo", "title", "branch")},
            run_count=len(runs.json()["runs"]),
            run_status=runs.json()["runs"][0]["status"],
            worktree=task["worktree"],
            worktree_exists=Path(task["worktree"]).is_dir(),
            branches=branches,
            fake=runtime_calls(fake),
        )

        # 2. the fake agent asks a decision question (on the app loop)
        body = {
            "questions": [
                {
                    "question": "Colour?",
                    "options": [{"label": "red"}, {"label": "blue"}],
                }
            ]
        }

        async def ask() -> asyncio.Task:
            pending = fake.ask(rid, "decision", body)
            for _ in range(200):
                if core.pending_question_for(rid):
                    return pending
                await asyncio.sleep(0.01)
            raise AssertionError("question never raised")

        pending = client.portal.call(ask)
        qid = core.pending_question_for(rid).id
        tr.alias(qid, "q1")
        inbox = http(client, "GET", "/api/inbox").json()
        tr.add(
            "2 agent asks a decision question",
            http="GET /api/inbox",
            pending_questions=[
                {"id": q["id"], "kind": q["kind"], "status": q["status"]}
                for q in inbox["questions"]
            ],
            ask_resolved=pending.done(),
        )

        # 3. an invalid answer is rejected without consuming the question; then
        # answer through the phone page; the second answer conflicts
        invalid = http(
            client,
            "POST",
            "/api/questions/{question_id}/answer",
            f"/api/questions/{qid}/answer",
            json={"answer": {}},
        )
        after_invalid = core.get_question(qid).status
        page = http(client, "GET", "/")
        first = http(
            client,
            "POST",
            "/q/{question_id}",
            f"/q/{qid}",
            data={"q0": "red"},
            follow_redirects=False,
        )
        result = client.portal.call(asyncio.wait_for, pending, 5)
        second = http(
            client,
            "POST",
            "/q/{question_id}",
            f"/q/{qid}",
            data={"q0": "blue"},
            follow_redirects=False,
        )
        answered = http(
            client, "GET", "/api/questions/{question_id}", f"/api/questions/{qid}"
        ).json()
        tr.add(
            "3 answer via page",
            invalid_api_answer={
                "method": "POST",
                "path": "/api/questions/{question_id}/answer",
                "status": invalid.status_code,
                "question_status_after": after_invalid,
            },
            inbox_lists_question=f"/q/{qid}" in page.text,
            first_post={
                "method": "POST",
                "path": "/q/{question_id}",
                "status": first.status_code,
                "location": first.headers.get("location"),
            },
            agent_received=result,
            second_post={
                "method": "POST",
                "path": "/q/{question_id}",
                "status": second.status_code,
            },
            question={
                k: answered[k]
                for k in ("status", "answer", "answered_by", "answered_via")
            },
            question_events=kinds(core.events_for("question", qid)),
        )

        # 4. agent finishes its turn (on the app loop)
        client.portal.call(manager.turn_finished, rid, "all done for now")
        run = http(client, "GET", "/api/runs/{run_id}", f"/api/runs/{rid}").json()
        tr.add(
            "4 turn finished",
            http="GET /api/runs/{run_id}",
            run_status=run["status"],
        )

        # 5. operator follow-up
        sent = http(
            client,
            "POST",
            "/api/runs/{run_id}/send",
            f"/api/runs/{rid}/send",
            json={"text": "also add tests"},
        )
        run = http(client, "GET", "/api/runs/{run_id}", f"/api/runs/{rid}").json()
        tr.add(
            "5 operator follow-up",
            http="POST /api/runs/{run_id}/send",
            status=sent.status_code,
            body=sent.json(),
            run_status=run["status"],
            fake=runtime_calls(fake),
        )
    core.conn.close()

    # ---- 6. restart: new app on the same config/DB, fresh runtime ----
    fake2 = FakeRuntime()
    app2, manager2 = build(config, runtimes={"claude": fake2})
    with TestClient(app2) as client2:
        run = http(client2, "GET", "/api/runs/{run_id}", f"/api/runs/{rid}").json()
        tr.add(
            "6 restart and recover",
            http="GET /api/runs/{run_id}",
            run_status=run["status"],
            fake=runtime_calls(fake2),
            run_events_tail=kinds(run["events"])[-3:],
        )

        # 7. close the task
        closed = http(
            client2,
            "POST",
            "/api/tasks/{task_id}/close",
            f"/api/tasks/{tid}/close",
            json={"status": "done"},
        )
        detail = http(
            client2, "GET", "/api/tasks/{task_id}", f"/api/tasks/{tid}"
        ).json()
        final_run = http(
            client2, "GET", "/api/runs/{run_id}", f"/api/runs/{rid}"
        ).json()
        tr.add(
            "7 close task",
            http="POST /api/tasks/{task_id}/close",
            status=closed.status_code,
            task_status=closed.json()["status"],
            run_status=final_run["status"],
            worktree_exists=Path(detail["worktree"]).exists(),
            branches=git(
                "branch", "--list", "sb/*", "--format=%(refname:short)", cwd=repo.path
            ).split(),
            fake=runtime_calls(fake2),
            task_events=kinds(detail["events"]),
            run_events=kinds(final_run["events"]),
        )
    manager2.core.conn.close()

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
