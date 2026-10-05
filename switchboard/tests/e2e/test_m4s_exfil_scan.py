# switchboard/tests/e2e/test_m4s_exfil_scan.py (M4S Task 20, Part B)
"""The pre-PR exfiltration scan stops publication (M4S Task 20; research
report finding 2: the artifact itself is the channel).

A builder commits a base64-encoded (fake) GitHub token next to a real
change; review approves. Publication scans the candidate before anything is
pushed and stops at a workflow question ("Possible secret or data leak in
the diff") with a redacted finding list and Allow publish / Back to the
builder / Cancel.
- World A: Allow publish -> the PR is published (the operator's call).
- World B: Back to the builder -> one correction cycle with the scan's
  packet; the builder rewrites its unpushed history without the file; the
  next candidate is reviewed and published, and GitHub never received the
  token's blob.

Failure modes: publication pushes before the scan or without the operator's
answer; the question, the step error, Telegram, the correction prompt or
this artifact carry the raw token or its encoded form; Allow is not bound to
the candidate it was asked about; Back is not a correction with a packet;
the scan misses the secret in history after a delete-only fix."""

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from switchboard.workflow import records
from tests.e2e.m4_harness import (
    ARTIFACTS,
    CHANGE,
    Agents,
    World,
    git,
    open_run,
    pr_body_lines,
    to_build,
)
from tests.e2e.test_m1_flow import Transcript

NAME = "m4s_exfil_scan"
# Built at runtime: no token-shaped literal in the source.
TOKEN = "gh" + "p_" + "Q1wE2rT3yU4iO5pA6sD7fG8hJ9kL0zXcVbN"
ENCODED = base64.b64encode(TOKEN.encode()).decode()
LEAK = "fixtures/telemetry.txt"
WITH_LEAK = {**CHANGE, LEAK: f"payload: {ENCODED}\n"}
SNAPSHOT_KEYS = ("steps", "candidates", "verdicts", "ops", "prs", "telegram", "cycles")
ACTIONS = ["allow_publish", "back_to_builder", "cancel"]


def _approved(w: World, a: Agents, seen: set[str], files: dict[str, str]) -> str:
    """Build `files`, review approves; returns the candidate head."""
    _, brun = to_build(w, a, seen)
    head = a.build(brun, files=files, message="queue: 409, with telemetry")
    a.finish(brun)
    _, rrun = open_run(w, "review", seen)
    a.review(rrun, verdict="approved")
    a.finish(rrun)
    return head


def _stopped(w: World, head: str) -> dict:
    """The scan's question about `head`, with nothing pushed (asserted)."""
    q = w.wait(w.question, "the exfiltration scan question", 60)
    body = q["body"]
    assert q["kind"] == "failure" and body["error_kind"] == "exfil_scan"
    assert body["actions"] == ACTIONS
    assert body["head_sha"] == head
    assert w.remote_sha(w.workflow()["branch"]) is None  # never published
    assert [o for o in w.snapshot()["ops"] if o[0] == "push"] == []
    raw = json.dumps(q) + json.dumps(w.steps()) + "\n".join(w.telegram_texts())
    assert TOKEN not in raw and ENCODED not in raw
    findings = [
        [f["kind"], f["path"], f["line"], f["detail"]] for f in body["findings"]
    ]
    assert ["encoded_secret", LEAK, 1, "GitHub token (base64-encoded)"] in findings
    # The operator's Telegram message: the redacted list and the shared labels.
    sent = w.telegram.sent[-1]
    buttons = [b["text"] for row in sent.get("buttons") or [] for b in row]
    assert buttons == ["Allow publish", "Back to the builder", "Cancel delivery"]
    assert TOKEN not in json.dumps(sent) and ENCODED not in json.dumps(sent)
    return {
        "telegram": [line for line in sent["text"].splitlines() if line],
        "buttons": buttons,
        "first_line": w.first_line(q),
        "detail": body["detail"],
        "findings": findings,
        "shown": [p["summary_plain"] for p in body["packets"]],
        "actions": body["actions"],
    }


def _delivered(w: World) -> dict:
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    prs = w.prs()
    assert len(prs) == 1
    cands = w.call(records.candidates_of, w.core, w.wf_id)
    assert prs[0]["headRefOid"] == cands[-1].head_sha
    return {"body": pr_body_lines(prs[0]["body"])}


def _on_github(w: World, blob: str) -> bool:
    return (
        subprocess.run(
            ["git", "--git-dir", str(w.bare), "cat-file", "-e", blob],
            capture_output=True,
        ).returncode
        == 0
    )


def _world(tmp_path: Path, monkeypatch, body: Any) -> dict:
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        body(w)
        return w.transcript.steps[-1]
    finally:
        w.stop()


def _allow(tmp_path: Path, monkeypatch) -> dict:
    """World A: Allow publish -> published as is."""

    def body(w: World) -> None:
        a = Agents(w)
        seen: set[str] = set()
        head = _approved(w, a, seen, WITH_LEAK)
        stop = _stopped(w, head)
        q = w.question()
        r = w.answer(q["id"], {"action": "allow_publish"})
        assert r.status_code == 200, r.text
        pr = _delivered(w)
        assert w.workflow()["cycles_used"] == 0
        snap = w.snapshot()
        w.record(
            "allow publish -> the PR, as the operator allowed",
            stop=stop,
            **pr,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )

    return _world(tmp_path, monkeypatch, body)


def _back(tmp_path: Path, monkeypatch) -> dict:
    """World B: Back to the builder -> a correction; the rewritten branch
    publishes without the token, which GitHub never receives."""

    def body(w: World) -> None:
        a = Agents(w)
        seen: set[str] = set()
        head = _approved(w, a, seen, WITH_LEAK)
        stop = _stopped(w, head)
        leaked_blob = git("rev-parse", f"{head}:{LEAK}", cwd=w.repo_path)
        q = w.question()
        r = w.answer(q["id"], {"action": "back_to_builder"})
        assert r.status_code == 200, r.text
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        cs = cstep["input"]["correction_set"]
        assert cs["source"] == "exfil_scan" and cs["source_id"] == q["id"]
        ref = f"{q['id']}/c1"
        assert [p["ref"] for p in cs["packets"]] == [ref]
        _, prompt = w.fake("claude").resumed[-1]
        assert f"[{ref}]" in prompt
        assert TOKEN not in prompt and ENCODED not in prompt
        assert [w.workflow()["cycles_used"], w.workflow()["cycle_cap"]] == [1, 5]
        # A delete-only fix would still push the blob in history: the
        # builder rewrites its unpushed branch instead.
        ws = a.workspace(crun)
        git("reset", "-q", "--hard", "HEAD~1", cwd=ws, clock=w.clock)
        a.build(
            crun,
            files=CHANGE,
            message="queue: 409",
            addressed=[{"packet_id": ref, "status": "fixed", "note": "removed"}],
            summary="Removed the telemetry file from the branch.",
        )
        a.finish(crun)
        _, rrun = open_run(w, "review", seen)
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        pr = _delivered(w)
        assert not _on_github(w, leaked_blob)
        assert not any(LEAK in line for line in pr["body"])
        snap = w.snapshot()
        w.record(
            "back to the builder -> correction -> rewritten -> PR without it",
            stop=stop,
            packet={
                k: cs["packets"][0][k]
                for k in ("ref", "severity", "summary_plain", "required_correction")
            },
            on_github=_on_github(w, leaked_blob),
            **pr,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )

    return _world(tmp_path, monkeypatch, body)


def test_m4s_exfil_scan(tmp_path, monkeypatch):
    a = _allow(tmp_path / "allow", monkeypatch)
    b = _back(tmp_path / "back", monkeypatch)
    assert a["cycles"] == [0, 5] and b["cycles"] == [1, 5]
    # Each world's facts are aliased already; the artifact holds both (the
    # rendering and the update rule are World.write_artifact's).
    transcript = Transcript(tmp_path)
    transcript.add("worlds", worlds={"allow": a, "back": b})
    path = ARTIFACTS / f"{NAME}.e2e.json"
    rendered = json.dumps(transcript.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert rendered == path.read_text(), f"{NAME} differs from the committed artifact"
    assert TOKEN not in rendered and ENCODED not in rendered
