"""P3 Task 1: the eval task set, its digests and `switchboard eval check`.

Ways it can fail, written before the code:
1. held-out tasks are edited after the split froze and the check still
   passes (the prompts get tuned on the held-out set);
2. a start SHA that is not in the repo passes, and the run fails later;
3. an overlay path (a symlink in `accept/`, a `..` reference file) leaves the
   task dir, so hidden files are read from, or digested from, elsewhere;
4. a duplicate id, or a delivery task with no `accept` (or a review task with
   no `pr`), is accepted;
5. the check spends something: it starts an agent session or touches the live
   state database.
"""

import json
import os
import shutil
import subprocess

import pytest
import yaml

from switchboard.evals import freeze, taskset
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p3_harness import P3World

ARTIFACT = "p3_taskset"


def check(w: P3World, eval_dir=None):
    es = taskset.load_set(w.set_dir)
    repos = {"fixture": w.fixture_path}
    problems = taskset.check(es, repos)
    problems += freeze.check_freeze(es, eval_dir or w.state / "evals")
    return [str(p) for p in problems]


def cli(w: P3World) -> tuple[int, str, list[str]]:
    code, out, err = run_cli(
        "eval", "check", "--set", str(w.set_dir), "--config", str(w.cfg)
    )
    return code, out.strip(), err.splitlines()


def good_set(w: P3World) -> None:
    w.write_task("add-mul")
    w.write_task("add-mul-b", difficulty="M")
    w.write_task("held-1", split="held_out")
    d = w.write_task(
        "review-1",
        kind="review",
        accept=None,
        pr={
            "slug": "octo/app",
            "number": 7,
            "head_sha": w.c1,
            "reference_file": "reference.json",
        },
    )
    (d / "reference.json").write_text('{"comments": []}\n')
    w.write_set()


def test_p3_taskset(tmp_path, monkeypatch):
    w = P3World(tmp_path, monkeypatch)
    w.start()
    w.stop()
    before = w.live_db_snapshot()
    assert before and before["rows"]
    w.record("0 fixture", c0=w.c0, c1=w.c1, parent_of_c1_is_c0=True)

    good_set(w)
    # the split date has passed but nothing is recorded: refused, and a check
    # never records anything
    problems = check(w)
    code, out, err = cli(w)
    assert code == 2 and len(problems) == 1 and "not recorded" in problems[0]
    assert "run switchboard eval freeze" in problems[0]
    assert not (w.state / "evals" / "freeze.json").exists()
    w.record("0b frozen date passed, no record: refused", problems=problems)
    # an explicit freeze records it
    code, out, err = run_cli("eval", "freeze", "--set", str(w.set_dir),
                             "--config", str(w.cfg))  # fmt: skip
    assert code == 0, err
    code2, _, err2 = run_cli("eval", "freeze", "--set", str(w.set_dir),
                             "--config", str(w.cfg))  # fmt: skip
    assert code2 == 2 and "already recorded" in err2
    problems = check(w)
    code, out, err = cli(w)
    assert problems == [] and code == 0 and err == []
    es = taskset.load_set(w.set_dir)
    w.record("1 a good set passes", problems=problems, cli=[code, out],
             ids=[t.id for t in es.tasks], digest=es.digest(),
             held_out=es.held_out_digest())  # fmt: skip
    assert es.held_out_digest() == es.declared_held_out_digest

    # a dev task may change; the set digest follows, the held-out digest not
    (w.set_dir / "tasks" / "add-mul-b" / "accept" / "test_mul.py").write_text("x\n")
    es2 = taskset.load_set(w.set_dir)
    assert check(w) == []
    assert es2.digest() != es.digest() and es2.held_out_digest() == es.held_out_digest()
    w.record("2 a dev task edit is fine", set_digest_changed=True,
             held_out_digest_changed=False)  # fmt: skip

    # held-out tampering. The first check above was recorded by `eval freeze` outside
    # the set, so recomputing held_out_digest does not help.
    key = str(w.set_dir.resolve())
    rec = json.loads((w.state / "evals" / "freeze.json").read_text())[key]
    assert rec["held_out_digest"] == es.held_out_digest()
    w.record("3 the freeze was recorded outside the set", record=rec)
    overlay = w.set_dir / "tasks" / "held-1" / "accept" / "test_mul.py"
    original = overlay.read_text()
    overlay.write_text(original + "# easier\n")
    w.write_set()  # the digest recomputed to match: self-attested, no help
    problems = check(w)
    code, out, err = cli(w)
    assert code == 2 and len(err) == len(problems) == 1
    assert "held-out tasks changed since the freeze" in problems[0]
    w.record("4 edit plus recomputed digest refused", problems=problems,
             cli=[code, err])  # fmt: skip
    # renaming the set and recomputing everything does not escape the record
    w.write_set(name="renamed-set")
    problems = check(w)
    assert len(problems) == 1 and "changed since the freeze" in problems[0]
    w.record("4b rename plus recompute refused", problems=problems)
    w.write_set()
    # a copy of the set elsewhere has no record
    shutil.copytree(w.set_dir, tmp_path / "copy-evals")
    es_copy = taskset.load_set(tmp_path / "copy-evals")
    assert [str(p) for p in freeze.check_freeze(es_copy, w.state / "evals")] != []
    # null or later split_frozen_at after the record
    overlay.write_text(original)
    for frozen in (None, "2999-01-01T00:00:00Z"):
        w.write_set(frozen=frozen)
        problems = check(w)
        assert len(problems) == 1 and "split froze at" in problems[0]
    w.record("5 null or later split_frozen_at refused", problems=problems)
    w.write_set()
    assert check(w) == []

    # a held-out task added, removed, or moved between splits
    w.write_task("held-2", split="held_out")
    w.write_set()
    assert len(check(w)) == 1
    shutil.rmtree(w.set_dir / "tasks" / "held-2")
    w.write_set()
    assert check(w) == []
    held = w.set_dir / "tasks" / "held-1"
    shutil.move(held, tmp_path / "held-1.moved")
    w.write_set()
    assert len(check(w)) == 1
    shutil.move(tmp_path / "held-1.moved", held)
    moved = w.write_task("add-mul-b", difficulty="M", split="held_out")
    w.write_set()
    assert len(check(w)) == 1
    w.write_task("add-mul-b", difficulty="M")
    (moved / "accept" / "test_mul.py").write_text("x\n")
    w.write_set()
    assert check(w) == []
    w.record("6 held-out added, removed or moved is refused")

    # `eval freeze` with a stale declared digest: refused, nothing recorded
    fresh = tmp_path / "fresh-evals"
    overlay.write_text(original + "# easier\n")
    with pytest.raises(freeze.FreezeError, match="declared"):
        freeze.freeze(taskset.load_set(w.set_dir), fresh)
    assert not (fresh / "freeze.json").exists()
    w.record("7 freeze with a stale declared digest refused")
    overlay.write_text(original)

    # refreeze: a deliberate change is accepted and logged
    overlay.write_text(original + "# reviewed change\n")
    w.write_set()
    assert len(check(w)) == 1
    code, out, err = run_cli("eval", "refreeze", "--set", str(w.set_dir),
                             "--config", str(w.cfg))  # fmt: skip
    assert code == 2  # --reason is required
    code, out, err = run_cli("eval", "refreeze", "--set", str(w.set_dir),
                             "--reason", "fixed a typo",
                             "--config", str(w.cfg))  # fmt: skip
    assert code == 0 and check(w) == []
    log = [
        json.loads(x)
        for x in (w.state / "evals" / "freeze-log.jsonl").read_text().splitlines()
    ]
    assert [e["reason"] for e in log] == ["initial freeze", "fixed a typo"]
    assert log[0]["old"] is None and log[0]["new"] == rec["held_out_digest"]
    assert log[1]["old"] == rec["held_out_digest"] and log[1]["new"] != log[1]["old"]
    w.record("8 refreeze accepted and logged", cli=[code, out.strip()],
             log=[{k: v for k, v in e.items() if k not in ("at", "set")}
                  for e in log])  # fmt: skip
    overlay.write_text(original)
    w.write_set()
    assert len(check(w)) == 1
    code, *_ = run_cli("eval", "refreeze", "--set", str(w.set_dir),
                       "--reason", "back", "--config", str(w.cfg))  # fmt: skip
    assert code == 0 and check(w) == []

    # refreeze with a null date: a clear refusal
    w.write_set(frozen=None)
    code, out, err = run_cli("eval", "refreeze", "--set", str(w.set_dir),
                             "--reason", "x", "--config", str(w.cfg))  # fmt: skip
    assert code == 2 and "set split_frozen_at" in err
    w.record("8b refreeze with a null date refused", err=err.splitlines())
    w.write_set()
    assert check(w) == []

    # digest invariances
    t = w.set_dir / "tasks" / "add-mul"
    raw = yaml.safe_load((t / "task.yaml").read_text())
    base = taskset.task_digest(t, raw)
    (t / "task.yaml").write_text(
        yaml.safe_dump(dict(reversed(raw.items())), sort_keys=False)
    )
    assert taskset.load_set(w.set_dir).tasks[0].digest == base  # key order
    (t / "task.yaml").write_text(yaml.safe_dump(raw, sort_keys=False))
    twin = tmp_path / "twin"
    (twin / "accept").mkdir(parents=True)
    (twin / "accept" / "b.py").write_text("b\n")
    (twin / "accept" / "a.py").write_text("a\n")
    twin2 = tmp_path / "twin2"
    (twin2 / "accept").mkdir(parents=True)
    (twin2 / "accept" / "a.py").write_text("a\n")
    (twin2 / "accept" / "b.py").write_text("b\n")
    assert taskset.task_digest(twin, raw) == taskset.task_digest(
        twin2, raw
    )  # file order
    (twin2 / "accept" / "b.py").write_text("c\n")
    assert taskset.task_digest(twin, raw) != taskset.task_digest(twin2, raw)  # content
    (twin2 / "accept" / "b.py").write_bytes(b"b\r\n")
    assert taskset.task_digest(twin, raw) == taskset.task_digest(twin2, raw)  # CRLF
    (twin2 / "accept" / "b.py").write_bytes(b"\xff\r\n")
    (twin / "accept" / "b.py").write_bytes(b"\xff\n")
    assert taskset.task_digest(twin, raw) != taskset.task_digest(twin2, raw)  # binary
    w.record("9 digest invariances", ok=True)

    # a start SHA that is not in the repo
    w.write_task("bad-sha", start_sha="a" * 40)
    problems = check(w)
    code, out, err = cli(w)
    assert code == 2 and len(problems) == 1 and "bad-sha" in problems[0]
    assert "start_sha" in problems[0]
    w.record("5 a start SHA not in the repo", problems=problems, cli=[code, err])
    w.write_task("bad-sha", repo="nowhere")
    problems = check(w)
    assert len(problems) == 1 and "nowhere" in problems[0]
    w.record("6 an unregistered repo", problems=problems)
    shutil.rmtree(w.set_dir / "tasks" / "bad-sha")

    # an overlay that escapes the task dir
    secret = tmp_path / "outside.txt"
    secret.write_text("the solution\n")
    link = w.set_dir / "tasks" / "add-mul" / "accept" / "leak.txt"
    os.symlink(secret, link)
    problems = check(w)
    code, out, err = cli(w)
    assert code == 2 and len(problems) == 1 and "add-mul" in problems[0]
    assert "escapes" in problems[0]
    w.record("7 a symlink out of accept/", problems=problems, cli=[code, err])
    link.unlink()
    ref_task = w.set_dir / "tasks" / "review-1" / "task.yaml"
    data = yaml.safe_load(ref_task.read_text())
    data["pr"]["reference_file"] = "../../../outside.txt"
    ref_task.write_text(yaml.safe_dump(data, sort_keys=False))
    problems = check(w)
    assert len(problems) == 1 and "review-1" in problems[0] and "escapes" in problems[0]
    w.record("8 a reference file out of the task dir", problems=problems)
    data["pr"]["reference_file"] = "reference.json"
    ref_task.write_text(yaml.safe_dump(data, sort_keys=False))
    assert check(w) == []

    # more escapes: relative and absolute symlinks, a symlinked dir
    acc = w.set_dir / "tasks" / "add-mul" / "accept"
    outdir = tmp_path / "outdir"
    outdir.mkdir()
    for name, target in (("up", "../../../../outside.txt"), ("abs", str(secret)),
                         ("dir", str(outdir))):  # fmt: skip
        os.symlink(target, acc / name)
        problems = check(w)
        assert len(problems) == 1 and f"accept/{name}" in problems[0], problems
        (acc / name).unlink()
    inner = acc / "inner"
    inner.mkdir()
    os.symlink("test_mul.py", acc / "alias.py")  # inside the task dir: fine
    assert check(w) == []
    (acc / "alias.py").unlink()
    inner.rmdir()
    w.record("9b symlinks out of accept/ (relative, absolute, dir)", ok=True)
    ty = w.set_dir / "tasks" / "add-mul-b" / "task.yaml"
    keep = ty.read_text()
    ty.unlink()
    os.symlink(secret, ty)
    problems = check(w)
    assert len(problems) == 1 and "task.yaml escapes" in problems[0]
    ty.unlink()
    ty.write_text(keep)
    w.record("9c task.yaml as a symlink out", problems=problems)

    # a task directory that is a symlink out of the set
    elsewhere = tmp_path / "elsewhere-task"
    shutil.copytree(w.set_dir / "tasks" / "add-mul", elsewhere)
    os.symlink(elsewhere, w.set_dir / "tasks" / "linked")
    problems = check(w)
    assert (
        len(problems) == 1 and "linked: overlay_escape: task directory" in problems[0]
    )
    (w.set_dir / "tasks" / "linked").unlink()
    w.record("9e task directory as a symlink out", problems=problems)

    # a short SHA or a branch name is one schema line, nothing else
    for bad in ("abc1234", "main"):
        w.write_task("short", start_sha=bad)
        problems = check(w)
        assert len(problems) == 1 and "short: schema: start_sha" in problems[0]
    shutil.rmtree(w.set_dir / "tasks" / "short")

    # git cannot answer: a Problem line, not a traceback
    real = subprocess.run
    for exc in (subprocess.TimeoutExpired("git", 30), FileNotFoundError("git")):

        def boom(*a, _e=exc, **k):
            raise _e

        monkeypatch.setattr(taskset.subprocess, "run", boom)
        problems = check(w)
        assert problems and all("git could not check" in p for p in problems)
        monkeypatch.setattr(taskset.subprocess, "run", real)
    w.record("9d git failing is a problem line", n=len(problems))

    # schema: duplicate id, delivery with no accept, review with no pr, bad enum
    w.write_task("dup-dir", id="add-mul")
    w.write_task("no-accept", accept=None)
    w.write_task("review-no-pr", kind="review", accept=None)
    w.write_task("bad-split", split="train", start_sha="short")
    problems = check(w)
    code, out, err = cli(w)
    assert code == 2 and len(err) == len(problems)
    w.record("9 schema problems, one line each", problems=problems, cli_code=code)
    for name in ("dup-dir", "no-accept", "review-no-pr", "bad-split"):
        shutil.rmtree(w.set_dir / "tasks" / name)
    assert check(w) == []

    # a missing set file is one clean line too
    code, out, err = run_cli("eval", "check", "--set", str(tmp_path / "none"),
                             "--config", str(w.cfg))  # fmt: skip
    assert code == 2 and len(err.splitlines()) == 1
    w.record("10 no set at the path", cli=[code, err.splitlines()])

    after = w.live_db_snapshot()
    assert after == before and w.runtime_starts() == 0
    w.record("11 nothing spent", runtime_starts=w.runtime_starts(),
             live_db_unchanged=after == before)  # fmt: skip
    w.write_artifact(ARTIFACT)


def test_check_rejects_bad_answers_and_unused_personas(tmp_path, monkeypatch):
    """Final review: a typo in `answers` and an unused `personas` key fail at
    `eval check`, not in the middle of a run."""
    w = P3World(tmp_path, monkeypatch)
    w.start()
    w.stop()
    w.write_task("typo", answers={"agent_config_gat": "approve"})
    w.write_task("who", personas=["alice"])
    w.write_set()
    code, _, err = cli(w)
    assert code == 2
    assert any(line.startswith("error: typo: answers:") for line in err)
    assert any(line.startswith("error: who: personas:") for line in err)
    shutil.rmtree(w.set_dir / "tasks" / "typo")
    shutil.rmtree(w.set_dir / "tasks" / "who")
    w.write_task("fine", answers={"agent_config_gate": "approve"})
    assert not [e for e in cli(w)[2] if "answers" in e or "personas" in e]
