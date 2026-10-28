"""Design mockups on question and plan cards, and on Telegram.

An agent names `.switchboard/mockups/<name>.svg|png|html` in a decision
option (preview or description), in the question or header, in a routine
question, or in plan.md. Core copies each named file when the question is
raised or the plan accepted; the dashboard reads them from
GET /api/mockups/{id}; Telegram gets them as photos before the question.

Ways it can fail (written before the code, AGENTS.md):
1. A path with `..`, an absolute path, a sub-folder, or a symlink at
   `.switchboard`, `mockups` or the file reads outside the worktree. So does
   a hard link to a file outside it.
2. A FIFO blocks the daemon. An oversize file is read in full.
3. An `.svg` that is HTML, a `.png` that is not a PNG, or a file whose
   extension disagrees with its bytes is served or sent.
4. A served SVG or HTML runs script or loads a network resource on the
   dashboard's origin. A direct navigation to `/api/mockups/{id}` is not
   sandboxed.
5. The worktree changes after the question is raised and the card shows the
   new bytes (the snapshot must win). A tampered stored file is served (must
   be 410).
6. A question with no references, or a run with no worktree, breaks or gets
   mockups.
7. Rendering hangs, or a browser is missing, and Telegram never sends the
   text. A render reaches the network (tests/test_mockup_render_chrome.py).
8. A mockup whose SVG/HTML source contains a secret, or whose caption does,
   is sent to Telegram. A withheld text still sends its photos.
9. A batched or held question sends its photos ahead of, or without, its
   text.
10. Mockups reach `git status` in the worktree.
11. A ninth file, or more than 8 MB in total, is read.

Stages (each recorded in `mockups.e2e.json`; ids, SHAs and the temp dir
aliased, content hashes as 12-character prefixes):
1. a planner's AskUserQuestion names three files (an option's preview, an
   option's description, the question): three mockups with their slots;
2. GET /api/mockups/{id}: each type with its own content type and the
   sandbox CSP, nosniff and CORP headers; 404 for an unknown id;
3. the worktree file changes after the raise: the snapshot is served;
4. Telegram: one album of three PNGs (the fake renderer's for SVG and HTML),
   captioned with the labels and the file name, then the question text with
   its buttons and "🖼 3 mockups above"; a tap answers it;
5. a tampered stored copy is 410; the next snapshot of the same bytes heals it;
6. hostile references: each a `problem`, never read, never served, nothing
   stored, and the FIFO does not block;
7. the 8 MB total; a symlinked `mockups` dir and `.switchboard`;
8. Telegram fallbacks: no render (only the PNG, "on the dashboard"), a
   secret in the HTML source (withheld line), a withheld question text (no
   photos), a photo Telegram refuses (the text still goes);
9. a held question keeps its photos with its text, then sends both;
10. a routine question: nothing on Telegram until escalated, then its card
    and post carry the mockup;
11. a delivery plan naming two files: the gate question, the plan version,
    the album before the gate message, an operator edit still shows them,
    approve goes on;
12. `git status` is clean in both worktrees;
13. no references, and a run without a worktree: no mockups, and the
    Telegram text exactly as before.
"""

import hashlib
import os
import struct
import time
import zlib
from pathlib import Path
from typing import Any

from switchboard.channels.telegram import outgoing
from switchboard.channels.telegram_api import TelegramError
from switchboard.core import mockups
from switchboard.workflow import routine
from tests.e2e.m4_harness import (
    Agents,
    World,
    asked,
    git,
    task_result,
)
from tests.telegram_fakes import CHAT

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CSP = (
    "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:;"
    " font-src data:; frame-ancestors 'self'"
)
FAKE_SECRET = "ghp_" + "Q7x" * 12  # a GitHub token shape (exfil_scan)


def png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """A real PNG of one colour (what an agent may write)."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    row = b"\x00" + bytes(rgb) * width
    raw = zlib.compress(row * height)
    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return PNG_MAGIC + chunk(b"IHDR", head) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


SVG_A = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<!-- option A -->\n'
    b'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="200">'
    b'<rect width="320" height="200" fill="#e8eefc"/>'
    b'<rect x="16" y="16" width="136" height="80" rx="8" fill="#3b6fd8"/>'
    b'<rect x="168" y="16" width="136" height="80" rx="8" fill="#3b6fd8"/>'
    b'<text x="16" y="140" font-size="20">Cards</text></svg>\n'
)
HTML_B = (
    b"<!doctype html><html><head><style>body{font:16px sans-serif;margin:16px}"
    b"li{padding:8px;border-bottom:1px solid #ccc}</style></head><body>"
    b"<h1>List</h1><ul><li>Row one</li><li>Row two</li></ul></body></html>\n"
)
PNG_C = png(64, 40, (220, 120, 40))


class FakeRenderer:
    """The rasteriser at its boundary: a PNG naming what it drew, or None
    (`mode = "fail"`: no browser, a crash or a timeout)."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.calls: list[list[str]] = []

    async def render(self, kind: str, data: bytes) -> bytes | None:
        sha = hashlib.sha256(data).hexdigest()[:12]
        self.calls.append([kind, sha])
        if self.mode == "fail":
            return None
        return PNG_MAGIC + f"rendered {kind} {sha}".encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha12(data: bytes) -> str:
    return _sha(data)[:12]


def mockups_dir(w: World) -> Path:
    return w.config.settings.mockups_dir


def stored(w: World) -> list[str]:
    """The content-addressed store's file names (12-character prefixes)."""
    root = mockups_dir(w)
    if not root.exists():
        return []
    return sorted(p.name[:12] + p.name[64:] for p in root.iterdir())


def write(wt: Path, name: str, data: bytes) -> Path:
    path = wt / ".switchboard" / "mockups" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def card(w: World, qid: str) -> list[dict]:
    """The question's mockups as GET /api/questions/{id} shows them."""
    r = w.api("GET", f"/api/questions/{qid}")
    assert r.status_code == 200, r.text
    return r.json()["mockups"]


def brief(ms: list[dict]) -> list[list[Any]]:
    return [
        [m["name"], m["kind"], m["question"], m["option"], m["problem"]] for m in ms
    ]


def start_manual(w: World, title: str, mode: str = "plan") -> dict:
    """A manual task started now; its first run (with its worktree)."""
    r = w.api(
        "POST", "/api/tasks", json={"title": title, "repo": "app", "mode": mode,
                                    "start": True},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    runs = w.wait(lambda: w.api("GET", f"/api/tasks/{tid}").json()["runs"], "a run")
    run = w.call(w.core.get_run, runs[0]["id"])
    w.wait(lambda: w.call(w.core.get_run, run.id).status == "running", "running")
    return {"task": tid, "id": run.id, "role": run.role, "worktree": Path(run.worktree)}


def decision(question: str, options: list[dict], header: str | None = None) -> dict:
    item: dict[str, Any] = {"question": question, "multiSelect": False,
                            "options": options}  # fmt: skip
    if header:
        item["header"] = header
    return {"questions": [item]}


def sent_for(w: World, qid: str) -> dict | None:
    """The Telegram message of question `qid` (its Details link names it)."""
    return next((m for m in w.telegram.sent if f"/q/{qid}" in m["text"]), None)


def photos_before(w: World, message: dict) -> list[dict]:
    """The photo calls made right before `message` (and after the one
    before it)."""
    index = w.telegram.sent.index(message)
    return [p for p in w.telegram.photos if p["before"] == index]


def tail_lines(text: str) -> list[str]:
    """The lines after the Details link (where the mockup line goes)."""
    lines = text.splitlines()
    at = max(i for i, x in enumerate(lines) if x.startswith("Details: "))
    return [x for x in lines[at + 1 :] if x]


def answer(w: World, qid: str, label: str, question: str) -> None:
    r = w.answer(qid, {"answers": {question: label}})
    assert r.status_code == 200, r.text


def tap(w: World, message: dict, label: str) -> str:
    """The operator taps `label` on a Telegram message; the ack's text."""
    rows = message.get("buttons") or []
    (button,) = [b for row in rows for b in row if b["text"] == label]
    acks = len(w.telegram.acks)
    w.telegram.updates.append(
        [
            {
                "update_id": 9800 + acks,
                "callback_query": {
                    "id": f"cb-{acks}",
                    "from": {"id": CHAT, "is_bot": False, "first_name": "op"},
                    "chat_instance": "-5550003",
                    "data": button["callback_data"],
                    "message": {
                        "message_id": message["message_id"],
                        "chat": {"id": CHAT, "type": "private"},
                        "text": "…",
                    },
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.acks) > acks, f"the {label!r} tap acknowledged")
    return w.telegram.acks[-1][1]


def test_mockups(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    renderer = FakeRenderer()
    w.mockup_renderer = renderer
    w.start()
    try:
        _scenario(w, renderer)
    finally:
        w.stop()
    w.write_artifact("mockups")


def _scenario(w: World, renderer: FakeRenderer) -> None:
    root = mockups_dir(w)
    assert root == w.config.settings.db_path.parent / "mockups"

    # 1. a planner asks with three mockups.
    run = start_manual(w, "Pick a layout")
    wt = run["worktree"]
    write(wt, "option-a.svg", SVG_A)
    write(wt, "option-b.html", HTML_B)
    write(wt, "option-c.png", PNG_C)
    q1_text = "Which layout? The current page: .switchboard/mockups/option-c.png"
    body = decision(
        q1_text,
        [
            {"label": "Cards", "description": "A grid of cards",
             "preview": "![cards](.switchboard/mockups/option-a.svg)"},
            {"label": "List",
             "description": "Rows, see .switchboard/mockups/option-b.html."},
        ],
    )  # fmt: skip
    t1, q1 = asked(w, run["id"], "decision", body)
    m1 = card(w, q1)
    assert brief(m1) == [
        ["option-c.png", "png", 0, None, None],
        ["option-a.svg", "svg", 0, 0, None],
        ["option-b.html", "html", 0, 1, None],
    ]
    assert root.stat().st_mode & 0o777 == 0o700
    asked_body = w.call(w.core.get_question, q1).body
    assert asked_body == body  # the agent's body is never changed
    # The planner was told the convention: Core's read-only rule (every
    # database) and the Planner persona (seeded databases).
    spec, prompt = next(
        (sp, p) for sp, p in w.fake("claude").started if sp.run_id == run["id"]
    )
    told = {
        "read_only_rule": "draw the options" in prompt
        and ".switchboard/mockups/option-a.svg" in prompt,
        "planner_persona": "draw each option as a mockup file" in spec.instructions,
    }
    assert told == {"read_only_rule": True, "planner_persona": True}
    w.record(
        "1 a decision names three mockups",
        told=told,
        run_role=run["role"],
        question=q1,
        mockups=m1,
        stored=stored(w),
        store_mode=oct(root.stat().st_mode & 0o777),
    )

    # 2. serving: each type with its own content type and the sandbox headers.
    served = {}
    want = {"option-a.svg": SVG_A, "option-b.html": HTML_B, "option-c.png": PNG_C}
    for m in m1:
        r = w.api("GET", f"/api/mockups/{m['id']}")
        assert r.status_code == 200, r.text
        assert r.content == want[m["name"]]
        h = r.headers
        assert h["content-security-policy"] == CSP
        assert h["x-content-type-options"] == "nosniff"
        assert h["cross-origin-resource-policy"] == "same-origin"
        served[m["name"]] = {
            k: h[k]
            for k in (
                "content-type", "content-security-policy", "x-content-type-options",
                "cross-origin-resource-policy", "referrer-policy", "cache-control",
                "content-disposition",
            )
        }  # fmt: skip
    assert served["option-a.svg"]["content-type"] == "image/svg+xml"
    assert served["option-b.html"]["content-type"] == "text/html; charset=utf-8"
    assert served["option-c.png"]["content-type"] == "image/png"
    unknown = w.api("GET", "/api/mockups/mk_000000000000").status_code
    no_login = w.client.get(f"/api/mockups/{m1[0]['id']}").status_code
    cross = w.client.get(
        f"/api/mockups/{m1[0]['id']}",
        headers={"Tailscale-User-Login": "me@example.com",
                 "Sec-Fetch-Site": "cross-site"},
    ).status_code  # fmt: skip
    assert unknown == 404 and no_login in (401, 403) and cross == 403
    w.record(
        "2 GET /api/mockups: own types, sandboxed",
        served=served,
        unknown=unknown,
        no_login=no_login,
        cross_site=cross,
    )

    # 3. the worktree changes after the raise: the snapshot wins.
    write(wt, "option-a.svg", SVG_A.replace(b"Cards", b"Changed"))
    a_id = next(m["id"] for m in m1 if m["name"] == "option-a.svg")
    r = w.api("GET", f"/api/mockups/{a_id}")
    assert r.status_code == 200 and _sha(r.content) == _sha(SVG_A)
    w.record("3 the snapshot wins over the worktree", served_sha12=_sha12(r.content))

    # 4. Telegram: the album first, then the question with its buttons.
    msg = w.wait(lambda: sent_for(w, q1), "the question on Telegram")
    album = photos_before(w, msg)
    assert album == [
        {
            "method": "sendMediaGroup",
            "items": [
                [_sha12(PNG_C), "option-c.png"],
                [_sha12(PNG_MAGIC + f"rendered svg {_sha12(SVG_A)}".encode()), "Cards"],
                [
                    _sha12(PNG_MAGIC + f"rendered html {_sha12(HTML_B)}".encode()),
                    "List",
                ],
            ],
            "silent": False,
            "before": w.telegram.sent.index(msg),
        }
    ]
    assert tail_lines(msg["text"]) == ["🖼 3 mockups above"]
    assert [b["text"] for row in msg["buttons"] for b in row] == ["Cards", "List"]
    ack = tap(w, msg, "List")
    got = task_result(w, t1, "the tapped answer")
    assert got["answers"] == {q1_text: "List"}
    w.record(
        "4 Telegram: an album of three, then the question; a tap answers",
        album=album,
        text_tail=tail_lines(msg["text"]),
        first_line=msg["text"].splitlines()[0],
        renders=renderer.calls,
        ack=ack,
        answer=got,
    )

    # 5. a tampered stored copy is 410; a new snapshot of the same bytes heals it.
    (root / _sha(SVG_A)).write_bytes(b"<svg>tampered</svg>")
    tampered = w.api("GET", f"/api/mockups/{a_id}").status_code
    (root / _sha(PNG_C)).unlink()
    missing = w.api("GET", f"/api/mockups/{m1[0]['id']}").status_code
    assert (tampered, missing) == (410, 410)
    write(wt, "option-a.svg", SVG_A)
    write(wt, "option-c.png", PNG_C)
    q2_text = (
        "Again: .switchboard/mockups/option-a.svg and .switchboard/mockups/option-c.png"
    )
    t2, q2 = asked(w, run["id"], "decision", decision(q2_text, [{"label": "Yes"}]))
    healed = [w.api("GET", f"/api/mockups/{m1[i]['id']}").status_code for i in (0, 1)]
    assert healed == [200, 200]
    w.wait(lambda: sent_for(w, q2), "the second question on Telegram")
    answer(w, q2, "Yes", q2_text)
    task_result(w, t2, "the second answer")
    w.record(
        "5 a tampered or missing copy is 410; the next snapshot heals it",
        tampered=tampered,
        missing=missing,
        healed=healed,
        mockups=brief(card(w, q2)),
    )

    _hostile(w, run)
    _limits(w)
    _fallbacks(w, renderer, run)
    _held(w, run)
    _routine_and_plan(w)
    _git_status(w, run)
    _none(w, run)


def _hostile(w: World, run: dict) -> None:
    """6. hostile references: each a problem, never read or served."""
    wt = run["worktree"]
    outside = w.tmp / "outside"
    outside.mkdir()
    secret = outside / "secret.svg"
    secret.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg">outside</svg>')
    (wt / ".switchboard" / "x.svg").write_bytes(secret.read_bytes())
    write(wt, "sub/x.svg", secret.read_bytes())
    write(wt, "abs.svg", secret.read_bytes())
    mdir = wt / ".switchboard" / "mockups"
    (mdir / "link.svg").symlink_to(secret)
    os.link(secret, mdir / "hard.svg")
    os.mkfifo(mdir / "fifo.svg")
    write(wt, "big.png", PNG_MAGIC + b"\0" * (mockups.MAX_BYTES + 1 - len(PNG_MAGIC)))
    write(wt, "fake.svg", b"<html><body><script>alert(1)</script></body></html>")
    write(wt, "fake.png", b"just text, not a PNG\n")
    write(wt, "good1.svg", SVG_A)
    write(wt, "ninth.svg", SVG_A)
    refs = [
        "../x.svg", "sub/x.svg", f"{wt}/.switchboard/mockups/abs.svg", "link.svg",
        "hard.svg", "fifo.svg", "big.png", "fake.svg", "fake.png", "good1.svg",
        "nothere.svg", "ninth.svg",
    ]  # fmt: skip
    lines = [r if r.startswith("/") else f".switchboard/mockups/{r}" for r in refs]
    text = "Which? " + " ".join(lines)
    before = stored(w)
    began = time.monotonic()
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "None"}]))
    elapsed = time.monotonic() - began
    assert elapsed < 5, f"raising took {elapsed:.1f}s (a FIFO blocked?)"
    ms = card(w, qid)
    got = {m["name"]: [m["kind"], m["problem"]] for m in ms}
    assert got == {
        "../x.svg": [None, "not a plain file name in .switchboard/mockups/"],
        "sub/x.svg": [None, "not a plain file name in .switchboard/mockups/"],
        "abs.svg": [None, "name it as .switchboard/mockups/abs.svg, relative to"
                    " the worktree"],
        "link.svg": [None, "link.svg is not a regular file (symlink?)"],
        "hard.svg": [None, "hard.svg is a hard link; write a new file instead"],
        "fifo.svg": [None, "fifo.svg is not a regular file"],
        "big.png": [None, "larger than 2 MB"],
        "fake.svg": [None, "not a valid svg file"],
        "fake.png": [None, "not a valid png file"],
        "good1.svg": ["svg", None],
        "nothere.svg": [None, "the file does not exist"],
        "ninth.svg": [None, "more than 8 mockups in one question"],
    }  # fmt: skip
    statuses = {m["name"]: w.api("GET", f"/api/mockups/{m['id']}").status_code
                for m in ms}  # fmt: skip
    assert statuses == {n: 200 if got[n][1] is None else 404 for n in got}
    assert stored(w) == before  # good1.svg holds bytes it already keeps
    w.wait(lambda: sent_for(w, qid), "the hostile question on Telegram")
    msg = sent_for(w, qid)
    assert [[p["method"], len(p["items"])] for p in photos_before(w, msg)] == [
        ["sendPhoto", 1]
    ]
    answer(w, qid, "None", text)
    task_result(w, t, "the hostile answer")
    w.record(
        "6 hostile references: problems, never read or served",
        problems=got,
        statuses=statuses,
        fifo_did_not_block=elapsed < 5,
        stored_unchanged=stored(w) == before,
        telegram_tail=tail_lines(msg["text"]),
    )


def _limits(w: World) -> None:
    """7. the 8 MB total; a symlinked `mockups` dir and `.switchboard`."""
    run = start_manual(w, "Big mockups")
    wt = run["worktree"]
    size = 1_900_000
    names = [f"big{i}.png" for i in range(5)]
    for i, name in enumerate(names):
        write(wt, name, PNG_MAGIC + bytes([i]) * (size - len(PNG_MAGIC)))
    text = "Sizes: " + " ".join(f".switchboard/mockups/{n}" for n in names)
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    total = [[m["name"], m["problem"]] for m in card(w, qid)]
    assert total == [*[[n, None] for n in names[:4]],
                     [names[4], "over the 8 MB total for one question"]]  # fmt: skip
    answer(w, qid, "Ok", text)
    task_result(w, t, "the size answer")

    # A symlinked `mockups` dir: the files it points at are never read.
    elsewhere = w.tmp / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.svg").write_bytes(SVG_A)
    mdir = wt / ".switchboard" / "mockups"
    mdir.rename(wt / ".switchboard" / "mockups-real")
    mdir.symlink_to(elsewhere)
    text = "Linked: .switchboard/mockups/a.svg"
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    linked_dir = [[m["name"], m["problem"]] for m in card(w, qid)]
    assert linked_dir == [
        ["a.svg", "mockups is not a plain directory (symlink or other file)"]
    ]
    answer(w, qid, "Ok", text)
    task_result(w, t, "the linked dir answer")

    # A symlinked `.switchboard`.
    sb = wt / ".switchboard"
    sb.rename(wt / ".switchboard-real")
    (elsewhere / "mockups").mkdir()
    (elsewhere / "mockups" / "a.svg").write_bytes(SVG_A)
    sb.symlink_to(elsewhere)
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    linked_sb = [[m["name"], m["problem"]] for m in card(w, qid)]
    assert linked_sb == [
        ["a.svg", ".switchboard is not a plain directory (symlink or other file)"]
    ]
    answer(w, qid, "Ok", text)
    task_result(w, t, "the linked .switchboard answer")
    sb.unlink()
    (wt / ".switchboard-real").rename(sb)
    w.call(w.manager.stop, run["id"])  # its account is free for the delivery
    w.record(
        "7 the 8 MB total; symlinked mockups and .switchboard dirs",
        total=total,
        linked_mockups_dir=linked_dir,
        linked_switchboard_dir=linked_sb,
    )


def _fallbacks(w: World, renderer: FakeRenderer, run: dict) -> None:
    """8. Telegram without a render, with a secret, with a withheld text."""
    wt = run["worktree"]
    opts = [
        {"label": "Svg", "description": ".switchboard/mockups/option-a.svg"},
        {"label": "Html", "description": ".switchboard/mockups/option-b.html"},
        {"label": "Png", "description": ".switchboard/mockups/option-c.png"},
    ]
    out: dict[str, Any] = {}

    # 8a. no render (a missing browser, a crash, a timeout): the PNG alone.
    renderer.mode = "fail"
    text = "No browser?"
    t, qid = asked(w, run["id"], "decision", decision(text, opts))
    msg = w.wait(lambda: sent_for(w, qid), "the no-render question")
    shots = photos_before(w, msg)
    assert [[p["method"], p["items"]] for p in shots] == [
        ["sendPhoto", [[_sha12(PNG_C), "Png"]]]
    ]
    assert tail_lines(msg["text"]) == ["🖼 3 mockups on the dashboard"]
    out["no_render"] = {"photos": shots, "tail": tail_lines(msg["text"])}
    answer(w, qid, "Png", text)
    task_result(w, t, "the no-render answer")
    renderer.mode = "ok"

    # 8b. a secret in the HTML source: that one is withheld, the rest sent.
    leaky = HTML_B.replace(b"Row two", f"token {FAKE_SECRET}".encode())
    write(wt, "leaky.html", leaky)
    write(wt, "caption.svg", SVG_A)
    opts_b = [
        {"label": "Svg", "description": ".switchboard/mockups/option-a.svg"},
        {"label": "Leaky", "description": ".switchboard/mockups/leaky.html"},
        {"label": "Png", "description": ".switchboard/mockups/option-c.png"},
    ]
    text = "Which one is safe?"
    t, qid = asked(w, run["id"], "decision", decision(text, opts_b))
    msg = w.wait(lambda: sent_for(w, qid), "the leaky question")
    shots = photos_before(w, msg)
    assert [[i[1] for i in p["items"]] for p in shots] == [["Svg", "Png"]]
    assert tail_lines(msg["text"]) == [
        "🖼 2 mockups above",
        "1 mockup withheld from Telegram (possible secret): see the dashboard",
    ]
    assert [m["problem"] for m in card(w, qid)] == [None, None, None]
    out["secret_in_source"] = {"photos": shots, "tail": tail_lines(msg["text"])}
    answer(w, qid, "Svg", text)
    task_result(w, t, "the leaky answer")

    # 8c. the question text itself is withheld: no photos either.
    n_photos, n_sent = len(w.telegram.photos), len(w.telegram.sent)
    text = f"Use the key {FAKE_SECRET}?"
    t, qid = asked(w, run["id"], "decision", decision(text, opts))
    w.wait(lambda: len(w.telegram.sent) > n_sent, "the withheld notice")
    w.settle()
    notice = w.telegram.sent[-1]
    assert notice["text"] == outgoing(notice["text"], None, "x")[0]  # no secret left
    assert "withheld" in notice["text"] and notice["buttons"] is None
    assert len(w.telegram.photos) == n_photos
    out["withheld_text"] = {
        "first_line": notice["text"].splitlines()[0][:60],
        "photos": len(w.telegram.photos) - n_photos,
    }
    answer(w, qid, "Svg", text)
    task_result(w, t, "the withheld question's answer")

    # 8d. Telegram refuses the photo: the text goes anyway, the line says so.
    n_photos = len(w.telegram.photos)
    w.telegram.photo_failures.append(
        TelegramError("sendPhoto", 400, "Bad Request: IMAGE_PROCESS_FAILED")
    )
    text = "Photo refused?"
    opts_d = [{"label": "Png", "description": ".switchboard/mockups/option-c.png"}]
    t, qid = asked(w, run["id"], "decision", decision(text, opts_d))
    msg = w.wait(lambda: sent_for(w, qid), "the question after a refused photo")
    assert len(w.telegram.photos) == n_photos
    assert tail_lines(msg["text"]) == ["🖼 1 mockup on the dashboard"]
    assert msg["buttons"] is not None
    out["photo_refused"] = {"photos": 0, "tail": tail_lines(msg["text"])}
    answer(w, qid, "Png", text)
    task_result(w, t, "the refused-photo answer")
    w.record("8 Telegram fallbacks", **out)


def _held(w: World, run: dict) -> None:
    """9. a question held by the attention gate keeps its photos with it."""
    presence = w.app.state.presence
    w.call(presence.focus, "stream-1", run["task"])  # the operator is on the task
    n_photos, n_sent = len(w.telegram.photos), len(w.telegram.sent)
    text = "Held: .switchboard/mockups/option-c.png"
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    w.settle()
    time.sleep(0.2)
    held = [len(w.telegram.photos) - n_photos, len(w.telegram.sent) - n_sent]
    assert held == [0, 0]
    lost = w.call(presence.drop, "stream-1")
    w.call(lambda: [w.app.state.telegram.flush_held(x) for x in lost])
    msg = w.wait(lambda: sent_for(w, qid), "the held question, released")
    shots = photos_before(w, msg)
    assert [[p["method"], len(p["items"])] for p in shots] == [["sendPhoto", 1]]
    answer(w, qid, "Ok", text)
    task_result(w, t, "the held answer")
    w.record(
        "9 a held question keeps its photos until its text goes",
        while_held=held,
        released=[[p["method"], p["items"]] for p in shots],
        tail=tail_lines(msg["text"]),
    )
    _held_batches(w, run)


# correction cycle 1 (vd_38303e12f613/p1): ways it can fail, written first:
# 12. a long held text and a held mockup question are joined and cut to
#     Telegram's limit: the question's text is cut away while its photos are
#     still sent first, so the operator gets pictures (and buttons) with
#     nothing saying what is asked;
# 13. the photo count line is added after the cut and pushes the text over
#     the limit, so it is cut again after the photos were sent;
# 14. the count line counts photos that were dropped with their text.

NOTICE = "A long note about this task. " * 115  # fits alone, not with a question


def _hold_notice(w: World, task: str, n: int) -> None:
    """A long Telegram text for `task`, held by the real attention gate."""
    from switchboard import attention_store
    from switchboard.attention import Event

    async def post() -> None:
        item = attention_store.gate(
            w.core, Event("agent.escalate", f"t-notice-{n}", task, w.core.clock())
        )
        w.app.state.telegram.post(f"Notice {n}: {NOTICE}", item=item)

    w.call(post)


def _hold_short(w: World, task: str, n: int) -> None:
    """A short Telegram text for `task`, held by the real attention gate."""
    from switchboard import attention_store
    from switchboard.attention import Event

    async def post() -> None:
        item = attention_store.gate(
            w.core, Event("agent.escalate", f"t-notice-{n}", task, w.core.clock())
        )
        w.app.state.telegram.post(f"Notice {n}: the run is still going.", item=item)

    w.call(post)


def _release(w: World) -> int:
    """The operator leaves the task; the index of the next message sent."""
    presence, before = w.app.state.presence, len(w.telegram.sent)
    lost = w.call(presence.drop, "stream-1")
    w.call(lambda: [w.app.state.telegram.flush_held(x) for x in lost])
    w.wait(lambda: len(w.telegram.sent) > before, "the released batch")
    w.settle()
    return before


def _held_batches(w: World, run: dict) -> None:
    """9b, 9c: a long held text joined with a held mockup question."""
    from switchboard.text import MAX_UNITS, utf16_len

    presence = w.app.state.presence
    text = "Batched: .switchboard/mockups/option-c.png"
    out: dict[str, Any] = {}

    # 9b. the long text first, then the question: the question is carried
    #     whole (its buttons, its photo, its line); the long text is cut.
    w.call(presence.focus, "stream-1", run["task"])
    _hold_notice(w, run["task"], 1)
    n_photos = len(w.telegram.photos)
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    w.settle()
    at = _release(w)
    assert len(w.telegram.sent) == at + 1  # one message for both
    msg = w.telegram.sent[at]
    shots = w.telegram.photos[n_photos:]
    assert [[p["method"], p["before"]] for p in shots] == [["sendPhoto", at]]
    assert f"/q/{qid}" in msg["text"] and text in msg["text"]
    assert msg["text"].startswith("Notice 1: ") and "… (truncated)" in msg["text"]
    assert tail_lines(msg["text"]) == ["🖼 1 mockup above"]
    assert [b["text"] for row in msg["buttons"] for b in row] == ["Ok"]
    assert utf16_len(msg["text"]) <= MAX_UNITS
    out["question_last"] = {
        "photos": [[p["method"], p["items"]] for p in shots],
        "question_whole": True,
        "notice_cut": True,
        "tail": tail_lines(msg["text"]),
        "buttons": [b["text"] for row in msg["buttons"] for b in row],
        "within_limit": utf16_len(msg["text"]) <= MAX_UNITS,
    }
    answer(w, qid, "Ok", text)
    task_result(w, t, "the batched answer")

    # 9c. the question first, then the long text: the join is cut from its
    #     end, as before; the question is carried whole, so its photo goes
    #     (and is counted); the newest text keeps the buttons it owns (none).
    w.call(presence.focus, "stream-1", run["task"])
    n_photos = len(w.telegram.photos)
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    w.settle()
    _hold_notice(w, run["task"], 2)
    at = _release(w)
    assert len(w.telegram.sent) == at + 1
    msg = w.telegram.sent[at]
    shots = w.telegram.photos[n_photos:]
    assert [[p["method"], p["before"]] for p in shots] == [["sendPhoto", at]]
    assert f"/q/{qid}" in msg["text"] and text in msg["text"]
    assert "Notice 2: " in msg["text"] and "… (truncated)" in msg["text"]
    assert tail_lines(msg["text"])[-1] == "🖼 1 mockup above"
    assert msg["buttons"] is None  # the newest text's (the notice has none)
    assert utf16_len(msg["text"]) <= MAX_UNITS
    out["question_first"] = {
        "photos": [[p["method"], p["items"]] for p in shots],
        "question_whole": True,
        "notice_cut": True,
        "count_line": tail_lines(msg["text"])[-1],
        "buttons": msg["buttons"],
        "within_limit": utf16_len(msg["text"]) <= MAX_UNITS,
    }
    answer(w, qid, "Ok", text)
    task_result(w, t, "the cut question's answer")

    # 9d. a long text, the question, then a short text (the newest, no
    #     photos): the join is cut from its end inside the question, so its
    #     photo is not sent and no line counts it.
    w.call(presence.focus, "stream-1", run["task"])
    _hold_notice(w, run["task"], 3)
    n_photos = len(w.telegram.photos)
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Ok"}]))
    w.settle()
    _hold_short(w, run["task"], 4)
    at = _release(w)
    assert len(w.telegram.sent) == at + 1
    msg = w.telegram.sent[at]
    assert w.telegram.photos[n_photos:] == []
    assert f"/q/{qid}" not in msg["text"]  # the question was cut away
    assert msg["text"].startswith("Notice 3: ") and "… (truncated)" in msg["text"]
    assert "🖼" not in msg["text"] and msg["buttons"] is None
    assert utf16_len(msg["text"]) <= MAX_UNITS
    out["question_cut"] = {
        "photos": 0,
        "count_line": False,
        "buttons": msg["buttons"],
        "within_limit": utf16_len(msg["text"]) <= MAX_UNITS,
    }
    answer(w, qid, "Ok", text)
    task_result(w, t, "the cut question's answer")
    w.record("9b a long held text joined with a held mockup question", **out)


def _routine_and_plan(w: World) -> None:
    """10, 11: a routine question in a delivery's plan run, then its plan."""
    a = Agents(w)
    tid = w.admit("Settings layout", "Redesign the settings page.")
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    ws = a.workspace(prun)
    write(ws, "settings-a.svg", SVG_A)
    write(ws, "settings-b.png", PNG_C)

    # 10. a routine question; the brain does not answer or escalate it.
    w.brain_script["routine"] = {}
    n_photos, n_sent = len(w.telegram.photos), len(w.telegram.sent)
    rbody = {
        "question": "is the two-column layout in scope?",
        "context": "I drew it: .switchboard/mockups/settings-a.svg",
        "options": ["yes", "no"],
    }
    t, rq = asked(w, prun["id"], "routine", rbody)
    w.settle()
    time.sleep(0.2)
    quiet = [len(w.telegram.photos) - n_photos, len(w.telegram.sent) - n_sent]
    assert quiet == [0, 0]
    rcard = brief(card(w, rq))
    assert rcard == [["settings-a.svg", "svg", None, None, None]]
    w.call(routine.escalate_routine, w.manager, rq, "a scope call", by="orchestrator")
    msg = w.wait(lambda: sent_for(w, rq), "the escalated routine question")
    shots = photos_before(w, msg)
    assert [[p["method"], [i[1] for i in p["items"]]] for p in shots] == [
        ["sendPhoto", ["settings-a.svg"]]
    ]
    assert tail_lines(msg["text"])[-1] == "🖼 1 mockup above"
    tap(w, msg, "yes")
    assert task_result(w, t, "the routine answer") == {"text": "yes"}
    w.record(
        "10 a routine question: quiet until escalated, then its mockup",
        before_escalation=quiet,
        card=rcard,
        photos=[[p["method"], p["items"]] for p in shots],
        tail=tail_lines(msg["text"]),
    )

    # 11. the plan names two mockups.
    md = (
        "# Plan\n\n1. Two columns, as in .switchboard/mockups/settings-a.svg.\n"
        "2. The current page is .switchboard/mockups/settings-b.png; again"
        " .switchboard/mockups/settings-a.svg.\n"
    )
    _, plan_prompt = next(
        (sp, p) for sp, p in w.fake("claude").started if sp.run_id == prun["id"]
    )
    plan_told = (
        "draw the options" in plan_prompt
        and "`.switchboard/mockups/` (a plain file name" in plan_prompt
        and "anywhere but `.switchboard/out/" in plan_prompt
        and "and `.switchboard/mockups/`." in plan_prompt
    )
    assert plan_told
    a.plan(prun, criteria=["The settings page has two columns"], md=md)
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    gate_mockups = brief(gate["mockups"])
    assert gate_mockups == [
        ["settings-a.svg", "svg", None, None, None],
        ["settings-b.png", "png", None, None, None],
    ]
    task = w.api("GET", f"/api/tasks/{tid}").json()
    plans = task["delivery"]["plans"]
    assert [brief(p["mockups"]) for p in plans] == [gate_mockups]
    msg = w.wait(lambda: next(
        (m for m in w.telegram.sent if "ready for approval" in m["text"]), None
    ), "the gate on Telegram")  # fmt: skip
    shots = photos_before(w, msg)
    assert [[p["method"], [i[1] for i in p["items"]]] for p in shots] == [
        ["sendMediaGroup", ["settings-a.svg", "settings-b.png"]]
    ]
    assert tail_lines(msg["text"]) == ["🖼 2 mockups above"]
    wf = w.workflow()["id"]
    r = w.api("PUT", f"/api/workflows/{wf}/plan",
              json={"markdown": "# Plan\n\nTwo columns.\n"})  # fmt: skip
    assert r.status_code == 200, r.text
    plans = w.api("GET", f"/api/tasks/{tid}").json()["delivery"]["plans"]
    edited = [[p["version"], p["author"], brief(p["mockups"])] for p in plans]
    assert edited == [[1, "agent", gate_mockups], [2, "operator", gate_mockups]]
    approve = w.answer(gate["id"], {"action": "approve"})
    assert approve.status_code == 200, approve.text
    build = w.wait(lambda: w.step("build", "running"), "the build run")
    w.record(
        "11 a plan with two mockups: gate, versions, Telegram, edit, approve",
        gate=gate_mockups,
        versions=edited,
        photos=[[p["method"], p["items"]] for p in shots],
        tail=tail_lines(msg["text"]),
        build=build["state"],
        plan_prompt_rule=plan_told,
    )
    w.__dict__["plan_ws"] = ws


def _git_status(w: World, run: dict) -> None:
    """12. mockup files never show in `git status`."""
    out = {}
    for name, ws in (("manual", run["worktree"]), ("plan", w.__dict__["plan_ws"])):
        assert (ws / ".switchboard" / "mockups").is_dir()
        status = git("status", "--porcelain", "--untracked-files=all", cwd=ws)
        assert "mockups" not in status and ".switchboard" not in status
        out[name] = status.splitlines()
    w.record("12 git status never lists mockups", status=out)


def _none(w: World, run: dict) -> None:
    """13. no references, and a run without a worktree: as before."""
    text = "Plain question, no pictures?"
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Fine"}]))
    msg = w.wait(lambda: sent_for(w, qid), "the plain question")
    assert card(w, qid) == [] and photos_before(w, msg) == []
    assert tail_lines(msg["text"]) == []
    answer(w, qid, "Fine", text)
    task_result(w, t, "the plain answer")
    plain = msg["text"].splitlines()

    # The same run without a worktree (the file is still on disk).
    def set_worktree(value: str | None) -> None:
        w.core.conn.execute(
            "UPDATE runs SET worktree = ? WHERE id = ?", (value, run["id"])
        )

    w.call(set_worktree, None)
    text = "No worktree: .switchboard/mockups/option-a.svg"
    t, qid = asked(w, run["id"], "decision", decision(text, [{"label": "Fine"}]))
    msg = w.wait(lambda: sent_for(w, qid), "the no-worktree question")
    assert card(w, qid) == [] and photos_before(w, msg) == []
    assert tail_lines(msg["text"]) == []
    answer(w, qid, "Fine", text)
    task_result(w, t, "the no-worktree answer")
    w.call(set_worktree, str(run["worktree"]))
    w.record(
        "13 no references, no worktree: no mockups, the text as before",
        plain_text=plain,
        no_worktree_mockups=card(w, qid),
    )
