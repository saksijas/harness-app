"""016s-a: the disk floor, the load ratio, red's checkpoint request and the
typecheck permit."""

import asyncio
import threading
import time

import pytest

from switchboard.config import HostPressureSettings
from switchboard.core import host_pressure as hp
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.devtools import testsel

GIB = hp.GIB


@pytest.fixture
def core(tmp_path):
    return Core(connect(tmp_path / "db.sqlite"))


def settings(**kw) -> HostPressureSettings:
    return HostPressureSettings(calm_samples=2, **kw)


def test_disk_alone_drives_yellow_and_red_with_hysteresis(core):
    s = settings(yellow_free_disk_gib=20, red_free_disk_gib=5)
    assert hp.observe(core, s, None, disk=50 * GIB) == "green"
    assert hp.observe(core, s, None, disk=10 * GIB) == "yellow"
    assert hp.observe(core, s, None, disk=2 * GIB) == "red"
    assert hp.observe(core, s, None, disk=50 * GIB) == "red"  # one calm sample
    assert hp.observe(core, s, None, disk=50 * GIB) == "yellow"
    assert "disk: 2.0 GiB" in (hp.holds(core, background=True) or "")


def test_load_alone_drives_yellow_and_red_with_hysteresis(core):
    s = settings(yellow_load_ratio=1.0, red_load_ratio=2.0)
    assert hp.observe(core, s, None, load=0.2) == "green"
    assert hp.observe(core, s, None, load=1.5) == "yellow"
    assert hp.observe(core, s, None, load=3.0) == "red"
    assert hp.observe(core, s, None, load=0.1) == "red"
    assert hp.observe(core, s, None, load=0.1) == "yellow"
    assert hp.observe(core, s, None, load=0.1) == "yellow"
    assert hp.observe(core, s, None, load=0.1) == "green"


def test_worst_level_wins_and_names_the_cause(core):
    s = settings(
        yellow_free_gib=4,
        red_free_gib=2,
        yellow_free_disk_gib=20,
        red_free_disk_gib=5,
        yellow_load_ratio=1.0,
        red_load_ratio=2.0,
    )
    assert hp.assess(s, 8 * GIB, 10 * GIB, 0.1) == ("yellow", "disk: 10.0 GiB free")
    level, cause = hp.assess(s, 3 * GIB, 10 * GIB, 2.5)
    assert (level, cause) == ("red", "load: 2.50 per core")
    assert hp.assess(s, 8 * GIB, 50 * GIB, 0.1) == ("green", "")
    assert hp.observe(core, s, 3 * GIB, 10 * GIB, 2.5) == "red"
    assert "load: 2.50 per core" in hp.holds(core)


def test_signals_off_by_default(core):
    assert hp.observe(core, HostPressureSettings(), 0, 0, 99.0) == "green"


def test_readers():
    assert hp.read_free_disk() is None
    assert hp.read_free_disk(__file__ and __import__("pathlib").Path("/")) > 0
    assert hp.read_load_ratio() is None or hp.read_load_ratio() >= 0


class FakeManager:
    def __init__(self):
        self.sent = []

    async def send(self, run_id, text, mode, *, source):
        self.sent.append((run_id, text, mode, source))


def test_checkpoint_once_per_red_entry(core):
    s = settings(red_free_disk_gib=5)
    t = core.create_task("T", "app")
    build = core.create_run(t.id, "claude", "build", "claude-a", "/wt", "b")
    plan = core.create_run(t.id, "claude", "plan", "claude-a", "/wt2", "b2")
    idle = core.create_run(t.id, "claude", "build", "claude-a", "/wt3", "b3")
    for r in (build, plan, idle):
        core.set_run_status(r.id, "running")
    core.set_run_status(idle.id, "idle")
    mgr = FakeManager()

    async def go():
        hp.observe(core, s, None, disk=1 * GIB)
        assert await hp.request_checkpoints(core, mgr) == [build.id]
        hp.observe(core, s, None, disk=1 * GIB)  # still red: no new request
        assert await hp.request_checkpoints(core, mgr) == []
        for _ in range(4):  # back to green, then red again
            hp.observe(core, s, None, disk=50 * GIB)
        assert await hp.request_checkpoints(core, mgr) == []
        hp.observe(core, s, None, disk=1 * GIB)
        assert await hp.request_checkpoints(core, mgr) == [build.id]

    asyncio.run(go())
    assert len(mgr.sent) == 2
    _, text, mode, source = mgr.sent[0]
    assert text == (
        "The host is under pressure (disk: 1.0 GiB free). Commit your work now "
        "and stop at a clean point; you'll be resumed."
    )
    assert mode == "queue"  # never an interrupt
    assert source == "core"


def test_red_below_yellow_validation():
    with pytest.raises(ValueError):
        HostPressureSettings(yellow_load_ratio=2.0, red_load_ratio=1.0)
    with pytest.raises(ValueError):
        HostPressureSettings(yellow_free_disk_gib=5, red_free_disk_gib=10)


def test_typecheck_permit_serializes(tmp_path, capsys):
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    web = tmp_path / "web"
    web.mkdir()
    order = []

    def hold(name, pause):
        with testsel.full_permit(web, "typecheck"):
            order.append(f"{name}-in")
            time.sleep(pause)
            order.append(f"{name}-out")

    a = threading.Thread(target=hold, args=("a", 0.4))
    a.start()
    time.sleep(0.15)
    b = threading.Thread(target=hold, args=("b", 0))
    b.start()
    a.join()
    b.join()
    assert order == ["a-in", "a-out", "b-in", "b-out"]
    assert "typecheck: waiting for the typecheck permit" in capsys.readouterr().out
    # a full permit is a different class: it does not wait on a typecheck
    with testsel.full_permit(web, "typecheck"), testsel.full_permit(web):
        pass
