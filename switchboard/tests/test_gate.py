"""034 Task 1: the gate checklist (core/gate.py; spec 2026-11-03-034).

Failure modes, written before the code (AGENTS.md):
1. the gate passes while one check has no result, or whose newest result is
   a fail after an earlier pass;
2. a pass without an evidence link, a non-http(s) link, an over-long note,
   an unknown check or result is recorded;
3. who recorded it (`by`, `via`, the message id) or when is lost;
4. a record writes no `gate.recorded` event, or makes an attention item
   (recording must never count as an interrupt).
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core import gate

PR = "https://github.com/octo/app/pull/7"


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

    def __call__(self):
        return self.t


@pytest.fixture
def g(core):
    core.clock = Clock()
    return core


def test_eight_checks_in_order(g):
    ids = [c.id for c in gate.checks(g)]
    assert ids == ["G1", "G2", "G3", "G4", "G5", "G6", "L1-030", "L3-030"]
    v = gate.view(g)
    assert (v.passed, v.total, v.passes) == (0, 8, False)
    assert all(c.latest is None and c.history == [] for c in v.checks)


def test_every_newest_pass_passes_the_gate(g):
    for c in gate.checks(g):
        gate.record(g, c.id, "pass", evidence_url=PR, by="operator", via="web")
    assert gate.view(g).passes is True
    g.clock.t += timedelta(minutes=5)
    gate.record(g, "G3", "fail", note="Ask touched the transcript",
                by="operator", via="telegram")  # fmt: skip
    v = gate.view(g)
    assert (v.passed, v.total, v.passes) == (7, 8, False)
    g3 = next(c for c in v.checks if c.id == "G3")
    assert g3.latest.result == "fail" and len(g3.history) == 2
    assert g3.history[0].result == "fail"  # newest first


def test_who_and_when_are_kept(g):
    r = gate.record(g, "l1-030", "pass", note=" seen live ", evidence_url=PR,
                    by="orchestrator", via="chat", message_id="m_1")  # fmt: skip
    assert r.check_id == "L1-030"  # ids are matched case-insensitively
    assert (r.by, r.via, r.message_id, r.note) == (
        "orchestrator",
        "chat",
        "m_1",
        "seen live",
    )
    assert r.recorded_at == "2026-11-03T09:00:00+00:00"
    ev = g.events_for("gate", "L1-030")
    assert [e["kind"] for e in ev] == ["gate.recorded"]
    assert g.conn.execute("SELECT COUNT(*) FROM attention_items").fetchone()[0] == 0


@pytest.mark.parametrize(
    "kw, why",
    [
        (dict(check_id="G9"), "unknown check"),
        (dict(result="maybe"), "pass or fail"),
        (dict(evidence_url=None), "evidence link"),
        (dict(evidence_url="javascript:alert(1)"), "http"),
        (dict(evidence_url="https://x/" + "a" * 500), "500"),
        (dict(note="n" * 1001), "1000"),
        (dict(by="agent"), "by"),
        (dict(via="email"), "via"),
    ],
)
def test_bad_records_are_refused(g, kw, why):
    args = dict(check_id="G1", result="pass", evidence_url=PR, by="operator",
                via="web") | kw  # fmt: skip
    check_id = args.pop("check_id")
    res = args.pop("result")
    with pytest.raises(gate.GateError, match=why):
        gate.record(g, check_id, res, **args)
    assert g.conn.execute("SELECT COUNT(*) FROM gate_results").fetchone()[0] == 0


def test_a_fail_needs_no_link(g):
    r = gate.record(g, "G5", "fail", by="operator", via="web")
    assert r.evidence_url is None
