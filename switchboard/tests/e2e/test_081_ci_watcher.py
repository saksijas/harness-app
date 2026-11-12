"""081: the CI watcher: per-check rows, saved failure logs, CircleCI holds.

The ways this fails, written before the code (each world pins some):
1. a log URL that is 404 or expired is retried forever, or parks the watch;
2. a huge log is read whole or saved whole (memory, disk);
3. a check renamed mid-run keeps a stale row that looks current, or loses
   the log it had;
4. a flapping check refetches its log on every pass, or never refetches a
   re-run's new failure;
5. CircleCI down or a refused token parks the watch or reaches the
   operator as CircleCI's own text;
6. a hold is approved on a head that moved (CircleCI's pipeline is an older
   commit, or a push lands between the read and the POST);
7. a hold is approved twice, or a hold the repo did not list is approved;
8. a secret (a GitHub token, the CircleCI token) is saved in a log;
9. the watcher does any of this while `pr_watch.ci.enabled` is off;
10. an ignored never-finishing check keeps 017's verdict pending forever;
11. (fix round 1) a CircleCI that never answers holds the watcher's lock
    for a whole pass, one timeout per check, and the other watches wait;
12. a GitHub Action's failed log is read whole however large;
13. an approve whose reply was lost later reads "Not approved"; a refused
    token reads like an outage; two workflows' holds of one name are one;
14. every check ignored reads "No CI reported"; the CI table offers Poll
    now and Re-watch on a merged PR.
"""

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import Any

from switchboard.prwatch import ci_watch, circleci
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.p2_harness import P2World
from tests.fakes.fake_circleci import FakeCircleCI

ARTIFACT = "ci_watcher"
HEAD = "c" * 40
HEAD2 = "d" * 40
HEAD3 = "e" * 40
WF = "0d6a1a7e-1111-4222-8333-444455556666"
WF2 = "0d6a1a7e-1111-4222-8333-777788889999"
WF3 = "0d6a1a7e-1111-4222-8333-aaaabbbbcccc"
REQ = "9e1f0000-aaaa-4bbb-8ccc-ddddeeee0001"
REQ2 = "9e1f0000-aaaa-4bbb-8ccc-ddddeeee0002"
GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
CI_ON = {"ci": {"enabled": True, "log_cap_bytes": 4096, "log_max_bytes": 65536}}


def check(name: str, bucket: str, link: str | None = None, **over: Any) -> dict:
    row = {
        "name": name,
        "bucket": bucket,
        "workflow": "",
        "link": link,
        "state": {"pass": "SUCCESS", "fail": "FAILURE"}.get(bucket, "PENDING"),
        "startedAt": "2026-11-12T10:00:00Z",
        "description": "",
    }
    row.update(over)
    return row


def sha6(name: str) -> str:
    return hashlib.sha1(name.encode()).hexdigest()[:6]


def job_link(n: int) -> str:
    return f"https://circleci.com/gh/octo/app/{n}"


def world(
    tmp_path, monkeypatch, *, ci: bool = True, repo_ci: dict | None = None
) -> tuple[P2World, FakeCircleCI]:
    fake = FakeCircleCI()
    monkeypatch.setattr(circleci, "TRANSPORT", fake.transport())
    monkeypatch.setattr(circleci, "RESOLVE", lambda ref: fake.token)
    w = P2World(tmp_path, monkeypatch, pr_watch=CI_ON if ci else None)
    if repo_ci is not None:
        w.edit_repo(ci=repo_ci)
    w.start()
    return w, fake


def set_checks(w: P2World, number: int, rows: list[dict], head: str = HEAD) -> None:
    w.pr_read(number, headRefOid=head, checks={"required": [], "all": rows})


def ci(w: P2World, watch: str) -> dict:
    r = w.api("GET", f"/api/pr-watches/{watch}/ci")
    assert r.status_code == 200, r.text
    return r.json()


def row(view: dict, name: str) -> dict:
    return next(r for r in view["rows"] if r["name"] == name)


def table(view: dict) -> list[list]:
    """The CI table as the operator reads it (no paths, no sizes)."""
    out = []
    for r in view["rows"]:
        log = r["log"] or {}
        out.append(
            [
                r["name"],
                r["bucket"],
                r["kind"],
                r["ignored"],
                r["hold"],
                r["approved"],
                r["flips"],
                r["gone"],
                log.get("saved"),
                log.get("step"),
                log.get("note"),
                log.get("tests"),
            ]
        )
    return out


def builds(fake: FakeCircleCI) -> int:
    return sum(c.startswith("GET /v1.1/") for c in fake.calls)


def watch_health(w: P2World, watch: str) -> list:
    r = w.watch(watch)
    return [r["state"], r["errors"], r["last_error"]]


def poll(w: P2World, minutes: float = 6) -> None:
    w.advance(minutes)
    w.poll()


def test_red_job_log_saved_once_redacted_capped_flaps_and_renames(
    tmp_path, monkeypatch
):
    w, fake = world(tmp_path, monkeypatch)
    try:
        noisy = (
            "\x1b[31mFAILED tests/test_q.py::test_408\x1b[0m\n"
            + "".join(f"noise line {i}\n" for i in range(800))
            + f"export GH_TOKEN={GH_TOKEN}\n"
            + f"circle token {fake.token}\n"
            + "FAILED tests/test_q.py::test_409 - assert 500 == 409\n"
        )
        fake.job("gh/octo/app", 101, step="Run tests", log=noisy, exit_code=2)
        set_checks(
            w,
            7,
            [
                check("ci/circleci: test", "fail", job_link(101)),
                check("ci/circleci: lint", "pass", job_link(100)),
            ],
        )
        watch = w.watch_manual(7)
        w.poll()
        view = ci(w, watch)
        assert view["state"] == "ci_watching" and view["head_sha"] == HEAD
        red = row(view, "ci/circleci: test")
        assert red["log"]["saved"] and red["log"]["step"] == "Run tests"
        assert red["log"]["tests"] == ["tests/test_q.py::test_409"]
        tail = "\n".join(red["log"]["tail"])
        assert "assert 500 == 409" in tail and "\x1b[" not in tail
        text = w.api(
            "GET",
            f"/api/pr-watches/{watch}/ci/log",
        ).status_code  # name is required
        assert text == 422
        full = w.api(
            "GET", f"/api/pr-watches/{watch}/ci/log?name=ci/circleci: test"
        ).text
        assert GH_TOKEN not in full and fake.token not in full and "***" in full
        assert "test_408" not in full and "were dropped" in full
        assert len(full.encode()) <= 4096 + 700
        path = next((w.state / "pr-watches" / watch / "ci").glob("*.log"))
        assert path.name == f"{HEAD[:7]}-test-{sha6('ci/circleci: test')}.log"
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert fake.token_leaks == [] and fake.unknown == []
        assert builds(fake) == 1
        w.record(
            "1 a red job: its failing step's log, redacted and capped",
            table=table(view),
            file=path.name,
        )

        poll(w)
        assert builds(fake) == 1  # the same run: never fetched again
        set_checks(
            w,
            7,
            [
                check(
                    "ci/circleci: test",
                    "pass",
                    job_link(101),
                    startedAt="2026-11-12T10:10:00Z",
                ),
                check("ci/circleci: lint", "pass", job_link(100)),
            ],
        )
        poll(w)
        set_checks(
            w,
            7,
            [
                check(
                    "ci/circleci: test",
                    "fail",
                    job_link(101),
                    startedAt="2026-11-12T10:20:00Z",
                ),
                check("ci/circleci: lint", "pass", job_link(100)),
            ],
        )
        poll(w)
        view = ci(w, watch)
        assert row(view, "ci/circleci: test")["flips"] == 2 and builds(fake) == 2
        w.record(
            "2 a re-run that fails again: flips, its new log",
            table=table(view),
            builds=builds(fake),
        )

        set_checks(
            w,
            7,
            [
                check(
                    "ci/circleci: test-unit",
                    "fail",
                    job_link(101),
                    startedAt="2026-11-12T10:30:00Z",
                ),
                check("ci/circleci: lint", "pass", job_link(100)),
            ],
        )
        poll(w)
        view = ci(w, watch)
        assert row(view, "ci/circleci: test")["gone"] is True
        assert row(view, "ci/circleci: test")["log"]["saved"] is True
        assert row(view, "ci/circleci: test-unit")["log"]["saved"] is True
        assert watch_health(w, watch) == ["watching", 0, None]
        w.record(
            "3 a renamed check: the old row gone with its log, the new logged",
            table=table(view),
        )
        write_world_artifact(w, ARTIFACT, "job_log")
    finally:
        w.stop()


def test_action_log_and_huge_log(tmp_path, monkeypatch):
    w, fake = world(tmp_path, monkeypatch)
    try:
        w.set_gh(ci_runs={"555": "##[group]Run pytest\nerror: build failed\n"})
        huge = fake.job("gh/octo/app", 300, step="Big step")
        fake.bytes_out[huge] = 200_000  # over log_max_bytes (64 KiB here)
        set_checks(
            w,
            7,
            [
                check(
                    "unit", "fail", "https://github.com/octo/app/actions/runs/555/job/9"
                ),
                check("ci/circleci: big", "fail", job_link(300)),
            ],
        )
        watch = w.watch_manual(7)
        w.poll()
        view = ci(w, watch)
        unit = row(view, "unit")
        assert unit["kind"] == "action" and unit["log"]["saved"]
        assert unit["log"]["step"] == "GitHub Actions run 555"
        assert "error: build failed" in unit["log"]["tail"]
        big = row(view, "ci/circleci: big")
        assert big["log"]["saved"] is False
        assert big["log"]["note"].startswith("The log is too large")
        sent = fake.streams[huge].sent
        assert sent < 65536 + 2 * 65536  # it stopped reading
        poll(w)
        assert builds(fake) == 1  # too large is final for that run
        w.record(
            "1 an Action's failed log; a huge log stopped, not saved", table=table(view)
        )
        write_world_artifact(w, ARTIFACT, "action_and_huge")
    finally:
        w.stop()


def test_circleci_failures_never_park_and_rewatch_tries_again(tmp_path, monkeypatch):
    w, fake = world(tmp_path, monkeypatch)
    try:
        # 201's signed log URL has expired (404); 202's build answers 500
        fake.job("gh/octo/app", 201)
        fake.fail("build", "500", times=10, match="/202")
        set_checks(
            w,
            7,
            [
                check("ci/circleci: gone", "fail", job_link(201)),
                check("ci/circleci: down", "fail", job_link(202)),
            ],
        )
        watch = w.watch_manual(7)
        w.poll()
        view = ci(w, watch)
        assert row(view, "ci/circleci: gone")["log"]["note"] == (
            "The log is no longer available (HTTP 404)"
        )
        assert row(view, "ci/circleci: down")["log"]["note"] == (
            "CircleCI did not answer (HTTP 500)"
        )
        for _ in range(4):
            poll(w)
        assert builds(fake) == 1 + 3  # 404 once; 500 three times, then given up
        assert fake.unknown == []
        assert watch_health(w, watch) == ["watching", 0, None]
        assert not any("CANARY" in n for n in w.notices())
        w.record(
            "1 404 is final, 500 tried three times; the watch is healthy",
            table=table(ci(w, watch)),
            builds=builds(fake),
        )

        monkeypatch.setattr(circleci, "RESOLVE", lambda ref: "wrong-token")
        fake.faults["build"] = []
        r = w.api("POST", f"/api/pr-watches/{watch}/ci/rewatch")
        assert r.status_code == 200, r.text
        notes = {x["name"]: x["log"]["note"] for x in r.json()["rows"]}
        assert set(notes.values()) == {"CircleCI refused the token (HTTP 401)"}
        w.record(
            "2 Re-watch with a refused token: one fixed phrase", table=table(r.json())
        )

        monkeypatch.setattr(circleci, "RESOLVE", lambda ref: fake.token)
        fake.job("gh/octo/app", 201, log="FAILED tests/test_a.py::test_a\n")
        fake.job("gh/octo/app", 202, log="FAILED tests/test_b.py::test_b\n")
        r = w.api("POST", f"/api/pr-watches/{watch}/ci/rewatch")
        assert all(x["log"]["saved"] for x in r.json()["rows"])
        assert watch_health(w, watch) == ["watching", 0, None]
        w.record("3 Re-watch after the fix: both logs saved", table=table(r.json()))
        write_world_artifact(w, ARTIFACT, "circleci_failures")
    finally:
        w.stop()


def hold(name: str, wf: str, bucket: str = "pending") -> dict:
    return check(
        f"ci/circleci: Preview Deployment/{name}",
        bucket,
        f"https://circleci.com/workflow-run/{wf}",
        description="This workflow is on hold",
    )


def test_holds_are_approved_once_and_only_on_the_head(tmp_path, monkeypatch):
    w, fake = world(
        tmp_path, monkeypatch, repo_ci={"approve_holds": ["Approve Preview"]}
    )
    try:
        fake.hold(WF, name="Approve Preview", revision=HEAD, request_id=REQ)
        fake.hold(WF2, name="Approve Reset DB", revision=HEAD, request_id=REQ2)
        set_checks(
            w,
            7,
            [
                hold("Approve Preview", WF),
                hold("Approve Reset DB", WF2),
                check("ci/circleci: build", "pass", job_link(1)),
            ],
        )
        watch = w.watch_manual(7)
        w.poll()
        assert fake.approved == [(WF, REQ)]
        assert not any(WF2 in c for c in fake.calls)  # unlisted: never asked
        poll(w)
        assert fake.approved == [(WF, REQ)]  # once per head
        view = ci(w, watch)
        assert row(view, "ci/circleci: Preview Deployment/Approve Preview")["approved"]
        w.record(
            "1 the listed hold approved once; the unlisted one untouched",
            approvals=view["approvals"],
            table=table(view),
        )

        # a new head whose hold's workflow is still the old commit's
        fake.hold(WF3, name="Approve Preview", revision=HEAD, request_id=REQ2)
        set_checks(w, 7, [hold("Approve Preview", WF3)], head=HEAD2)
        poll(w)
        view = ci(w, watch)
        assert fake.approved == [(WF, REQ)]
        assert [a["status"] for a in view["approvals"]] == ["head_moved"]
        w.record(
            "2 the workflow is an older commit's: refused head_moved",
            approvals=view["approvals"],
        )

        # the pipeline is this head's, but a push lands before the POST
        fake.pipelines[f"{WF3[:-4]}feed"] = HEAD3
        set_checks(w, 7, [hold("Approve Preview", WF3)], head=HEAD3)
        fake.after_pipeline = lambda: w.pr_read(7, headRefOid="f" * 40)
        poll(w)
        view = ci(w, watch)
        assert fake.approved == [(WF, REQ)]
        assert [a["status"] for a in view["approvals"]] == ["head_moved"]
        w.record(
            "3 a push between the read and the POST: refused head_moved",
            approvals=view["approvals"],
        )
        write_world_artifact(w, ARTIFACT, "holds")
    finally:
        w.stop()


def test_off_reads_nothing_and_ignore_turns_the_verdict_green(tmp_path, monkeypatch):
    w, fake = world(
        tmp_path,
        monkeypatch,
        ci=False,
        repo_ci={"ignore_checks": ["Preview Deployment (Platform)"]},
    )
    try:
        rows = [
            check("ci/circleci: build", "pass", job_link(1)),
            check(
                "ci/circleci: Preview Deployment (Platform)",
                "pending",
                "https://app.circleci.com/workflow/" + WF,
            ),
        ]
        fake.hold(WF, name="x", revision=HEAD, request_id=REQ)
        set_checks(w, 7, rows)
        watch = w.watch_manual(7)
        w.poll()
        calls = [c for c in w.gh_reads_calls() if "startedAt" in " ".join(c)]
        assert calls == [] and fake.calls == []
        assert w.watch(watch)["checks"] == "pending"
        assert ci(w, watch) == {
            "enabled": False,
            "watching": True,
            "state": None,
            "head_sha": None,
            "polled_at": None,
            "note": None,
            "rows": [],
            "approvals": [],
        }
        w.record(
            "1 off: no CI read, no CircleCI call; 017 waits on the preview",
            checks=w.watch(watch)["checks"],
        )
        write_world_artifact(w, ARTIFACT, "off")
    finally:
        w.stop()

    (tmp_path / "on").mkdir()
    w, fake = world(
        tmp_path / "on",
        monkeypatch,
        repo_ci={"ignore_checks": ["Preview Deployment (Platform)"]},
    )
    try:
        set_checks(w, 7, rows)
        watch = w.watch_manual(7)
        w.poll()
        assert w.watch(watch)["checks"] == "passed"
        assert any("Checks passed" in n for n in w.notices())
        view = ci(w, watch)
        assert view["state"] == "ci_green"
        assert row(view, rows[1]["name"])["ignored"] is True
        w.record(
            "2 on: the ignored preview is shown, never waited on",
            checks=w.watch(watch)["checks"],
            state=view["state"],
            table=table(view),
        )
        write_world_artifact(w, ARTIFACT, "ignore")
    finally:
        w.stop()


def test_send_to_builder_carries_the_log_and_moves_to_ci_fixing(tmp_path, monkeypatch):
    fake = FakeCircleCI()
    monkeypatch.setattr(circleci, "TRANSPORT", fake.transport())
    monkeypatch.setattr(circleci, "RESOLVE", lambda ref: fake.token)
    w = P2World(tmp_path, monkeypatch, pr_watch=CI_ON)
    w.start()
    try:
        d = w.deliver("Queue 409")
        fake.job("gh/octo/app", 101, log="FAILED tests/test_q.py::test_409 - 500\n")
        w.pr_read(
            1,
            headRefOid=d["head"],
            headRefName=f"sb/{d['task']}",
            checks={
                "required": [],
                "all": [check("ci/circleci: test", "fail", job_link(101))],
            },
        )
        w.poll()
        watch = w.call(
            lambda: w.core.conn.execute("SELECT id FROM pr_watches").fetchone()["id"]
        )
        view = ci(w, watch)
        assert row(view, "ci/circleci: test")["log"]["saved"]
        logs = list((w.state / "tasks" / d["task"] / "ci").glob("*.log"))
        name = f"{d['head'][:7]}-test-{sha6('ci/circleci: test')}.log"
        assert [p.name for p in logs] == [name]

        from switchboard.compose import records
        from switchboard.prwatch import fixup

        fix = w.call(fixup.start_fixup, w.engine, watch)
        goal = w.call(records.get, w.core, fix).goal
        fence = goal.index("<<<DATA")
        assert goal.index("Log of ci/circleci: test (step Run tests)") > fence
        assert goal.index("FAILED tests/test_q.py::test_409 - 500") > fence
        assert ci(w, watch)["state"] == "ci_fixing"
        w.record(
            "1 the fix brief carries the log tail, in the fence; ci_fixing",
            state="ci_fixing",
            log_in_goal=True,
        )

        w.pr_read(
            1,
            headRefOid="9" * 40,
            checks={
                "required": [],
                "all": [check("ci/circleci: test", "pending", job_link(102))],
            },
        )
        poll(w)
        assert ci(w, watch)["state"] == "ci_watching"
        w.record("2 the fix's push: a new head, ci_watching", state="ci_watching")
        write_world_artifact(w, ARTIFACT, "fixing")
    finally:
        w.stop()


def test_log_endpoint_reads_only_the_rows_file(tmp_path, monkeypatch):
    w, fake = world(tmp_path, monkeypatch)
    try:
        fake.job("gh/octo/app", 101, log="boom\n")
        set_checks(w, 7, [check("../../../etc/passwd", "fail", job_link(101))])
        watch = w.watch_manual(7)
        w.poll()
        files = [p.name for p in (w.state / "pr-watches" / watch / "ci").iterdir()]
        assert files == [f"{HEAD[:7]}-etc-passwd-{sha6('../../../etc/passwd')}.log"]
        assert (
            w.api("GET", f"/api/pr-watches/{watch}/ci/log?name=nope").status_code == 404
        )
        # a row pointing outside the CI dir is never read
        outside = Path(tmp_path) / "secret.txt"
        outside.write_text("secret")
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE ci_checks SET log_path = ?", (str(outside),)
            )
        )
        r = w.api("GET", f"/api/pr-watches/{watch}/ci/log?name=../../../etc/passwd")
        assert r.status_code == 404
        assert ci(w, watch)["rows"][0]["log"]["saved"] is False
    finally:
        w.stop()


# --- fix round 1 ---------------------------------------------------------------


def action_link(run: int) -> str:
    return f"https://github.com/octo/app/actions/runs/{run}/job/1"


def test_a_circleci_outage_is_bounded_and_other_watches_still_poll(
    tmp_path, monkeypatch
):
    w, fake = world(tmp_path, monkeypatch)
    try:
        for n in (101, 102, 103):
            fake.job("gh/octo/app", n, log=f"FAILED tests/test_{n}.py::t\n")
        red = [
            check(f"ci/circleci: t{n}", "fail", job_link(n)) for n in (101, 102, 103)
        ]
        set_checks(w, 7, red)
        set_checks(w, 8, red)
        w.set_gh(ci_runs={"555": "error: build failed\n"})
        set_checks(w, 9, [check("unit", "fail", action_link(555))])
        a, b, c = (w.watch_manual(n) for n in (7, 8, 9))
        # CircleCI times out: one call per watch per pass, not one per check
        fake.fail("build", "timeout", times=100)
        w.poll()
        assert builds(fake) == 2
        notes = [r["log"] and r["log"]["note"] for r in ci(w, a)["rows"]]
        assert notes == ["CircleCI timed out", None, None]  # the others: not a try
        assert row(ci(w, c), "unit")["log"]["saved"]
        w.record(
            "1 CircleCI times out: one call per watch per pass, the rest skipped",
            builds=builds(fake),
            table=table(ci(w, a)),
        )

        # CircleCI accepts and never answers: the step ends at its bound
        monkeypatch.setattr(ci_watch, "STEP_SECONDS", 0.5)
        fake.faults["build"] = []
        fake.blackhole = True
        fake.calls.clear()
        w.set_gh(ci_runs={"556": "error: second failure\n"})
        set_checks(
            w,
            9,
            [check("unit", "fail", action_link(556), startedAt="2026-11-12T11:00:00Z")],
        )
        w.advance(6)
        start = time.monotonic()
        polled = w.poll()
        took = time.monotonic() - start
        assert sorted(polled) == sorted([a, b, c])
        assert took < 10, took  # two bounded steps, not a hang
        assert [x.startswith("HANG ") for x in fake.calls] == [True, True]
        for watch in (a, b):
            view = ci(w, watch)
            assert view["note"] == ci_watch.STEP_TIMEOUT
            assert view["state"] == "ci_watching"  # left as it was
            assert watch_health(w, watch) == ["watching", 0, None]
        assert "error: second failure" in row(ci(w, c), "unit")["log"]["tail"]
        assert ci(w, c)["note"] is None
        w.record(
            "2 CircleCI hangs: each step stops at its bound, the note says so,"
            " the Actions watch still gets its log",
            notes=[ci(w, x)["note"] for x in (a, b, c)],
        )

        # CircleCI is back: the next pass saves the logs, the note is gone
        fake.blackhole = False
        poll(w)
        view = ci(w, a)
        assert view["note"] is None
        assert all(r["log"]["saved"] for r in view["rows"])
        w.record("3 CircleCI back: logs saved, the note cleared", table=table(view))
        write_world_artifact(w, ARTIFACT, "outage")
    finally:
        w.stop()


def test_a_huge_actions_log_is_refused_not_read_whole(tmp_path, monkeypatch):
    w, _fake = world(tmp_path, monkeypatch)
    try:
        w.set_gh(ci_runs={"777": "x" * 70_000 + "\nthe end\n"})  # over 64 KiB
        set_checks(w, 7, [check("unit", "fail", action_link(777))])
        watch = w.watch_manual(7)
        w.poll()
        poll(w)
        unit = row(ci(w, watch), "unit")
        assert unit["log"]["saved"] is False
        assert unit["log"]["note"] == ci_watch.GH_LOG_BIG
        runs = [c for c in w.gh_state()["calls"] if c[:2] == ["run", "view"]]
        assert len(runs) == 1  # too large is final for that run
        assert not (w.state / "pr-watches" / watch / "ci").exists()
        w.record(
            "1 a huge Actions log: refused, not saved, not retried",
            table=table(ci(w, watch)),
        )
        write_world_artifact(w, ARTIFACT, "huge_action")
    finally:
        w.stop()


def on_hold(name: str, wf: str) -> dict:
    return check(
        name,
        "pending",
        f"https://circleci.com/workflow-run/{wf}",
        description="This workflow is on hold",
    )


def test_approval_errors_lost_replies_and_two_workflows(tmp_path, monkeypatch):
    w, fake = world(tmp_path, monkeypatch, repo_ci={"approve_holds": ["Approve"]})
    try:
        plat = "ci/circleci: Preview (Platform)/Approve"
        web = "ci/circleci: Preview (Web)/Approve"
        fake.hold(WF, name="Approve", revision=HEAD, request_id=REQ)
        fake.hold(WF2, name="Approve", revision=HEAD, request_id=REQ2)
        set_checks(w, 7, [on_hold(plat, WF), on_hold(web, WF2)])
        # the first approve lands but its reply is lost
        fake.fail("approve", "lost", match=WF)
        watch = w.watch_manual(7)
        w.poll()
        assert fake.approved == [(WF, REQ)]
        view = ci(w, watch)
        got = [(a["workflow_id"], a["status"], a["error"]) for a in view["approvals"]]
        # the lost reply is a CircleCI timeout: the rest of the pass skips it
        assert got == [(WF, "error", "reply_lost")]
        poll(w)
        assert fake.approved == [(WF, REQ), (WF2, REQ2)]  # two holds, one name
        view = ci(w, watch)
        got = [(a["workflow_id"], a["status"], a["error"]) for a in view["approvals"]]
        assert (WF, "likely_approved", None) in got
        assert (WF2, "approved", None) in got
        assert all(s != "not_on_hold" for _, s, _ in got)
        assert row(view, web)["approved"] and not row(view, plat)["approved"]
        w.record(
            "1 two workflows' holds of one name both approved; a lost reply then"
            " 'not on hold' reads Likely approved",
            approvals=view["approvals"],
        )

        # a refused token is final at once, and says so
        fake.hold(WF3, name="Approve", revision=HEAD2, request_id=REQ)
        set_checks(w, 7, [on_hold(plat, WF3)], head=HEAD2)
        monkeypatch.setattr(circleci, "RESOLVE", lambda ref: "wrong-token")
        poll(w)
        poll(w)
        view = ci(w, watch)
        assert [(a["status"], a["error"]) for a in view["approvals"]] == [
            ("failed", "auth")
        ]
        w.record(
            "2 a refused token: failed at once, kind auth", approvals=view["approvals"]
        )
        write_world_artifact(w, ARTIFACT, "approval_errors")
    finally:
        w.stop()


def test_every_check_ignored_passes_and_a_merged_pr_stops_watching(
    tmp_path, monkeypatch
):
    w, _fake = world(tmp_path, monkeypatch, repo_ci={"ignore_checks": ["preview"]})
    try:
        set_checks(w, 7, [check("ci/circleci: preview", "pending")])
        watch = w.watch_manual(7)
        w.poll()
        assert w.watch(watch)["checks"] == "passed"
        passed = [n for n in w.notices() if "Checks passed" in n]
        assert len(passed) == 1 and "Only ignored checks ran" in passed[0]
        assert not any("No CI reported" in n for n in w.notices())
        view = ci(w, watch)
        assert view["state"] == "ci_green" and view["watching"] is True
        w.record(
            "1 every check ignored: Checks passed with a note, CI green",
            checks=w.watch(watch)["checks"],
            state=view["state"],
        )

        w.pr_read(7, state="MERGED")
        poll(w)
        assert ci(w, watch)["watching"] is False
        w.record("2 merged: the CI table is no longer watching", watching=False)
        write_world_artifact(w, ARTIFACT, "all_ignored")
    finally:
        w.stop()
