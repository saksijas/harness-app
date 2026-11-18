"""088 R2: the bridge's `rule` verb, run as its own process against the
contract fake (tests/fixtures/fake_crew_contract.py). What crew itself reads
from the written comment is tested against the real crew.py in
test_crew_bridge_rule_real.py; this file tests the order of the steps and
every refusal.

Ways it can fail, written first:
1. a rule name is gone from crew: it must exit 4 and write nothing;
2. no LINEAR_API_KEY, or no Slack user to name the actor: exit 2, nothing
   written (the name is never taken from config);
3. an unknown ask id, or a Linear read error: exit 2, nothing written;
4. a comment holding two asks is ruled on the wrong one: refuse, and take
   `--subject` to pick one;
5. a closed issue, or an ask someone else already ruled: refused, nothing
   written (`already ruled`);
6. a person who is neither an owner nor a backup rules: refused; a backup
   (a re-addressed ask) may;
7. `--default` on a T2 ask, or on an ask with no default, writes anything;
8. crew's lint refuses the line after the comment is written (it must run
   first);
9. the Linear write is unsure (it may have landed): the line must not be
   posted, and the result says `error`;
10. Slack is down after the comment: the comment stays, the result says
    `slack: error` with crew's reason and exits 1; the rerun writes no
    second comment and posts the line once.
"""

import json

from tests.test_crew_bridge import ask, bridge, checkout

ENV = {"LINEAR_API_KEY": "lin-key", "SLACK_USER_TOKEN": "xoxp-1"}
KEY_PREFIX = "Key rule:NEW-1:"


def issues(*comments):
    return [{"identifier": "NEW-1", "comments": list(comments)}]


T2 = ask("c-1", "NEW-1 Q1", "Ship it?", ["Mustafa"])
T1 = ask("c-2", "NEW-1 Q2", "Name it?", ["Mustafa"], tier="T1", default="snake")


def written(repo):
    path = repo / ".fake_linear.json"
    if not path.exists():
        return []
    doc = json.loads(path.read_text())
    return [c for i in doc for c in i["comments"] if "body" in c]


def posted(repo):
    path = repo / ".fake_posted.json"
    return json.loads(path.read_text()) if path.exists() else []


def rule(repo, *args, env=ENV):
    return bridge(repo, "rule", *args, env=env)


def test_rule_writes_comment_then_posts_line(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2)})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 0, out
    assert out == {
        "linear": "ok", "slack": "posted",
        "ruling": "ruled NEW-1 Q1: yes (Mustafa, in writing)",
        "line": "ruled <@U1> NEW-1 Q1: yes (Mustafa, in writing)",
        "reason": None,
    }  # fmt: skip
    (comment,) = written(repo)
    first, key = comment["body"].splitlines()
    assert first == out["ruling"] and key.startswith(KEY_PREFIX)
    assert posted(repo) == [[out["line"], key.removeprefix("Key ")]]


# 1
def test_missing_rule_name_exits_4_nothing_written(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2), "missing": ["claimed_comment"]})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 4 and out["missing"] == ["claimed_comment"]
    assert written(repo) == [] and posted(repo) == []


# 2
def test_no_key_or_no_person_exits_2(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2)})
    code, out = rule(repo, "c-1", "--answer", "yes", env={"SLACK_USER_TOKEN": "x"})
    assert (code, out["reason"]) == (2, "host: credential LINEAR_API_KEY")
    code, out = rule(repo, "c-1", "--answer", "yes", env={"LINEAR_API_KEY": "k"})
    assert (code, out["reason"]) == (2, "host: credential SLACK_USER_TOKEN")
    assert (out["linear"], out["slack"]) == ("skipped", "skipped")
    (tmp_path / "platform").rename(tmp_path / "old")
    repo = checkout(tmp_path, {"issues": issues(T2), "user_id": "U9"})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 1 and "U9 is not in crew's HANDLES" in out["reason"]
    assert written(repo) == []


# 3
def test_unknown_ask_or_linear_error_exits_2(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2)})
    code, out = rule(repo, "c-404", "--answer", "yes")
    assert code == 2
    assert out["reason"] == "Linear: no ask comment c-404; nothing written"
    (tmp_path / "platform").rename(tmp_path / "old")
    repo = checkout(tmp_path, {"issues": issues(T2), "mode": "linear_error"})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert (code, out["reason"]) == (2, "Linear HTTP 401; nothing written")


# 4
def test_comment_with_two_asks_needs_subject(tmp_path):
    a = ask("c-7", "NEW-1 #7 at abc1234 money-path", "verdict?", ["Mustafa"])
    b = ask("c-7", "NEW-1 #7 at abc1234 security", "verdict?", ["Mustafa"])
    repo = checkout(tmp_path, {"issues": issues(a, b)})
    code, out = rule(repo, "c-7", "--answer", "approve")
    assert code == 1
    assert out["reason"].startswith("comment c-7 holds 2 asks")
    assert written(repo) == []
    code, out = rule(repo, "c-7", "--answer", "approve", "--subject", b["subject"])
    assert code == 0, out
    assert (
        out["ruling"]
        == "ruled NEW-1 #7 at abc1234 security: approve (Mustafa, in writing)"
    )


# 5
def test_closed_issue_and_already_ruled_refused(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2), "issue_state": "completed"})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert (code, out["reason"]) == (1, "NEW-1 is completed")
    (tmp_path / "platform").rename(tmp_path / "old")
    other = {"commentId": "c-3", "kind": "ruled", "subject": "NEW-1 Q1"}
    repo = checkout(tmp_path, {"issues": issues(T2, other)})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 1
    assert out == {
        "linear": "skipped", "slack": "skipped", "ruling": None, "line": None,
        "reason": "already ruled",
    }  # fmt: skip
    assert written(repo) == [] and posted(repo) == []


# 6
def test_owner_or_backup_only(tmp_path):
    to_willy = ask("c-1", "NEW-1 Q1", "Ship it?", ["Willy"])
    repo = checkout(tmp_path, {"issues": issues(to_willy)})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 1
    assert out["reason"] == (
        "Mustafa is not an owner or a backup of NEW-1 Q1 (owners: Willy; backups: none)"
    )
    assert written(repo) == []
    (tmp_path / "platform").rename(tmp_path / "old")
    to_michael = ask("c-1", "NEW-1 Q1", "Ship it?", ["Michael"])
    repo = checkout(tmp_path, {"issues": issues(to_michael), "user_id": "U2"})
    code, out = rule(repo, "c-1", "--answer", "yes")  # Dhaval, Michael's backup
    assert code == 0, out
    assert out["ruling"] == "ruled NEW-1 Q1: yes (Dhaval, in writing)"


# 7
def test_default_rules(tmp_path):
    no_default = ask("c-3", "NEW-1 Q3", "Size?", ["Mustafa"], tier="T1")
    repo = checkout(tmp_path, {"issues": issues(T2, T1, no_default)})
    code, out = rule(repo, "c-1", "--default")
    assert (code, out["reason"]) == (1, "A T2 ask has no default")
    code, out = rule(repo, "c-3", "--default")
    assert (code, out["reason"]) == (1, "That ask has no default")
    assert written(repo) == []
    code, out = rule(repo, "c-2", "--default", "--answer", "ignored")
    assert code == 0, out
    assert out["ruling"] == "ruled NEW-1 Q2: snake (Mustafa, in writing)"


# 8
def test_lint_refusal_writes_nothing(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2), "lint_refuse": True})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 1
    assert out["reason"] == "crew refuses the line: refused: not a line"
    assert out["line"] and written(repo) == [] and posted(repo) == []


# 9
def test_unsure_write_posts_no_line(tmp_path):
    repo = checkout(tmp_path, {"issues": issues(T2), "mode": "linear_unsure"})
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 1
    assert (out["linear"], out["slack"]) == ("error", "skipped")
    assert out["reason"].startswith("Linear unreachable (timeout)")
    assert posted(repo) == []


# 10
def test_slack_down_then_rerun_posts_once(tmp_path):
    scenario = {"issues": issues(T2), "mode": "slack_down"}
    repo = checkout(tmp_path, scenario)
    code, out = rule(repo, "c-1", "--answer", "yes")
    assert code == 1
    assert (out["linear"], out["slack"]) == ("ok", "error")
    assert out["reason"].startswith("slack unreachable")
    scenario["mode"] = "ok"
    (repo / ".fake_crew.json").write_text(json.dumps(scenario))
    code, again = rule(repo, "c-1", "--answer", "something else")
    assert code == 0, again
    assert (again["linear"], again["slack"]) == ("skipped", "posted")
    assert again["line"] == out["line"]  # the line of the comment on Linear
    code, third = rule(repo, "c-1", "--answer", "yes")
    assert (code, third["slack"]) == (0, "duplicate")
    assert len(written(repo)) == 1 and len(posted(repo)) == 1
