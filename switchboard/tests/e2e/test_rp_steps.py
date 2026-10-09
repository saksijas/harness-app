"""repolish Task 8 (and Task 9's plan rows): every event of a scripted build,
paged and live, with the step the API serves.

Ways it can fail, written before the test:
1. an ill-typed field (resets_at "soon", todos not a list, an unknown tool)
   raises: the activity page 500s or the live stream dies;
2. agent text keeps its markup, second line or bidi mark;
3. an absolute path reaches step text;
4. the live frame's step differs from the paged one for the same event id;
5. auto-allowed permissions, `running` statuses or `allowed` rate limits show;
6. a malformed TodoWrite writes a plan event (Task 9);
7. (final fix A-m1) a token in narration or a plan item reaches step or plan
   text unredacted;
8. (final fix A-m4) the crew note (overview `latest`) goes blank after a
   TodoWrite: it must be the latest non-hidden step.
"""

import json
import os

from tests.e2e.m4_harness import ARTIFACTS
from tests.e2e.rp_harness import BIDI, CANARY, TOKEN, RPWorld  # final fix: TOKEN


def test_rp_steps(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.mark()
        run = w.scripted_build()
        events = w.activity(run["id"])
        # repolish Task 9
        detail = w.api("GET", f"/api/runs/{run['id']}").json()
        plans = [e for e in events if e["kind"] == "run.plan"]
        assert len(plans) == 2, "two well-formed TodoWrites, one malformed"
        # end repolish Task 9
        live = {e["id"]: e for e in w.live_events(after=events[0]["id"] - 1)}
        # repolish final fix (A-m4)
        crew = [r for r in w.api("GET", "/api/overview").json()["runs"]]
        latest = next(r["latest"] for r in crew if r["id"] == run["id"])
        # end repolish final fix
    finally:
        w.stop()
    rows = []
    for e in events:
        step = e["step"]
        assert step is not None, e["kind"]
        assert live[e["id"]]["step"] == step, f"live and paged differ for {e['kind']}"
        text = step["text"]
        assert "\n" not in text and "<" not in text and BIDI[0] not in text, text
        assert "/tmp/" not in text and "/Users/" not in text, text
        assert len(text) <= 120
        rows.append(
            [
                e["kind"],
                e["data"].get("tool"),
                step["kind"],
                step["icon"],
                step["group"],
                text,
                step["resets_at"],
            ]
        )
    hidden = {r[0] for r in rows if r[2] == "hidden"}
    assert {"permission.auto_allowed", "run.runtime.rate_limit"} <= hidden
    for e, r in zip(events, rows, strict=True):
        if e["kind"] == "run.status" and e["data"].get("status") == "running":
            assert r[2] == "hidden", r
    assert CANARY not in json.dumps(rows)
    # repolish Task 9
    assert detail["plan"] == [
        {"text": "Audit docs vs code", "state": "done"},
        {"text": "Write failing test", "state": "done"},
        {"text": "Fix docs", "state": "active"},
    ]
    assert CANARY not in json.dumps(plans)
    # repolish final fix (A-m1): step and plan text are redacted
    assert TOKEN not in json.dumps(rows)
    assert TOKEN not in json.dumps([e["step"] for e in events])
    assert TOKEN not in json.dumps([p["data"] for p in plans])
    # end repolish final fix
    # end repolish Task 9
    # repolish final fix (A-m4): the script ends in two TodoWrites (hidden)
    assert latest is not None and latest["step"]["kind"] != "hidden", latest
    assert latest["data"].get("tool") == "SomeNewTool", latest
    # end repolish final fix
    body = {"steps": rows, "plan": detail["plan"]}
    rendered = json.dumps(body, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_steps.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
