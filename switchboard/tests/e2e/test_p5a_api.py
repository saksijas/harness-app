"""P5a Task 8: the Improve page's API.

Ways it can fail, written before the code:
1. the start route confirms a prompt/instructions idea by itself (the second
   yes must be an explicit `confirm_unmeasured: true`, never a default);
2. dismiss is not awaited, or leaves the draft delivery of a refused start;
3. a title or detail from a helper (untrusted) reaches the page uncleaned or
   uncapped;
4. the page's read hides how much of the week's cap is spent, or lists a
   dismissed idea;
5. a missing idea is a 500 rather than a 404.
"""

from switchboard.improve import store
from tests.e2e.p5a_harness import ImproveWorld

ARTIFACT = "p5a_api"
EVIL = "<img src=x onerror=alert(1)> **bold** [x](javascript:alert(1))"


def add(w, fp, kind, title=None, source="miner", **kw):
    with w.core.tx():
        return store.upsert_finding_tx(
            w.core.conn, source=source, kind=kind, fingerprint=fp,
            title=title or f"t {fp}", summary="s", detail_md=kw.pop("detail", EVIL),
            evidence={}, now=w.clock(), **kw,
        )[0]  # fmt: skip


def test_improve_api(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.edit_settings(improve={"repo": "app"})
    w.start()
    try:
        script = add(w, "a", "script", title="  Fix \n the   flaky " + "x" * 200,
                     est_usd_saved=1.5, est_minutes_saved=30)  # fmt: skip
        prompt = add(w, "b", "prompt", source="scout")
        gone = add(w, "c", "doc", source="paste")
        with w.core.tx():
            store.record_spend_tx(
                w.core.conn, source="scout", model="m", usd=1.25, now=w.clock()
            )

        page = w.api("GET", "/api/improve").json()
        by_id = {f["id"]: f for f in page["findings"]}
        assert len(by_id[script]["title"]) <= 80 and "\n" not in by_id[script]["title"]
        assert by_id[prompt]["needs_confirmation"] is True
        assert by_id[script]["needs_confirmation"] is False
        assert page["spend"] == {"week_usd": 1.25, "cap_usd": 20.0}  # 032: was 5.0
        # asks Task 4: the asks check is a helper too
        assert {h["name"] for h in page["helpers"]} == {"miner", "scout", "ux", "asks"}
        w.record("1 read", sources=sorted({f["source"] for f in page["findings"]}),
                 spend=page["spend"], titles=[f["title"] for f in page["findings"]],
                 helpers=[h["name"] for h in page["helpers"]])  # fmt: skip

        # the second confirmation is explicit and never defaulted
        r = w.api("POST", f"/api/improve/findings/{prompt}/start", json={})
        assert r.status_code == 409 and r.json()["detail"]["needs_confirmation"]
        assert w.api("GET", "/api/improve").json()["findings"][1]["state"] == "new"
        r = w.api("POST", f"/api/improve/findings/{prompt}/start",
                  json={"confirm_unmeasured": False})  # fmt: skip
        assert r.status_code == 409
        r = w.api("POST", f"/api/improve/findings/{prompt}/start",
                  json={"confirm_unmeasured": True})  # fmt: skip
        assert r.status_code == 200 and r.json()["task_id"]
        # a plain idea needs no confirmation
        r = w.api("POST", f"/api/improve/findings/{script}/start", json={})
        assert r.status_code == 200
        again = w.api("POST", f"/api/improve/findings/{script}/start", json={})
        assert again.status_code == 409
        w.record("2 start", prompt_without_yes=409, prompt_with_yes=200,
                 script=200, twice=again.status_code)  # fmt: skip

        r = w.api("POST", f"/api/improve/findings/{gone}/dismiss")
        assert r.status_code == 200
        assert gone not in {
            f["id"] for f in w.api("GET", "/api/improve").json()["findings"]
        }
        assert w.api("POST", f"/api/improve/findings/{gone}/dismiss").status_code == 200
        assert (
            w.api("POST", f"/api/improve/findings/{gone}/start", json={}).status_code
            == 409
        )
        assert (
            w.api("POST", "/api/improve/findings/nope/start", json={}).status_code
            == 404
        )
        assert w.api("POST", "/api/improve/findings/nope/dismiss").status_code == 404
        w.record("3 dismiss", states=sorted(f["state"] for f in w.findings()))
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
