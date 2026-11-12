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
import copy  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
from collections.abc import Callable  # noqa: E402
from typing import Any  # noqa: E402

import yaml  # noqa: E402

from switchboard.core.model_call import ModelResult, NoAccount  # noqa: E402
from switchboard.docpages import job as dp_job  # noqa: E402
from switchboard.docpages import render as dp_render  # noqa: E402
from switchboard.docpages import sources as dp_sources  # noqa: E402
from switchboard.jams import store as jam_store  # noqa: E402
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


def reply_for(page: str, prompt: str, mutate: Callable[[dict], Any] | None = None) -> str:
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

    async def ask(self, prompt: str, *, system: str, model: str | None, **kw: Any) -> Any:
        m = _PAGE_OF.search(prompt.splitlines()[0])
        page = m.group(1) if m else "?"
        self.calls.append(
            {"page": page, "prompt": prompt, "system": system, "model": model, "kw": kw}
        )
        steps = self.script.get(page) or []
        step = steps.pop(0) if steps else None
        if isinstance(step, BaseException):
            raise step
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
        if got in ("idle", "paused"):
            return out
    raise AssertionError(f"the job did not settle: {out}")


def ask_plan(w: ComposeWorld, t: str, agent: str, text: str, *, commit: bool = True) -> None:
    if commit:
        w.agents.commit(agent, {SPEC_PATH: SPEC_DOC, "src/report.py": REPORT_PY})
        w.agents.commit_plan(agent, PLAN_PATH, text)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[("request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"})],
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


def doc_rows(w: Any) -> list[dict]:
    return w.rows(
        "SELECT id, source_kind, source_id, version, doc_kind, page, state, reason,"
        " findings, attempts, usd, file_sha256 FROM doc_pages ORDER BY rowid"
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
        for r in w.rows(
            "SELECT text FROM messages WHERE kind = 'notice' AND text LIKE 'Pages for%'"
            " ORDER BY rowid"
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
    files = {}
    for r in rows:
        html = read_page(w, r["id"]).decode()
        assert html.startswith("<!doctype html>") or html.startswith("<!DOCTYPE html>")
        assert "<script" not in html.lower()
        page_json = json.loads(read_page(w, r["id"], f"{r['page']}.json"))
        assert page_json["meta"]["base_sha"] == commit
        files[r["page"]] = sorted(
            p.name for p in store.page_dir(w.core.conn, w.config.settings.doc_pages_dir,
                                           _row(w, r["id"])).iterdir()
        )  # fmt: skip
    md = read_page(w, rows[3]["id"], "questions.md").decode()
    assert md.startswith("# ") and "call:" in md.splitlines()[0]
    assert dp_render.NOT_DRAWN not in read_page(w, rows[2]["id"]).decode()
    renderer = w.manager.doc_pages_renderer
    assert ("erDiagram", 1) in renderer.calls or renderer.calls  # figures drawn
    w.record("3 the files", files=files)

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
