"""087 doc pages, T1: settings, seed, migration 52 and the store.

Failure modes (written first): a page made twice (unique index); a page file
modified or swapped for a symlink after it was written (read_verified);
a request-shaped name reaching outside the folder (SAFE parts); a hard link to
the page (nlink); the day's cost counting another kind or another day; a repo
that opted in while the global flag is off; an unknown key in a repo's block.
"""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    Config,
    DocPagesSettings,
    RepoConfig,
    RepoDocPages,
    repo_doc_pages,
)
from switchboard.core.service import Core
from switchboard.docpages import store

NOW = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)


def _enqueue(core: Core, page: str, version: str = "20261112T100000Z") -> str:
    with core.tx() as conn:
        pid, _ = store.enqueue_tx(
            conn, source_kind="plan", source_id="t_1", version=version,
            doc_kind="spec", repo="r", base_sha="a" * 40, doc_sha256="b" * 64,
            title="T" * 300, page=page, now=NOW,
        )  # fmt: skip
    return pid


def test_queue_once_take_in_order_and_cost(core: Core) -> None:
    ids = {p: _enqueue(core, p) for p in ("questions", "review", "briefing", "spec")}
    with core.tx() as conn:  # again: the same rows, not new ones
        again, created = store.enqueue_tx(
            conn, source_kind="plan", source_id="t_1", version="20261112T100000Z",
            doc_kind="spec", repo="r", base_sha="a" * 40, doc_sha256="b" * 64,
            title="x", page="spec", now=NOW,
        )  # fmt: skip
    assert (again, created) == (ids["spec"], False)
    got = []
    for _ in range(4):
        with core.tx() as conn:
            row = store.take_next(conn)
        assert row is not None and row.state == "running" and row.attempts == 1
        got.append(row.page)
    assert got == ["briefing", "spec", "review", "questions"]
    with core.tx() as conn:
        assert store.take_next(conn) is None
        store.set_state_tx(
            conn, ids["spec"], "ready", usd_add=0.4, now=NOW, file_sha256="c" * 64,
            findings=[{"kind": "x", "at": "y"}],
        )  # fmt: skip
        store.set_state_tx(conn, ids["review"], "failed", usd_add=0.3, reason="bad")
    row = store.get(core.conn, ids["spec"])
    assert row and row.state == "ready" and row.ready_at and len(row.title) == 200
    assert row.findings == [{"kind": "x", "at": "y"}]
    assert store.version_usd(core.conn, row) == pytest.approx(0.7)
    assert [p.page for p in store.siblings(core.conn, row)] == list(store.PAGES)
    assert len(store.for_task(core.conn, "t_1")) == 4
    assert store.for_task(core.conn, "other") == []


def test_day_usd_counts_only_doc_pages_today(core: Core) -> None:
    def session(i: str, kind: str, at: datetime, usd: float) -> None:
        core.conn.execute(
            "INSERT INTO agent_sessions (id, kind, label, status, started_at,"
            " cost_usd) VALUES (?,?,?,?,?,?)",
            (i, kind, "l", "done", at.isoformat(timespec="seconds"), usd),
        )

    session("a1", "doc_pages", NOW - timedelta(hours=1), 0.5)
    session("a2", "doc_pages", NOW, 0.25)
    session("a3", "labeller", NOW, 9.0)
    session("a4", "doc_pages", NOW - timedelta(days=1), 9.0)
    assert store.day_usd(core.conn, NOW) == pytest.approx(0.75)


def test_files_are_private_verified_and_tamper_evident(
    core: Core, tmp_path: Path
) -> None:
    pid = _enqueue(core, "briefing")
    row = store.get(core.conn, pid)
    assert row
    root = tmp_path / "doc-pages"
    sha = store.write_page_for(core.conn, root, row, "briefing.html", b"<p>hi</p>")
    with core.tx() as conn:
        store.set_state_tx(conn, pid, "ready", file_sha256=sha, now=NOW)
    row = store.get(core.conn, pid)
    assert row
    d = store.page_dir(core.conn, root, row)
    assert oct(d.stat().st_mode & 0o777) == "0o700"
    assert oct(d.parent.stat().st_mode & 0o777) == "0o700"
    assert oct((d / "briefing.html").stat().st_mode & 0o777) == "0o600"
    assert [p.name for p in d.iterdir()] == ["briefing.html"]  # no .part left
    assert store.read_verified(core.conn, root, row) == b"<p>hi</p>"
    (d / "briefing.html").write_bytes(b"<p>HI</p>")  # same size, new bytes
    with pytest.raises(store.Unverified, match="sha256"):
        store.read_verified(core.conn, root, row)
    (d / "briefing.html").unlink()
    os.symlink("/etc/hosts", d / "briefing.html")
    with pytest.raises(store.Unverified, match="plain file"):
        store.read_verified(core.conn, root, row)
    with pytest.raises(ValueError):
        store.write_page(d, "../x.html", b"x")
    for bad in ("../x", "a/b"):
        with pytest.raises(store.Unverified, match="unsafe"):
            store.read_verified(core.conn, root, row, bad, sha256="a" * 64)
    with core.tx() as conn:
        with pytest.raises(ValueError, match="ready"):
            store.set_state_tx(conn, pid, "ready")
        with pytest.raises(ValueError, match="source_kind"):
            store.enqueue_tx(
                conn, source_kind="x", source_id="s", version="1", doc_kind="spec",
                repo="r", base_sha="a", doc_sha256="b", title="t", page="spec",
                now=NOW,
            )  # fmt: skip


def test_flags_and_repo_block(tmp_path: Path) -> None:
    assert DocPagesSettings().enabled is False
    assert DocPagesSettings().kinds == ["spec", "plan", "note", "roadmap"]
    with pytest.raises(ValidationError):
        RepoDocPages(enabled=True, typo=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        RepoDocPages(customers=["x" * 81])
    with pytest.raises(ValidationError):
        RepoDocPages(deny_terms=["x"] * 201)
    repo = RepoConfig(alias="r", path=tmp_path, doc_pages=RepoDocPages(enabled=True))
    other = RepoConfig(alias="o", path=tmp_path)

    class _S:
        def __init__(self, on: bool) -> None:
            self.doc_pages = DocPagesSettings(enabled=on)

    class _C:
        def __init__(self, on: bool) -> None:
            self.settings = _S(on)
            self.repos = [repo, other]

    assert repo_doc_pages(_C(True), "r")  # type: ignore[arg-type]
    assert not repo_doc_pages(_C(True), "o")  # type: ignore[arg-type]
    assert not repo_doc_pages(_C(True), "nope")  # type: ignore[arg-type]
    assert not repo_doc_pages(_C(False), "r")  # type: ignore[arg-type]
    assert Config  # imported for the type only


# --- 087 T7: the generator job (spec §1, §5 R25, §7) ------------------------------
#
# Failure modes (written first):
# 1. a plan asked again with the same bytes costs a second set (R2);
# 2. plan v2 asked while v1's pages wait: both sets are made (R35);
# 3. a repo without the opt-in, or the flag off, gets pages or a job (R6, R24);
# 4. the reply fails the contract and is served, or retried forever (R11);
# 5. the version's cap or the day's cap never trips (R33);
# 6. no account, a timeout or an error spins or is never counted (R34);
# 7. a brief with a secret is written or served; a soft finding has no banner
#    (R30); a scan that raises lets the brief through;
# 8. a notice per page, a notice for a replaced version, or none (R25);
# 9. the model call carries tools, the persona's edit drops Core's contract,
#    or the customer lists reach the prompt (R8, R32);
# 10. the facts cite the fixture's sha instead of the real commit (T2);
# 11. a `task.plan_saved` of a gone repo stalls the cursor;
# 12. an archived Diagrammer is used anyway;
# 13. a jam draft gets pages before Make pages; a jam spec with team-only
#     questions gets a brief.

import asyncio  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
from collections.abc import Callable  # noqa: E402
from typing import Any  # noqa: E402

import yaml  # noqa: E402

from switchboard.core.model_call import ModelResult, NoAccount  # noqa: E402
from switchboard.docpages import handoff  # noqa: E402
from switchboard.docpages import job as dp_job  # noqa: E402
from switchboard.docpages import render as dp_render  # noqa: E402
from switchboard.docpages import sources as dp_sources  # noqa: E402
from switchboard.jams import store as jam_store  # noqa: E402
from switchboard.security import published  # noqa: E402
from tests.e2e.compose_harness import (  # noqa: E402
    ComposeWorld,
    acts_on_answers,
    settle_orchestrator,
)
from tests.e2e.jam_harness import JamWorld  # noqa: E402
from tests.e2e.m4_harness import write_world_artifact  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "doc_pages"
ARTIFACT = "doc_pages_087"
SPEC_PATH = "docs/superpowers/specs/2026-11-12-exports-design.md"
PLAN_PATH = "docs/plans/exports.md"
SPEC_DOC = (
    "# Scheduled report exports\n\n"
    "## §1 Problem\n\nPeople rebuild the same report by hand each week.\n\n"
    "## §2 Decided\n\nExports run on a schedule the owner sets.\n\n"
    "## §3 How\n\nA schedule makes one export per run; see `src/report.py`.\n\n"
    "## §4 Today\n\nReports are made on request only.\n\n"
    "## §5 Design\n\nEach schedule has an owner and a time.\n\n"
    "### §5.1 Retries\n\nA failed export is tried again once.\n\n"
    "## §6 Questions\n\nWho may see an export.\n\n"
    "## §7 Phases\n\nOne phase.\n\n## §8 Out of scope\n\nCharts.\n"
)
PLAN_DOC = (
    "# Scheduled report exports: plan\n\n"
    f"The design is `{SPEC_PATH}`.\n\nTask 1 changes `src/report.py`.\n"
)
REPORT_PY = "def export(report):\n    return report\n"
FIG_N = {"flowchart": 1, "sequenceDiagram": 2, "erDiagram": 3, "stateDiagram": 4}
_PAGE_OF = re.compile(r'"page": "(\w+)"')
_SHA_OF = re.compile(r'"base_sha": "([0-9a-f]{40})"')


def fixture(page: str) -> dict:
    return json.loads((FIX / f"{page}.json").read_text())


def reply_for(
    page: str, prompt: str, mutate: Callable[[dict], Any] | None = None
) -> str:
    """The canned reply for `page`, citing the commit the prompt's doc_facts
    names (the fixtures cite doc.json's sha), in a ```json fence."""
    data = fixture(page)
    m = _SHA_OF.search(prompt)
    if m and page == "briefing":
        data["for_reviewing_agents"]["sources"]["base_sha"] = m.group(1)
    if mutate is not None:
        mutate(data)
    return "Here is the page.\n```json\n" + json.dumps(data, indent=1) + "\n```\n"


class FakeModel:
    """The ModelClient boundary: `account()` and `ask()`. `script[page]` is
    a list of steps for that page's calls: an exception to raise, a str
    reply, or a callable mutating the fixture; empty: the fixture."""

    def __init__(self, usd: float = 0.2) -> None:
        self.usd = usd
        self.alias: str | None = "claude-a"
        self.script: dict[str, list[Any]] = {}
        self.calls: list[dict[str, Any]] = []

    def account(self) -> str | None:
        return self.alias

    async def ask(
        self, prompt: str, *, system: str, model: str | None, **kw: Any
    ) -> Any:
        m = _PAGE_OF.search(prompt.splitlines()[0])
        page = m.group(1) if m else "?"
        self.calls.append(
            {"page": page, "prompt": prompt, "system": system, "model": model, "kw": kw}
        )
        steps = self.script.get(page) or []
        step = steps.pop(0) if steps else None
        if isinstance(step, BaseException):
            raise step
        if step == HANG:
            await asyncio.Event().wait()
        if isinstance(step, str):
            return ModelResult(step, self.usd)
        return ModelResult(reply_for(page, prompt, step), self.usd)

    def pages(self) -> list[str]:
        return [c["page"] for c in self.calls]


class FakeRenderer:
    """T4's Renderer: the committed real SVG of the kind, renumbered."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def render(self, kind: str, source: str, n: int) -> str | None:
        self.calls.append((kind, n))
        svg = (FIX / f"figure-{kind}.svg").read_text()
        return re.sub(rf"fig-{FIG_N[kind]}(?!\d)", f"fig-{n}", svg)


def _edit_yaml(path: Path, fn: Callable[[dict], None]) -> None:
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data))


def _configure(w: Any, *, flag: bool, opted: bool, **settings: Any) -> None:
    def s(data: dict) -> None:
        data["doc_pages"] = {"enabled": flag, **settings}

    def r(data: dict) -> None:
        if opted:
            data["repos"][0]["doc_pages"] = {
                "enabled": True, "customers": ["Globex"], "deny_terms": ["Zeus"],
            }  # fmt: skip

    _edit_yaml(w.cfg / "switchboard.yaml", s)
    _edit_yaml(w.cfg / "repos.yaml", r)


def _take_job(w: Any) -> bool:
    """The test drives the job itself: the registered one is taken out (and
    any run in flight waited for). True when it was registered."""
    jobs = w.app.state.jobs
    registered = dp_job.JOB in jobs._jobs
    if registered:
        w.call(lambda: jobs._jobs.pop(dp_job.JOB))
    w.call(jobs.drain)
    w.manager.doc_pages_model = FakeModel()
    w.manager.doc_pages_renderer = FakeRenderer()
    return registered


def compose_world(
    tmp_path: Path, monkeypatch: Any, *, flag: bool = True, opted: bool = True,
    **settings: Any,
) -> ComposeWorld:  # fmt: skip
    w = ComposeWorld(tmp_path, monkeypatch)
    _configure(w, flag=flag, opted=opted, **settings)
    w.start()
    w.doc_model_bound = hasattr(w.manager, "doc_pages_model")  # type: ignore[attr-defined]
    w.doc_job_registered = _take_job(w)  # type: ignore[attr-defined]
    return w


def model(w: Any) -> FakeModel:
    return w.manager.doc_pages_model


def pump(w: Any, limit: int = 30) -> list[str]:
    """Run the job until it has nothing to do; what each run did."""
    out: list[str] = []
    for _ in range(limit):
        got = w.call(dp_job.run_job, w.manager)
        out.append(got)
        if got in ("idle", "paused", "waiting"):
            return out
    raise AssertionError(f"the job did not settle: {out}")


def ask_plan(
    w: ComposeWorld, t: str, agent: str, text: str, *, commit: bool = True
) -> None:
    if commit:
        w.agents.commit(agent, {SPEC_PATH: SPEC_DOC, "src/report.py": REPORT_PY})
        w.agents.commit_plan(agent, PLAN_PATH, text)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            ("request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"})
        ],
    )
    assert not got["is_error"], got


def approve(w: ComposeWorld, t: str, agent: str) -> None:
    """Approve on Telegram (test_compose_plan_view's way)."""
    before = len(w.brain_calls)
    go = acts_on_answers(w, t, agent)
    try:
        assert w.tap_label(t, "Approve") == "✓ Approve"
        w.wait(lambda: len(w.brain_calls) > before, "the Approve wake's message")
        settle_orchestrator(w)
    finally:
        w.compose_script.remove(go)


def rows_of(w: Any, sql: str, *args: Any) -> list[dict]:
    return [dict(r) for r in w.call(lambda: w.core.conn.execute(sql, args).fetchall())]


def doc_rows(w: Any) -> list[dict]:
    return rows_of(
        w,
        "SELECT id, source_kind, source_id, version, doc_kind, page, state, reason,"
        " findings, attempts, usd, file_sha256 FROM doc_pages ORDER BY rowid",
    )


def facts_of(rows: list[dict]) -> list[dict]:
    return [
        {
            "page": r["page"], "state": r["state"], "reason": r["reason"],
            "doc_kind": r["doc_kind"], "attempts": r["attempts"],
            "findings": sorted({f["kind"] for f in json.loads(r["findings"] or "[]")}),
        }
        for r in rows
    ]  # fmt: skip


def notice_texts(w: Any) -> list[str]:
    return [
        r["text"]
        for r in rows_of(
            w,
            "SELECT text FROM messages WHERE kind = 'notice' AND text LIKE 'Pages for%'"
            " ORDER BY rowid",
        )
    ]


def _row(w: Any, page_id: str) -> store.DocPage:
    got = w.call(store.get, w.core.conn, page_id)
    assert got is not None
    return got


def read_page(w: Any, page_id: str, name: str | None = None) -> bytes:
    row = _row(w, page_id)
    root = w.config.settings.doc_pages_dir
    if name is None:
        return w.call(store.read_verified, w.core.conn, root, row)
    if name == "questions.md":  # T8's record, which the route and export read
        sha = w.call(handoff.brief, w.core.conn, page_id).md_sha256
    else:
        sha = w.call(dp_job.stored_sha, w.core, page_id, name)
    return w.call(store.read_verified, w.core.conn, root, row, name, sha256=sha)


def planned(w: ComposeWorld) -> tuple[str, str]:
    t, agent = w.composed_with_build_agent(w.agents, title="Scheduled report exports")
    return t, agent


@pytest.fixture
def cw(tmp_path, monkeypatch):
    w = compose_world(tmp_path, monkeypatch)
    yield w
    w.stop()


def test_plan_gets_four_pages_once_with_one_notice(cw):
    w = cw
    assert w.doc_job_registered
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    commit = w.agents.head(agent)
    fake = model(w)

    # the cursor started at the daemon's start: this plan is new work
    assert pump(w)[-1] == "idle"
    rows = doc_rows(w)
    assert [r["page"] for r in rows] == ["briefing", "spec", "review", "questions"]
    assert {r["doc_kind"] for r in rows} == {"spec"}
    assert [r["state"] for r in rows] == ["ready"] * 4, facts_of(rows)
    assert fake.pages() == ["briefing", "spec", "review", "questions"]
    w.record("1 a spec + plan asked: four pages made in order", pages=facts_of(rows))

    # (9, 10) the call: no tools, Core's contract after the persona, the
    # real commit, the spec then the plan, the named file, no customer lists
    first = fake.calls[0]
    assert "tools" not in first["kw"] and "allowed_tools" not in first["kw"]
    assert first["kw"]["max_tokens"] == 24000 and first["kw"]["timeout_s"] == 300
    assert first["model"] == "claude-sonnet-5-5"
    assert first["system"].startswith("You explain a document")
    assert first["system"].endswith(dp_job.prompt.contract_text())
    p = first["prompt"]
    assert f'"base_sha": "{commit}"' in p and "3f2a9c1e5b7d" not in p
    assert p.index(f"path: {SPEC_PATH}") < p.index(f"path: {PLAN_PATH}")
    assert "path: src/report.py" in p and "Globex" not in p and "Zeus" not in p
    assert "prior_questions" not in p
    brief = fake.calls[3]["prompt"]
    assert "<<<DATA prior_questions" in brief
    prior = brief.split("<<<DATA prior_questions", 1)[1]
    assert '"Q1"' in prior and '"T1"' in prior and '"Q3"' not in prior  # Q3: team
    assert '"audience_label": "Customer finance team"' in brief
    w.record(
        "2 the calls",
        tools=sorted(k for k in first["kw"] if "tool" in k),
        cites_commit=True,
        brief_prior=sorted(set(re.findall(r'"id": "([A-Z]+\d+)"', prior))),
    )

    # the files: each re-hashes; the brief's Markdown and each page's JSON too
    for r in rows:
        html = read_page(w, r["id"]).decode()
        assert html.startswith("<!doctype html>") or html.startswith("<!DOCTYPE html>")
        assert "<script" not in html.lower()
        page_json = json.loads(read_page(w, r["id"], f"{r['page']}.json"))
        assert page_json["meta"]["base_sha"] == commit
    md = read_page(w, rows[3]["id"], "questions.md").decode()
    assert md.startswith("# ") and "call:" in md.splitlines()[0]
    assert dp_render.NOT_DRAWN not in read_page(w, rows[2]["id"]).decode()
    files = sorted(
        p.name
        for p in store.page_dir(
            w.core.conn, w.config.settings.doc_pages_dir, _row(w, rows[0]["id"])
        ).iterdir()
    )
    kinds = [k for k, _n in w.manager.doc_pages_renderer.calls]
    assert {"erDiagram", "flowchart", "sequenceDiagram", "stateDiagram"} <= set(kinds)
    # the brief's scan: Core's share footer is not a finding (T8's export cut)
    assert rows[3]["findings"] == "[]"
    brief = w.call(handoff.brief, w.core.conn, rows[3]["id"])
    # M4: the customer the scan spares is the one Core asked for
    assert brief is not None and brief.audience_customer == "Customer finance team"
    assert handoff.export_refusal(_row(w, rows[3]["id"])) is None
    w.record("3 the files", files=files, figures=kinds)

    # (8) one notice, after all four settled, with the /app/docs link
    (text,) = notice_texts(w)
    doc_id = f"plan:{t}:{rows[0]['version']}"
    assert text.startswith('Pages for "Scheduled report exports" (plan v1): ')
    assert "briefing, spec, review, questions for customer." in text
    assert text.endswith(f"/app/docs/{doc_id}")
    w.record("4 the notice", text=text.replace(doc_id, "DOC_ID"))

    # (1) the same bytes asked again (after the approval, on a new commit):
    # a new kept version, no rows, no calls
    approve(w, t, agent)
    w.agents.commit(agent, {"README.md": "exports\n"})
    ask_plan(w, t, agent, PLAN_DOC, commit=False)
    assert len(w.rows("SELECT id FROM events WHERE kind = 'task.plan_saved'")) == 2
    assert pump(w) == ["idle"]
    assert len(doc_rows(w)) == 4 and len(fake.calls) == 4
    assert len(notice_texts(w)) == 1
    w.record("5 the same bytes again", rows=len(doc_rows(w)), calls=len(fake.calls))
    write_world_artifact(w, ARTIFACT, "plan")


PLAN_V2 = PLAN_DOC + "\nTask 2 adds a retry.\n"


def _pages_of(w: Any, version: str) -> list[dict]:
    return [r for r in doc_rows(w) if r["version"] == version]


def test_new_version_cancels_the_older_versions_queue(cw):
    w = cw
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    assert w.call(dp_job.run_job, w.manager) == "ready"  # v1's briefing only
    v1 = doc_rows(w)[0]["version"]
    approve(w, t, agent)
    w.clock.advance(timedelta(minutes=1))
    w.agents.commit_plan(agent, PLAN_PATH, PLAN_V2)
    ask_plan(w, t, agent, PLAN_V2, commit=False)
    assert pump(w)[-1] == "idle"
    old = _pages_of(w, v1)
    (v2,) = {r["version"] for r in doc_rows(w)} - {v1}
    assert [(r["page"], r["state"], r["reason"]) for r in old] == [
        ("briefing", "ready", None),
        ("spec", "skipped", dp_job.SKIP_NEWER),
        ("review", "skipped", dp_job.SKIP_NEWER),
        ("questions", "skipped", dp_job.SKIP_NEWER),
    ]
    assert [r["state"] for r in _pages_of(w, v2)] == ["ready"] * 4
    # (8) the replaced version gets no notice; the new one does, as v2
    (text,) = notice_texts(w)
    assert "(plan v2): briefing, spec, review, questions for customer." in text
    assert text.endswith(f"/app/docs/plan:{t}:{v2}")
    w.record(
        "v1 replaced while queued", v1=facts_of(old), v2=facts_of(_pages_of(w, v2))
    )
    write_world_artifact(w, ARTIFACT, "versions")


def test_opt_out_flag_off_and_a_gone_repo(tmp_path, monkeypatch):
    # the flag off: no job registered, nothing made
    for d in ("off", "out"):
        (tmp_path / d).mkdir()
    off = compose_world(tmp_path / "off", monkeypatch, flag=False)
    try:
        assert off.doc_job_registered is False
        assert off.doc_model_bound is False  # M5: nothing bound with the flag off
        assert off.call(off.core.get_kv, dp_sources.CURSOR_KEY) is None
    finally:
        off.stop()
    w = compose_world(tmp_path / "out", monkeypatch, opted=False)
    try:
        assert w.doc_job_registered
        t, agent = planned(w)
        ask_plan(w, t, agent, PLAN_DOC)
        assert pump(w) == ["idle"]
        assert doc_rows(w) == [] and model(w).calls == []
        cursor = int(w.call(w.core.get_kv, dp_sources.CURSOR_KEY))
        assert cursor == w.call(w.core.last_event_id)

        # (11) a plan event of a task that is gone: skipped, the cursor moves
        def bogus() -> None:
            with w.core.tx():
                w.core._event(
                    "task", "t_gone0000000", "task.plan_saved",
                    path="/nowhere/plan-20261112T100000Z.md", plan_commit="a" * 40,
                    plan_ref=f"x:{PLAN_PATH}",
                )  # fmt: skip

        w.call(bogus)
        assert pump(w) == ["idle"] and doc_rows(w) == []
        assert int(w.call(w.core.get_kv, dp_sources.CURSOR_KEY)) > cursor

        # (3, R6) opted in, queued, then opted out before it is taken
        w.config.repo("app").doc_pages = RepoDocPages(enabled=True)
        approve(w, t, agent)
        w.agents.commit_plan(agent, PLAN_PATH, PLAN_V2)
        ask_plan(w, t, agent, PLAN_V2, commit=False)
        docs, _ = w.call(dp_sources.new_docs, w.core, w.config)  # reads only
        for d in docs:
            w.call(dp_job.enqueue_doc, w.core, d, w.clock.now)
        assert [r["state"] for r in doc_rows(w)] == ["queued"] * 4
        w.config.repo("app").doc_pages = None
        pump(w)
        assert {(r["state"], r["reason"]) for r in doc_rows(w)} == {
            ("skipped", dp_job.SKIP_OPTED_OUT)
        }
        assert model(w).calls == [] and notice_texts(w) == []
        w.record("opt-out", rows=facts_of(doc_rows(w)))
        write_world_artifact(w, ARTIFACT, "opt_out")
    finally:
        w.stop()


def _bad_questions(data: dict) -> None:
    for s in data["sections"]:
        for q in s["questions"]:
            q["assumed_answer"] = ""


def test_contract_retry_once_then_failed(cw):
    w = cw
    fake = model(w)
    fake.script = {
        "briefing": ["no json here", None],  # refused, then the fixture
        "review": ["{}", "{}"],  # refused twice
    }
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    pump(w)
    rows = {r["page"]: r for r in doc_rows(w)}
    assert fake.pages() == [
        "briefing",
        "briefing",
        "spec",
        "review",
        "review",
        "questions",
    ]
    retry = fake.calls[1]["prompt"]
    assert "could not accept that page" in retry and retry.startswith(
        fake.calls[0]["prompt"]
    )
    assert rows["briefing"]["state"] == "ready" and rows["briefing"]["attempts"] == 1
    assert rows["review"]["state"] == "failed"
    assert "switchboard.doc_page/1" in rows["review"]["reason"]
    (text,) = notice_texts(w)
    assert text.endswith("\n1 page failed")
    w.record(
        "retry and failed",
        rows=facts_of(doc_rows(w)),
        notice_tail=text.splitlines()[1:],
    )
    write_world_artifact(w, ARTIFACT, "contract")


def test_the_version_cap_skips_the_rest(tmp_path, monkeypatch):
    w = compose_world(tmp_path, monkeypatch, per_version_usd=0.3)
    try:
        t, agent = planned(w)
        ask_plan(w, t, agent, PLAN_DOC)
        pump(w)
        rows = doc_rows(w)
        assert [(r["page"], r["state"]) for r in rows] == [
            ("briefing", "ready"), ("spec", "ready"),
            ("review", "skipped"), ("questions", "skipped"),
        ]  # fmt: skip
        assert {r["reason"] for r in rows[2:]} == {dp_job.SKIP_VERSION_CAP}
        assert model(w).pages() == ["briefing", "spec"]
        sessions = w.rows(
            "SELECT kind, cost_usd FROM agent_sessions WHERE kind = 'doc_pages'"
        )
        assert [x["cost_usd"] for x in sessions] == [0.2, 0.2]
        w.record("version cap", rows=facts_of(rows))
        write_world_artifact(w, ARTIFACT, "version_cap")
    finally:
        w.stop()


def test_the_day_cap_waits_until_midnight(tmp_path, monkeypatch):
    w = compose_world(tmp_path, monkeypatch, daily_usd=0.3)
    try:
        t, agent = planned(w)
        ask_plan(w, t, agent, PLAN_DOC)
        assert pump(w)[-1] == "waiting"
        rows = doc_rows(w)
        assert [r["state"] for r in rows] == ["ready", "ready", "queued", "queued"]
        assert rows[2]["reason"] == dp_job.WAIT_DAY and rows[2]["attempts"] == 0
        w.clock.advance(timedelta(days=1))
        assert pump(w)[-1] == "idle"
        assert [r["state"] for r in doc_rows(w)] == ["ready"] * 4
        w.record("day cap", waited=facts_of(rows), after=facts_of(doc_rows(w)))
        write_world_artifact(w, ARTIFACT, "day_cap")
    finally:
        w.stop()


def test_no_account_waits_and_two_timeouts_fail(cw):
    w = cw
    fake = model(w)
    fake.alias = None
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    assert pump(w) == ["waiting"]
    (first, *_rest) = doc_rows(w)
    assert (first["state"], first["reason"], first["attempts"]) == (
        "queued", dp_job.WAIT_ACCOUNT, 0
    )  # fmt: skip
    assert fake.calls == []
    fake.alias = "claude-a"
    fake.script = {"briefing": [NoAccount("gone"), TimeoutError(), TimeoutError()]}
    assert w.call(dp_job.run_job, w.manager) == "waiting"  # NoAccount from the call
    assert w.call(dp_job.run_job, w.manager) == "retry"
    r = doc_rows(w)[0]
    assert (r["state"], r["attempts"], r["reason"]) == (
        "queued",
        1,
        "retrying: TimeoutError",
    )
    assert w.call(dp_job.run_job, w.manager) == "failed"
    r = doc_rows(w)[0]
    assert (r["state"], r["attempts"]) == ("failed", 2)
    assert r["reason"] == "the model call failed (TimeoutError)"
    # M1: each unreported call is billed at max_tokens out, on the row and the
    # day (the failed sessions recorded no cost)
    worst = 24000 * 4 / 4 * 15e-6
    assert r["usd"] > 2 * worst
    day = w.call(dp_job.day_spend, w.core, w.clock.now)
    assert day == pytest.approx(r["usd"])
    assert w.call(store.day_usd, w.core.conn, w.clock.now) == 0
    w.record("no account, then timeouts", rows=facts_of(doc_rows(w)[:1]))
    write_world_artifact(w, ARTIFACT, "account")


def _put(where: str, text: str) -> Callable[[dict], None]:
    def mutate(data: dict) -> None:
        q = data["topics"][0]["questions"][0]
        q[where] = f"{q[where]} {text}"

    return mutate


def test_briefs_held_back_banner_and_a_scan_that_raises(cw, monkeypatch):
    w = cw
    fake = model(w)
    token = published.canaries()[0]

    def secret_review(data: dict) -> None:
        data["lead"] = f"{data['lead']} {token}"

    # task 1: a token in the brief (and the review): both withheld, unwritten
    fake.script = {"questions": [_put("context", token)], "review": [secret_review]}
    t1, a1 = planned(w)
    ask_plan(w, t1, a1, PLAN_DOC)
    pump(w)
    rows = {r["page"]: r for r in doc_rows(w)}
    for page in ("questions", "review"):
        r = rows[page]
        assert r["state"] == "withheld" and r["file_sha256"] is None
        assert {f["kind"] for f in json.loads(r["findings"])} == {"secret"}
        assert token not in r["findings"] and token not in (r["reason"] or "")
    folder = store.page_dir(
        w.core.conn, w.config.settings.doc_pages_dir, _row(w, rows["briefing"]["id"])
    )
    assert (
        not (folder / "questions.html").exists()
        and not (folder / "questions.md").exists()
    )
    assert not (folder / "review.html").exists()
    (n1,) = notice_texts(w)
    held = len(json.loads(rows["questions"]["findings"]))
    assert f"questions brief held back ({held} findings)" in n1 and token not in n1
    w.record(
        "1 a token: withheld", rows=facts_of(doc_rows(w)), notice=n1.splitlines()[1:]
    )

    # task 2: an internal host: served with the banner, export refused
    fake.script = {"questions": [_put("context", "Ask db.internal first.")]}
    t2, a2 = planned(w)
    ask_plan(w, t2, a2, PLAN_DOC)
    pump(w)
    (brief,) = [
        r for r in doc_rows(w) if r["source_id"] == t2 and r["page"] == "questions"
    ]
    assert brief["state"] == "ready"
    kinds = {f["kind"] for f in json.loads(brief["findings"])}
    assert kinds == {"internal_host", "code_term"}  # `db.internal` is both
    html = read_page(w, brief["id"]).decode()
    assert "Not for sharing yet: 2 findings (internal host in Q1 context" in html
    assert dp_render.SHARE_REFUSED in html
    refusal = handoff.export_refusal(_row(w, brief["id"]))
    assert refusal is not None and "internal host" in refusal
    w.record("2 an internal host: banner", findings=sorted(kinds), refusal=refusal)

    # task 3: the scan raises: the brief is held back (fail closed)
    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("scan bug")

    monkeypatch.setattr(dp_job.leak_scan, "scan_brief", boom)
    t3, a3 = planned(w)
    ask_plan(w, t3, a3, PLAN_DOC)
    pump(w)
    (b3,) = [
        r for r in doc_rows(w) if r["source_id"] == t3 and r["page"] == "questions"
    ]
    assert b3["state"] == "withheld" and b3["file_sha256"] is None
    assert [f["kind"] for f in json.loads(b3["findings"])] == ["scan_error"]
    w.record("3 the scan raised: withheld", row=facts_of([b3]))
    write_world_artifact(w, ARTIFACT, "brief")


def test_an_archived_diagrammer_pauses_the_job(cw):
    w = cw
    from switchboard.core import persona_store

    (pid,) = [
        r["id"] for r in w.rows("SELECT id FROM personas WHERE seed_key = 'diagrammer'")
    ]
    w.call(persona_store.set_archived, w.core, pid, True)
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    assert pump(w) == ["paused"]
    assert w.call(w.core.get_kv, dp_job.PAUSED_KEY) == dp_job.PAUSED_ARCHIVED
    assert {r["state"] for r in doc_rows(w)} == {"queued"} and model(w).calls == []
    w.call(persona_store.set_archived, w.core, pid, False)
    assert pump(w)[-1] == "idle"
    assert w.call(w.core.get_kv, dp_job.PAUSED_KEY) is None
    assert {r["state"] for r in doc_rows(w)} == {"ready"}
    w.record("paused, then made", rows=facts_of(doc_rows(w)))
    write_world_artifact(w, ARTIFACT, "persona")


def test_the_probe_catches_the_canary_in_every_rendering(monkeypatch):
    """R31: the rendered legs. A gate that reads only the first half of each
    rendering misses some field, and the channel counts as ungated."""
    for c in published.canaries():
        assert published._doc_pages_rendered(c) is True
    assert published.probe_channels()["doc_pages_export"] is True
    real = handoff.rescan

    def half(row: Any, html: bytes, md: bytes | None, **kw: Any) -> Any:
        cut = lambda b: b[: len(b) // 2] if b else b  # noqa: E731
        return real(row, cut(html), cut(md) if md is not None else None, **kw)

    monkeypatch.setattr(handoff, "rescan", half)
    assert published._doc_pages_rendered(published.canaries()[0]) is False
    assert published.probe_channels()["doc_pages_export"] is False


HANG = "hang"  # a script step: the call never returns (the daemon stops)


def test_restarts_mid_call_bill_and_stop_at_two_attempts(cw):
    """I1: a stop mid-call leaves the page `running`; each start queues it
    again, billed, and a third take fails it without a call."""
    w = cw
    fake = model(w)
    fake.script = {"briefing": [HANG, HANG, HANG]}
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    for n in (1, 2):
        calls = len(fake.calls)
        w.call(lambda: asyncio.get_running_loop().create_task(
            dp_job.run_job(w.manager)))  # fmt: skip
        w.wait(lambda c=calls: len(fake.calls) > c, "the call in flight")
        assert doc_rows(w)[0]["state"] == "running"
        w.restart()  # the daemon stops mid-call; build() calls recover
        _take_job(w)
        w.manager.doc_pages_model = fake
        r = doc_rows(w)[0]
        assert (r["state"], r["attempts"]) == ("queued", n) and r["usd"] > 0
    assert w.call(dp_job.run_job, w.manager) == "failed"
    r = doc_rows(w)[0]
    assert r["state"] == "failed" and r["reason"] == dp_job.RESTARTS.format(n=2)
    assert fake.pages() == ["briefing", "briefing"]  # never a third call
    assert w.call(dp_job.day_spend, w.core, w.clock.now) == pytest.approx(r["usd"])
    w.record("restarts mid-call", row=facts_of([r]), calls=len(fake.calls))
    write_world_artifact(w, ARTIFACT, "restarts")


def test_the_day_cap_is_checked_again_before_the_retry(tmp_path, monkeypatch):
    w = compose_world(tmp_path, monkeypatch, daily_usd=0.3)
    try:
        fake = model(w)
        fake.usd = 0.35
        fake.script = {"briefing": ["no json here"]}
        t, agent = planned(w)
        ask_plan(w, t, agent, PLAN_DOC)
        assert w.call(dp_job.run_job, w.manager) == "waiting"
        r = doc_rows(w)[0]
        assert (r["state"], r["reason"], r["attempts"]) == (
            "queued",
            dp_job.WAIT_DAY,
            0,
        )
        assert r["usd"] == pytest.approx(0.35) and len(fake.calls) == 1
    finally:
        w.stop()


def test_the_model_does_not_choose_the_spared_customer(cw):
    """M4: a brief whose audience.customer names a listed customer is that
    customer's data in another's brief: held back."""
    w = cw

    def globex(data: dict) -> None:
        data["audience"]["customer"] = "Globex"

    model(w).script = {"questions": [globex]}
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    pump(w)
    (b,) = [r for r in doc_rows(w) if r["page"] == "questions"]
    assert b["state"] == "withheld" and b["file_sha256"] is None
    assert "other_customer" in {f["kind"] for f in json.loads(b["findings"])}


def test_a_render_error_keeps_the_calls_cost(cw, monkeypatch):
    """M6: an error after the call (not the sanitiser's Refused) fails the
    page and keeps what the call cost."""
    w = cw

    async def boom(*a: Any, **k: Any) -> Any:
        raise ValueError("figure bug")

    monkeypatch.setattr(dp_job.render, "draw", boom)
    t, agent = planned(w)
    ask_plan(w, t, agent, PLAN_DOC)
    assert w.call(dp_job.run_job, w.manager) == "failed"
    r = doc_rows(w)[0]
    assert r["state"] == "failed" and "ValueError" in r["reason"]
    assert r["usd"] == pytest.approx(0.2)


# --- jams (jam_harness) ----------------------------------------------------------

JAM_SPEC = SPEC_DOC + "\nSee `src/report.py`.\n"


def _team_only(data: dict) -> None:
    for key in ("sections", "tabs"):
        for s in data.get(key, []):
            for q in s.get("questions", []):
                q["audience"] = {"kind": "team", "label": "Backend"}


def test_jam_spec_published_gets_three_pages_and_a_draft_waits(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    _configure(w, flag=True, opted=True)
    w.start()
    try:
        assert _take_job(w)
        fake = model(w)
        fake.script = {"briefing": [_team_only], "spec": [_team_only]}
        jam = w.jam(title="Exports jam")

        def add(kind: str) -> Any:
            with w.core.tx():
                return jam_store.add_output_tx(
                    w.core, jam_id=jam, kind=kind, title=f"Exports {kind}",
                    slug=f"exports-{kind}", markdown=JAM_SPEC,
                )  # fmt: skip

        out = w.call(add, "spec")
        assert pump(w) == ["idle"] and doc_rows(w) == []  # (13) a draft: nothing

        def publish() -> None:
            with w.core.tx():
                jam_store.set_published_tx(
                    w.core, out.output_id, out.version, pr_url="https://x/pr/1",
                    branch="jam/exports", path=SPEC_PATH,
                )  # fmt: skip

        w.call(publish)
        assert pump(w)[-1] == "idle"
        rows = doc_rows(w)
        assert [(r["source_kind"], r["page"], r["state"]) for r in rows] == [
            ("jam", "briefing", "ready"), ("jam", "spec", "ready"),
            ("jam", "review", "ready"), ("jam", "questions", "skipped"),
        ]  # fmt: skip
        assert rows[3]["reason"] == dp_job.SKIP_NO_OUTSIDE
        assert fake.pages() == ["briefing", "spec", "review"]
        assert f"path: {SPEC_PATH}" in fake.calls[0]["prompt"]
        (text,) = notice_texts(w)
        assert text.startswith(
            'Pages for "Exports spec" (spec v1): briefing, spec, review.'
        )

        # a draft's Make pages (T8's request): queued, made, the request gone
        note = w.call(add, "note")

        def ask_make() -> None:
            with w.core.tx() as conn:
                handoff.request_make_tx(conn, f"jam:{note.output_id}:1", w.clock.now)

        w.call(ask_make)
        assert pump(w)[-1] == "idle"
        made = [r for r in doc_rows(w) if r["source_id"] == note.output_id]
        assert [(r["page"], r["state"]) for r in made] == [
            ("briefing", "ready"),
            ("questions", "ready"),
        ]
        assert w.call(handoff.make_requests, w.core.conn) == []
        w.record("jam", spec=facts_of(rows), note=facts_of(made))
        write_world_artifact(w, ARTIFACT, "jam")
    finally:
        w.stop()


def test_unwanted_jam_outputs_never_fill_the_window(tmp_path, monkeypatch):
    """I2: 60 published outputs of a kind that gets no pages, then one that
    does: the wanted one is queued (the window is filtered in SQL)."""
    w = JamWorld(tmp_path, monkeypatch)
    _configure(w, flag=True, opted=True, kinds=["spec"])
    w.start()
    try:
        assert _take_job(w)
        jam = w.jam(title="Many notes")

        def add_published(kind: str, n: int) -> list[Any]:
            out = []
            with w.core.tx():
                for i in range(n):
                    o = jam_store.add_output_tx(
                        w.core, jam_id=jam, kind=kind, title=f"{kind} {i}",
                        slug=f"{kind}-{i}", markdown=f"{JAM_SPEC}\n{i}\n",
                    )  # fmt: skip
                    jam_store.set_sent_tx(w.core, o.output_id, o.version)
                    out.append(o)
            return out

        w.call(add_published, "note", dp_sources.JAMS_MAX + 10)
        (spec,) = w.call(add_published, "spec", 1)
        docs, _ = w.call(dp_sources.new_docs, w.core, w.config)
        assert [d.source_id for d in docs] == [spec.output_id]
        w.call(dp_job.run_job, w.manager)
        assert {r["source_id"] for r in doc_rows(w)} == {spec.output_id}
    finally:
        w.stop()
