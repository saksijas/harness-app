"""M4 Task 3: output contracts and the untrusted `.switchboard/out` reader.

Failure modes (the worker controls every byte and inode under .switchboard/):
 1. `.switchboard`, `out` or `<step_id>` is a symlink -> refused, never
    followed, by the reader and by `ensure_out_dir` (nothing is created where
    the link points).
 2. the file is a symlink, a directory or a FIFO (a blocking open would hang
    the daemon) -> refused.
 3. a hard link to a file elsewhere (`st_nlink > 1`) -> refused.
 4. a file over the cap -> refused after reading at most cap + 1 bytes.
 5. invalid UTF-8, NaN, duplicate keys, 10 000 nested arrays -> refused
    without a RecursionError; brackets inside strings are not nesting.
 6. an extra key, a missing key, a wrong type ("1" for an int) -> refused
    with the JSON path.
 7. `step_id` echoing another step -> refused.
 8. a plan with open decisions, no acceptance criteria or no plan.md ->
    refused.
 9. the file swapped after Core read it -> the sha is of the bytes read.
10. ACCEPT_WITH_REVIEWER_FIX -> refused; REWORK_REQUIRED -> corrections_required.
11. the committed JSON Schema files drift from the models -> a failing test.
"""

import hashlib
import json
import os
from pathlib import Path

import pytest

from switchboard.workflow import outputs, schemas

STEP = "st_0123456789ab"
SHA = "a" * 40
BASE = "b" * 40
DIGEST = "sha256:" + "c" * 64


def out(ws: Path) -> Path:
    return outputs.ensure_out_dir(ws, STEP)


def plan_json(**over) -> dict:
    return {
        "schema": "switchboard.plan/1",
        "step_id": STEP,
        "plan_file": "plan.md",
        "summary_plain": "Make queueing a locked task a 409.",
        "acceptance_criteria": ["POST /queue answers 409"],
        "risks": [],
        "open_decisions": [],
        **over,
    }


def packet(**over) -> dict:
    return {
        "id": "p1",
        "severity": "Important",
        "file": "app.py",
        "line_start": 3,
        "line_end": 4,
        "regression_of": None,
        "evidence": "queue returns 200",
        "acceptance_criterion": "POST /queue answers 409",
        "required_correction": "return 409",
        "required_tests": ["test_queue_locked"],
        "summary_plain": "Locked queue is not refused.",
        **over,
    }


def verdict_json(**over) -> dict:
    return {
        "schema": "switchboard.verdict/1",
        "step_id": STEP,
        "repository": "acme/app",
        "branch": "sb/t_1",
        "reviewed_sha": SHA,
        "base_sha": BASE,
        "evidence_digest": DIGEST,
        "verdict": "corrections_required",
        "summary_plain": "One finding.",
        "contract_checks": [{"item": "tests", "result": "finding", "note": ""}],
        "packets": [packet()],
        "resolved": [],
        "notes": [],
        **over,
    }


def build_json(**over) -> dict:
    return {
        "schema": "switchboard.build/1",
        "step_id": STEP,
        "summary_plain": "Done.",
        "claimed_head_sha": SHA,
        "tests_run": [{"command": "uv run pytest", "outcome": "passed"}],
        "addressed": [
            {"packet_id": "vd_0123456789ab/p1", "status": "fixed", "note": "ok"}
        ],
        "blockers": [],
        **over,
    }


def write_plan(ws: Path, body: dict | None = None, md: str = "# Plan\n") -> None:
    d = out(ws)
    (d / "plan.json").write_text(json.dumps(body or plan_json()))
    (d / "plan.md").write_text(md)


def write_one(ws: Path, name: str, body: dict) -> None:
    (out(ws) / name).write_text(json.dumps(body))


def test_a_valid_plan_is_read_with_its_bytes_hash(tmp_path):
    write_plan(tmp_path)
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert r.ok, r.problems
    assert r.body["acceptance_criteria"] == ["POST /queue answers 409"]
    assert r.body["schema"] == "switchboard.plan/1" and r.schema == r.body["schema"]
    assert r.text == "# Plan\n" and len(r.sha256) == 64


def test_the_sha_is_of_the_bytes_read_not_a_later_swap(tmp_path):
    write_plan(tmp_path)
    d = out(tmp_path)
    raw = (d / "plan.json").read_bytes() + b"\0" + (d / "plan.md").read_bytes()
    r = outputs.read_step_output("plan", tmp_path, STEP)
    (d / "plan.md").write_text("# swapped\n")
    assert r.sha256 == hashlib.sha256(raw).hexdigest()
    assert r.text == "# Plan\n"


def test_nothing_read_hashes_to_zeros(tmp_path):
    r = outputs.read_step_output("build_report", tmp_path, STEP)
    assert not r.ok and r.sha256 == "0" * 64
    assert "does not exist" in r.problems[0]


@pytest.mark.parametrize(
    "where", [".switchboard", ".switchboard/out", f".switchboard/out/{STEP}"]
)
def test_symlinked_directories_are_never_followed(tmp_path, where):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "plan.json").write_text(json.dumps(plan_json()))
    (target / "plan.md").write_text("# x")
    link = tmp_path / where
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, link)
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and any("not a plain directory" in p for p in r.problems)


def test_ensure_out_dir_never_follows_a_planted_symlink(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    ws = tmp_path / "ws"
    ws.mkdir()
    os.symlink(target, ws / ".switchboard")
    with pytest.raises(OSError, match="not a plain directory"):
        outputs.ensure_out_dir(ws, STEP)
    assert list(target.iterdir()) == []  # nothing created where the link points


def test_ensure_out_dir_is_idempotent_and_refuses_a_file(tmp_path):
    d = out(tmp_path)
    assert d == tmp_path / ".switchboard" / "out" / STEP and d.is_dir()
    assert out(tmp_path) == d
    assert outputs.out_dir_rel(STEP) == f".switchboard/out/{STEP}"
    other = tmp_path / ".switchboard" / "out" / "st_ffffffffffff"
    other.write_text("not a dir")
    with pytest.raises(OSError, match="not a plain directory"):
        outputs.ensure_out_dir(tmp_path, "st_ffffffffffff")


@pytest.mark.parametrize("bad", ["", ".", "..", "../x", "a/b"])
def test_ensure_out_dir_refuses_a_step_id_that_is_not_one_name(tmp_path, bad):
    with pytest.raises(ValueError):
        outputs.ensure_out_dir(tmp_path, bad)


def test_fifo_hardlink_symlink_dir_and_oversize_files_are_rejected(tmp_path):
    d = out(tmp_path)
    os.mkfifo(d / "plan.json")  # would block a plain open() forever
    problems = outputs.read_step_output("plan", tmp_path, STEP).problems
    assert "not a regular file" in problems[0]
    (d / "plan.json").unlink()
    secret = tmp_path / "secret"
    secret.write_text("{}")
    os.link(secret, d / "plan.json")
    assert "hard link" in outputs.read_step_output("plan", tmp_path, STEP).problems[0]
    (d / "plan.json").unlink()
    os.symlink(secret, d / "plan.json")
    assert not outputs.read_step_output("plan", tmp_path, STEP).ok
    (d / "plan.json").unlink()
    (d / "plan.json").mkdir()
    problems = outputs.read_step_output("plan", tmp_path, STEP).problems
    assert "not a regular file" in problems[0]
    (d / "plan.json").rmdir()
    (d / "plan.json").write_bytes(b" " * (outputs.JSON_CAP + 1))
    problems = outputs.read_step_output("plan", tmp_path, STEP).problems
    assert "larger than" in problems[0]


@pytest.mark.parametrize(
    "raw, needle",
    [
        (b"\xff\xfe{}", "UTF-8"),
        ('{"a": 1}'.encode("utf-16-le"), "JSON"),
        (b'{"a": NaN}', "NaN"),
        (b'{"a": Infinity}', "Infinity"),
        (b'{"a": 1, "a": 2}', "duplicate key"),
        (b"[" * 10000 + b"]" * 10000, "nested"),
        (b"[" * 100000, "nested"),
        (b"[1,", "not valid JSON"),
    ],
)
def test_hostile_json_is_rejected_without_crashing(raw, needle):
    with pytest.raises(outputs.OutputRejected, match=needle):
        outputs.parse_json(raw)


def test_brackets_inside_strings_are_not_nesting():
    value = outputs.parse_json(json.dumps({"s": "[" * 100 + '\\"{' * 50}).encode())
    assert value["s"].startswith("[[[")
    assert outputs.parse_json(b"[" * 32 + b"]" * 32) is not None
    with pytest.raises(outputs.OutputRejected, match="nested"):
        outputs.parse_json(b"[" * 33 + b"]" * 33)


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"extra": 1}, "extra"),
        ({"step_id": "st_ffffffffffff"}, "another step"),
        ({"open_decisions": ["which db?"]}, "open_decisions"),
        ({"acceptance_criteria": []}, "acceptance_criteria"),
        ({"acceptance_criteria": [""]}, "acceptance_criteria.0"),
        ({"risks": "none"}, "risks"),
        ({"plan_file": "other.md"}, "plan_file"),
        ({"schema": "switchboard.plan/2"}, "schema"),
    ],
)
def test_plan_schema_and_binding_problems(tmp_path, over, needle):
    write_plan(tmp_path, plan_json(**over))
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and any(needle in p for p in r.problems), r.problems


def test_a_missing_key_names_it(tmp_path):
    body = plan_json()
    del body["summary_plain"]
    write_plan(tmp_path, body)
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and any(p.startswith("summary_plain:") for p in r.problems)


def test_a_json_array_is_not_an_output(tmp_path):
    (out(tmp_path) / "build.json").write_text("[]")
    r = outputs.read_step_output("build_report", tmp_path, STEP)
    assert r.problems == ("build.json must be a JSON object",)


def test_a_long_foreign_step_id_is_not_echoed_whole(tmp_path):
    write_plan(tmp_path, plan_json(step_id="x" * 5000))
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and all(len(p) < 400 for p in r.problems)


def test_missing_or_empty_plan_md_is_a_problem(tmp_path):
    d = out(tmp_path)
    (d / "plan.json").write_text(json.dumps(plan_json()))
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and "plan.md" in r.problems[0]
    (d / "plan.md").write_text("  \n")
    assert outputs.read_step_output("plan", tmp_path, STEP).problems == (
        "plan.md is empty",
    )
    (d / "plan.md").write_bytes(b"\xff")
    assert outputs.read_step_output("plan", tmp_path, STEP).problems == (
        "plan.md is not UTF-8",
    )


def test_a_valid_build_report(tmp_path):
    write_one(tmp_path, "build.json", build_json())
    r = outputs.read_step_output("build_report", tmp_path, STEP)
    assert r.ok, r.problems
    assert r.body["tests_run"][0]["note"] == "" and r.text is None


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"claimed_head_sha": "HEAD"}, "claimed_head_sha"),
        ({"claimed_head_sha": 1}, "claimed_head_sha"),
        (
            {"addressed": [{"packet_id": "p1", "status": "fixed", "note": ""}]},
            "packet_id",
        ),
        ({"tests_run": [{"command": "x", "outcome": "skipped"}]}, "outcome"),
    ],
)
def test_build_report_problems(tmp_path, over, needle):
    write_one(tmp_path, "build.json", build_json(**over))
    r = outputs.read_step_output("build_report", tmp_path, STEP)
    assert not r.ok and any(needle in p for p in r.problems), r.problems


def test_a_valid_verdict_and_harness_labels(tmp_path):
    write_one(tmp_path, "verdict.json", verdict_json(verdict="REWORK_REQUIRED"))
    r = outputs.read_step_output("verdict", tmp_path, STEP)
    assert r.ok, r.problems
    assert r.body["verdict"] == "corrections_required"
    approved = verdict_json(verdict="ACCEPT", packets=[], contract_checks=[])
    write_one(tmp_path, "verdict.json", approved)
    assert outputs.read_step_output("verdict", tmp_path, STEP).ok


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"verdict": "ACCEPT_WITH_REVIEWER_FIX"}, "reviewer-fix"),
        ({"verdict": "approved"}, "approved"),
        ({"packets": [packet(), packet()]}, "unique"),
        ({"packets": [packet(line_start="3")]}, "line_start"),
        ({"packets": [packet(line_end=None)]}, "both"),
        ({"packets": [packet(line_start=5, line_end=4)]}, "line_start"),
        ({"packets": [packet(file=None)]}, "file"),
        ({"packets": [packet(id="P1")]}, "id"),
        ({"packets": [packet(required_tests=[])]}, "required_tests"),
        ({"reviewed_sha": "abc"}, "reviewed_sha"),
        ({"evidence_digest": "c" * 64}, "evidence_digest"),
        (
            {"resolved": [{"packet_id": "q_0123456789ab/c1", "status": "maybe"}]},
            "status",
        ),
        ({"verdict": ["ACCEPT"]}, "verdict"),
    ],
)
def test_verdict_problems(tmp_path, over, needle):
    write_one(tmp_path, "verdict.json", verdict_json(**over))
    r = outputs.read_step_output("verdict", tmp_path, STEP)
    assert not r.ok and any(needle in p for p in r.problems), r.problems


def test_harness_verdict_labels():
    raw = {"verdict": "REWORK_REQUIRED"}
    body, problems = schemas.normalise_verdict_label(raw)
    assert body["verdict"] == "corrections_required" and problems == []
    assert raw == {"verdict": "REWORK_REQUIRED"}  # a copy
    _, problems = schemas.normalise_verdict_label(
        {"verdict": "ACCEPT_WITH_REVIEWER_FIX"}
    )
    assert problems and "reviewer-fix" in problems[0]


@pytest.mark.parametrize(
    "ref, ok",
    [
        ("vd_0123456789ab/p3", True),
        ("va_0123456789ab/c1", True),
        ("q_0123456789ab/c1", True),
        ("vd_0123456789ab/p1000", False),
        ("xx_0123456789ab/p1", False),
        ("vd_0123456789AB/p1", False),
    ],
)
def test_packet_refs(ref, ok):
    import re

    assert bool(re.match(schemas.PACKET_REF_RE, ref)) is ok


def test_json_schemas_carry_their_ids_and_forbid_extra_keys():
    for kind, schema_id in schemas.SCHEMA_IDS.items():
        doc = schemas.json_schema(kind)
        assert doc["$id"] == schema_id
        assert doc["additionalProperties"] is False
        assert "schema" in doc["properties"]


def test_committed_json_schemas_match_the_models(tmp_path):
    written = schemas.write_json_schemas(tmp_path)
    assert sorted(p.name for p in written) == [
        "build-1.json",
        "plan-1.json",
        # M4b Task 6: the stack verdict schema is generated and committed too.
        "stack-verdict-1.json",
        # end M4b Task 6
        "verdict-1.json",
    ]
    packaged = Path(schemas.__file__).parent / "schemas"
    for path in written:
        assert path.read_text() == (packaged / path.name).read_text(), path.name


# M4 security review (Task 3 fixes). Failure modes: (I) a 5 000-digit integer
# makes json.loads raise ValueError (int max str digits), which escaped the
# "never raises" reader; a lone surrogate (\ud800) is valid JSON but cannot be
# encoded later (a crash when Core stores it); (minor) unbounded strings
# (step_id, repository, branch, note file/text, resolution/contract notes),
# Note.line < 1, and `schema_` accepted as an alias of `schema`.
@pytest.mark.parametrize(
    "raw, needle",
    [
        (b'{"x": ' + b"1" * 5000 + b"}", "integer"),
        (b'{"x": ' + b"1" * 21 + b"}", "integer"),
        (b'{"x": -' + b"9" * 21 + b"}", "integer"),
        (b'{"x": "\\ud800"}', "surrogate"),
    ],
    ids=["5000-digits", "21-digits", "negative-21-digits", "lone-surrogate"],
)
def test_hostile_numbers_and_surrogates_are_rejected(raw, needle):
    with pytest.raises(outputs.OutputRejected, match=needle):
        outputs.parse_json(raw)
    assert outputs.parse_json(b'{"x": ' + b"9" * 20 + b"}")["x"] == int("9" * 20)


def test_a_huge_integer_in_a_step_file_is_a_problem_not_a_crash(tmp_path):
    d = out(tmp_path)
    (d / "plan.json").write_bytes(b'{"x": ' + b"1" * 5000 + b"}")
    (d / "plan.md").write_text("# p\n")
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and "integer" in r.problems[0]


@pytest.mark.parametrize(
    "kind, name, body, needle",
    [
        ("plan", "plan.json", plan_json(step_id="x" * 200_000), "step_id: "),
        ("plan", "plan.json", plan_json(step_id="st_0123456789AB"), "step_id: "),
        ("build_report", "build.json", build_json(step_id="st_1"), "step_id: "),
        ("verdict", "verdict.json", verdict_json(repository="r" * 300), "repository"),
        ("verdict", "verdict.json", verdict_json(branch="b" * 300), "branch"),
        ("verdict", "verdict.json", verdict_json(repository=""), "repository"),
        (
            "verdict",
            "verdict.json",
            verdict_json(notes=[{"file": "f" * 600, "line": 1, "text": "t"}]),
            "notes.0.file",
        ),
        (
            "verdict",
            "verdict.json",
            verdict_json(notes=[{"file": None, "line": -5, "text": "t"}]),
            "notes.0.line",
        ),
        (
            "verdict",
            "verdict.json",
            verdict_json(notes=[{"file": "a", "line": 0, "text": "t"}]),
            "notes.0.line",
        ),
        (
            "verdict",
            "verdict.json",
            verdict_json(
                resolved=[
                    {
                        "packet_id": "vd_0123456789ab/p1",
                        "status": "resolved",
                        "note": "n" * 5000,
                    }
                ]
            ),
            "resolved.0.note",
        ),
        (
            "verdict",
            "verdict.json",
            verdict_json(
                contract_checks=[{"item": "x", "result": "pass", "note": "n" * 5000}]
            ),
            "contract_checks.0.note",
        ),
    ],
)
def test_strings_are_bounded(tmp_path, kind, name, body, needle):
    if kind == "plan":
        write_plan(tmp_path, body)
    else:
        write_one(tmp_path, name, body)
    r = outputs.read_step_output(kind, tmp_path, STEP)
    assert not r.ok and any(p.startswith(needle) for p in r.problems), r.problems
    assert all(len(p) <= 300 for p in r.problems)


def test_schema_underscore_is_not_an_alias(tmp_path):
    body = plan_json()
    body["schema_"] = body.pop("schema")
    write_plan(tmp_path, body)
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert not r.ok and any("schema" in p for p in r.problems)
    write_plan(tmp_path, {**plan_json(), "schema_": "switchboard.plan/1"})
    assert not outputs.read_step_output("plan", tmp_path, STEP).ok
    write_plan(tmp_path, plan_json())
    r = outputs.read_step_output("plan", tmp_path, STEP)
    assert r.ok and r.body["schema"] == "switchboard.plan/1"
