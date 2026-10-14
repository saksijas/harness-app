"""P3 Task 6: `eval report`, `eval list`, `eval cite` and the comparison label
(draft §3.6, §3.8; rulings R14, R20).

The runs here are written straight to the eval dir in the real file format
(`ledger.jsonl`, `run.json`, `results.jsonl`): Task 5's tests pin how a run
makes them, these pin how two of them are read. The CLI is driven in-process.

Ways a comparison could lie, written down before the code:
1. an A/A pair (nothing changed) labelled better or worse;
2. a 3-task pair labelled anything but "insufficient evidence";
3. a cost drop read as better while the pass rate fell;
4. infra, contaminated or not-run attempts counted as failures (R14) instead
   of dropping the task out of the pairs, or a task whose digest changed paired
   anyway;
5. more than 20% infra labelled with a verdict;
6. a changed budget, a candidate that changed pytest config, or a noise floor
   not shown;
7. `--against` naming a run that does not exist traceback-ing, or `last`
   picking the run itself;
8. a dirty checkout cited as if it were a commit.
"""

import copy
from pathlib import Path

from switchboard.evals import compare, ledger, report
from switchboard.evals.compare import BETTER, INSUFFICIENT, NO_CHANGE, WORSE
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p3_harness import P3World

SHA_A = "a" * 40
BASE_FP = {
    "created_at": "2026-10-14T10:00:00Z",
    "finished_at": None,
    "switchboard_version": "0.0.0",
    "checkout": {"git_sha": SHA_A, "dirty": False},
    "code_digest": "sha256:code",
    "prompts_digest": {"files": "sha256:p1", "personas": "sha256:pe"},
    "runtimes": {"versions": {}, "models": {"build": "default"}},
    "settings_digest": "sha256:set",
    "task_budget": {"max_task_cost_usd": 2.0},
    "task_budget_overrides": {},
    "set": {"name": "s", "version": 1, "digest": "sha256:s1", "held_out_digest": "h"},
    "warm": {"tools": {}, "tasks": {}},
}


def _row(task, outcome="passed", *, cost=1.0, cycles=1, minutes=10.0, **kw):
    counted = kw.pop("counted", outcome not in ("infra", "not_run"))
    return {
        "task_id": task, "attempt_id": f"{task}.1", "kind": "delivery",
        "task_digest": f"d-{task}", "outcome": outcome, "counted": counted,
        "cost_usd": cost, "cycles_used": cycles, "agent_minutes": minutes,
        "contaminated": False, "score": {}, **kw,
    }  # fmt: skip


def _make_run(
    ed: Path, run_id: str, rows, *, fp=None, split="dev", n=0, kind=None
):
    fingerprint = copy.deepcopy(BASE_FP)
    # runs of one scenario share a settings digest; scenarios never pair
    fingerprint["settings_digest"] = "sha256:" + run_id[0]
    for k, v in (fp or {}).items():
        fingerprint[k] = v
    d = ledger.run_dir(ed, run_id)
    ledger.write_json(
        d / ledger.RUN_JSON,
        {
            "run_id": run_id, "status": "finished", "fingerprint": fingerprint,
            "created_at": f"2026-10-14T1{n}:00:00Z", "crashed": [],
            "options": {
                "split": split, "max_usd": 20.0, "set_path": "/set",
                **({"kind": kind} if kind else {}),
            },
        },
    )  # fmt: skip
    for r in rows:
        ledger.append_jsonl(d / ledger.RESULTS, {"run_id": run_id, **r})
    ledger.append_jsonl(ed / ledger.LEDGER, {"event": "started", "run_id": run_id})
    ledger.append_jsonl(
        ed / ledger.LEDGER,
        {"event": "finished", "run_id": run_id, "at": f"2026-10-14T1{n}:30:00Z",
         "attempts": len(rows), "outcomes": {}, "counted": len(rows),
         "spent_usd": 0.0},
    )  # fmt: skip


def _tasks(passing, total):
    return [_row(f"t{i:02d}", "passed" if i in passing else "failed_acceptance")
            for i in range(total)]  # fmt: skip


def _world(tmp_path, monkeypatch):
    w = P3World(tmp_path, monkeypatch)
    w.start()
    w.stop()
    from switchboard.config import load_config

    ed = load_config(w.cfg).settings.db_path.parent / "evals"
    return w, ed


def _cli(w, *argv):
    return run_cli("eval", *argv, "--config", str(w.cfg))


def test_labels(tmp_path, monkeypatch):
    w, ed = _world(tmp_path, monkeypatch)
    P2 = {"prompts_digest": {"files": "sha256:p2", "personas": "sha256:pe"}}

    # 1. an A/A pair: the same config, one task flipped by plain noise
    _make_run(ed, "r1", _tasks(range(8), 12), n=1)
    _make_run(ed, "r2", _tasks([*range(7), 8], 12), n=2)
    c = compare.compare_runs(ed, "r2", "r1")
    assert (c.label, c.gains, c.losses, c.paired) == (NO_CHANGE, 1, 1, 12)
    assert c.changed_parts == [] and c.noise is None

    # 2. a changed prompt flipping 1 of 3: not enough tasks to say anything
    _make_run(ed, "s1", _tasks([0, 1], 3), n=3)
    _make_run(ed, "s2", _tasks([0, 1, 2], 3), fp=P2, n=4)
    c = compare.compare_runs(ed, "s2", "s1")
    assert (c.label, c.gains, c.losses, c.paired) == (INSUFFICIENT, 1, 0, 3)
    assert c.changed_parts == ["prompts_digest (files)"]

    # 3. a synthetic 12-task pair, +6/-0, after an A/A on the same set
    _make_run(ed, "b1", _tasks(range(0), 12), n=5)
    _make_run(ed, "b2", _tasks([0], 12), n=6)  # the A/A pair: 1 flip
    _make_run(ed, "b3", _tasks(range(6), 12), fp=P2, n=7)
    c = compare.compare_runs(ed, "b3", "b2")
    assert (c.label, c.gains, c.losses, c.paired) == (NO_CHANGE, 5, 0, 12)  # p=0.0625
    c = compare.compare_runs(ed, "b3", "b1")
    assert (c.label, c.gains, c.losses) == (BETTER, 6, 0)
    assert round(c.p_value, 4) == 0.0312
    assert c.noise == {"runs": ["b1", "b2"], "flips": 1, "paired": 12}

    # 4. cheaper but worse: never better
    cheap = [_row(t["task_id"], t["outcome"], cost=0.1) for t in _tasks(range(0), 12)]
    _make_run(ed, "c1", _tasks(range(8), 12), n=8)
    _make_run(ed, "c2", [*cheap[:6], *_tasks(range(8), 12)[6:]], fp=P2, n=9)
    c = compare.compare_runs(ed, "c2", "c1")
    assert (c.label, c.gains, c.losses) == (WORSE, 0, 6)
    assert c.median_delta["cost_usd"] < 0
    assert "cheaper" in c.cost_note
    # a smaller drop: no clear change, and still not better
    few = [*cheap[:2], *_tasks(range(8), 12)[2:]]
    _make_run(ed, "c3", few, fp=P2, n=1)
    c = compare.compare_runs(ed, "c3", "c1")
    assert (c.label, c.gains, c.losses) == (NO_CHANGE, 0, 2)
    assert c.label != BETTER and "cheaper" in c.cost_note

    # 5. infra (R14) and contaminated attempts drop out; > 20% infra is
    # insufficient evidence whatever the rest says
    base = _tasks(range(6), 14)
    cand = _tasks(range(12), 14)
    cand[0] = _row("t00", "infra", counted=False)
    cand[1] = _row("t01", "passed", contaminated=True, counted=False)
    cand[2] = dict(_row("t02", "passed"), task_digest="d-changed")
    _make_run(ed, "i1", base, n=2)
    _make_run(ed, "i2", cand[:13], fp=P2, n=3)  # t13 is missing
    c = compare.compare_runs(ed, "i2", "i1")
    assert c.paired == 10 and c.infra == 1
    assert c.dropped == {
        "t00": "infra", "t01": "contaminated", "t02": "task changed",
        "t13": "not in the run",
    }  # fmt: skip
    assert c.label == BETTER and (c.gains, c.losses) == (6, 0)
    many = [_row(f"t{i:02d}", "infra", counted=False) if i < 4 else r
            for i, r in enumerate(_tasks(range(12), 12))]  # fmt: skip
    _make_run(ed, "j3", many, fp=P2, n=4)
    _make_run(ed, "j4", _tasks(range(2), 12), n=5)
    c = compare.compare_runs(ed, "j3", "j4")
    assert (c.label, c.infra, c.paired) == (INSUFFICIENT, 4, 8)

    # the report, the golden artifact
    w.record(
        "labels",
        pairs={
            name: [c.label, c.gains, c.losses, c.paired]
            for name, c in {
                "A/A": compare.compare_runs(ed, "r2", "r1"),
                "1 of 3": compare.compare_runs(ed, "s2", "s1"),
                "+6/-0 of 12": compare.compare_runs(ed, "b3", "b1"),
                "cheaper, 6 lost": compare.compare_runs(ed, "c2", "c1"),
                "cheaper, 2 lost": compare.compare_runs(ed, "c3", "c1"),
                "infra and drops": compare.compare_runs(ed, "i2", "i1"),
                "20% infra": compare.compare_runs(ed, "j3", "j4"),
            }.items()
        },
    )
    w.write_artifact("p3_eval_labels")


def test_report_cli(tmp_path, monkeypatch):
    w, ed = _world(tmp_path, monkeypatch)
    P2 = {"prompts_digest": {"files": "sha256:p2", "personas": "sha256:pe"}}
    notes = {
        "scorer_config_changed": ["pyproject.toml"],
        "scorer_files_reset": ["conftest.py"],
    }
    a = _tasks(range(4), 12)
    a[3] = dict(_row("t03", cycles=3, cost=2.5), score=notes)
    _make_run(ed, "a1", _tasks(range(2), 12), n=1)
    _make_run(ed, "a2", _tasks(range(2), 12), n=2)  # A/A
    _make_run(
        ed, "a3", a, n=3, split="dev",
        fp={**P2, "task_budget": {"max_task_cost_usd": 1.0},
            "checkout": {"git_sha": "b" * 40, "dirty": True}},
    )  # fmt: skip
    _make_run(ed, "h1", _tasks(range(2), 12), n=4, split="held_out")

    # 1. report: default against is the last finished run on the same split
    code, out, err = _cli(w, "report", "a3")
    assert (code, err) == (0, ""), err
    assert "# Eval report a3 against a2" in out
    assert "prompts_digest (files)" in out and "task_budget" in out
    assert "--max-usd" in out and "clamped" in out  # budgets differ
    assert "Noise floor" in out and "a1" in out
    assert "pyproject.toml" in out and "conftest.py" in out  # scorer notes
    assert (ledger.run_dir(ed, "a3") / ledger.REPORT).read_text() == out
    assert "t03" in out and "| cycles" in out.lower()
    code, out2, err = _cli(w, "report", "a3", "--against", "last")
    assert (code, out2) == (0, out)
    code, out3, _ = _cli(w, "report", "a3", "--against", "a1")
    assert code == 0 and "against a1" in out3

    # 2. a run that does not exist; `last` with nothing earlier
    code, _, err = _cli(w, "report", "a3", "--against", "nope")
    assert code == 2 and err == "error: no eval run nope\n"
    code, _, err = _cli(w, "report", "zzz")
    assert code == 2 and err == "error: no eval run zzz\n"
    code, out4, _ = _cli(w, "report", "h1")
    assert code == 0 and "No earlier run" in out4

    # 3. list
    code, lst, err = _cli(w, "list")
    assert (code, err) == (0, "")
    rows = [line.split() for line in lst.splitlines()[1:]]
    assert [r[0] for r in rows] == ["a1", "a2", "a3", "h1"]

    # 4. cite: the Eval delta block; a dirty checkout is said so
    code, cite, err = _cli(w, "cite", "a3")
    assert (code, err) == (0, ""), err
    assert cite.splitlines()[0] == "Eval delta"
    assert "- run: a3" in cite and "- against: a2" in cite
    dirty = "(dirty: the checkout had uncommitted changes)"
    assert f"- code SHA: {'b' * 40} {dirty}" in cite
    assert "- prompt digest: sha256:p2" in cite
    assert "- set digest: sha256:s1" in cite
    assert cite.splitlines()[-1].startswith("- result: ")
    code, cite2, _ = _cli(w, "cite", "a2", "--against", "a1")
    assert f"- code SHA: {SHA_A}\n" in cite2

    w.record(
        "eval report, list, cite",
        report=out.splitlines(),
        report_held_out=out4.splitlines(),
        list=lst.splitlines(),
        cite=cite.splitlines(),
        cite_clean=cite2.splitlines(),
    )
    w.write_artifact("p3_eval_report")


def test_report_sections_are_extensible(tmp_path):
    """Task 7 adds its review section through `register_section`."""
    seen = []

    def section(ctx):
        seen.append(ctx.run["run_id"])
        return ["## Review", "", "none"]

    report.register_section(section)
    try:
        run = {"run_id": "x", "fingerprint": copy.deepcopy(BASE_FP),
               "options": {"split": "dev", "max_usd": 1.0}}  # fmt: skip
        text = report.render(report.Context(run=run, rows=[], comparison=None))
        assert seen == ["x"] and text.rstrip().endswith("none")
    finally:
        report.SECTIONS.remove(section)


def test_report_picks_same_kind_and_earlier_run(tmp_path, monkeypatch):
    """Final review: delivery k1, review k2, delivery k3: `eval report k3`
    compares against k1 (not the review run), and `eval report k1` does not
    pick the later k3. `eval list` shows one kind at a time."""
    w, ed = _world(tmp_path, monkeypatch)
    _make_run(ed, "k1", _tasks(range(8), 12), n=1)
    _make_run(ed, "k2", [_row("rv1", "passed", kind="review")], n=2, kind="review")
    _make_run(ed, "k3", _tasks(range(9), 12), n=3)
    run = compare.load_run(ed, "k3")
    assert compare.default_against(ed, run) == "k1"
    assert compare.default_against(ed, compare.load_run(ed, "k1")) is None
    # the review run is never a delivery run's baseline, nor a noise-floor pair
    assert compare.default_against(ed, compare.load_run(ed, "k2")) is None
    code, out, err = _cli(w, "report", "k3")
    assert code == 0, err
    assert "against k1" in out.splitlines()[0]
    code, out, err = _cli(w, "list")
    assert code == 0, err
    assert "k1" in out and "k3" in out and "k2" not in out
    code, out, err = _cli(w, "list", "--kind", "review")
    assert code == 0, err
    assert "k2" in out and "k1" not in out
    w.record("1 baseline", delivery_k3_against=compare.default_against(ed, run))
    w.write_artifact("p3_compare_kinds")
