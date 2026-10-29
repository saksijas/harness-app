"""workspace Task 1: the per-run transcript (spec 2026-10-28-workspace-ui
§2.1): `run_transcript` rows written from the runtime callbacks, with every
tool string through the capped `activity.redact`.

Failure modes, written before the code (AGENTS.md):
1. A tool input or result keeps a credential: a token inside a nested
   string, or a value under a secret-named key (`{"password": "..."}`),
   which per-string redaction alone never sees.
2. A tool string past REDACT_CAP is stored raw past the cap, or loses the
   redaction marker; `body_bytes` is the stored size, not the original.
3. A body of many strings, each under the cap, passes 1 MiB: the whole
   stored body is not cut, or is cut without its own marker, or the cut
   breaks a UTF-8 character.
4. What the agent says is cut, or changed by redaction (the plan keeps text
   whole, as `run.message` does).
5. Non-string values (numbers, booleans, None) are changed or dropped, or a
   lone surrogate from a runtime makes the insert raise.
6. `seq` is not per run, does not start at 1, or repeats.
7. A `kind` outside the CHECK set is stored.
8. A tool result does not name its tool (the UI pairs it with its call), or
   names another run's tool with the same id.
9. A writer that fails raises into the agent's stream; a closed run gets
   rows.
10. `send` stores its `[source] ` prefix in the body instead of `source`; the
    step prompt is not a `user` row of source `step`.
11. Retention: a closed task's rows outlive `transcript_keep_days`, an open
    task's rows (or a recently closed one's) are deleted, or another run's
    rows go with them.
12. A result of a Claude tool keeps an image's base64 data, or loses its
    text blocks.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from switchboard.activity import REDACT_CAP
from switchboard.core import transcript
from switchboard.core.transcript import TRANSCRIPT_BODY_CAP

MiB = 1024 * 1024


def _fx(*parts: str) -> str:
    """A secret-shaped string built at runtime (the push scan refuses
    literals), as test_activity.py does."""
    return "".join(parts)


TOKEN = _fx("gh", "p_", "Z" * 36)


# --- 1, 2, 3, 5: tool bodies --------------------------------------------------


def test_every_string_of_a_tool_input_is_redacted_and_values_are_kept():
    body = transcript.tool_body(
        {
            "command": f"git push https://x:{TOKEN}@github.com/o/r",
            "nested": [{"note": f"token {TOKEN} here"}, 3, True, None],
            "timeout": 120,
        }
    )
    assert TOKEN not in body.text
    got = json.loads(body.text)
    assert got["timeout"] == 120
    assert got["nested"][1:] == [3, True, None]
    assert "here" in got["nested"][0]["note"]


@pytest.mark.parametrize("key", ["password", "api_key", "Auth", "client_secret"])
def test_a_value_under_a_secret_named_key_is_hidden(key):
    body = transcript.tool_body({"arguments": {key: "hunter2 two words"}})
    assert "hunter2" not in body.text
    assert "words" not in body.text


def test_edit_content_is_kept_whole_under_the_cap():
    old, new = "def a():\n    return 1\n" * 50, "def a():\n    return 2\n" * 50
    body = transcript.tool_body(
        {"file_path": "src/a.py", "old_string": old, "new_string": new}
    )
    got = json.loads(body.text)
    assert (got["old_string"], got["new_string"]) == (old, new)
    assert body.size == len(body.text.encode())


def test_a_string_past_the_redaction_cap_is_cut_with_its_marker():
    late = _fx("sk", "-", "Q" * 40)
    output = ("line of output\n" * (3 * MiB // 15)) + f"leak {late}\n"
    body = transcript.tool_body(output)
    assert body.size == len(output.encode())
    assert late not in body.text
    assert "bytes past the 256 KB redaction limit were not kept" in body.text
    assert len(body.text.encode()) < REDACT_CAP + 200


def test_a_plain_string_result_is_stored_as_text_not_json():
    assert transcript.tool_body("ok\n").text == "ok\n"


def test_a_body_of_many_strings_is_cut_at_one_mebibyte():
    chunk = "é" * (100 * 1024)  # 200 KiB of two-byte characters, under the cap
    body = transcript.tool_body({f"s{i}": chunk for i in range(8)})
    assert body.size > TRANSCRIPT_BODY_CAP
    head, marker = body.text.rsplit("\n", 1)
    assert len(head.encode()) <= TRANSCRIPT_BODY_CAP
    assert marker.startswith("[switchboard: ")
    assert "past the 1 MB transcript limit were not kept]" in marker
    dropped = int(marker.split()[1])
    assert dropped == body.size - len(head.encode())
    body.text.encode()  # never broken UTF-8


def test_a_lone_surrogate_is_stored_replaced(core):
    run_id = _run(core)
    body = transcript.tool_body({"x": "a\udc80b"})
    transcript.append(core, run_id, "tool_use", body, tool="Bash", tool_id="t1")
    [row] = transcript.entries(core, run_id)
    assert "\udc80" not in row["body"]


# --- 4: text --------------------------------------------------------------------


def test_text_is_kept_whole_and_unredacted():
    text = ("# Recap\n\n" + "word " * 20_000) + TOKEN  # 100 KB of markdown
    body = transcript.text_body(text)
    assert body.text == text
    assert body.size == len(text.encode())


# --- 6, 7, 8: rows -------------------------------------------------------------


def _run(core, title: str = "t") -> str:
    task = core.create_task(title, "app")
    return core.create_run(task.id, "claude", "build", "a", "/w", "b").id


def test_seq_is_per_run_from_one(core):
    one, two = _run(core, "one"), _run(core, "two")
    for run_id in (one, two, one):
        transcript.append(core, run_id, "assistant", transcript.text_body("hi"))
    assert [r["seq"] for r in transcript.entries(core, one)] == [1, 2]
    assert [r["seq"] for r in transcript.entries(core, two)] == [1]


def test_a_kind_outside_the_set_is_refused(core):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        transcript.append(core, _run(core), "thought", transcript.text_body("x"))


def test_a_result_names_the_tool_of_its_own_runs_call(core):
    one, two = _run(core, "one"), _run(core, "two")
    transcript.append(
        core, two, "tool_use", transcript.tool_body({}), tool="Read", tool_id="t1"
    )
    transcript.append(
        core, one, "tool_use", transcript.tool_body({}), tool="Bash", tool_id="t1"
    )
    transcript.append(
        core, one, "tool_result", transcript.tool_body("x"), tool_id="t1",
        is_error=True,
    )  # fmt: skip
    transcript.append(
        core, one, "tool_result", transcript.tool_body("y"), tool_id="never",
        is_error=False,
    )  # fmt: skip
    rows = transcript.entries(core, one)
    assert [(r["kind"], r["tool"], r["is_error"]) for r in rows] == [
        ("tool_use", "Bash", None),
        ("tool_result", "Bash", 1),
        ("tool_result", None, 0),
    ]


# --- 11: retention -------------------------------------------------------------


def test_prune_drops_only_closed_tasks_past_their_keep_days(core):
    old, recent, open_ = _run(core, "old"), _run(core, "recent"), _run(core, "open")
    for run_id in (old, recent, open_):
        transcript.append(core, run_id, "assistant", transcript.text_body("x"))
    runs = {r: core.get_run(r) for r in (old, recent, open_)}
    start = datetime.fromisoformat(core.now())
    core.clock = lambda: start
    core.set_task_status(runs[old].task_id, "done")
    core.clock = lambda: start + timedelta(days=20)
    core.set_task_status(runs[recent].task_id, "cancelled")
    pruned = transcript.prune(core, start + timedelta(days=31) - timedelta(days=30))
    assert pruned == 1
    assert transcript.entries(core, old) == []
    assert len(transcript.entries(core, recent)) == 1
    assert len(transcript.entries(core, open_)) == 1


# --- 9, 10: the RunManager writers ---------------------------------------------


async def _manual(harness):
    task = harness.core.create_task("t", "app")
    run = await harness.manager.start_task(task.id)
    assert run is not None
    return run


def _rows(harness, run_id):
    return [
        (r["kind"], r["source"], r["tool"], r["body"])
        for r in transcript.entries(harness.core, run_id)
    ]


async def test_the_writers_record_a_turn(harness):
    run = await _manual(harness)
    fake = harness.fake
    await fake.say(run.id, "Reading the file.")
    await fake.open_tool(run.id, "tu1", "Read", {"file_path": "a.py"})
    await fake.close_tool(run.id, "tu1", is_error=False, content="1\tprint()\n")
    await harness.manager.send(run.id, "also check b.py")
    await harness.manager.send(run.id, "go on", source="orchestrator")
    assert _rows(harness, run.id) == [
        ("assistant", None, None, "Reading the file."),
        ("tool_use", None, "Read", '{"file_path": "a.py"}'),
        ("tool_result", None, "Read", "1\tprint()\n"),
        ("user", "operator", None, "also check b.py"),
        ("user", "orchestrator", None, "go on"),
    ]
    # run.message keeps its prefix for the old readers
    texts = [
        e["text"]
        for e in harness.core.events_for("run", run.id)
        if e["kind"] == "run.message"
    ]
    assert "[operator] also check b.py" in texts


async def test_a_closed_run_gets_no_rows(harness):
    run = await _manual(harness)
    await harness.manager.stop(run.id)
    await harness.manager.message(run.id, "late")
    await harness.manager.tool_use(run.id, "Bash", {"command": "ls"}, tool_id="x")
    await harness.manager.tool_result(run.id, "x", "out", False)
    assert transcript.entries(harness.core, run.id) == []


async def test_a_failing_writer_never_raises_into_the_stream(harness, monkeypatch):
    run = await _manual(harness)

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(transcript, "append", broken)
    await harness.fake.say(run.id, "still here")
    await harness.fake.open_tool(run.id, "tu1", "Bash", {"command": "ls"})
    await harness.fake.close_tool(run.id, "tu1", is_error=False, content="out")
    await harness.manager.send(run.id, "hello")
    kinds = [e["kind"] for e in harness.core.events_for("run", run.id)]
    assert kinds.count("run.message") == 2
    assert "run.tool" in kinds


async def test_a_tool_result_is_never_an_event(harness):
    run = await _manual(harness)
    before = len(harness.core.events_for("run", run.id))
    await harness.manager.tool_result(run.id, "x", "big output " * 1000, False)
    assert len(harness.core.events_for("run", run.id)) == before


def test_prune_cutoff_is_timezone_aware(core):
    # prune takes the same aware datetimes the daemon's jobs pass
    assert transcript.prune(core, datetime.now(UTC)) == 0


async def test_the_workspace_sweep_prunes_past_the_settings_keep_days(core):
    from types import SimpleNamespace

    from switchboard.config import Settings
    from switchboard.core import workspace_sweep

    run_id = _run(core)
    transcript.append(core, run_id, "assistant", transcript.text_body("x"))
    start = datetime.fromisoformat(core.now())
    core.clock = lambda: start
    core.set_task_status(core.get_run(run_id).task_id, "done")
    settings = Settings(db_path="/x/db", worktree_root="/x/w", tailscale_login="me")
    assert settings.transcript_keep_days == 30
    lifecycle = SimpleNamespace(config=SimpleNamespace(settings=settings))
    sweep = workspace_sweep.sweep_closed_workspaces
    await sweep(core, lifecycle, start + timedelta(days=29))
    assert len(transcript.entries(core, run_id)) == 1
    await sweep(core, lifecycle, start + timedelta(days=31))
    assert transcript.entries(core, run_id) == []
