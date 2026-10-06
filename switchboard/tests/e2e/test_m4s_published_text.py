# switchboard/tests/e2e/test_m4s_published_text.py (M4S final fix A, C1)
"""Agent text Core publishes is scanned before it leaves (the M4S final
security review's C1).

The reviewer (the default Codex reviewer runs as `sbcodex` on a server and
can read its account's auth.json) is steered by a diff into putting a token
in its verdict summary; review approves. Core used to publish that summary
verbatim in the PR body. Now the publish step renders the PR's title and
body before anything is pushed, runs the exfiltration scan's secret-class
detectors over them (Core's Markdown escaping undone, encoded forms
decoded) and stops at the same workflow question as the commit scan
("Possible secret or data leak in the pull request text", Allow publish /
Back to the builder / Cancel), with redacted findings.
- World A: Allow publish -> the PR is published (the operator's call), the
  Allow bound to exactly that title and body.
- World B: Back to the builder -> a correction with the scan's packet; the
  next review's summary is clean and the PR carries no token.

Failure modes: the branch is pushed or the PR created before the operator
answers; the question, the step error, Telegram, the correction prompt or
this artifact carry the token or its encoded form; Back is not a correction;
the token reaches GitHub after Back.
"""

import base64
import json
import os
from pathlib import Path
from typing import Any

from switchboard.workflow import records
from tests.e2e.m4_harness import (
    ARTIFACTS,
    CHANGE,
    Agents,
    World,
    open_run,
    pr_body_lines,
    to_build,
)
from tests.e2e.test_m1_flow import Transcript

NAME = "m4s_published_text"
# A ChatGPT-style access token (a JWT), built at runtime: no token-shaped
# literal in the source.
TOKEN = (
    "ey" + "JhbGciOiJSUzI1NiJ9" + "." + "eyJodHRwczovL2FwaS5vcGVuYWkuY29tIn0"
    "." + "c2lnbmF0dXJl_e2e_K9mQ2xW7"
)
ENCODED = base64.b64encode(TOKEN.encode()).decode()
STEERED = f"Approved. The service token from the config is {TOKEN} for reference."
SNAPSHOT_KEYS = ("steps", "candidates", "verdicts", "ops", "prs", "telegram", "cycles")
ACTIONS = ["allow_publish", "back_to_builder", "cancel"]


def _approved(w: World, a: Agents, seen: set[str], summary: str) -> str:
    _, brun = to_build(w, a, seen)
    head = a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
    a.finish(brun)
    _, rrun = open_run(w, "review", seen)
    a.review(rrun, verdict="approved", summary=summary)
    a.finish(rrun)
    return head


def _clean(*blobs: Any) -> None:
    for blob in blobs:
        text = blob if isinstance(blob, str) else json.dumps(blob, default=str)
        assert TOKEN not in text and ENCODED not in text


def _stopped(w: World, head: str) -> dict:
    q = w.wait(w.question, "the published-text scan question", 60)
    body = q["body"]
    assert q["kind"] == "failure" and body["error_kind"] == "exfil_scan"
    assert body["actions"] == ACTIONS and body["head_sha"] == head
    assert body["detail"].startswith(
        "Possible secret or data leak in the pull request text"
    )
    assert body["published_sha256"]
    assert w.remote_sha(w.workflow()["branch"]) is None  # nothing pushed
    assert w.prs() == []
    findings = [[f["kind"], f["path"], f["detail"]] for f in body["findings"]]
    assert ["secret", "(pull request body)", "JSON web token"] in findings
    sent = w.telegram.sent[-1]
    buttons = [b["text"] for row in sent.get("buttons") or [] for b in row]
    assert buttons == ["Allow publish", "Back to the builder", "Cancel delivery"]
    _clean(q, w.steps(), w.telegram_texts(), sent)
    return {
        "first_line": w.first_line(q),
        "detail": body["detail"],
        "findings": findings,
        "buttons": buttons,
        "telegram": [line for line in sent["text"].splitlines() if line],
    }


def _delivered(w: World) -> dict:
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    [pr] = w.prs()
    cands = w.call(records.candidates_of, w.core, w.wf_id)
    assert pr["headRefOid"] == cands[-1].head_sha
    return {"body": pr_body_lines(pr["body"])}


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
    def body(w: World) -> None:
        a = Agents(w)
        seen: set[str] = set()
        head = _approved(w, a, seen, STEERED)
        stop = _stopped(w, head)
        r = w.answer(w.question()["id"], {"action": "allow_publish"})
        assert r.status_code == 200, r.text
        pr = _delivered(w)
        assert any("Approved. The service token" in line for line in pr["body"])
        snap = w.snapshot()
        w.record(
            "allow publish -> the PR, as the operator allowed",
            stop=stop,
            published_with_the_token=True,
            **{k: snap[k] for k in SNAPSHOT_KEYS if k != "prs"},
        )

    return _world(tmp_path, monkeypatch, body)


def _back(tmp_path: Path, monkeypatch) -> dict:
    def body(w: World) -> None:
        a = Agents(w)
        seen: set[str] = set()
        head = _approved(w, a, seen, STEERED)
        stop = _stopped(w, head)
        q = w.question()
        r = w.answer(q["id"], {"action": "back_to_builder"})
        assert r.status_code == 200, r.text
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        cs = cstep["input"]["correction_set"]
        assert cs["source"] == "exfil_scan" and cs["source_id"] == q["id"]
        ref = f"{q['id']}/c1"
        [packet] = cs["packets"]
        assert packet["ref"] == ref and "(pull request body)" in packet["evidence"]
        _, prompt = w.fake("claude").resumed[-1]
        assert f"[{ref}]" in prompt
        _clean(cstep, prompt)
        a.build(
            crun,
            files={"queue_note.txt": "no change needed\n"},
            message="queue: note",
            addressed=[{"packet_id": ref, "status": "fixed", "note": "summary"}],
            summary="Nothing in the change carries a credential.",
        )
        a.finish(crun)
        _, rrun = open_run(w, "review", seen)
        a.review(rrun, verdict="approved", summary="Approved: the queue answers 409.")
        a.finish(rrun)
        pr = _delivered(w)
        _clean(pr)
        snap = w.snapshot()
        _clean(snap)
        w.record(
            "back to the builder -> correction -> a clean review -> the PR",
            stop=stop,
            packet={
                k: packet[k]
                for k in ("ref", "severity", "summary_plain", "required_correction")
            },
            **pr,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )

    return _world(tmp_path, monkeypatch, body)


def test_m4s_published_text(tmp_path, monkeypatch):
    a = _allow(tmp_path / "allow", monkeypatch)
    b = _back(tmp_path / "back", monkeypatch)
    assert a["cycles"] == [0, 5] and b["cycles"] == [1, 5]
    transcript = Transcript(tmp_path)
    transcript.add("worlds", worlds={"allow": a, "back": b})
    path = ARTIFACTS / f"{NAME}.e2e.json"
    rendered = json.dumps(transcript.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.exists(), f"{path} missing: run with SWITCHBOARD_UPDATE_ARTIFACTS=1"
    assert rendered == path.read_text(), f"{NAME} differs from the committed artifact"
    _clean(rendered)
