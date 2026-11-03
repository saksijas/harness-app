"""047 Task 7: publish, send as task and refresh, end to end (spec §6; plan
D5-D7). One artifact, `jam_publish`.

Failure modes, written before the code (AGENTS.md):
1. publishing a version puts another version's text in the file, opens a
   second PR for the same output, or force-pushes; publishing it again
   pushes anything;
2. a draft carrying a secret is pushed or opened;
3. a roadmap item is published into a repo without the roadmap file, or is
   numbered wrong, or lands after `## Done`, or a second version adds a
   second item instead of replacing it;
4. send as task does not reach the orchestrator as the operator's message
   with the draft fenced, or starts a run in the jam;
5. refresh moves the checkout under a working agent, or the next turn is not
   told the checkout moved, or the new checkout is not at the new commit;
6. an unformatted draft can be published.
"""

import json
from pathlib import Path

from switchboard.jams import prompt as jam_prompt
from switchboard.security.published import canaries
from tests.e2e.jam_harness import JamWorld
from tests.e2e.m4_harness import commit_files, git

ARTIFACT = "jam_publish"
README = (
    "# Roadmap\n\n## Phase 7\n\n### 049 — Install an MCP server\n\nOld item.\n\n"
    "## Done (removed from this plan)\n\n- 001 shipped\n"
)


def output(kind, title, md):
    body = json.dumps(
        {
            "schema": "switchboard.jam_output/1",
            "kind": kind,
            "title": title,
            "slug": title.lower().replace(" ", "-"),
            "markdown": md,
        }
    )
    return f"```json\n{body}\n```"


def bare_show(w: JamWorld, rev: str) -> str:
    return git("--git-dir", str(w.bare), "show", rev, cwd=w.tmp)


def bare_count(w: JamWorld, rev: str) -> int:
    return int(git("--git-dir", str(w.bare), "rev-list", "--count", rev, cwd=w.tmp))


def distilled(w: JamWorld, j: str, kind: str, title: str, md: str) -> dict:
    r = w.api("POST", f"/api/jams/{j}/distil", json={"kind": kind})
    assert r.status_code == 202, r.text
    w.reply(j, output(kind, title, md))
    return w.detail(j)["outputs"][-1]


def publish(w: JamWorld, j: str, o: dict, version: int, allow=None):
    body = {"version": version}
    if allow is not None:
        body["allow_findings"] = allow
    return w.api("POST", f"/api/jams/{j}/outputs/{o['output_id']}/publish", json=body)


def test_jam_publish(tmp_path, monkeypatch):
    w = JamWorld(tmp_path, monkeypatch)
    w.start()
    j = w.jam("Priorities")
    w.say(j, "Should the queue have priorities?")
    w.reply(j, "Two levels would do.")
    spec = distilled(w, j, "spec", "Queue priorities", "# Queue priorities\n\nv1\n")
    r = w.api(
        "POST",
        f"/api/jams/{j}/messages",
        json={"text": "add a section", "revising": spec["output_id"]},
    )
    assert r.status_code == 202, r.text
    w.reply(j, output("spec", "Queue priorities", "# Queue priorities\n\nv2\n"))

    # 1. publish v2: one draft PR, one file with v2
    r = publish(w, j, spec, 2)
    assert r.status_code == 200, r.text
    got = r.json()
    branch, path = got["branch"], got["path"]
    assert branch == f"sb/jam-{j}-{spec['output_id']}"
    assert path.startswith("docs/") and path.endswith("-queue-priorities-design.md")
    assert got["status"] == "published" and got["pr_url"]
    assert bare_show(w, f"{branch}:{path}") == "# Queue priorities\n\nv2"
    assert [p["isDraft"] for p in w.prs()] == [True]
    commits = bare_count(w, f"main..{branch}")
    # 1. again: nothing pushed; v1: one more commit, same PR, v1's text
    assert publish(w, j, spec, 2).status_code == 200
    assert bare_count(w, f"main..{branch}") == commits
    assert publish(w, j, spec, 1).status_code == 200
    assert bare_count(w, f"main..{branch}") == commits + 1
    assert bare_show(w, f"{branch}:{path}") == "# Queue priorities\n\nv1"
    assert len(w.prs()) == 1
    w.record("spec published", path=path, commits=bare_count(w, f"main..{branch}"))

    # 2. a secret in the draft: refused, nothing pushed
    leak = distilled(w, j, "note", "Leaky", f"# Leaky\n\ntoken: {canaries()[0]}\n")
    r = publish(w, j, leak, 1)
    assert r.status_code == 409, r.text
    assert "pre-PR scan" in r.json()["detail"]["message"]
    assert canaries()[0] not in r.text
    assert w.remote_sha(f"sb/jam-{j}-{leak['output_id']}") is None
    w.record("secret refused", status=409)

    # 3. a roadmap item into a repo without the roadmap file
    item = distilled(
        w, j, "roadmap", "Queue priorities",
        "### NNN — Queue priorities\n\n**Status:** idea.\n",
    )  # fmt: skip
    r = publish(w, j, item, 1)
    assert r.status_code == 409 and "no docs/superpowers" in r.text, r.text

    # the repo gets a roadmap (and main moves on)
    commit_files(
        w.repo_path, {"docs/superpowers/followups/README.md": README}, "roadmap",
        w.clock,
    )  # fmt: skip
    git("push", "-q", str(w.bare), "HEAD:refs/heads/main", cwd=w.repo_path)
    new_main = w.remote_sha("main")
    r = publish(w, j, item, 1)
    assert r.status_code == 200, r.text
    rb = r.json()["branch"]
    text = bare_show(w, f"{rb}:docs/superpowers/followups/README.md")
    assert "### 050 — Queue priorities" in text
    assert text.index("### 050") < text.index("## Done")
    assert text.index("### 049") < text.index("### 050")
    # a second version replaces the item, keeps its number
    r = w.api(
        "POST", f"/api/jams/{j}/messages",
        json={"text": "say why", "revising": item["output_id"]},
    )  # fmt: skip
    assert r.status_code == 202, r.text
    w.reply(j, output("roadmap", "Queue priorities", "### X — Q\n\nBecause.\n"))
    assert publish(w, j, item, 2).status_code == 200
    text = bare_show(w, f"{rb}:docs/superpowers/followups/README.md")
    assert text.count("### 050 — Queue priorities") == 1 and "Because." in text
    assert "**Status:** idea." not in text
    w.record("roadmap item", number="050", replaced=True)

    # 6. an unformatted draft cannot be published
    w.api("POST", f"/api/jams/{j}/distil", json={"kind": "note"})
    w.reply(j, "no json")
    w.reply(j, "no json again")
    raw = w.detail(j)["outputs"][-1]
    assert raw["unformatted"]
    assert publish(w, j, raw, 1).status_code == 409

    # 4. send as task: the operator's message to the orchestrator
    runs = len(w.runs(j))
    wakes = len(w.brain_prompts)
    r = w.api(
        "POST", f"/api/jams/{j}/outputs/{spec['output_id']}/send", json={"version": 2}
    )
    assert r.status_code == 200 and r.json()["status"] in ("published", "sent")
    msgs = w.api("GET", "/api/conversation").json()["messages"]
    mine = [m for m in msgs if "Brief from jam" in (m.get("text") or "")]
    assert len(mine) == 1
    assert "<<<DATA jam_output" in mine[0]["text"] and "v2" in mine[0]["text"]
    w.wait(lambda: len(w.brain_prompts) > wakes, "the orchestrator's wake")
    assert len(w.runs(j)) == runs
    w.record("sent as task", messages=len(mine))

    # 5. refresh: refused while the agent answers; then the checkout moves
    w.say(j, "Now that main moved?")
    r = w.api("POST", f"/api/jams/{j}/refresh")
    assert r.status_code == 409 and "answering" in r.text
    w.reply(j, "Let me look.")
    old = w.run(j)
    r = w.api("POST", f"/api/jams/{j}/refresh")
    assert r.status_code == 200, r.text
    assert r.json()["base_sha"] == new_main
    assert w.call(w.core.get_run, old.id).status == "stopped"
    assert w.say(j, "Look again").status_code == 202
    nxt = w.run(j, len(w.runs(j)))
    how, _, text = w.opened(nxt.id)
    assert how == "resume"
    jam = w.detail(j)["jam"]
    assert text.startswith(jam_prompt.moved_line(type("J", (), jam)()))
    sha = git("rev-parse", "HEAD", cwd=Path(nxt.worktree))
    assert sha == new_main
    w.record("refreshed", base_sha=new_main, opened=how)
    w.write_artifact(ARTIFACT)
