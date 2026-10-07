"""Keep a plan-mode run's `.switchboard/plan.md` when its worktree is removed.

A plan-mode task writes its plan to `<worktree>/.switchboard/plan.md`
(uncommitted); closing the task removes the worktree. Core copies the plan to
`<state>/plans/<task>/plan-<UTC stamp>.md` first and serves it read-only at
`GET /api/tasks/{id}/plans[/{name}]`.

Ways it could fail (each is asserted below):
1. the plan is lost: the worktree goes and no copy is listed or fetchable;
2. `plan.md` is a symlink to a secret (or `.switchboard` is a symlink to a
   directory holding one): the secret is copied into the state dir and served;
3. `plan.md` is a FIFO or a hard link to another file: the daemon blocks, or
   copies a file it does not own;
4. a huge plan fills the state dir or the API response: the copy is not capped
   at 1 MiB, or is capped with no marker;
5. no plan was written: an empty directory, a journal event or a listing
   entry appears;
6. saving fails (the plans dir cannot be created): the worktree is not
   removed, or the close fails;
7. the copy is world-readable (not 0600), or is overwritten by a second save
   in the same second;
8. a `name` with a path traversal (`../`, a bare path, another task's file, a
   name that is not a saved copy) is served instead of a 404;
9. `task.plan_saved` is missing from the task's events, or carries a wrong
   byte count;
10. the text is interpreted: the API returns it as anything but a JSON string.

The artifact is tests/e2e/artifacts/m4_keep_plans.e2e.json."""

import os
import stat
from pathlib import Path

from switchboard.core.plan_keep import MAX_PLAN_BYTES, TRUNCATION_MARKER
from tests.e2e.m4_harness import World

PLAN = "# Design\n\nStep 1: add the route.\n<script>alert(1)</script>\n"


def plan_task(w: World, title: str) -> tuple[str, Path]:
    """A started plan-mode task: its id and worktree."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": "app", "mode": "plan", "start": True},
    )
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    detail = w.wait(
        lambda: (d := w.api("GET", f"/api/tasks/{tid}").json())["runs"] and d,
        f"the run of {title}",
    )
    worktree = Path(detail["runs"][0]["worktree"])
    assert (worktree / ".git").exists()
    return tid, worktree


def write_plan(worktree: Path, data: bytes | str) -> Path:
    out = worktree / ".switchboard"
    out.mkdir(exist_ok=True)
    path = out / "plan.md"
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    return path


def close(w: World, tid: str, worktree: Path) -> dict:
    r = w.api("POST", f"/api/tasks/{tid}/close", json={"status": "done"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"
    assert not worktree.exists(), "the worktree was not removed"
    return r.json()


def listing(w: World, tid: str) -> list[dict]:
    r = w.api("GET", f"/api/tasks/{tid}/plans")
    assert r.status_code == 200, r.text
    return r.json()


def saved_events(w: World, tid: str) -> list[dict]:
    events = w.api("GET", f"/api/tasks/{tid}").json()["events"]
    return [e for e in events if e["kind"] == "task.plan_saved"]


def test_m4_keep_plans(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, orchestrator=False)
    w.start()
    try:
        # 1. a plan is written, the task closes, the worktree goes, the plan stays.
        t1, wt1 = plan_task(w, "Plan the queue route")
        write_plan(wt1, PLAN)
        close(w, t1, wt1)
        [one] = listing(w, t1)
        assert one["bytes"] == len(PLAN.encode())
        got = w.api("GET", f"/api/tasks/{t1}/plans/{one['name']}")
        assert got.status_code == 200 and got.json()["text"] == PLAN
        [ev] = saved_events(w, t1)
        assert ev["bytes"] == one["bytes"] and ev["path"].endswith(one["name"])
        copy = w.state / "plans" / t1 / one["name"]
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert copy.read_text() == PLAN
        w.record(
            "1 plan survives its worktree",
            task=t1,
            plans=listing(w, t1),
            text_is_json_string=got.json()["text"] == PLAN,
            mode=oct(stat.S_IMODE(copy.stat().st_mode)),
            event={"kind": ev["kind"], "bytes": ev["bytes"]},
            worktree_removed=not wt1.exists(),
        )

        # 2. a symlink to a secret, and a symlinked .switchboard: refused.
        secret = tmp_path / "ssh" / "id_rsa"
        secret.parent.mkdir()
        secret.write_text("PRIVATE KEY\n")
        t2, wt2 = plan_task(w, "Symlinked plan")
        (wt2 / ".switchboard").mkdir()
        (wt2 / ".switchboard" / "plan.md").symlink_to(secret)
        close(w, t2, wt2)
        t3, wt3 = plan_task(w, "Symlinked dir")
        (wt3 / ".switchboard").symlink_to(secret.parent)
        (secret.parent / "plan.md").write_text("PRIVATE PLAN\n")
        close(w, t3, wt3)
        assert listing(w, t2) == [] and listing(w, t3) == []
        assert not (w.state / "plans" / t2).exists()
        assert not (w.state / "plans" / t3).exists()
        assert saved_events(w, t2) == [] and saved_events(w, t3) == []
        assert secret.read_text() == "PRIVATE KEY\n"  # nothing touched it
        w.record(
            "2 symlinks refused",
            file_symlink=listing(w, t2),
            dir_symlink=listing(w, t3),
        )

        # 3. a FIFO (would block a naive read) and a hard link: refused.
        t4, wt4 = plan_task(w, "Fifo plan")
        (wt4 / ".switchboard").mkdir()
        os.mkfifo(wt4 / ".switchboard" / "plan.md")
        close(w, t4, wt4)
        t5, wt5 = plan_task(w, "Hard linked plan")
        (wt5 / ".switchboard").mkdir()
        os.link(secret, wt5 / ".switchboard" / "plan.md")
        close(w, t5, wt5)
        assert listing(w, t4) == [] and listing(w, t5) == []
        w.record(
            "3 fifo and hard link refused",
            fifo=listing(w, t4),
            hard_link=listing(w, t5),
        )

        # 4. a huge plan is cut at 1 MiB with a marker.
        t6, wt6 = plan_task(w, "Huge plan")
        write_plan(wt6, b"x" * (MAX_PLAN_BYTES + 5000))
        close(w, t6, wt6)
        [big] = listing(w, t6)
        assert big["bytes"] == MAX_PLAN_BYTES + len(TRUNCATION_MARKER)
        text = w.api("GET", f"/api/tasks/{t6}/plans/{big['name']}").json()["text"]
        assert text.endswith(TRUNCATION_MARKER.decode())
        assert text.count("x") == MAX_PLAN_BYTES
        w.record(
            "4 huge plan truncated",
            plans=listing(w, t6),
            kept_x=text.count("x"),
            marker=TRUNCATION_MARKER.decode(),
        )

        # 5. no plan file: a no-op (no dir, no event, empty list).
        t7, wt7 = plan_task(w, "No plan written")
        close(w, t7, wt7)
        assert listing(w, t7) == [] and saved_events(w, t7) == []
        assert not (w.state / "plans" / t7).exists()
        w.record("5 no plan is a no-op", plans=listing(w, t7))

        # 6. saving fails (plans is a file): the task still closes and the
        # worktree is still removed.
        t8, wt8 = plan_task(w, "Save fails")
        write_plan(wt8, PLAN)
        keep = w.state / "plans"
        moved = keep.rename(tmp_path / "plans-aside")
        keep.write_text("not a directory")
        try:
            close(w, t8, wt8)
        finally:
            keep.unlink()
            moved.rename(keep)
        assert listing(w, t8) == [] and saved_events(w, t8) == []
        w.record("6 failed save still removes the worktree", plans=listing(w, t8))

        # 7. two saves in the same second keep both copies.
        t9, wt9 = plan_task(w, "Twice")
        write_plan(wt9, "first\n")
        from switchboard.core import plan_keep

        now = w.call(w.core.clock)
        first = plan_keep.keep_plan(w.state, t9, wt9, now)
        write_plan(wt9, "second\n")
        second = plan_keep.keep_plan(w.state, t9, wt9, now)
        assert first and second and first != second
        assert first.read_text() == "first\n" and second.read_text() == "second\n"
        close(w, t9, wt9)
        w.record("7 same-second saves both kept", plans=listing(w, t9))

        # 8. traversal and unknown names are 404s; so is an unknown task.
        name = one["name"]
        bad = [
            f"/api/tasks/{t1}/plans/..%2F..%2Fstate.db",
            f"/api/tasks/{t1}/plans/%2Fetc%2Fpasswd",
            f"/api/tasks/{t1}/plans/%2E%2E",
            f"/api/tasks/{t1}/plans/{name}%00",
            f"/api/tasks/{t1}/plans/plan-20260101T000000Z.md",
            f"/api/tasks/{t1}/plans/notes.md",
            f"/api/tasks/{t7}/plans/{name}",  # a task that saved nothing
            f"/api/tasks/t_nope/plans/{name}",
            "/api/tasks/t_nope/plans",
            f"/api/tasks/..%2F{t1}/plans/{name}",
        ]
        codes = {p.split("/api/tasks/")[1]: w.api("GET", p).status_code for p in bad}
        assert set(codes.values()) == {404}, codes
        w.record(
            "8 traversal and unknown names are 404",
            statuses=sorted(set(codes.values())),
            attempts=len(codes),
        )
    finally:
        w.stop()
    w.write_artifact("m4_keep_plans")
