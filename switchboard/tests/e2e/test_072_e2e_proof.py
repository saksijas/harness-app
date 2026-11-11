"""072: the E2E proof stage (spec 2026-11-11-072-e2e-proof-design).

Ways it can fail, written before the code:
1. the run walks something other than the watched head, or a DB a builder
   already used (not a fresh copy of the current template; a baseline run
   not on the pinned one);
2. two presses start two runs, or a refusal (not reviewed, no e2e, no
   template, head moved, a run open) writes a task or an event;
3. the verdict file is trusted: a symlink, a non-PNG, a numbering gap or
   unmasked screenshots get published, or the file's text reaches the card
   as Core's reason;
4. the evidence is not on the orphan evidence branch, or overwrites it (not
   a fast-forward), or the comment's image links name another commit;
5. agent text in the PR comment adds a link, an image or a mention;
6. a defect goes to the builder without the baseline check, or a defect the
   release has too is sent to the builder;
7. the E2E task stays open (its DB, worktree and ports kept) after its
   verdict, or a second turn end settles it twice;
8. the walk runs on data that is not the repo's seed fixtures: a template
   restored from a dump (it could hold customer data) is used for a proof
   or a baseline run (058's operator decision of 2026-11-11), or the E2E
   worktree gets the repo's copy-list env files, whose DATABASE_URL names
   another database (the operator's prod copy).

Postgres is 058's FakePostgres at `app_db._run`, templates seeded by the
repo's own (fake) migrate and seed steps; GitHub is the gh fake and
the bare remote behind Switchboard's insteadOf.
"""

import zlib
from pathlib import Path
from typing import Any

import pytest

from switchboard.compose import records
from switchboard.core import app_db, e2e_proof
from switchboard.prwatch import store as pw_store
from tests.e2e.compose_harness import (
    ComposeWorld,
    composes_on_resume,
    publish_pr,
    settle_orchestrator,
)
from tests.e2e.m4_harness import SLUG, git, write_world_artifact
from tests.e2e.test_058_app_databases import (
    ADMIN,
    SEED,
    SEEDED,
    FakePostgres,
    commit_seeds,
)

ARTIFACT = "072_e2e_proof"
PROD_ENV = "DATABASE_URL=postgresql://sb_agent@localhost:5436/jo_prod_copy_20261104\n"


def chunk(kind: bytes, body: bytes = b"") -> bytes:
    crc = zlib.crc32(kind + body) & 0xFFFFFFFF
    return len(body).to_bytes(4, "big") + kind + body + crc.to_bytes(4, "big")


def png(*middle: bytes, tail: bytes = b"") -> bytes:
    """A 1x1 PNG: IHDR, `middle` chunks (default one IDAT), IEND, `tail`."""
    ihdr = chunk(b"IHDR", (1).to_bytes(4, "big") * 2 + bytes([8, 2, 0, 0, 0]))
    body = middle or (chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")),)
    return e2e_proof.PNG_MAGIC + ihdr + b"".join(body) + chunk(b"IEND") + tail


PNG = png()
IDAT = chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
EVIDENCE = "e2e-evidence"


@pytest.fixture
def pg(monkeypatch) -> FakePostgres:
    fake = FakePostgres()
    monkeypatch.setattr(app_db, "_run", fake)
    return fake


def world(tmp_path: Path, monkeypatch: Any, *, baseline: bool = False) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    e2e: dict[str, str] = {}
    if baseline:
        e2e = {"baseline_branch": "production", "baseline_label": "v1_4_0"}
    w.edit_repo(
        app_db={"admin_url": ADMIN, "seed": SEED},
        e2e=e2e,
        workspace={"copy": [".env.local"]},
    )
    # the operator's local env file, naming a prod copy: builders get it by
    # the copy-list, an E2E walk never does
    (w.repo_path / ".env.local").write_text(PROD_ENV)
    w.edit_settings(max_concurrent_runs=6)
    # the repo's migrations and seed fixtures, on main here and on "GitHub"
    commit_seeds(w, "schema-1", "demo-loans-1")  # type: ignore[arg-type]
    git("push", "-q", str(w.bare), "main", cwd=w.repo_path)
    w.start()
    return w


def templates(w: ComposeWorld, tmp_path: Path, *, baseline: bool = False) -> None:
    """Seeded from the repo's own migrations and fixtures (058): the current
    template, and the release's pinned one."""
    w.call(app_db.refresh, w.core, w.config, "app")
    if baseline:
        w.call(app_db.refresh, w.core, w.config, "app", label="v1_4_0")


def reviewed_pr(w: ComposeWorld) -> tuple[str, dict, str]:
    """A composed task finished with its PR (`finish(pr)`), the PR's watch
    as the poller leaves it, and the gh fake taking Core's comments."""
    composes_on_resume(w)
    t = w.open_composed("Add login", "Add a login page.")
    w.call(w.app.state.compose_waker.wake, (t,), "compose.resume", "go")
    settle_orchestrator(w)
    pr = publish_pr(w, t)
    head = w.remote_sha(pr["head"])
    state = w.gh_state()
    state["review_writes"] = True
    state.setdefault("pr_reads", {})[f"{SLUG}#{pr['number']}"] = {
        "number": pr["number"], "url": pr["url"], "state": "OPEN",
        "headRefOid": head, "live_head": pr["head"], "baseRefName": "main",
        "headRefName": pr["head"], "author": {"login": "sb-bot"},
        "isDraft": False, "isCrossRepository": False, "mergedAt": None,
        "issue_comments": [], "review_comments": [], "reviews": [],
        "checks": "none",
    }  # fmt: skip
    w.set_gh(**{k: v for k, v in state.items() if k != "calls"})

    def go() -> str:
        core = w.core
        with core.tx():
            row = core.conn.execute(
                "SELECT id FROM pr_watches WHERE slug = ? AND number = ?",
                (SLUG, pr["number"]),
            ).fetchone()
            if row is None:
                watch, _ = pw_store.start_watch_tx(
                    core.conn, slug=SLUG, number=pr["number"], url=pr["url"],
                    task_id=t, origin="delivery", now=core.clock(),
                    settings=w.config.settings.pr_watch,
                )  # fmt: skip
                wid = watch.id
            else:
                wid = row["id"]
            core.conn.execute(
                "UPDATE pr_watches SET state = 'watching', pr_state = 'OPEN',"
                " head_sha = ?, base_ref = 'main', head_ref = ?, checks = 'passed',"
                " checks_json = '[]' WHERE id = ?",
                (head, pr["head"], wid),
            )
        return wid

    return t, pr, w.call(go)


def press(w: ComposeWorld, wid: str) -> Any:
    r = w.api("POST", f"/api/pr-watches/{wid}/e2e")
    w.settle()
    return r


def card(w: ComposeWorld, wid: str) -> dict:
    [row] = [x for x in w.api("GET", "/api/pr-watches").json() if x["id"] == wid]
    return row["e2e"]


def counts(w: ComposeWorld) -> tuple[int, int]:
    tasks = w.rows("SELECT COUNT(*) AS n FROM tasks")[0]["n"]
    events = w.rows("SELECT COUNT(*) AS n FROM events WHERE kind LIKE 'e2e.%'")[0]["n"]
    return tasks, events


def write_walk(
    w: ComposeWorld, task_id: str, verdict: dict | None, shots: dict[str, bytes]
) -> None:
    d = Path(w.task(task_id)["worktree"]) / e2e_proof.E2E_DIR
    d.mkdir(parents=True, exist_ok=True)
    for name, data in shots.items():
        (d / name).write_bytes(data)
    if verdict is not None:
        import json

        (d / e2e_proof.VERDICT_FILE).write_text(json.dumps(verdict))


def end_turn(w: ComposeWorld, task_id: str) -> None:
    [run] = w.call(w.core.list_runs, task_id=task_id)
    w.call(w.manager.turn_finished, run.id, "walked it")
    w.wait(
        lambda: w.task(task_id)["status"] in ("done", "cancelled"),
        "the E2E task closes",
    )
    settle_orchestrator(w)


def evidence_files(w: ComposeWorld) -> list[str]:
    out = git(
        "--git-dir", str(w.bare), "ls-tree", "-r", "--name-only",
        f"refs/heads/{EVIDENCE}", cwd=w.tmp, check=False,
    )  # fmt: skip
    return out.splitlines() if out else []


def comments(w: ComposeWorld) -> list[str]:
    return [c[2] for c in w.gh_state().get("review_calls", []) if c[0] == "comment"]


def two_shots() -> dict[str, bytes]:
    return {"01-login-form.png": PNG, "02-signed-in.png": PNG}


CONFIRMED = {
    "verdict": "confirmed",
    "summary": "Login works ![x](https://evil.example/p.png) @someone <b>hi</b>",
    "shots": [
        {"file": "01-login-form.png", "caption": "the form [click](https://x)"},
        {"file": "02-signed-in.png", "caption": "signed in"},
    ],
    "defect": None,
    "pii_masked": True,
}


def test_confirmed_walk_publishes_evidence_and_comments_once(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch)
    try:
        _t, pr, wid = reviewed_pr(w)
        # 1 no template yet: refused, nothing written
        before = counts(w)
        r = press(w, wid)
        assert r.status_code == 409 and "appdb refresh" in r.json()["detail"], r.text
        assert counts(w) == before
        assert card(w, wid)["can_start"] is False
        # a template restored from a dump is never walked (it may hold
        # customer data): refused, nothing written
        dump = tmp_path / "copy.dump"
        dump.write_text("rows from somewhere")
        w.call(app_db.refresh, w.core, w.config, "app", dump, label="copy",
               current=True)  # fmt: skip
        before = counts(w)
        r = press(w, wid)
        assert r.status_code == 409 and "not seeded" in r.json()["detail"], r.text
        assert counts(w) == before and card(w, wid)["can_start"] is False
        templates(w, tmp_path)
        assert card(w, wid) | {"why_not": None} == {
            "state": "none", "text": "", "task_id": None, "head_sha": None,
            "evidence_url": None, "fix_task_id": None, "can_start": True,
            "why_not": None,
        }  # fmt: skip
        w.record("1 refusals write nothing; the card can start", before=before)

        # 2 the press: a task at the watched head, on a fresh DB copy
        r = press(w, wid)
        assert r.status_code == 200, r.text
        e2e = r.json()["task_id"]
        assert r.json()["title"] == f"E2E: PR #{pr['number']}"
        row = w.task(e2e)
        assert row["mode"] == "code" and row["status"] == "active"
        head = w.remote_sha(pr["head"])
        wt = Path(row["worktree"])
        assert git("rev-parse", "HEAD", cwd=wt) == head
        assert "git diff " in row["body"] and head in row["body"]
        assert "PII" in row["body"] and "verdict.json" in row["body"]
        # no copy-list file, and the brief names this run's own seeded DB
        assert not (wt / ".env.local").exists()
        url = f"postgresql://postgres@127.0.0.1:5432/sb_app_{e2e}"
        assert url in row["body"] and "jo_prod_copy" not in row["body"]
        db = w.call(app_db.info, w.core, w.config, e2e)
        assert db is not None and db.state == "ready"
        assert pg.dbs[db.db_name]["data"] == SEEDED
        assert card(w, wid)["state"] == "running"
        # a second press while it runs: refused, nothing written
        before = counts(w)
        again = press(w, wid)
        assert again.status_code == 409 and e2e in again.json()["detail"]
        assert counts(w) == before
        w.record("2 one run at the watched head on a fresh DB",
                 db_data=pg.dbs[db.db_name]["data"])  # fmt: skip

        # 3 the verdict: evidence on the orphan branch, one escaped comment
        write_walk(w, e2e, CONFIRMED, two_shots())
        end_turn(w, e2e)
        folder = f"pr-{pr['number']}/{e2e}"
        assert evidence_files(w) == [
            f"{folder}/01-login-form.png", f"{folder}/02-signed-in.png",
            f"{folder}/README.md",
        ]  # fmt: skip
        commit = w.remote_sha(EVIDENCE)
        parents = git("--git-dir", str(w.bare), "rev-list", "--parents", "-n1",
                      commit, cwd=w.tmp).split()  # fmt: skip
        assert parents == [commit], "an orphan commit first"
        [body] = comments(w)
        assert e2e_proof.MARKER.format(task=e2e) in body
        url = f"https://github.com/{SLUG}/blob/{commit}/{folder}/01-login-form.png"
        assert f"![screenshot 1]({url}?raw=true)" in body
        assert "](https://evil" not in body and "](https://x)" not in body
        assert "@someone" not in body and "<b>" not in body
        c = card(w, wid)
        assert c["state"] == "confirmed" and c["task_id"] == e2e
        assert c["evidence_url"].endswith(f"/tree/{commit}/{folder}")
        assert w.task(e2e)["status"] == "done"
        assert w.call(app_db.info, w.core, w.config, e2e) is None
        assert db.db_name not in pg.dbs
        w.record("3 confirmed: evidence pushed, one escaped comment, task closed",
                 files=[f.replace(e2e, "<e2e>") for f in evidence_files(w)],
                 card_state=c["state"])  # fmt: skip

        # 4 a second turn end settles nothing again
        [run] = w.call(w.core.list_runs, task_id=e2e)
        w.call(e2e_proof.on_turn, w.manager, run.id)
        assert len(comments(w)) == 1

        # 5 a second walk lands on top of the first (fast-forward)
        r = press(w, wid)
        second = r.json()["task_id"]
        write_walk(w, second, CONFIRMED, two_shots())
        end_turn(w, second)
        new = w.remote_sha(EVIDENCE)
        assert git("--git-dir", str(w.bare), "rev-parse", f"{new}^",
                   cwd=w.tmp) == commit  # fmt: skip
        assert len(comments(w)) == 2
        w.record("5 the next walk is a fast-forward on the evidence branch")
        write_world_artifact(w, ARTIFACT, "confirmed")
    finally:
        w.stop()


def _not_confirmed(w: ComposeWorld, wid: str, pg: FakePostgres) -> tuple[str, str]:
    """A proof run that finds a defect; (proof task, baseline task)."""
    proof = press(w, wid).json()["task_id"]
    write_walk(
        w, proof,
        {"verdict": "not_confirmed", "summary": "the form does not submit",
         "shots": [{"file": "01-form.png", "caption": "stuck"}],
         "defect": {"summary": "Submit does nothing", "steps": "1. open /login"},
         "pii_masked": True},
        {"01-form.png": PNG},
    )  # fmt: skip
    end_turn(w, proof)
    base = [r for r in e2e_proof._runs(w.core, wid) if r.of == proof]
    assert len(base) == 1, card(w, wid)
    return proof, base[0].task_id


@pytest.mark.parametrize("found", ["not_reproduced", "reproduced", "blocked"])
def test_a_defect_is_checked_on_the_baseline_slot(tmp_path, monkeypatch, pg, found):
    w = world(tmp_path, monkeypatch, baseline=True)
    try:
        _t, pr, wid = reviewed_pr(w)
        templates(w, tmp_path, baseline=True)
        git("--git-dir", str(w.bare), "branch", "production", "main", cwd=w.tmp)
        release = w.remote_sha("production")
        proof, base = _not_confirmed(w, wid, pg)
        assert card(w, wid)["state"] == "checking_baseline"
        row = w.task(base)
        assert git("rev-parse", "HEAD", cwd=Path(row["worktree"])) == release
        assert "<<<DATA proof_defect" in row["body"]
        assert "Submit does nothing" in row["body"]
        db = w.call(app_db.info, w.core, w.config, base)
        assert db is not None and db.template_label == "v1_4_0"
        assert pg.dbs[db.db_name]["data"] == SEEDED
        if found == "blocked":  # review finding 1: the proof's evidence still goes
            write_walk(w, base, {"verdict": "blocked", "reason": "no Redis here"}, {})
        else:
            write_walk(
                w, base,
                {"verdict": found, "summary": "tried it on the release",
                 "shots": [{"file": "01-release.png", "caption": "release"}],
                 "pii_masked": True},
                {"01-release.png": PNG},
            )  # fmt: skip
        end_turn(w, base)
        c = card(w, wid)
        fixes = [
            r["id"] for r in w.rows("SELECT id, title FROM tasks")
            if r["title"] == f"Fix E2E on PR #{pr['number']}"
        ]  # fmt: skip
        if found == "reproduced":
            assert c["state"] == "pre_existing", c
            assert "production too" in c["text"]
            assert fixes == [] and c["fix_task_id"] is None
        else:
            assert c["state"] == "not_confirmed", c
            assert fixes == [c["fix_task_id"]]
            goal = w.call(records.get, w.core, fixes[0]).goal
            assert "<<<DATA proof_evidence" in goal
            assert "Submit does nothing" in goal and "1. open /login" in goal
            assert "the form does not submit" in goal  # the proof's summary
            if found == "blocked":
                assert "blocked: the agent says: no Redis here" in goal
                proof_commit = w.remote_sha(EVIDENCE)  # a blocked baseline adds none
            else:
                assert "not reproduced" in goal
                # the proof's screenshots: the evidence commit before the baseline's
                tip = w.remote_sha(EVIDENCE)
                proof_commit = git("--git-dir", str(w.bare), "rev-parse", f"{tip}^",
                                   cwd=w.tmp)  # fmt: skip
            assert f"/blob/{proof_commit}/pr-{pr['number']}/{proof}/01-form.png" in goal
        assert comments(w) == [], "a defect is never commented as confirmed"
        for task_id in (proof, base):
            assert w.task(task_id)["status"] == "done"
            assert w.call(app_db.info, w.core, w.config, task_id) is None
        w.record(f"{found}: {c['state']}", fix=bool(fixes))
        write_world_artifact(w, ARTIFACT, f"baseline_{found}")
    finally:
        w.stop()


def test_a_baseline_that_cannot_start_sends_the_defect_to_a_builder(
    tmp_path, monkeypatch, pg
):
    """Review finding 2: the failed baseline start records no `blocked`, so
    the fallback's not_confirmed (with its fix task) is the outcome."""
    w = world(tmp_path, monkeypatch, baseline=True)
    try:
        _t, _pr, wid = reviewed_pr(w)
        templates(w, tmp_path, baseline=True)
        git("--git-dir", str(w.bare), "branch", "production", "main", cwd=w.tmp)
        real = w.manager.start_task

        async def start_task(task_id: str, **kw: Any) -> Any:
            if w.core.get_task(task_id).title.startswith("E2E baseline"):
                raise RuntimeError("no account for the baseline")
            return await real(task_id, **kw)

        monkeypatch.setattr(w.manager, "start_task", start_task)
        proof = press(w, wid).json()["task_id"]
        write_walk(
            w, proof,
            {"verdict": "not_confirmed", "summary": "the form does not submit",
             "shots": [{"file": "01-form.png", "caption": "stuck"}],
             "defect": {"summary": "Submit does nothing", "steps": "1. open /login"},
             "pii_masked": True},
            {"01-form.png": PNG},
        )  # fmt: skip
        end_turn(w, proof)
        [base] = [r for r in e2e_proof._runs(w.core, wid) if r.of == proof]
        assert w.task(base.task_id)["status"] == "cancelled"
        c = card(w, wid)
        assert c["state"] == "not_confirmed" and c["fix_task_id"], c
        outcomes = w.events(kind=e2e_proof.OUTCOME_EVENT)
        assert [o["outcome"] for o in outcomes] == ["not_confirmed"]
        goal = w.call(records.get, w.core, c["fix_task_id"]).goal
        assert "Submit does nothing" in goal
        assert "the baseline run could not start" in goal
        w.record("baseline start failed: sent to a builder", state=c["state"])
        write_world_artifact(w, ARTIFACT, "baseline_start_failed")
    finally:
        w.stop()


def test_evidence_never_lands_on_the_default_branch(tmp_path):
    """Review finding 3: config refuses it, and the upload refuses it again
    before any git runs."""
    from pydantic import ValidationError

    from switchboard.config import RepoConfig

    base = {"alias": "app", "path": tmp_path, "app_db": {"admin_url": ADMIN}}
    for e2e in (
        {"evidence_branch": "main"},
        {"evidence_branch": "production", "baseline_branch": "production",
         "baseline_label": "v1_4_0"},
    ):  # fmt: skip
        with pytest.raises(ValidationError, match="evidence_branch"):
            RepoConfig(**base, e2e=e2e)
    repo = RepoConfig(**base, e2e={})
    assert repo.e2e is not None and repo.e2e.evidence_branch == EVIDENCE
    run = e2e_proof.E2eRun("t_x", "pw_x", SLUG, 1, "proof", "a" * 40, "b" * 40,
                           None, None)  # fmt: skip
    v = e2e_proof.Verdict("confirmed", "", "", (), "", None)
    with pytest.raises(e2e_proof.worktrees.WorktreeError, match="refusing"):
        e2e_proof._publish(None, repo, "main", run, v, {})  # type: ignore[arg-type]


def _shots_gap() -> tuple[dict, dict[str, bytes]]:
    v = {**CONFIRMED, "shots": [{"file": "01-a.png"}, {"file": "03-b.png"}]}
    return v, {"01-a.png": PNG, "03-b.png": PNG}


BAD = {
    "no file": (None, {}, "no verdict file"),
    "a gap": (*_shots_gap(), "with no gap"),
    "not a png": (
        {**CONFIRMED, "shots": [{"file": "01-a.png"}]}, {"01-a.png": b"GIF89a"},
        "not a PNG",
    ),
    "a text chunk": (
        {**CONFIRMED, "shots": [{"file": "01-a.png"}]},
        {"01-a.png": png(chunk(b"tEXt", b"Comment\x00jane@example.com"), IDAT)},
        "not a PNG",
    ),
    "unmasked": ({**CONFIRMED, "pii_masked": False}, two_shots(), "PII-masked"),
    "blocked": (
        {"verdict": "blocked", "reason": "the app needs <script>Redis</script>"},
        {}, "Redis",
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", list(BAD))
def test_a_bad_or_blocked_verdict_is_blocked_and_publishes_nothing(
    tmp_path, monkeypatch, pg, case
):
    w = world(tmp_path, monkeypatch)
    try:
        _t, _pr, wid = reviewed_pr(w)
        templates(w, tmp_path)
        e2e = press(w, wid).json()["task_id"]
        verdict, shots, said = BAD[case]
        write_walk(w, e2e, verdict, shots)
        end_turn(w, e2e)
        c = card(w, wid)
        assert c["state"] == "blocked" and said in c["text"], c
        if case == "blocked":  # the agent's words, labelled; the UI escapes them
            assert c["text"].startswith("the agent says: ")
        else:  # Core's reason, never the file's text
            assert "the agent says" not in c["text"]
        assert evidence_files(w) == [] and comments(w) == []
        assert w.task(e2e)["status"] == "done"
        w.record(f"{case}: blocked", text=c["text"])
        write_world_artifact(w, ARTIFACT, f"blocked_{case.replace(' ', '_')}")
    finally:
        w.stop()


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (png(), None),
        (png(chunk(b"PLTE", b"\x00" * 3), chunk(b"tRNS", b"\x00"),
             chunk(b"gAMA", (45455).to_bytes(4, "big")), chunk(b"sRGB", b"\x00"),
             chunk(b"cHRM", b"\x00" * 32), chunk(b"pHYs", b"\x00" * 9), IDAT),
         None),
        (png(chunk(b"tEXt", b"k\x00v"), IDAT), "chunk"),
        (png(chunk(b"zTXt", b"k\x00\x00x"), IDAT), "chunk"),
        (png(chunk(b"iTXt", b"k\x00\x00\x00\x00\x00v"), IDAT), "chunk"),
        (png(chunk(b"eXIf", b"MM\x00*"), IDAT), "chunk"),
        (png(IDAT, chunk(b"teXt", b"x")), "chunk"),  # any other chunk
        (png(tail=b"after the end"), "after IEND"),
        (png(tail=chunk(b"tEXt", b"k\x00v")), "after IEND"),
        (png(chunk(b"PLTE", b"\x00" * 3)), "no IDAT"),
        (png()[:-6], "truncated"),
        (png()[:-1] + b"\x00", "crc"),
        (e2e_proof.PNG_MAGIC + IDAT + chunk(b"IEND"), "IHDR"),
        (b"GIF89a", "signature"),
    ],
)  # fmt: skip
def test_png_check_walks_every_chunk(data, why):
    assert e2e_proof.png_problem(data) == why


def test_a_symlinked_verdict_file_is_never_read(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch)
    try:
        _t, _pr, wid = reviewed_pr(w)
        templates(w, tmp_path)
        e2e = press(w, wid).json()["task_id"]
        outside = tmp_path / "planted.json"
        import json

        outside.write_text(json.dumps(CONFIRMED))
        write_walk(w, e2e, None, two_shots())
        d = Path(w.task(e2e)["worktree"]) / e2e_proof.E2E_DIR
        (d / e2e_proof.VERDICT_FILE).symlink_to(outside)
        end_turn(w, e2e)
        c = card(w, wid)
        assert (c["state"], c["text"]) == ("blocked", "no verdict file")
        assert evidence_files(w) == []
    finally:
        w.stop()


def test_e2e_needs_a_reviewed_pr_and_the_watched_head(tmp_path, monkeypatch, pg):
    w = world(tmp_path, monkeypatch)
    try:
        t, _pr, wid = reviewed_pr(w)
        templates(w, tmp_path)
        # head moved on GitHub since the poll: refused, nothing written
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE pr_watches SET head_sha = ? WHERE id = ?", ("a" * 40, wid)
            )
        )
        before = counts(w)
        r = press(w, wid)
        assert r.status_code == 409 and "wait for the next poll" in r.json()["detail"]
        assert counts(w) == before
        # not reviewed: the task did not finish with this PR
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE composed_tasks SET finished_outcome = NULL WHERE task_id = ?",
                (t,),
            )
        )
        r = press(w, wid)
        assert r.status_code == 409 and "reviewers" in r.json()["detail"]
        assert counts(w) == before
        assert w.api("POST", "/api/pr-watches/pw_nope/e2e").status_code == 404
    finally:
        w.stop()
