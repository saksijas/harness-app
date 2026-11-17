from switchboard.core import crew_platform_store as store
from switchboard.core.crew_platform import NeedsDoc
from switchboard.core.service import Core


def _doc(n: int = 1) -> NeedsDoc:
    return NeedsDoc.model_validate(
        {
            "asOf": f"2026-11-17T0{n}:00:00Z",
            "since": "x",
            "nextSitting": "y",
            "items": [
                {"person": "a", "kind": "ask", "question": "q", "askId": f"ask{n}"}
            ],
        }
    )


def test_keeps_last_50(core: Core) -> None:
    for n in range(60):
        store.save_snapshot(core, f"2026-11-17T10:{n:02d}:00", _doc(), None)
    row = core.conn.execute("SELECT COUNT(*) AS n FROM crew_needs_snapshots")
    assert row.fetchone()["n"] == 50
    doc, as_of, stale = store.latest(core)
    assert doc == _doc()
    assert doc is not None and doc.items[0].ask_id == "ask1"
    assert as_of == "2026-11-17T10:59:00" and stale is None


def test_failed_after_ok_sets_stale_since(core: Core) -> None:
    assert store.latest(core) == (None, None, None)
    store.save_snapshot(core, "t1", _doc(2), None)
    store.save_snapshot(core, "t2", None, "crew.py exited 2")
    store.save_snapshot(core, "t3", None, "again")
    doc, as_of, stale = store.latest(core)
    assert doc == _doc(2) and as_of == "t1" and stale == "t2"
    store.save_snapshot(core, "t4", _doc(3), None)
    doc, as_of, stale = store.latest(core)
    assert doc == _doc(3) and as_of == "t4" and stale is None


def test_mark_sent_once(core: Core) -> None:
    assert store.mark_sent(core, "ask1", "question") is True
    assert store.mark_sent(core, "ask1", "question") is False
    assert store.mark_sent(core, "ask1", "approval") is True
    assert store.mark_sent(core, "ask2", "question") is True


def test_skip_until_marker_changes(core: Core) -> None:
    store.skip(core, "ask1", "3")
    store.skip(core, "ask1", "3")
    assert store.skipped(core) == {("ask1", "3")}
    # A new comment changes the marker: the old skip no longer matches it.
    assert ("ask1", "4") not in store.skipped(core)
    store.mark_sent(core, "ask1", "question")
    assert store.skipped(core) == {("ask1", "3")}


def test_prunes_failures_when_no_ok_row(core: Core) -> None:
    for n in range(60):
        store.save_snapshot(core, f"2026-11-17T10:{n:02d}:00", None, "down")
    row = core.conn.execute("SELECT COUNT(*) AS n FROM crew_needs_snapshots")
    assert row.fetchone()["n"] == 50
    assert store.latest(core) == (None, None, "2026-11-17T10:10:00")


def test_ok_row_survives_a_long_run_of_failures(core: Core) -> None:
    store.save_snapshot(core, "t0", _doc(2), None)
    for n in range(60):
        store.save_snapshot(core, f"f{n:02d}", None, "down")
    row = core.conn.execute("SELECT COUNT(*) AS n FROM crew_needs_snapshots")
    assert row.fetchone()["n"] == 51
    doc, as_of, stale = store.latest(core)
    assert doc == _doc(2) and as_of == "t0" and stale == "f10"
