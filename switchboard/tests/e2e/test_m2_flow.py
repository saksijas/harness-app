"""End-to-end M2 flow: phone (Telegram) -> orchestrator -> worker -> phone.

The real app from build() runs inside TestClient, so its lifespan (recover,
resend, poll/send loops, orchestrator loop) runs on the client's portal event
loop. Fakes sit only at the external boundaries: the Telegram Bot API (a
MockTransport server behind the real TelegramApi client), the orchestrator's
model (a scripted brain calling the real orchestrator tools) and the worker
runtime (FakeRuntime). Core, RunManager, the Telegram channel, the
orchestrator loop and the web app are production code.

Failure modes this flow exposes:
1. a stranger's message, or my own message in a group chat, reaches the
   orchestrator or gets a reply; a button press from a group answers a question;
2. my text does not wake the orchestrator or its tool call does not start a run;
3. the question does not reach Telegram with buttons and a stored message id;
4. a button press delivers the wrong answer or is recorded wrongly;
5. a second press records a second answer or is not told who answered;
6. an idle run does not wake the orchestrator or its reply is lost;
7. the orchestrator is not told about the question;
8. a daemon restart mid-wake loses my message, or replays it more than once;
9. a question whose send never completed before a restart never reaches the
   phone, or is sent more than once;
10. a replayed wake acts on a run blocked on my question (send_to_run must
    refuse), or an answer after the restart does not resume the run.

The ordered transcript is compared with artifacts/m2_flow.e2e.json; set
SWITCHBOARD_UPDATE_ARTIFACTS=1 to rewrite it after an intended change.
"""

import asyncio
import json
import os
import re  # M4 Task 16
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from switchboard import attention
from switchboard.app import build
from switchboard.channels.telegram_api import TelegramApi
from switchboard.config import Config
from switchboard.orchestrator.agent import RETRY_NOTE, BrainReply
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.test_m1_flow import Transcript
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m2_flow.e2e.json"
CHAT = 42
STRANGER = 999
GROUP = -1001234567890
QUESTION = "Which section should I add?"
FORMAT_QUESTION = "Which changelog format?"
OFFSET_KEY = "telegram.offset"


def _ok(result: Any) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result})


class FakeTelegram:
    """Bot API stand-in behind httpx.MockTransport, on the app's event loop.

    Every non-poll call is recorded. With `hold_sends` set, sendMessage never
    answers (the daemon stops while the request is in flight).
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.held: list[dict[str, Any]] = []
        self.hold_sends = False
        self.polls = 0
        self._taken = 0
        self._updates: asyncio.Queue[dict[str, Any]] | None = None
        self._next_update = 1
        self._next_message = 100

    def restart(self) -> None:
        """A new daemon: loop-bound state goes, Telegram's counters stay."""
        self._updates = None
        self.hold_sends = False
        self.polls = 0

    def _queue(self) -> asyncio.Queue[dict[str, Any]]:
        if self._updates is None:
            self._updates = asyncio.Queue()
        return self._updates

    async def push(self, update: dict[str, Any]) -> int:
        update_id = self._next_update
        self._next_update += 1
        await self._queue().put({"update_id": update_id, **update})
        return update_id

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content or b"{}")
        if method == "getUpdates":
            self.polls += 1
            try:
                update = await asyncio.wait_for(self._queue().get(), 0.05)
            except TimeoutError:
                return _ok([])
            return _ok([update])
        if method == "sendMessage" and self.hold_sends:
            self.held.append({"method": method, **payload})
            await asyncio.Event().wait()  # cancelled when the daemon stops
        self.calls.append({"method": method, **payload})
        if method == "sendMessage":
            message_id = self._next_message
            self._next_message += 1
            chat = {"id": payload["chat_id"], "type": "private"}
            result = {"message_id": message_id, "chat": chat, "text": payload["text"]}
            return _ok(result)
        return _ok(True)

    def take(self) -> list[dict[str, Any]]:
        """Calls since the previous take()."""
        new = self.calls[self._taken :]
        self._taken = len(self.calls)
        return new

    def has(self, predicate: Callable[[dict[str, Any]], bool]) -> bool:
        return any(predicate(call) for call in self.calls)


def _snapshot(prompt: str) -> dict[str, Any]:
    return json.loads(prompt.split("\n\nStatus snapshot:\n", 1)[1])


class ScriptedBrain:
    """The orchestrator's model: reacts to wake prompts by calling real tools.

    Like a model, it reads ids from the status snapshot in the prompt. The
    first wake for the changelog request hangs after acting (the daemon dies
    mid-turn); a replayed wake tries again and reports the outcome.
    """

    def __init__(self, tools: OrchestratorTools) -> None:
        self.tools = tools
        self.prompts: list[str] = []
        self.opened: list[str | None] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.hung = 0

    async def _call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await getattr(self.tools, name)(args)
        self.tool_calls.append(
            {
                "tool": name,
                "args": args,
                "result": result["content"][0]["text"],
                "is_error": result.get("is_error", False),
            }
        )
        return result

    async def open(self, session_id: str | None) -> None:
        self.opened.append(session_id)

    async def ask(self, prompt: str) -> BrainReply:
        self.prompts.append(prompt)
        replayed = prompt.startswith(RETRY_NOTE)
        event = prompt.removeprefix(RETRY_NOTE)
        if event.startswith("[user_message]") and "fix the readme" in event:
            await self._call(
                "create_task",
                {
                    "title": "Fix the README",
                    "body": "The user asked: fix the readme in app.",
                    "repo": "app",
                    "start": True,
                },
            )
        elif event.startswith("[user_message]") and "changelog" in event:
            [run] = [
                r for r in _snapshot(prompt)["runs"] if r["title"] == "Fix the README"
            ]
            sent = await self._call(
                "send_to_run",
                {"run_id": run["run_id"], "text": "Also add a CHANGELOG.md."},
            )
            if not replayed:
                self.hung += 1
                await asyncio.Event().wait()  # mid-turn when the daemon stops
            if sent.get("is_error"):
                text = (
                    "The changelog request is with the run already; it is "
                    "waiting for your answer on the changelog format."
                )
            else:
                text = "Passed the changelog request to the run."
            await self._call("reply_to_user", {"text": text})
        elif event.startswith("[run_idle]"):
            await self._call(
                "reply_to_user",
                {"text": "Fix the README: done, a Usage section was added. What next?"},
            )
        return BrainReply("orch-session-1", False, "ok")

    async def close(self) -> None:
        pass


def wait_until(client: TestClient, predicate: Callable[[], bool], what: str) -> None:
    async def poll() -> None:
        for _ in range(500):
            if predicate():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"timed out waiting for {what}")

    client.portal.call(poll)


def head(prompt: str) -> str:
    return prompt.split("\n\nStatus snapshot:")[0]


def private_chat(user: int) -> dict[str, Any]:
    return {"id": user, "type": "private", "first_name": f"user{user}"}


def group_chat() -> dict[str, Any]:
    return {"id": GROUP, "type": "supergroup", "title": "Team"}


def message(
    chat: dict[str, Any], sender: int, message_id: int, text: str
) -> dict[str, Any]:
    return {
        "message": {
            "message_id": message_id,
            "date": 1_790_000_000 + message_id,
            "chat": chat,
            "from": {"id": sender, "is_bot": False, "first_name": f"user{sender}"},
            "text": text,
        }
    }


def tap(
    callback_id: str, chat: dict[str, Any], message_id: int, data: str
) -> dict[str, Any]:
    return {
        "callback_query": {
            "id": callback_id,
            "from": {"id": CHAT, "is_bot": False, "first_name": f"user{CHAT}"},
            "chat_instance": "-5550001",
            "data": data,
            "message": {"message_id": message_id, "chat": chat, "text": "…"},
        }
    }


def push_and_wait(client: TestClient, server: FakeTelegram, core, update) -> None:
    """Push one update and wait until the channel has handled it (offset moved)."""
    update_id = client.portal.call(server.push, update)
    wait_until(
        client,
        lambda: core.get_kv(OFFSET_KEY) == str(update_id + 1),
        f"update {update_id} to be handled",
    )


def outgoing(core) -> list[list[Any]]:
    return [
        [m.direction, m.channel, m.question_id, m.external_id]
        for m in reversed(core.recent_messages())
    ]


def test_m2_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    # gate: Pair Task 3 holds a task's pushes for 30 s after its last one (a
    # burst; its own tests: test_attention_telegram). This flow is about
    # sends in flight across a restart, on the real clock, so no burst.
    monkeypatch.setattr(attention, "BURST_SECONDS", 0)
    make_repo(tmp_path / "repo")
    config.settings.telegram_chat_id = CHAT
    config.settings.web_base_url = "https://box.example.ts.net"
    tr = Transcript(tmp_path)
    # M4 Task 16: user wakes name their message id (`[m_…] The user wrote`);
    # alias each id in order of first appearance so the artifact stays
    # deterministic.
    add_step = tr.add

    def add_aliasing_message_ids(step: str, **facts: Any) -> None:
        text = json.dumps(facts)
        for real in re.findall(r"\[(m_[0-9a-f]+)\] The user wrote", text):
            if real not in message_ids:
                message_ids.append(real)
                tr.alias(real, f"m{len(message_ids)}")
        add_step(step, **facts)

    message_ids: list[str] = []

    tr.add = add_aliasing_message_ids  # type: ignore[method-assign]
    # end M4 Task 16
    server = FakeTelegram()
    brains: list[ScriptedBrain] = []

    def brain_factory(tools: OrchestratorTools) -> ScriptedBrain:
        brains.append(ScriptedBrain(tools))
        return brains[-1]

    def daemon(fake: FakeRuntime):
        server.restart()
        api = TelegramApi(
            "123:TEST-TOKEN", transport=httpx.MockTransport(server.handle)
        )
        app, manager = build(
            config,
            runtimes={"claude": fake},
            telegram_api=api,
            brain_factory=brain_factory,
            environ={},
            telegram_min_interval=0.0,
        )
        # orchestrator first: this flow is the operator answering a run's
        # decision (held questions: test_orch_first_questions.py)
        manager.orchestrator_first = None
        return app, manager

    # ---- first daemon ----
    fake = FakeRuntime()
    app, manager = daemon(fake)
    core = manager.core
    with TestClient(app) as client:
        # 1. a stranger and a group write to the bot, then I hand over a task
        stranger = message(private_chat(STRANGER), STRANGER, 1, "hi bot")
        push_and_wait(client, server, core, stranger)
        in_group = message(group_chat(), CHAT, 2, "fix everything")
        push_and_wait(client, server, core, in_group)
        ignored = {
            "user_messages": len(core.recent_messages()),
            "brain_wakes": len(brains[0].prompts),
            "telegram": server.take(),
        }
        client.portal.call(
            server.push, message(private_chat(CHAT), CHAT, 3, "fix the readme in app")
        )
        wait_until(client, lambda: len(fake.started) == 1, "a run to start")
        [task] = core.list_tasks()
        [run] = core.list_runs()
        tr.alias(task.id, "t1")
        tr.alias(run.id, "r1")
        tr.add(
            "1 strangers are ignored; I text the bot; the orchestrator starts a task",
            ignored_before_my_text=ignored,
            user_messages=[
                [m.channel, m.text]
                for m in core.recent_messages()
                if m.direction == "user_to_orch"
            ],
            brain_wakes=[head(p) for p in brains[0].prompts],
            brain_tools=brains[0].tool_calls,
            task={
                "title": task.title,
                "repo": task.repo,
                "status": core.get_task(task.id).status,
            },
            run_status=core.get_run(run.id).status,
            worker_prompt=fake.started[0][1],
            telegram=server.take(),
        )

        # 2. the agent asks a single-choice decision (on the app loop)
        body = {
            "questions": [
                {
                    "question": QUESTION,
                    "header": "Section",
                    "options": [{"label": "Install"}, {"label": "Usage"}],
                    "multiSelect": False,
                }
            ]
        }

        async def ask(agent: FakeRuntime, run_id: str, b: dict) -> asyncio.Task:
            pending = agent.ask(run_id, "decision", b)
            for _ in range(200):
                if core.pending_question_for(run_id):
                    return pending
                await asyncio.sleep(0.01)
            raise AssertionError("question never raised")

        pending = client.portal.call(ask, fake, run.id, body)
        q = core.pending_question_for(run.id)
        tr.alias(q.id, "q1")

        def stamped(question_id: str) -> bool:
            row = core.question_message(question_id, "telegram")
            return row is not None and row.external_id is not None

        wait_until(client, lambda: stamped(q.id), "the question message")
        wait_until(client, lambda: len(brains[0].prompts) == 2, "the question wake")
        stored = core.question_message(q.id, "telegram")
        sent = server.take()
        tr.add(
            "2 the agent asks; the question reaches Telegram with buttons",
            telegram=sent,
            question_message={
                "direction": stored.direction,
                "external_id": stored.external_id,
            },
            run_status=core.get_run(run.id).status,
            brain_wakes=[head(p) for p in brains[0].prompts],
        )

        # 3. a press of the button from a group is ignored; then I tap "Usage"
        usage = sent[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        msg_id = int(stored.external_id)
        push_and_wait(client, server, core, tap("cb-0", group_chat(), msg_id, usage))
        group_press = {
            "question_status": core.get_question(q.id).status,
            "agent_received": pending.done(),
            "telegram": server.take(),
        }
        client.portal.call(server.push, tap("cb-1", private_chat(CHAT), msg_id, usage))
        received = client.portal.call(asyncio.wait_for, pending, 5)
        wait_until(
            client,
            lambda: server.has(lambda c: c.get("callback_query_id") == "cb-1"),
            "the tap to be acknowledged",
        )
        answered = core.get_question(q.id)
        tr.add(
            "3 a group press is ignored; I tap Usage; the agent gets the answer",
            group_press=group_press,
            agent_received=received,
            question={
                "status": answered.status,
                "answer": answered.answer,
                "answered_by": answered.answered_by,
                "answered_via": answered.answered_via,
            },
            question_events=[e["kind"] for e in core.events_for("question", q.id)],
            telegram=server.take(),
        )

        # 4. a second tap on the same button
        client.portal.call(server.push, tap("cb-2", private_chat(CHAT), msg_id, usage))
        wait_until(
            client,
            lambda: server.has(lambda c: c.get("callback_query_id") == "cb-2"),
            "the second tap to be acknowledged",
        )
        tr.add(
            "4 a second tap is told who answered",
            telegram=server.take(),
            answer_after=core.get_question(q.id).answer,
            question_events=[e["kind"] for e in core.events_for("question", q.id)],
        )

        # 5. the run finishes its turn; the orchestrator tells me
        client.portal.call(manager.turn_finished, run.id, "Added a Usage section")

        # gate: a reply the run's news woke is a relay, Unread on the web since
        # Pair Task 3 (quiet relays): recorded with its item, never pushed
        def replied() -> bool:
            rows = [m for m in core.recent_messages() if m.direction == "orch_to_user"]
            return len(rows) == 1 and core.conn.execute(
                "SELECT 1 FROM attention_items WHERE message_id = ?"
                " AND event_kind = 'chat.relay' AND decision = 'unread'",
                (rows[0].id,),
            ).fetchone() is not None

        wait_until(client, replied, "the orchestrator's reply")
        [relay] = [m for m in core.recent_messages() if m.direction == "orch_to_user"]
        assert relay.external_id is None, "a relay was pushed to Telegram"
        tr.add(
            "5 the run goes idle; the orchestrator tells me",
            run_status=core.get_run(run.id).status,
            brain_wakes=[head(p) for p in brains[0].prompts],
            brain_tools=brains[0].tool_calls[1:],
            brain_opened=brains[0].opened,
            session=core.get_kv("orchestrator.session_id"),
            telegram=server.take(),
            messages=outgoing(core),
            relay=relay.text,  # gate: Unread on the web, not on the phone
        )

        # 6. I ask for more; the orchestrator steers the run and the daemon
        # stops mid-wake, while the run's next question is still being sent
        client.portal.call(
            server.push,
            message(private_chat(CHAT), CHAT, 4, "also add a changelog"),
        )
        wait_until(client, lambda: brains[0].hung == 1, "the wake to be mid-turn")
        server.hold_sends = True
        format_body = {
            "questions": [
                {
                    "question": FORMAT_QUESTION,
                    "options": [{"label": "Keep a Changelog"}, {"label": "Plain"}],
                    "multiSelect": False,
                }
            ]
        }
        pending2 = client.portal.call(ask, fake, run.id, format_body)
        q2 = core.pending_question_for(run.id)
        tr.alias(q2.id, "q2")
        wait_until(client, lambda: len(server.held) == 1, "the question send")

        async def agent_session_dies() -> None:
            pending2.cancel()
            await asyncio.gather(pending2, return_exceptions=True)

        client.portal.call(agent_session_dies)
        tr.add(
            "6 the orchestrator steers the run; the daemon stops mid-wake",
            brain_wakes=[head(p) for p in brains[0].prompts[3:]],
            brain_tools=brains[0].tool_calls[2:],
            worker_sent=[[text, mode] for _, text, mode in fake.sent],
            run_status=core.get_run(run.id).status,
            telegram_in_flight=server.held,
            question_message_external_id=core.question_message(
                q2.id, "telegram"
            ).external_id,
            replay_marker_at_latest_message=core.get_kv("orchestrator.last_user_msg")
            == str(core.message_rowid(core.messages_after("user_to_orch", 0)[-1].id)),
            telegram=server.take(),
        )
    core.conn.close()

    # ---- 7. restart: the lost message is replayed and the question resent ----
    fake2 = FakeRuntime()
    app2, manager2 = daemon(fake2)
    core2 = manager2.core
    with TestClient(app2) as client:

        def resent_once() -> bool:
            row = core2.question_message(q2.id, "telegram")
            return row is not None and row.external_id is not None

        def answered_once() -> bool:
            # gate: the reply to my message is pushed; step 5's relay stays
            # Unread (Pair Task 3), so only the reply has a Telegram id
            rows = [m for m in core2.recent_messages() if m.direction == "orch_to_user"]
            pushed = [m for m in rows if m.external_id]
            return len(rows) == 2 and len(pushed) == 1

        wait_until(client, resent_once, "the resent question")
        wait_until(client, answered_once, "the replayed wake's reply")
        resent = server.take()
        tr.add(
            "7 restart: my message is replayed once, the question resent once",
            run_status=core2.get_run(run.id).status,
            brain_opened=brains[1].opened,
            brain_wakes=[head(p) for p in brains[1].prompts],
            brain_tools=brains[1].tool_calls,
            worker_sent=[[text, mode] for _, text, mode in fake2.sent],
            telegram=resent,
            messages=outgoing(core2),
        )

        # 8. I answer the resent question; the run resumes from the restatement
        choice = resent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        q2_msg = int(core2.question_message(q2.id, "telegram").external_id)
        client.portal.call(server.push, tap("cb-3", private_chat(CHAT), q2_msg, choice))
        wait_until(
            client,
            lambda: server.has(lambda c: c.get("callback_query_id") == "cb-3"),
            "the tap on the resent question",
        )
        answered2 = core2.get_question(q2.id)
        tr.add(
            "8 I answer the resent question; the run resumes",
            question={
                "status": answered2.status,
                "answer": answered2.answer,
                "answered_via": answered2.answered_via,
            },
            run_status=core2.get_run(run.id).status,
            worker_resumed=[prompt for _, prompt in fake2.resumed],
            telegram=server.take(),
        )
    core2.conn.close()

    # ---- 9. another restart replays and resends nothing ----
    fake3 = FakeRuntime()
    app3, manager3 = daemon(fake3)
    core3 = manager3.core
    with TestClient(app3) as client:
        wait_until(client, lambda: server.polls >= 3, "the channel to poll")
        tr.add(
            "9 another restart replays and resends nothing",
            brain_opened=brains[2].opened,
            brain_wakes=[head(p) for p in brains[2].prompts],
            telegram=server.take(),
            pending_questions=len(core3.pending_questions()),
        )
    core3.conn.close()

    steps = {s["step"].split(" ")[0]: s for s in tr.steps}
    # 1: strangers and groups are ignored; my text starts a run, silently
    assert steps["1"]["ignored_before_my_text"] == {
        "user_messages": 0,
        "brain_wakes": 0,
        "telegram": [],
    }
    assert steps["1"]["user_messages"] == [["telegram", "fix the readme in app"]]
    assert steps["1"]["brain_tools"][0]["tool"] == "create_task"
    assert not steps["1"]["brain_tools"][0]["is_error"]
    assert steps["1"]["telegram"] == [] and steps["1"]["run_status"] == "running"
    assert steps["1"]["worker_prompt"].startswith("# Task: Fix the README")
    # 2: one plain-text question message with buttons, its id stored
    [question_msg] = steps["2"]["telegram"]
    assert question_msg["method"] == "sendMessage" and "parse_mode" not in question_msg
    assert question_msg["chat_id"] == CHAT
    assert "Details: https://box.example.ts.net/q/q1" in question_msg["text"]
    assert question_msg["reply_markup"]["inline_keyboard"] == [
        [{"text": "Install", "callback_data": "a:q1:0"}],
        [{"text": "Usage", "callback_data": "a:q1:1"}],
    ]
    assert steps["2"]["question_message"] == {
        "direction": "core_to_user",
        "external_id": "100",
    }
    assert steps["2"]["brain_wakes"][1].startswith("[question] A decision question q1")
    # 3: the group press does nothing; my tap answers via telegram
    assert steps["3"]["group_press"] == {
        "question_status": "pending",
        "agent_received": False,
        "telegram": [],
    }
    assert steps["3"]["agent_received"] == {"answers": {QUESTION: "Usage"}}
    assert steps["3"]["question"]["answered_via"] == "telegram"
    assert [c["method"] for c in steps["3"]["telegram"]] == [
        "editMessageText",
        "answerCallbackQuery",
    ]
    assert steps["3"]["telegram"][0]["text"].endswith("✓ Usage")
    # 4: a second press changes nothing and says who answered
    assert steps["4"]["telegram"] == [
        {
            "method": "answerCallbackQuery",
            "callback_query_id": "cb-2",
            "text": "Already answered by user via telegram.",
        }
    ]
    assert steps["4"]["question_events"] == steps["3"]["question_events"]
    # 5: the idle run wakes the orchestrator; its reply is a relay, Unread on
    # the web (gate: Pair Task 3), so nothing reaches the phone
    assert [w.split("]")[0] for w in steps["5"]["brain_wakes"]] == [
        "[user_message",
        "[question",
        "[run_idle",
    ]
    assert steps["5"]["telegram"] == []
    assert steps["5"]["relay"].startswith("Fix the README: done")
    assert steps["5"]["session"] == "orch-session-1"
    # 6: the daemon stopped mid-wake with the question send in flight
    assert steps["6"]["worker_sent"] == [["Also add a CHANGELOG.md.", "queue"]]
    assert steps["6"]["question_message_external_id"] is None
    assert steps["6"]["replay_marker_at_latest_message"] is False
    assert len(steps["6"]["telegram_in_flight"]) == 1
    # 7: replayed exactly once with the retry note; resent exactly once
    assert steps["7"]["brain_opened"] == ["orch-session-1"]
    [replay] = steps["7"]["brain_wakes"]
    assert replay.startswith(RETRY_NOTE + "[user_message]")
    assert "also add a changelog" in replay
    refused = steps["7"]["brain_tools"][0]
    assert refused["tool"] == "send_to_run" and refused["is_error"]
    assert "only the user can answer it" in refused["result"]
    assert steps["7"]["worker_sent"] == []
    [lost] = steps["6"]["telegram_in_flight"]
    resend, replay_reply = steps["7"]["telegram"]
    assert resend["text"] == lost["text"] and FORMAT_QUESTION in resend["text"]
    assert resend["reply_markup"] == lost["reply_markup"]
    assert replay_reply["text"].startswith("The changelog request is with the run")
    # 8: answering after the restart resumes the run
    assert steps["8"]["question"]["answered_via"] == "telegram"
    assert steps["8"]["run_status"] == "running"
    assert len(steps["8"]["worker_resumed"]) == 1
    # 9: nothing replayed or resent on the next boot
    assert steps["9"]["brain_wakes"] == [] and steps["9"]["telegram"] == []

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
