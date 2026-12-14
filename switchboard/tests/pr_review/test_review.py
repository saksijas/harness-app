"""One review end to end (077 Task 8): ``run_review`` over a real local
repository (standing in for GitHub's git), a fake ``gh`` behind the real
:class:`GhGitHub`, and fake model CLIs behind the real login failover.

The review runs on this test's thread, as it runs in a worker thread in the
daemon: it reaches Core only through a :class:`LoopFleet` whose loop (and
Core's :class:`CoreFleet`) lives on another thread. A direct Core call from
the review would raise (``CoreFleet used off its thread``).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core import account_state as st
from switchboard.core import capacity
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.pr_review import logins, workspace
from switchboard.pr_review.config import (
    AccountsConfig,
    EscalationRules,
    ExecutionProfile,
    LenderCheck,
    PrReviewConfig,
    RepoRules,
    RoleProfile,
)
from switchboard.pr_review.github import GhGitHub, GhResult, PrRef
from switchboard.pr_review.knowledge import load_knowledge, rules_digest
from switchboard.pr_review.logins import CoreFleet, LoopFleet, session_factory
from switchboard.pr_review.markers import marker_line
from switchboard.pr_review.rereview import knowledge_key
from switchboard.pr_review.review import ReviewOutcome, run_review
from switchboard.pr_review.sessions import (
    SessionInput,
    SessionOutput,
    Usage,
    UsageLimited,
)
from switchboard.pr_review.workspace import Workspaces

NOW = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
REPO = "o/r"
REF = PrRef("o", "r", 7)
POSTER = "sb-bot"
CODEX = ExecutionProfile(
    reviewer=RoleProfile(provider="codex", model="gpt-6-astra", effort="high"),
    verifier=RoleProfile(provider="codex", model="gpt-6-astra", effort="medium"),
)
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}
LIFECYCLE = {
    "owner_role": "pr_review_worker",
    "owner_ref": "test",
    "purpose": "pr_review",
    "phase": "test",
    "isolation_reason": "different_base",
    "closeout": "function_exit",
}


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")


# -- a repository: a PR (``feature``) onto ``main`` in a local bare origin ------


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ("git", *args),
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


def write(work: Path, relative: str, text: str) -> None:
    (work / relative).parent.mkdir(parents=True, exist_ok=True)
    (work / relative).write_text(text, encoding="utf-8")


class Repo:
    def __init__(self, root: Path) -> None:
        self.origin = root / "origin.git"
        self.work = root / "work"
        self.work.mkdir()
        subprocess.run(
            ("git", "init", "--bare", "-b", "main", str(self.origin)),
            check=True,
            capture_output=True,
        )
        git(self.work, "init", "-b", "main")
        for name in ("a.ts", "b.ts", "c.ts"):
            write(self.work, f"src/{name}", f"export const {name[0]} = 1;\n")
        write(self.work, "docs/spec.md", "the spec\n")
        # A symlink committed at the merge base that points out of the tree,
        # and one that stays inside it.
        os.symlink("../../../../etc/passwd", self.work / "docs" / "escape.md")
        os.symlink("spec.md", self.work / "docs" / "alias.md")
        git(self.work, "add", ".")
        git(self.work, "commit", "-m", "base")
        git(self.work, "remote", "add", "origin", str(self.origin))
        git(self.work, "checkout", "-b", "feature")
        write(self.work, "src/a.ts", "export const a = 2;\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-m", "feature one")
        self.first_head = self.sha("feature")
        write(self.work, "src/b.ts", "export const b = 2;\n")
        git(self.work, "add", ".")
        git(self.work, "commit", "-m", "feature two")
        git(self.work, "push", "--force", "origin", "main", "feature")

    def sha(self, ref: str) -> str:
        return git(self.work, "rev-parse", ref)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    made = Repo(tmp_path)
    monkeypatch.setattr(workspace, "REMOTE_URL", lambda owner, name: str(made.origin))
    return made


# -- a fake ``gh`` behind the real GhGitHub ----------------------------------------


PATCH_A = "@@ -1 +1 @@\n-export const a = 1;\n+export const a = 2;"
PATCH_B = "@@ -1 +1 @@\n-export const b = 1;\n+export const b = 2;"


def _page(nodes: list[Any]) -> dict[str, Any]:
    return {"pageInfo": {"hasNextPage": False}, "nodes": nodes}


class FakeGh:
    """Answers the ``gh api`` calls a review makes; records POSTs."""

    def __init__(self, repo: Repo, reviews: Sequence[dict[str, Any]] = ()) -> None:
        self.repo = repo
        self.reviews = list(reviews)
        self.posts: list[dict[str, Any]] = []

    def __call__(self, argv: Sequence[str], stdin: str | None) -> GhResult:
        path = next((a for a in argv if a.startswith("repos/") or a == "user"), "")
        if "POST" in argv and path.endswith("/reviews"):
            self.posts.append(json.loads(stdin or "{}"))
            return self.ok({"id": 99, "html_url": "https://github.com/o/r/pull/7#r"})
        if argv[:2] == ["api", "graphql"]:
            pull = {
                "author": {"login": "author", "__typename": "User"},
                "comments": _page([]),
                "reviews": _page([]),
                "reviewThreads": _page([]),
            }
            return self.ok({"data": {"repository": {"pullRequest": pull}}})
        if path == "user":
            return self.ok({"login": POSTER})
        if path == "repos/o/r/pulls/7":
            return self.ok(
                {
                    "title": "feat: change a and b",
                    "body": "",
                    "user": {"login": "author"},
                    "head": {"sha": self.repo.sha("feature"), "ref": "feature"},
                    "base": {"sha": self.repo.sha("main"), "ref": "main"},
                    "state": "open",
                }
            )
        if path.startswith("repos/o/r/pulls/7/files"):
            return self.ok(
                [
                    [
                        {
                            "filename": "src/a.ts",
                            "status": "modified",
                            "patch": PATCH_A,
                        },
                        {
                            "filename": "src/b.ts",
                            "status": "modified",
                            "patch": PATCH_B,
                        },
                    ]
                ]
            )
        if path.startswith("repos/o/r/pulls/7/reviews"):
            return self.ok([self.reviews])
        if path.startswith("repos/o/r/issues/7/comments"):
            return self.ok([[]])  # sign-off comments (Harness #1222)
        raise AssertionError(f"unexpected gh call: {argv}")

    @staticmethod
    def ok(payload: object) -> GhResult:
        return GhResult(0, json.dumps(payload), "")


# -- fake model CLIs behind the real failover ------------------------------------


def finding_json(
    title: str,
    *,
    category: str = "correctness",
    path: str = "src/a.ts",
    lender: str | None = None,
) -> dict[str, Any]:
    return {
        "priorId": None,
        "summaryPlain": f"{title}, in plain words.",
        "severity": "blocking",
        "category": category,
        "title": title,
        "body": "body",
        "path": path,
        "line": 1,
        "evidence": [f"{path}:1 is wrong"],
        "fix": "fix it",
        "lenderExample": lender,
    }


def candidates(
    *findings: dict[str, Any], escalations: Sequence[str] = ()
) -> dict[str, Any]:
    return {
        "premise": "The PR changes a and b.",
        "verdict": "changes-needed" if findings else "ready",
        "escalations": list(escalations),
        "debtAdded": [],
        "debtRemoved": [],
        "deadCode": [],
        "notVerified": [],
        "priorFindings": [],
        "findings": list(findings),
    }


class Models:
    """What each login answers: ``reviewer`` returns ``review``; a verifier
    confirms every finding. ``limited`` logins hit their usage limit on the
    roles listed. Every call is recorded as (account, label, prompt)."""

    def __init__(self, review: dict[str, Any]) -> None:
        self.review = review
        self.limited: dict[str, set[str]] = {}
        self.calls: list[tuple[str, str, str]] = []
        #: The requester context files the reviewer could read, by path.
        self.context: dict[str, str] = {}
        self.lock = threading.Lock()

    def answer(self, account: str, request: SessionInput) -> SessionOutput:
        role = "reviewer" if request.label == "reviewer" else "verifier"
        with self.lock:
            self.calls.append((account, request.label, request.prompt))
        if role == "reviewer":
            root = request.inputs_dir / "context"
            self.context = {
                p.relative_to(root).as_posix(): p.read_text()
                for p in sorted(root.rglob("*"))
                if p.is_file()
            }
        if role in self.limited.get(account, set()):
            raise UsageLimited(
                "You've hit your usage limit", reset="3pm", usage=Usage(known=True)
            )
        raw: Any = (
            self.review
            if role == "reviewer"
            else {"refuted": False, "reason": "", "evidence": ["src/a.ts:1"]}
        )
        return SessionOutput(
            raw=raw,
            usage=Usage(known=True, cost_usd=0.1, input_tokens=10, output_tokens=5),
            duration_ms=5,
            account=account,
        )

    def labels(self, account: str) -> list[str]:
        return [label for who, label, _ in self.calls if who == account]


def fake_cli(models: Models) -> type:
    class FakeSession:
        def __init__(self, *args: Any, account: str, **kwargs: Any) -> None:
            self.account = account

        def __call__(self, request: SessionInput) -> SessionOutput:
            return models.answer(self.account, request)

    return FakeSession


# -- the fleet: Core on a loop thread, the review on this one -------------------


@pytest.fixture
def config(tmp_path: Path) -> Config:
    def account(alias: str, provider: str) -> AccountConfig:
        return AccountConfig(
            alias=alias, provider=provider, config_dir=tmp_path / alias
        )

    return Config(
        settings=Settings(
            db_path=tmp_path / "sb.db",
            worktree_root=tmp_path / "worktrees",
            tailscale_login="me@example.com",
        ),
        accounts=[account("codex-a", "codex"), account("claude-a", "claude")],
        repos=[],
    )


@pytest.fixture
def core(tmp_path: Path, config: Config) -> Core:
    c = Core(connect(tmp_path / "db.sqlite"), clock=lambda: NOW)
    capacity.sync_accounts(c, config.accounts)
    return c


@pytest.fixture
def fleet(core: Core) -> Iterator[LoopFleet]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def bind() -> CoreFleet:
        return CoreFleet(core)  # on the loop's thread, like the daemon's

    inner = asyncio.run_coroutine_threadsafe(bind(), loop).result(5)
    try:
        yield LoopFleet(inner, loop)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


@pytest.fixture
def prompts_root(tmp_path: Path) -> Path:
    root = tmp_path / "prompts"
    write(root, "SKILL.md", "---\nname: review\n---\nReview the PR.\n")
    write(root, "references/r.md", "checklist\n")
    write(root, "references/calibration-r.md", "calibration\n")
    return root


class Harness:
    """Runs one review with everything above wired together."""

    def __init__(
        self,
        tmp_path: Path,
        repo: Repo,
        config: Config,
        fleet: LoopFleet,
        prompts_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.tmp_path = tmp_path
        self.repo = repo
        self.config = config
        self.fleet = fleet
        self.prompts_root = prompts_root
        self.monkeypatch = monkeypatch
        self.gh = FakeGh(repo)

    def run(
        self,
        models: Models,
        *,
        profile: ExecutionProfile = CODEX,
        rules: RepoRules | None = None,
        accounts: AccountsConfig | None = None,
        context: tuple[str, ...] = (),
        previous: Callable[[str], dict[str, Any] | None] = lambda head: None,
    ) -> ReviewOutcome:
        self.monkeypatch.setattr(logins, "CodexSession", fake_cli(models))
        self.monkeypatch.setattr(logins, "ClaudeSession", fake_cli(models))
        cfg = PrReviewConfig(
            repos=(REPO,),
            accounts=accounts or AccountsConfig(),
            rules={REPO: rules} if rules else {},
        )
        sessions = session_factory(
            profile,
            cfg,
            self.config,
            self.fleet,
            token_for=lambda alias: "review-token",
            sandbox_home=False,
        )
        return run_review(
            config=cfg,
            state_dir=self.tmp_path / "state",
            prompts_root=self.prompts_root,
            ref=REF,
            requester_label="@requester",
            profile_id="codex",
            profile=profile,
            sessions=sessions,
            github=GhGitHub(self.gh, sleep=lambda s: None),
            workspaces=Workspaces(self.tmp_path / "state" / "pr-review"),
            scratch_dir=self.tmp_path / "scratch",
            lifecycle=LIFECYCLE,
            context_paths=context,
            previous_review=previous,
        )


@pytest.fixture
def harness(
    tmp_path: Path,
    repo: Repo,
    config: Config,
    fleet: LoopFleet,
    prompts_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Harness:
    return Harness(tmp_path, repo, config, fleet, prompts_root, monkeypatch)


def ran(outcome: ReviewOutcome) -> list[tuple[str, str | None, str, str]]:
    return [(c.role, c.account, c.provider, c.outcome) for c in outcome.calls]


# -- the brief's cases -------------------------------------------------------------


def test_codex_profile_review_and_verify_on_codex(harness: Harness) -> None:
    models = Models(candidates(finding_json("a is wrong")))
    outcome = harness.run(models)
    assert outcome.outcome == "ready", outcome.detail
    assert ran(outcome) == [
        ("reviewer", "codex-a", "codex", "ok"),
        ("verifier", "codex-a", "codex", "ok"),
    ]
    assert models.labels("claude-a") == []
    assert outcome.final_status == "changes-needed"
    assert outcome.draft is not None
    assert outcome.draft.commit_id == harness.repo.sha("feature")
    assert "codex-a" in outcome.draft.body
    assert marker_line(harness.repo.sha("feature"), str(outcome.release)) in (
        outcome.draft.body
    )


def test_codex_limited_verifier_moves_to_claude_and_body_names_it(
    harness: Harness, core: Core
) -> None:
    models = Models(candidates(finding_json("a is wrong")))
    models.limited["codex-a"] = {"verifier"}
    outcome = harness.run(models)
    assert outcome.outcome == "ready", outcome.detail
    assert ran(outcome) == [
        ("reviewer", "codex-a", "codex", "ok"),
        ("verifier", "codex-a", "codex", "limited"),
        ("verifier", "claude-a", "claude", "ok"),
    ]
    assert [f.id for f in outcome.findings] == ["F1"]
    assert outcome.draft is not None
    body = outcome.draft.body
    assert "claude-a" in body and "codex-a" in body
    # The limit was written to the fleet (on the loop), so builders avoid it.
    assert st.get_state(core, "codex-a").cooldown_until is not None


def test_incremental_starts_from_own_review_only(harness: Harness) -> None:
    repo = harness.repo
    # Only a Harness-era review of the earlier head is on GitHub; this
    # Switchboard has posted nothing for the PR (its store has no run).
    harness.gh.reviews = [
        {
            "id": 1,
            "user": {"login": "old-bot"},
            "body": f"old review\n\n<!-- harness-pr-review sha={repo.first_head} "
            "release=r0 -->",
            "html_url": "https://github.com/o/r/pull/7#old",
        }
    ]
    models = Models(candidates())
    outcome = harness.run(models)
    assert outcome.outcome == "ready", outcome.detail
    assert outcome.coverage["review_scope"] == {
        "mode": "full",
        "reason": "first review of this PR",
    }
    assert "Incremental re-review" not in (outcome.draft.body if outcome.draft else "")

    # Switchboard's own posted review of that head is a base to start from.
    knowledge = load_knowledge(
        harness.tmp_path / "state", "r", prompts_root=harness.prompts_root
    )
    own = {
        "run_id": "run-1",
        "head_sha": repo.first_head,
        "merge_base": repo.sha("main"),
        "prompts_hash": knowledge.prompts_hash,
        "final_status": "ready",
        "findings_json": "[]",
        "coverage_json": json.dumps(
            {
                "knowledge_key": knowledge_key(
                    knowledge.prompts_hash, rules_digest(RepoRules())
                )
            }
        ),
        "github_review_url": "https://github.com/o/r/pull/7#own",
    }
    again = harness.run(Models(candidates()), previous=lambda head: own)
    assert again.outcome == "ready", again.detail
    scope = again.coverage["review_scope"]
    assert scope["mode"] == "incremental"
    assert scope["prior_run_id"] == "run-1"
    assert scope["changed_files"] == ["src/b.ts"]


def test_a_blocking_finding_outranks_a_design_call(harness: Harness) -> None:
    # The author has a commit to make, so the status says so; the design call
    # stays listed under Gated.
    rules = RepoRules(escalation=EscalationRules(owners=("lead-a", "lead-b")))
    models = Models(
        candidates(
            finding_json("a is wrong"), escalations=["changes the checkout screen"]
        )
    )
    outcome = harness.run(models, rules=rules)
    assert outcome.outcome == "ready", outcome.detail
    assert outcome.final_status == "changes-needed"
    draft = outcome.draft
    assert draft is not None
    assert "### Gated" in draft.body
    assert "blocking findings below still stand" in draft.body


def test_a_design_call_is_gated_and_names_owners_without_mention(
    harness: Harness,
) -> None:
    rules = RepoRules(escalation=EscalationRules(owners=("lead-a", "lead-b")))
    models = Models(candidates(escalations=["changes the checkout screen"]))
    outcome = harness.run(models, rules=rules)
    assert outcome.outcome == "ready", outcome.detail
    assert outcome.final_status == "gated"
    draft = outcome.draft
    assert draft is not None
    # A mention would email the owners and subscribe them to the PR.
    assert "Design and engineering calls go to lead-a, lead-b." in draft.body
    assert "@lead-a" not in draft.body and "@lead-b" not in draft.body
    assert "G1 · Needs a call (**not requested**)" in draft.body
    assert "**Nothing to code.**" in draft.body
    assert outcome.coverage["gates"] == [
        {"kind": "call", "text": "changes the checkout screen", "requested": False}
    ]
    GhGitHub(harness.gh, sleep=lambda s: None).post_review(
        REF,
        commit_id=draft.commit_id,
        release=str(outcome.release),
        body=draft.body,
        body_without_inline=draft.body_without_inline,
        comments=draft.comments,
    )
    [posted] = harness.gh.posts
    assert posted["event"] == "COMMENT"
    assert posted["commit_id"] == harness.repo.sha("feature")
    assert "lead-a, lead-b" in posted["body"]


def test_lender_check_drops_test_lender_finding(harness: Harness) -> None:
    rules = RepoRules(
        lender_check=LenderCheck(
            production=r"\b(acme|prodco)\b",
            test=r"\b(?:sandbox|acme[\s-]+testing)\b",
            categories=("pricing",),
            verify_question="Is the lender example a production lender?",
        )
    )
    models = Models(
        candidates(
            finding_json(
                "fee wrong on test", category="pricing", lender="Acme testing > 30y"
            ),
            finding_json("fee wrong", category="pricing", lender="Acme > 30y"),
        )
    )
    outcome = harness.run(models, rules=rules)
    assert outcome.outcome == "ready", outcome.detail
    assert [f.id for f in outcome.findings] == ["F2"]
    assert models.labels("codex-a") == ["reviewer", "verify-F2"]
    [dropped] = outcome.coverage["dropped"]
    assert dropped["id"] == "F1"
    assert dropped["source"] == "repo-rule"


# -- every login held, and requester context paths --------------------------------


def test_every_login_limited_is_an_unavailable_failure(harness: Harness) -> None:
    models = Models(candidates())
    models.limited = {"codex-a": {"reviewer"}, "claude-a": {"reviewer"}}
    outcome = harness.run(models)
    assert outcome.outcome == "failed"
    assert outcome.retryable
    assert outcome.unavailable
    assert [c.outcome for c in outcome.calls] == ["limited", "limited"]


def test_context_paths_outside_the_checkout_are_refused(harness: Harness) -> None:
    models = Models(candidates())
    outcome = harness.run(
        models,
        context=(
            "../../etc/passwd",
            "/etc/passwd",
            "docs/escape.md",
            "docs/spec.md",
            "docs/alias.md",
        ),
    )
    assert outcome.outcome == "ready", outcome.detail
    assert outcome.draft is not None
    body = outcome.draft.body
    for refused in ("../../etc/passwd", "/etc/passwd", "docs/escape.md"):
        assert f"context path '{refused}' refused" in body
    assert "docs/spec.md" not in body and "docs/alias.md" not in body
    # The in-tree symlink is read through to its target at the merge base.
    assert models.context == {
        "docs/alias.md": "the spec\n",
        "docs/spec.md": "the spec\n",
    }


# -- 077 F15: only the posting login's marker counts --------------------------------


def test_a_marker_planted_by_another_user_is_ignored(harness: Harness) -> None:
    head = harness.repo.sha("feature")
    planted = {
        "id": 5,
        "user": {"login": "author"},  # the PR's author, not the bot's login
        "body": f"looks done\n\n{marker_line(head, '0123456789abcdef')}",
        "html_url": "https://github.com/o/r/pull/7#planted",
    }
    harness.gh.reviews = [planted]
    outcome = harness.run(Models(candidates()))
    assert outcome.outcome == "ready", outcome.detail

    harness.gh.reviews = [{**planted, "user": {"login": POSTER}}]
    again = harness.run(Models(candidates()))
    assert again.outcome == "duplicate"
