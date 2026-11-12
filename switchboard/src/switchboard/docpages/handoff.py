"""What the API and the export CLI (087 T8) share with the job (T7), kept in
Core's kv table beside the `doc_pages` rows (migration 52 has no column for
them, and T1 owns the migrations).

- `doc_pages.brief.<page_id>`: a questions brief's Markdown sha256 and the
  audience customer the scan spared. The job writes it with the page (T1's
  `file_sha256` covers `questions.html` only); the route checks the `.md`
  against it, and export re-runs the scan with the same customer.
- `doc_pages.make.<doc_id>`: the operator pressed **Make pages** for a doc
  version with no rows (a jam draft, a doc from before the flag was on). The
  job reads it as a source, enqueues the version's pages and clears it.

Also the rules for the export allowance and for the re-scan of what export
writes, so the API's `export` field and the CLI's refusal never disagree.
"""

import dataclasses
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

from switchboard.core.store import iso
from switchboard.docpages import leak_scan, render
from switchboard.docpages.store import DocPage

BRIEF_KEY = "doc_pages.brief."
MAKE_KEY = "doc_pages.make."
_SHA = re.compile(r"[0-9a-f]{64}")
DOC_ID = re.compile(
    r"(plan|jam):([A-Za-z0-9][A-Za-z0-9._-]{0,127}):([A-Za-z0-9][A-Za-z0-9._-]{0,63})"
)

REFUSE_STATE = "Export refuses this page: it is {state}, not ready."
REFUSE_WITHHELD = "Export refuses this page: it was held back ({kinds})."
REFUSE_FINDINGS = "Export refuses a questions brief with findings ({kinds})."
REFUSE_REPO_GONE = "Export refuses this page: the repo {repo} is not in repos.yaml."
REFUSE_REPO_OFF = "Export refuses this page: doc pages are off for the repo {repo}."
REFUSE_FLAG = "Doc pages are off (doc_pages.enabled is false)."


def _set_kv(
    conn: sqlite3.Connection, key: str, value: str | None, now: datetime
) -> None:
    if not conn.in_transaction:
        raise AssertionError("needs core.tx()")
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
        return
    conn.execute(
        "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key)"
        " DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, iso(now)),
    )


def _get_kv(conn: sqlite3.Connection, key: str) -> str | None:
    r = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return None if r is None else str(r["value"])


# --- the questions brief's Markdown --------------------------------------------


@dataclass(frozen=True)
class Brief:
    md_sha256: str
    audience_customer: str | None


def set_brief_tx(
    conn: sqlite3.Connection,
    page_id: str,
    *,
    md_sha256: str,
    audience_customer: str | None,
    now: datetime,
) -> None:
    """Record a written brief's `questions.md` sha256 and the customer its
    scan spared (the checked model's `audience.customer`). T7 calls it in the
    transaction that sets the page `ready`."""
    if not _SHA.fullmatch(md_sha256):
        raise ValueError("md_sha256 must be 64 hex")
    value = json.dumps({"md_sha256": md_sha256, "audience_customer": audience_customer})
    _set_kv(conn, BRIEF_KEY + page_id, value, now)


def brief(conn: sqlite3.Connection, page_id: str) -> Brief | None:
    raw = _get_kv(conn, BRIEF_KEY + page_id)
    if raw is None:
        return None
    try:
        d = json.loads(raw)
        sha, customer = d["md_sha256"], d.get("audience_customer")
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha):
        return None
    return Brief(sha, customer if isinstance(customer, str) else None)


# --- Make pages ------------------------------------------------------------------


def request_make_tx(conn: sqlite3.Connection, doc_id: str, now: datetime) -> None:
    if not DOC_ID.fullmatch(doc_id):
        raise ValueError(f"not a doc id: {doc_id[:80]!r}")
    _set_kv(conn, MAKE_KEY + doc_id, iso(now), now)


def make_requests(conn: sqlite3.Connection) -> list[str]:
    """The doc ids asked for, oldest first (T7 enqueues each, then clears)."""
    rows = conn.execute(
        "SELECT key FROM kv WHERE key >= ? AND key < ? ORDER BY value, key",
        (MAKE_KEY, MAKE_KEY[:-1] + chr(ord(".") + 1)),
    ).fetchall()
    out = [str(r["key"])[len(MAKE_KEY) :] for r in rows]
    return [d for d in out if DOC_ID.fullmatch(d)]


def clear_make_tx(conn: sqlite3.Connection, doc_id: str, now: datetime) -> None:
    _set_kv(conn, MAKE_KEY + doc_id, None, now)


SKIP_CAP = "the version's cap"  # R33: T7's reason for a cap skip


def requeueable(row: DocPage) -> bool:
    """A page `make` puts back: `failed`, or `skipped` by the version's cap.
    Never a "newer version" skip (R35), "no outside questions", or a
    `withheld` page (only a new doc version clears it, R30). A cap skip comes
    back only once `doc_pages.per_version_usd` is raised past the version's
    spend: `make` answers 429 until then (usd never goes down)."""
    if row.state == "failed":
        return True
    return row.state == "skipped" and "cap" in (row.reason or "").casefold()


def requeue_tx(conn: sqlite3.Connection, rows: Iterable[DocPage]) -> list[str]:
    """The `requeueable` pages back to `queued` with no attempts."""
    if not conn.in_transaction:
        raise AssertionError("requeue_tx needs core.tx()")
    out = []
    for r in rows:
        if requeueable(r):
            conn.execute(
                "UPDATE doc_pages SET state = 'queued', attempts = 0, reason = NULL"
                " WHERE id = ? AND state IN ('failed', 'skipped')",
                (r.id,),
            )
            out.append(r.id)
    return out


# --- export ----------------------------------------------------------------------


def finding_kinds(row: DocPage) -> list[str]:
    """The row's finding kinds, once each, in the scan's table order (a
    stored finding is `{kind, location, hard}`; only the kind is read)."""
    seen = {str(f.get("kind")) for f in row.findings if isinstance(f, Mapping)}
    known = [k for k in leak_scan.KINDS if k in seen]
    return known + sorted(seen - set(known))


def _kind_words(kinds: list[str]) -> str:
    return ", ".join(k.replace("_", " ") for k in kinds) or "no kinds recorded"


def export_refusal(row: DocPage) -> str | None:
    """Why export refuses the page as stored, or None (R36). The same rule
    gives the API's `export` allowance."""
    if row.state == "withheld":
        return REFUSE_WITHHELD.format(kinds=_kind_words(finding_kinds(row)))
    if row.state != "ready":
        return REFUSE_STATE.format(state=row.state)
    if row.page == "questions" and row.findings:
        return REFUSE_FINDINGS.format(kinds=_kind_words(finding_kinds(row)))
    return None


# The attributes that hold structure, not words; every other attribute value
# on an HTML element is read (title, aria-*, data-*, a header's `abbr`, a
# link's `href`, `name`, ...). Inside an SVG only `name` and `aria-label` are
# words (its text is element data); the rest is geometry and paint.
_STRUCTURE_ATTRS = frozenset(
    [
        "style",
        "class",
        "id",
        "dir",
        "lang",
        "role",
        "tabindex",
        "hidden",
        "colspan",
        "rowspan",
        "scope",
        "headers",
        "start",
        "reversed",
        "type",
        "open",
        "charset",
        "content",
        "http-equiv",
    ]
)


class _Text(HTMLParser):
    """A page's text: what a reader sees and what its attributes carry
    (Core's CSS left out)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._style = 0
        self._svg = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        self._style += tag == "style"
        self._svg += tag == "svg"
        for name, value in attrs:
            if not value:
                continue
            if self._svg > 0:
                read = name in ("name", "aria-label")
            else:
                read = name not in _STRUCTURE_ATTRS
            if read:
                self.out.append(value)

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        self._style -= tag == "style"
        self._svg -= tag == "svg"

    def handle_data(self, data: str) -> None:
        if self._style <= 0 and data.strip():
            self.out.append(data.strip())


def _without_share(text: str, page_id: str) -> str:
    """Core's share footer names the page id and the export command: Core's
    words, not the brief's (a `dp_` id and a `--out` path read as an id and
    a code term)."""
    for line in (render.SHARE, render.SHARE_CMD, render.SHARE_REFUSED):
        text = text.replace(line.format(page_id=page_id), "")
    return text


def rescan(
    row: DocPage,
    html: bytes,
    md: bytes | None,
    *,
    repo: Any,
    hosts: Iterable[str],
    audience_customer: str | None,
) -> list[leak_scan.Finding]:
    """The scan again over the bytes export writes, with today's config
    (a deny term or customer added since the page was made counts). A
    questions brief gets every R29 row over its Markdown and its page text;
    the other pages the `secret` rows (R30). Kind and location only."""
    text = _Text()
    text.feed(html.decode("utf-8", errors="replace"))
    text.close()
    page_text = _without_share("\n".join(text.out), row.id)
    hosts = set(hosts)
    if row.page != "questions":
        return _placed(leak_scan.scan_team({}, page_text), f"{row.page}.html text")
    out = _placed(
        leak_scan.scan_brief(
            {}, page_text, repo=repo, hosts=hosts, audience_customer=audience_customer
        ),
        "questions.html text",
    )
    if md is not None:
        md_text = _without_share(md.decode("utf-8", errors="replace"), row.id)
        out += _placed(
            leak_scan.scan_brief(
                {}, md_text, repo=repo, hosts=hosts, audience_customer=audience_customer
            ),
            "questions.md",
        )
    return out


def _placed(found: list[leak_scan.Finding], name: str) -> list[leak_scan.Finding]:
    """The scan names a place in the text it was given `markdown`: say which
    file (the page's text lines, or the brief's Markdown lines)."""
    return [
        dataclasses.replace(f, location=f.location.replace("markdown", name, 1))
        for f in found
    ]
