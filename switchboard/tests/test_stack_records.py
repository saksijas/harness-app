"""M4b Task 9: stack review records and transitions.

Failure modes, listed before the code (AGENTS.md):

1. A `*_tx` writer called outside `core.tx()` writes anyway. Expected: an
   `AssertionError` and no row.
2. `insert_snapshot_tx` writes the snapshot row but a PR row fails (a
   duplicate PR number). Expected: the caller's transaction rolls back, so
   no snapshot row, no PR row and no event survive.
3. A PR body longer than `max_body` is stored whole. Expected: the excerpt
   is capped and ends "(truncated)".
4. Two starts of one draft both clear `draft_task_id` and both admit.
   Expected: `clear_draft_task_tx` is a CAS; the second returns False and
   writes nothing (no event). A clear naming another task is False too.
5. `set_draft_task_tx` overwrites an existing draft task. Expected:
   `Conflict`, nothing written.
6. `record_findings_tx` edits or duplicates findings when called twice for
   one output. Expected: 5 rows for 3 packets + 2 notes with stable refs
   (`<out>/p<id>`, `<out>/n<i>`), the PR head as `reviewed_sha` for `pr`
   scope and the top head for `stack`; a second call is an `IntegrityError`
   on `ref` and the first rows are unchanged.
7. A finding naming a PR outside the snapshot, or an output that belongs to
   another step, is stored. Expected: `ValueError`, nothing written.
8. A snapshot superseded twice, by itself or by another review's snapshot.
   Expected: the second is `Conflict`; the others `ValueError`.
9. A stale snapshot flips back to current (or unknown) because a slow check
   finished after the finish check. Expected: `set_freshness_tx` refuses
   (False, nothing written); an unknown status is `ValueError`.
10. A review with no PRs, PRs from another repository, or personas without
    `pr` / `stack` is created. Expected: `ValueError`, nothing written.
11. `load_stack_view` of a draft shows a snapshot. Expected: `snapshot None`,
    `prs ()`. Of two snapshots: the newest by default, the requested one
    with `snapshot_id`, `history` holding both (newest first); a snapshot of
    another review is `NotFound`.
12. Step states keyed by position rather than PR number, or a retry hiding
    behind an older step. Expected: `pr:<number>` and `stack`, the newest
    step per key winning.
13. `facts_for` disagrees with `SnapshotFacts.from_taken` of the same
    snapshot (Task 6; skipped until it lands).
14. Events carry PR bodies, titles or finding text. Expected: never.
15. Readers: `get_review` of an unknown id is `NotFound`; `reviews_page` is
    newest first; `review_for_task` finds a draft and a snapshot task;
    `ready_reviews` lists only a review's latest snapshot, only when its
    workflow is `completed`, only since `since`.
16. `step_verdicts` counts a rejected output. Expected: accepted only.
"""

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core import persona_store
from switchboard.core.personas import PersonaSpec
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.core.worktrees import FileChange
from switchboard.workflow import transitions as wtx
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack import transitions as stx
from switchboard.workflow.stack.types import (
    Commit,
    PrMeta,
    PrRef,
    SnapshotPr,
    TakenSnapshot,
)
from tests import workflow_fixtures
from tests.workflow_fixtures import make_task

core_db = workflow_fixtures.core_db

SLUG = "acme/app"
SECRET_BODY = "SECRET-BODY do not log me"
SECRET_TITLE = "SECRET-TITLE"
SECRET_FINDING = "SECRET-FINDING text"


def sha(c: str) -> str:
    return c * 40


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.t

    def tick(self, s: int = 1) -> None:
        self.t += timedelta(seconds=s)


@pytest.fixture
def core(core_db) -> Core:
    c, _ = core_db
    clock = Clock()
    c.clock = clock
    c.tick = clock.tick  # type: ignore[attr-defined]
    return c


def persona(core: Core, name: str, runtime: str = "claude") -> str:
    for p in persona_store.list_personas(core):
        if p.name == name:
            return p.id
    spec = PersonaSpec(
        name=name, role="review_stack", runtime=runtime, capability="read_only"
    )
    return persona_store.create_persona(core, spec).id


def refs(*numbers: int, slug: str = SLUG) -> list[PrRef]:
    owner, name = slug.split("/")
    return [
        PrRef(owner, name, n, f"https://github.com/{slug}/pull/{n}") for n in numbers
    ]


def taken(numbers=(11, 12, 13), *, body: str = SECRET_BODY, ss_id=None):
    prs = []
    heads = "abc"
    for i, n in enumerate(numbers):
        head = sha(heads[i % 3])
        meta = PrMeta(
            number=n,
            url=f"https://github.com/{SLUG}/pull/{n}",
            title=SECRET_TITLE,
            author="octo",
            state="OPEN",
            is_draft=False,
            is_cross_repo=False,
            base_ref="main" if i == 0 else f"b{numbers[i - 1]}",
            head_ref=f"b{n}",
            head_sha=head,
            body=body,
        )
        prs.append(
            SnapshotPr(
                position=i + 1,
                meta=meta,
                base_sha=sha("0") if i == 0 else sha(heads[(i - 1) % 3]),
                diff_base_sha=sha("0") if i == 0 else sha(heads[(i - 1) % 3]),
                commits=(Commit(head, f"subject {n}"),),
                commits_total=1,
                files=(FileChange(f"f{n}.py", 3, 1),),
                files_total=1,
                insertions=3,
                deletions=1,
                agent_config_paths=(".claude/settings.json",) if n == 13 else (),
            )
        )
    return TakenSnapshot(
        id=ss_id or new_id("ss"),
        repo_slug=SLUG,
        prs=tuple(prs),
        base_ref="main",
        base_sha=sha("0"),
        combined_base_sha=sha("0"),
        top_head_sha=prs[-1].head_sha,
        agent_config_paths=(".claude/settings.json",) if 13 in numbers else (),
        digest="sha256:" + "d" * 64,
    )


def personas(core: Core, *, same: bool = False) -> dict[str, str]:
    pr = persona(core, "PR Reviewer")
    return {"pr": pr, "stack": pr if same else persona(core, "Stack Lead", "codex")}


def new_review(core: Core, numbers=(11, 12, 13), ps=None) -> str:
    return stx.create_review(
        core,
        repo="app",
        slug=SLUG,
        refs=refs(*numbers),
        personas=ps or personas(core),
        by="op",
        via="web",
    )


def new_task_wf(core: Core, ps: dict[str, str]) -> tuple[str, str]:
    task_id = make_task(core, workflow="review_stack")
    wf_id = wtx.create_workflow(
        core,
        task_id=task_id,
        personas=ps,
        cycle_cap=0,
        branch="",
        base_ref="",
        repo_slug=SLUG,
        kind="review_stack",
    )
    return task_id, wf_id


def pr_input(ss: str, pos: int, n: int, count: int = 3) -> dict:
    return {"snapshot_id": ss, "position": pos, "count": count, "pr_number": n}


def snapshot(core: Core, review_id: str, seq: int = 1, numbers=(11, 12, 13)):
    """A snapshot admitted with review_pr 1 open: (ss_id, task, wf, step)."""
    ps = srec.get_review(core, review_id).personas
    task_id, wf_id = new_task_wf(core, ps)
    t = taken(numbers)
    with core.tx():
        ss = stx.insert_snapshot_tx(
            core,
            review_id=review_id,
            seq=seq,
            task_id=task_id,
            wf_id=wf_id,
            taken=t,
            max_body=8000,
        )
        step = wtx.admit_tx(
            core,
            wf_id,
            by="op",
            via="web",
            start_sha=t.combined_base_sha,
            message_id=None,
            first_step="review_pr",
            first_input=pr_input(ss, 1, numbers[0], len(numbers)),
        )
    return ss, task_id, wf_id, step


def output(core: Core, wf_id: str, step_id: str, body: dict, status="accepted"):
    return wtx.record_output(
        core,
        wf_id=wf_id,
        step_id=step_id,
        run_id=None,
        kind="stack_verdict",
        schema="switchboard.stack_verdict/1",
        author="agent",
        status=status,
        body=body,
        text=None,
        sha256="0" * 64,
        problems=[],
    )


def packet(pid: str, scope: str, pr: int | None, severity="Important", **kw):
    return {
        "id": pid,
        "scope": scope,
        "pr_number": pr,
        "prs": kw.pop("prs", [pr] if pr else [12, 13]),
        "commit": kw.pop("commit", None),
        "severity": severity,
        "file": kw.pop("file", "f12.py"),
        "line_start": kw.pop("line_start", 1),
        "line_end": kw.pop("line_end", 2),
        "evidence": "e",
        "acceptance_criterion": "a",
        "required_correction": "c",
        "required_tests": ["t"],
        "summary_plain": SECRET_FINDING,
    }


def verdict(scope="pr", pr=11, packets=(), notes=(), v="corrections_required"):
    return {
        "schema": "switchboard.stack_verdict/1",
        "scope": scope,
        "pr_number": pr,
        "verdict": v,
        "summary_plain": "summary " + SECRET_FINDING,
        "packets": list(packets),
        "notes": list(notes),
    }


def facts_of(core: Core, ss: str):
    """Duck-typed SnapshotFacts (Task 6): the fields record_findings_tx
    reads, `top_head_sha` and `prs[number].head_sha`."""
    prs = srec.snapshot_prs(core, ss)

    class F:
        top_head_sha = srec.get_snapshot(core, ss).top_head_sha

    F.prs = {p.number: p for p in prs}  # type: ignore[attr-defined]
    return F()  # type: ignore[return-value]


def count(core: Core, table: str) -> int:
    return core.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def all_events(core: Core) -> str:
    return "\n".join(r[0] for r in core.conn.execute("SELECT data_json FROM events"))


# --- (1) writers need a transaction ---------------------------------------


def test_every_tx_writer_outside_a_transaction_is_an_assertion(core):
    rv = new_review(core)
    ss, task_id, _, step = snapshot(core, rv)
    rows = {t: count(core, t) for t in ("stack_reviews", "stack_snapshots")}
    calls = [
        lambda: stx.create_review_tx(
            core,
            repo="app",
            slug=SLUG,
            refs=refs(1),
            personas={"pr": "p", "stack": "p"},
            by="op",
            via="web",
        ),
        lambda: stx.set_draft_task_tx(core, rv, task_id),
        lambda: stx.clear_draft_task_tx(core, rv, task_id),
        lambda: stx.insert_snapshot_tx(
            core,
            review_id=rv,
            seq=9,
            task_id=task_id,
            wf_id="wf_x",
            taken=taken(),
            max_body=10,
        ),
        lambda: stx.record_findings_tx(
            core,
            snapshot_id=ss,
            step_id=step,
            output_id="so_x",
            body=verdict(),
            facts=facts_of(core, ss),
        ),
        lambda: stx.set_freshness_tx(
            core, ss, status="stale", changes=[], checked_at=core.now()
        ),
        lambda: stx.supersede_snapshot_tx(core, ss, "ss_y"),
    ]
    for call in calls:
        with pytest.raises(AssertionError):
            call()
    assert rows == {t: count(core, t) for t in rows}


def test_wrappers_open_their_own_transaction(core):
    for name in (
        "create_review",
        "set_draft_task",
        "clear_draft_task",
        "insert_snapshot",
        "record_findings",
        "set_freshness",
        "supersede_snapshot",
    ):
        fn = getattr(stx, name)
        assert fn.__name__ == name
        assert fn.__doc__ == getattr(stx, name + "_tx").__doc__


# --- (2) (3) the snapshot and its PR rows ----------------------------------


def test_insert_snapshot_writes_rows_and_caps_the_body(core):
    rv = new_review(core)
    task_id, wf_id = new_task_wf(core, srec.get_review(core, rv).personas)
    t = taken(body="x" * 50)
    ss = stx.insert_snapshot(
        core,
        review_id=rv,
        seq=1,
        task_id=task_id,
        wf_id=wf_id,
        taken=t,
        max_body=20,
    )
    assert ss == t.id
    row = srec.get_snapshot(core, ss)
    assert (row.freshness, row.changes, row.seq) == ("current", (), 1)
    assert row.checked_at == row.taken_at == core.now()
    assert row.superseded_by is None and row.notified_at is None
    assert row.agent_config_paths == (".claude/settings.json",)
    assert (row.workflow_id, row.task_id, row.review_id) == (wf_id, task_id, rv)
    prs = srec.snapshot_prs(core, ss)
    assert [p.number for p in prs] == [11, 12, 13]
    assert [p.position for p in prs] == [1, 2, 3]
    p13 = srec.snapshot_pr(core, ss, 3)
    assert p13.number == 13 and p13.head_sha == sha("c")
    assert p13.agent_config_paths == (".claude/settings.json",)
    assert p13.commits == (Commit(sha("c"), "subject 13"),)
    assert p13.files == ({"path": "f13.py", "added": 3, "deleted": 1},)
    assert p13.is_draft is False and p13.is_cross_repo is False
    assert p13.body_excerpt.endswith("(truncated)")
    assert p13.body_excerpt.startswith("x" * 20)
    assert len(p13.body_excerpt) < 50
    with pytest.raises(NotFound):
        srec.snapshot_pr(core, ss, 4)
    ev = core.events_for("workflow", wf_id)[-1]
    assert ev["kind"] == "stack.snapshot"
    assert ev["digest"] == t.digest
    assert ev["prs"] == [{"number": p.number, "head_sha": p.head_sha} for p in t.prs]


def test_snapshot_ids_are_new_id_ss_and_others_are_refused(core):
    """Task 6's verdict schema binds `^ss_[0-9a-f]{12}$`: a snapshot id of
    any other shape would make every verdict unacceptable, so it is refused
    before anything is written."""
    rv = new_review(core)
    task_id, wf_id = new_task_wf(core, srec.get_review(core, rv).personas)
    n = count(core, "events")
    for bad in ("ss_ABCDEF012345", "ss_123", "sr_0123456789ab", "ss_0123456789abc"):
        with pytest.raises(ValueError, match="snapshot id"):
            stx.insert_snapshot(
                core,
                review_id=rv,
                seq=1,
                task_id=task_id,
                wf_id=wf_id,
                taken=taken(ss_id=bad),
                max_body=10,
            )
    assert (count(core, "stack_snapshots"), count(core, "events")) == (0, n)
    ss = stx.insert_snapshot(
        core,
        review_id=rv,
        seq=1,
        task_id=task_id,
        wf_id=wf_id,
        taken=taken(),  # new_id("ss")
        max_body=10,
    )
    assert stx.SNAPSHOT_ID_RE.fullmatch(ss)
    assert re.fullmatch(r"sr_[0-9a-f]{12}", rv)


def test_short_body_is_kept_whole(core):
    rv = new_review(core)
    task_id, wf_id = new_task_wf(core, srec.get_review(core, rv).personas)
    ss = stx.insert_snapshot(
        core,
        review_id=rv,
        seq=1,
        task_id=task_id,
        wf_id=wf_id,
        taken=taken(body="short"),
        max_body=20,
    )
    assert srec.snapshot_pr(core, ss, 1).body_excerpt == "short"


def test_a_failing_pr_insert_leaves_no_snapshot(core):
    rv = new_review(core)
    task_id, wf_id = new_task_wf(core, srec.get_review(core, rv).personas)
    before = (count(core, "events"), count(core, "stack_snapshot_prs"))
    with pytest.raises(sqlite3.IntegrityError):
        stx.insert_snapshot(
            core,
            review_id=rv,
            seq=1,
            task_id=task_id,
            wf_id=wf_id,
            taken=taken((11, 12, 11)),
            max_body=100,
        )
    assert count(core, "stack_snapshots") == 0
    assert before == (count(core, "events"), count(core, "stack_snapshot_prs"))


# --- (4) (5) the draft task --------------------------------------------------


def test_clear_draft_task_is_a_compare_and_set(core):
    rv = new_review(core)
    task_id = make_task(core, workflow="review_stack")
    other = make_task(core, workflow="review_stack")
    stx.set_draft_task(core, rv, task_id)
    assert srec.get_review(core, rv).draft_task_id == task_id
    assert srec.review_for_task(core, task_id).id == rv
    with pytest.raises(wtx.Conflict):
        stx.set_draft_task(core, rv, other)
    assert srec.get_review(core, rv).draft_task_id == task_id
    assert stx.clear_draft_task(core, rv, other) is False
    n = count(core, "events")
    assert stx.clear_draft_task(core, rv, task_id) is True
    assert count(core, "events") == n + 1
    assert srec.get_review(core, rv).draft_task_id is None
    assert stx.clear_draft_task(core, rv, task_id) is False
    assert count(core, "events") == n + 1
    kinds = [e["kind"] for e in core.events_for("stack_review", rv)]
    assert kinds == ["stack.created", "stack.draft_task", "stack.draft_cleared"]


def test_set_draft_task_of_unknown_review_is_not_found(core):
    task_id = make_task(core, workflow="review_stack")
    with pytest.raises(NotFound):
        stx.set_draft_task(core, "sr_missing", task_id)


# --- (6) (7) findings --------------------------------------------------------


def test_record_findings_writes_one_row_per_packet_and_note(core):
    rv = new_review(core)
    ss, _, wf_id, step = snapshot(core, rv)
    body = verdict(
        scope="stack",
        pr=None,
        packets=[
            packet("p1", "pr", 12, severity="Critical", commit=sha("b")),
            packet("p2", "stack", None, prs=[12, 13]),
            packet("p3", "pr", 11),
        ],
        notes=[
            {"pr_number": 13, "file": "f13.py", "line": 4, "text": "note " + "N"},
            {"pr_number": None, "file": None, "line": None, "text": "stack note"},
        ],
    )
    out = output(core, wf_id, step, body)
    ids = stx.record_findings(
        core,
        snapshot_id=ss,
        step_id=step,
        output_id=out,
        body=body,
        facts=facts_of(core, ss),
    )
    assert len(ids) == 5
    found = srec.findings_of(core, ss)
    assert [f.ref for f in found] == [
        f"{out}/p1",
        f"{out}/p2",
        f"{out}/p3",
        f"{out}/n1",
        f"{out}/n2",
    ]
    assert [f.id for f in found] == ids
    p1, p2, p3, n1, n2 = found
    assert (p1.kind, p1.scope, p1.pr_number, p1.reviewed_sha) == (
        "packet",
        "pr",
        12,
        sha("b"),
    )
    assert (p1.severity, p1.commit_sha, p1.file) == ("Critical", sha("b"), "f12.py")
    assert (p1.line_start, p1.line_end) == (1, 2)
    assert p1.summary_plain == SECRET_FINDING
    assert p1.body["evidence"] == "e"
    assert (p2.scope, p2.pr_number, p2.prs, p2.reviewed_sha) == (
        "stack",
        None,
        (12, 13),
        sha("c"),
    )
    assert p3.reviewed_sha == sha("a")
    assert (n1.kind, n1.scope, n1.pr_number, n1.severity) == ("note", "pr", 13, None)
    assert (n1.file, n1.line_start, n1.line_end) == ("f13.py", 4, 4)
    assert n1.summary_plain == "note N" and n1.reviewed_sha == sha("c")
    assert (n2.scope, n2.pr_number, n2.reviewed_sha) == ("stack", None, sha("c"))
    assert all(f.step_id == step and f.output_id == out for f in found)
    ev = core.events_for("stack_review", rv)[-1]
    assert ev["kind"] == "stack.findings"
    assert (ev["packets"], ev["notes"], ev["critical"]) == (3, 2, 1)

    # A second call for the same output never edits or adds a row.
    with pytest.raises(sqlite3.IntegrityError):
        stx.record_findings(
            core,
            snapshot_id=ss,
            step_id=step,
            output_id=out,
            body=body,
            facts=facts_of(core, ss),
        )
    assert srec.findings_of(core, ss) == found


def test_findings_naming_another_pr_or_output_write_nothing(core):
    rv = new_review(core)
    ss, _, wf_id, step = snapshot(core, rv)
    good = verdict(packets=[packet("p1", "pr", 11)])
    out = output(core, wf_id, step, good)
    n = count(core, "events")
    with pytest.raises(ValueError, match="#99"):
        stx.record_findings(
            core,
            snapshot_id=ss,
            step_id=step,
            output_id=out,
            body=verdict(packets=[packet("p1", "pr", 11), packet("p2", "pr", 99)]),
            facts=facts_of(core, ss),
        )
    with pytest.raises(ValueError, match="#99"):
        stx.record_findings(
            core,
            snapshot_id=ss,
            step_id=step,
            output_id=out,
            body=verdict(notes=[{"pr_number": 99, "text": "x"}]),
            facts=facts_of(core, ss),
        )
    # An output of another step.
    with core.tx():
        step2 = wtx.close_and_next_tx(
            core, step, "succeeded", "review_pr", input=pr_input(ss, 2, 12)
        )
    with pytest.raises(ValueError, match="not an output of step"):
        stx.record_findings(
            core,
            snapshot_id=ss,
            step_id=step2,
            output_id=out,
            body=good,
            facts=facts_of(core, ss),
        )
    with pytest.raises(NotFound):
        stx.record_findings(
            core,
            snapshot_id="ss_missing",
            step_id=step,
            output_id=out,
            body=good,
            facts=facts_of(core, ss),
        )
    assert count(core, "stack_findings") == 0
    assert count(core, "events") == n + 2  # only the step close and insert


def test_findings_order_is_step_then_verdict_order(core):
    rv = new_review(core)
    ss, _, wf_id, step = snapshot(core, rv)
    many = [packet(f"p{i}", "pr", 11) for i in range(1, 12)]  # p10 after p9
    out = output(core, wf_id, step, verdict(packets=many))
    with core.tx():
        stx.record_findings_tx(
            core,
            snapshot_id=ss,
            step_id=step,
            output_id=out,
            body=verdict(packets=many),
            facts=facts_of(core, ss),
        )
        step2 = wtx.close_and_next_tx(
            core, step, "succeeded", "review_pr", input=pr_input(ss, 2, 12)
        )
    out2 = output(core, wf_id, step2, verdict(pr=12, packets=[packet("p1", "pr", 12)]))
    stx.record_findings(
        core,
        snapshot_id=ss,
        step_id=step2,
        output_id=out2,
        body=verdict(pr=12, packets=[packet("p1", "pr", 12)]),
        facts=facts_of(core, ss),
    )
    refs_ = [f.ref for f in srec.findings_of(core, ss)]
    assert refs_ == [f"{out}/p{i}" for i in range(1, 12)] + [f"{out2}/p1"]


# --- (8) supersede -----------------------------------------------------------


def test_supersede_is_a_compare_and_set(core):
    rv = new_review(core)
    ss1, *_ = snapshot(core, rv, seq=1)
    ss2, *_ = snapshot(core, rv, seq=2)
    other = new_review(core)
    ss_other, *_ = snapshot(core, other, seq=1)
    with pytest.raises(ValueError):
        stx.supersede_snapshot(core, ss1, ss1)
    with pytest.raises(ValueError):
        stx.supersede_snapshot(core, ss1, ss_other)
    with pytest.raises(NotFound):
        stx.supersede_snapshot(core, "ss_missing", ss2)
    stx.supersede_snapshot(core, ss1, ss2)
    assert srec.get_snapshot(core, ss1).superseded_by == ss2
    n = count(core, "events")
    with pytest.raises(wtx.Conflict):
        stx.supersede_snapshot(core, ss1, ss2)
    assert count(core, "events") == n
    ev = core.events_for("stack_review", rv)[-1]
    assert (ev["kind"], ev["snapshot_id"], ev["by"]) == ("stack.superseded", ss1, ss2)


# --- (9) freshness -----------------------------------------------------------


def test_freshness_is_written_and_stale_is_sticky(core):
    rv = new_review(core)
    ss, *_ = snapshot(core, rv)
    with pytest.raises(ValueError):
        stx.set_freshness(core, ss, status="fresh", changes=[], checked_at=core.now())
    core.tick(5)
    assert stx.set_freshness(
        core, ss, status="unknown", changes=[{"field": "error"}], checked_at=core.now()
    )
    row = srec.get_snapshot(core, ss)
    assert (row.freshness, row.changes, row.checked_at) == (
        "unknown",
        ({"field": "error"},),
        core.now(),
    )
    change = {"pr": 12, "field": "head", "was": sha("b"), "now": sha("e")}
    assert stx.set_freshness(
        core, ss, status="stale", changes=[change], checked_at=core.now()
    )
    ev = core.events_for("stack_review", rv)[-1]
    assert (ev["kind"], ev["status"], ev["changes"]) == (
        "stack.freshness",
        "stale",
        [change],
    )
    n = count(core, "events")
    core.tick(5)
    for status in ("current", "unknown"):
        assert not stx.set_freshness(
            core, ss, status=status, changes=[], checked_at=core.now()
        )
    assert count(core, "events") == n
    row = srec.get_snapshot(core, ss)
    assert (row.freshness, row.changes) == ("stale", (change,))
    # A newer stale (more changes) still writes.
    assert stx.set_freshness(
        core, ss, status="stale", changes=[change, change], checked_at=core.now()
    )


# --- (10) create -------------------------------------------------------------


def test_create_review_writes_the_row_and_refuses_bad_input(core):
    ps = personas(core)
    rv = stx.create_review(
        core,
        repo="app",
        slug=SLUG,
        refs=refs(13, 11, 12),
        personas=ps,
        by="op",
        via="telegram",
        message_id="m_1",
    )
    assert rv.startswith("sr_")
    row = srec.get_review(core, rv)
    assert row.prs == tuple(
        {"number": n, "url": f"https://github.com/{SLUG}/pull/{n}"}
        for n in (13, 11, 12)
    )
    assert (row.repo, row.repo_slug, row.personas) == ("app", SLUG, ps)
    assert (row.created_by, row.created_via, row.draft_task_id) == (
        "op",
        "telegram",
        None,
    )
    ev = core.events_for("stack_review", rv)
    assert [e["kind"] for e in ev] == ["stack.created"]
    assert ev[0]["prs"] == [13, 11, 12] and ev[0]["message_id"] == "m_1"
    n = count(core, "stack_reviews")
    bad = [
        {"refs": []},
        {"refs": refs(1, slug="other/app")},
        {"refs": refs(1, 1)},
        {"personas": {"pr": ps["pr"]}},
        {"personas": {"pr": ps["pr"], "stack": 3}},
    ]
    for over in bad:
        kw = {
            "repo": "app",
            "slug": SLUG,
            "refs": refs(1),
            "personas": ps,
            "by": "op",
            "via": "web",
        } | over
        with pytest.raises(ValueError):
            stx.create_review(core, **kw)
    assert count(core, "stack_reviews") == n


# --- (11) (12) the view ------------------------------------------------------


def test_view_of_a_draft(core):
    rv = new_review(core)
    task_id, _wf_id = new_task_wf(core, srec.get_review(core, rv).personas)
    stx.set_draft_task(core, rv, task_id)
    v = srec.load_stack_view(core, rv)
    assert v.snapshot is None and v.prs == () and v.findings == ()
    assert v.history == () and v.verdicts == () and v.step_states == {}
    assert v.workflow_status == "draft"
    assert v.persona_label == "PR Reviewer (claude) / Stack Lead (codex)"


def test_view_shows_newest_or_requested_snapshot(core):
    rv = new_review(core, ps=personas(core, same=True))
    ss1, _, wf1, _step1 = snapshot(core, rv, seq=1)
    core.tick()
    ss2, _, _wf2, _step2 = snapshot(core, rv, seq=2, numbers=(11, 12))
    v = srec.load_stack_view(core, rv)
    assert v.persona_label == "PR Reviewer (claude)"
    assert v.snapshot.id == ss2
    assert [p.number for p in v.prs] == [11, 12]
    assert [h.id for h in v.history] == [ss2, ss1]
    assert v.workflow_status == "active"
    assert v.step_states == {"pr:11": "pending"}
    old = srec.load_stack_view(core, rv, ss1)
    assert old.snapshot.id == ss1 and [p.number for p in old.prs] == [11, 12, 13]
    assert [h.id for h in old.history] == [ss2, ss1]
    other = new_review(core)
    ss_other, *_ = snapshot(core, other)
    with pytest.raises(NotFound):
        srec.load_stack_view(core, rv, ss_other)
    with pytest.raises(NotFound):
        srec.load_stack_view(core, "sr_missing")
    assert [s.id for s in srec.snapshots_of(core, rv)] == [ss2, ss1]
    assert srec.latest_snapshot(core, rv).id == ss2
    assert srec.latest_snapshot(core, new_review(core)) is None
    assert srec.snapshot_for_workflow(core, wf1).id == ss1
    assert srec.snapshot_for_workflow(core, "wf_none") is None


def test_view_step_states_and_verdicts(core):
    rv = new_review(core)
    ss, _, wf_id, s1 = snapshot(core, rv)
    approved = verdict(pr=11, v="approved")
    out1 = output(core, wf_id, s1, approved)
    with core.tx():
        s2 = wtx.close_and_next_tx(
            core,
            s1,
            "succeeded",
            "review_pr",
            input=pr_input(ss, 2, 12),
            output_id=out1,
        )
    output(core, wf_id, s2, verdict(pr=12), status="rejected")
    with core.tx():
        s2b = wtx.close_and_next_tx(
            core, s2, "failed", "review_pr", purpose="retry", input=pr_input(ss, 2, 12)
        )
        wtx.cas_step_tx(core, s2b, ("pending",), "running")
    v = srec.load_stack_view(core, rv)
    assert v.step_states == {"pr:11": "succeeded", "pr:12": "running"}
    assert [(x.step_id, x.scope, x.pr_number, x.verdict) for x in v.verdicts] == [
        (s1, "pr", 11, "approved")
    ]
    assert srec.step_verdicts(core, wf_id) == list(v.verdicts)
    with core.tx():
        s3 = wtx.close_and_next_tx(
            core, s2b, "succeeded", "review_combined", input={"snapshot_id": ss}
        )
    assert srec.load_stack_view(core, rv).step_states["stack"] == "pending"
    assert s3


# --- (13) facts ----------------------------------------------------------------


def test_facts_for_round_trips_with_from_taken(core):
    verdicts = pytest.importorskip("switchboard.workflow.stack.verdicts")
    rv = new_review(core)
    task_id, wf_id = new_task_wf(core, srec.get_review(core, rv).personas)
    t = taken()
    stx.insert_snapshot(
        core,
        review_id=rv,
        seq=1,
        task_id=task_id,
        wf_id=wf_id,
        taken=t,
        max_body=100,
    )
    got = srec.facts_for(core, srec.get_snapshot(core, t.id))
    assert got == verdicts.SnapshotFacts.from_taken(t)


# --- (14) events -------------------------------------------------------------


def test_events_never_carry_bodies_titles_or_finding_text(core):
    rv = new_review(core)
    ss, _, wf_id, step = snapshot(core, rv)
    body = verdict(packets=[packet("p1", "pr", 11)], notes=[{"text": SECRET_FINDING}])
    out = output(core, wf_id, step, body)
    stx.record_findings(
        core,
        snapshot_id=ss,
        step_id=step,
        output_id=out,
        body=body,
        facts=facts_of(core, ss),
    )
    text = all_events(core)
    for secret in (SECRET_BODY, SECRET_TITLE, SECRET_FINDING, "subject 11"):
        assert secret not in text


# --- (15) readers ---------------------------------------------------------------


def test_readers(core):
    with pytest.raises(NotFound):
        srec.get_review(core, "sr_missing")
    with pytest.raises(NotFound):
        srec.get_snapshot(core, "ss_missing")
    a = new_review(core)
    core.tick()
    b = new_review(core)
    assert [r.id for r in srec.reviews_page(core)] == [b, a]
    assert [r.id for r in srec.reviews_page(core, limit=1)] == [b]
    _ss, task_id, _wf_id, _ = snapshot(core, a)
    assert srec.review_for_task(core, task_id).id == a
    assert srec.review_for_task(core, make_task(core)) is None
    assert srec.review_for_task(core, "t_missing") is None


def test_ready_reviews_lists_latest_completed_since(core):
    since = core.now()
    a = new_review(core)
    ss1, _, wf1, _ = snapshot(core, a, seq=1)
    wtx.set_status(core, wf1, "completed", expect=("active",))
    core.tick()
    assert [(r.id, s.id) for r, s in srec.ready_reviews(core, since=since)] == [
        (a, ss1)
    ]
    ss2, _, wf2, _ = snapshot(core, a, seq=2)  # a rerun, still running
    assert srec.ready_reviews(core, since=since) == []
    wtx.set_status(core, wf2, "completed", expect=("active",))
    b = new_review(core)
    core.tick()
    _ssb, _, wfb, _ = snapshot(core, b)
    wtx.set_status(core, wfb, "cancelled", expect=("active",))
    got = srec.ready_reviews(core, since=since)
    assert [(r.id, s.id) for r, s in got] == [(a, ss2)]
    later = core.now()
    core.tick()
    c = new_review(core)
    ssc, _, wfc, _ = snapshot(core, c)
    wtx.set_status(core, wfc, "completed", expect=("active",))
    got = srec.ready_reviews(core, since=later)
    assert [(r.id, s.id) for r, s in got] == [(c, ssc)]
    got = srec.ready_reviews(core, since=since)
    assert [r.id for r, _ in got] == [c, a]
    assert len(srec.ready_reviews(core, since=since, limit=1)) == 1


def test_rows_round_trip_json(core):
    rv = new_review(core)
    _ss, *_ = snapshot(core, rv)
    raw = core.conn.execute(
        "SELECT prs_json FROM stack_reviews WHERE id = ?", (rv,)
    ).fetchone()[0]
    assert [p["number"] for p in json.loads(raw)] == [11, 12, 13]
