"""088 R1: the protocol bridge (crew_bridge/bridge.py), run as its own process
against a fake scripts/crew/crew.py that has only the contract's names.

Ways it can fail, written first:
1. the checkout has no scripts/crew/crew.py: check must exit 4 naming it;
2. crew.py raises (or exits) at import: a reason, never a traceback as data;
3. crew renamed or dropped a name the bridge calls: check exits 4 listing
   every missing name, and needs runs check first, so no Linear read happens;
4. crew reshaped a function (its parameters): check names it with the shape
   the bridge expects;
5. an item from crew lacks a field NeedsDoc carries: exit 4, nothing listed;
6. askId is wrong: it must be the ask's own comment id, a closed ask is
   absent, and a re-addressed copy's backups get the copy's id;
7. needs leaks a field crew does not have (title, url, rec) or invents one;
8. no LINEAR_API_KEY, or a Linear error: exit 2 with a reason, no doc;
9. a partial read: exit 1 with the doc and its unread lines;
10. crew prints to stdout: the bridge's stdout stays one JSON object;
11. an unexpected crew exception: exit 2 with a reason, not a crash;
12. alarms come from another state dir than CREW_STATE_DIR;
13. whoami: no token (2), Slack refuses (1), a user crew does not know (1);
14. lint: crew's refusal is passed through, exit 1;
15. the daemon imports crew (it must never).
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from switchboard.core.crew_platform import BRIDGE

FAKE = Path(__file__).parent / "fixtures" / "fake_crew_contract.py"


def checkout(tmp_path: Path, scenario: dict | None = None, script=True) -> Path:
    repo = tmp_path / "platform"
    (repo / "scripts" / "crew").mkdir(parents=True)
    if script:
        shutil.copy(FAKE, repo / "scripts" / "crew" / "crew.py")
    (repo / ".fake_crew.json").write_text(json.dumps(scenario or {}))
    return repo


def bridge(repo: Path, *args: str, env: dict | None = None, state=None):
    base = {"PATH": os.environ.get("PATH", ""), "HOME": str(repo.parent)}
    base["CREW_STATE_DIR"] = str(state or repo.parent / "state" / "crew")
    proc = subprocess.run(
        [sys.executable, "-I", str(BRIDGE), "--repo", str(repo), *args],
        capture_output=True, text=True, cwd=repo, env={**base, **(env or {})},
        timeout=30, check=False,
    )  # fmt: skip
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        pytest.fail(f"stdout is not one JSON object: {proc.stdout!r} {proc.stderr}")
    return proc.returncode, out


KEY = {"LINEAR_API_KEY": "lin-key"}


def ask(cid, subject, question, owner, tier="T2", **kw):
    return {
        "commentId": cid, "kind": "ask", "subject": subject,
        "question": question, "owner": owner, "tier": tier, **kw,
    }  # fmt: skip


ISSUES = [
    {
        "identifier": "NEW-1",
        "comments": [
            ask("c-1", "NEW-1 Q1", "Ship it?", ["Mustafa"]),
            ask("c-2", "NEW-1 Q2", "Closed one?", ["Mustafa"]),
            {"commentId": "c-3", "kind": "ruled", "subject": "NEW-1 Q2"},
            ask(
                "c-4",
                "NEW-1 Q3",
                "Name it?",
                ["U2"],
                tier="T1",
                default="snake",
                byDate="11-16 17:00 ET",
            ),
        ],
    },
    {
        "identifier": "NEW-9",
        "comments": [
            ask("c-9", "NEW-9 Q1", "Which db?", ["Michael"]),
            # the re-addressed copy: Michael keeps c-9, the backups get c-10
            ask("c-10", "NEW-9 Q1", "Which db?", ["Michael", "Dhaval", "Oscar"]),
        ],
    },
]


# 1, 2
def test_check_without_crew_py_exits_4(tmp_path):
    code, out = bridge(checkout(tmp_path, script=False), "check")
    assert code == 4
    assert out["missing"] == ["scripts/crew/crew.py"]
    assert out["reason"] == "protocol changed: scripts/crew/crew.py"


@pytest.mark.parametrize("mode", ["import_error", "exit_on_import"])
def test_import_failure_is_a_reason(tmp_path, mode):
    code, out = bridge(checkout(tmp_path, {"mode": mode}), "check")
    assert code == 2
    assert out["reason"].startswith("cannot import crew")


def test_check_ok(tmp_path):
    code, out = bridge(checkout(tmp_path), "check")
    assert (code, out["ok"]) == (0, True)


# 3
def test_missing_names_listed_and_needs_reads_nothing(tmp_path):
    repo = checkout(tmp_path, {"missing": ["open_asks", "HANDLES"], "issues": ISSUES})
    code, out = bridge(repo, "check")
    assert code == 4
    assert out["missing"] == ["HANDLES", "open_asks"]
    assert out["reason"] == "protocol changed: HANDLES, open_asks"
    code, out = bridge(repo, "needs", env=KEY)
    assert code == 4 and out["missing"] == ["HANDLES", "open_asks"]
    assert not (repo / ".fake_called").exists()


# 4
def test_reshaped_function_named_with_its_shape(tmp_path):
    code, out = bridge(checkout(tmp_path, {"reshape": True}), "check")
    assert code == 4
    assert out["missing"] == ["need_asks(issue, entries, now)"]


# 5
def test_item_missing_field_is_protocol_changed(tmp_path):
    repo = checkout(tmp_path, {"mode": "item_reshaped", "issues": ISSUES})
    code, out = bridge(repo, "needs", env=KEY)
    assert code == 4
    assert out["reason"] == "protocol changed: item.byDate"


# 6, 7
def test_needs_doc_shape_and_ask_ids(tmp_path):
    code, doc = bridge(checkout(tmp_path, {"issues": ISSUES}), "needs", env=KEY)
    assert code == 0
    assert doc["asOf"] == "2026-11-17T15:00:00Z"
    assert doc["since"] == "2026-11-16T15:00:00Z"
    assert doc["nextSitting"] == "2026-11-17T22:00:00Z"
    assert doc["unread"] == []
    got = {(i["person"], i["subject"]): i["askId"] for i in doc["items"]}
    assert got == {
        ("Mustafa", "NEW-1 Q1"): "c-1",
        ("Dhaval", "NEW-1 Q3"): "c-4",
        ("Michael", "NEW-9 Q1"): "c-9",
        ("Dhaval", "NEW-9 Q1"): "c-10",
        ("Oscar", "NEW-9 Q1"): "c-10",
    }
    first = next(i for i in doc["items"] if i["askId"] == "c-1")
    assert set(first) == {
        "person", "issue", "kind", "question", "default", "byDate",
        "ageHours", "pr", "subject", "askId", "title", "url",
    }  # fmt: skip
    assert (first["title"], first["url"], first["kind"]) == (None, None, "T2")


def test_needs_person_filter_casefold(tmp_path):
    repo = checkout(tmp_path, {"issues": ISSUES})
    code, doc = bridge(repo, "needs", "--person", "dhaval", env=KEY)
    assert code == 0
    assert {i["askId"] for i in doc["items"]} == {"c-4", "c-10"}


# 8
def test_needs_without_key_exits_2(tmp_path):
    code, out = bridge(checkout(tmp_path, {"issues": ISSUES}), "needs")
    assert code == 2
    assert out["reason"] == "host: credential LINEAR_API_KEY"
    assert "items" not in out


def test_needs_linear_error_exits_2(tmp_path):
    code, out = bridge(checkout(tmp_path, {"mode": "linear_error"}), "needs", env=KEY)
    assert code == 2
    assert out["reason"] == "Linear HTTP 401; nothing listed"


# 9
def test_needs_partial_exits_1_with_doc(tmp_path):
    repo = checkout(tmp_path, {"issues": ISSUES, "unread": ["the T1 asks: x"]})
    code, doc = bridge(repo, "needs", env=KEY)
    assert code == 1
    assert doc["unread"] == ["the T1 asks: x"]
    assert doc["items"]


# 10
def test_crew_stdout_kept_out_of_the_answer(tmp_path):
    code, out = bridge(checkout(tmp_path, {"mode": "noisy"}), "check")
    assert (code, out["ok"]) == (0, True)


# 11
def test_unexpected_crew_exception_is_a_reason(tmp_path):
    code, out = bridge(checkout(tmp_path, {"mode": "boom"}), "needs", env=KEY)
    assert code == 2
    assert out["reason"].startswith("bridge needs: KeyError")


# 12
def test_alarms_from_crew_state_dir(tmp_path):
    repo = checkout(tmp_path, {})
    state = tmp_path / "sb-state" / "crew"
    (state / "posted").mkdir(parents=True)
    code, doc = bridge(repo, "needs", env=KEY, state=state)
    assert code == 0
    (alarm,) = doc["items"]
    assert alarm["kind"] == "alarm" and alarm["askId"] is None
    code, doc = bridge(repo, "needs", env=KEY)  # another state dir: none
    assert doc["items"] == []


# 13
def test_whoami_maps_handles(tmp_path):
    repo = checkout(tmp_path, {"user_id": "U2"})
    code, out = bridge(repo, "whoami", env={"SLACK_USER_TOKEN": "xoxp-1"})
    assert code == 0
    assert out == {"userId": "U2", "person": "Dhaval", "reason": None}


def test_whoami_without_token_exits_2(tmp_path):
    code, out = bridge(checkout(tmp_path), "whoami")
    assert code == 2
    assert out["reason"] == "host: credential SLACK_USER_TOKEN"


def test_whoami_unknown_user_and_slack_refusal(tmp_path):
    tok = {"SLACK_USER_TOKEN": "xoxp-1"}
    code, out = bridge(checkout(tmp_path, {"user_id": "U9"}), "whoami", env=tok)
    assert code == 1
    assert out["person"] is None and "U9" in out["reason"]
    (tmp_path / "platform").rename(tmp_path / "old")
    code, out = bridge(checkout(tmp_path, {"mode": "slack_error"}), "whoami", env=tok)
    assert code == 1
    assert out["reason"] == "auth.test: invalid_auth"


# 14
def test_lint_passes_crews_answer(tmp_path):
    code, out = bridge(checkout(tmp_path), "lint", "ruled NEW-1 Q1: yes")
    assert (code, out) == (0, {"ok": True, "reason": None})
    (tmp_path / "platform").rename(tmp_path / "old")
    code, out = bridge(checkout(tmp_path, {"lint_refuse": True}), "lint", "x")
    assert (code, out) == (1, {"ok": False, "reason": "refused: not a line"})


# 15
def test_daemon_never_imports_crew():
    code = (
        "import sys; import switchboard.core.crew_platform, "
        "switchboard.jobs.crew_platform_jobs, switchboard.doctor; "
        "print('crew' in sys.modules)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "False"


# 088 T17: the crew view's verbs (crew's own readers, through the fake)
SLACK = {"SLACK_USER_TOKEN": "xoxp-1"}
NOW_TS = 1794927600.0  # the fake crew's now: 2026-11-17 15:00 UTC
ROSTER = {
    "loops": [
        {"person": "Michael", "machine": "RAPTOR", "loop": "b2",
         "startedAt": "2026-11-17T12:00:00Z", "lastEvent": "pull NEW-12",
         "lastEventAt": "2026-11-17T14:00:00Z", "work": "NEW-12"},
        {"person": "Michael", "machine": "RAPTOR", "loop": "qa-3",
         "startedAt": "2026-11-17T12:00:00Z", "stoppedAt": "2026-11-17T13:00:00Z",
         "lastEvent": "stopped · Michael-qa-3 (parked: stage-deploy)",
         "lastEventAt": "2026-11-17T13:00:00Z", "work": None},
    ],
    "named": [
        {"ts": NOW_TS - 300, "name": "Oscar-b1", "head": "heartbeat",
         "state": "running", "rest": "",
         "line": "heartbeat · Oscar-b1: running", "start": None, "machine": False},
        {"ts": NOW_TS - 200, "name": "Oscar-reviewer-1", "head": "stopped",
         "state": "stopped (parked: requests)", "rest": "",
         "line": "stopped · Oscar-reviewer-1 (parked: requests)", "start": None,
         "machine": False},
        {"ts": NOW_TS - 100, "name": "Michael-b2", "head": "heartbeat",
         "state": "running", "rest": "",
         "line": "heartbeat · Michael-b2: running", "start": None, "machine": False},
    ],
}  # fmt: skip


def test_status_fleet_rows_from_crews_readers(tmp_path):
    repo = checkout(tmp_path, {"roster": ROSTER})
    code, doc = bridge(repo, "status-fleet", env=SLACK)
    assert code == 0, doc
    assert doc["asOf"] == "2026-11-17T15:00:00Z"
    assert [p["person"] for p in doc["people"]] == ["Michael", "Oscar"]
    michael = {lp["name"]: lp for lp in doc["people"][0]["loops"]}
    assert set(michael) == {"michael-b2", "michael-qa-3"}  # b2 listed once
    assert michael["michael-b2"]["state"] == "live"
    assert (michael["michael-b2"]["role"], michael["michael-b2"]["work"]) == (
        "builder", "NEW-12"
    )  # fmt: skip
    assert michael["michael-qa-3"]["state"] == "parked (stage-deploy)"
    oscar = {lp["name"]: lp for lp in doc["people"][1]["loops"]}
    assert oscar["oscar-b1"]["state"] == "running"
    assert oscar["oscar-reviewer-1"]["state"] == "parked (requests)"
    assert oscar["oscar-b1"]["host"] is None
    # a stop over 24 hours old is left out, as crew's `fleet` leaves it out
    old = {**ROSTER, "named": [{**ROSTER["named"][1], "ts": NOW_TS - 90000}]}
    code, doc = bridge(checkout(tmp_path / "old", {"roster": old}), "status-fleet",
                       env=SLACK)  # fmt: skip
    assert [p["person"] for p in doc["people"]] == ["Michael"]
    assert doc["lines"][0] == "fleet (roster thread):"


@pytest.mark.parametrize(
    ("scenario", "env", "reason"),
    [
        ({}, {}, "host: credential SLACK_USER_TOKEN"),
        ({"no_roster": True}, SLACK, "refused: 'roster' is not a thread ts"),
        ({"mode": "slack_error"}, SLACK, "slack refused the read: missing_scope"),
        ({"mode": "slack_down"}, SLACK, "slack unreachable (timeout)"),
    ],
)
def test_status_fleet_nothing_read_exits_2(tmp_path, scenario, env, reason):
    code, out = bridge(checkout(tmp_path, scenario), "status-fleet", env=env)
    assert (code, out["reason"]) == (2, reason)
    assert "people" not in out


def test_loops_roles_ceilings_and_records(tmp_path):
    records = [
        {"person": "Mustafa", "host": "MAC", "loop": "b1", "code": "off",
         "started_at": "2026-11-17T12:00:00Z", "stopped_at": "2026-11-17T13:00:00Z"},
        {"person": "Mustafa", "host": "OTHER", "loop": "reviewer1", "code": "done",
         "stopped_at": "2026-11-17T13:00:00Z"},
        {"person": "Michael", "host": "MAC", "loop": "reviewer1", "code": "limit",
         "stopped_at": "2026-11-17T13:00:00Z"},
    ]  # fmt: skip
    repo = checkout(tmp_path, {"records": records})
    code, doc = bridge(
        repo, "loops", "--person", "Mustafa",
        "--loop", "b1=.claude/skills/crew-builder/SKILL.md",
        "--loop", "reviewer1=.claude/skills/crew-reviewer/SKILL.md",
    )  # fmt: skip
    assert code == 0, doc
    assert doc["host"] == "MAC"
    b1, r1 = doc["loops"]["b1"], doc["loops"]["reviewer1"]
    assert (b1["name"], b1["role"], b1["ceiling"]) == ("mustafa-b1", "builder", 300000)
    assert b1["record"]["code"] == "off"
    # another host's or another person's record is not this loop's
    assert (r1["role"], r1["ceiling"], r1["record"]) == ("reviewer", 200000, None)
    unread = checkout(tmp_path / "u", {"records": [{"unreadable": "x@MAC-b1.json"}]})
    code, doc = bridge(unread, "loops", "--person", "Mustafa", "--loop", "b1=s")
    assert (code, doc["unread"]) == (1, ["x@MAC-b1.json"])


def test_launch_prompt_is_crews(tmp_path):
    code, doc = bridge(
        checkout(tmp_path), "launch-prompt", "b1", "--person", "Mustafa",
        "--skill", ".claude/skills/crew-builder/SKILL.md",
    )  # fmt: skip
    assert code == 0
    assert doc["prompt"] == (
        "You are crew loop mustafa-b1 on MAC, started by Mustafa. Follow the role "
        "skill at .claude/skills/crew-builder/SKILL.md."
    )


def test_view_verbs_are_checked(tmp_path):
    repo = checkout(tmp_path, {"missing": ["roster_loops", "launch_prompt"]})
    code, out = bridge(repo, "launch-prompt", "b1", "--person", "M", "--skill", "s")
    assert code == 4
    assert {"roster_loops", "launch_prompt"} <= set(out["missing"])


# end 088 T17
