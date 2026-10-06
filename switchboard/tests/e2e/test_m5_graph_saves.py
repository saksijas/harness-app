# switchboard/tests/e2e/test_m5_graph_saves.py (M5 Task 15)
"""Graph saves loss and tampering, backup and restore (spec §9, §11.2
scenario 4; B8, S1, S5, S6).

Failure modes: a lost or older saves file replaying an effect, or starting a
second candidate or PR (a); an unreadable save row for one thread that stops
the daemon or loses the old thread's rows (b); a json-tagged save row that
revives an object (b2, S1); a corrupt saves file that fails a delivery, or is
silently replaced, instead of waiting with the move-aside fix (c); the doctor
creating a -wal or -shm file next to a damaged database (c, S4); a restored
older backup pair that pushes or opens a second PR, or a backup that carries
the gh or Linear credentials (d, S6); a saves path outside the state dir
accepted at config load (e, S5). Nothing is ever deleted: a replaced saves
file is renamed aside and old thread rows stay.

As built (where the plan and the code differ, the code wins):
- (c) the workflow's waiting reason is the acceptance's reason, "the LangGraph
  executor is unavailable: graph saves: <detail>; see `switchboard doctor`
  (executor)" (M5 final fix B); the move-aside fix is the failed check's
  `fix` (`GET /api/executor`) and the doctor's lines, not part of the waiting
  reason.
- (c) the doctor is called while the daemon is stopped (the S4 case: a
  non-immutable open of a stopped WAL database is what leaves side files).

Artifact: tests/e2e/artifacts/m5_graph_saves.e2e.json (one world per test)
and the companions artifacts/m5_graph/m5_graph_saves.<world>.graph.e2e.json.
"""

import hashlib
import json
import os
import random
import stat
import sys
from pathlib import Path

import pytest
import yaml
from langchain_core.load.load import Reviver
from langchain_core.messages import HumanMessage

from switchboard.cli import main
from switchboard.config import load_config
from switchboard.workflow import records
from switchboard.workflow.graph import acceptance, saves
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import (
    Agents,
    World,
    admit_to_build,
    commit_build,
    end_turn,
    gh_calls,
    wf_events,
    write_world_artifact,
)

ARTIFACT = "m5_graph_saves"
# One entry per world: a, b, b2, c, d, e.
ARTIFACT_KEYS = ("m5_graph_saves", ("worlds",))
SECRET = "T15-PLANTED-SECRET-0123456789"
DAEMON_USER = "switchboard"
# The validation command sleeps on its first run only (M4's restart world).
SLEEP_ONCE = (
    "import os, sys, time\n"
    "marker = sys.argv[1]\n"
    "if not os.path.exists(marker):\n"
    "    open(marker, 'w').close()\n"
    "    time.sleep(600)\n"
    "print('checks ok')\n"
)
JUNK = b"\xc1" * 64  # 0xc1 is never valid msgpack
LC_ROW = json.dumps(
    {
        "lc": 1,
        "type": "constructor",
        "id": ["langchain_core", "messages", "HumanMessage"],
        "kwargs": {"content": "forged by the T15 world"},
    }
).encode()


# --- helpers -------------------------------------------------------------------------


def _world(tmp_path: Path, monkeypatch, **kw) -> World:
    m5.install_socket_guard(monkeypatch)
    w = World(tmp_path, monkeypatch, executor="langgraph", **kw)
    m5.enable_reflog(w)
    return w


def _thread(w: World) -> records.GraphThread:
    thread = w.call(records.graph_thread, w.core, w._wf())
    assert thread is not None, "the workflow has no graph thread"
    return thread


def _steps(w: World) -> list[list]:
    return [[s["seq"], s["kind"], s["state"]] for s in w.steps()]


def _on_graph(w: World) -> bool:
    return w.workflow()["executor"] == "langgraph"


def _open_run(w: World, kind: str) -> dict:
    """The running `kind` step's run, once the graph paused on it (an agent
    that acts before the pause would make the companion timing-dependent)."""
    step = w.wait(lambda: w.step(kind, "running"), f"the {kind} run", 60)
    run = w.wait(lambda: w.run_of(step), f"the {kind} run row")
    if _on_graph(w):
        m5.wait_parked(w, run_id=run["id"])
    return run


def _to_review(w: World, a: Agents, title: str) -> dict:
    """M4's admit_to_review, each act after the graph paused for it."""
    tid = w.admit(title, f"Make POST /queue answer 409 ({title}).")
    prun = _open_run(w, "plan")
    a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    m5.wait_parked(w, question_id=gate["id"])
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    brun = _open_run(w, "build")
    head = commit_build(a, brun)
    a.finish(brun)
    return {"task": tid, "head": head, "review_run": _open_run(w, "review")}


def _delivered(w: World) -> None:
    """The review approves; publication runs; the PR notice is sent."""
    run = _open_run(w, "review")
    a = Agents(w)
    a.review(run, verdict="approved")
    a.finish(run)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    w.wait(
        lambda: any(t.startswith("PR opened: ") for t in w.telegram_texts()),
        "the PR opened notice on Telegram",
    )
    w.settle()


def _effects(w: World) -> dict:
    got = m5.effects(w)
    got["notices"] = [n.split(":")[0] for n in got["notices"]]
    return got


def _nodes(trace: list) -> list[str]:
    seen: list[str] = []
    for node, _step, _action in trace:
        if node not in seen:
            seen.append(node)
    return seen


def _thread_resets(w: World) -> list[dict]:
    return wf_events(w, "graph.thread_reset")  # the data's keys, at, kind


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _spies(monkeypatch) -> list:
    """Every value langchain's Reviver was asked to revive, and every
    HumanMessage constructed (S1: a forged `lc` row must construct nothing)."""
    seen: list = []
    real_revive, real_init = Reviver.__call__, HumanMessage.__init__

    def revive(self, value):
        seen.append(["revive", value])
        return real_revive(self, value)

    def init(self, *args, **kwargs):
        seen.append(["HumanMessage", args, kwargs])
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(Reviver, "__call__", revive)
    monkeypatch.setattr(HumanMessage, "__init__", init)
    return seen


# --- (a) the saves file moved aside --------------------------------------------------


def test_m5_graph_saves_a_file_moved_aside(tmp_path, monkeypatch):
    marker = tmp_path / "first-run"
    w = _world(
        tmp_path,
        monkeypatch,
        validation=[
            {"name": "unit", "run": [sys.executable, "-c", SLEEP_ONCE, str(marker)]}
        ],
    )
    w.start()
    try:
        a = Agents(w)
        f = admit_to_build(w, a, "Saves file moved aside")
        head = commit_build(a, f["build_run"])
        end_turn(w, f["build_run"])
        w.wait(marker.exists, "the validation command running", 60)
        path = saves.saves_path(w.config.settings)
        thread = _thread(w)
        before = _steps(w)
        assert before[-1][1:] == ["validate", "running"], before
        w.record(
            "1 stopped mid-validation",
            task=f["task"],
            head=head,
            thread=[thread.thread_id, thread.generation, thread.graph],
            steps=before,
        )
        w.stop()
        old_rows = m5.save_rows(path)
        assert old_rows.get(thread.thread_id), old_rows
        aside = m5.move_aside(path, "aside-1")
        assert not os.path.lexists(path)

        w.start()
        accepted = w.engine.executor_status["langgraph"]
        assert accepted.passed, accepted.reason
        assert path.is_file() and path.stat().st_ino != aside.stat().st_ino
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        after = _thread(w)
        assert [after.thread_id, after.generation] == [thread.thread_id, 1]
        assert _thread_resets(w) == []
        assert _steps(w)[: len(before) - 1] == before[:-1]  # nothing redone
        vals = w.call(
            lambda: [
                [v.attempt, v.status]
                for c in records.candidates_of(w.core, w._wf())
                for v in records.validations_of(w.core, c.id)
            ]
        )
        assert vals == [[1, "interrupted"], [2, "passed"]], vals
        w.record(
            "2 moved aside, started: a fresh file, the thread from START",
            acceptance=[[c.name, c.ok] for c in accepted.checks],
            fresh_file=True,
            aside_kept=m5.save_rows(aside) == old_rows,
            thread=[after.thread_id, after.generation],
            validations=vals,
            steps=_steps(w),
        )

        _delivered(w)
        got = _effects(w)
        trace = m5.graph_trace(w)
        nodes = _nodes(trace)
        assert nodes[0] == "__start__", nodes
        assert nodes[1] == "validate", nodes  # START routes to the open step
        assert not {"plan", "plan_gate", "build", "freeze"} & set(nodes), nodes
        assert got["runs_per_step"] == {"1:plan": 1, "3:build": 1, "6:review": 1}, got
        assert len(got["candidates"]) == 1 and got["prs"] == 1, got
        assert got["remote_updates"] == 1 and got["diverged"] == 0, got
        assert len(w.prs()) == 1
        w.record(
            "3 delivered: one candidate, one push, one PR",
            nodes=nodes,
            effects=got,
            snapshot=w.snapshot(),
        )
        assert m5.outbound() == []
        write_world_artifact(w, ARTIFACT, "a")
        m5.write_companion(w, f"{ARTIFACT}.a")
    finally:
        w.stop()
    assert m5.save_rows(aside) == old_rows  # the old file is kept as it was


# --- (b), (b2) one thread's newest save tampered ------------------------------------


def _tampered_world(tmp_path, monkeypatch, world: str, tamper) -> dict:
    """Stop while the review runs (the thread parked at await_outcome), tamper
    with the thread's newest save, start: generation 2, the old rows kept,
    the delivery ends with one PR. `tamper(path, thread_id) -> (tag, blob)`."""
    w = _world(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = _to_review(w, a, f"Tampered save {world}")
        thread = _thread(w)
        assert thread.position["node"] == "await_outcome", thread.position
        w.record(
            "1 the review runs: the thread parked",
            task=f["task"],
            thread=[thread.thread_id, thread.generation],
            parked_at=thread.position["node"],
        )
        w.stop()
        path = saves.saves_path(w.config.settings)
        assert m5.side_files(path) == []
        old_rows = m5.save_rows(path)
        tag, blob = tamper(path, thread.thread_id)
        save_id, *tampered = m5.newest_save(path, thread.thread_id)
        assert tampered == [tag, blob]

        w.start()
        wf = w._wf()
        w.wait(lambda: _thread(w).generation == 2, "generation 2", 30)
        w.settle()
        new = _thread(w)
        assert new.thread_id == f"{wf}:g2", new
        resets = _thread_resets(w)
        assert [[r["old_thread_id"], r["thread_id"]] for r in resets] == [
            [thread.thread_id, new.thread_id]
        ], resets
        assert w.question() is None  # no failure question
        assert w.step("review", "running") is not None
        w.record(
            "2 started on the tampered save: generation 2",
            thread=[new.thread_id, new.generation],
            resets=len(resets),
            parked_at=new.position.get("node"),
            question=None,
        )

        _delivered(w)
        got = _effects(w)
        assert got["prs"] == 1 and len(w.prs()) == 1, got
        assert got["remote_updates"] == 1 and len(got["candidates"]) == 1, got
        assert got["runs_per_step"]["6:review"] == 1 and got["diverged"] == 0, got
        w.record(
            "3 delivered: one PR",
            effects=got,
            snapshot=w.snapshot(),
            nodes=_nodes(m5.graph_trace(w)),
        )
        assert m5.outbound() == []
    finally:
        w.stop()
    rows = m5.save_rows(path)
    assert rows[thread.thread_id] == old_rows[thread.thread_id]  # kept
    assert rows[new.thread_id]["checkpoints"] > 0
    assert m5.newest_save(path, thread.thread_id) == (save_id, *tampered)
    w.record(
        "4 the saves file after the stop",
        old_rows_kept=True,
        tampered_row_kept=True,
        threads=sorted(rows),
    )
    return {"world": w, "error": resets[0]["error"]}


def test_m5_graph_saves_b_corrupt_save_new_generation(tmp_path, monkeypatch):
    def tamper(path: Path, thread_id: str) -> tuple[str, bytes]:
        _, tag, _ = m5.newest_save(path, thread_id)
        m5.tamper_newest_save(path, thread_id, JUNK)
        return tag, JUNK

    out = _tampered_world(tmp_path, monkeypatch, "b", tamper)
    w = out["world"]
    write_world_artifact(w, ARTIFACT, "b")
    m5.write_companion(w, f"{ARTIFACT}.b")


def test_m5_graph_saves_b2_json_tag_refused(tmp_path, monkeypatch):
    seen = _spies(monkeypatch)

    def tamper(path: Path, thread_id: str) -> tuple[str, bytes]:
        m5.tamper_newest_save(path, thread_id, LC_ROW, type_tag="json")
        return "json", LC_ROW

    out = _tampered_world(tmp_path, monkeypatch, "b2", tamper)
    w = out["world"]
    assert "type tag 'json' was refused" in out["error"], out["error"]
    assert seen == []  # nothing revived, no HumanMessage constructed
    w.record(
        "5 the json row: refused, nothing constructed",
        error=out["error"],
        revived=seen,
    )
    write_world_artifact(w, ARTIFACT, "b2")
    m5.write_companion(w, f"{ARTIFACT}.b2")


# --- (c) the whole file replaced with random bytes ----------------------------------


def test_m5_graph_saves_c_corrupt_file_waits_then_repairs(
    tmp_path, monkeypatch, capsys
):
    w = _world(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = _to_review(w, a, "Saves file replaced")
        wf = w._wf()
        w.stop()
        path = saves.saves_path(w.config.settings)
        db = w.config.settings.db_path
        assert m5.side_files(path) == []
        aside = m5.move_aside(path, "kept")  # the real file stays, renamed
        _write_private(path, random.Random(15).randbytes(16384))
        w.record("1 stopped while the review runs; the file is noise", task=f["task"])

        w.start()
        status = w.engine.executor_status["langgraph"]
        assert not status.passed
        failed = [c for c in status.checks if not c.ok]
        assert failed[0].name == "graph saves", status.checks
        assert "aside" in failed[0].fix, failed[0]
        w.settle()
        reason = w.wait(
            lambda: w.call(w.engine.waiting_reason, wf), "the waiting reason", 30
        )
        # M5 final fix B: the reason said once (P2-3)
        assert reason.startswith(
            "the LangGraph executor is unavailable: graph saves: "
        ), reason
        assert reason.endswith("; see `switchboard doctor` (executor)"), reason
        # end M5 final fix B
        assert w.question() is None  # waits, never fails
        assert w.workflow()["status"] == "active"
        api = w.api("GET", "/api/executor").json()
        (check,) = [c for c in api["acceptance"] if c["name"] == "graph saves"]
        assert not check["ok"] and "aside" in check["fix"], check
        assert api["new_admissions"] == "python", api
        w.record(
            "2 started: acceptance fails on graph saves, the delivery waits",
            acceptance=[[c.name, c.ok] for c in status.checks],
            waiting=reason,
            fix=check["fix"],
            new_admissions=api["new_admissions"],
            question=None,
        )
        w.stop()

        # the doctor while the daemon is stopped: the FAIL line, no side file
        sides = {"saves": m5.side_files(path), "core": m5.side_files(db)}
        assert sides == {"saves": [], "core": []}, sides
        lines = acceptance.doctor_checks(
            load_config(w.cfg), environ={}, daemon_user=DAEMON_USER, uid_of=None
        )
        by = {c.name: c for c in lines}
        assert {"saves": m5.side_files(path), "core": m5.side_files(db)} == sides
        assert not by["graph saves"].ok, by["graph saves"]
        assert "is not a readable SQLite database" in by["graph saves"].detail
        assert "aside" in by["graph saves"].detail
        repair = f"sudo -u {DAEMON_USER} switchboard workflow executor {wf} python"
        assert repair in by["executor"].detail, by["executor"].detail
        w.record(
            "3 doctor: graph saves FAIL, no -wal/-shm made",
            lines=[[c.name, c.ok] for c in lines],
            graph_saves=by["graph saves"].detail,
            executor_names_repair=True,
            side_files=sides,
        )

        # the repair while the daemon runs: the tick hands it to Python
        w.start()
        assert not w.engine.executor_status["langgraph"].passed
        code = main(["workflow", "executor", wf, "python", "--config", str(w.cfg)])
        printed = capsys.readouterr()
        assert code == 0, printed.err
        w.wait(lambda: w.workflow()["executor"] == "python", "the repair", 10)
        _delivered(w)
        got = _effects(w)
        assert got["prs"] == 1 and len(w.prs()) == 1, got
        assert got["remote_updates"] == 1 and len(got["candidates"]) == 1, got
        assert w.workflow()["executor"] == "python"
        events = [e["kind"] for e in w.call(w.core.events_for, "workflow", wf)]
        assert events.count("workflow.executor_changed") == 1, events
        w.record(
            "4 repaired to python: delivered with one PR",
            printed=printed.out.strip(),
            executor=w.workflow()["executor"],
            effects=got,
            snapshot=w.snapshot(),
        )
        assert m5.outbound() == []
        write_world_artifact(w, ARTIFACT, "c")
    finally:
        w.stop()
    assert aside.is_file()  # the old file was never removed


# --- (d) backup while the review waits, restore after the PR ------------------------


def test_m5_graph_saves_d_backup_and_restore(tmp_path, monkeypatch, capsys):
    w = _world(tmp_path, monkeypatch)
    planted = {
        "gh/hosts.yml": f"github.com:\n    oauth_token: {SECRET}\n",
        "linear/api-key": f"{SECRET}\n",
    }
    for name, text in planted.items():
        (w.state / name).parent.mkdir(mode=0o700)
        _write_private(w.state / name, text.encode())
    w.start()
    try:
        a = Agents(w)
        f = _to_review(w, a, "Backup and restore")
        wf = w._wf()
        # M5 final fix A: a laptop backup goes under $HOME (the harness's temp
        # home), outside every sandbox read allow; was `tmp_path / "backups"`.
        out = Path(os.environ["HOME"]) / "switchboard-backups"
        # end M5 final fix A
        code = main(["backup", "--config", str(w.cfg), "--out", str(out)])
        printed = capsys.readouterr()
        assert code == 0, printed.err
        (backup,) = list(out.iterdir())
        manifest = json.loads((backup / "manifest.json").read_text())
        names = sorted(str(p.relative_to(backup)) for p in backup.rglob("*"))
        assert not [n for n in names if n.split("/")[0] in ("gh", "linear", "git")]
        for p in backup.rglob("*"):
            mode = stat.S_IMODE(p.stat().st_mode)
            assert mode == (0o700 if p.is_dir() else 0o600), (p, oct(mode))
            assert p.is_dir() or SECRET.encode() not in p.read_bytes(), p
        assert stat.S_IMODE(backup.stat().st_mode) == 0o700
        files = [[e["order"], e["name"], e["status"]] for e in manifest["files"]]
        assert files[:2] == [
            [1, "graph-saves.sqlite", "copied"],
            [2, "sb.db", "copied"],
        ], files
        w.record(
            "1 backup while the review runs",
            task=f["task"],
            exit=code,
            files=files,
            skipped=manifest["skipped"],
            entries=names,
            planted_absent=True,
        )

        _delivered(w)
        branch = w.workflow()["branch"]
        pushed = w.remote_sha(branch)
        first = _effects(w)
        assert first["prs"] == 1 and first["remote_updates"] == 1, first
        w.record("2 delivered: one push, one PR", pushed=pushed, effects=first)
        w.stop()

        # restore: the live pair moved aside, the backup pair copied in
        db = w.config.settings.db_path
        path = saves.saves_path(w.config.settings)
        m5.move_aside(db, "live")
        m5.move_aside(path, "live")
        digests = {e["name"]: e["sha256"] for e in manifest["files"]}
        for name in ("graph-saves.sqlite", "sb.db"):
            _write_private(w.state / name, (backup / name).read_bytes())
            assert _sha256(w.state / name) == digests[name], name
        w.record("3 restored the backup pair", sha256_match=True)

        w.start()
        assert w.engine.executor_status["langgraph"].passed
        assert w.workflow()["status"] == "active"  # Core is back before the PR
        _delivered(w)
        got = _effects(w)
        assert w.remote_sha(branch) == pushed  # ls-remote shows the SHA
        assert len(gh_calls(w, "pr", "create")) == 1 and len(w.prs()) == 1, got
        assert got["remote_updates"] == 1, got  # still the one update
        assert got["diverged"] == 0, got
        # As built: the restored Core has no push op, so publication pushes
        # the same SHA again (a no-op: no remote update; only an attempted or
        # uncertain op reconciles through ls-remote); the PR is adopted.
        ops = w.call(
            lambda: [
                [o.kind, o.state, (o.receipt or {}).get("adopted")]
                for o in records.ops_of(w.core, wf)
            ]
        )
        assert ops == [["push", "succeeded", False], ["pr", "succeeded", True]], ops
        w.record(
            "4 restarted on the backup: review and publication again, adopted",
            ops=ops,
            effects=got,
            pr_list_calls=len(gh_calls(w, "pr", "list")) > 0,
            snapshot=w.snapshot(),
        )
        assert m5.outbound() == []
        write_world_artifact(w, ARTIFACT, "d")
        m5.write_companion(w, f"{ARTIFACT}.d")
    finally:
        w.stop()


# --- (e) a saves path outside the state dir -----------------------------------------


def test_m5_graph_saves_e_path_outside_state_dir_refused(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, executor="langgraph")
    cfg = w.cfg / "switchboard.yaml"
    valid = yaml.safe_load(cfg.read_text())
    cases = {
        "outside": tmp_path / "elsewhere" / "graph-saves.sqlite",
        "dot-dot": w.state / ".." / "elsewhere" / "graph-saves.sqlite",
        "sibling prefix": tmp_path / "state-evil" / "graph-saves.sqlite",
        "the state dir": w.state,
        "relative": Path("graph-saves.sqlite"),
    }
    refused = []
    for case, where in cases.items():
        data = json.loads(json.dumps(valid))
        data["delivery"]["graph_saves"] = str(where)
        cfg.write_text(yaml.safe_dump(data))
        with pytest.raises(Exception) as err:  # pydantic's error or ConfigError
            load_config(w.cfg)
        lines = [x.strip() for x in str(err.value).splitlines()]
        at = next((i for i, x in enumerate(lines) if "graph_saves" in x), None)
        assert at is not None, str(err.value)
        if lines[at] == "delivery.graph_saves":  # pydantic's location line
            at += 1
        line = f"{lines[at].split(' [type=')[0]} (delivery.graph_saves)"
        assert not os.path.lexists(where) or where == w.state, where
        refused.append([case, line])
    assert not (tmp_path / "elsewhere").exists()
    assert not (tmp_path / "state-evil").exists()
    cfg.write_text(yaml.safe_dump(valid))
    assert load_config(w.cfg).settings.delivery.graph_saves is None
    w.record("1 graph_saves outside the state dir: refused at load", refused=refused)
    write_world_artifact(w, ARTIFACT, "e")
