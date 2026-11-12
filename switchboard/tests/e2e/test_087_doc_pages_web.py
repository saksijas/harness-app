"""087 T9: what the dashboard reads from `GET /api/doc-pages` (spec §5 R26,
§8 R37; the controller's T9 additions).

The real daemon (ComposeWorld, `doc_pages.enabled`, the repo opted in) and
the real list route. The rows stand in for what T7's job writes (T8's
`write_doc`). The docs page and the task page show the job's states from
these fields alone.

The ways this fails, written before the code:
1. the docs page cannot tell that the job is paused (kv `doc_pages.paused`,
   the Diagrammer persona archived) and shows queued pages as if they move;
2. a waiting page (no account, the day's cap) reads as stuck, or its reason
   is dropped;
3. "Make pages" is offered where `make` refuses it (a page ready or running,
   an older version, nothing to put back, the version's cap spent: its usd
   never goes down), or not offered for a cap skip once the cap is raised,
   or for a failed page;
4. a soft-flagged brief has no banner, or the banner carries matched text;
   a withheld brief shows more than the kind and the place;
5. the task page or a jam shows a "Make pages" button for a repo that is not
   opted in (no way to know without asking `make`);
6. the version reads as Core's stamp instead of the notice's "plan v2".
"""

from pathlib import Path
from typing import Any

from switchboard.core import plan_keep
from switchboard.docpages import handoff, job, store
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.test_087_doc_pages_route import BANNER, world, write_doc

ARTIFACT = "doc_pages_web_087"
SOFT = [{"kind": "internal_host", "location": "Q1 context", "hard": False}]
HARD = [{"kind": "secret", "location": "Q2 example", "hard": True}]


def test_doc_pages_list_feeds_the_dashboard(tmp_path: Path, monkeypatch: Any) -> None:
    w = world(tmp_path, monkeypatch)
    try:
        _scenario(w)
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def listed(w: ComposeWorld, query: str) -> dict[str, Any]:
    r = w.api("GET", f"/api/doc-pages?{query}")
    assert r.status_code == 200, r.text
    return r.json()


def shape(body: dict[str, Any]) -> dict[str, Any]:
    """The body without ids and dates (the artifact's view)."""
    return {
        "paused": body["paused"],
        "repo_enabled": body["repo_enabled"],
        "docs": [
            {
                "label": d["label"],
                "latest": d["latest"],
                "makeable": d["makeable"],
                "pages": {
                    p["page"]: {
                        "state": p["state"],
                        "reason": p["reason"],
                        "findings": p["findings"],
                        "banner": p["banner"],
                        "export": p["export"],
                        "export_refused": p["export_refused"],
                    }
                    for p in d["pages"]
                },
            }
            for d in body["docs"]
        ],
    }


def _scenario(w: ComposeWorld) -> None:
    w.edit_settings(doc_pages={"enabled": True})
    w.restart()
    task = w.call(
        lambda: w.core.create_task("Report exports", "app", workflow="composed")
    )
    plan = w.call(
        plan_keep.keep_plan_bytes,
        w.config.settings.db_path.parent,
        task.id,
        b"# Plan\n",
        w.core.clock(),
    )
    v1 = plan.name.removeprefix("plan-").removesuffix(".md")

    # 1. no rows yet: the doc id lists nothing, the repo is opted in
    empty = listed(w, f"doc_id=plan:{task.id}:{v1}")
    assert empty == {"docs": [], "paused": None, "repo_enabled": True}
    w.record("no pages yet", body=empty)

    # 2. one version with every state the page shows: a ready briefing, a
    # failed spec, a review waiting for the day's cap, a soft-flagged brief
    write_doc(
        w, task.id, v1,
        {"briefing": "ready", "spec": "failed", "review": "queued",
         "questions": "ready"},
        findings={"questions": SOFT},
        reasons={"review": "waiting: today's cap"},
    )  # fmt: skip
    one = listed(w, f"task_id={task.id}")
    doc = one["docs"][0]
    pages = {p["page"]: p for p in doc["pages"]}
    assert doc["label"] == "plan"  # no plan_saved event: the notice's fallback
    assert doc["makeable"] is False  # a page is ready: make answers 409
    assert pages["questions"]["banner"] == BANNER
    assert pages["questions"]["export"] is False
    assert pages["questions"]["export_refused"] == handoff.REFUSE_FINDINGS.format(
        kinds="internal host"
    )
    assert pages["briefing"]["banner"] is None and pages["briefing"]["export"]
    assert pages["review"]["reason"] == "waiting: today's cap"
    w.record("states", body=shape(one))

    # 3. a version with nothing ready: a cap skip and a failure; the cap
    # skip means the version spent its cap (its usd reached
    # per_version_usd), so make answers 429 and the list does not offer it
    v2 = v1 + "-2"
    write_doc(
        w, task.id, v2,
        {"briefing": "failed", "spec": "skipped", "review": "skipped",
         "questions": "withheld"},
        findings={"questions": HARD},
        reasons={"spec": handoff.SKIP_CAP, "review": handoff.SKIP_CAP},
        usd={"briefing": 0.9, "questions": 0.6},
    )  # fmt: skip
    two = listed(w, f"doc_id=plan:{task.id}:{v2}")
    latest, older = two["docs"]
    assert latest["usd"] == 1.5  # the default per_version_usd
    assert latest["version"] == v2 and latest["latest"]
    assert latest["cap_spent"] and not latest["makeable"]
    assert older["version"] == v1 and not older["latest"] and not older["makeable"]
    assert not older["cap_spent"]
    brief = {p["page"]: p for p in latest["pages"]}["questions"]
    assert brief["findings"] == [{"kind": "secret", "location": "Q2 example"}]
    assert brief["banner"] is None and brief["url"] is None
    body = {"source_kind": "plan", "source_id": task.id, "version": v2}
    refused = w.api("POST", "/api/doc-pages/make", json=body)
    assert refused.status_code == 429, refused.text  # not makeable: make refuses
    w.record(
        "cap spent", body=shape(two), cap_spent=latest["cap_spent"],
        make=refused.status_code,
    )  # fmt: skip

    # the operator raises the cap: the cap skips and the failure go back
    w.edit_settings(doc_pages={"enabled": True, "per_version_usd": 3.0})
    w.restart()
    raised = listed(w, f"doc_id=plan:{task.id}:{v2}")
    assert raised["docs"][0]["makeable"] and not raised["docs"][0]["cap_spent"]
    made = w.api("POST", "/api/doc-pages/make", json=body)
    assert made.status_code == 202, made.text  # makeable is what make takes
    w.record("makeable", body=shape(raised), make=made.status_code)

    # 4. the job paused: the list says why
    w.call(w.core.set_kv, job.PAUSED_KEY, job.PAUSED_ARCHIVED)
    paused = listed(w, f"task_id={task.id}")
    assert paused["paused"] == job.PAUSED_ARCHIVED
    w.call(w.core.set_kv, job.PAUSED_KEY, None)
    w.record("paused", paused=paused["paused"])

    # 5. the repo opted out: the rows stay readable, make would refuse
    w.edit_repo(doc_pages={"enabled": False})
    w.restart()
    off = listed(w, f"task_id={task.id}")
    assert off["repo_enabled"] is False and len(off["docs"]) == 2
    unknown = listed(w, "jam_id=jam_nope")
    assert unknown == {"docs": [], "paused": None, "repo_enabled": None}
    w.record("repo off", repo_enabled=off["repo_enabled"], unknown_jam=unknown)
    assert w.call(store.for_task, w.core.conn, task.id)
