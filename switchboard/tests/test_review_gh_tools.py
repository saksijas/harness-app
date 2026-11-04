"""055 Task 4: the verdict's GitHub keys and the builder's thread replies
(spec D2, D6).

Failure modes, written before the code (AGENTS.md):
1. a verdict without the new keys changes shape (flag-off worlds change);
2. a finding with a bad severity, a line without a path, an absolute or
   `..` path, too many findings, or a number below 1 is accepted;
3. an author (Pair) verdict accepts the reviewer's keys;
4. the composed builder can reply in another PR's thread, another repo's,
   with another field, or before the task has a PR;
5. the compose verdict tool's schema does not offer the keys.
"""

from pathlib import Path

import pytest

from switchboard.runtimes import pair_guard, worker_tools
from switchboard.runtimes.pair_context import PairContext

GOOD = {"severity": "Important", "path": "app/a.py", "line": 3, "text": "x"}


def body(**args):
    return worker_tools.pair_body("verdict", "reviewer", {"kind": "changes", **args})


def test_plain_verdict_is_unchanged():
    assert body(text="t") == {"kind": "changes", "text": "t"}


def test_keys_are_checked_and_kept():
    got = body(
        findings=[GOOD, {"severity": "Minor", "text": "general"}],
        accept=[1, 2], followups=[{"n": 3, "text": "still fails"}],
    )  # fmt: skip
    assert got["findings"][1] == {"severity": "Minor", "text": "general",
                                  "path": None, "line": None}  # fmt: skip
    assert got["accept"] == [1, 2] and got["followups"][0]["n"] == 3


@pytest.mark.parametrize(
    "args",
    [
        {"findings": [{**GOOD, "severity": "Nit"}]},
        {"findings": [{"severity": "Minor", "line": 3, "text": "x"}]},
        {"findings": [{**GOOD, "path": "/etc/passwd"}]},
        {"findings": [{**GOOD, "path": "app/../x"}]},
        {"findings": [{**GOOD, "text": ""}]},
        {"findings": [{**GOOD, "extra": 1}]},
        {"findings": [GOOD] * 21},
        {"accept": [0]},
        {"accept": [True]},
        {"followups": [{"n": 1}]},
    ],
)
def test_bad_keys_are_refused(args):
    with pytest.raises(ValueError):
        body(**args)


def test_author_verdict_refuses_them():
    with pytest.raises(ValueError):
        worker_tools.pair_body("verdict", "author", {"kind": "agree", "accept": [1]})


def test_compose_schema_offers_them():
    (spec,) = [t for t in worker_tools.codex_compose_tools("review")
               if t["name"] == "verdict"]  # fmt: skip
    props = spec["inputSchema"]["properties"]
    assert {"findings", "accept", "followups"} <= set(props)
    assert spec["inputSchema"]["required"] == ["kind"]


def ctx(tmp_path: Path, pr: int | None = 12) -> PairContext:
    return PairContext(
        task_id="t_1", repo_slug="o/r", default_branch="main", pr_number=pr,
        cwd=tmp_path, scratch=(tmp_path / ".switchboard",),
    )  # fmt: skip


REPLY = "gh api -X POST repos/{slug}/pulls/{n}/comments/9/replies -f {field}=x"


def test_builder_may_reply_in_its_own_pr_only(tmp_path):
    def check(slug="o/r", n=12, field="body", pr=12):
        cmd = REPLY.format(slug=slug, n=n, field=field)
        return pair_guard.check_command(cmd, ctx(tmp_path, pr))

    assert check().verdict == "allow"
    assert check(n=13).verdict == "deny"
    assert check(slug="x/y").verdict == "deny"
    assert check(field="commit_id").verdict == "deny"
    got = check(pr=None)
    assert got.verdict == "deny" and "no pull request yet" in got.reason
    comment = "gh api -X POST repos/o/r/issues/12/comments -f body=x"
    assert pair_guard.check_command(comment, ctx(tmp_path)).verdict == "allow"
