"""M4b Task 15: the stack-review harness end to end (its regression test).

Failure modes, written down before the harness:
(1) the fake gh accepts `pr create` (or any write) in a stack world, or does
    not record it in `forbidden`;
(2) `refs/pull/<n>/head` on the bare remote is not the branch tip after
    `build`, `push_to` moves the branch but not the pull ref (or a lagging
    push moves both), the fake gh's `headRefOid` does not follow the pull ref;
(3) the daemon's fetch reaches "GitHub" some other way than
    `https://github.com/` + Switchboard's own `insteadOf` (the clone has an
    `origin`, or the global config's decoy is not in force);
(4) a stack whose top PR adds agent config starts a reviewer before the
    operator allows the `stack_gate`;
(5) a reviewer runs in the wrong checkout or at the wrong SHA (per PR: its
    head; combined: the top head);
(6) the scripted verdict's placeholders (`@HEAD_n@`, `@BASE_n@`, `@TOP@`,
    `@COMMIT_n_k@`) resolve to something other than the snapshot's values,
    so a finding is rejected or bound to the wrong commit;
(7) the review does not complete, its task stays open, a checkout survives,
    or the operator gets anything but one "Stack review ready" notice after
    the gate;
(8) anything is written to GitHub (`forbidden` gh calls, a moved or new
    ref in the bare remote);
(9) two runs give different artifacts (ids, SHAs, digests, temp paths or
    times leaking).
"""

import json
import os
import subprocess

from tests.e2e import m4_harness
from tests.e2e.m4b_harness import (
    GATED_STACK,
    StackAgents,
    StackWorld,
    lock_packet,
)


def test_m4b_stack_remote(tmp_path, monkeypatch):
    """The boundaries alone (no daemon): the bare remote and the fake gh."""
    w = StackWorld(tmp_path, monkeypatch)
    r = w.remote
    refs = r.refs()
    for n, branch in ((11, "stack-a"), (12, "stack-b"), (13, "stack-c")):
        assert refs[f"refs/pull/{n}/head"] == refs[f"refs/heads/{branch}"]  # (2)
        assert r.gh_view(n)["headRefOid"] == r.sha(n)
    assert r.gh_view(12)["baseRefName"] == "stack-a"

    old = r.sha(12)
    new = r.push_to(12, {"core/lock.py": "LOCK = 2\n"}, "b: more")
    assert new != old and r.refs()["refs/pull/12/head"] == new
    assert r.gh_view(12)["headRefOid"] == new
    lagged = r.push_to(12, {"core/lock.py": "LOCK = 3\n"}, "b: lag", lag=True)
    assert r.refs()["refs/heads/stack-b"] == lagged
    assert r.refs()["refs/pull/12/head"] == new  # GitHub has not caught up

    gh = subprocess.run(  # (1)
        ["gh", "pr", "create", "--repo", "octo/app", "--head", "stack-c",
         "--base", "main", "--title", "x"],
        capture_output=True, text=True, check=False,
        env={**os.environ, "GH_CONFIG_DIR": str(w.gh_dir)},
    )  # fmt: skip
    assert gh.returncode == 1 and "forbidden" in gh.stderr
    assert [c[:2] for c in w.forbidden_gh_calls()] == [["pr", "create"]]
    assert w.prs()[-1]["number"] == 13  # nothing created


def test_m4b_harness_smoke(tmp_path, monkeypatch):
    w = StackWorld(tmp_path, monkeypatch, stack=GATED_STACK)
    before = w.remote.refs()
    w.start()
    a = StackAgents(w)
    try:
        created = w.create([11, 12, 13])
        assert created.started and created.snapshot_id
        gate = w.wait(w.question, "the stack gate")
        assert gate["body"]["gate"] == "stack_config"
        assert w.fake("claude").started == []  # (4)
        w.record("created", gate=w.first_line(gate), **w.stack_facts())

        r = w.answer(gate["id"], {"action": "allow"})
        assert r.status_code == 200, r.text
        for n in (11, 12, 13):
            step, run = w.open_stack_run("review_pr", pr=n)
            assert a.checkout(run).name.endswith(f".pr{n}")  # (5)
            assert a.checkout_head(run) == w.remote.sha(n)
            assert step["input"]["binding"]["reviewed_sha"] == w.remote.sha(n)
            packets = [lock_packet()] if n == 12 else []  # (6) @COMMIT_12_1@
            a.stack_verdict(run, packets=packets)
            a.finish(run)
        _, run = w.open_stack_run("review_combined")
        assert a.checkout(run).name.endswith(".stack")
        assert a.checkout_head(run) == w.remote.sha(13)
        a.stack_verdict(run)
        a.finish(run)

        w.wait_status("completed")  # (7)
        texts = w.telegram_settled()
        notices = [t for t in texts if t.startswith("Stack review ready")]
        assert len(notices) == 1, texts
        assert w.task(created.task_id)["status"] == "done"
        assert all(not ws["exists"] for ws in w.checkouts())
        view = w.stack_view()
        assert view["snapshot"]["freshness"] == "current"
        (finding,) = [f for f in view["findings"] if f["kind"] == "packet"]
        assert finding["commit_sha"] == w.remote.commits(12)[0]
        assert finding["reviewed_sha"] == w.remote.sha(12)

        assert w.forbidden_gh_calls() == []  # (8)
        assert w.remote.refs() == before
        assert m4_harness.global_config_ls_remote() != 0  # (3)
        assert "origin" not in m4_harness.git("remote", cwd=w.repo_path).split()
        w.record("completed", telegram=texts, **w.stack_facts())
        w.write_artifact("m4b_harness_smoke")  # (9)
    finally:
        w.stop()
    path = m4_harness.ARTIFACTS / "m4b_harness_smoke.e2e.json"
    facts = json.loads(path.read_text())
    assert facts[-1]["forbidden_gh_calls"] == []
    assert facts[-1]["remote_refs_unchanged"] is True
