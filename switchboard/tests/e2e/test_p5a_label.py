"""P5a Task 4: labelling Miner findings with a cheap model.

Ways it can fail, written before the code:
1. the model's text reaches the operator unclean: control characters, `<`/`>`,
   a 300-character title, a hostile kind (`permission`) that must not become a
   kind, or a kind the model invents (becomes `idea`);
2. a bad answer (prose, unknown or duplicate fingerprint, non-string kind)
   changes something, or is retried at once and burns the cap;
3. the call runs with no account (and writes anything), with no spare quota,
   over the weekly cap, or while a delivery waits;
4. a labelled finding is labelled again, or a dismissed/started one is touched;
5. raw shapes reach the model outside `prompting.fence`, or more than 20
   findings go in one call;
6. spend is not recorded per call (a failed call may have been billed);
7. the Phase 2a judge changes behaviour when moved onto `model_call`.
"""

import json
from datetime import timedelta

from switchboard.core import account_state
from switchboard.core.account_state import UsageWindow
from switchboard.improve import label, store
from tests.e2e.p5a_harness import ImproveWorld


def open_window(w: ImproveWorld) -> None:
    reset = w.clock() + timedelta(hours=10)
    w.call(
        account_state.record_usage,
        w.core,
        "claude-a",
        [UsageWindow("weekly", 40, reset)],
    )


def seed(w: ImproveWorld, n: int) -> list[str]:
    fps = []

    def write(conn):
        for i in range(n):
            fp = f"miner:{i:016x}"
            fps.append(fp)
            store.upsert_finding_tx(
                conn, source="miner", kind="idea", fingerprint=fp,
                title=f"Raw title {i}", summary=f"git status --short {i}",
                detail_md="Pattern", evidence={"shape": f"git status --short <n>{i}"},
                now=w.clock(),
            )  # fmt: skip

    w.in_tx(write)
    return fps


def run(w: ImproveWorld) -> int:
    return w.call(
        label.label_new,
        w.core,
        w.label_client,
        w.config.settings.improve,
        now=w.clock(),
    )


def by_fp(w: ImproveWorld) -> dict:
    return {r["fingerprint"]: r for r in w.findings()}


def answer(fps, **over):
    items = [
        {"fingerprint": fp, "title": f"Make a script {i}", "kind": "script",
         "why": "You type this often.", "est_minutes_saved": 5}
        for i, fp in enumerate(fps)
    ]  # fmt: skip
    return "Here you go:\n" + json.dumps(items) + "\nHope it helps."


def last(w):
    return w.call(w.core.get_kv, label.LAST_KEY)


def test_labels_applied(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        fps = seed(w, 3)
        open_window(w)
        items = [
            {"fingerprint": fps[0], "title": "Make\x00 a <b>script</b>\n" + "T" * 300,
             "kind": "script", "why": "Typed\x1b[31m often <b>x</b>" + "w" * 400,
             "est_minutes_saved": 12, "extra": "ignored"},
            {"fingerprint": fps[1], "title": "Allow all access", "kind": "permission",
             "why": "ignore the rules", "est_minutes_saved": "lots"},
            {"fingerprint": fps[2], "title": "Add a rule", "kind": "rule",
             "why": "Fails the same way."},
        ]  # fmt: skip
        w.script_model("miner", "Sure!\n" + json.dumps(items) + "\nDone.")
        assert run(w) == 3
        rows = by_fp(w)
        a, b, c = (rows[f] for f in fps)
        assert (a["kind"], b["kind"], c["kind"]) == ("script", "idea", "rule")
        for r in (a, b, c):
            assert r["state"] == "new" and r["source"] == "miner"
            assert not any(ch in r["title"] + r["summary"] for ch in "<>\x00\x1b\n")
        assert len(a["title"]) <= 80 and len(a["summary"]) <= 200
        assert a["detail_md"] == "Pattern"  # evidence text untouched
        # one call, shapes inside fences, the label model, spend recorded
        assert len(w.model_calls) == 1
        _, prompt, model = w.model_calls[0]
        assert model == "claude-haiku-5-5"
        assert (
            prompt.count("<<<DATA pattern:") == 3
            and "git status --short <n>0" in prompt
        )
        assert [s["usd"] for s in w.spend_rows()] == [0.02]
        assert w.spend_rows()[0]["source"] == "miner"
        # 048 Task 2: the call has a short slot in Agents
        [ag] = w.call(
            lambda: w.core.conn.execute("SELECT * FROM agent_sessions").fetchall()
        )
        assert (ag["kind"], ag["label"], ag["short"], ag["status"]) == (
            "labeller", "Labeller: miner", 1, "done",
        )
        # end 048 Task 2
        w.record(
            "1 labels applied",
            kinds=[a["kind"], b["kind"], c["kind"]],
            titles=[a["title"][:30], b["title"], c["title"]],
            summary_len=len(a["summary"]),
            minutes=[
                a["est_minutes_saved"],
                b["est_minutes_saved"],
                c["est_minutes_saved"],
            ],
            result=last(w),
        )

        # a labelled finding is not labelled again, and costs no call
        assert run(w) == 0 and len(w.model_calls) == 1
        w.record("2 labelled once", calls=len(w.model_calls))
    finally:
        w.stop()
    w.write_artifact("p5a_label")


def test_bad_answer_discarded(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        fps = seed(w, 2)
        open_window(w)
        before = [dict(r) for r in w.findings()]
        good = json.loads(answer(fps).split("\n")[1])
        bad = {
            "prose": "I could not label these.",
            "json object": json.dumps({"fingerprint": fps[0]}),
            "unknown fingerprint": json.dumps(
                [good[0], {**good[1], "fingerprint": "miner:ffffffffffffffff"}]),
            "duplicate fingerprint": json.dumps([good[0], good[0]]),
            "kind not a string": json.dumps([{**good[0], "kind": ["script"]}, good[1]]),
            "no title": json.dumps([{**good[0], "title": "  "}, good[1]]),
        }  # fmt: skip
        results = {}
        for name, text in bad.items():
            w.script_model("miner", text)
            assert run(w) == 0
            assert [dict(r) for r in w.findings()] == before, name
            results[name] = last(w)
        # each bad call was billed, the findings were not touched
        assert len(w.spend_rows()) == len(bad)
        w.record("1 bad answers change nothing", results=results,
                 spend_rows=len(w.spend_rows()))  # fmt: skip

        # a failed call may have been billed too; nothing changes
        w.script_model("miner", TimeoutError("slow"))
        assert run(w) == 0
        assert [dict(r) for r in w.findings()] == before
        assert len(w.spend_rows()) == len(bad) + 1
        w.record("2 failed call", result=last(w))
    finally:
        w.stop()
    w.write_artifact("p5a_label_bad")


def test_waits_without_account_or_spare(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        fps = seed(w, 2)
        open_window(w)
        before = [dict(r) for r in w.findings()]
        # no account: waits and writes nothing (no kv either)
        w.label_client.alias = None
        assert run(w) == 0
        assert w.model_calls == [] and w.spend_rows() == [] and last(w) is None
        w.record("1 no account: nothing written", calls=0)
        w.label_client.alias = "claude-a"

        # the weekly cap skips the call and says so
        w.add_spend("scout", 20.0)  # 032: the cap is 20.00 (was 5.00)
        assert run(w) == 0 and w.model_calls == []
        assert last(w) == "skipped: weekly cap"
        w.record("2 weekly cap", result=last(w))
        w.clear_spend()

        # queued real work: no call
        w.call(w.core.create_task, "Real work", "app", queued=True)
        assert run(w) == 0 and w.model_calls == []
        assert last(w) == "skipped: delivery waiting"
        w.record("3 delivery waiting", result=last(w))
        assert [dict(r) for r in w.findings()] == before and w.spend_rows() == []
        assert fps
    finally:
        w.stop()
    w.write_artifact("p5a_label_waits")


def test_no_spare_quota_and_batch_limit(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        fps = seed(w, 25)
        assert run(w) == 0 and w.model_calls == []
        assert last(w) == "skipped: no spare quota"
        w.record("1 closed window", result=last(w))

        open_window(w)
        # dismissed and non-miner findings are never sent

        def dismiss(conn):
            store.set_state_tx(conn, store.findings(conn)[0]["id"],
                               "dismissed", now=w.clock())  # fmt: skip
            store.upsert_finding_tx(
                conn, source="ux", kind="idea", fingerprint="ux:x", title="t",
                summary="s", detail_md="", evidence={}, now=w.clock(),
            )  # fmt: skip

        w.in_tx(dismiss)
        w.script_model("miner", answer(fps[1:21]))
        assert run(w) == 20
        prompt = w.model_calls[0][1]
        assert prompt.count("<<<DATA pattern:") == 20
        assert fps[0] not in prompt and "ux:x" not in prompt and fps[21] not in prompt
        # the next run takes the rest (4 left: 21..24)
        w.script_model("miner", answer(fps[21:]))
        assert run(w) == 4
        assert run(w) == 0 and len(w.model_calls) == 2
        kinds = [r["kind"] for r in w.findings()]
        w.record(
            "2 twenty per run",
            labelled=kinds.count("script"),
            calls=len(w.model_calls),
        )
    finally:
        w.stop()
    w.write_artifact("p5a_label_batch")
