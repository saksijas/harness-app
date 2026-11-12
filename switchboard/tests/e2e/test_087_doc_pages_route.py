"""087 T8: the doc pages API, the page route and the export CLI (spec §4 R23,
R24; §8 R36, R37).

The real daemon (ComposeWorld: `doc_pages.enabled` and the repo opted in),
the real `/api/doc-pages*` routes, and `switchboard doc-pages` run
in-process against the same state dir. The rows and files stand in for what
T7's job writes: the four fixture pages rendered by Core's own templates
(`render.render`, `render.render_md`), written through `store.write_page_for`
and recorded with `handoff.set_brief_tx`.

The ways this fails, written before the code:
1. a page is served while `doc_pages.enabled` is false (R24), or the flag
   turned back on hides rows written before;
2. a page is read cross-site (`Sec-Fetch-Site: cross-site`), or a Telegram
   link (`none`) is refused;
3. the served page can run something or load something: the CSP is not the
   mockups' sandbox plus `base-uri 'none'; form-action 'none'`, no
   `nosniff`, no CORP, a referrer leaks;
4. a request path reaches the disk: `name` builds a path, `../` or another
   doc's id resolves, an unknown name or a non-`dp_` id is served;
5. a relative link between pages (`spec.html`, `review.html#x`) does not
   resolve, or resolves to another doc's page;
6. bytes changed on disk (an edit, a symlink) are served (410 instead);
7. `questions.md` is served for a doc with no brief, or without its own
   sha256 checked;
8. `make` queues a version that has pages ready or running (409), runs past
   the day's cap (429), clears a withheld brief, or accepts a version that
   does not exist (404) or a repo that is not opted in (409);
9. export writes something else than what the route serves; writes a
   withheld page, a brief with findings (stored, or found again by today's
   config), or bytes whose sha256 is not the row's; or prints the matched
   text of a finding;
10. the vendored Mermaid build (`dist/vendor/`) is served by the dashboard.
"""

import contextlib
import hashlib
import io
import re
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.cli import main as cli_main
from switchboard.config import Settings
from switchboard.core import plan_keep
from switchboard.docpages import handoff, job, render, store
from switchboard.web.dashboard import dashboard_router
from switchboard.web.doc_pages_api import CSP
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.test_m1_flow import H
from tests.test_087_render import doc_facts, fixture_page, render_fixture

ARTIFACT = "doc_pages_route_087"
FAILED = "the validator refused it twice"
BANNER = "Not for sharing yet: 1 finding (internal host in Q1 context)"
WANT_CSP = (
    "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:;"
    " font-src data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli_main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()


def get(w: ComposeWorld, path: str, **headers: str) -> Any:
    assert w.client is not None
    return w.client.get(path, headers={**H, **headers}, follow_redirects=False)


# --- the rows T7's job would write ---------------------------------------------


def write_doc(
    w: ComposeWorld,
    source_id: str,
    version: str,
    states: dict[str, str],
    *,
    source_kind: str = "plan",
    findings: dict[str, list[dict[str, Any]]] | None = None,
    reasons: dict[str, str] | None = None,
    usd: dict[str, float] | None = None,
) -> dict[str, str]:
    """One doc version's rows: each page in `states`; a `ready` page gets
    its rendered file (a brief also its Markdown and kv record); `usd` is
    what a page has cost."""
    findings = findings or {}
    ready = tuple(p for p in store.PAGES if states.get(p) == "ready")

    def do() -> dict[str, str]:
        core = w.core
        now = core.clock()
        ids: dict[str, str] = {}
        with core.tx() as conn:
            for page in store.PAGES:
                if page not in states:
                    continue
                pid, _ = store.enqueue_tx(
                    conn, source_kind=source_kind, source_id=source_id,
                    version=version, doc_kind="spec", repo="app",
                    base_sha="a" * 40, doc_sha256="b" * 64,
                    title="Report exports", page=page, now=now,
                )  # fmt: skip
                ids[page] = pid
        root = w.config.settings.doc_pages_dir
        for page, pid in ids.items():
            state = states[page]
            row = store.get(core.conn, pid)
            assert row is not None
            file_sha = md_sha = None
            if state == "ready":
                banner = BANNER if findings.get(page) else None
                html = render_fixture(page, page_id=pid, siblings=ready, banner=banner)
                file_sha = store.write_page_for(
                    core.conn, root, row, f"{page}.html", html.encode()
                )
                if page == "questions":
                    md = render.render_md(fixture_page(page), doc_facts(), page_id=pid)
                    md_sha = store.write_page_for(
                        core.conn, root, row, "questions.md", md.encode()
                    )
            with core.tx() as conn:
                store.set_state_tx(
                    conn, pid, state, now=now, file_sha256=file_sha,
                    findings=findings.get(page),
                    reason=(reasons or {}).get(page)
                    or (FAILED if state == "failed" else None),
                    usd_add=(usd or {}).get(page, 0.0),
                )  # fmt: skip
                if md_sha:
                    handoff.set_brief_tx(
                        conn, pid, md_sha256=md_sha,
                        audience_customer="Example Customer", now=now,
                    )  # fmt: skip
        return ids

    return w.call(do)


def page_path(w: ComposeWorld, pid: str, name: str) -> Path:
    def do() -> Path:
        row = store.get(w.core.conn, pid)
        assert row is not None
        return store.page_dir(w.core.conn, w.config.settings.doc_pages_dir, row) / name

    return w.call(do)


def world(tmp_path: Path, monkeypatch: Any) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_repo(
        doc_pages={
            "enabled": True,
            "customers": ["Example Customer", "Globex"],
            "deny_terms": ["Zephyrline"],
        }
    )
    w.start()  # doc_pages.enabled is false: the default
    return w


# --- the test --------------------------------------------------------------------


def test_doc_pages_route_api_and_export(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        _scenario(w, tmp_path)
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def _scenario(w: ComposeWorld, tmp_path: Path) -> None:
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
    a = write_doc(
        w, task.id, v1, dict.fromkeys(store.PAGES, "ready"),
    )  # fmt: skip

    # 1. the flag off: every route is a 404 (R24), and the CLI refuses
    off = {
        "list": w.api("GET", f"/api/doc-pages?task_id={task.id}").status_code,
        "open": get(w, f"/api/doc-pages/{a['briefing']}").status_code,
        "page": get(w, f"/api/doc-pages/{a['briefing']}/briefing.html").status_code,
        "md": get(w, f"/api/doc-pages/{a['questions']}/questions.md").status_code,
        "make": w.api(
            "POST",
            "/api/doc-pages/make",
            json={"source_kind": "plan", "source_id": task.id, "version": v1},
        ).status_code,
    }
    assert set(off.values()) == {404}, off
    code, _, err = run_cli(
        "doc-pages", "export", a["briefing"], "--out", str(tmp_path / "x"),
        "--config", str(w.cfg),
    )  # fmt: skip
    assert code == 2 and "doc_pages.enabled" in err
    w.record("flag off", statuses=off, export_exit=code)

    w.edit_settings(doc_pages={"enabled": True})
    w.restart()

    # 2. the page: a redirect to its own name, then the bytes and the headers
    opened = get(w, f"/api/doc-pages/{a['briefing']}")
    assert opened.status_code == 307
    assert opened.headers["location"] == f"{a['briefing']}/briefing.html"
    url = urljoin(
        f"http://testserver/api/doc-pages/{a['briefing']}", opened.headers["location"]
    )
    r = get(w, url)
    assert r.status_code == 200, r.text
    on_disk = page_path(w, a["briefing"], "briefing.html").read_bytes()
    assert r.content == on_disk
    assert r.headers["content-security-policy"] == WANT_CSP == CSP
    assert r.headers["content-type"] == "text/html; charset=utf-8"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cross-origin-resource-policy"] == "same-origin"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["cache-control"] == "private, max-age=3600"
    w.record(
        "page served",
        location=opened.headers["location"].replace(a["briefing"], "<id>"),
        csp=r.headers["content-security-policy"],
        headers={
            k: r.headers[k]
            for k in (
                "content-type",
                "x-content-type-options",
                "cross-origin-resource-policy",
                "referrer-policy",
                "cache-control",
            )
        },
        body_equals_file=True,
    )

    # 3. same-origin: cross-site is refused, a Telegram link (none) is not
    sites = {
        s: get(
            w, f"/api/doc-pages/{a['spec']}/spec.html", **{"Sec-Fetch-Site": s}
        ).status_code
        for s in ("cross-site", "same-site", "none", "same-origin")
    }
    assert sites == {
        "cross-site": 403,
        "same-site": 403,
        "none": 200,
        "same-origin": 200,
    }
    no_login = w.client.get(f"/api/doc-pages/{a['spec']}/spec.html")
    assert no_login.status_code in (401, 403)
    w.record("same origin", sites=sites, without_login=no_login.status_code)

    # 4. every relative link on every page resolves to a page of the same doc
    links: dict[str, list[str]] = {}
    for page in ("briefing", "spec", "review", "questions"):
        base = f"http://testserver/api/doc-pages/{a[page]}/{page}.html"
        html = get(w, base).text
        hrefs = sorted(
            {h.split("#")[0] for h in re.findall(r'href="([^"#][^"]*)"', html)}
        )
        links[page] = hrefs
        for h in hrefs:
            got = get(w, urljoin(base, h))
            assert got.status_code == 200, (page, h)
            want = page_path(w, a[h.removesuffix(".html")], h).read_bytes()
            assert got.content == want, (page, h)
    assert links["briefing"] == ["questions.html", "review.html", "spec.html"]
    w.record("sibling links", links=links)

    # 5. another doc: a sibling resolves within it only; unknown names and
    # ids, a traversal and a page that is not ready are 404s
    b = write_doc(
        w,
        task.id,
        v1 + "-1",
        {"briefing": "ready", "spec": "failed", "review": "ready"},
    )
    b_review = get(w, f"/api/doc-pages/{b['briefing']}/review.html")
    assert b_review.content == page_path(w, b["review"], "review.html").read_bytes()
    assert b_review.content != page_path(w, a["review"], "review.html").read_bytes()
    missing = {
        "other doc's spec (not ready)": f"/api/doc-pages/{b['briefing']}/spec.html",
        "no brief in this doc": f"/api/doc-pages/{b['briefing']}/questions.html",
        "no brief md": f"/api/doc-pages/{b['briefing']}/questions.md",
        "unknown name": f"/api/doc-pages/{a['briefing']}/secrets.html",
        "dotdot name": f"/api/doc-pages/{a['briefing']}/%2e%2e.html",
        "encoded slash": f"/api/doc-pages/{a['briefing']}/..%2F..%2Fsb.db.html",
        "file name": f"/api/doc-pages/{a['briefing']}/briefing.html.html",
        "unknown id": "/api/doc-pages/dp_000000000000/briefing.html",
        "not a dp id": "/api/doc-pages/sb.db/briefing.html",
        "unknown open": "/api/doc-pages/dp_000000000000",
        "failed open": f"/api/doc-pages/{b['spec']}",
    }
    statuses = {k: get(w, p).status_code for k, p in missing.items()}
    assert set(statuses.values()) == {404}, statuses
    w.record("not served", statuses=statuses)

    # 6. the brief's Markdown: served with its own sha256
    md = get(w, f"/api/doc-pages/{a['questions']}/questions.md")
    assert md.status_code == 200
    assert md.headers["content-type"] == "text/markdown; charset=utf-8"
    assert md.headers["content-security-policy"] == WANT_CSP
    assert md.content == page_path(w, a["questions"], "questions.md").read_bytes()
    w.record("markdown", status=md.status_code, type=md.headers["content-type"])

    # 7. the list: newest version first, pages in order, the export allowance
    c = write_doc(
        w, task.id, v1 + "-2",
        {"briefing": "ready", "review": "skipped", "questions": "ready"},
        findings={"questions": [
            {"kind": "internal_host", "location": "Q1 context", "hard": False}
        ]},
    )  # fmt: skip
    d = write_doc(
        w, task.id, v1 + "-3",
        {"briefing": "failed", "spec": "skipped", "review": "skipped",
         "questions": "withheld"},
        findings={"questions": [
            {"kind": "secret", "location": "Q2 example", "hard": True}
        ]},
        reasons={"spec": "a newer version", "review": handoff.SKIP_CAP},
    )  # fmt: skip
    listed = w.api("GET", f"/api/doc-pages?task_id={task.id}").json()
    assert [x["version"] for x in listed["docs"]] == [
        v1 + "-3",
        v1 + "-2",
        v1 + "-1",
        v1,
    ]
    assert [x["latest"] for x in listed["docs"]] == [True, False, False, False]
    by_id = {p["id"]: p for x in listed["docs"] for p in x["pages"]}
    assert by_id[a["briefing"]]["export"] is True
    assert by_id[a["briefing"]]["share_command"] == (
        f"switchboard doc-pages export {a['briefing']} --out ~/Desktop"
    )
    assert (
        by_id[a["briefing"]]["url"] == f"/api/doc-pages/{a['briefing']}/briefing.html"
    )
    assert by_id[a["questions"]]["markdown_url"].endswith("/questions.md")
    assert by_id[c["questions"]]["export"] is False
    assert by_id[c["questions"]]["export_refused"] == (
        "Export refuses a questions brief with findings (internal host)."
    )
    assert by_id[d["questions"]]["state"] == "withheld"
    assert by_id[d["questions"]]["url"] is None
    assert by_id[d["questions"]]["finding_kinds"] == ["secret"]
    assert by_id[d["briefing"]]["reason"] == FAILED
    one = w.api("GET", f"/api/doc-pages?doc_id=plan:{task.id}:{v1}").json()
    assert len(one["docs"]) == 4  # every version of the source, for the version list
    bad = {
        "none": w.api("GET", "/api/doc-pages").status_code,
        "two": w.api("GET", f"/api/doc-pages?task_id={task.id}&jam_id=j").status_code,
        "bad doc id": w.api("GET", "/api/doc-pages?doc_id=plan:../x:1").status_code,
    }
    assert set(bad.values()) == {422}, bad
    w.record(
        "listed",
        docs=[
            {
                "version": x["version"],
                "latest": x["latest"],
                "pages": [
                    [
                        p["page"],
                        p["state"],
                        p["export"],
                        p["export_refused"],
                        p["finding_kinds"],
                    ]
                    for p in x["pages"]
                ],
            }
            for x in listed["docs"]
        ],
        refused=bad,
    )

    # 8. make: 409 with pages ready or running, requeue failed and skipped
    # (withheld stays), a version with no rows is asked of the job, 404 for
    # a version that does not exist, 409 for a repo that is off, 429 past
    # the day's cap
    def make(kind: str, source: str, version: str) -> Any:
        return w.api(
            "POST", "/api/doc-pages/make",
            json={"source_kind": kind, "source_id": source, "version": version},
        )  # fmt: skip

    made: dict[str, Any] = {"ready": make("plan", task.id, v1).status_code}
    w.call(lambda: w.core.conn.execute(
        "UPDATE doc_pages SET state = 'running' WHERE id = ?", (b["briefing"],)
    ))  # fmt: skip
    w.call(lambda: w.core.conn.execute(
        "DELETE FROM doc_pages WHERE id = ?", (b["review"],)
    ))  # fmt: skip
    made["running"] = make("plan", task.id, v1 + "-1").status_code
    requeued = make("plan", task.id, v1 + "-3")
    assert requeued.status_code == 202, requeued.text
    assert sorted(requeued.json()["queued"]) == sorted([d["briefing"], d["review"]])
    states = w.call(lambda: {
        p: (r.state, r.attempts) for p, r in (
            (p, store.get(w.core.conn, i)) for p, i in d.items()
        ) if r
    })  # fmt: skip
    assert states == {
        "briefing": ("queued", 0),
        "spec": ("skipped", 0),  # a "newer version" skip is never requeued
        "review": ("queued", 0),
        "questions": ("withheld", 0),
    }
    # an older version is never requeued; the version's own cap is a 429
    e = write_doc(w, task.id, v1 + "-0", {"briefing": "failed"})
    made["older version"] = make("plan", task.id, v1 + "-0").status_code
    assert w.call(store.get, w.core.conn, e["briefing"]).state == "failed"
    w.call(lambda: w.core.conn.execute(
        "UPDATE doc_pages SET usd = 1.5 WHERE id = ?", (d["briefing"],)
    ))  # fmt: skip
    made["version cap"] = make("plan", task.id, v1 + "-3").status_code
    w.call(lambda: w.core.conn.execute(
        "UPDATE doc_pages SET usd = 0 WHERE id = ?", (d["briefing"],)
    ))  # fmt: skip
    made["no such version"] = make("plan", task.id, "20990101T000000Z").status_code
    made["no such task"] = make("plan", "t_nope", v1).status_code
    w.clock.advance(timedelta(minutes=1))
    plan2 = w.call(
        plan_keep.keep_plan_bytes,
        w.config.settings.db_path.parent,
        task.id,
        b"# Plan v2\n",
        w.core.clock(),
    )
    v2 = plan2.name.removeprefix("plan-").removesuffix(".md")
    asked = make("plan", task.id, v2)
    assert asked.status_code == 202 and asked.json() == {
        "doc_id": f"plan:{task.id}:{v2}", "queued": [], "requested": True,
    }  # fmt: skip
    assert w.call(handoff.make_requests, w.core.conn) == [f"plan:{task.id}:{v2}"]

    def jam(repo: str, jam_id: str, out: str) -> None:
        t = w.core.create_task(f"jam {jam_id}", repo, mode="plan")
        with w.core.tx() as conn:
            conn.execute(
                "INSERT INTO jams (jam_id, task_id, repo, title, base_sha, created_at,"
                " last_active_at) VALUES (?, ?, ?, 'Idea', ?, 'n', 'n')",
                (jam_id, t.id, repo, "a" * 40),
            )
            conn.execute(
                "INSERT INTO jam_outputs (output_id, jam_id, kind, version, title,"
                " slug, markdown, created_at) VALUES (?, ?, 'spec', 1, 'Idea',"
                " 'idea', '# Idea', 'n')",
                (out, jam_id),
            )

    w.call(jam, "app", "jam_app", "out_app")
    w.call(jam, "zzz", "jam_off", "out_off")
    made["jam draft"] = make("jam", "out_app", "1").status_code
    made["jam repo off"] = make("jam", "out_off", "1").status_code
    made["jam no version"] = make("jam", "out_app", "2").status_code
    write_doc(w, "out_app", "1", {"briefing": "queued"}, source_kind="jam")
    jam_list = w.api("GET", "/api/doc-pages?jam_id=jam_app").json()
    assert [x["doc_id"] for x in jam_list["docs"]] == ["jam:out_app:1"]
    w.call(lambda: w.core.conn.execute(
        "INSERT INTO agent_sessions (id, kind, label, status, started_at, cost_usd)"
        " VALUES ('s_cap', 'doc_pages', 'l', 'done', ?, 3.0)", (w.core.now(),),
    ))  # fmt: skip
    made["past the cap"] = make("plan", task.id, v2).status_code
    w.call(lambda: w.core.conn.execute("DELETE FROM agent_sessions WHERE id = 's_cap'"))
    # the job's day spend: an unmetered estimate (a failed or stopped call
    # recorded no cost) counts toward the day's cap too
    w.call(lambda: w.core.set_kv(job._unmetered_key(w.core.clock()), "3.0"))
    made["past the cap, unmetered"] = make("plan", task.id, v2).status_code
    w.call(lambda: w.core.set_kv(job._unmetered_key(w.core.clock()), None))
    assert made == {
        "ready": 409, "running": 409, "no such version": 404, "no such task": 404,
        "jam draft": 202, "jam repo off": 409, "jam no version": 404,
        "past the cap": 429, "older version": 409, "version cap": 429,
        "past the cap, unmetered": 429,
    }, made  # fmt: skip
    w.record(
        "make", statuses=made, requeued=len(requeued.json()["queued"]),
        withheld_stays=True, requested=asked.json()["requested"],
    )  # fmt: skip

    # 9. export: the written files are the served bytes; the refusals
    out = tmp_path / "share"
    cfg = ("--config", str(w.cfg))
    code, said, err = run_cli(
        "doc-pages", "export", a["briefing"], "--out", str(out), *cfg
    )
    assert code == 0, err
    served = get(w, f"/api/doc-pages/{a['briefing']}/briefing.html").content
    assert (out / f"{a['briefing']}-briefing.html").read_bytes() == served
    assert "Ask Claude Code to publish" in said
    code_q, _, err_q = run_cli(
        "doc-pages", "export", a["questions"], "--out", str(out), *cfg
    )
    assert code_q == 0, err_q
    assert (out / f"{a['questions']}-questions.html").read_bytes() == get(
        w, f"/api/doc-pages/{a['questions']}/questions.html"
    ).content
    assert (out / f"{a['questions']}-questions.md").read_bytes() == md.content

    refusals: dict[str, Any] = {}

    def refused(name: str, pid: str) -> None:
        before = sorted(p.name for p in out.iterdir())
        code, _, err = run_cli("doc-pages", "export", pid, "--out", str(out), *cfg)
        assert code == 1, (name, code, err)
        assert sorted(p.name for p in out.iterdir()) == before, name
        refusals[name] = err.strip().replace(pid, "<id>")

    refused("withheld", d["questions"])
    refused("soft findings", c["questions"])
    refused("not ready", d["briefing"])
    # today's config: a deny term the brief uses, added after it was made
    w.edit_repo(doc_pages={
        "enabled": True, "customers": ["Example Customer", "Globex"],
        "deny_terms": ["Zephyrline", "weekly"],
    })  # fmt: skip
    refused("found again", a["questions"])
    assert "weekly" not in refusals["found again"]  # kind and place only
    w.edit_repo(doc_pages={
        "enabled": True, "customers": ["Example Customer", "Globex"],
        "deny_terms": ["Zephyrline"],
    })  # fmt: skip
    # a hash mismatch: the route answers 410, export refuses
    target = page_path(w, a["review"], "review.html")
    target.write_bytes(target.read_bytes() + b" ")
    assert get(w, f"/api/doc-pages/{a['review']}/review.html").status_code == 410
    refused("hash mismatch", a["review"])
    md_file = page_path(w, a["questions"], "questions.md")
    md_file.write_bytes(md_file.read_bytes().replace(b"Before", b"After"))
    assert get(w, f"/api/doc-pages/{a['questions']}/questions.md").status_code == 410
    refused("md hash mismatch", a["questions"])
    spec_file = page_path(w, a["spec"], "spec.html")
    moved = spec_file.with_name("elsewhere.html")
    spec_file.rename(moved)
    spec_file.symlink_to(moved)
    assert get(w, f"/api/doc-pages/{a['spec']}/spec.html").status_code == 410
    refused("symlink", a["spec"])
    # the repo opted out, or gone from repos.yaml: no customers or deny terms
    # to scan against, so nothing is written
    w.edit_repo(doc_pages={"enabled": False})
    refused("repo off", a["briefing"])
    w.edit_repo(doc_pages={
        "enabled": True, "customers": ["Example Customer", "Globex"],
        "deny_terms": ["Zephyrline"],
    }, alias="gone")  # fmt: skip
    refused("repo gone", a["briefing"])
    w.edit_repo(alias="app")
    # the destination: a symlink there, --out a file, a half export
    dest = tmp_path / "dest"
    dest.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (dest / f"{a['briefing']}-briefing.html").symlink_to(victim)
    code_s, _, err_s = run_cli(
        "doc-pages", "export", a["briefing"], "--out", str(dest), *cfg
    )
    assert code_s == 1 and victim.read_text() == "keep", err_s
    assert (dest / f"{a['briefing']}-briefing.html").is_symlink()
    refusals["symlink at destination"] = "cannot write" in err_s
    a_file = tmp_path / "a-file"
    a_file.write_text("x")
    code_f, _, err_f = run_cli(
        "doc-pages", "export", a["briefing"], "--out", str(a_file), *cfg
    )
    assert code_f == 1 and a_file.read_text() == "x", err_f
    refusals["out is a file"] = "cannot write" in err_f
    half = tmp_path / "half"
    brief = write_doc(w, task.id, v1 + "-9", {"questions": "ready"})["questions"]
    (half / f"{brief}-questions.html").mkdir(parents=True)  # the page write fails
    code_h, _, err_h = run_cli("doc-pages", "export", brief, "--out", str(half), *cfg)
    assert code_h == 1 and "cannot write" in err_h, err_h
    # the Markdown written first is removed again: no half export
    assert sorted(p.name for p in half.iterdir()) == [f"{brief}-questions.html"]
    refusals["half export"] = "nothing left"
    code_u, _, _ = run_cli(
        "doc-pages", "export", "dp_000000000000", "--out", str(out), *cfg
    )
    assert code_u == 2
    w.record(
        "export",
        written=sorted(p.name.split("-", 1)[1] for p in out.iterdir()),
        refusals=refusals,
        unknown_exit=code_u,
    )

    # 10. the list command
    code_l, listed_text, _ = run_cli("doc-pages", "list", "--task", task.id, *cfg)
    assert code_l == 0 and a["briefing"] in listed_text
    assert "export: no (Export refuses a questions brief with findings" in listed_text
    w.record("cli list", lines=len(listed_text.splitlines()))


def test_dashboard_does_not_serve_the_vendored_mermaid(tmp_path):
    """Failure mode 10: `dist/vendor/` is the headless renderer's, not the
    dashboard's."""
    dist = tmp_path / "dist"
    (dist / "vendor").mkdir(parents=True)
    (dist / "assets").mkdir()
    (dist / "index.html").write_text("<!doctype html><title>app</title>")
    (dist / "vendor" / "mermaid-11.4.1.min.js").write_text("/* mermaid */")
    (dist / "assets" / "app.js").write_text("/* app */")
    settings = Settings(
        db_path=tmp_path / "sb.db", worktree_root=tmp_path / "w",
        tailscale_login="me@example.com",
    )  # fmt: skip
    app = FastAPI()
    app.include_router(dashboard_router(dist, settings))
    client = TestClient(app)
    login = {"Tailscale-User-Login": "me@example.com"}
    assert client.get("/app/assets/app.js", headers=login).status_code == 200
    for path in (
        "/app/vendor/mermaid-11.4.1.min.js",
        "/app/VENDOR/mermaid-11.4.1.min.js",  # macOS paths ignore case
        "/app/Vendor/mermaid-11.4.1.min.js",
        "/app/./vendor/mermaid-11.4.1.min.js",
        "/app/assets/../vendor/mermaid-11.4.1.min.js",
    ):
        assert client.get(path, headers=login).status_code == 404, path
