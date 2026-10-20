"""File attachments in the dashboard chat: upload, serve, send, the
orchestrator's wake, the delivery's workspaces, the staged sweep.

Ways it can fail (written before the code, AGENTS.md):
1. An oversized upload is written in full, or left behind, before it is
   refused. A lying `Content-Length` (or none: chunked) slips past the cap.
2. A crafted name (`../../x`, `.bashrc`, NUL or control chars, 500 chars)
   writes outside `<dir>/<id>/`.
3. An uploaded `.html` or `.svg` is served inline, giving stored XSS on the
   dashboard origin. An image's type is taken from the client.
4. A message claims an id that is unknown, already sent, or the 11th.
5. The orchestrator's prompt lacks the absolute paths. Policy lets Read
   escape the dir, or lets Glob or Grep into it.
6. A replayed message (after restart) loses its attachment lines.
7. The delivery's brief omits attachments, or the plan, build or review
   workspace lacks the files. A tampered stored file is copied anyway.
8. Attachments show in the build worktree's `git status` and so could reach
   the PR.
9. A staged upload never sent lingers forever.

Stages (each recorded in `attachments.e2e.json`; ids, SHAs and the temp dir
aliased, content hashes as 12-character prefixes):
1. uploads of every kind, crafted names stored as safe basenames;
2. a 20 MB + 1 body: 413 with an honest, a lying and no Content-Length,
   nothing left behind;
3. GET: a sniffed PNG inline, HTML a sandboxed download;
4. POST /api/chat: 11 ids, an unknown id, then the 4 good ids; a sent id
   cannot be sent again or deleted; the conversation lists them;
5. the wake prompt's attachment lines, and the Read-only policy root;
6. the delivery's brief and task body;
7. the plan workspace's copies;
8. the build worktree's copies, out of `git status`;
9. a tampered stored file is skipped for the review (`step.attachment_skipped`),
   then the delivery finishes;
10. a restart replays the message with its attachment lines (and no second
    delivery);
11. 25 hours on, the next upload sweeps the staged files never sent.
"""

import contextlib
import hashlib
import io
import json
import zipfile
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from claude_agent_sdk import ToolPermissionContext

from switchboard import app as app_module
from switchboard.core import attachments
from switchboard.orchestrator.agent import LAST_USER_MSG_KEY
from switchboard.orchestrator.policy import orchestrator_allows
from tests.e2e.m4_harness import Agents, World, git
from tests.e2e.test_m1_flow import H

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360f8cf00000301010018dd8db40000000049454e44ae426082"
)
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
NOTES = "# Notes\n\nCaf\u00e9: the queue answers 409 when locked.\n".encode()
HTML = b"<html><body><script>alert(document.cookie)</script></body></html>\n"
PASSWD = b"root:x:0:0:root:/root:/bin/sh\n"
REQUEST = "deliver: document the attached notes and screenshot in app"


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        info = zipfile.ZipInfo("a.txt", date_time=(2026, 1, 1, 0, 0, 0))
        z.writestr(info, "hello\n")
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload(w: World, name: str, data: bytes | object, declared: str, **headers):
    return w.client.post(
        f"/api/attachments?name={quote(name, safe='')}",
        content=data,
        headers={**H, "Content-Type": declared, **headers},
    )


def rows(w: World) -> list[dict]:
    return w.call(
        lambda: [
            dict(r)
            for r in w.core.conn.execute(
                "SELECT id, message_id, name, kind FROM attachments ORDER BY rowid"
            )
        ]
    )


def on_disk(root: Path) -> list[str]:
    """`<id>/<name>` of every stored file, by name (ids are random)."""
    if not root.exists():
        return []
    files = [p.relative_to(root) for p in root.rglob("*") if p.is_file()]
    return [str(p) for p in sorted(files, key=lambda p: (p.name, str(p)))]


def attachment_lines(prompt: str) -> list[str]:
    head = prompt.split("\n\nStatus snapshot:\n", 1)[0]
    _, _, tail = head.partition("\nAttachments (")
    lines = tail.splitlines()
    return ["Attachments (" + lines[0], *lines[1:]] if lines else []


def ws_copies(ws: Path) -> list[list[str]]:
    """[file name, sha256 prefix] of each copy, by the name after its id."""
    d = ws / ".switchboard" / "attachments"
    if not d.exists():
        return []
    files = sorted(d.iterdir(), key=lambda p: p.name.split("-", 1)[-1])
    return [[p.name, _sha(p.read_bytes())[:12]] for p in files]


def test_attachments(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        _scenario(w, Agents(w))
    finally:
        w.stop()
    w.write_artifact("attachments")


def _scenario(w: World, a: Agents) -> None:
    root = w.config.settings.attachments_dir
    assert root == w.config.settings.worktree_root / "_attachments"

    # 1. uploads: kinds from magic bytes, crafted names made safe.
    files = [
        ("shot.png", PNG, "image/png"),
        ("spec.pdf", PDF, "application/pdf"),
        ("notes\x07\n.md", NOTES, "text/markdown"),
        ("bundle.zip", _zip(), "application/zip"),
        ("evil.html", HTML, "image/png"),  # lies about its type
        ("../../etc/passwd", PASSWD, "text/plain"),
    ]
    up: list[dict] = []
    for name, data, declared in files:
        r = upload(w, name, data, declared)
        assert r.status_code == 201, r.text
        up.append(r.json())
    png, pdf, md, zp, html, passwd = up
    assert [u["kind"] for u in up] == [
        "image", "pdf", "text", "binary", "binary", "text",
    ]  # fmt: skip
    assert png["media_type"] == "image/png"
    assert html["media_type"] == "application/octet-stream"  # never the client's
    assert md["name"] == "notes.md" and passwd["name"] == "passwd"
    for u, (_, data, _) in zip(up, files, strict=True):
        assert (root / u["id"] / u["name"]).read_bytes() == data
        assert u["size"] == len(data)
    crafted = {}
    for raw in (".bashrc", "a\x00b.txt", "x" * 500 + ".txt", "..", "C:\\x\\y.txt"):
        r = upload(w, raw, b"hi\n", "text/plain")
        assert r.status_code == 201, r.text
        got = r.json()
        stored = list((root / got["id"]).iterdir())
        assert [p.name for p in stored] == [got["name"]]
        assert stored[0].resolve().parent == (root / got["id"]).resolve()
        crafted[repr(raw[:12])] = [got["name"][:20], len(got["name"])]
        assert w.api("DELETE", f"/api/attachments/{got['id']}").status_code == 204
        assert not (root / got["id"]).exists()
    w.record(
        "1 uploads: kinds sniffed, names made safe",
        uploads=[
            {k: u[k] for k in ("id", "name", "media_type", "kind", "size")} for u in up
        ],
        sha12=[_sha(d)[:12] for _, d, _ in files],
        on_disk=on_disk(root),
        crafted=crafted,
    )

    # 2. too big: refused with nothing left behind, whatever the header says.
    before_rows, before_disk = rows(w), on_disk(root)
    big = b"x" * (attachments.MAX_BYTES + 1)

    def chunks():
        for i in range(0, len(big), 1 << 20):
            yield big[i : i + (1 << 20)]

    statuses = {
        "honest": upload(w, "big.bin", big, "application/octet-stream").status_code,
        "lying": upload(
            w, "big.bin", big, "application/octet-stream", **{"Content-Length": "100"}
        ).status_code,
        "chunked": upload(
            w, "big.bin", chunks(), "application/octet-stream"
        ).status_code,
    }
    assert statuses == {"honest": 413, "lying": 413, "chunked": 413}
    assert rows(w) == before_rows and on_disk(root) == before_disk
    assert sorted(p.name for p in root.iterdir()) == sorted(u["id"] for u in up)
    w.record("2 over 20 MB: 413, nothing kept", statuses=statuses)

    # 3. serving: a sniffed image inline, anything else a sandboxed download.
    served = {}
    for u in (png, html, md):
        r = w.api("GET", f"/api/attachments/{u['id']}")
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in r.headers["content-security-policy"]
        served[u["name"]] = {
            "type": r.headers["content-type"],
            "disposition": r.headers["content-disposition"],
            "csp": r.headers["content-security-policy"],
            "same_bytes": r.content == (root / u["id"] / u["name"]).read_bytes(),
        }
    assert served["shot.png"]["type"] == "image/png"
    assert served["shot.png"]["disposition"].startswith("inline")
    assert served["evil.html"]["type"] == "application/octet-stream"
    assert served["evil.html"]["disposition"].startswith("attachment")
    assert w.api("GET", "/api/attachments/a_000000000000").status_code == 404
    w.record("3 GET: image inline, the rest downloads", served=served)

    # 4. chat: the limits, then the four good files with the delivery request.
    good = [png["id"], pdf["id"], md["id"], zp["id"]]
    eleven = w.api(
        "POST", "/api/chat", json={"text": "x", "attachment_ids": good * 3}
    ).status_code
    unknown = w.api(
        "POST", "/api/chat", json={"text": "x", "attachment_ids": ["a_000000000000"]}
    )
    empty = w.api("POST", "/api/chat", json={"text": "  ", "attachment_ids": []})
    assert (eleven, unknown.status_code, empty.status_code) == (422, 422, 422)
    assert all(r["message_id"] is None for r in rows(w))  # nothing claimed
    before = len(w.brain_prompts)
    sent = w.api("POST", "/api/chat", json={"text": REQUEST, "attachment_ids": good})
    assert sent.status_code == 202, sent.text
    w.wait(lambda: len(w.brain_prompts) > before, "the orchestrator's wake")
    again = w.api("POST", "/api/chat", json={"text": "", "attachment_ids": [png["id"]]})
    delete_sent = w.api("DELETE", f"/api/attachments/{png['id']}")
    assert (again.status_code, delete_sent.status_code) == (422, 409)
    conv = w.api("GET", "/api/conversation").json()["messages"]
    mine = [m for m in conv if m["direction"] == "user_to_orch"][-1]
    assert [x["id"] for x in mine["attachments"]] == good
    msg_id = mine["id"]
    w.record(
        "4 chat: limits refused, four files sent",
        refused={"eleven": eleven, "unknown": unknown.status_code, "empty": 422},
        sent=sent.status_code,
        resend=again.status_code,
        delete_sent=delete_sent.status_code,
        message=msg_id,
        conversation=[
            {k: x[k] for k in ("id", "name", "kind", "size")}
            for x in mine["attachments"]
        ],
    )

    # 5. the wake: absolute paths, the binary line; Read only, inside the dir.
    prompt = next(p for p in w.brain_prompts[before:] if msg_id in p)
    lines = attachment_lines(prompt)
    for u in (png, pdf, md, zp):
        assert str(root / u["id"] / u["name"]) in prompt
    assert any("not readable" in line and "bundle.zip" in line for line in lines)
    png_path = str(root / png["id"] / "shot.png")
    roots = [root]
    policy = {
        "read_png": orchestrator_allows(
            "Read", {"file_path": png_path}, [], read_roots=roots
        ),
        "read_escape": orchestrator_allows(
            "Read", {"file_path": f"{root}/../_orchestrator/x"}, [], read_roots=roots
        ),
        "glob_dir": orchestrator_allows(
            "Glob", {"pattern": "*", "path": str(root)}, [], read_roots=roots
        ),
        "grep_dir": orchestrator_allows(
            "Grep", {"pattern": "x", "path": str(root)}, [], read_roots=roots
        ),
        "relative": orchestrator_allows(
            "Read", {"file_path": f"{png['id']}/shot.png"}, [], read_roots=roots
        ),
        "no_roots": orchestrator_allows("Read", {"file_path": png_path}, []),
    }
    assert policy == {
        "read_png": True, "read_escape": False, "glob_dir": False,
        "grep_dir": False, "relative": False, "no_roots": False,
    }  # fmt: skip
    # The production brain is wired with the attachments dir as its root.
    brain = app_module.claude_brain_factory(w.config)(w.brain.tools)
    ctx = ToolPermissionContext()

    async def can(tool: str, args: dict) -> bool:
        res = await brain._can_use_tool(tool, args, ctx)
        return res.behavior == "allow"

    wired = {
        "read_png": w.call(can, "Read", {"file_path": png_path}),
        "glob_dir": w.call(can, "Glob", {"pattern": "*", "path": str(root)}),
    }
    assert wired == {"read_png": True, "glob_dir": False}
    w.record(
        "5 the wake lists the files; Read only inside the dir",
        lines=lines,
        policy=policy,
        claude_brain=wired,
    )

    # 6. the delivery: the brief and the task body carry the attachments.
    w.wait(
        lambda: [c for c in w.brain_calls if c["tool"] == "create_delivery"],
        "the create_delivery call",
    )
    brief = w.brief()
    assert [x["id"] for x in brief["attachments"]] == good
    tid = w.workflow()["task_id"]
    body = w.call(w.core.get_task, tid).body
    rel = {u["id"]: f".switchboard/attachments/{u['id']}-{u['name']}" for u in up}
    for i in good:
        assert rel[i] in body
    w.record(
        "6 the brief and the task body",
        brief_attachments=brief["attachments"],
        body_lines=[
            line
            for line in body.splitlines()
            if "attach" in line.lower() or ".switchboard/attachments/" in line
        ],
    )

    # 7. the plan workspace holds identical copies.
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    plan_ws = a.workspace(prun)
    want = sorted(
        ([f"{u['id']}-{u['name']}", _sha(d)[:12]]
         for u, (_, d, _) in zip(up, files, strict=True) if u["id"] in good),
        key=lambda c: c[0].split("-", 1)[-1],
    )  # fmt: skip
    assert ws_copies(plan_ws) == want
    _, plan_prompt = w.fake("claude").started[-1]
    assert ".switchboard/attachments/" in plan_prompt
    a.plan(prun, criteria=["The notes are documented"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    w.record("7 the plan workspace", copies=ws_copies(plan_ws))

    # 8. the build worktree: copies present, never in git status.
    build = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(build), "the build run row")
    build_ws = a.workspace(brun)
    assert ws_copies(build_ws) == want
    status = git("status", "--porcelain", "--untracked-files=all", cwd=build_ws)
    assert "attachments" not in status
    a.build(brun, files={"docs/notes.md": "# Notes\n"}, message="docs: notes")
    w.record(
        "8 the build worktree",
        copies=ws_copies(build_ws),
        git_status=status.splitlines(),
    )

    # 9. a stored file changed behind Core's back: not copied for the review.
    (root / pdf["id"] / pdf["name"]).write_bytes(b"%PDF-1.4 tampered\n")
    events_before = len(_skipped(w))
    a.finish(brun)
    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    rrun = w.wait(lambda: w.run_of(review), "the review run row")
    review_ws = a.workspace(rrun)
    copies = ws_copies(review_ws)
    assert f"{pdf['id']}-spec.pdf" not in [c[0] for c in copies]
    assert len(copies) == 3
    skipped = _skipped(w)[events_before:]
    assert [(e["attachment_id"], e["step_id"]) for e in skipped] == [
        (pdf["id"], review["id"])
    ]
    _, review_prompt = w.fake("codex").started[-1]
    assert ".switchboard/attachments/" in review_prompt
    a.review(rrun, verdict="approved")
    a.finish(rrun)
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    w.record(
        "9 a tampered file is skipped; the delivery finishes",
        copies=copies,
        skipped=[
            {k: e[k] for k in ("attachment_id", "reason", "step_id")} for e in skipped
        ],
        workflow=w.workflow()["status"],
    )

    # 10. a restart replays the message with its attachment lines.
    rowid = w.call(w.core.message_rowid, msg_id)
    w.call(w.core.set_kv, LAST_USER_MSG_KEY, str(rowid - 1))
    deliveries = _deliveries(w)
    before = len(w.brain_prompts)
    w.restart()
    w.wait(lambda: len(w.brain_prompts) > before, "the replayed wake")
    replayed = w.brain_prompts[before]
    assert msg_id in replayed
    assert attachment_lines(replayed) == lines
    w.settle()
    assert _deliveries(w) == deliveries  # no second delivery
    w.record(
        "10 replayed after a restart",
        same_lines=attachment_lines(replayed) == lines,
        deliveries=len(deliveries),
    )

    # 11. 25 hours on: staged files never sent are swept by the next upload.
    w.clock.advance(timedelta(hours=25))
    r = upload(w, "later.txt", b"later\n", "text/plain")
    assert r.status_code == 201
    left = rows(w)
    ids = {x["id"] for x in left}
    assert html["id"] not in ids and passwd["id"] not in ids
    assert not (root / html["id"]).exists() and not (root / passwd["id"]).exists()
    assert set(good) <= ids and r.json()["id"] in ids
    w.record(
        "11 staged files swept after 24 h",
        rows=[[x["id"], x["message_id"] is not None, x["kind"]] for x in left],
        on_disk=on_disk(root),
    )


def _skipped(w: World) -> list[dict]:
    return w.call(
        lambda: [
            json.loads(r["data_json"])
            for r in w.core.conn.execute(
                "SELECT data_json FROM events WHERE kind = 'step.attachment_skipped'"
                " ORDER BY id"
            )
        ]
    )


def _deliveries(w: World) -> list[str]:
    return w.call(
        lambda: [
            r["id"]
            for r in w.core.conn.execute("SELECT id FROM workflows ORDER BY rowid")
        ]
    )


# --- correction cycle 1 ----------------------------------------------------------
#
# Ways it can fail, written before the fixes (packets p2, p3, p4):
# 10. (p2) a long multibyte name is stored but its `<id>-<name>` workspace copy
#     (or its temporary file) passes the 255-byte component limit, so the
#     agents never get the file;
# 11. (p3) a near-limit conversation with files on several messages pushes
#     the `## Attachments` lines past the task body's cut: the brief keeps a
#     file the body does not name;
# 12. (p4) a send naming one good and one bad id claims the good one (or
#     records the message) before it is refused;
# 13. (p4) an upload interrupted mid-body, a crash between the final rename
#     and the row, or a crash between a staged delete and its files leaves
#     files that nothing ever removes;
# 14. (p4) a send and a delete of the same staged file both win.

CJK = "文" * 80 + ".txt"  # 244 UTF-8 bytes: a valid Linux file name
EMOJI = "\U0001f600" * 120 + ".txt"  # past any filesystem's limit
FILLER = "The operator explains the change in detail. "


def send(w: World, text: str, ids: list[str]) -> str:
    """POST /api/chat and wait for its wake; the message id."""
    before = len(w.brain_prompts)
    r = w.api("POST", "/api/chat", json={"text": text, "attachment_ids": ids})
    assert r.status_code == 202, r.text
    w.wait(lambda: len(w.brain_prompts) > before, "the wake")
    return w.call(
        lambda: w.core.conn.execute(
            "SELECT id FROM messages WHERE direction = 'user_to_orch'"
            " ORDER BY rowid DESC LIMIT 1"
        ).fetchone()["id"]
    )


def test_attachments_limits(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        _limits(w, Agents(w))
    finally:
        w.stop()
    w.write_artifact("attachments_limits")


def _limits(w: World, a: Agents) -> None:
    from switchboard.workflow import intake

    root = w.config.settings.attachments_dir

    # 10. long Unicode names: stored, shortened to fit with the `<id>-` prefix.
    names = {}
    uni = []
    for raw in (CJK, EMOJI):
        r = upload(w, raw, raw.encode() + b"\n", "text/plain")
        assert r.status_code == 201, r.text
        got = r.json()
        uni.append(got)
        component = f"{got['id']}-{got['name']}".encode()
        assert len(got["name"].encode()) <= attachments.NAME_BYTES
        assert len(component) <= 255
        assert (root / got["id"] / got["name"]).read_bytes() == raw.encode() + b"\n"
        names[raw[:3]] = {
            "name": got["name"],
            "bytes": len(got["name"].encode()),
            "workspace_component_bytes": len(component),
        }
    assert names[CJK[:3]]["name"].endswith(".txt") and names[EMOJI[:3]]["name"]
    w.record("10 long Unicode names fit the store and the workspace", names=names)

    # 11. a near-limit conversation: 7 messages of ~4,200 characters with ten
    # long-named files each, then the delivery request with the two above.
    first = None
    sent: list[dict] = []
    for i in range(7):
        ids = []
        for j in range(10):
            name = f"context-{i}-{j}-" + "x" * 100 + ".txt"
            r = upload(w, name, f"file {i} {j}\n".encode(), "text/plain")
            assert r.status_code == 201, r.text
            ids.append(r.json()["id"])
            sent.append(r.json())
        text = f"Message {i}. " + FILLER * 93
        mid = send(w, text, ids)
        first = first or mid
    w.brain_script["deliver_from"] = first
    send(w, "deliver: document the context files in app", [u["id"] for u in uni])
    w.wait(
        lambda: [c for c in w.brain_calls if c["tool"] == "create_delivery"],
        "the create_delivery call",
    )
    brief = w.brief()
    kept = brief["attachments"]
    tid = w.workflow()["task_id"]
    body = w.call(w.core.get_task, tid).body
    assert len(body) <= intake.BODY_BUDGET
    assert "(cut: the rest is in the stored brief)" in body  # the prose was cut
    missing = [x["id"] for x in kept if f"{x['id']}-{x['name']}" not in body]
    assert missing == []
    assert len(kept) + brief["attachments_omitted"] == len(sent) + len(uni)
    assert brief["attachments_omitted"] > 0  # the oldest files did not fit
    assert {u["id"] for u in uni} <= {x["id"] for x in kept}
    w.record(
        "11 every kept file is named in the cut task body",
        transcript=len(brief["transcript"]),
        kept=len(kept),
        omitted=brief["attachments_omitted"],
        body_within_budget=len(body) <= intake.BODY_BUDGET,
        manifest_tail=body.splitlines()[-3:],
    )

    # 10, 11: the copies, with matching hashes, in every agent workspace.
    want = {f"{x['id']}-{x['name']}": x["sha256"][:12] for x in kept}

    def check(ws: Path) -> dict:
        got = dict(ws_copies(ws))
        assert got == want, sorted(set(want) ^ set(got))
        return {n: got[f"{u['id']}-{n}"] for u in uni for n in [u["name"]]}

    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    copies = {"plan": check(a.workspace(prun))}
    a.plan(prun, criteria=["The context files are documented"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
    build = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(build), "the build run row")
    copies["build"] = check(a.workspace(brun))
    a.build(brun, files={"docs/context.md": "# Context\n"}, message="docs: context")
    a.finish(brun)
    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    rrun = w.wait(lambda: w.run_of(review), "the review run row")
    copies["review"] = check(a.workspace(rrun))
    assert _skipped(w) == []
    w.record(
        "12 plan, build and review hold every kept file",
        unicode_copies=copies,
        files_per_workspace=len(want),
        skipped=0,
    )


def test_attachments_failures(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        _failures(w, monkeypatch)
    finally:
        w.stop()
    w.write_artifact("attachments_failures")


def _count(w: World, sql: str) -> int:
    return w.call(lambda: w.core.conn.execute(sql).fetchone()[0])


@contextlib.contextmanager
def crash(target: object, name: str, stand_in: object):
    """`target.name` is `stand_in` inside the block (a crash at that point:
    the code after it never ran), restored after."""
    real = getattr(target, name)
    setattr(target, name, stand_in)
    try:
        yield
    finally:
        setattr(target, name, real)


def _no_cleanup(*_a: object) -> None:
    return None


def _died(*_a: object, **_k: object) -> None:
    raise RuntimeError("the daemon died here")


def _failures(w: World, monkeypatch) -> None:
    import os

    import pytest

    root = w.config.settings.attachments_dir

    def new(name: str) -> str:
        r = upload(w, name, name.encode(), "text/plain")
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def owner(att_id: str) -> str | None:
        return w.call(lambda: w.core.get_attachment(att_id).message_id)

    def writes() -> dict:
        return {
            "messages": _count(w, "SELECT COUNT(*) FROM messages"),
            "recorded": _count(
                w, "SELECT COUNT(*) FROM events WHERE kind = 'message.recorded'"
            ),
            "claimed": _count(
                w, "SELECT COUNT(*) FROM attachments WHERE message_id IS NOT NULL"
            ),
        }

    def dirs() -> set[str]:
        return {p.name for p in root.iterdir()} if root.exists() else set()

    def aged(att_id: str) -> None:
        # The daemon's clock is the test's: a crash leaves its files with the
        # mtime of that moment.
        at = w.clock.now.timestamp()
        os.utime(root / att_id, (at, at))

    # 12. mixed-validity sends: refused with nothing written or claimed.
    good = new("good.txt")
    sent_id = new("sent.txt")
    send(w, "first", [sent_id])
    before, sent_owner = writes(), owner(sent_id)
    mixed = {
        "unknown": w.api(
            "POST", "/api/chat",
            json={"text": "x", "attachment_ids": [good, "a_000000000000"]},
        ).status_code,
        "already_sent": w.api(
            "POST", "/api/chat", json={"text": "x", "attachment_ids": [good, sent_id]}
        ).status_code,
    }  # fmt: skip
    assert mixed == {"unknown": 422, "already_sent": 422}
    assert writes() == before
    assert owner(good) is None and owner(sent_id) == sent_owner is not None
    w.record(
        "12 a send with one bad id writes and claims nothing",
        statuses=mixed,
        unchanged=writes() == before,
        good_still_staged=owner(good) is None,
        sent_owner_unchanged=owner(sent_id) == sent_owner,
    )

    # 13a. an upload interrupted mid-body leaves no file and no row.
    dirs_before, rows_before = dirs(), rows(w)

    async def interrupted() -> str:
        parts = iter(
            [{"type": "http.request", "body": b"x" * 4096, "more_body": True}]
        )

        async def receive() -> dict:
            return next(parts, {"type": "http.disconnect"})

        async def respond(message: dict) -> None:
            return None

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": "/api/attachments",
            "raw_path": b"/api/attachments", "query_string": b"name=cut.bin",
            "root_path": "", "client": ("testclient", 50000),
            "server": ("testserver", 80), "state": {},
            "headers": [
                (b"host", b"testserver"),
                (b"tailscale-user-login", b"me@example.com"),
                (b"content-type", b"application/octet-stream"),
            ],
        }  # fmt: skip
        try:
            await w.app(scope, receive, respond)
        except Exception as exc:  # the disconnect reaches the server's handler
            return type(exc).__name__
        return "answered"

    outcome = w.call(interrupted)
    assert dirs() == dirs_before and rows(w) == rows_before

    # 13b. the daemon dies after the final rename, before the row is written.
    with (
        crash(attachments, "discard", _no_cleanup),  # no cleanup ran either
        crash(w.core, "stage_attachment", _died),
        pytest.raises(RuntimeError),
    ):
        upload(w, "renamed.txt", b"renamed\n", "text/plain")
    [crashed_upload] = dirs() - dirs_before
    assert (root / crashed_upload / "renamed.txt").exists()
    assert crashed_upload not in {r["id"] for r in rows(w)}
    aged(crashed_upload)

    # 13c. the daemon dies after a staged delete commits, before its files go.
    gone = new("deleted.txt")
    with crash(attachments, "discard", _no_cleanup):
        assert w.api("DELETE", f"/api/attachments/{gone}").status_code == 204
    assert gone in dirs() and gone not in {r["id"] for r in rows(w)}
    aged(gone)

    # 14. competing mutations: whichever lands first wins, the other refuses.
    first_send = new("send-first.txt")
    send(w, "send wins", [first_send])
    lost_delete = w.api("DELETE", f"/api/attachments/{first_send}").status_code
    first_delete = new("delete-first.txt")
    won_delete = w.api("DELETE", f"/api/attachments/{first_delete}").status_code
    msgs = writes()["messages"]
    lost_send = w.api(
        "POST", "/api/chat", json={"text": "late", "attachment_ids": [first_delete]}
    ).status_code
    assert (lost_delete, won_delete, lost_send) == (409, 204, 422)
    assert owner(first_send) is not None and (root / first_send).exists()
    assert first_delete not in dirs() and writes()["messages"] == msgs
    # A fresh orphan survives an upload's sweep: an upload may be under way.
    assert {crashed_upload, gone} <= dirs()
    w.record(
        "13 interrupted and crashed storage, then 14 the races",
        interrupted={"outcome": outcome, "left_nothing": True},
        crashed_upload={"files_kept": True, "row": False},
        crashed_delete={"files_kept": True, "row": False},
        races={
            "send_then_delete": lost_delete,
            "delete_then_send": [won_delete, lost_send],
        },
        fresh_orphans_survive_a_sweep=True,
    )

    # 13 recovery: a day on, the restarted daemon's sweep removes both.
    w.clock.advance(timedelta(hours=25))
    w.restart()
    root = w.config.settings.attachments_dir
    w.wait(
        lambda: not ({crashed_upload, gone} & dirs()), "the boot sweep of orphans"
    )
    # And the upload-time sweep removes one left after a later crash.
    late = new("late-crash.txt")
    with crash(attachments, "discard", _no_cleanup):
        assert w.api("DELETE", f"/api/attachments/{late}").status_code == 204
    aged(late)
    w.clock.advance(timedelta(hours=25))
    survivor = new("after.txt")
    assert late not in dirs()
    known = {r["id"] for r in rows(w)}
    assert dirs() <= known  # no orphan survives
    assert {sent_id, first_send, survivor} <= known
    w.record(
        "15 recovery: the boot sweep and the upload sweep remove every orphan",
        boot_sweep_removed=2,
        upload_sweep_removed=1,
        orphans_left=sorted(dirs() - known),
    )
