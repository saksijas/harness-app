"""P5a Task 2: the markdown bucket list and its sync to the spare-quota backlog.

Ways it can fail, written before the code:
1. a second sync (or a restart) adds the same line again; duplicate lines make
   two items;
2. odd content (blank lines, nested bullets, prose, emoji, CRLF, tabs, a line
   over the cap) breaks the parse, is turned into items, or is rewritten;
3. a removed or operator-ticked line removes an item whose task already runs;
4. the tick on finish rewrites more than its one line, loses an edit made while
   the task ran, or never happens; a finished-but-unticked line is re-added;
5. unknown repo/persona tags create an item or silently vanish (no note);
6. the API and CLI disagree with the file.
"""

from switchboard.improve import bucket
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.m4s_security_harness import run_cli

ARTIFACT = "p5a_bucket"
FIRST = "- [ ] Fix the flaky login test"
LONG = "- [ ] " + "x" * 600


def items(w):
    return w.rows("SELECT id, prompt, repo, persona, task_id, finished_at FROM backlog "
                  "ORDER BY position")  # fmt: skip


def sync(w):
    return w.call(bucket.sync, w.core, w.config, bucket_file(w))


def bucket_file(w):
    return bucket.bucket_path(w.config)


def start(w, prompt):
    """What the spare-quota job does to the item with `prompt`."""
    from switchboard.jobs import backlog

    item = next(i for i in w.call(backlog.items, w.core) if i.prompt == prompt)
    task = w.call(w.core.create_task, prompt, item.repo, body=prompt)
    w.call(backlog.mark_started, w.core, item.id, task.id, "claude-a")
    return item.id, task.id


def test_bucket_list_sync(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        path = bucket_file(w)
        assert path.parent == w.state
        path.write_text(
            "# My bucket list\n\n"
            f"{FIRST}\n"
            "- [ ] Tidy the readme repo:app persona:builder\n"
            "  - [ ] nested bullet is ignored\n"
            "some prose\n"
            "- [ ] Add dark mode \U0001f319 to the settings page\r\n"
            f"{FIRST}\n"  # duplicate
            "-   [ ] not an item (bad spacing)\n"
            "- [x] Already done thing\n"
            f"{LONG}\n"
            "- [ ] Use a missing repo repo:nope\n"
            "- [ ] Ask a ghost persona:ghost\n"
        )
        before = path.read_text()
        r = sync(w)
        prompts = [i["prompt"] for i in items(w)]
        assert prompts == ["Fix the flaky login test", "Tidy the readme",
                           "Add dark mode \U0001f319 to the settings page"]  # fmt: skip
        assert len(r.refused) == 3 and r.unchanged == 0
        assert any("longer than" in n for n in r.refused)
        assert any("unknown repo nope" in n for n in r.refused)
        assert any("unknown persona ghost" in n for n in r.refused)
        assert path.read_text() == before, "sync must not rewrite the file"
        w.record("1 odd content: three items, three refusals, file untouched",
                 prompts=prompts, refused=r.refused,
                 repos=[i["repo"] for i in items(w)])  # fmt: skip

        again = sync(w)
        w.restart()
        again2 = sync(w)
        assert len(items(w)) == 3 and again.added == [] and again2.added == []
        assert again.unchanged == 3 == again2.unchanged
        w.record("2 idempotent across syncs and restart", items=len(items(w)),
                 unchanged=again2.unchanged)  # fmt: skip

        # a line removed / ticked while waiting removes the item; a running one stays
        _, task = start(w, "Fix the flaky login test")
        tidy = "Tidy the readme repo:app persona:builder"
        text = path.read_text().replace(f"- [ ] {tidy}", f"- [x] {tidy}")
        text = text.replace(FIRST + "\n", "")  # both copies of the running line go
        path.write_text(text)
        r = sync(w)
        left = [i["prompt"] for i in items(w)]
        dark = "Add dark mode \U0001f319 to the settings page"
        assert left == ["Fix the flaky login test", dark]
        assert len(r.removed) == 1
        row = items(w)[0]
        assert row["task_id"] == task and row["finished_at"] is None
        w.record("3 ticked waiting line removes its item; removed running line "
                 "leaves its task", left=left, removed=len(r.removed))

        # the line returns, and the file is edited while the task runs
        path.write_text(FIRST + "\n" + path.read_text() + "- [ ] A brand new idea\n")
        r = sync(w)
        assert r.unchanged == 2 and len(r.added) == 1 and len(items(w)) == 3
        text = path.read_text().replace("A brand new idea", "A brand new idea, edited")
        path.write_text(text)  # edited during the running task

        w.call(w.core.set_task_status, task, "done")
        w.tick(minutes=11)
        final = path.read_text()
        assert items(w)[0]["finished_at"] is not None
        ticked_line = FIRST.replace("[ ]", "[x]")
        assert ticked_line + "\n" in final
        assert "A brand new idea, edited" in final and "[x] Already done thing" in final
        pairs = zip(text.splitlines(), final.splitlines(), strict=True)
        changed = [a for a, b in pairs if a != b]
        assert changed == [FIRST]
        # the finished line is not added again; the edited idea replaces the old
        r = sync(w)
        assert len(r.added) == 1 and len(r.removed) == 1 and len(items(w)) == 3
        assert [i["prompt"] for i in items(w)].count("Fix the flaky login test") == 1
        w.record("4 tick on finish rewrites only that line, keeps the edit",
                 changed=changed, ticked=ticked_line in final)  # fmt: skip

        # API round trip
        got = w.api("GET", "/api/improve/bucket").json()
        assert got["text"] == final
        put = w.api("PUT", "/api/improve/bucket",
                    json={"text": final + "- [ ] From the dashboard\n"})  # fmt: skip
        assert put.status_code == 200, put.text
        body = put.json()
        assert len(body["added"]) == 1 and "From the dashboard" in path.read_text()
        assert w.api("PUT", "/api/improve/bucket", json={"text": "x" * 300_000}
                     ).status_code == 422  # fmt: skip
        w.record("5 API get/put writes the file then syncs", added=len(body["added"]),
                 refused=body["refused"], oversize_status=422)  # fmt: skip

        # CLI
        code, out, err = run_cli("improve", "bucket", "show", "--config", str(w.cfg))
        assert code == 0 and "From the dashboard" in out
        path.write_text(path.read_text() + "- [ ] Via the cli\n")
        code, out, err = run_cli("improve", "bucket", "sync", "--config", str(w.cfg))
        assert code == 0 and out.startswith("added 1,"), (out, err)
        assert "Via the cli" in [i["prompt"] for i in items(w)]
        w.record("6 CLI show and sync", sync_out=out.strip())
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
