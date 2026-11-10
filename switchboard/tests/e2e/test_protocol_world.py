"""054 Task 7, the E2E world (spec 2026-11-03-054 Tests): the protocol loop
on a real Core and RunManager (the `harness`: a git repo, FakeRuntime as the
worker), with crew on as the fake crew binary (tests/fakes/fake_crew.py, a
temp CREW_HOME), the daemon's own jobs on a JobRunner, a fake gh and a fake
eval runner. Never the real crew, ~/.crew, GitHub or an account.

Failure modes, written before the code (AGENTS.md):
1. seeded rows give another scorecard than the one expected;
2. the nightly job does not push the day's metrics to crew, or pushes twice;
3. a trial value from crew does not change the retry limit Retry enforces;
4. a pinned knob can still be stepped by crew, or crew's lock value for it
   is used;
5. a security setting can be registered with crew;
6. a rule-proposal PR is not labelled, gets no eval comment, or anything
   merges it; no account fails the job instead of "eval pending: no account".
054 v1.2 (crew 0.1.2):
7. the manifest is not registered with crew at start, so crew's learner
   never proposes an edit of a protocol file;
8. crew's proposal that edits a protocol file (labelled `crew:proposal`)
   gets no eval comment, or a PR without the label is judged;
9. the Knobs card cannot tell a running trial from a kept one, or a pin is
   still crew's collapsed-bounds trick (crew's real pin ends the trial).
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switchboard.core import gate, knobs, protocol, recovery, scorecard
from switchboard.core.github import github_auth
from switchboard.jobs import crew_jobs
from switchboard.jobs.runner import JobRunner
from tests.crew_fixtures import fake_crew
from tests.test_protocol import FakeEvals, FakeGh, pr

ROOT = Path(__file__).resolve().parents[3]
PR = "https://github.com/octo/app/pull/7"
DAY = "2026-11-03"
NIGHT = datetime(2026, 11, 3, 22, 40, tzinfo=UTC)
SLUG = "octo/app"


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def w(request, config, fake):
    config.settings.crew = fake.settings
    config.settings.gh_config_dir = config.repos[0].path.parent / "gh"
    repo = config.repos[0]
    repo.github = SLUG
    h = request.getfixturevalue("harness")
    h.core.clock = lambda: NIGHT
    (repo.path / "docs/protocol").mkdir(parents=True, exist_ok=True)
    (repo.path / protocol.MANIFEST).write_text((ROOT / protocol.MANIFEST).read_text())
    h.gh = FakeGh([])
    h.evals = FakeEvals(
        protocol.EvalOutcome("passed", "passed: 4/4 counted attempts passed (run r_1)")
    )
    h.jobs = JobRunner(h.core)
    h.start = crew_jobs.register(h.jobs, config, gh_runner=h.gh, evals=h.evals)
    h.config = config
    return h


def seed(core):
    """Two PRs merged today (one fix round between them), a stop, an
    interrupt and a gate pass."""
    gate.record(core, "G1", "pass", evidence_url=PR, by="operator", via="web")
    gate.record(core, "G2", "pass", evidence_url=PR, by="operator", via="web")
    t = core.create_task("Add login", "app")
    run = core.create_run(t.id, "claude", "build", "claude-a", "/w", "b")
    with core.tx():
        for n, created in (
            (11, "2026-11-03T08:00:00+00:00"),
            (12, "2026-11-03T20:00:00+00:00"),
        ):
            core.conn.execute(
                "INSERT INTO pr_watches(id, url, slug, number, task_id, origin, state,"
                " next_poll_at, deadline_at, created_at, updated_at) VALUES"
                " (?,?,?,?,?,'delivery','stopped',?,?,?,?)",
                (f"w{n}", f"{PR[:-1]}{n}", SLUG, n, t.id, created, created,
                 created, created),
            )  # fmt: skip
            core.conn.execute(
                "INSERT INTO pr_watch_notices(watch_id, key, at)"
                " VALUES (?, 'merged', ?)",
                (f"w{n}", "2026-11-03T22:00:00+00:00"),
            )
        core.conn.execute(
            "INSERT INTO run_usage(id, run_id, task_id, runtime, account, segment, seq,"
            " input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
            " reasoning_tokens, cost_usd, cost_source, raw_json, recorded_at) VALUES"
            " ('u1', ?, ?, 'claude', 'claude-a', 's', 1, 1000, 500, 9000, 100, 0, NULL,"
            " 'none', '{}', ?)",
            (run.id, t.id, NIGHT.isoformat()),
        )
        core._event("pr_watch", "w11", "pr_watch.fixup_started", task_id="t2")
        core._event("run", run.id, "run.status", status="failed", error_kind="stalled")


async def tick(w, at):
    started = await w.jobs.tick(at)
    await w.jobs.drain()
    return started


def failing_task(w):
    async def make():
        task = w.core.create_task("Fix login", "app")
        run = await w.manager.start_task(task.id)
        await w.manager.failed(run.id, "crash", "boom")
        return task.id, run.id

    return make()


async def test_protocol_world(w, fake):
    # 7 at start the manifest is registered with crew (crew on)
    assert await w.start() is None
    assert fake.rules() == {
        "switchboard": {"repo": SLUG, "manifest": protocol.MANIFEST}
    }

    # 1 seeded rows give the expected scorecard
    seed(w.core)
    card = scorecard.compute(w.core)
    assert (card.day, card.gate_passed, card.gate_total, card.merged) == (DAY, 2, 8, 2)
    assert card.fix_rounds == 0.5
    assert card.tokens_per_merged_pr == 1600  # input + output + cache write, per PR
    assert card.time_to_merge_min == (14 * 60 + 2 * 60) / 2
    assert card.stops == {"stale": 1}

    # 2 the nightly job pushes today's metrics to crew, once
    started = await tick(w, NIGHT)
    assert set(started) == {"scorecard_report", "knobs_sync", "protocol_proposals"}
    m = fake.metrics(DAY)
    assert m["switchboard.gate_passed"] == 2 and m["switchboard.merged"] == 2
    assert m["switchboard.fix_rounds"] == 0.5 and m["switchboard.stops.stale"] == 1
    assert m["switchboard.tokens_per_merged_pr"] == 1600
    puts = len([c for c in fake.commands() if c[:2] == ["metric", "put"]])
    assert puts == 1  # one `metric put --batch` (054 v1.2)
    await tick(w, NIGHT + timedelta(minutes=20))
    assert len([c for c in fake.commands() if c[:2] == ["metric", "put"]]) == puts

    # 3 a trial value from crew changes the retry limit Retry enforces
    assert fake.knobs()["switchboard.tasks.retry_limit"]["min"] == 1
    assert fake.trial("switchboard.tasks.retry_limit", -1) == 2
    await tick(w, NIGHT + timedelta(minutes=30))  # knobs_sync is due again
    assert knobs.value(w.core, w.config.settings, "tasks.retry_limit") == 2
    # 9 the card can tell crew's running trial (and then its verdict)
    row = {r.key: r for r in knobs.rows(w.core, w.config.settings)}["tasks.retry_limit"]
    assert row.state == "on trial" and row.trial["outcome"] == "running"
    assert (row.trial["old_value"], row.trial["new_value"]) == (3, 2)
    tid, rid = await failing_task(w)
    for _ in range(2):
        await recovery.retry(w.manager, tid, by="operator", via="web")
        await w.manager.failed(rid, "crash", "again")
    with pytest.raises(recovery.Refused) as err:
        await recovery.retry(w.manager, tid, by="operator", via="web")
    assert "2 retries used" in err.value.detail

    # 4 a pinned knob is never tuned: crew's real pin (v1.2) ends the trial
    knobs.set_pin(w.core, "tasks.retry_limit", True)
    await knobs.sync(w.core, w.config.settings, keys=["tasks.retry_limit"])
    reg = fake.knobs()["switchboard.tasks.retry_limit"]
    assert (reg["min"], reg["max"]) == (1, 5)  # real bounds, not collapsed
    assert "switchboard.tasks.retry_limit" in fake.pins()
    row = {r.key: r for r in knobs.rows(w.core, w.config.settings)}["tasks.retry_limit"]
    assert row.state == "pinned" and row.trial["reason"] == "pinned"
    assert fake.state["lock"]["switchboard.tasks.retry_limit"] == 3  # reverted
    assert fake.trial("switchboard.tasks.retry_limit", -1) is None
    assert fake.trial("switchboard.tasks.retry_limit", +1) is None
    fake.set(lock={"switchboard.tasks.retry_limit": 5})  # crew's lock, by hand
    await knobs.sync(w.core, w.config.settings)
    assert knobs.value(w.core, w.config.settings, "tasks.retry_limit") == 3

    # 5 a security key cannot be registered
    with pytest.raises(knobs.KnobDenied):
        knobs.define("egress.allow_hosts", "x", min=1, max=2)
    registered = set(fake.knobs())
    assert registered == {k.crew_name for k in knobs.KNOBS.values()}
    assert not [n for n in registered if knobs.denied(n.split(".", 1)[1])]

    # 6, 8 crew's learner proposes an edit of a protocol file (the PR crew
    # v1.2 opens in the registered repo); it is labelled, gets the eval
    # comment, and nothing merges it. An unlabelled PR is not judged.
    manifest = (w.config.repos[0].path / protocol.MANIFEST).read_text()
    w.gh.prs = [
        fake.proposal(7, "switchboard", manifest,
                      edit="switchboard/src/switchboard/personas_seed.yaml"),
        pr(8, head="crew/proposal-2026-11-03-weekly", labels=(),
           files=["switchboard/src/switchboard/personas_seed.yaml"]),
    ]  # fmt: skip
    await tick(w, NIGHT + timedelta(hours=1))
    (body,) = w.gh.bodies(7)
    version = protocol.parse(manifest).version  # 015: the committed version
    assert f"protocol v{version}" in body and "passed: 4/4" in body
    assert "never merges" in body
    assert "`switchboard/src/switchboard/personas_seed.yaml`" in body
    assert any(
        c[1:3] == ["pr", "edit"] and "--add-label=protocol" in c for c in w.gh.calls
    )
    assert w.gh.bodies(8) == []
    assert {v for v in w.gh.verbs()} <= {("pr", "list"), ("label", "create"),
                                        ("pr", "edit"), ("pr", "comment")}  # fmt: skip
    #   and with no account the job records "eval pending: no account"
    w.config.accounts = [a for a in w.config.accounts if a.provider != "claude"]
    no_account = protocol.CliEvalRunner(w.config)
    w.gh.prs = [pr(9, files=["docs/review-checklist.md"], sha="c" * 40)]
    got = await protocol.review_proposals(
        w.core, w.config, auth=github_auth(w.config), runner=w.gh, evals=no_account
    )
    assert got == []
    assert "eval pending: no account" in w.gh.bodies(9)[0]
    row = w.core.conn.execute(
        "SELECT * FROM protocol_reviews WHERE number = 9"
    ).fetchone()
    assert row["state"] == "pending"
    assert json.loads(row["result_json"])["delivery"]["state"] == "pending"
    failed = w.core.conn.execute(
        "SELECT count(*) FROM events WHERE kind = 'job.failed'"
    )
    assert failed.fetchone()[0] == 0
