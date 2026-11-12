"""081: the CI watcher's pure tables (spec 2026-11-12-081 D3, D4).

`gh pr checks` rows become check rows: the base name the repo's lists match
on, the kind the link says (CC's measured shapes), ignored, hold, approved.
`verdict` says what the non-ignored rows add up to. Nothing here reads or
writes anything.

Link shapes (control-center ci/links.ts, measured on jo-loans):
- `https://circleci.com/workflow-run/<uuid>`: an approval hold (or a no-op
  job of the same shape: the description tells them apart);
- `https://app.circleci.com/workflow/<uuid>`: a workflow rollup;
- `https://circleci.com/gh/<owner>/<repo>/<job-number>`: a CircleCI job;
- `https://github.com/<owner>/<repo>/actions/runs/<run>/job/<job>`: an Action.
"""

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

Kind = Literal["action", "job", "rollup", "hold", "other"]
Verdict = Literal["green", "red", "pending", "none"]

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_WORKFLOW_RUN = re.compile(rf"^https://circleci\.com/workflow-run/({_UUID})", re.I)
_APP_WORKFLOW = re.compile(rf"^https://app\.circleci\.com/workflow/({_UUID})", re.I)
_JOB = re.compile(
    r"^https://circleci\.com/gh/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(\d+)(?:[/?#]|$)",
    re.I,
)
_GH_RUN = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/(\d+)", re.I
)
_HOLD_WORDS = re.compile(r"\bon hold\b|\bapproved\b", re.I)
_APPROVED = re.compile(r"\bapproved\b", re.I)
_CIRCLE_PREFIX = re.compile(r"^ci/circleci:\s*", re.I)
_SLUG = re.compile(r"[^a-z0-9]+")
NAME_MAX = 200


def base_name(name: str) -> str:
    """`ci/circleci: Preview (Platform)/Approve Reset DB` -> `Approve Reset DB`."""
    bare = _CIRCLE_PREFIX.sub("", name).strip()
    return bare.rsplit("/", 1)[-1].strip() if "/" in bare else bare


def workflow_id_of(link: str | None) -> str | None:
    """The workflow id of a hold or rollup link; None for any other link."""
    if not link:
        return None
    m = _WORKFLOW_RUN.match(link) or _APP_WORKFLOW.match(link)
    return m.group(1).lower() if m else None


def job_of(link: str | None) -> tuple[str, int] | None:
    """(`gh/<owner>/<repo>`, job number) of a CircleCI job link."""
    m = _JOB.match(link or "")
    return (f"gh/{m.group(1)}/{m.group(2)}", int(m.group(3))) if m else None


def gh_run_of(link: str | None) -> int | None:
    """The GitHub Actions run id of an Action link."""
    m = _GH_RUN.match(link or "")
    return int(m.group(1)) if m else None


def kind_of(link: str | None, description: str | None = None) -> Kind:
    if gh_run_of(link) is not None:
        return "action"
    if job_of(link) is not None:
        return "job"
    if link and _APP_WORKFLOW.match(link):
        return "rollup"
    if link and _WORKFLOW_RUN.match(link):
        return "hold" if _HOLD_WORDS.search(description or "") else "job"
    return "other"


def listed(name: str, names: Iterable[str]) -> bool:
    """`name` (full or base) is in the repo's list."""
    want = set(names)
    return name in want or base_name(name) in want


@dataclass(frozen=True)
class Row:
    name: str
    base: str
    bucket: str
    state: str | None
    kind: Kind
    link: str | None
    ignored: bool
    hold: bool
    approved: bool
    started_at: str | None
    completed_at: str | None


class CheckLike(Protocol):
    """What `rows_of` reads of a check (gh_reads.CheckDetail)."""

    name: str
    bucket: str
    state: str | None
    link: str | None
    description: str | None
    started_at: str | None
    completed_at: str | None


def rows_of(
    checks: Sequence[CheckLike],
    *,
    ignore: Sequence[str] = (),
    holds: Sequence[str] = (),
) -> list[Row]:
    """Check rows in gh's order; a name read twice (a re-run) keeps the one
    that started last."""
    rows: list[Row] = []
    for c in checks:
        name = c.name[:NAME_MAX]
        kind = kind_of(c.link, c.description)
        hold = kind == "hold" and listed(name, holds)
        rows.append(
            Row(
                name=name, base=base_name(name), bucket=c.bucket, state=c.state,
                kind=kind, link=c.link, ignored=listed(name, ignore), hold=hold,
                approved=kind == "hold" and bool(_APPROVED.search(c.description or "")),
                started_at=c.started_at, completed_at=c.completed_at,
            )
        )  # fmt: skip
    newest: dict[str, Row] = {}
    for r in rows:
        prev = newest.get(r.name)
        if prev is None or (r.started_at or "") > (prev.started_at or ""):
            newest[r.name] = r
    return [r for r in rows if newest[r.name] is r]


def verdict(rows: Sequence[Row]) -> Verdict:
    """Over the rows that are not ignored: any failed or cancelled -> red;
    any pending -> pending; at least one passed -> green; else none. A hold
    that was approved but whose upstream still runs is pending like any
    other check. Rows that are all ignored are green (nothing is waited on;
    017 says "Checks passed" with a note)."""
    judged = [r for r in rows if not r.ignored]
    if rows and not judged:
        return "green"
    buckets = {r.bucket for r in judged}
    if buckets & {"fail", "cancel"}:
        return "red"
    if "pending" in buckets:
        return "pending"
    return "green" if "pass" in buckets else "none"


def failing(rows: Sequence[Row]) -> list[Row]:
    """The red rows whose log is worth fetching: the jobs and Actions that
    failed; a rollup only when no job or Action of its own is red."""
    red = [r for r in rows if not r.ignored and r.bucket in ("fail", "cancel")]
    own = [r for r in red if r.kind not in ("rollup", "hold")]
    return own or [r for r in red if r.kind == "rollup"]


def log_slug(name: str) -> str:
    """A file-name-safe slug of a check's name: its words without CircleCI's
    prefix (`[a-z0-9-]{1,60}`), then 6 hex of its sha1, so two checks whose
    words slug the same (`build/test`, `build-test`) never share a file."""
    bare = _CIRCLE_PREFIX.sub("", name)
    words = _SLUG.sub("-", bare.lower()).strip("-")[:60].strip("-") or "check"
    return f"{words}-{hashlib.sha1(name.encode()).hexdigest()[:6]}"


def tail_bytes(text: str, cap: int) -> tuple[str, int]:
    """The last `cap` UTF-8 bytes of `text`, cut at a line start when one is
    near, and how many bytes were dropped."""
    data = text.encode("utf-8", "replace")
    if len(data) <= cap:
        return text, 0
    cut = len(data) - cap
    newline = data.find(b"\n", cut, min(len(data), cut + 4096))
    start = newline + 1 if newline >= 0 else cut
    while start < len(data) and data[start] & 0xC0 == 0x80:
        start += 1  # never start inside a character
    return data[start:].decode("utf-8", "replace"), start
