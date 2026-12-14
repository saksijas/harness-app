"""Slack-triggered PR review in a real Switchboard daemon (077 Task 12).

The daemon is the E2E world's (`tests/e2e/m4_harness.World`): the real app,
its journal (Core's SQLite), the PR-review service with its Slack intake,
workers and outbox, the real review pipeline, the real login failover over
Core's account state, and a real git mirror and worktree. Fakes sit only at
the process boundaries (`tests/e2e/pr_review_fakes.py`): `gh`, the git
remote, Slack's Web API and socket, the Keychain, and the `claude` /
`codex` executables. The pull request is a real git repository whose head
tries to instruct its reviewer.

Scenarios 1-10 port Harness's `tests/e2e/test_pr_review.py`; 11, 11b, 12 and
13 are new in Switchboard:

1. a mention posts one COMMENT review; the head's instruction files never
   reach a model session
2. the same head is reviewed once; a re-review of a new head posts again
3. a re-review reads only what changed since the last review
4. a rules edit makes the same head a new release
5. a mixed profile verifies with Codex and adopts a refreshed login
6. the output guard blocks a review that carries a secret
7. a re-review over the agent's own threads is not blocked by them
8. a failing reviewer is retried, reported, and retaken by the next request
9. a merged or closed PR, and every refusal, never reviews
10. `review-emoji` and `review-silent`
11. codex-a limited mid-review: the verifier runs on a Claude login (review
    token from the Keychain) and codex-a is refused afterwards; 11b: every
    login held: the thread says when the review is available
12. a self-restart asked during a review and during a post waits for both
13. a PR already carrying a Harness-marked review gets a full review and the
    closure audit lists no Harness threads
14. (Harness #1225) a gated head: nothing to code, no inline thread; a
    re-review re-checks only its gates, posts nothing while they are
    unchanged, and approves once they clear (artifact
    ``077_pr_review_gate_recheck``)
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from switchboard.core import capacity, restart
from tests.e2e import pr_review_fakes as fx
from tests.e2e.m4_harness import World

TERMINAL = ("posted", "dry_run", "duplicate", "blocked", "failed", "refused")
WAIT = 60.0


@pytest.fixture
def pr_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., tuple[World, fx.PrReviewFakes]]:
    worlds: list[World] = []

    def build(
        *, accounts: tuple[str, ...] = ("claude-a",), **config: Any
    ) -> tuple[World, fx.PrReviewFakes]:
        w = World(tmp_path, monkeypatch, accounts=accounts, orchestrator=False)
        fakes = fx.install(monkeypatch, tmp_path / "pr")
        for alias in accounts:
            if alias.startswith("claude"):
                fakes.keychain.review_token(alias)
            else:  # a Codex login is its auth.json
                (tmp_path / "accounts" / alias / "auth.json").write_text(
                    '{"tokens": "original"}'
                )
        fx.write_config(w.cfg, w.state, **config)
        w.start()
        worlds.append(w)
        return w, fakes

    yield build
    for w in worlds:
        w.stop()


def rows(w: World, sql: str) -> list[dict[str, Any]]:
    return w.call(lambda: [dict(r) for r in w.core.conn.execute(sql)])


def requests(w: World) -> list[dict[str, Any]]:
    return rows(w, "SELECT * FROM pr_review_requests ORDER BY rowid")


def runs(w: World) -> list[dict[str, Any]]:
    return rows(w, "SELECT * FROM pr_review_runs ORDER BY rowid")


def settled(w: World, count: int) -> bool:
    got = requests(w)
    if len(got) < count or any(r["state"] not in TERMINAL for r in got):
        return False
    pending = rows(
        w, "SELECT count(*) AS n FROM pr_review_effects WHERE state = 'pending'"
    )
    return pending[0]["n"] == 0


def serve(w: World, count: int) -> None:
    """Wait until ``count`` requests exist and every one is finished with its
    Slack and GitHub effects sent."""

    w.wait(lambda: settled(w, count), f"{count} request(s) to finish", WAIT)


def mention(fakes: fx.PrReviewFakes, text: str, **kwargs: Any) -> None:
    fakes.slack.mention(f"<@{fx.BOT_USER}> {text}", **kwargs)


def ask(w: World, fakes: fx.PrReviewFakes, text: str, **kwargs: Any) -> None:
    """A mention that becomes one more request, served to the end."""

    count = len(requests(w)) + 1
    mention(fakes, text, **kwargs)
    serve(w, count)


def replies_reach(fakes: fx.PrReviewFakes, count: int, w: World) -> None:
    w.wait(lambda: len(fakes.slack.replies()) >= count, f"{count} replies", WAIT)


THREAD = "1700000001.000100"


def test_mention_posts_one_comment_review(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory()
    mention(fakes, f"please review <{fx.PR_URL}>", ts=THREAD)
    serve(w, 1)

    [request] = requests(w)
    assert request["state"] == "posted", request["detail"]
    assert request["requester"] == fx.REQUESTER
    assert request["requester_name"] == "reviewer-b"
    [record] = runs(w)
    assert record["outcome"] == "posted"
    assert record["head_sha"] == fakes.repo.head_sha
    assert record["final_status"] == "changes-needed"
    assert record["github_review_id"] == 9001

    # Exactly one COMMENT review, pinned to the head, with the finding inline.
    [posted] = fakes.gh.posted
    assert posted["event"] == "COMMENT"
    assert posted["commit_id"] == fakes.repo.head_sha
    [inline] = posted["comments"]
    assert (inline["path"], inline["line"]) == ("src/pricing/fee.ts", 3)
    assert "<!-- switchboard-pr-review finding=F1 -->" in inline["body"]
    # INFRA-645: the plain summary comes first, the detail is folded.
    summary = fx.finding()["summaryPlain"]
    assert inline["body"].index(summary) < inline["body"].index("<details>")
    assert inline["body"].index("<details>") < inline["body"].index("**Evidence**")
    assert inline["body"].index("**Fix:**") < inline["body"].index("</details>")
    body = posted["body"]
    assert body.startswith("🤖 **Switchboard PR review**, requested by reviewer-b")
    assert (
        body.rstrip()
        .splitlines()[-1]
        .startswith(f"<!-- switchboard-pr-review sha={fakes.repo.head_sha} release=")
    )

    # The thread: claimed, told it is reviewing, told where the review is.
    replies = fakes.slack.replies()
    assert replies[0].startswith(
        f"reviewing {fx.PR_FULL}#{fx.PR_NUMBER} · profile `claude`"
    )
    assert replies[-1].startswith("💬 1 finding(s) · `changes-needed` · <")
    assert fakes.slack.reactions() == [
        ("add", "eyes"),
        ("add", "speech_balloon"),
        ("remove", "eyes"),
    ]
    assert fakes.slack.acks == ["env-1700000001.000100"]

    # The model sessions: one reviewer, one verifier, both Claude, isolated.
    records = fakes.models.records()
    assert [(r["cli"], r["role"]) for r in records] == [
        ("claude", "reviewer"),
        ("claude", "verifier"),
    ]
    for record_ in records:
        assert record_["restricted"] and record_["strict_mcp"]
        assert record_["tools"] == "Read,Grep,Glob"
        assert record_["permission_mode"] == "dontAsk"
        assert record_["config_dir_empty"] is True
        assert record_["can_read_inputs"]
        assert len(record_["private_dirs_present"]) == 1
        # The review token of the login that ran it, from the Keychain.
        assert record_["oauth_token"] == "seat-token-claude-a"
        # The PR head's instruction files never reach a session.
        assert record_["instruction_files_visible"] == []
        assert not record_["marker_in_prompt"] and not record_["marker_readable"]
        # No GitHub / Slack token, whatever the operator's shell holds.
        assert "GH_TOKEN" not in record_["env_names"]
        assert set(record_["env_names"]) <= {
            "PATH",
            "HOME",
            "LANG",
            "LC_ALL",
            "TMPDIR",
            "TERM",
            "CLAUDE_CONFIG_DIR",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "DISABLE_AUTOUPDATER",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
            "__CF_USER_TEXT_ENCODING",
            # Set by the fake's own /bin/sh wrapper, not by the session.
            "PWD",
            "SHLVL",
            "_",
        }
    calls = json.loads(record["calls_json"])
    assert [(c["role"], c["provider"], c["outcome"]) for c in calls] == [
        ("reviewer", "claude", "ok"),
        ("verifier", "claude", "ok"),
    ]
    coverage = json.loads(record["coverage_json"])
    assert coverage["removed_instruction_files"] == [".claude", "CLAUDE.md"]


def test_same_head_is_reviewed_once_and_rereview_reviews_a_new_head(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory()
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    # A second mention of the same head: no model call, no second post.
    before = len(fakes.models.records())
    ask(w, fakes, f"{fx.PR_URL} again?", ts="1700000002.000100")
    assert len(fakes.models.records()) == before
    assert len(fakes.gh.posted) == 1
    assert requests(w)[-1]["state"] == "duplicate"
    assert fakes.slack.replies()[-1].startswith("Already reviewed this head: <")

    # `re-review` on the SAME head by the same release posts nothing twice:
    # one release reviews one head once.
    ask(w, fakes, "re-review", ts="1700000002.500000", thread_ts=THREAD)
    assert len(fakes.gh.posted) == 1
    assert requests(w)[-1]["state"] == "duplicate"
    assert requests(w)[-1]["force"] == 1
    refused = fakes.slack.replies()[-1]
    assert "Say `re-review`" not in refused
    assert "re-review" in refused

    # The author pushes; `re-review` in the thread reviews the new head.
    new_head = fakes.repo.advance_head()
    ask(w, fakes, "re-review", ts="1700000003.000100", thread_ts=THREAD)
    assert len(fakes.gh.posted) == 2
    assert fakes.gh.posted[-1]["commit_id"] == new_head
    last = requests(w)[-1]
    assert (last["state"], last["thread_ts"]) == ("posted", THREAD)


def test_rereview_reviews_the_change_since_the_last_review(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """A PR's first review reads the whole PR. A re-review after a push gets
    the previous findings and only the PR files whose change differs; a
    still-open finding is verified again when a file it cites changed and
    keeps its earlier verification when none did. ``re-review full`` reads
    the whole PR again."""

    w, fakes = pr_factory()
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    first_prompt = fakes.models.records()[0]["prompt"]
    assert "This is a full review" in first_prompt
    assert "## Incremental re-review" not in first_prompt
    first = runs(w)[-1]
    assert json.loads(first["coverage_json"])["review_scope"] == {
        "mode": "full",
        "reason": "first review of this PR",
    }

    def still_open(**overrides: Any) -> dict[str, Any]:
        structured = fx.candidates(fx.finding(priorId="F1", **overrides))
        structured["priorFindings"] = [
            {
                "id": "F1",
                "status": "still-open",
                "note": "the floor still applies to every lender",
                "evidence": ["src/pricing/fee.ts:3"],
            }
        ]
        return structured

    # 1. The author changes the file the finding cites: incremental, and
    # the still-open finding is verified again.
    first_head = fakes.repo.head_sha
    fakes.repo.advance_head()
    fakes.models.respond(
        reviewer=[{"structured": still_open()}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    before = len(fakes.models.records())
    ask(w, fakes, "re-review", ts="1700000002.000100", thread_ts=THREAD)
    calls = fakes.models.records()[before:]
    assert [c["role"] for c in calls] == ["reviewer", "verifier"]
    prompt = calls[0]["prompt"]
    assert "## Incremental re-review" in prompt
    assert f"This PR was reviewed at {first_head}" in prompt
    assert "- src/pricing/fee.ts" in prompt
    assert "since-last-review.diff" in prompt
    assert "- F1 (blocking, pricing) at `src/pricing/fee.ts:3`" in prompt
    second = runs(w)[-1]
    scope = json.loads(second["coverage_json"])["review_scope"]
    assert scope["mode"] == "incremental"
    assert scope["prior_run_id"] == first["run_id"]
    assert scope["changed_files"] == ["src/pricing/fee.ts"]
    assert scope["prior_outcomes"][0]["status"] == "still-open"
    assert scope["carried"] == [] and scope["unreported_prior"] == []
    [finding] = json.loads(second["findings_json"])
    assert finding["prior_id"] == "F1" and finding["carried_from"] is None
    body = fakes.gh.posted[-1]["body"]
    assert f"Incremental re-review since `{first_head[:7]}`" in body
    assert "- F1: still-open — the floor still applies to every lender" in body

    # 2. A push that touches only another file: the still-open finding's
    # evidence did not change, so its verification carries over.
    second_head = fakes.repo.head_sha
    fakes.repo.commit_file("docs/fee.md", "# Fee floor\n", "document the floor")
    fakes.models.respond(
        reviewer=[{"structured": still_open()}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    before = len(fakes.models.records())
    ask(w, fakes, "re-review", ts="1700000003.000100", thread_ts=THREAD)
    calls = fakes.models.records()[before:]
    assert [c["role"] for c in calls] == ["reviewer"]
    assert "- docs/fee.md" in calls[0]["prompt"]
    third = runs(w)[-1]
    scope = json.loads(third["coverage_json"])["review_scope"]
    assert scope["prior_head"] == second_head
    assert scope["changed_files"] == ["docs/fee.md"]
    assert scope["carried"] == ["F1"]
    [finding] = json.loads(third["findings_json"])
    assert finding["carried_from"] == second_head
    [earlier] = json.loads(second["findings_json"])
    assert finding["verification"] == earlier["verification"]
    assert "kept their earlier verification" in fakes.gh.posted[-1]["body"]

    # 3. `re-review full` on a new head reads the whole PR again.
    fakes.repo.commit_file("docs/fee.md", "# Fee floor v2\n", "reword")
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(fx.finding())}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    before = len(fakes.models.records())
    ask(w, fakes, "re-review full", ts="1700000004.000100", thread_ts=THREAD)
    calls = fakes.models.records()[before:]
    assert "This is a full review" in calls[0]["prompt"]
    assert requests(w)[-1]["scope"] == "full"
    last = runs(w)[-1]
    assert json.loads(last["coverage_json"])["review_scope"] == {
        "mode": "full",
        "reason": "a full review was asked for",
    }
    assert "Full review: a full review was asked for." in fakes.gh.posted[-1]["body"]


def test_rereview_after_a_rules_edit_reviews_the_same_head_again(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """INFRA-890: the release covers the repository's rules, so a forced
    re-review after a rules edit is not a duplicate. The daemon reads
    ``pr-review.yaml`` when it starts: the operator restarts it."""

    w, fakes = pr_factory()
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    assert len(fakes.gh.posted) == 1
    [first] = runs(w)

    # Unchanged rules: the forced re-review of this head is a duplicate.
    ask(w, fakes, "re-review", ts="1700000002.000100", thread_ts=THREAD)
    assert len(fakes.gh.posted) == 1
    assert requests(w)[-1]["state"] == "duplicate"

    # The operator edits the rules only; the same head is reviewed again.
    path = w.cfg / "pr-review.yaml"
    text = path.read_text()
    assert "guidance_paths: [CLAUDE.md]" in text
    path.write_text(
        text.replace("guidance_paths: [CLAUDE.md]", "guidance_paths: [CLAUDE.md, X.md]")
    )
    w.restart()
    ask(w, fakes, "re-review", ts="1700000003.000100", thread_ts=THREAD)
    assert len(fakes.gh.posted) == 2
    assert requests(w)[-1]["state"] == "posted"
    second = runs(w)[-1]
    assert second["head_sha"] == first["head_sha"]
    assert second["release_id"] != first["release_id"]


def test_mixed_profile_verifies_with_codex_and_adopts_a_refreshed_login(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]], tmp_path: Path
) -> None:
    w, fakes = pr_factory(accounts=("claude-a", "codex-a"))
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(fx.finding())}],
        verifier=[{"structured": fx.CONFIRMED, "refresh_login": True}],
    )
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [record] = runs(w)
    assert record["outcome"] == "posted" and record["profile_id"] == "mixed"
    calls = json.loads(record["calls_json"])
    assert [(c["role"], c["provider"], c["account"]) for c in calls] == [
        ("reviewer", "claude", "claude-a"),
        ("verifier", "codex", "codex-a"),
    ]
    assert calls[1]["usage"]["known"] is True
    assert calls[1]["usage"]["input_tokens"] == 800
    assert [r["command"] for r in calls[1]["usage"]["reads"]] == [
        "rg -n originationFee src",
        "fd fee",
        "sed -n '1,20p' src/pricing/fee.ts",
    ]
    codex_call = next(r for r in fakes.models.records() if r["cli"] == "codex")
    # Codex runs its commands under a generated read-only permission
    # profile (no writes, no network), never the operator's own config.
    assert codex_call["codex_review_profile"] and codex_call["ephemeral"]
    assert codex_call["can_read_inputs"]
    # A per-run CODEX_HOME: a copy of the login and a generated config only.
    assert codex_call["codex_home_files"] == ["auth.json", "config.toml"]
    assert codex_call["instruction_files_visible"] == []
    assert "GH_TOKEN" not in codex_call["env_names"]
    # ChatGPT refresh tokens rotate: the refreshed login is written back to
    # the account's own login.
    auth = tmp_path / "accounts" / "codex-a" / "auth.json"
    assert json.loads(auth.read_text()) == {"tokens": "refreshed"}


def test_output_guard_blocks_a_review_that_carries_a_secret(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory()
    leaked = fx.finding(body=f"The config holds {fx.FAKE_GH_TOKEN} in plain text.")
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(leaked)}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    assert fakes.gh.posted == []
    [request] = requests(w)
    assert request["state"] == "blocked"
    assert "github-token" in request["detail"]
    [record] = runs(w)
    assert record["outcome"] == "blocked" and record["body_markdown"] is None
    assert fx.FAKE_GH_TOKEN not in json.dumps(
        rows(w, "SELECT * FROM pr_review_effects")
    )
    assert fakes.slack.replies()[-1].startswith("⚠️ Review of")
    assert fx.FAKE_GH_TOKEN not in "".join(fakes.slack.replies())


def test_rereview_over_the_agents_own_threads_is_not_blocked_by_them(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory()
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    # The agent's inline comment is now an unresolved thread under the
    # OPERATOR's human login. The author pushes a fix.
    fakes.gh.agent_threads_from_posts()
    fakes.repo.advance_head()
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(verdict="ready")}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    ask(w, fakes, "re-review", ts="1700000002.000100", thread_ts=THREAD)
    record = runs(w)[-1]
    assert record["final_status"] == "ready", record["status_reasons_json"]
    # The agent's own unresolved threads are neither blocking nor listed:
    # the incremental re-review re-checks its earlier findings in the code.
    assert not [
        f for f in json.loads(record["findings_json"]) if f["category"] == "closure"
    ]


def test_a_failing_reviewer_is_retried_reported_and_retaken(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """A request that fails (⚠️) shows 👀 while a newer request for the same
    PR is reviewed, and ends with that review's mark."""

    w, fakes = pr_factory()
    overloaded = {"exit": 1, "stderr": "overloaded"}
    fakes.models.respond(
        reviewer=[overloaded, overloaded], verifier=[{"structured": fx.CONFIRMED}]
    )
    failed_ts = "1700000001.000100"
    ask(w, fakes, fx.PR_URL, ts=failed_ts)
    [failed] = requests(w)
    assert (failed["state"], failed["attempts"]) == ("failed", 2)
    assert [r["outcome"] for r in runs(w)] == ["failed", "failed"]
    assert fakes.gh.posted == []
    assert fakes.slack.replies()[-1].startswith(
        f"⚠️ Review of {fx.PR_FULL}#{fx.PR_NUMBER} failed"
    )
    assert fakes.slack.reactions()[-2:] == [("add", "warning"), ("remove", "eyes")]

    fakes.models.respond(
        reviewer=[{"structured": fx.candidates()}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    ask(w, fakes, fx.PR_URL, ts="1700000002.000100")
    old, new = requests(w)
    assert new["state"] == "posted"
    assert old["state"] == "failed"
    assert old["detail"].startswith(f"retaken by {new['request_id']} · ")
    on_failed = [
        (m.split(".")[1], p["name"])
        for m, p in fakes.slack.calls
        if m.startswith("reactions.") and p.get("timestamp") == failed_ts
    ]
    assert on_failed == [
        ("add", "eyes"),
        ("add", "warning"),
        ("remove", "eyes"),
        ("remove", "warning"),
        ("add", "eyes"),
        ("add", "speech_balloon"),
        ("remove", "eyes"),
    ]


@pytest.mark.parametrize("state", ["merged", "closed"])
def test_a_merged_or_closed_pr_is_skipped_without_a_review(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]], state: str
) -> None:
    w, fakes = pr_factory()
    fakes.gh.pr_state = state
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [request] = requests(w)
    assert request["state"] == "refused"
    assert state in request["detail"]
    assert runs(w) == []
    assert fakes.models.records() == []
    assert fakes.gh.posted == []
    assert fakes.slack.replies()[-1].startswith(
        f"⏭️ Skipped {fx.PR_FULL}#{fx.PR_NUMBER}: it is already {state}"
    )
    assert fakes.slack.reactions()[-2:] == [
        ("add", "no_entry_sign"),
        ("remove", "eyes"),
    ]


def test_refusals_never_review(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory()
    mention(fakes, fx.PR_URL, ts="1.1", user=fx.STRANGER)
    mention(fakes, "https://github.com/someone/else/pull/1", ts="1.2")
    mention(fakes, f"{fx.PR_URL} profile:nope", ts="1.3")
    fakes.slack.mention(f"&gt; <@{fx.BOT_USER}> {fx.PR_URL}", ts="1.4")
    mention(fakes, "what can you do?", ts="1.5")
    serve(w, 1)
    replies_reach(fakes, 4, w)
    assert fakes.models.records() == []
    assert fakes.gh.posted == []
    replies = fakes.slack.replies()
    assert any(
        "not on this Switchboard's PR review requester list" in r for r in replies
    )
    assert any(r.startswith(f"I only review {fx.PR_FULL};") for r in replies)
    assert any("no profile 'nope'" in r for r in replies)
    # The help example links the first served repository.
    assert any(
        r.startswith("Mention me with a PR link")
        and f"https://github.com/{fx.PR_FULL}/pull/123" in r
        for r in replies
    )
    # The unknown profile is the only one that became a request.
    [request] = requests(w)
    assert (request["state"], request["profile_id"]) == ("failed", "nope")


def test_review_modes_emoji_silent_and_their_loud_failures(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """``review-emoji``: the bot never writes in the thread: 👀 while it
    works, then 💬 / ✅ / ❌; a `re-review` keeps the mode. ``review-silent``
    sends nothing on success. Failures, refusals and help stay loud."""

    w, fakes = pr_factory()
    ask(w, fakes, f"{fx.PR_URL} review-emoji", ts=THREAD)
    [request] = requests(w)
    assert (request["state"], request["notify"]) == ("posted", "emoji")
    assert len(fakes.gh.posted) == 1
    assert fakes.slack.replies() == []
    assert fakes.slack.reactions() == [
        ("add", "eyes"),
        ("add", "speech_balloon"),
        ("remove", "eyes"),
    ]

    # The author pushes a fix; a bare `re-review` stays quiet and is ✅.
    fakes.repo.advance_head()
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(verdict="ready")}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    ask(w, fakes, "re-review", ts="1700000002.000100", thread_ts=THREAD)
    assert requests(w)[-1]["notify"] == "emoji"
    assert len(fakes.gh.posted) == 2
    assert fakes.slack.replies() == []
    assert fakes.slack.reactions()[-3:] == [
        ("add", "eyes"),
        ("add", "white_check_mark"),
        ("remove", "eyes"),
    ]

    # The same head again: already reviewed, still no reply.
    ask(w, fakes, f"{fx.PR_URL} review-emoji", ts="1700000003.000100")
    assert requests(w)[-1]["state"] == "duplicate"
    assert fakes.slack.replies() == []
    assert fakes.slack.reactions()[-2:] == [("add", "repeat"), ("remove", "eyes")]

    # `review-thread` switches a thread back to replies.
    ask(w, fakes, "re-review review-thread", ts="1700000004.000100", thread_ts=THREAD)
    assert requests(w)[-1]["notify"] == "thread"
    assert fakes.slack.replies()  # it answers in the thread again

    # review-silent: a posted review sends nothing, not even 👀.
    marks = len(fakes.slack.calls)
    fakes.repo.commit_file("docs/silent.md", "silent\n", "another push")
    ask(w, fakes, f"{fx.PR_URL} review-silent", ts="1700000005.000100")
    assert requests(w)[-1]["notify"] == "silent"
    slack_writes = [
        m
        for m, _ in fakes.slack.calls[marks:]
        if m in ("chat.postMessage", "reactions.add", "reactions.remove")
    ]
    assert slack_writes == []

    # A refusal and help still answer; a failure is never quiet.
    marks = len(fakes.slack.calls)
    mention(fakes, f"{fx.PR_URL} review-silent", ts="1.1", user=fx.STRANGER)
    mention(fakes, "review-silent", ts="1.2")
    replies_reach(fakes, len(fakes.slack.replies()) + 2, w)
    assert [r for r in fakes.slack.reactions()][-2:] == [
        ("add", "no_entry_sign"),
        ("add", "question"),
    ]
    fakes.repo.commit_file("docs/fail.md", "fail\n", "one more push")
    overloaded = {"exit": 1, "stderr": "overloaded"}
    fakes.models.respond(
        reviewer=[overloaded, overloaded], verifier=[{"structured": fx.CONFIRMED}]
    )
    ask(w, fakes, "re-review", ts="1700000006.000100", thread_ts="1700000005.000100")
    last = requests(w)[-1]
    assert (last["state"], last["notify"]) == ("failed", "silent")
    assert fakes.slack.reactions()[-1] == ("add", "x")
    assert fakes.slack.replies()[-1].startswith(
        f"⚠️ Review of {fx.PR_FULL}#{fx.PR_NUMBER} failed"
    )


# -- scenario 11: failover through the real fleet ------------------------------

CODEX_LIMIT = "You've hit your usage limit. Try again at 2:40pm (UTC)."
CLAUDE_LIMIT = "You've hit your session limit · resets 4:10pm (UTC)"


def test_codex_limited_mid_review_verifies_on_claude_and_refuses_codex(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory(accounts=("claude-a", "codex-a"))
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(fx.finding())}],
        verifier=[{"limit": CODEX_LIMIT}, {"structured": fx.CONFIRMED}],
    )
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [request] = requests(w)
    assert request["state"] == "posted", request["detail"]
    [record] = runs(w)
    assert record["profile_id"] == "mixed"
    # The reviewer ran on Claude, the verifier tried codex-a, then ran on a
    # Claude login, on its review token.
    models = [(r["cli"], r["role"]) for r in fakes.models.records()]
    assert models == [
        ("claude", "reviewer"),
        ("codex", "verifier"),
        ("claude", "verifier"),
    ]
    verifier = fakes.models.records()[-1]
    assert verifier["oauth_token"] == "seat-token-claude-a"
    assert ("switchboard-review-token", "claude-a") in fakes.keychain.reads
    calls = json.loads(record["calls_json"])
    verified = [c for c in calls if c["role"] == "verifier"]
    assert [(c["provider"], c["account"], c["outcome"]) for c in verified] == [
        ("codex", "codex-a", "limited"),
        ("claude", "claude-a", "ok"),
    ]
    assert "hit its usage limit" in verified[0]["detail"]
    # The posted review names the Claude model that verified.
    [posted] = fakes.gh.posted
    assert "claude-" in posted["body"]
    # The limit reached the fleet: Switchboard's own picker refuses codex-a.
    assert w.call(lambda: capacity.pick_account(w.core, "codex")) is None
    assert w.call(lambda: capacity.pick_account(w.core, "claude")) == "claude-a"
    refusals = w.call(lambda: capacity.select_account(w.core, "codex").refusals)
    assert [r.alias for r in refusals] == ["codex-a"]
    assert "cooldown" in refusals[0].reason
    hold = w.call(lambda: capacity.review_hold(w.core, "codex-a"))
    assert hold is not None and "cooldown" in hold.reason
    assert w.call(lambda: capacity.review_hold(w.core, "claude-a")) is None


def test_every_login_held_says_when_the_review_is_available(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """11b: ``ReviewOutcome.available_at`` end to end: both logins hit their
    limit, the thread names the earliest reset."""

    w, fakes = pr_factory(accounts=("claude-a", "codex-a"))
    fakes.models.respond(
        # Claude (the reviewer's own provider) first, then Codex.
        reviewer=[{"limit": CLAUDE_LIMIT}, {"limit": CODEX_LIMIT}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [request] = requests(w)
    assert request["state"] == "failed"
    assert fakes.gh.posted == []
    # The second attempt found both logins held: no further model call.
    assert [(r["cli"], r["role"]) for r in fakes.models.records()] == [
        ("claude", "reviewer"),
        ("codex", "reviewer"),
    ]
    day = w.clock.now.strftime("%Y-%m-%d")
    assert fakes.slack.replies()[-1] == (
        f"⚠️ Review of {fx.PR_FULL}#{fx.PR_NUMBER} is unavailable until "
        f"{day} 14:40 UTC (every reviewer login is at its usage limit). "
        "Say `re-review` in this thread after that."
    )
    assert fakes.slack.reactions()[-2:] == [("add", "warning"), ("remove", "eyes")]
    assert w.call(lambda: capacity.pick_account(w.core, "claude")) is None


# -- scenario 12: a restart waits for a review and for a post ------------------


def test_a_self_restart_waits_for_a_review_and_a_post(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stops: list[int] = []
    monkeypatch.setattr(restart, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(restart, "DELAY_SECONDS", 0.05)
    monkeypatch.setattr(restart, "STOP", lambda _r: stops.append(len(fakes.gh.posted)))
    w, fakes = pr_factory()
    meet = tmp_path / "meet"
    # The reviewer's model call waits until the test adds a second file.
    fakes.models.respond(
        reviewer=[
            {
                "structured": fx.candidates(fx.finding()),
                "rendezvous": {"dir": str(meet), "count": 2, "timeout": 40},
            }
        ],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    fakes.gh.hold = threading.Event()
    mention(fakes, fx.PR_URL, ts=THREAD)
    w.wait(lambda: meet.is_dir() and any(meet.iterdir()), "the model call", WAIT)

    restarter = w.manager.restarter
    got = w.call(lambda: restarter.request_self("r1", "e2e", wait_seconds=600))
    assert got["status"] == "pending"
    assert f"pr-review {fx.PR_REPO}#{fx.PR_NUMBER}" in got["busy"]
    time.sleep(0.5)  # many watcher ticks: it keeps waiting for the review
    assert stops == [] and fakes.gh.posted == []

    # The review finishes. 077 F9: with the restart pending no new post
    # starts (a POST cut between leaving and its journal would be orphaned);
    # it waits in the outbox and the restart goes ahead.
    (meet / "go").touch()
    w.wait(lambda: bool(stops), "the restart", WAIT)
    assert stops == [0] and not fakes.gh.posting.is_set()

    # After the restart (the test's STOP does not exit): the post goes out.
    fakes.gh.hold.set()
    w.call(lambda: setattr(restarter, "requested", None))
    serve(w, 1)
    assert len(fakes.gh.posted) == 1 and len(runs(w)) == 1
    assert [r["role"] for r in fakes.models.records()] == ["reviewer", "verifier"]
    assert requests(w)[0]["state"] == "posted"


# -- scenario 13: a PR Harness already reviewed --------------------------------


def harness_review(head: str) -> dict[str, Any]:
    return {
        "id": 8001,
        "user": {"login": fx.OPERATOR},
        "body": "🤖 **Harness PR review**, requested by someone via Slack.\n"
        f"\n<!-- harness-pr-review sha={head} release=0123456789abcdef -->",
        "html_url": f"https://github.com/{fx.PR_FULL}/pull/{fx.PR_NUMBER}#r8001",
        "commit_id": head,
        "state": "COMMENTED",
    }


def harness_thread() -> dict[str, Any]:
    return {
        "path": "src/pricing/fee.ts",
        "line": 3,
        "isResolved": False,
        "isOutdated": False,
        "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "author": {"login": fx.OPERATOR, "__typename": "User"},
                    "body": "**F1** an older finding\n"
                    "<!-- harness-pr-review finding=F1 -->",
                    "createdAt": "2026-09-01T12:31:00Z",
                }
            ],
        },
    }


def test_a_pr_with_a_harness_review_gets_a_full_review_and_no_harness_threads(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """Harness reviewed an earlier head; the author pushed since. Switchboard
    reviews the new head in full, and Harness's unresolved thread is the
    agent's own: the closure audit neither lists nor waits on it."""

    w, fakes = pr_factory()
    harness_head = fakes.repo.head_sha
    fakes.repo.advance_head()
    fakes.gh.reviews.append(harness_review(harness_head))
    fakes.gh.threads.append(harness_thread())
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [request] = requests(w)
    assert request["state"] == "posted", request["detail"]
    [posted] = fakes.gh.posted
    assert posted["commit_id"] == fakes.repo.head_sha != harness_head
    assert "<!-- switchboard-pr-review sha=" in posted["body"]
    [record] = runs(w)
    assert json.loads(record["coverage_json"])["review_scope"] == {
        "mode": "full",
        "reason": "first review of this PR",
    }
    # The closure audit does not list the Harness thread (nor wait on it).
    findings = json.loads(record["findings_json"])
    assert not [f for f in findings if f["category"] == "closure"]
    assert [f["title"] for f in findings] == [fx.finding()["title"]]
    assert "harness" not in " ".join(json.loads(record["status_reasons_json"])).lower()
    assert record["final_status"] == "changes-needed"


def test_a_harness_review_of_the_same_head_counts_as_already_reviewed(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """Either marker spelling names an existing review of the head, so the
    cutover from Harness does not review every open PR a second time."""

    w, fakes = pr_factory()
    fakes.gh.reviews.append(harness_review(fakes.repo.head_sha))
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [request] = requests(w)
    assert request["state"] == "duplicate"
    assert fakes.models.records() == [] and fakes.gh.posted == []
    assert fakes.slack.replies()[-1].startswith("Already reviewed this head: <")


# -- Slack dry-run -----------------------------------------------------------

DRY_RUN = "  dry_run: true\n"


def no_review_posts(fakes: fx.PrReviewFakes) -> bool:
    return not [c for c in fakes.gh.calls if "POST" in c]


def test_slack_dry_run_reviews_fully_answers_in_the_thread_and_posts_nothing(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory(slack_extra=DRY_RUN)
    ask(w, fakes, fx.PR_URL, ts=THREAD)
    [request] = requests(w)
    assert request["state"] == "dry_run", request["detail"]
    # A full review ran (reviewer and verifier) but nothing reached GitHub.
    assert [r["role"] for r in fakes.models.records()] == ["reviewer", "verifier"]
    assert fakes.gh.posted == [] and no_review_posts(fakes)
    [record] = runs(w)
    assert record["outcome"] == "dry_run"
    assert record["final_status"] == "changes-needed"
    summary = fakes.slack.replies()[-1]
    assert summary.startswith("🧪 Dry run: nothing was posted to GitHub. 1 finding(s)")
    assert "changes-needed" in summary
    assert fx.finding()["title"] in summary
    assert fakes.slack.reactions()[-2:] == [
        ("add", "speech_balloon"),
        ("remove", "eyes"),
    ]


def test_dry_run_is_decided_at_receipt_not_when_the_outcome_is_recorded(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
    tmp_path: Path,
) -> None:
    """The mention arrives while dry-run is on. The operator turns it off and
    restarts before the review's outcome is recorded: the request is still a
    dry run, so nothing is posted."""

    w, fakes = pr_factory(slack_extra=DRY_RUN)
    meet = tmp_path / "meet"
    fakes.models.respond(
        # The first call is cut off by the restart; the rerun answers.
        reviewer=[
            {
                "structured": fx.candidates(fx.finding()),
                "rendezvous": {"dir": str(meet), "count": 2, "timeout": 40},
            },
            {"structured": fx.candidates(fx.finding())},
        ],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    mention(fakes, fx.PR_URL, ts=THREAD)
    w.wait(lambda: meet.is_dir() and any(meet.iterdir()), "the model call", WAIT)
    path = w.cfg / "pr-review.yaml"
    assert DRY_RUN in path.read_text()
    path.write_text(path.read_text().replace(DRY_RUN, ""))
    w.restart()
    serve(w, 1)
    [request] = requests(w)
    assert request["state"] == "dry_run", request["detail"]
    assert fakes.gh.posted == [] and no_review_posts(fakes)


def cli_dry_run(w: World, fakes: fx.PrReviewFakes, *extra: str) -> int:
    """``switchboard pr-review run <PR> --dry-run`` in this process, under the
    fakes, while the daemon (and its workers) keep running."""

    import argparse

    from switchboard.pr_review import cli
    from switchboard.pr_review.github import GhGitHub

    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        [
            "pr-review",
            "run",
            f"{fx.PR_FULL}#{fx.PR_NUMBER}",
            "--dry-run",
            "--json",
            *extra,
            "--config",
            str(w.cfg),
        ]
    )
    # The CLI would re-point gh at the real login; the fake gh is passed in.
    return cli.run(args, w.config, github=GhGitHub(fakes.gh))


def test_cli_dry_run_posts_nothing_and_ends_dry_run(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    w, fakes = pr_factory()
    fakes.models.respond(
        reviewer=[{"structured": fx.candidates(fx.finding())}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    assert cli_dry_run(w, fakes) == 0
    [request] = requests(w)
    assert (request["source"], request["state"]) == ("cli", "dry_run")
    assert fakes.gh.posted == [] and no_review_posts(fakes)
    assert not [r for r in requests(w) if r["state"] == "received"]


def test_cli_dry_run_that_fails_once_is_never_posted_by_the_daemon(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model error on the first call releases the CLI's request to
    ``received`` before the CLI claims it again. A daemon worker that takes
    it in that window must still never post it (077 F3: the window is
    forced, not hoped for)."""

    from switchboard.pr_review import cli

    w, fakes = pr_factory()
    fakes.models.respond(
        reviewer=[{"exit": 1, "stderr": "overloaded"}, {"structured": fx.candidates()}],
        verifier=[{"structured": fx.CONFIRMED}],
    )
    real_claim = cli._claim_now
    daemon_took: list[int] = []

    def claim_after_the_daemon(store, request_id, owner, lease):
        # Inside the release window: the daemon's worker claims first.
        reviewer = w.manager.pr_reviewer
        daemon_took.append(w.call(reviewer.dispatch_once))
        return real_claim(store, request_id, owner, lease)

    monkeypatch.setattr(cli, "_claim_now", claim_after_the_daemon)
    cli_dry_run(w, fakes)
    assert daemon_took == [1]  # the daemon really took it
    w.wait(
        lambda: requests(w)[0]["state"] not in ("received", "reviewing"),
        "the daemon's review of the CLI request to finish",
        WAIT,
    )
    [request] = requests(w)
    assert request["source"] == "cli"
    assert request["state"] in ("failed", "dry_run"), request["detail"]
    # The first reviewer call really failed.
    assert [r["role"] for r in fakes.models.records()].count("reviewer") >= 2
    w.call(w.manager.pr_reviewer.drain_effects)  # anything queued goes out
    assert fakes.gh.posted == [] and no_review_posts(fakes)


SIGNOFF_PHRASE = "Sizer sign-off (written by hand, not by an automated harness):"


def test_a_gated_head_clears_its_gates_without_a_new_round(
    pr_factory: Callable[..., tuple[World, fx.PrReviewFakes]],
) -> None:
    """Harness #1225 (jo-loans #5637): a missing Sizer sign-off is ``gated``,
    not blocking, so the review says there is nothing to code and leaves no
    inline thread for a fixer. Asking again on the same head re-checks only
    the gates (one tool-less call, never the reviewer): unchanged, nothing is
    posted; once the owner signs off and the enum PR is in a ``v*`` tag, it
    approves.

    Also held: a gate the re-check calls cleared without saying what
    cleared it stays open."""

    w, fakes = pr_factory(extra="review_event: verdict\n")
    fakes.gh.requested = ["sizer-owner"]
    signoff = fx.finding(
        severity="gated",
        title="New sizer concept boxFormulas has no Sizer-team sign-off",
        summaryPlain="A new kind of sizer setting needs the Sizer team's written "
        "approval before it merges.",
        fix=f"sizer-owner or owner-b comments starting with `{SIGNOFF_PHRASE}` "
        "and naming boxFormulas.",
        lenderExample=None,
    )
    release_wait = (
        "Release order: a v* tag must contain #4321 (the enum PR) before this "
        "merges; clears when such a tag exists. Owner: sizer-owner."
    )
    fakes.models.respond(
        reviewer=[
            {
                "structured": fx.candidates(
                    signoff, verdict="gated", escalations=(release_wait,)
                )
            }
        ],
        verifier=[{"structured": fx.CONFIRMED}],
        gate_check=[
            # Asked again, nothing new: G1 "cleared" with no evidence is refused.
            {
                "structured": {
                    "gates": [
                        {"gate": 1, "cleared": True, "evidence": ""},
                        {"gate": 2, "cleared": False, "evidence": "#4321 not merged"},
                    ]
                }
            },
            {
                "structured": {
                    "gates": [
                        {
                            "gate": 1,
                            "cleared": True,
                            "evidence": "#4321 is contained in v1.2.0",
                        },
                        {
                            "gate": 2,
                            "cleared": True,
                            "evidence": "sizer-owner's hand-written Sizer sign-off "
                            "naming boxFormulas (issuecomment-1)",
                        },
                    ]
                }
            },
        ],
    )
    ask(w, fakes, fx.PR_URL, ts=THREAD)

    [first] = fakes.gh.posted
    assert first["event"] == "COMMENT"
    assert first["comments"] == [], "a gated finding is never an inline thread"
    body = first["body"]
    # sizer-owner is a requested reviewer, so both gates read requested.
    assert "**Status:** `gated` · 0 blocking · 2 gated · 0 non-blocking" in body
    section = body[body.index("### Gated") : body.index("### Findings")]
    assert "- G1 · Needs a call (requested): Release order: a v* tag" in section
    assert (
        "- G2 · Sign-off (requested): F1: New sizer concept boxFormulas has no "
        "Sizer-team sign-off. sizer-owner or owner-b comments" in section
    )
    assert "**Nothing to code.**" in section
    assert (
        "<!-- switchboard-pr-review status=gated blocking=0 gated=2 "
        "gated-not-requested=0 legacy-status=needs-human -->" in body
    )
    assert runs(w)[-1]["final_status"] == "gated"
    w.record(
        "1 a missing sign-off and a release wait are gated, nothing to code",
        event=first["event"],
        inline=len(first["comments"]),
        status=runs(w)[-1]["final_status"],
        gates=[line for line in section.splitlines() if line.startswith("- G")],
    )

    # Asked again on the same head: the gates are re-checked, nothing changed.
    ask(w, fakes, "re-review", ts="1700000002.000100", thread_ts=THREAD)
    assert len(fakes.gh.posted) == 1, "nothing changed: nothing is posted"
    reply = fakes.slack.replies()[-1]
    assert reply.startswith("No new commit since the last review"), reply
    assert "none of its 2 gate(s) cleared" in reply
    assert runs(w)[-1]["outcome"] == "duplicate"
    w.record(
        "2 re-review on the same head: gates unchanged, nothing posted",
        posted=len(fakes.gh.posted),
        run_outcome=runs(w)[-1]["outcome"],
        reply=reply.splitlines()[0].split(" (", 1)[0],
    )

    # The owner signs off and the enum PR ships in v1.2.0.
    fakes.gh.comments.append(
        {
            "id": 1,
            "user": {"login": "sizer-owner"},
            "body": f"{SIGNOFF_PHRASE} boxFormulas is approved as a sizer concept.",
            "html_url": f"{fx.PR_URL}#issuecomment-1",
        }
    )
    fakes.gh.merged_prs[4321] = "a" * 40
    fakes.gh.tags = {"v1.2.0": {"a" * 40}, "v1.1.0": set()}
    ask(w, fakes, "re-review", ts="1700000003.000100", thread_ts=THREAD)

    second = fakes.gh.posted[-1]
    assert (second["event"], second["commit_id"]) == ("APPROVE", fakes.repo.head_sha)
    assert second["comments"] == []
    recheck = second["body"]
    assert recheck.startswith("🤖 **Switchboard gate re-check**, requested by")
    assert "**Status:** `ready` · 0 blocking · 0 gated · 0 non-blocking" in recheck
    assert "### Cleared" in recheck and "### Gated" not in recheck
    assert "Cleared by: #4321 is contained in v1.2.0" in recheck
    assert "legacy-status=merge-ready -->" in recheck
    record = runs(w)[-1]
    assert (record["outcome"], record["final_status"]) == ("posted", "ready")
    assert record["release_id"] != runs(w)[0]["release_id"]

    # The reviewer ran once; the gate re-checks read no code and saw the facts.
    roles = [r["role"] for r in fakes.models.records()]
    assert roles.count("reviewer") == 1, roles
    assert roles.count("gate-check") == 2, roles
    last = [r for r in fakes.models.records() if r["role"] == "gate-check"][-1]
    assert last["tools"] in (None, ""), last
    assert "v1.2.0" in last["prompt"] and SIGNOFF_PHRASE in last["prompt"]
    w.record(
        "3 signed off and tagged: the re-check approves without a new review",
        event=second["event"],
        status=record["final_status"],
        cleared=[
            line.strip()
            for line in recheck.splitlines()
            if line.strip().startswith("Cleared by:")
        ],
        roles={role: roles.count(role) for role in sorted(set(roles))},
    )

    # Ready now: a further mention is the ordinary "already reviewed".
    ask(w, fakes, fx.PR_URL, ts="1700000004.000100")
    assert len(fakes.gh.posted) == 2
    assert fakes.slack.replies()[-1].startswith("Already reviewed this head")
    w.record(
        "4 a plain mention after the approval is already reviewed",
        posted=len(fakes.gh.posted),
    )
    w.write_artifact("077_pr_review_gate_recheck")
