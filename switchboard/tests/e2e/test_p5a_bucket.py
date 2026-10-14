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

import pytest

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


def rd(path):
    return path.read_bytes().decode()  # no newline translation


def wr(path, text):
    path.write_bytes(text.encode())


def _fp(text):
    return bucket.parse(f"- [ ] {text.removeprefix('- [ ] ')}\n")[0].fingerprint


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
        wr(path, 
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
        before = path.read_bytes()
        r = sync(w)
        prompts = [i["prompt"] for i in items(w)]
        assert prompts == ["Fix the flaky login test", "Tidy the readme",
                           "Add dark mode \U0001f319 to the settings page"]  # fmt: skip
        assert len(r.refused) == 3 and r.unchanged == 0
        assert any("longer than" in n for n in r.refused)
        assert any("unknown repo nope" in n for n in r.refused)
        assert any("unknown persona ghost" in n for n in r.refused)
        assert path.read_bytes() == before, "sync must not rewrite the file"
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
        text = rd(path).replace(f"- [ ] {tidy}", f"- [x] {tidy}")
        text = text.replace(FIRST + "\n", "")  # both copies of the running line go
        wr(path, text)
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
        wr(path, FIRST + "\n" + rd(path) + "- [ ] A brand new idea\n")
        r = sync(w)
        assert r.unchanged == 2 and len(r.added) == 1 and len(items(w)) == 3
        text = rd(path).replace("A brand new idea", "A brand new idea, edited")
        wr(path, text)  # edited during the running task

        w.call(w.core.set_task_status, task, "done")
        w.tick(minutes=11)
        final = rd(path)
        assert items(w)[0]["finished_at"] is not None
        ticked_line = FIRST.replace("[ ]", "[x]")
        assert ticked_line + "\n" in final
        assert "A brand new idea, edited" in final and "[x] Already done thing" in final
        pairs = zip(text.splitlines(), final.splitlines(), strict=True)
        changed = [a for a, b in pairs if a != b]
        assert b"settings page\r\n" in path.read_bytes(), "CRLF must survive"
        assert changed == [FIRST]
        # the finished line is not added again; the edited idea replaces the old
        r = sync(w)
        assert len(r.added) == 1 and len(r.removed) == 1 and len(items(w)) == 3
        assert [i["prompt"] for i in items(w)].count("Fix the flaky login test") == 1
        w.record("4 tick on finish rewrites only that line, keeps the edit",
                 changed=changed, ticked=ticked_line in final)  # fmt: skip

        # API round trip: GET gives an etag, PUT must send it
        got = w.api("GET", "/api/improve/bucket").json()
        assert got["text"] == final and got["etag"] == bucket.etag(final)
        put = w.api("PUT", "/api/improve/bucket",
                    json={"text": final + "- [ ] From the dashboard\n",
                          "etag": got["etag"]})  # fmt: skip
        assert put.status_code == 200, put.text
        body = put.json()
        assert len(body["added"]) == 1 and "From the dashboard" in rd(path)
        # a stale save (old etag) is refused and the file is untouched
        stale = w.api("PUT", "/api/improve/bucket",
                      json={"text": "- [ ] stale\n", "etag": got["etag"]})  # fmt: skip
        assert stale.status_code == 409
        why = "the bucket list changed since you opened it"
        assert stale.json()["detail"] == why
        assert "stale" not in rd(path)
        fresh = w.api("GET", "/api/improve/bucket").json()["etag"]
        # 4-byte emoji: 100k characters but 400k bytes
        big = w.api("PUT", "/api/improve/bucket",
                    json={"text": "\U0001f319" * 100_000, "etag": fresh})  # fmt: skip
        assert big.status_code == 422
        w.record("5 API get/put writes the file then syncs; stale etag is 409; "
                 "size is in bytes", added=len(body["added"]),
                 refused=body["refused"], stale_status=409,
                 oversize_status=422)  # fmt: skip

        # a finished item is spent: a re-opened identical line is not re-run
        before_ids = [i["id"] for i in items(w)]
        wr(path, rd(path).replace(ticked_line, FIRST))
        r = sync(w)
        assert r.added == [] and [i["id"] for i in items(w)] == before_ids
        assert w.call(w.core.get_kv, bucket.DONE + _fp(FIRST)) is not None
        # delete the line, and the text may be added afresh later
        wr(path, rd(path).replace(FIRST + "\n", ""))
        sync(w)
        assert w.call(w.core.get_kv, bucket.DONE + _fp(FIRST)) is None
        wr(path, rd(path) + FIRST + "\n")
        assert len(sync(w).added) == 1
        w.record("5b spent line is not re-run; deleted then retyped it is",
                 reopened_added=0, retyped_added=1)  # fmt: skip

        # CLI
        code, out, err = run_cli("improve", "bucket", "show", "--config", str(w.cfg))
        assert code == 0 and "From the dashboard" in out
        wr(path, rd(path) + "- [ ] Via the cli\n")
        code, out, err = run_cli("improve", "bucket", "sync", "--config", str(w.cfg))
        assert code == 0 and out.startswith("added 1,"), (out, err)
        assert "Via the cli" in [i["prompt"] for i in items(w)]
        w.record("6 CLI show and sync", sync_out=out.strip())

        # a fault after the insert: nothing half-written, then exactly once
        wr(path, rd(path) + "- [ ] Survive a crash\n")
        count = len(items(w))
        real = bucket._map_tx
        boom = RuntimeError("boom")

        def broken(*a, **k):
            raise boom

        bucket._map_tx = broken
        try:
            with pytest.raises(RuntimeError):
                sync(w)
        finally:
            bucket._map_tx = real
        assert len(items(w)) == count
        assert w.call(w.core.get_kv, bucket.KEY + _fp("Survive a crash")) is None
        assert len(sync(w).added) == 1 and len(items(w)) == count + 1
        assert sync(w).added == []
        w.record("7 fault after insert: nothing half-written, then once",
                 after_fault=count, after_retry=len(items(w)))  # fmt: skip

        # the save retries when an editor that ignores the lock replaced it
        calls = []

        def change(text):
            calls.append(1)
            if len(calls) == 1:
                wr(path, text + "- [ ] saved by an editor\n")
            return text.replace("Via the cli", "Via the CLI")

        assert bucket.modify(path, change) is True and len(calls) == 2
        final2 = rd(path)
        assert "saved by an editor" in final2 and "Via the CLI" in final2
        w.record("8 a concurrent save is kept (re-read and retried)",
                 attempts=len(calls))  # fmt: skip

        # leftover temp files are cleaned; 205 new lines add 200 with a note
        (w.state / ".bucket-crash").write_text("half")
        bucket.cleanup_temp(path)
        assert not list(w.state.glob(".bucket-*"))
        wr(path, rd(path) + "".join(
            f"- [ ] bulk {n}\n" for n in range(205)))  # fmt: skip
        r = sync(w)
        capped = [n for n in r.refused if "items per sync" in n]
        assert len(r.added) == bucket.MAX_ADDED and len(capped) == 6
        second = sync(w)
        assert len(second.added) == 6 and sync(w).added == []
        w.record("9 temp files cleaned; at most 200 items per sync",
                 added=bucket.MAX_ADDED, noted=len(capped))  # fmt: skip
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
