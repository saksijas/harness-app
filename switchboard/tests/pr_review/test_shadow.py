"""Shadow replay (077 Task 13): discovery by Harness marker, review at the
Harness head without posting, and the agreement report."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.pr_review import shadow
from switchboard.pr_review.config import PrReviewConfig
from switchboard.pr_review.findings import Finding
from switchboard.pr_review.github import GhResult, PrRef
from switchboard.pr_review.pipeline import CallRecord
from switchboard.pr_review.review import ReviewOutcome
from switchboard.pr_review.sessions import Usage

NOW = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
OLD_HEAD = "a" * 40
NEW_HEAD = "b" * 40
RELEASE = "abc123"
MERGE_BASE = "d" * 40


def harness_body(status: str, sha: str = OLD_HEAD) -> str:
    return (
        f"### Premise and status\nok\n\n**Status:** `{status}` · 1 blocking · 0 "
        f"non-blocking\n\n<!-- harness-pr-review sha={sha} release={RELEASE} -->"
    )


class FakeGh:
    """A fake ``gh`` over three PRs: #1 reviewed by Harness, #2 by a human,
    #3 reviewed by Harness long ago."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], stdin: str | None = None) -> GhResult:
        self.calls.append(list(argv))
        path = argv[-1]
        if "/pulls?" in path:
            page = [
                {"number": 1, "updated_at": "2026-11-10T00:00:00Z"},
                {"number": 2, "updated_at": "2026-11-09T00:00:00Z"},
                {"number": 3, "updated_at": "2026-09-01T00:00:00Z"},
            ]
            return GhResult(0, json.dumps(page if "page=1" in path else []), "")
        if path.endswith("/pulls/1/reviews?per_page=100"):
            return GhResult(
                0,
                json.dumps(
                    [
                        [
                            {
                                "id": 11,
                                "state": "CHANGES_REQUESTED",
                                "html_url": "u1",
                                "submitted_at": "2026-11-10T00:00:00Z",
                                "body": harness_body("changes-needed"),
                                "user": {"login": "x"},
                            },
                        ]
                    ]
                ),
                "",
            )
        if path.endswith("/pulls/2/reviews?per_page=100"):
            return GhResult(
                0,
                json.dumps(
                    [
                        [
                            {
                                "id": 21,
                                "state": "APPROVED",
                                "body": "lgtm",
                                "submitted_at": "2026-11-09T00:00:00Z",
                                "user": {"login": "h"},
                            },
                        ]
                    ]
                ),
                "",
            )
        if "/reviews/11/comments" in path:
            return GhResult(
                0,
                json.dumps(
                    [
                        [
                            {
                                "path": "a.py",
                                "line": 10,
                                "body": "x\n<!-- harness-pr-review finding=F1 -->",
                            },
                            {
                                "path": "b.py",
                                "line": 50,
                                "body": "y\n<!-- harness-pr-review finding=F2 -->",
                            },
                            {"path": "c.py", "line": 1, "body": "no marker"},
                        ]
                    ]
                ),
                "",
            )
        if path.endswith("/pulls/1"):
            return GhResult(
                0,
                json.dumps(
                    {
                        "title": "t",
                        "body": "",
                        "user": {"login": "dev"},
                        "merged": True,
                        "state": "closed",
                        "head": {"sha": NEW_HEAD, "ref": "h"},
                        "base": {"sha": "c" * 40, "ref": "main"},
                    }
                ),
                "",
            )
        if "/compare/" in path:
            return GhResult(
                0,
                json.dumps(
                    [
                        {
                            "merge_base_commit": {"sha": MERGE_BASE},
                            "files": [
                                {
                                    "filename": "a.py",
                                    "status": "modified",
                                    "patch": "@@",
                                }
                            ],
                        }
                    ]
                ),
                "",
            )
        return GhResult(1, "", "HTTP 404")


def finding(path: str, line: int) -> Finding:
    return Finding(
        id="F1",
        severity="high",
        category="bug",
        title="t",
        body="b",
        path=path,
        line=line,
        evidence=(),
        fix="f",
    )


def outcome(status: str, findings: Sequence[Finding]) -> ReviewOutcome:
    call = CallRecord(
        role="reviewer",
        provider="codex",
        account="codex-a",
        model="m",
        resolved_model=None,
        finding_id=None,
        outcome="ok",
        duration_ms=1,
        usage=Usage(known=False),
    )
    return ReviewOutcome(
        "ready",
        False,
        "done",
        final_status=status,
        findings=tuple(findings),
        calls=[call],
    )


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        settings=Settings(
            db_path=tmp_path / "sb.db",
            worktree_root=tmp_path / "wt",
            tailscale_login="me@example.com",
        ),
        accounts=[
            AccountConfig(
                alias="codex-a", provider="codex", config_dir=tmp_path / "codex-a"
            )
        ],
        repos=[],
    )


@pytest.fixture
def cfg() -> PrReviewConfig:
    return PrReviewConfig(repos=("o/r",))


@pytest.fixture
def core(tmp_path: Path, config: Config) -> Core:
    c = Core(connect(tmp_path / "db.sqlite"), clock=lambda: NOW)
    capacity.sync_accounts(c, config.accounts)
    return c


def test_finds_prs_by_harness_marker_within_days() -> None:
    gh = shadow.ShadowGitHub(FakeGh())
    found = shadow.find_harness_reviews(
        gh, ["o/r"], datetime(2026, 10, 28, tzinfo=UTC), limit=20
    )
    assert [(r.ref.number, r.sha, r.status, r.event) for r in found] == [
        (1, OLD_HEAD, "changes-needed", "REQUEST_CHANGES")
    ]
    assert found[0].findings == (("a.py", 10), ("b.py", 50))
    assert shadow.find_harness_reviews(gh, ["o/r"], NOW, limit=20) == []


def test_limit_caps_the_replay() -> None:
    gh = shadow.ShadowGitHub(FakeGh())
    assert (
        shadow.find_harness_reviews(
            gh, ["o/r"], datetime(2026, 10, 28, tzinfo=UTC), limit=0
        )
        == []
    )


def test_reviews_same_head_dry_run_never_posts(
    config: Config, cfg: PrReviewConfig, core: Core, tmp_path: Path
) -> None:
    seen: dict[str, Any] = {}

    def review(**kwargs: Any) -> ReviewOutcome:
        github = kwargs["github"]
        pr = github.pull(kwargs["ref"])
        seen["head"], seen["state"] = pr.head_sha, pr.state
        seen["reviews"] = github.reviews(kwargs["ref"])
        for post in (github.post_review, github.submit_review):
            with pytest.raises(RuntimeError, match="never posts"):
                post(kwargs["ref"])
        return outcome("changes-needed", [finding("a.py", 12)])

    gh = FakeGh()
    out = tmp_path / "report.md"
    report, path = shadow.run_shadow(
        config,
        cfg,
        days=14,
        limit=5,
        out=out,
        github=shadow.ShadowGitHub(gh),
        review=review,
        core=core,
        now=NOW,
        sessions=lambda profile, fleet: lambda role: None,  # type: ignore[arg-type,return-value]
        echo=lambda line: None,
    )
    assert path == out
    assert seen == {"head": OLD_HEAD, "state": "open", "reviews": ()}
    assert not any("POST" in call for call in gh.calls)
    row = report.rows[0]
    assert (row.status, row.matched, row.accounts) == (
        "changes-needed",
        1,
        ("codex-a",),
    )


def make_row(harness: str, ours: str, n: int = 1) -> shadow.ShadowRow:
    h = shadow.HarnessReview(
        PrRef("o", "r", n), OLD_HEAD, RELEASE, harness, "COMMENT", "u", ()
    )
    return shadow.ShadowRow(h, ours)


def test_report_agreement_percent() -> None:
    report = shadow.ShadowReport(
        rows=[
            make_row("ready", "ready", 1),
            make_row("changes-needed", "changes-needed", 2),
            make_row("changes-needed", "ready", 3),
            make_row("ready", "error", 4),
        ]
    )
    text = shadow.render_report(report, days=14, today="2026-11-11")
    assert "status agreement: 2/3 (67%)" in text
    assert "## Disagreements" in text and "o/r#3" in text
    assert "## Errors (not counted)" in text and "o/r#4" in text
    assert "| ✓ |" in text and "| ✗ |" in text


def test_match_findings_within_three_lines_once_each() -> None:
    assert (
        shadow.match_findings(
            [("a.py", 10), ("a.py", 11), ("b.py", 5)],
            [("a.py", 13), ("b.py", 9)],
        )
        == 1
    )


def test_a_failed_review_is_an_error_row(
    config: Config, cfg: PrReviewConfig, tmp_path: Path
) -> None:
    h = shadow.HarnessReview(
        PrRef("o", "r", 1), OLD_HEAD, RELEASE, "ready", "APPROVE", "u", ()
    )
    held = ReviewOutcome("failed", True, "all logins held", unavailable=True)
    row = shadow.shadow_row(
        h,
        github=shadow.ShadowGitHub(FakeGh()),
        cfg=cfg,
        state_dir=tmp_path,
        profile_id="p",
        profile=None,  # type: ignore[arg-type]
        sessions=lambda role: None,  # type: ignore[arg-type,return-value]
        review=lambda **kw: held,
    )
    assert row.errored and "all logins held" in row.detail and not row.agrees


def test_pins_base_and_files_to_the_harness_head() -> None:
    gh = shadow.ShadowGitHub(FakeGh())
    ref = PrRef("o", "r", 1)
    gh.pin(ref, OLD_HEAD)
    pr = gh.pull(ref)
    assert (pr.head_sha, pr.base_sha) == (OLD_HEAD, MERGE_BASE)
    assert [f.path for f in gh.files(ref)] == ["a.py"]
    assert gh.live_head(ref) == NEW_HEAD


def test_moved_pr_is_flagged_and_left_out_of_the_unmoved_line(
    cfg: PrReviewConfig, tmp_path: Path
) -> None:
    gh = shadow.ShadowGitHub(FakeGh())  # PR 1 is now at NEW_HEAD
    h = shadow.HarnessReview(
        PrRef("o", "r", 1), OLD_HEAD, RELEASE, "ready", "APPROVE", "u", ()
    )
    row = shadow.shadow_row(
        h,
        github=gh,
        cfg=cfg,
        state_dir=tmp_path,
        profile_id="p",
        profile=None,  # type: ignore[arg-type]
        sessions=lambda role: None,  # type: ignore[arg-type,return-value]
        review=lambda **kw: (
            kw["github"].pull(kw["ref"]),
            outcome("changes-needed", []),
        )[1],
    )
    assert row.moved and not row.agrees
    steady = make_row("changes-needed", "changes-needed", 2)
    report = shadow.ShadowReport(rows=[row, steady])
    text = shadow.render_report(report, days=14, today="2026-11-11")
    assert "status agreement: 1/2 (50%)" in text
    assert "agreement on unmoved PRs: 1/1 (100%)" in text
    assert "PR moved since Harness review" in text
    assert "closure audit reads the PR's threads as they are now" in text


@pytest.mark.parametrize("status", ["gated", "incomplete"])
def test_harness_status_parses_every_status(status: str) -> None:
    assert shadow.harness_status(harness_body(status)) == status


def test_limit_is_spread_across_repos_round_robin() -> None:
    class Two(shadow.ShadowGitHub):
        def recent_pulls(self, repo: str, since: datetime) -> list[int]:
            return [1, 2, 3]

        def harness_review(self, ref: PrRef, since: datetime):  # type: ignore[no-untyped-def]
            return shadow.HarnessReview(
                ref, OLD_HEAD, RELEASE, None, "COMMENT", "u", ()
            )

    found = shadow.find_harness_reviews(Two(FakeGh()), ["o/a", "o/b"], NOW, limit=4)
    assert [(r.ref.repo, r.ref.number) for r in found] == [
        ("a", 1),
        ("b", 1),
        ("a", 2),
        ("b", 2),
    ]


@pytest.mark.parametrize("repo", ["noslash", "o/other"])
def test_bad_repo_is_a_clear_error(
    repo: str,
    cfg: PrReviewConfig,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(shadow, "load_config", lambda d: config)
    monkeypatch.setattr(shadow, "load_pr_review_config", lambda d: cfg)
    monkeypatch.setattr("switchboard.pr_review.github.configure_gh", lambda c: True)
    args = shadow.argparse.Namespace(
        config=Path("."), repo=[repo], days=14, limit=5, out=None
    )
    assert shadow.shadow_command(args) == 2
    assert repo in capsys.readouterr().out


def test_compare_failure_leaves_the_base_unpinned_and_out_of_the_unmoved_line(
    cfg: PrReviewConfig, tmp_path: Path
) -> None:
    class NoCompare(FakeGh):
        def __call__(self, argv, stdin=None):  # type: ignore[no-untyped-def]
            if "/compare/" in argv[-1]:
                return GhResult(1, "", "HTTP 404")
            return super().__call__(argv, stdin)

    gh = shadow.ShadowGitHub(NoCompare())
    ref = PrRef("o", "r", 1)
    gh.pin(ref, OLD_HEAD)
    assert gh.pull(ref).base_sha == "c" * 40
    assert not gh.base_pinned(ref)
    with pytest.raises(shadow.GitHubError):  # live files endpoint, not compare
        gh.files(ref)

    h = shadow.HarnessReview(
        ref, NEW_HEAD, RELEASE, "changes-needed", "COMMENT", "u", ()
    )
    row = shadow.shadow_row(
        h,
        github=gh,
        cfg=cfg,
        state_dir=tmp_path,
        profile_id="p",
        profile=None,  # type: ignore[arg-type]
        sessions=lambda role: None,  # type: ignore[arg-type,return-value]
        review=lambda **kw: (
            kw["github"].pull(kw["ref"]),
            outcome("changes-needed", []),
        )[1],
    )
    assert not row.moved and not row.base_pinned and row.agrees
    text = shadow.render_report(
        shadow.ShadowReport(rows=[row]), days=14, today="2026-11-11"
    )
    assert "(base not pinned)" in text
    assert "status agreement: 1/1 (100%)" in text
    assert "agreement on unmoved PRs: 0/0" in text
