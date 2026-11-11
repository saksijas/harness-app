"""016 salvage (Harness 477): new workers wait while host memory is low,
end to end on the daemon's real tick (`M4RWorld`).

The memory reader is the external boundary (`/proc/meminfo`, `vm_stat`):
`host_pressure.read_free_bytes` is scripted, GiB by tick. Everything else is
the daemon's own: the tick samples, `capacity.has_global_slot` holds, the
queue pump starts what it allows.

The ways it can fail, written down before the code:

1. The gate acts when it is not configured (no floors: always green).
2. Red stops or pauses a running worker (it only holds new starts).
3. Red lets a new task start (a manual start, or the queue pump).
4. The level flaps: it relaxes on the first calmer sample, or jumps from red
   straight to green. It must worsen at once and relax one step per
   `calm_samples` calmer samples in a row.
5. Yellow holds a task start (only background work waits on yellow), or
   lets background work start.
6. An unreadable sample (`None`) reads as 0 free and turns red; it keeps the
   last level.
7. A level change is not recorded, or one is recorded per tick: one
   `host.pressure` event per change, with the level and the free GiB.

`test_low_memory_holds_new_workers` writes `host_pressure.e2e.json`.
"""

from switchboard.config import HostPressureSettings
from switchboard.core import host_pressure
from tests.e2e.m4r_harness import M4RWorld

GIB = 1024**3


def test_off_without_floors() -> None:  # 1
    assert host_pressure.classify(HostPressureSettings(), 0) == "green"
    s = HostPressureSettings(yellow_free_gib=4, red_free_gib=2)
    assert host_pressure.classify(s, 1 * GIB) == "red"
    assert host_pressure.classify(s, 3 * GIB) == "yellow"
    assert host_pressure.classify(s, 5 * GIB) == "green"


def test_low_memory_holds_new_workers(tmp_path, monkeypatch) -> None:
    w = M4RWorld(tmp_path, monkeypatch)
    w.edit_settings(
        host_pressure={"yellow_free_gib": 4, "red_free_gib": 2, "calm_samples": 2}
    )
    free: list[float | None] = [8.0]
    monkeypatch.setattr(
        host_pressure,
        "read_free_bytes",
        lambda: None if free[0] is None else int(free[0] * GIB),
    )
    w.start()
    try:

        def start(title: str) -> str:
            r = w.api("POST", "/api/tasks", json={"title": title, "repo": "app",
                                                   "start": True})  # fmt: skip
            assert r.status_code == 201, r.text
            return r.json()["id"]

        def runs(task: str) -> list[dict]:
            return w.api("GET", f"/api/tasks/{task}").json()["runs"]

        def levels() -> list[tuple[str, float]]:
            return [
                (e["level"], e["free_gib"])
                for e in w.rows(
                    "SELECT json_extract(data_json, '$.level') AS level,"
                    " json_extract(data_json, '$.free_gib') AS free_gib"
                    " FROM events WHERE kind = 'host.pressure' ORDER BY id"
                )
            ]

        def tick(gib: float | None) -> str:
            free[0] = gib
            w.tick(seconds=30)
            return w.call(host_pressure.level, w.core)

        a = start("Before the pressure")
        first = w.wait(lambda: (got := runs(a)) and got[0], "the first run")
        assert first["status"] == "running"
        assert tick(8) == "green" and levels() == []

        assert tick(1) == "red"  # 4: at once
        assert runs(a)[0]["status"] == "running"  # 2
        b = start("During the pressure")
        tick(1)
        assert runs(b) == []  # 3: the start and the pump both hold
        assert tick(None) == "red"  # 6
        assert tick(8) == "red"  # 4: one calm sample is not enough
        assert runs(b) == []
        assert tick(8) == "yellow"  # 4: one step, not straight to green
        held = w.call(w.manager.global_slot_free, background=True)
        assert not held  # 5: background work still waits
        w.wait(lambda: (got := runs(b)) and got[0], "the held task's run")  # 5
        assert tick(8) == "yellow"
        assert tick(8) == "green"
        assert w.call(w.manager.global_slot_free, background=True)
        assert tick(8) == "green"
        assert levels() == [("red", 1.0), ("yellow", 8.0), ("green", 8.0)]  # 7
        assert runs(a)[0]["status"] == "running"  # 2: never stopped
        w.record(
            "low memory holds new workers, never running ones",
            levels=levels(),
            first_run=runs(a)[0]["status"],
            held_task_runs=len(runs(b)),
        )
        w.write_artifact("host_pressure")
    finally:
        w.stop()
