"""The `doc_pages` job (087 T7; spec §1, §5 R25, §7, R2-R6, R10, R30, R33-R35).

Every 30 s, one run of :func:`run_job`:

1. **Find.** `sources.new_docs` reads the `task.plan_saved` events after the
   kv cursor and the published or sent jam output versions with no rows.
   Each doc is enqueued (:func:`enqueue_doc`): its pages per R5, the
   questions brief last (it reads the questions the others asked). A doc
   whose bytes equal an earlier version's of the same source, made or in
   flight, gets no rows (R2). A new version cancels the older versions'
   queued pages (R35).
2. **Take one page** (concurrency 1). The repo's opt-in is checked now (R6),
   then the caps (R33): over the version's cap the version's remaining pages
   are `skipped`; over the day's cap the page waits ("waiting: today's
   cap"). No account (`NoAccount`) waits too, with no attempt counted.
3. **Call.** One tool-less `agent_sessions.short_call` (kind `doc_pages`)
   through the bound `ModelClient`, no tools (R8). The system prompt is the
   Diagrammer persona's instructions (seed key `diagrammer`; archived or
   missing pauses the job, kv `doc_pages.paused`) then Core's contract. The
   reply is read by `contract.read`; a refused reply gets one retry with its
   reasons. A timeout or an error counts as an attempt; two make it `failed`
   (R34).
4. **Make.** `contract.stamp`, the figures (`render.draw`), the scan (R30:
   the brief's outside scan, the other pages' secret rows; any exception in
   the scan withholds), the page (`render.render`, the brief's Markdown too),
   written 0600 under `doc_pages_dir`, then the row is `ready`. A withheld
   page writes nothing.
5. **Notice.** When every page of a version has settled, and no newer
   version of the source exists, one Core notice (R25), deduped by kv
   `doc_pages.noticed.<doc_id>`.

Beside each `<page>.html` the job keeps the checked page as `<page>.json`
(the brief reads the other pages' questions from it), its sha256 in kv
`doc_pages.sha256.<page_id>.<page>.json`; a brief's `questions.md` sha256 and
audience customer go to T8's `handoff.set_brief_tx` (the route and export
read them). The row's `file_sha256` covers the `.html`. **Make pages** (T8's
`handoff.make_requests`) is read as a third source each run.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from switchboard.config import repo_doc_pages
from switchboard.core import agent_sessions
from switchboard.core.model_call import ModelClient, NoAccount
from switchboard.core.service import Core
from switchboard.docpages import (
    contract,
    handoff,
    leak_scan,
    mermaid,
    prompt,
    render,
    sources,
    store,
)
from switchboard.prwatch import notices

log = logging.getLogger(__name__)

JOB = "doc_pages"
EVERY = timedelta(seconds=30)
SEED_KEY = "diagrammer"
PAUSED_KEY = "doc_pages.paused"
NOTICED_KEY = "doc_pages.noticed."
SHA_KEY = "doc_pages.sha256."
ATTEMPTS_MAX = 2  # R34
INFLIGHT_KEY = "doc_pages.inflight."  # a call's estimate while it runs
UNMETERED_KEY = "doc_pages.unmetered."  # the day's estimates of unbilled calls
NOTICE_SCAN = 20  # recent versions checked for a missed notice each run
REASONS_KEPT = 12
REASON_MAX = 2000
OWNER = "Operator"
SETTLED = ("ready", "failed", "skipped", "withheld")
LIVE = ("queued", "running", "ready")
OUTSIDE = ("product", "customer", "partner")

# R5: the pages of each doc kind, in R35's order (the brief is only made when
# the others asked an outside question: R27)
PAGES_FOR = {
    "spec": ("briefing", "spec", "review", "questions"),
    "plan": ("briefing", "review", "questions"),
    "note": ("briefing", "questions"),
    "roadmap": ("briefing", "questions"),
}

# Core's words (R25, R33, R35)
WAIT_DAY = "waiting: today's cap"
WAIT_ACCOUNT = "waiting: no Claude account is free"
SKIP_VERSION_CAP = handoff.SKIP_CAP  # T8's make requeues these
SKIP_NEWER = "a newer version"
SKIP_NO_OUTSIDE = "no outside questions"
SKIP_OPTED_OUT = "the repo is not opted in"
RESTARTS = "the daemon stopped during its call {n} times: not tried again"
PAUSED_ARCHIVED = (
    "the Diagrammer persona is archived: doc pages wait until it is restored"
)
PAUSED_MISSING = "the Diagrammer persona is missing: doc pages wait"


def sha_key(page_id: str, name: str) -> str:
    return f"{SHA_KEY}{page_id}.{name}"


def stored_sha(core: Core, page_id: str, name: str) -> str | None:
    """The sha256 of a page's side file (`questions.md`, `<page>.json`)."""
    return core.get_kv(sha_key(page_id, name))


# --- start and enqueue -----------------------------------------------------------


def recover(core: Core) -> None:
    """At start: a page left `running` by a stopped daemon is queued again.
    Its attempt stays counted (make_page fails it past ATTEMPTS_MAX), and the
    call it was in is billed as an estimate, on the row and on the day (the
    session recorded no cost). The cursor starts at the newest event the
    first time (sources.init_cursor)."""
    sources.init_cursor(core)
    now = core.clock()
    running = core.conn.execute(
        "SELECT id FROM doc_pages WHERE state = 'running'"
    ).fetchall()
    for r in running:
        pid = str(r["id"])
        est = _inflight(core, pid)
        with core.tx() as conn:
            conn.execute(
                "UPDATE doc_pages SET state = 'queued', usd = usd + ? WHERE id = ?",
                (est, pid),
            )
            core.set_kv_tx(INFLIGHT_KEY + pid, None)
            if est:
                _add_unmetered_tx(core, now, est)


# --- what calls cost when nothing reported it (I1, M1) ---------------------------


def _inflight(core: Core, page_id: str) -> float:
    try:
        return float(core.get_kv(INFLIGHT_KEY + page_id) or 0.0)
    except ValueError:
        return 0.0


def _unmetered_key(now: datetime) -> str:
    return UNMETERED_KEY + now.astimezone(UTC).strftime("%Y-%m-%d")


def _add_unmetered_tx(core: Core, now: datetime, usd: float) -> None:
    key = _unmetered_key(now)
    try:
        had = float(core.get_kv(key) or 0.0)
    except ValueError:
        had = 0.0
    core.set_kv_tx(key, repr(had + usd))


def day_spend(core: Core, now: datetime) -> float:
    """The day's doc-page spend: the sessions' cost (`store.day_usd`) plus
    the estimates of calls that failed or were cut by a stop, which recorded
    none (R33)."""
    try:
        extra = float(core.get_kv(_unmetered_key(now)) or 0.0)
    except ValueError:
        extra = 0.0
    return store.day_usd(core.conn, now) + extra


def pages_for(doc_kind: str) -> tuple[str, ...]:
    return PAGES_FOR.get(doc_kind, ())


def enqueue_doc(
    core: Core, doc: sources.Doc, now: datetime, *, asked: bool = False
) -> list[str]:
    """Queue the doc's pages (R5); the ids made, [] when the doc reuses an
    earlier version's pages (R2: the same bytes, made or in flight) or its
    rows exist. The older versions' queued pages become `skipped` (R35)."""
    pages = pages_for(doc.doc_kind)
    if not pages:
        return []
    made: list[str] = []
    with core.tx() as conn:
        same = conn.execute(
            "SELECT 1 FROM doc_pages WHERE source_kind = ? AND source_id = ?"
            " AND version != ? AND doc_sha256 = ? AND state IN (?, ?, ?) LIMIT 1",
            (doc.source_kind, doc.source_id, doc.version, doc.doc_sha256, *LIVE),
        ).fetchone()
        if same is not None and not asked:  # Make pages is the operator's ask
            log.info("doc pages: %s has the bytes of an earlier version", doc.doc_id)
            return []
        for page in pages:
            pid, created = store.enqueue_tx(
                conn, source_kind=doc.source_kind, source_id=doc.source_id,
                version=doc.version, doc_kind=doc.doc_kind, repo=doc.repo,
                base_sha=doc.base_sha, doc_sha256=doc.doc_sha256, title=doc.title,
                page=page, now=now,
            )  # fmt: skip
            if created:
                made.append(pid)
        if made:
            conn.execute(
                "UPDATE doc_pages SET state = 'skipped', reason = ? WHERE"
                " source_kind = ? AND source_id = ? AND version != ?"
                " AND state = 'queued'",
                (SKIP_NEWER, doc.source_kind, doc.source_id, doc.version),
            )
    return made


# --- bound boundaries ------------------------------------------------------------

_UNSET = object()


def _client(manager: Any) -> Any:
    client = getattr(manager, "doc_pages_model", None)
    if client is None:
        client = ModelClient(manager.core, manager.config)
        manager.doc_pages_model = client
    return client


def _renderer(manager: Any) -> Any:
    r = getattr(manager, "doc_pages_renderer", _UNSET)
    if r is _UNSET:
        r = mermaid.for_settings(manager.config.settings)
        manager.doc_pages_renderer = r
    return r


def _persona(core: Core) -> tuple[Any | None, str | None]:
    """(persona row, None), or (None, why the job pauses)."""
    row = core.conn.execute(
        "SELECT * FROM personas WHERE seed_key = ? ORDER BY rowid LIMIT 1", (SEED_KEY,)
    ).fetchone()
    if row is None:
        return None, PAUSED_MISSING
    if row["archived"]:
        return None, PAUSED_ARCHIVED
    return row, None


# --- state helpers ---------------------------------------------------------------


def _requeue(core: Core, page_id: str, reason: str, *, usd: float = 0.0) -> None:
    """Back to `queued` without counting the attempt (a wait, not a try)."""
    with core.tx() as conn:
        store.set_state_tx(conn, page_id, "queued", reason=reason, usd_add=usd)
        conn.execute(
            "UPDATE doc_pages SET attempts = MAX(attempts - 1, 0) WHERE id = ?",
            (page_id,),
        )


def _settle(
    core: Core,
    page_id: str,
    state: str,
    reason: str | None = None,
    *,
    usd: float = 0.0,
    findings: list[dict[str, Any]] | None = None,
) -> None:
    with core.tx() as conn:
        store.set_state_tx(
            conn, page_id, state, reason=reason, usd_add=usd, findings=findings
        )


def _reasons(reasons: list[str]) -> str:
    shown = [r.replace("\n", " ")[:300] for r in reasons[:REASONS_KEPT]]
    more = len(reasons) - len(shown)
    text = "; ".join(shown) + (f"; and {more} more" if more > 0 else "")
    return text[:REASON_MAX]


def _findings(found: list[leak_scan.Finding]) -> list[dict[str, Any]]:
    """Kind, location and class only: never the matched text (R29)."""
    return [{"kind": f.kind, "location": f.location, "hard": f.hard} for f in found]


def scanned_md(md: str, page_id: str) -> str:
    """The brief's Markdown as the outside scan reads it: without Core's own
    share lines, whose page id and command would otherwise be a soft finding
    on every brief. The same cut as export's re-scan (`handoff.rescan`)."""
    return handoff._without_share(md, page_id)


def _estimate(prompt_chars: int, reply_chars: int) -> float:
    """A call's cost when the SDK reported none (the labeller's precedent):
    ~4 characters a token, $3 per million in and $15 per million out."""
    return prompt_chars / 4 * 3e-6 + reply_chars / 4 * 15e-6


# --- the questions the other pages asked ----------------------------------------


def _page_json(core: Core, root: Path, row: store.DocPage) -> dict[str, Any] | None:
    """A ready page's checked JSON, re-hashed (None: none kept, or changed)."""
    sha = stored_sha(core, row.id, f"{row.page}.json")
    if sha is None:
        return None
    try:
        data = store.read_verified(core.conn, root, row, f"{row.page}.json", sha256=sha)
        out = json.loads(data)
    except (store.Unverified, ValueError):
        return None
    return out if isinstance(out, dict) else None


def _questions_in(node: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if isinstance(node, dict):
        for q in node.get("questions") or ():
            if isinstance(q, dict) and isinstance(q.get("audience"), dict):
                out.append(q)
        for v in node.values():
            if isinstance(v, (dict, list)):
                out.extend(_questions_in(v))
    elif isinstance(node, list):
        for v in node:
            out.extend(_questions_in(v))
    return out


def outside_questions(
    core: Core, root: Path, row: store.DocPage
) -> list[dict[str, Any]]:
    """The questions with an outside audience (R27) the doc's ready pages
    asked, first appearance by id."""
    seen: dict[str, dict[str, Any]] = {}
    for sib in store.siblings(core.conn, row):
        if sib.page == "questions" or sib.state != "ready":
            continue
        data = _page_json(core, root, sib)
        for q in _questions_in(data or {}):
            if q["audience"].get("kind") in OUTSIDE and str(q.get("id")) not in seen:
                seen[str(q.get("id"))] = q
    return list(seen.values())


# --- one page --------------------------------------------------------------------


async def _call(
    manager: Any, row: store.DocPage, *, system: str, text: str, model: str, alias: str
) -> Any:
    settings = manager.config.settings.doc_pages
    client = _client(manager)
    task_id = row.source_id if row.source_kind == "plan" else None
    est = _estimate(len(system) + len(text), 0)
    async with asyncio.timeout(settings.timeout_s + 30):
        return await agent_sessions.short_call(
            manager.core, kind="doc_pages",
            label=f"Doc pages: {row.page} of {row.title}"[:200], prompt=text,
            # R8: tool-less; the client's own call passes no tools at all
            call=lambda: client.ask(
                text, system=system, model=model, max_tokens=settings.max_tokens,
                timeout_s=float(settings.timeout_s),
            ),
            text_of=lambda r: r.text,
            cost_of=lambda r: r.usage_usd or est + _estimate(0, len(r.text)),
            usage_of=lambda r: getattr(r, "usage", None),
            task_id=task_id, repo=row.repo, account=alias, model=model,
        )  # fmt: skip


def _facts(
    row: store.DocPage,
    doc: sources.Doc,
    text: sources.DocText,
    question_ids: frozenset[str],
) -> contract.DocFacts:
    headings: frozenset[str] = frozenset()
    for _path, body in text.parts:
        headings |= contract.anchors_of(body)  # spec + plan: both docs' anchors
    return contract.DocFacts(
        base_sha=row.base_sha,
        doc_path=doc.spec_path or doc.doc_path,
        headings=headings,
        version=row.version,
        made_at=doc.made_at,
        question_ids=question_ids,
    )


def _over_version_cap(core: Core, row: store.DocPage, cap: float) -> bool:
    return store.version_usd(core.conn, row) >= cap


def _skip_version(core: Core, row: store.DocPage, usd: float = 0.0) -> None:
    with core.tx() as conn:
        store.set_state_tx(
            conn, row.id, "skipped", reason=SKIP_VERSION_CAP, usd_add=usd
        )
        conn.execute(
            "UPDATE doc_pages SET state = 'skipped', reason = ? WHERE source_kind = ?"
            " AND source_id = ? AND version = ? AND state = 'queued'",
            (SKIP_VERSION_CAP, row.source_kind, row.source_id, row.version),
        )


async def make_page(
    manager: Any, row: store.DocPage, persona: Any, now: datetime
) -> str:
    """Make one taken (`running`) page; returns what happened, in a word."""
    core, config = manager.core, manager.config
    s = config.settings.doc_pages
    if row.attempts > ATTEMPTS_MAX:  # stops mid-call: never re-billed forever
        _settle(core, row.id, "failed", RESTARTS.format(n=row.attempts - 1))
        return "failed"
    if not repo_doc_pages(config, row.repo):  # R6: checked when taken
        _settle(core, row.id, "skipped", SKIP_OPTED_OUT)
        return "skipped"
    if _over_version_cap(core, row, s.per_version_usd):
        _skip_version(core, row)
        return "skipped"
    if day_spend(core, now) >= s.daily_usd:
        _requeue(core, row.id, WAIT_DAY)
        return "waiting"
    alias = _client(manager).account()
    if alias is None:
        _requeue(core, row.id, WAIT_ACCOUNT)
        return "waiting"
    doc = await sources.doc_of_row(core, config, row)
    try:
        repo = config.repo(row.repo)
    except KeyError:
        repo = None
    if doc is None or repo is None:
        _settle(core, row.id, "failed", "the doc's source or repo is gone")
        return "failed"
    try:
        text = await asyncio.to_thread(sources.read_doc, repo, doc)
        files = await asyncio.to_thread(sources.doc_files, repo, doc, text)
    except Exception as exc:
        _settle(
            core, row.id, "failed", f"the doc could not be read ({type(exc).__name__})"
        )
        return "failed"

    prior: list[dict[str, Any]] = []
    customer: str | None = None
    if row.page == "questions":
        prior = outside_questions(core, config.settings.doc_pages_dir, row)
        if not prior:
            _settle(core, row.id, "skipped", SKIP_NO_OUTSIDE)
            return "skipped"
        customer = next(
            (str(q["audience"].get("label") or "") or None for q in prior
             if q["audience"].get("kind") == "customer"),
            None,
        )  # fmt: skip
    facts = _facts(row, doc, text, frozenset(str(q.get("id")) for q in prior))
    system, ask = prompt.build(
        row.page, prompt.SourceDoc(facts, doc.doc_kind, text.parts), files, prior,
        instructions=str(persona["instructions"] or ""), customer=customer,
    )  # fmt: skip
    model = str(persona["model"] or s.model)

    usd = 0.0
    reasons: list[str] = []
    page = None
    for n in (1, 2):
        body = ask if n == 1 else f"{ask}\n\n{prompt.retry_text(reasons)}"
        if n == 2 and store.version_usd(core.conn, row) + usd >= s.per_version_usd:
            _skip_version(core, row, usd)
            return "skipped"
        if n == 2 and day_spend(core, now) >= s.daily_usd:  # M2: before the retry
            _requeue(core, row.id, WAIT_DAY, usd=usd)
            return "waiting"
        # the worst case of this call, kept while it runs: a stop mid-call
        # bills it at the next start (recover)
        worst = _estimate(len(system) + len(body), s.max_tokens * 4)
        core.set_kv(INFLIGHT_KEY + row.id, repr(worst))
        try:
            result = await _call(manager, row, system=system, text=body, model=model,
                                 alias=alias)  # fmt: skip
        except NoAccount:
            core.set_kv(INFLIGHT_KEY + row.id, None)
            _requeue(core, row.id, WAIT_ACCOUNT, usd=usd)
            return "waiting"
        except Exception as exc:  # a timeout or an error: an attempt (R34)
            core.set_kv(INFLIGHT_KEY + row.id, None)
            usd += worst  # unreported: billed at max_tokens out (M1)
            with core.tx():
                _add_unmetered_tx(core, now, worst)
            why = type(exc).__name__
            log.warning("doc pages: %s call failed: %s", row.id, why)
            if row.attempts >= ATTEMPTS_MAX:
                _settle(
                    core, row.id, "failed", f"the model call failed ({why})", usd=usd
                )
                return "failed"
            with core.tx() as conn:
                store.set_state_tx(conn, row.id, "queued", reason=f"retrying: {why}",
                                   usd_add=usd)  # fmt: skip
            return "retry"
        core.set_kv(INFLIGHT_KEY + row.id, None)
        usd += float(result.usage_usd or 0.0) or (
            _estimate(len(system) + len(body), len(result.text))
        )
        page, reasons = contract.read(result.text, facts)
        if page is not None:
            break
    if page is None:
        _settle(core, row.id, "failed", _reasons(reasons), usd=usd)
        return "failed"
    try:
        page = contract.stamp(page, facts, owner=OWNER)
        return await _finish(manager, row, page, facts, repo, customer, usd, now)
    except Exception as exc:  # M6: the call's cost stays on the row
        log.exception("doc pages: %s could not be made", row.id)
        current = store.get(core.conn, row.id)
        if current is not None and current.state == "running":
            why = f"Core could not make the page ({type(exc).__name__})"
            _settle(core, row.id, "failed", why, usd=usd)
        return "failed"


async def _finish(
    manager: Any,
    row: store.DocPage,
    page: Any,
    facts: contract.DocFacts,
    repo: Any,
    customer: str | None,
    usd: float,
    now: datetime,
) -> str:
    """Scan, render, write, set the state (R30)."""
    core, config = manager.core, manager.config
    md: str | None = None
    banner: str | None = None
    kept: list[dict[str, Any]] = []
    try:
        if row.page == "questions":
            md = render.render_md(page, facts, page_id=row.id)
            hosts = leak_scan.brief_hosts(
                config.settings.web_base_url, repo.egress.hosts
            )
            found = leak_scan.scan_brief(
                page, scanned_md(md, row.id), repo=repo.doc_pages, hosts=hosts,
                # M4: Core's customer, never the one the model wrote
                audience_customer=customer,
            )  # fmt: skip
        else:
            found = leak_scan.scan_team(page)  # the secret rows: all hard
    except Exception as exc:  # fail closed: the page is held back
        log.warning(
            "doc pages: %s scan raised %s; held back", row.id, type(exc).__name__
        )
        found = [leak_scan.Finding("scan_error", "page", True)]
    if row.page != "questions" and found:
        _settle(core, row.id, "withheld", "held back: secret", usd=usd,
                findings=_findings(found))  # fmt: skip
        return "withheld"
    if found and leak_scan.withheld(found):
        # a withheld brief lists its hard findings: they are why (spec E2E)
        found = [f for f in found if f.hard]
        kinds = sorted({f.kind for f in found})
        _settle(core, row.id, "withheld", "held back: " + ", ".join(kinds), usd=usd,
                findings=_findings(found))  # fmt: skip
        return "withheld"
    if found:
        banner = leak_scan.banner(found)
        kept = _findings(found)

    renderer = _renderer(manager)
    figures = await render.draw(page, renderer)
    siblings = [
        s.page
        for s in store.siblings(core.conn, row)
        if s.id != row.id and s.state in LIVE
    ]
    try:
        html = render.render(
            page, facts, figures, banner, page_id=row.id, siblings=siblings,
            not_drawn=render.NO_BROWSER if renderer is None else render.NOT_DRAWN,
        )  # fmt: skip
    except render.Refused as exc:
        _settle(core, row.id, "failed", "the page failed the sanitiser: "
                + _reasons(list(exc.reasons)), usd=usd)  # fmt: skip
        return "failed"
    root = config.settings.doc_pages_dir
    try:
        sha = store.write_page_for(
            core.conn, root, row, f"{row.page}.html", html.encode()
        )
        side = {
            f"{row.page}.json": store.write_page_for(
                core.conn, root, row, f"{row.page}.json",
                page.model_dump_json(by_alias=True).encode(),
            )
        }  # fmt: skip
        md_sha = None
        if md is not None:
            md_sha = store.write_page_for(
                core.conn, root, row, "questions.md", md.encode()
            )
    except (OSError, ValueError, store.Unverified) as exc:
        why = f"the page was not written ({type(exc).__name__})"
        _settle(core, row.id, "failed", why, usd=usd)
        return "failed"
    with core.tx() as conn:
        for name, digest in side.items():
            core.set_kv_tx(sha_key(row.id, name), digest)
        if md_sha is not None:  # T8's route and export read the brief's .md by it
            handoff.set_brief_tx(
                conn, row.id, md_sha256=md_sha,
                audience_customer=customer, now=now,
            )  # fmt: skip
        store.set_state_tx(
            conn, row.id, "ready", usd_add=usd, file_sha256=sha, findings=kept, now=now
        )
    return "ready"


# --- the notice (R25) ------------------------------------------------------------


def _plan_n(core: Core, task_id: str, version: str) -> int | None:
    n = 0
    for ev in core.events_for("task", task_id):
        if ev.get("kind") != sources.EVENT_KIND:
            continue
        n += 1
        name = str(ev.get("path") or "").rsplit("/", 1)[-1]
        if sources.version_of_copy(name) == version:
            return n
    return None


# 087 T9
def version_label(core: Core, first: store.DocPage) -> str:
    """The notice's version words ("plan v2", "spec v3"), for the web UI."""
    if first.source_kind == "plan":
        n = _plan_n(core, first.source_id, first.version)
        return f"plan v{n}" if n else "plan"
    return f"{first.doc_kind} v{first.version}"


# end 087 T9


def _brief_audience(core: Core, root: Path, row: store.DocPage) -> str | None:
    data = _page_json(core, root, row)
    aud = (data or {}).get("audience")
    return str(aud.get("kind")) if isinstance(aud, dict) and aud.get("kind") else None


def notice_text(core: Core, config: Any, pages: list[store.DocPage]) -> str:
    """Core's words (R25): the title, the version, the ready pages, the
    link, and a line when a page failed or the brief was held back."""
    first = pages[0]
    if first.source_kind == "plan":
        n = _plan_n(core, first.source_id, first.version)
        label = f"plan v{n}" if n else "plan"
    else:
        label = f"{first.doc_kind} v{first.version}"
    names = []
    for p in pages:
        if p.state != "ready":
            continue
        if p.page == "questions":
            who = _brief_audience(core, config.settings.doc_pages_dir, p)
            names.append(f"questions for {who}" if who else "questions")
        else:
            names.append(p.page)
    text = (
        f'Pages for "{first.title}" ({label}): {", ".join(names) or "none ready"}. '
        f"{config.settings.base_url}/app/docs/{first.doc_id}"
    )
    failed = sum(p.state == "failed" for p in pages)
    if failed:
        text += f"\n{failed} page{'s' if failed > 1 else ''} failed"
    for p in pages:
        if p.page == "questions" and p.state == "withheld":
            n_f = len(p.findings)
            text += (
                f"\nquestions brief held back ({n_f} finding{'s' if n_f != 1 else ''})"
            )
    return text


def maybe_notice(core: Core, config: Any, row: store.DocPage) -> bool:
    """Post the version's one notice when all its pages have settled, no
    newer version of the source exists, and the repo is opted in (R25)."""
    pages = store.siblings(core.conn, row)
    if not pages or any(p.state not in SETTLED for p in pages):
        return False
    key = NOTICED_KEY + row.doc_id
    if core.get_kv(key) is not None:
        return False
    newer = core.conn.execute(
        "SELECT 1 FROM doc_pages WHERE source_kind = ? AND source_id = ? AND"
        " version != ? AND rowid > (SELECT MAX(rowid) FROM doc_pages WHERE"
        " source_kind = ? AND source_id = ? AND version = ?) LIMIT 1",
        (row.source_kind, row.source_id, row.version) * 2,
    ).fetchone()
    if newer is not None or not repo_doc_pages(config, row.repo):
        return False
    text = notice_text(core, config, pages)
    with core.tx():
        if core.get_kv(key) is not None:
            return False
        core.set_kv_tx(key, core.now())
        message_id = notices.record_notice_tx(core, text)
    notices.post(core, message_id)
    return True


def _catch_up_notices(core: Core, config: Any) -> None:
    rows = core.conn.execute(
        "SELECT id FROM doc_pages d WHERE rowid = (SELECT MAX(rowid) FROM doc_pages"
        " e WHERE e.source_kind = d.source_kind AND e.source_id = d.source_id AND"
        " e.version = d.version) ORDER BY rowid DESC LIMIT ?",
        (NOTICE_SCAN,),
    ).fetchall()
    for r in rows:
        page = store.get(core.conn, str(r["id"]))
        if page is not None and core.get_kv(NOTICED_KEY + page.doc_id) is None:
            try:
                maybe_notice(core, config, page)
            except Exception:
                log.exception("doc pages: the notice of %s failed", page.doc_id)


# --- the run ---------------------------------------------------------------------


async def _make_requests(core: Core, config: Any, now: datetime) -> None:
    """T8's Make pages for a doc version with no rows: enqueue it (R5, and
    R6 still applies), then clear the request."""
    for doc_id in handoff.make_requests(core.conn):
        m = handoff.DOC_ID.fullmatch(doc_id)
        doc = None
        if m is not None:
            ref = SimpleNamespace(
                source_kind=m.group(1), source_id=m.group(2), version=m.group(3)
            )
            try:
                doc = await sources.doc_of_row(core, config, ref)
            except Exception:
                log.exception("doc pages: Make pages for %s failed", doc_id)
        if doc is not None and sources.wanted(config, doc):
            enqueue_doc(core, doc, now, asked=True)
        else:
            log.info("doc pages: Make pages for %s: nothing to make", doc_id)
        with core.tx() as conn:
            handoff.clear_make_tx(conn, doc_id, now)


async def run_job(manager: Any, now: datetime | None = None) -> str:
    """One run: find and enqueue, catch up on notices, make one page.
    Returns what it did in a word (tests and logs): `paused`, `idle`,
    `ready`, `failed`, `skipped`, `withheld`, `waiting` or `retry`."""
    core, config = manager.core, manager.config
    now = now or core.clock()
    sources.init_cursor(core)
    docs, cursor = await sources.new_docs(core, config)
    for doc in docs:
        try:
            made = enqueue_doc(core, doc, now)
            if not made and doc.source_kind == "jam":
                sources.mark_jam_seen(core, doc)
        except Exception:
            if doc.source_kind == "jam":
                sources.mark_jam_seen(core, doc)
            log.exception(
                "doc pages: %s not queued: doc lost (use Make pages)", doc.doc_id
            )
    core.set_kv(sources.CURSOR_KEY, str(cursor))
    await _make_requests(core, config, now)
    _catch_up_notices(core, config)
    persona, paused = _persona(core)
    if core.get_kv(PAUSED_KEY) != paused:
        core.set_kv(PAUSED_KEY, paused)
    if persona is None:
        return "paused"
    with core.tx() as conn:
        row = store.take_next(conn)
    if row is None:
        return "idle"
    try:
        outcome = await make_page(manager, row, persona, now)
    except Exception as exc:
        log.exception("doc pages: %s failed", row.id)
        current = store.get(core.conn, row.id)
        if current is not None and current.state == "running":
            _settle(
                core,
                row.id,
                "failed",
                f"Core could not make the page ({type(exc).__name__})",
            )
        outcome = "failed"
    current = store.get(core.conn, row.id)
    if current is not None:
        maybe_notice(core, config, current)
    return outcome
