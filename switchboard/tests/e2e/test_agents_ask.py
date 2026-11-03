"""048 Task 4, E2E world 2 (spec 2026-11-03-048-050 §8.2): Ask on a running
run answers in its own session and never touches the run.

The real daemon (the jam world: a jam's first message starts a real run on
the fake runtime), the Ask model boundary faked on `app.state.ask_client`.

Failure modes, written before the code (AGENTS.md):
1. the answer is written into the run's own transcript, or a message is
   sent to the run's session;
2. a second ask while one is open starts a second call (must be 409);
3. past the daily cap an ask still starts (must be 429 with Retry-After);
4. the ask's transcript does not carry the question and the answer.
"""

import asyncio

from switchboard.core import transcript
from switchboard.core.model_call import ModelResult
from tests.e2e.jam_harness import JamWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "agents_ask"


class GatedAsk:
    """The Ask model: holds each answer until `release()`."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.open = asyncio.Event()

    def account(self) -> str:
        return "claude-a"

    async def ask(self, prompt, *, system, model, max_tokens=None):
        self.prompts.append(prompt)
        await self.open.wait()
        return ModelResult("It is reading the queue code.", 0.0)


def test_ask_a_running_run(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    w.start()
    try:
        model = GatedAsk()
        w.app.state.ask_client = model
        w.config.settings.agents.ask_per_day = 2
        j = w.jam()
        assert w.say(j, "How does the queue work?").status_code == 202
        run = w.run(j)
        w.call(transcript.append, w.core, run.id, "assistant",
               transcript.text_body("Reading core/queue.py"))  # fmt: skip
        rows_before = w.call(transcript.entries, w.core, run.id)
        sent_before = list(w.fake("claude").sent)

        r = w.api("POST", f"/api/agents/{run.id}/ask",
                  json={"question": "What are you doing?"})  # fmt: skip
        assert r.status_code == 202, r.text
        ask_id = r.json()["ask_id"]
        w.wait(lambda: model.prompts, "the ask's model call")
        assert "Reading core/queue.py" in model.prompts[0]

        # a second ask while the first is open
        again = w.api("POST", f"/api/agents/{run.id}/ask", json={"question": "And?"})
        assert again.status_code == 409, again.text
        assert again.json()["detail"] == "an answer is being written"

        w.call(lambda: model.open.set())
        w.wait(
            lambda: w.api("GET", f"/api/agents/{ask_id}").json()["state"] == "ended",
            "the answer",
        )
        page = w.api("GET", f"/api/agents/{ask_id}/transcript").json()
        kinds = [(e["kind"], e["source"]) for e in page["entries"]]
        assert kinds[0] == ("user", "operator") and kinds[-1] == ("assistant", None)
        assert page["entries"][-1]["body"] == "It is reading the queue code."
        # the run is untouched: no transcript row, no message to its session
        assert w.call(transcript.entries, w.core, run.id) == rows_before
        assert list(w.fake("claude").sent) == sent_before
        w.record("1 asked a running run: answered in its own session",
                 ask_transcript=[k[0] for k in kinds],
                 run_rows_added=0, second_open_ask=again.status_code)  # fmt: skip

        # the daily cap (2): one more ask fits, the next is refused
        assert w.api("POST", f"/api/agents/{run.id}/ask",
                     json={"question": "Next?"}).status_code == 202  # fmt: skip
        w.wait(
            lambda: all(
                a["state"] != "running"
                for a in w.api("GET", f"/api/agents/{run.id}/asks").json()
            ),
            "the second answer",
        )
        capped = w.api("POST", f"/api/agents/{run.id}/ask", json={"question": "More?"})
        assert capped.status_code == 429, capped.text
        assert int(capped.headers["retry-after"]) > 0
        assert "2 asks used today" in capped.json()["detail"]
        w.record("2 the daily cap refuses the third ask",
                 status=capped.status_code)  # fmt: skip
        write_world_artifact(w, ARTIFACT, "ask_running_run")
    finally:
        w.stop()
