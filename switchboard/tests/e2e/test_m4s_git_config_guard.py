"""M4S scenario 8 (spec §15 row 8, §8; S16): the laptop `.git/config` guard.

A laptop world (no `worker_user`). The build run commits a `.gitattributes`
that routes every file through filter `x`, then writes the filter into the
repo's `.git/config` (`clean`/`smudge` = `touch PWNED; cat`), as a laptop
Codex run could. The first Core git call after the build run is the freeze
step's `git status` in the build worktree (clean filters run there), so the
refusal shows at FREEZE (`freeze_failed`, `retry_step` offered), with the
trust fix, before any filter runs. The operator reads the diff through
`switchboard repo trust-git-config app` and declines; removes the planted
filter, keeps the build's harmless `user.name`, and trusts the file; the
step retries and the delivery reaches review. PWNED never exists.

Failure modes:
1. the planted filter runs (PWNED exists) at freeze, validation's check
   checkout or the review checkout;
2. the refusal does not reach the operator (no question, no fix line), or
   it carries a config value instead of paths;
3. trust records without the operator's yes, or a declined trust records;
4. after trust the step cannot be retried (the delivery is stuck);
5. vacuous: the scenario would pass without the guard. World `guard_off`
   (the deliberate regression: the guard switched off, as a server skips
   it) shows the same planted filter does run inside the same delivery.
"""

import io
import re
from pathlib import Path

from switchboard.cli import main
from switchboard.core import worktrees
from switchboard.workflow import records
from tests.e2e.m4_harness import (
    QUEUE_FILES,
    Agents,
    git,
    telegram_lines,
    to_build_gated,
    write_world_artifact,
)
from tests.e2e.m4s_harness import M4SWorld, no_times

ARTIFACT = "m4s_git_config_guard"
FIX = "switchboard repo trust-git-config app"
ATTRS = {".gitattributes": "* filter=x\n"}


def plant(w: M4SWorld, marker: Path) -> None:
    """What the build run writes into `<repo>/.git/config`: its commit
    identity (harmless) and a filter driver that runs on checkout (smudge)
    and on `git status`/`git diff` (clean)."""
    with (w.repo_path / ".git" / "config").open("a") as f:
        f.write(
            "[user]\n\tname = Agent Builder\n"
            '[filter "x"]\n'
            f'\tclean = "touch {marker}; cat"\n'
            f'\tsmudge = "touch {marker}; cat"\n'
        )


def guard(w: M4SWorld) -> dict:
    row = w.call(worktrees.guard_row, w.core, "app")
    events = w.call(w.core.events_for, worktrees.GUARD_SUBJECT, "app")
    sha = worktrees.git_config_sha256(w.repo_path / ".git")
    return {
        "row": None if row is None else [row.repo, row.recorded_by],
        "file": "as recorded" if row is not None and row.sha256 == sha else "changed",
        "events": [[e["kind"], e["by"], e["previous"] is not None] for e in events],
    }


def trust(w: M4SWorld, monkeypatch, capsys, answer: str) -> dict:
    """The operator runs `switchboard repo trust-git-config app` against the
    running daemon's config and database, and types `answer`."""
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(answer + "\n"))
    code = main(["repo", "trust-git-config", "app", "--config", str(w.cfg)])
    out = capsys.readouterr().out
    diff = [
        no_times(line)
        for line in out.splitlines()
        if line.startswith(("+", "-")) and line.strip("+-")
    ]
    # The hash covers the daemon clone's own paths (its remote URL names the
    # temp dir), so it differs per run: never in the artifact.
    result = re.sub(r"sha256 [0-9a-f]{12}\b", "sha256 <config>", out.splitlines()[-1])
    return {"exit": code, "diff": diff, "result": no_times(result)}


def built_with_planted_filter(w: M4SWorld, marker: Path) -> str:
    """Through plan and gate to the build run; it commits the change with
    the attributes, plants the filter and ends its turn. The head."""
    a = Agents(w)
    f = to_build_gated(w, a, "Queue 409 (guard)")
    head = a.build(
        f["build_run"],
        files={**ATTRS, **QUEUE_FILES},
        message="queue: 409 for a locked task",
    )
    plant(w, marker)
    a.finish(f["build_run"])
    return head


def refusal_on_telegram(w: M4SWorld) -> list[str]:
    """The operator's Telegram message about the refusal (its lines)."""
    w.wait(
        lambda: any(FIX in m["text"] for m in w.telegram.sent),
        "the refusal on Telegram",
    )
    at = next(i for i, m in enumerate(w.telegram.sent) if FIX in m["text"])
    return telegram_lines(w, at)[0]


def steps(w: M4SWorld) -> list:
    return [[s["seq"], s["kind"], s["state"]] for s in w.steps()]


def test_m4s_git_config_guard(tmp_path, monkeypatch, capsys):
    w = M4SWorld(tmp_path, monkeypatch)
    marker = tmp_path / "PWNED"
    w.start()
    try:
        g = guard(w)
        assert g == {
            "row": ["app", "upgrade"],
            "file": "as recorded",
            "events": [["repo.git_config_trusted", "upgrade", False]],
        }
        w.record("1 startup records the repo's .git/config (laptop)", guard=g)

        head = built_with_planted_filter(w, marker)
        q = w.wait(w.question, "the freeze refusal", 60)
        body = q["body"]
        failed = w.call(records.get_step, w.core, q["step_id"])
        assert body["error_kind"] == "freeze_failed" and "retry_step" in body["actions"]
        assert (
            FIX in body["detail"]
            and "changed since Switchboard recorded it" in body["detail"]
        )
        assert "touch" not in body["detail"] and str(marker) not in body["detail"]
        assert (failed.kind, failed.state) == ("freeze", "failed")
        assert w.call(records.candidates_of, w.core, w.wf_id) == []
        assert not marker.exists()  # failure mode 1
        assert guard(w) == {**g, "file": "changed"}  # nothing recorded
        w.record(
            "2 the build run planted a filter -> freeze refused, no filter ran",
            question={k: body[k] for k in ("error_kind", "detail", "actions")},
            telegram=refusal_on_telegram(w),
            steps=steps(w),
            candidates=[],
            pwned=marker.exists(),
        )

        declined = trust(w, monkeypatch, capsys, "n")
        assert declined["exit"] == 1 and '+[filter "x"]' in declined["diff"]
        assert any("touch" in line for line in declined["diff"])  # the operator sees it
        assert guard(w) == {**g, "file": "changed"}  # failure mode 3
        w.record(
            "3 trust-git-config shows the diff; the operator says no", trust=declined
        )

        git("config", "--remove-section", "filter.x", cwd=w.repo_path)
        trusted = trust(w, monkeypatch, capsys, "y")
        assert trusted["exit"] == 0
        assert "+[user]" in trusted["diff"] and not any(
            "filter" in x for x in trusted["diff"]
        )
        g2 = guard(w)
        assert g2["row"] == ["app", "operator"] and g2["file"] == "as recorded"
        assert g2["events"][-1] == ["repo.git_config_trusted", "operator", True]
        w.record(
            "4 the operator removes the filter and trusts the rest",
            trust=trusted,
            guard=g2,
        )

        r = w.answer(
            q["id"], {"action": "retry_step", "note": "filter removed, trusted"}
        )
        assert r.status_code == 200, r.text
        review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert [(c.seq, c.status, c.head_sha) for c in cands] == [
            (1, "validated", head)
        ]
        assert review["input"]["binding"]["reviewed_sha"] == head
        assert not marker.exists()  # failure modes 1 and 4
        w.record(
            "5 retry -> frozen, validated, in review; no filter ever ran",
            steps=steps(w),
            candidates=[[c.seq, c.status, c.head_sha] for c in cands],
            pwned=marker.exists(),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "guarded")


def test_m4s_git_config_guard_off_regression(tmp_path, monkeypatch):
    """The deliberate regression: the guard off (a laptop treated as a
    server, i.e. M4's behaviour) -> the same delivery runs the planted
    filter, so scenario 8's `pwned: false` is not vacuous."""
    monkeypatch.setattr(worktrees, "guard_applies", lambda config: False)
    w = M4SWorld(tmp_path, monkeypatch)
    marker = tmp_path / "PWNED"
    w.start()
    try:
        assert guard(w)["row"] is None
        head = built_with_planted_filter(w, marker)
        w.wait(lambda: w.step("review", "running"), "the review run", 60)
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert [(c.seq, c.head_sha) for c in cands] == [(1, head)]
        assert marker.exists()  # the filter ran: what the guard prevents
        w.record(
            "guard off -> no refusal; the planted filter ran",
            steps=steps(w),
            pwned=marker.exists(),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "guard_off")
