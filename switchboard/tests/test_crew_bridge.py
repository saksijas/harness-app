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
