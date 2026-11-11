"""069 end to end (spec 2026-11-10-069-review-loop-guard-design): a composed
task reviewed twice on the real daemon (ComposeWorld, the fake runtimes).
The first review is at F1; the builder changes one file; the re-review at H
raises one finding per rule. Core declines only the late findings on code
unchanged since F1, lists them on the task card, and Reopen sends one back
to the orchestrator.

Ways it can fail, written before the code:
1. a finding on unchanged code reaches the orchestrator's summary on a
   re-review;
2. a Critical, a protected-class (security, money), a no-path, a repeat, a
   changed-line or a changed-caller finding is declined;
3. the first review is judged (no F1 yet);
4. a decline leaves no event or no Core line;
5. the card does not list a decline, or lists a reopened one;
6. Reopen writes on a refusal (an unknown id, twice), or wakes nobody;
7. with the setting off anything is recorded or changed."""

import pytest

from switchboard.compose import review_guard as rg
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "069_review_loop_guard"
REPORT = "".join(f"line {n}\n" for n in range(1, 8))
F1_FILES = {
    "app/login.py": "def login(user, password):\n    return True\n",
    "app/report.py": REPORT,
    "app/billing.py": "def price(x):\n    return int(x)\n",
    "app/util.py": "def helper_fn(user, password):\n    return False\n",
}
H_FILES = {
    "app/login.py": "from app.util import helper_fn\n\n"
    "def login(user, password):\n    return helper_fn(user, password)\n",
}
FIRST = {"severity": "Important", "path": "app/report.py", "line": 6,
         "text": "the last row is skipped in the totals"}  # fmt: skip
LATE = [
    # declined: unchanged file, nothing protected, no changed name
    {"severity": "Important", "path": "app/report.py", "line": 3,
     "text": "the report loop is O(n^2)"},
    {"severity": "Minor", "path": "app/report.py", "line": 1,
     "text": "rename `rows` to `lines`"},
    # kept
    {"severity": "Important", "path": "app/login.py", "line": 3,
     "text": "login() returns a value the caller ignores"},  # changed code
    {"severity": "Critical", "path": "app/report.py", "line": 2,
     "text": "the totals are wrong"},  # blocking
    {"severity": "Important", "path": "app/billing.py", "line": 2,
     "text": "the price is rounded down"},  # money
    {"severity": "Important", "path": "app/report.py", "line": 4,
     "text": "the auth token is logged"},  # security
    {"severity": "Important", "path": "app/util.py", "line": 1,
     "text": "`helper_fn` does not handle None"},  # changed caller
    {"severity": "Important", "path": "app/report.py", "line": 6,
     "text": "the totals skip the last row"},  # a repeat
    {"severity": "Important", "text": "the docs are thin"},  # no path
]  # fmt: skip


def world(tmp_path, monkeypatch, *, on: bool = True) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    if on:
        w.edit_settings(review={"loop_guard": True})
    w.start()
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


def lines(w: ComposeWorld, t: str, kind: str) -> list[str]:
    rows = w.rows(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND kind = ?"
        " ORDER BY seq",
        t, kind,
    )  # fmt: skip
    return [r["text"] for r in rows]


def twice(w: ComposeWorld) -> tuple[str, str, str, str]:
    """A first review at F1 and a re-review at H; (task, F1, H, reviewer 2)."""
    t = w.open_composed("Add login", "Add login, tested")
    b = w.spawn(t, "build", "claude")
    f1 = w.agents.commit(b, F1_FILES)
    r1 = w.spawn(t, "review", "claude", checkout_ref=f1)
    said = w.agents.tool(r1, "verdict", {"kind": "changes", "text": "One.",
                                         "findings": [FIRST]})  # fmt: skip
    assert "reported to the orchestrator" in said, said
    w.agents.idle(r1, "Reviewed.")
    h = w.agents.commit(b, H_FILES)
    r2 = w.spawn(t, "review", "claude", checkout_ref=h)
    said = w.agents.tool(r2, "verdict", {"kind": "changes", "text": "Again.",
                                         "findings": LATE})  # fmt: skip
    assert "reported to the orchestrator" in said, said
    return t, f1, h, r2


def card_declines(w: ComposeWorld, t: str) -> list[dict]:
    got = w.api("GET", f"/api/tasks/{t}/card")
    assert got.status_code == 200, got.text
    return got.json()["declines"]


def test_a_re_review_declines_late_findings_and_reopen(w):
    t, f1, h, r2 = twice(w)

    # 3 the first review is not judged: it sets F1
    first, second = w.events(kind=rg.REVIEWED)
    assert (first["head"], first["kept"]) == (f1, [FIRST]), first
    assert second["head"] == h and second["f1"] == f1

    # 1 2 only the two late findings on unchanged code are declined
    declined = w.events(kind=rg.DECLINED)
    assert [d["finding"]["text"] for d in declined] == [
        LATE[0]["text"],
        LATE[1]["text"],
    ], declined
    assert {d["reason"] for d in declined} == {
        f"unchanged since your first review at {f1[:7]}"
    }
    assert [k["text"] for k in second["kept"]] == [f["text"] for f in LATE[2:]]
    w.record("1 declined", declined=[d["finding"]["text"] for d in declined])

    # 4 the Core line, and a summary without the declined findings
    core = lines(w, t, "core")
    assert (
        f"{r2} loop guard: declined 2 of 9 finding(s) on code unchanged since {f1[:7]}"
    ) in core, core
    assert core.index(f"{r2} review: changes") > core.index(
        next(x for x in core if "loop guard" in x)
    )
    summary = lines(w, t, "summary")[-1]
    assert summary.startswith("Again.\n\nFindings:\n- Important · app/login.py:3")
    assert "O(n^2)" not in summary and "`rows`" not in summary, summary
    assert "Core declined 2 finding(s) on code unchanged since" in summary
    w.record("2 the summary", summary=summary.splitlines()[-1])

    # 5 the card lists both
    shown = card_declines(w, t)
    assert [(d["severity"], d["where"]) for d in shown] == [
        ("Important", "app/report.py:3"),
        ("Minor", "app/report.py:1"),
    ], shown
    did = shown[0]["decline_id"]

    # 6 Reopen: refusals write nothing; the reopen wakes the orchestrator
    before = len(w.events(kind=rg.REOPENED))
    url = f"/api/tasks/{t}/review-declines/{{}}/reopen"
    assert w.api("POST", url.format("nope")).status_code == 404
    got = w.api("POST", url.format(did))
    assert got.status_code == 200, got.text
    assert w.api("POST", url.format(did)).status_code == 409
    assert len(w.events(kind=rg.REOPENED)) == before + 1
    assert [d["decline_id"] for d in card_declines(w, t)] == [shown[1]["decline_id"]]
    woke = [x for x in lines(w, t, "core") if "reopened" in x]
    assert woke == [
        f"The operator reopened {r2}'s declined review finding {did}"
        " (Important · app/report.py:3): pass it to the builder"
    ], woke
    assert lines(w, t, "summary")[-1] == LATE[0]["text"]
    w.record("3 reopened", line=woke[0], left=len(card_declines(w, t)))
    write_world_artifact(w, ARTIFACT, "guard")


def test_off_records_nothing(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, on=False)
    try:
        t, _, _, _ = twice(w)
        assert w.events(kind=rg.REVIEWED) == [] == w.events(kind=rg.DECLINED)
        assert lines(w, t, "summary")[-1] == "Again."
        assert card_declines(w, t) == []
    finally:
        w.stop()


def test_cc4_held_verdict_is_guarded_on_idle(tmp_path, monkeypatch):
    """CC4's unanswered pass: the held verdict Core records on idle goes
    through the same guard."""
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(review={"loop_guard": True, "pipeline": True})
    w.start()
    try:
        t = w.open_composed("Add login", "Add login, tested")
        b = w.spawn(t, "build", "claude")
        f1 = w.agents.commit(b, F1_FILES)
        r1 = w.spawn(t, "review", "claude", checkout_ref=f1)
        said = w.agents.tool(r1, "verdict", {"kind": "changes", "text": "One.",
                                             "findings": [FIRST]})  # fmt: skip
        assert said.startswith("Second pass (Core)"), said
        w.agents.idle(r1, "Reviewed.")
        h = w.agents.commit(b, H_FILES)
        r2 = w.spawn(t, "review", "claude", checkout_ref=h)
        said = w.agents.tool(r2, "verdict", {"kind": "changes", "text": "Again.",
                                             "findings": LATE[:3]})  # fmt: skip
        assert said.startswith("Second pass (Core)"), said
        w.agents.idle(r2, "Reviewed.")
        declined = w.events(kind=rg.DECLINED)
        assert [d["finding"]["text"] for d in declined] == [
            LATE[0]["text"],
            LATE[1]["text"],
        ], declined
        summary = lines(w, t, "summary")[-1]
        assert "O(n^2)" not in summary and "app/login.py:3" in summary, summary
        assert f"{r2} review: changes" in lines(w, t, "core")
    finally:
        w.stop()
