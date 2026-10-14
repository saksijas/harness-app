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

import os

import yaml

from switchboard.evals import taskset
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p3_harness import P3World

ARTIFACT = "p3_taskset"


def check(w: P3World):
    es = taskset.load_set(w.set_dir)
    repos = {"fixture": w.fixture_path}
    return [str(p) for p in taskset.check(es, repos)]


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

    # held-out tampering: the overlay of a held-out task changes
    overlay = w.set_dir / "tasks" / "held-1" / "accept" / "test_mul.py"
    original = overlay.read_text()
    overlay.write_text(original + "# easier\n")
    problems = check(w)
    code, out, err = cli(w)
    assert code == 2 and len(err) == len(problems) == 1
    assert "held_out" in problems[0] and "split_frozen_at" in problems[0]
    w.record("3 held-out tampering refused", problems=problems, cli=[code, err])
    # the same edit before the split froze is not tampering
    w.write_set(frozen="2999-01-01T00:00:00Z", held_out_digest="sha256:" + "0" * 64)
    assert check(w) == []
    w.record("4 not frozen yet: no refusal", problems=check(w))
    overlay.write_text(original)
    w.write_set()
    assert check(w) == []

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
    import shutil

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
