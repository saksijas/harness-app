"""047 Task 1: the jam store (switchboard/jams/store.py).

Failure modes, written before the code (AGENTS.md):
1. a revision overwrites its draft instead of adding the next version, or
   `outputs()` returns old versions next to the latest;
2. `undelivered` returns a message a run already got (it would be sent
   twice), or misses one that waited for a run;
3. a writer runs outside `core.tx()` (half-written rows on a crash);
4. an unknown jam reads as an empty jam instead of NotFound;
5. `list_jams` shows archived jams by default, or another repo's.
"""

import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect
from switchboard.jams import store

SHA = "a" * 40


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def new_jam(core: Core, repo: str = "app", title: str = "Idea") -> store.Jam:
    task = core.create_task(title, repo, mode="plan")
    with core.tx():
        return store.insert_jam_tx(
            core, jam_id=None, task_id=task.id, repo=repo, title=title, base_sha=SHA
        )


def test_a_jam_is_read_back_and_found_by_its_task(core):
    j = new_jam(core)
    assert j.jam_id.startswith("j_")
    assert store.get(core, j.jam_id) == j
    assert store.for_task(core, j.task_id) == j
    assert store.for_task(core, "t_none") is None
    with pytest.raises(NotFound):
        store.get(core, "j_missing")


def test_writers_need_a_transaction(core):
    j = new_jam(core)
    with pytest.raises(AssertionError):
        store.add_message_tx(core, j.jam_id, "operator", "hi")
    with pytest.raises(AssertionError):
        store.archive_tx(core, j.jam_id)


def test_versions_count_up_and_outputs_are_the_latest(core):
    j = new_jam(core)
    with core.tx():
        first = store.add_output_tx(
            core, jam_id=j.jam_id, kind="spec", title="A", slug="a-spec", markdown="v1"
        )
        other = store.add_output_tx(
            core, jam_id=j.jam_id, kind="note", title="N", slug="n-note", markdown="n1"
        )
    with core.tx():
        second = store.add_output_tx(
            core, jam_id=j.jam_id, kind="spec", title="A2", slug="a-spec",
            markdown="v2", output_id=first.output_id,
        )  # fmt: skip
    assert (first.version, second.version, other.version) == (1, 2, 1)
    assert second.output_id == first.output_id
    latest = {o.output_id: o.version for o in store.outputs(core, j.jam_id)}
    assert latest == {first.output_id: 2, other.output_id: 1}
    assert [o.markdown for o in store.versions(core, first.output_id)] == ["v1", "v2"]
    assert store.version(core, first.output_id, 1).markdown == "v1"
    with pytest.raises(NotFound):
        store.version(core, first.output_id, 3)


def test_undelivered_messages_wait_for_a_run(core):
    j = new_jam(core)
    with core.tx():
        a = store.add_message_tx(core, j.jam_id, "operator", "one")
        b = store.add_message_tx(core, j.jam_id, "distil", "two")
    assert [m.text for m in store.undelivered(core, j.jam_id)] == ["one", "two"]
    with core.tx():
        store.deliver_tx(core, [a.id], "r_1")
    assert [m.id for m in store.undelivered(core, j.jam_id)] == [b.id]


def test_list_hides_archived_and_filters_by_repo(core):
    a = new_jam(core, "app", "A")
    b = new_jam(core, "web", "B")
    c = new_jam(core, "app", "C")
    with core.tx():
        store.archive_tx(core, c.jam_id)
    assert {x.jam_id for x in store.list_jams(core)} == {a.jam_id, b.jam_id}
    assert [x.jam_id for x in store.list_jams(core, repo="app")] == [a.jam_id]
    assert [x.jam_id for x in store.list_jams(core, archived=True)] == [c.jam_id]


def test_one_open_distil(core):
    j = new_jam(core)
    assert store.open_distil(core, j.jam_id) is None
    with core.tx():
        d = store.add_distil_tx(core, jam_id=j.jam_id, kind="spec", output_id=None)
    assert store.open_distil(core, j.jam_id) == d
    with core.tx():
        store.set_distil_tx(core, d.id, "done", attempts=1)
    assert store.open_distil(core, j.jam_id) is None
