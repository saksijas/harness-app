"""workspace Task 1, E2E `transcript-capture` (spec 2026-10-28-workspace-ui
§6): a manual run on the real daemon says a 40 KB markdown message, edits a
file, runs a command with 2 MB of output and is sent a message by the
operator; its `run_transcript` rows are checked and summarized in
`artifacts/workspace-transcript-capture.e2e.json`.

Failure modes, written before the code (AGENTS.md):
1. The message is cut or changed (text is never capped).
2. The edit's input is reduced to a path, as the timeline's summary is.
3. The command's output is stored whole, cut without the redaction-limit
   marker, or `body_bytes` is not its real 2 MB.
4. A token in the kept part of the output is stored; a token past the cut
   is stored at all, whole or in part.
5. The transcript leaks into `events` (Telegram, the Feed, the miner and the
   global SSE read them): a new kind, or an event carrying a body.
6. The operator's message keeps its `[operator] ` prefix, or has no source.
7. `seq` is not 1..n in the order things happened.
8. A step run's prompt is not its first row (a `user` row of source `step`,
   the text its `run.step_prompt` event holds).
"""

import json

from tests.e2e.m4_harness import kind_step, open_run
from tests.e2e.ws_harness import WSWorld

ARTIFACT = "workspace-transcript-capture"
MARKER = "bytes past the 256 KB redaction limit were not kept]"
OUTPUT_BYTES = 2_000_000
REDACT_CAP_BYTES = 256 * 1024
REDACT_CAP_CHARS = REDACT_CAP_BYTES  # the output is ASCII
# The event kinds a manual run wrote before the transcript (spec §1).
TODAYS_KINDS = {
    "run.account_chosen",
    "run.created",
    "run.status",
    "run.started",
    "run.session",
    "run.message",
    "run.tool",
    "run.runtime.tool_result",
    "run.turn_source",
}


def _fx(*parts: str) -> str:
    """A secret-shaped string built at runtime (the push scan refuses
    literals)."""
    return "".join(parts)


EARLY = _fx("gh", "p_", "E" * 36)
LATE = _fx("gh", "p_", "L" * 36)


def _recap() -> str:
    """About 40 KB of markdown with headings, a list and a box diagram."""
    parts = ["# Recap\n", "┌──────┐\n│ core │\n└──────┘\n"]
    i = 0
    while sum(len(p) for p in parts) < 40_000:
        i += 1
        parts.append(f"\n## Part {i}\n\n- item {i}: `src/x.py:{i}` done\n")
    return "".join(parts)


def _output() -> str:
    """2 MB of command output (12-byte lines): a token at about 100 KB, inside
    the kept part, and another at about 1.5 MB, past the cut."""
    lines = [f"out {n:07d}\n" for n in range(OUTPUT_BYTES // 12 - 10)]
    lines[8_000] = f"export GITHUB_TOKEN={EARLY}\n"
    lines[125_000] = f"leak {LATE}\n"
    text = "".join(lines)
    return text + "x" * (OUTPUT_BYTES - len(text) - 1) + "\n"


def test_transcript_capture(tmp_path, monkeypatch):
    recap, output = _recap(), _output()
    assert len(output.encode()) == OUTPUT_BYTES
    assert EARLY in output[:REDACT_CAP_CHARS] and LATE in output[REDACT_CAP_CHARS:]
    edit = {
        "file_path": "src/app.py",
        "old_string": "def a():\n    return 1\n",
        "new_string": "def a():\n    return 2\n",
    }
    w = WSWorld(tmp_path, monkeypatch)
    w.start()
    try:
        run = w.manual_run("Capture a transcript")
        fake = w.fake_of(run)
        w.call(fake.say, run["id"], recap)
        w.call(fake.open_tool, run["id"], "tu_edit", "Edit", edit)
        w.call(fake.close_tool, run["id"], "tu_edit", is_error=False, content="ok")
        w.call(fake.open_tool, run["id"], "tu_cmd", "Bash", {"command": "make"})
        w.call(fake.close_tool, run["id"], "tu_cmd", is_error=True, content=output)
        r = w.api("POST", f"/api/runs/{run['id']}/send", json={"text": "why?"})
        assert r.status_code == 200, r.text
        rows = w.transcript_rows(run["id"])
        events = w.run_events(run["id"])
        kind_step(w)  # a workflow step run (the test kind's review_pr)
        _, brun = open_run(w, "review_pr", set())
        step_rows = w.transcript_rows(brun["id"])
        prompts = w.rows(
            "SELECT json_extract(data_json, '$.text') AS text FROM events"
            " WHERE subject_type = 'run' AND subject_id = ?"
            " AND kind = 'run.step_prompt' ORDER BY id",
            brun["id"],
        )
    finally:
        w.stop()

    message, edit_use, edit_result, cmd_use, cmd_result, sent = rows
    assert [r["seq"] for r in rows] == list(range(1, 7))
    # 1, 2
    assert message["kind"] == "assistant" and message["body"] == recap
    assert edit_use["kind"] == "tool_use" and edit_use["tool"] == "Edit"
    assert json.loads(edit_use["body"]) == edit
    # 3, 4
    body = cmd_result["body"]
    assert cmd_result["body_bytes"] == OUTPUT_BYTES
    assert body.endswith(MARKER)
    assert EARLY not in body and LATE not in body
    assert "export GITHUB_TOKEN=***" in body
    assert "L" * 8 not in body and "leak" not in body
    kept = len(body.encode())
    # 5
    kinds = [e["kind"] for e in events]
    assert set(kinds) <= TODAYS_KINDS, set(kinds) - TODAYS_KINDS
    # run.message carries the agent's text whole, as it always has; nothing
    # else carries a body
    assert max(e["size"] for e in events if e["kind"] != "run.message") < 1000
    # 6
    assert (sent["kind"], sent["source"], sent["body"]) == ("user", "operator", "why?")

    # 8
    first = step_rows[0]
    assert (first["seq"], first["kind"], first["source"]) == (1, "user", "step")
    assert first["body"] == prompts[0]["text"]

    w.record(
        "1 a turn is captured",
        rows=[
            {
                "seq": r["seq"],
                "kind": r["kind"],
                "source": r["source"],
                "tool": r["tool"],
                "tool_id": r["tool_id"],
                "is_error": r["is_error"],
                "body_bytes": r["body_bytes"],
                "stored_bytes": len(r["body"].encode()),
            }
            for r in rows
        ],
        message_whole=message["body"] == recap,
        edit_input_whole=json.loads(edit_use["body"]) == edit,
        edit_result=edit_result["body"],
        command_input=cmd_use["body"],
        output_kept_under_cap=kept < REDACT_CAP_BYTES + 100,
        output_tail=body.rsplit("\n", 1)[-1],
        early_token_redacted="export GITHUB_TOKEN=***" in body,
        late_token_absent=LATE not in body,
        event_kinds=sorted(set(kinds)),
    )
    w.record(
        "2 a step run's prompt is its first row",
        first={"seq": first["seq"], "kind": first["kind"], "source": first["source"]},
        is_the_step_prompt=first["body"] == prompts[0]["text"],
    )
    w.write_artifact(ARTIFACT)
