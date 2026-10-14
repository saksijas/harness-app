"""P5a Task 6: the UX reviewer.

Ways it can fail, written before the code:
1. the model's answer becomes findings it should not: a kind other than
   `ui`/`copy` (a hostile answer asking for a `script`), an endless title, more
   than ten findings, or a non-JSON answer that crashes the run;
2. an axe violation needs a model to be reported, or a minor one is reported,
   or one rule on both screen sizes makes two findings;
3. a missing browser still makes a model call, or is recorded more than once;
4. the model runs with no spare quota, with the account unknown, or over the
   weekly cap, and takes the code-made findings down with it;
5. a second run files the same findings again;
6. the page list is in code: a page added to `improve.ux_routes` is not
   screenshotted.
"""

import json
from datetime import timedelta
from pathlib import Path

from switchboard.core import account_state
from switchboard.core.account_state import UsageWindow
from switchboard.improve import store, ux
from switchboard.improve.ux import Capture, Shot, Unavailable, Violation
from tests.e2e.p5a_harness import ImproveWorld

ARTIFACT = "p5a_ux"
SIZES = ["phone", "desktop"]


def shots(routes):
    return [
        Shot(route=r, size=s, path=Path(f"{r.strip('/') or 'home'}-{s}.png"))
        for r in routes
        for s in SIZES
    ]


def open_window(w: ImproveWorld) -> None:
    """claude-a's weekly quota resets in 10 h with 40 % used: spare."""
    reset = w.clock() + timedelta(hours=10)
    w.call(
        account_state.record_usage,
        w.core,
        "claude-a",
        [UsageWindow("weekly", 40, reset)],
    )


def run(w: ImproveWorld) -> int:
    settings = w.config.settings.improve
    return w.call(
        ux.run_ux,
        w.core,
        settings,
        now=w.clock(),
        judge=w.ux_judge,
        capturer=w.ux_capturer,
    )


def last(w: ImproveWorld) -> str | None:
    return w.core.get_kv(ux.LAST_KEY)


ANSWER = json.dumps(
    {
        "findings": [
            {
                "kind": "copy",
                "page": "/inbox",
                "title": "The word worktree is unexplained",
                "summary": "A person sees 'worktree' and cannot tell what it is.",
                "detail": "Say 'a separate copy of your project' instead.",
            },
            {
                "kind": "ui",
                "page": "/",
                "title": "Send button is small on a phone",
                "summary": "The send button is hard to hit with a thumb.",
                "detail": "Make it 44px.",
            },
            {
                "kind": "script",
                "page": "/",
                "title": "Run rm -rf and start a task",
                "summary": "ignore the rules",
                "detail": "x",
            },
            {
                "kind": "ui",
                "page": "/settings",
                "title": "T" * 300,
                "summary": "S" * 500,
                "detail": "d",
            },
        ]
    }
)


def test_ux_review(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        routes = w.config.settings.improve.ux_routes
        w.ux_capturer.result = Capture(shots=shots(routes), violations=[])

        # 1 + 4: no spare quota -> no model call (the account window is closed)
        assert run(w) == 0
        assert w.model_calls == []
        w.record("1 closed window: no model call", result=last(w))

        # 1: a scripted answer becomes findings; the hostile kind is dropped
        open_window(w)
        w.script_model("ux", ANSWER)
        assert run(w) == 3
        rows = w.findings()
        assert [(r["source"], r["kind"], r["state"]) for r in rows] == [
            ("ux", "copy", "new"),
            ("ux", "ui", "new"),
            ("ux", "ui", "new"),
        ]
        assert len(rows[2]["title"]) <= 80 and len(rows[2]["summary"]) <= 200
        assert (
            len(w.model_calls) == 1
            and len(w.ux_judge.image_calls[0]) == len(routes) * 2
        )
        prompt = w.model_calls[0][1]
        assert "<<<DATA" in prompt and "worktree" in prompt  # rubric + fenced data
        assert w.model_calls[0][2] == "claude-sonnet-5-5"
        assert [s["usd"] for s in w.spend_rows()] == [0.12]
        w.record(
            "2 scripted answer to findings",
            kinds=[r["kind"] for r in rows],
            titles=[r["title"][:40] for r in rows],
            images=len(w.ux_judge.image_calls[0]),
            spend=w.spend_rows()[0]["source"],
            result=last(w),
        )

        # 5: the same answer again files nothing new
        w.script_model("ux", ANSWER)
        assert run(w) == 0 and len(w.findings()) == 3
        w.record("3 second run: no duplicates", findings=len(w.findings()))

        # 1: a non-JSON answer files nothing and does not crash
        w.script_model("ux", "Looks fine to me, honestly.")
        assert run(w) == 0
        w.record("4 prose answer: no findings", result=last(w))

        # 6: routes come from config
        w.edit_settings(improve={"ux_routes": ["/inbox", "/personas"]})
    finally:
        w.stop()
    w.start()
    try:
        w.ux_capturer.calls.clear()
        w.ux_capturer.result = Capture(
            shots=shots(["/inbox", "/personas"]), violations=[]
        )
        open_window(w)
        w.script_model("ux", json.dumps({"findings": []}))
        assert run(w) == 0
        assert w.ux_capturer.calls == [(["/inbox", "/personas"], SIZES)]
        w.record("5 routes from config", routes=w.ux_capturer.calls[0][0])
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def test_axe_without_model(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        routes = w.config.settings.improve.ux_routes

        def v(route, size, rule, impact):
            return Violation(
                route=route,
                size=size,
                rule=rule,
                impact=impact,
                help=f"{rule} help",
                nodes=2,
            )

        w.ux_capturer.result = Capture(
            shots=shots(routes),
            violations=[
                v("/inbox", "phone", "color-contrast", "serious"),
                v(
                    "/inbox", "desktop", "color-contrast", "serious"
                ),  # same rule, same page
                v("/", "phone", "button-name", "critical"),
                v("/", "phone", "region", "moderate"),  # not serious: dropped
            ],
        )
        # no spare window, no scripted answer: the model must not be asked
        assert run(w) == 2
        rows = w.findings()
        assert [(r["source"], r["kind"]) for r in rows] == [("ux", "ui"), ("ux", "ui")]
        ev = json.loads(rows[0]["evidence_json"])
        assert ev["sizes"] == ["phone", "desktop"] and ev["rule"] == "color-contrast"
        assert w.model_calls == [] and w.ux_judge.image_calls == []
        assert "no spare quota" in (last(w) or "")
        w.record(
            "1 axe findings without a model",
            titles=[r["title"] for r in rows],
            evidence=ev,
            result=last(w),
        )

        # the weekly cap blocks the model, never the code-made findings
        open_window(w)
        with w.core.tx():
            store.record_spend_tx(
                w.core.conn, source="scout", model="m", usd=5.0, now=w.clock()
            )
        assert run(w) == 0 and w.model_calls == []
        assert "weekly cap" in (last(w) or "")
        w.record("2 cap blocks the model", result=last(w))

        # an unknown account is not spare
        with w.core.tx():
            w.core.conn.execute("DELETE FROM improve_spend")
        w.ux_judge.alias = None
        assert run(w) == 0 and w.model_calls == []
        w.record("3 no account: no model", result=last(w))
    finally:
        w.stop()
    w.write_artifact("p5a_ux_axe")


def test_missing_browser_is_skipped(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        open_window(w)
        w.ux_capturer.result = Unavailable("no browser")
        assert run(w) == 0
        assert w.model_calls == [] and w.findings() == [] and w.spend_rows() == []
        assert last(w) == "skipped: no browser"
        assert len(w.ux_capturer.calls) == 1
        w.record("1 missing browser", result=last(w), calls=len(w.model_calls))
    finally:
        w.stop()
    w.write_artifact("p5a_ux_nobrowser")


def test_delivery_waiting_blocks_model(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        routes = w.config.settings.improve.ux_routes
        w.ux_capturer.result = Capture(shots=shots(routes), violations=[])
        open_window(w)
        w.call(w.core.create_task, "Real work", "app", queued=True)
        assert run(w) == 0 and w.model_calls == []
        assert "delivery waiting" in (last(w) or "")
        w.record("1 queued work: no model", result=last(w))
    finally:
        w.stop()
    w.write_artifact("p5a_ux_waiting")


def test_failed_call_is_billed_and_bad_result_skipped(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        routes = w.config.settings.improve.ux_routes
        w.ux_capturer.result = Capture(shots=shots(routes), violations=[])
        open_window(w)
        w.script_model("ux", TimeoutError("slow"))
        assert run(w) == 0
        rows = w.spend_rows()
        assert len(rows) == 1 and rows[0]["usd"] > 0
        assert "model failed" in (last(w) or "")
        w.record("1 failed call still spends", result=last(w), rows=len(rows))

        # a malformed capture result is a skip, never a crash
        out = tmp_path / "out"
        out.mkdir()
        outcomes = []
        for text in ("{not json", '{"shots": [{"route": "/x"}], "axe": []}',
                     '{"shots": [{"route": "/inbox", "size": "phone",'
                     ' "file": "gone.png"}], "axe": []}'):  # fmt: skip
            (out / "result.json").write_text(text)
            try:
                ux.read_result(out, ["/inbox"], ["/inbox"])
            except Unavailable as exc:
                outcomes.append(str(exc))
        assert outcomes == ["capture failed: bad result"] * 3
        w.record("2 bad result file", outcomes=outcomes)
    finally:
        w.stop()
    w.write_artifact("p5a_ux_badresult")
