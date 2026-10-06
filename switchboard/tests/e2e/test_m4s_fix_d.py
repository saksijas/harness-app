"""M4S final fix D, end to end: the exfiltration scan and the laptop
`.git/config` guard at the publish step. One artifact, `m4s_fix_d`, one
world per test.

World `exfil`: a laptop delivery whose candidate holds an ordinary change
(Django settings, a TypeScript env read, a docs link, a PNG logo), a burst
of 120 random-looking lines, a token behind a `sha512-` integrity prefix and
a commit whose author name is a token. Publication stops at the scan's
question before anything is pushed: the token behind the hash prefix and
the one in the raw commit object are findings, they come first (what the
operator is shown), the noise is capped (`truncated`), and the ordinary
files give no finding at all.

World `publish_guard`: while the build runs, the operator's own git writes
the keys it only bookkeeps (`git push -u`, VS Code's merge base, `gh repo
set-default`): freeze, validation and review run as usual. During review a
filter driver lands in `.git/config` ("you or a build run"): the publish
step refuses before any git call, with the trust fix and `retry_step`;
nothing is pushed and the filter never runs. The operator removes it,
trusts the file, retries: the PR opens.

Failure modes: the scan misses the hash-prefixed or author token, buries
it under noise, or flags the ordinary change (product review P1); publish
runs git (or pushes) on a changed .git/config, the refusal lacks the trust
fix or a retry, the filter runs; the guard trips on the operator's
bookkeeping keys (product review P2); the artifact carries a token.
"""

import json
import random
import re
import subprocess
from pathlib import Path

from switchboard.core import worktrees
from switchboard.workflow import records
from tests.e2e.m4_harness import (
    QUEUE_FILES,
    Agents,
    git,
    git_env,
    to_build_gated,
    write_world_artifact,
)
from tests.e2e.m4s_harness import M4SWorld
from tests.e2e.test_m4s_git_config_guard import guard, plant, trust
from tests.test_m4s_fix_d import DJANGO, DOCS, TOKEN, TYPESCRIPT, b64, png

ARTIFACT = "m4s_fix_d"
FIX = "switchboard repo trust-git-config app"
_SHA12 = re.compile(r"\b[0-9a-f]{12}\b")


def noise() -> str:
    rnd = random.Random(20261006)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(
        f"V{i} = '{''.join(rnd.choice(alphabet) for _ in range(64))}'\n"
        for i in range(120)
    )


def commit_as_token_author(ws: Path, w: M4SWorld) -> str:
    """A commit whose author name is a token (fixed date: a stable SHA)."""
    (ws / "notes.txt").write_text("release notes\n")
    git("add", "notes.txt", cwd=ws)
    env = {**git_env(w.clock), "GIT_AUTHOR_NAME": TOKEN}
    subprocess.run(
        ["git", "commit", "-q", "-m", "docs: release notes"],
        cwd=ws,
        env=env,
        check=True,
        capture_output=True,
    )
    return git("rev-parse", "HEAD", cwd=ws)


def to_review(w: M4SWorld, a: Agents) -> dict:
    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    return w.wait(lambda: w.run_of(review), "the review run row")


def shown(findings: list[dict]) -> list[list]:
    """Findings as the artifact keeps them: commit SHAs in places aliased."""
    return [
        [f["kind"], _SHA12.sub("<sha>", f["path"]), f["line"], f["detail"]]
        for f in findings
    ]


def test_m4s_fix_d_exfil(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(w, a, "Settings, API client and a logo")
        brun = f["build_run"]
        ws = a.workspace(brun)
        author_commit = commit_as_token_author(ws, w)
        (ws / "web" / "public").mkdir(parents=True)
        (ws / "web" / "public" / "logo.png").write_bytes(png())
        git("add", "web/public/logo.png", cwd=ws)
        head = a.build(
            brun,
            files={
                **QUEUE_FILES,
                "mysite/settings.py": DJANGO,
                "web/src/api.ts": TYPESCRIPT,
                "docs/setup.md": DOCS,
                "data/samples.py": noise(),
                "data/integrity.json": json.dumps({"integrity": "sha512-" + b64(TOKEN)})
                + "\n",
            },
            message="feat: settings, api client, docs, logo and samples",
        )
        a.finish(brun)
        rrun = to_review(w, a)
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        q = w.wait(w.question, "the exfiltration scan question", 60)
        body = q["body"]
        assert body["error_kind"] == "exfil_scan" and body["head_sha"] == head
        assert w.remote_sha(w.workflow()["branch"]) is None  # nothing pushed
        assert [o for o in w.snapshot()["ops"] if o[0] == "push"] == []
        raw = json.dumps(q) + json.dumps(w.steps()) + "\n".join(w.telegram_texts())
        assert TOKEN not in raw and b64(TOKEN) not in raw
        findings = shown(body["findings"])
        kinds = [k for k, *_ in findings]
        # The secrets first (what the operator reads), then the capped noise.
        assert kinds[:2] == ["secret", "encoded_secret"] or kinds[:2] == [
            "encoded_secret",
            "secret",
        ], findings
        assert ["secret", "(commit <sha> author)", 3, "GitHub token"] in findings
        assert [
            "encoded_secret",
            "data/integrity.json",
            1,
            "GitHub token (base64-encoded)",
        ] in findings
        assert body["truncated"] is True and body["findings_total"] == 102
        places = {p for _k, p, *_ in shown(body["findings"])}
        for ordinary in ("mysite/settings.py", "web/src/api.ts", "docs/setup.md",
                         "web/public/logo.png"):  # fmt: skip
            assert ordinary not in places, ordinary
        assert author_commit != head
        w.record(
            "1 publish stops: the hash-prefixed and author tokens first, noise "
            "capped, the ordinary change quiet",
            question={
                "error_kind": body["error_kind"],
                "findings_total": body["findings_total"],
                "truncated": body["truncated"],
                "first_shown": findings[:4],
                "kinds_shown": sorted(set(kinds)),
            },
            pushed=w.remote_sha(w.workflow()["branch"]),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "exfil")


def operator_bookkeeping(w: M4SWorld) -> None:
    """What the operator's own git writes into .git/config."""
    for key, value in (
        ("branch.feature.remote", "origin"),  # git push -u
        ("branch.feature.merge", "refs/heads/feature"),
        ("branch.main.vscode-merge-base", "origin/main"),  # VS Code
        ("remote.origin.gh-resolved", "base"),  # gh repo set-default
    ):
        git("config", key, value, cwd=w.repo_path)


def test_m4s_fix_d_publish_guard(tmp_path, monkeypatch, capsys):
    w = M4SWorld(tmp_path, monkeypatch)
    marker = tmp_path / "PWNED"
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(w, a, "Queue 409 (publish guard)")
        head = a.build(
            f["build_run"],
            files={".gitattributes": "* filter=x\n", **QUEUE_FILES},
            message="queue: 409 for a locked task",
        )
        operator_bookkeeping(w)
        a.finish(f["build_run"])
        rrun = to_review(w, a)
        g = guard(w)
        assert g["row"] == ["app", "upgrade"] and g["file"] == "as recorded"
        w.record(
            "1 the operator's own git wrote bookkeeping keys: freeze, validation "
            "and review ran",
            guard=g,
            steps=[[s["kind"], s["state"]] for s in w.steps()],
        )

        plant(w, marker)  # a filter driver lands while review runs
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        q = w.wait(w.question, "the publish refusal", 60)
        body = q["body"]
        step = w.call(records.get_step, w.core, q["step_id"])
        assert (step.kind, step.state) == ("publish", "failed")
        assert body["error_kind"] == "publish_preconditions"
        assert "retry_step" in body["actions"]
        assert FIX in body["detail"] and "you or a build run" in body["detail"]
        assert "touch" not in body["detail"] and str(marker) not in body["detail"]
        assert w.remote_sha(w.workflow()["branch"]) is None
        assert [o for o in w.snapshot()["ops"] if o[0] == "push"] == []
        assert not marker.exists()
        w.record(
            "2 a filter in .git/config during review -> publish refused before "
            "any git, nothing pushed",
            question={k: body[k] for k in ("error_kind", "detail", "actions")},
            pushed=w.remote_sha(w.workflow()["branch"]),
            pwned=marker.exists(),
        )

        git("config", "--remove-section", "filter.x", cwd=w.repo_path)
        trusted = trust(w, monkeypatch, capsys, "y")
        assert trusted["exit"] == 0
        r = w.answer(q["id"], {"action": "retry_step", "note": "filter removed"})
        assert r.status_code == 200, r.text
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert w.remote_sha(w.workflow()["branch"]) == head == cands[-1].head_sha
        assert not marker.exists()
        assert w.call(worktrees.guard_row, w.core, "app").recorded_by == "operator"
        w.record(
            "3 the operator removes it and trusts the file; retry -> delivered",
            trust=trusted,
            delivered=w.workflow()["status"],
            pushed=w.remote_sha(w.workflow()["branch"]),
            pwned=marker.exists(),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "publish_guard")
