"""047 Task 5: distil and revise, end to end (spec §5, §7; plan D11). One
artifact, `jam_distil`.

Failure modes, written before the code (AGENTS.md):
1. the distil turn does not reach the agent with the kind's template and the
   reply format, or reaches the orchestrator;
2. a valid reply in a ```json fence is not stored as version 1; a revise
   overwrites v1 instead of adding v2, or the revise prompt lacks v1;
3. two clicks make two drafts; an operator message while a draft is being
   written makes the next turn's answer ambiguous; a distil while the agent
   is answering is accepted;
4. a bad reply is dropped instead of retried once; two bad replies lose the
   agent's text (it must be kept as an unformatted note);
5. the download is not the stored bytes, or serves another jam's output;
6. a stopped run leaves the jam stuck "writing a draft" forever.
"""

import json

from tests.e2e.jam_harness import JamWorld

ARTIFACT = "jam_distil"


def output(kind="spec", title="Queue priorities", md="# Queue priorities\n\nv1"):
    body = json.dumps(
        {
            "schema": "switchboard.jam_output/1",
            "kind": kind,
            "title": title,
            "slug": "queue-priorities",
            "markdown": md,
        }
    )
    return f"Here it is.\n\n```json\n{body}\n```"


def last_sent(w: JamWorld, run_id: str) -> str:
    return [t for rid, t, _ in w.fake("claude").sent if rid == run_id][-1]


def test_jam_distil(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    w.start()
    wakes = len(w.brain_prompts)
    j = w.jam("Priorities")
    w.say(j, "Should the queue have priorities?")
    run = w.run(j)
    # 3. a distil while the agent is answering is refused
    busy = w.api("POST", f"/api/jams/{j}/distil", json={"kind": "spec"})
    assert busy.status_code == 409 and "answering" in busy.text
    w.reply(j, "Yes: two levels would do.")

    # 1. the distil turn: the template and the reply format
    r = w.api("POST", f"/api/jams/{j}/distil", json={"kind": "spec"})
    assert r.status_code == 202, r.text
    turn = last_sent(w, run.id)
    assert "## 1. Intent" in turn and "switchboard.jam_output/1" in turn
    assert w.detail(j)["distilling"] is True
    # 3. a second click and an operator message are refused meanwhile
    again = w.api("POST", f"/api/jams/{j}/distil", json={"kind": "note"})
    assert again.status_code == 409 and "draft is being written" in again.text
    chat = w.say(j, "also think about starvation")
    assert chat.status_code == 409
    # 2. the reply is v1
    w.reply(j, output())
    d = w.detail(j)
    assert d["distilling"] is False
    [spec] = d["outputs"]
    assert (spec["kind"], spec["version"], spec["status"]) == ("spec", 1, "draft")
    assert spec["markdown"] == "# Queue priorities\n\nv1"
    w.record("distilled", output=spec["output_id"], version=1, slug=spec["slug"])

    # 2. revise: the prompt carries v1 fenced, the answer is v2
    r = w.api(
        "POST",
        f"/api/jams/{j}/messages",
        json={"text": "tighten section 1", "revising": spec["output_id"]},
    )
    assert r.status_code == 202, r.text
    turn = last_sent(w, run.id)
    assert "<<<DATA jam_draft" in turn and "# Queue priorities\n\nv1" in turn
    assert "tighten section 1" in turn
    w.reply(j, output(md="# Queue priorities\n\nv2, tighter"))
    oid = spec["output_id"]
    versions = w.api("GET", f"/api/jams/{j}/outputs/{oid}/versions").json()
    assert [(v["version"], v["markdown"]) for v in versions] == [
        (1, "# Queue priorities\n\nv1"),
        (2, "# Queue priorities\n\nv2, tighter"),
    ]
    assert w.detail(j)["outputs"][0]["version"] == 2
    w.record("revised", versions=[v["version"] for v in versions])

    # 4. a bad reply, then a good one: one retry, then v1 of a new note
    w.api("POST", f"/api/jams/{j}/distil", json={"kind": "note"})
    w.reply(j, "Sure, I think the note should say priorities are good.")
    retry = last_sent(w, run.id)
    assert retry.startswith("Switchboard could not read that")
    assert w.detail(j)["distilling"] is True
    w.reply(j, output(kind="note", title="Why priorities", md="# Why\n\nnote"))
    kinds = [
        (o["kind"], o["version"], o["unformatted"]) for o in w.detail(j)["outputs"]
    ]
    assert kinds == [("spec", 2, False), ("note", 1, False)]
    # 4. two bad replies: the raw text is kept, marked unformatted
    w.api("POST", f"/api/jams/{j}/distil", json={"kind": "roadmap"})
    w.reply(j, "not json")
    w.reply(j, "still not json, sorry")
    raw = w.detail(j)["outputs"][-1]
    assert (raw["kind"], raw["unformatted"], raw["markdown"]) == (
        "note", True, "still not json, sorry",
    )  # fmt: skip
    assert w.detail(j)["distilling"] is False
    w.record(
        "retries",
        outputs=[[o["kind"], o["unformatted"]] for o in w.detail(j)["outputs"]],
    )

    # 5. the download is the stored bytes; another jam's id is a 404
    dl = w.api("GET", f"/api/jams/{j}/outputs/{oid}/versions/1/download")
    assert dl.status_code == 200 and dl.content == b"# Queue priorities\n\nv1"
    assert "queue-priorities-v1.md" in dl.headers["content-disposition"]
    other = w.jam("Other")
    assert w.api("GET", f"/api/jams/{other}/outputs/{oid}/versions").status_code == 404

    # 6. a run stopped mid-draft does not leave the jam stuck
    w.api("POST", f"/api/jams/{j}/distil", json={"kind": "spec"})
    assert w.api("POST", f"/api/runs/{run.id}/stop").status_code == 200
    assert w.detail(j)["distilling"] is False
    assert w.say(j, "back to chatting").status_code == 202
    w.record("stale distil closed", distilling=False)

    assert len(w.brain_prompts) == wakes
    w.write_artifact(ARTIFACT)
