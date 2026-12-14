"""Shadow replay (077 Task 13): review again what the Harness bot reviewed.

Finds the PRs the Harness bot reviewed (its marker on a review, within
``days``), reviews each at the same head with Switchboard's engine, never
posts, and writes a comparison report. The cutover decision rests on the
report's ``status agreement: X/Y (Z%)`` line (target 90%).

The review runs on this thread through a :class:`LoopFleet` over a
:class:`CoreFleet` built on its own loop thread, as the daemon's workers do
(the thread rule in ``logins.py``).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import threading
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.config import Config, add_config_argument, load_config
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.pr_review.config import (
    ExecutionProfile,
    PrReviewConfig,
    PrReviewConfigError,
    load_pr_review_config,
)
from switchboard.pr_review.github import (
    ChangedFile,
    ExistingReview,
    GhGitHub,
    GitHubError,
    PrRef,
    PullRequest,
    head_marker,
)
from switchboard.pr_review.logins import CoreFleet, LoopFleet, session_factory
from switchboard.pr_review.markers import AGENT_MARKERS
from switchboard.pr_review.review import ReviewOutcome, run_review
from switchboard.pr_review.sessions import Session
from switchboard.pr_review.status import canonical_status
from switchboard.pr_review.worker import choose_profile
from switchboard.pr_review.workspace import Workspaces

#: Findings count as the same when they name one file and lines this close.
LINE_TOLERANCE = 3
DEFAULT_DAYS = 14
DEFAULT_LIMIT = 20
#: Rough cost of one review, for the estimate line only.
MINUTES_PER_REVIEW = 8

_STATUS = re.compile(r"\*\*Status:\*\*\s*`([a-z-]+)`")
_FINDING = re.compile(
    r"<!-- (?:" + "|".join(re.escape(m) for m in AGENT_MARKERS) + r") finding=\S+ -->"
)
_EVENTS = {
    "APPROVED": "APPROVE",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
}


def harness_status(body: str) -> str | None:
    """The status in a review body's rendered status line, or None. A name
    from before the blocking/gated split is read under its current name."""

    match = _STATUS.search(body)
    return canonical_status(match.group(1)) if match else None


@dataclass(frozen=True)
class HarnessReview:
    ref: PrRef
    sha: str
    release: str
    status: str | None
    event: str
    url: str
    #: ``(path, line)`` of each inline comment that carries a finding marker.
    findings: tuple[tuple[str, int], ...]


@dataclass
class ShadowRow:
    harness: HarnessReview
    #: A final status, or ``error``.
    status: str
    findings: tuple[tuple[str, int], ...] = ()
    matched: int = 0
    accounts: tuple[str, ...] = ()
    detail: str = ""
    #: The PR's head is not the head Harness reviewed.
    moved: bool = False
    #: The base is the Harness-time base (False: compare failed, live base).
    base_pinned: bool = True

    @property
    def errored(self) -> bool:
        return self.status == "error"

    @property
    def agrees(self) -> bool:
        return not self.errored and self.status == self.harness.status


@dataclass
class ShadowReport:
    rows: list[ShadowRow] = field(default_factory=list)

    @property
    def counted(self) -> list[ShadowRow]:
        return [r for r in self.rows if not r.errored]

    @property
    def agreed(self) -> int:
        return sum(1 for r in self.counted if r.agrees)

    @property
    def percent(self) -> float:
        return 100.0 * self.agreed / len(self.counted) if self.counted else 0.0

    @property
    def unmoved(self) -> list[ShadowRow]:
        return [r for r in self.counted if not r.moved and r.base_pinned]

    @property
    def unmoved_agreed(self) -> int:
        return sum(1 for r in self.unmoved if r.agrees)

    @property
    def unmoved_percent(self) -> float:
        n = len(self.unmoved)
        return 100.0 * self.unmoved_agreed / n if n else 0.0


def match_findings(
    harness: Sequence[tuple[str, int]], ours: Sequence[tuple[str, int]]
) -> int:
    """How many Harness findings have a Switchboard finding on the same file
    within :data:`LINE_TOLERANCE` lines, each used once."""

    free = list(ours)
    matched = 0
    for path, line in harness:
        for i, (other_path, other_line) in enumerate(free):
            if other_path == path and abs(other_line - line) <= LINE_TOLERANCE:
                del free[i]
                matched += 1
                break
    return matched


class ShadowGitHub(GhGitHub):
    """Reads for discovery, and a review pinned to one head that cannot post."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._pinned: dict[PrRef, str] = {}
        self._live: dict[PrRef, str] = {}
        self._bases: dict[PrRef, str] = {}
        self._base_ok: dict[PrRef, bool] = {}

    def pin(self, ref: PrRef, sha: str) -> None:
        self._pinned[ref] = sha

    # -- discovery ---------------------------------------------------------------

    def recent_pulls(self, repo: str, since: datetime) -> list[int]:
        """Numbers of PRs updated since ``since``, newest first. Pages are
        read until one reaches past ``since``."""

        numbers: list[int] = []
        page = 1
        while True:
            data = self._read(
                [
                    "api",
                    f"repos/{repo}/pulls?state=all&sort=updated&direction=desc"
                    f"&per_page=100&page={page}",
                ]
            )
            if not isinstance(data, list) or not data:
                return numbers
            for item in data:
                updated = _when(item.get("updated_at"))
                if updated is not None and updated < since:
                    return numbers
                if isinstance(item.get("number"), int):
                    numbers.append(item["number"])
            if len(data) < 100:
                return numbers
            page += 1

    def raw_reviews(self, ref: PrRef) -> list[dict[str, Any]]:
        return self._pages(
            f"repos/{ref.full_name}/pulls/{ref.number}/reviews?per_page=100"
        )

    def review_comments(self, ref: PrRef, review_id: int) -> list[dict[str, Any]]:
        return self._pages(
            f"repos/{ref.full_name}/pulls/{ref.number}/reviews/{review_id}"
            "/comments?per_page=100"
        )

    def harness_review(self, ref: PrRef, since: datetime) -> HarnessReview | None:
        """The PR's latest Harness review since ``since``, or None."""

        found: dict[str, Any] | None = None
        for item in self.raw_reviews(ref):
            body = str(item.get("body") or "")
            if "<!-- harness-pr-review" not in body or head_marker(body) is None:
                continue
            submitted = _when(item.get("submitted_at"))
            if submitted is not None and submitted < since:
                continue
            found = item
        if found is None:
            return None
        body = str(found.get("body") or "")
        marker = head_marker(body)
        assert marker is not None
        comments = [
            (str(c["path"]), int(c.get("line") or c.get("original_line") or 0))
            for c in self.review_comments(ref, int(found.get("id") or 0))
            if _FINDING.search(str(c.get("body") or "")) and c.get("path")
        ]
        return HarnessReview(
            ref=ref,
            sha=marker[0],
            release=marker[1],
            status=harness_status(body),
            event=_EVENTS.get(str(found.get("state")), "COMMENT"),
            url=str(found.get("html_url") or ref.url),
            findings=tuple(comments),
        )

    # -- the pinned, read-only review --------------------------------------------

    def pull(self, ref: PrRef) -> PullRequest:
        pr = super().pull(ref)
        self._live[ref] = pr.head_sha
        sha = self._pinned.get(ref)
        if sha is None:
            return pr
        base = self._base_at(ref, pr, sha)
        # The Harness head and the base it was reviewed against, and open
        # even if the PR has since merged.
        return replace(pr, head_sha=sha, base_sha=base, state="open")

    def base_pinned(self, ref: PrRef) -> bool:
        """Whether the base was pinned to the Harness-time base (False when
        the compare call failed and the live base is in use)."""

        return self._base_ok.get(ref, True)

    def live_head(self, ref: PrRef) -> str | None:
        """The PR's head as GitHub has it now (seen by the last pull)."""

        return self._live.get(ref)

    def _compare(self, ref: PrRef, base: str, sha: str) -> list[dict[str, Any]]:
        pages = self._read(
            [
                "api",
                "--paginate",
                "--slurp",
                f"repos/{ref.full_name}/compare/{base}...{sha}?per_page=100",
            ]
        )
        return (
            [p for p in pages if isinstance(p, dict)] if isinstance(pages, list) else []
        )

    def _base_at(self, ref: PrRef, pr: PullRequest, sha: str) -> str:
        """The base the head was reviewed against: its merge-base with the
        base branch. A head already inside the base (the PR merged) keeps
        the base GitHub recorded for the PR."""

        if ref in self._bases:
            return self._bases[ref]
        base = pr.base_sha
        pinned = False
        try:
            pages = self._compare(ref, pr.base_ref, sha)
            merge_base = (
                (pages[0].get("merge_base_commit") or {}).get("sha") if pages else None
            )
            if isinstance(merge_base, str) and merge_base:
                pinned = True  # a head already in the base keeps the live base
                if merge_base != sha:
                    base = merge_base
        except GitHubError:
            pass  # checkout takes the merge-base against the live base
        self._base_ok[ref] = pinned
        self._bases[ref] = base
        return base

    def files(self, ref: PrRef) -> tuple[ChangedFile, ...]:
        sha = self._pinned.get(ref)
        if sha is None:
            return super().files(ref)
        base = self._bases.get(ref)
        if base is None or not self._base_ok.get(ref, False):
            # Not pinned: the diff comes from the live PR, so the files do too.
            return super().files(ref)
        files: list[ChangedFile] = []
        for page in self._compare(ref, base, sha):
            for item in page.get("files") or []:
                patch = item.get("patch")
                files.append(
                    ChangedFile(
                        path=str(item.get("filename")),
                        status=str(item.get("status")),
                        patch=patch if isinstance(patch, str) else None,
                    )
                )
        return tuple(files)

    def reviews(self, ref: PrRef) -> tuple[ExistingReview, ...]:
        # The Harness review of this very head must not read as a duplicate.
        return ()

    def submit_review(self, *args: Any, **kwargs: Any) -> tuple[int, str]:
        raise RuntimeError("shadow replay never posts")

    def post_review(self, *args: Any, **kwargs: Any) -> tuple[int, str, bool]:
        raise RuntimeError("shadow replay never posts")


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def find_harness_reviews(
    github: ShadowGitHub, repos: Sequence[str], since: datetime, limit: int
) -> list[HarnessReview]:
    """Harness reviews across ``repos``, newest repo scan first, at most
    ``limit``. A repository that cannot be read is skipped."""

    found: list[HarnessReview] = []
    queues: list[tuple[str, str, list[int]]] = []
    for repo in repos:
        owner, name = repo.split("/", 1)
        try:
            queues.append((owner, name, github.recent_pulls(repo, since)))
        except GitHubError:
            continue
    # Round-robin, so the first repository cannot use the whole limit.
    while len(found) < limit and any(q for _, _, q in queues):
        for owner, name, numbers in queues:
            if len(found) >= limit:
                break
            while numbers:
                ref = PrRef(owner, name, numbers.pop(0))
                try:
                    review = github.harness_review(ref, since)
                except GitHubError:
                    continue
                if review is not None:
                    found.append(review)
                    break
    return found


@contextmanager
def loop_fleet(core: Core) -> Iterator[LoopFleet]:
    """A fleet over ``core`` for code that is not on Core's thread."""

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def bind() -> CoreFleet:
        return CoreFleet(core)  # built on the loop's own thread

    inner = asyncio.run_coroutine_threadsafe(bind(), loop).result(10)
    try:
        yield LoopFleet(inner, loop)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)
        loop.close()


def _replay_row(
    harness: HarnessReview,
    *,
    github: ShadowGitHub,
    cfg: PrReviewConfig,
    state_dir: Path,
    profile_id: str,
    profile: ExecutionProfile,
    sessions: Callable[[str], Session],
    review: Callable[..., ReviewOutcome] = run_review,
) -> ShadowRow:
    """One PR: review it at the Harness head, never post."""

    github.pin(harness.ref, harness.sha)
    root = state_dir / "pr-review"
    try:
        outcome = review(
            config=cfg,
            state_dir=state_dir,
            ref=harness.ref,
            requester_label="shadow replay",
            profile_id=profile_id,
            profile=profile,
            sessions=sessions,
            github=github,
            workspaces=Workspaces(root),
            scratch_dir=root / "runs" / f"shadow-{uuid.uuid4().hex[:12]}",
            lifecycle={
                "owner_role": "pr_review_shadow",
                "owner_ref": f"{harness.ref}@{harness.sha[:7]}",
                "purpose": "pr_review_shadow",
                "phase": "shadow",
                "isolation_reason": "different_base",
                "closeout": "function_exit",
            },
            force=True,
            scope="full",
        )
    except Exception as error:  # a failed replay is a row, not a crash
        return ShadowRow(harness, "error", detail=f"{type(error).__name__}: {error}")
    if outcome.outcome != "ready" or not outcome.final_status:
        return ShadowRow(
            harness,
            "error",
            accounts=_accounts(outcome),
            detail=f"{outcome.outcome}: {outcome.detail}",
        )
    ours = tuple(
        (f.path, f.line) for f in outcome.findings if f.path and f.line is not None
    )
    return ShadowRow(
        harness,
        outcome.final_status,
        findings=tuple(ours),
        matched=match_findings(harness.findings, ours),
        accounts=_accounts(outcome),
        detail=outcome.detail,
    )


def shadow_row(
    harness: HarnessReview, *, github: ShadowGitHub, **kwargs: Any
) -> ShadowRow:
    """One PR: review it at the Harness head, never post; flag a PR whose
    head has moved since."""

    row = _replay_row(harness, github=github, **kwargs)
    live = github.live_head(harness.ref)
    row.moved = live is not None and live != harness.sha
    row.base_pinned = github.base_pinned(harness.ref)
    return row


def _accounts(outcome: ReviewOutcome) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for call in outcome.calls:
        if call.account:
            seen.setdefault(call.account)
    return tuple(seen)


def render_report(report: ShadowReport, *, days: int, today: str) -> str:
    lines = [
        f"# Shadow replay {today}",
        "",
        f"Harness reviews from the last {days} days, reviewed again by Switchboard "
        "at the same head (dry run: nothing was posted).",
        "",
        "| PR | head | Harness | Switchboard | H findings | S findings | matched "
        "| accounts | agree |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in report.rows:
        h = row.harness
        mark = "-" if row.errored else ("✓" if row.agrees else "✗")
        lines.append(
            f"| [{h.ref.short_name}#{h.ref.number}]({h.ref.url}) | {h.sha[:7]} "
            f"| {h.status or 'unknown'} ({h.event}) | {row.status} "
            f"| {len(h.findings)} | {len(row.findings)} | {row.matched} "
            f"| {', '.join(row.accounts) or '-'} | {mark}"
            f"{' (PR moved since Harness review)' if row.moved else ''}"
            f"{' (base not pinned)' if not row.base_pinned else ''} |"
        )
    lines += [
        "",
        f"status agreement: {report.agreed}/{len(report.counted)} "
        f"({report.percent:.0f}%)",
        f"agreement on unmoved PRs: {report.unmoved_agreed}/{len(report.unmoved)} "
        f"({report.unmoved_percent:.0f}%)",
        "",
        "Caveat: the head, its base and its changed files are pinned to what "
        "Harness reviewed, but the closure audit reads the PR's threads as they "
        "are now. A PR flagged as moved, or whose base could not be pinned, "
        "can disagree "
        "for that reason alone and is left out of the unmoved line (it still "
        "counts in the overall one), so judge the cutover on the unmoved line.",
    ]
    disagreements = [r for r in report.counted if not r.agrees]
    if disagreements:
        lines += ["", "## Disagreements", ""]
        lines += [
            f"- {r.harness.ref} at {r.harness.sha[:7]}: Harness "
            f"{r.harness.status or 'unknown'}, Switchboard {r.status} "
            f"([Harness review]({r.harness.url}))"
            for r in disagreements
        ]
    errors = [r for r in report.rows if r.errored]
    if errors:
        lines += ["", "## Errors (not counted)", ""]
        lines += [
            f"- {r.harness.ref} at {r.harness.sha[:7]}: {r.detail or 'no detail'}"
            for r in errors
        ]
    return "\n".join(lines) + "\n"


def run_shadow(
    config: Config,
    cfg: PrReviewConfig,
    *,
    days: int = DEFAULT_DAYS,
    repos: Sequence[str] = (),
    limit: int = DEFAULT_LIMIT,
    out: Path | None = None,
    github: ShadowGitHub | None = None,
    review: Callable[..., ReviewOutcome] = run_review,
    sessions: Callable[[ExecutionProfile, LoopFleet], Callable[[str], Session]]
    | None = None,
    core: Core | None = None,
    now: datetime | None = None,
    echo: Callable[[str], None] = print,
) -> tuple[ShadowReport, Path]:
    """Replay, report, return ``(report, path written)``."""

    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    served = [
        r for r in cfg.repos if not repos or r.lower() in {x.lower() for x in repos}
    ]
    gh = github or ShadowGitHub()
    state_dir = config.settings.db_path.parent
    reviews = find_harness_reviews(gh, served, since, limit)
    echo(
        f"shadow: {len(reviews)} Harness-reviewed PRs in {len(served)} repos "
        f"(last {days} days, limit {limit}); about {len(reviews)} reviews, "
        f"roughly {len(reviews) * MINUTES_PER_REVIEW} minutes of model time; "
        "nothing is posted"
    )
    report = ShadowReport()
    if reviews:
        profile_id, profile = choose_profile(cfg, config, None)
        owned = core or Core(connect(config.settings.db_path))
        make = sessions or (lambda p, fleet: session_factory(p, cfg, config, fleet))
        with loop_fleet(owned) as fleet:
            built = make(profile, fleet)
            for i, harness in enumerate(reviews, 1):
                echo(f"shadow: [{i}/{len(reviews)}] {harness.ref}@{harness.sha[:7]}")
                report.rows.append(
                    shadow_row(
                        harness,
                        github=gh,
                        cfg=cfg,
                        state_dir=state_dir,
                        profile_id=profile_id,
                        profile=profile,
                        sessions=built,
                        review=review,
                    )
                )
    today = now.date().isoformat()
    path = out or state_dir / "pr-review" / f"shadow-{today}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(report, days=days, today=today), encoding="utf-8")
    echo(
        f"status agreement: {report.agreed}/{len(report.counted)} "
        f"({report.percent:.0f}%); report: {path}"
    )
    return report, path


def add_shadow_parser(subparsers: Any) -> argparse.ArgumentParser:
    """``shadow`` under ``pr-review``. The handler is ``args.handler``."""

    p = subparsers.add_parser(
        "shadow",
        help="review the PRs the Harness bot reviewed, at the same head, "
        "without posting, and compare",
    )
    p.add_argument("--days", type=int, default=DEFAULT_DAYS)
    p.add_argument(
        "--repo", action="append", default=[], help="owner/repo (default: all served)"
    )
    p.add_argument(
        "--limit", type=int, default=DEFAULT_LIMIT, help="most PRs to review"
    )
    p.add_argument("--out", type=Path, default=None)
    add_config_argument(p)
    p.set_defaults(handler=shadow_command)
    return p


def shadow_command(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    try:
        cfg = load_pr_review_config(args.config)
    except PrReviewConfigError as error:
        print(f"pr-review.yaml: {error}")
        return 2
    if cfg is None:
        print("no pr-review.yaml in the config directory")
        return 2
    from switchboard.pr_review.github import configure_gh

    if not configure_gh(config):
        print("gh_config_dir is not set: GitHub cannot be read")
        return 2
    bad = [r for r in args.repo if "/" not in r or cfg.serves(*r.split("/", 1)) is None]
    if bad:
        print(f"not a served repository (use owner/repo): {', '.join(bad)}")
        return 2
    run_shadow(
        config,
        cfg,
        days=args.days,
        repos=args.repo,
        limit=args.limit,
        out=args.out,
    )
    return 0
