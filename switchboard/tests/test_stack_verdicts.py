"""M4b Task 6: the stack verdict schema, bindings, step inputs and Core checks.

The verdict is untrusted agent output. Failure modes (written before the code):
 1. A foreign or stale verdict: any binding field (`repository`, `snapshot_id`,
    `snapshot_digest`, `scope`, `pr_number`, `reviewed_sha`, `base_sha`) or
    `step_id` differs from the step's binding -> one problem naming the
    expected value, and nothing else in the verdict is checked or trusted.
 2. `approved` with packets -> a schema error; `corrections_required` with
    none -> a problem.
 3. A per-PR reviewer reporting another PR: a `stack` packet, a packet for
    another PR, a non-empty `prs` -> refused with the "put it in notes" hint.
 4. In the combined review: a `stack` packet naming one PR, a PR outside the
    snapshot, duplicate PRs, a `pr_number` not in `prs` -> refused; a `pr`
    packet for any PR of the stack -> accepted; for a PR outside it -> refused.
 5. Location: a file missing at the packet's SHA, a `line_end` past the end,
    a null file without a path in evidence -> refused; a binary or huge file
    (line count None) is not line-checked. Files are checked at the PR's
    head (or the top head), never at a SHA the verdict names.
 6. Commits: a `pr` packet with a file and no commit -> refused; another PR's
    commit -> refused with the range; a `stack` packet without a commit ->
    accepted; with one outside the combined range -> refused.
 7. Notes for an unknown PR, a missing file or a line past the end -> refused.
 8. Paths: absolute, `..`, `.`, empty components, control characters, a
    backslash or `~` prefix -> schema errors (packets and notes).
 9. Caps: more than 50 packets or notes, 21 `prs`, 21 `required_tests`,
    over-long text, a 39-hex commit, a step id of another shape, an extra key,
    `schema_` instead of `schema`, a bool where an int goes -> schema errors.
10. The step's own binding disagrees with the snapshot facts or the step kind
    (a Core bug, not the agent's) -> InvariantBroken, never a pass.
11. `next_step` from the step's own input, and malformed inputs refused;
    `pr_step_input` refuses a position outside 1..count (0 must not mean "the
    last PR"); bindings round-trip through `check_stack_verdict`.
12. `SnapshotFacts.from_rows` refuses rows of another snapshot, duplicate PR
    numbers or gapped positions.
13. The reader: `read_step_output("stack_verdict", ...)` reads verdict.json,
    applies the strict model and normalises REWORK_REQUIRED; another step's
    file is refused.
14. The committed stack-verdict-1.json equals `json_schema("stack_verdict")`.
"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.core.worktrees import FileChange
from switchboard.workflow import outputs, schemas
from switchboard.workflow.engine import InvariantBroken
from switchboard.workflow.stack import verdicts
from switchboard.workflow.stack.types import (
    PrMeta,
    SnapshotPr,
    SnapshotPrRow,
    SnapshotRow,
    TakenSnapshot,
)

STEP = "st_0123456789ab"
OTHER_STEP = "st_ba9876543210"
SS = "ss_00112233aabb"
DIGEST = "sha256:" + "d" * 64
SLUG = "octo/app"

# A stack of three PRs, #11 <- #12 <- #13 (bottom first).
BASE = "0" * 40
H11, H12, H13 = "1" * 40, "2" * 40, "3" * 40
C11, C12, C13 = "a1" * 20, "a2" * 20, "a3" * 20  # one commit in each PR


class FakeGit:
    """GitFacts from dicts: files[sha][path] = line count (None: not counted)."""

    def __init__(self) -> None:
        self.files = {
            H11: {"core/queue.py": 80, "README.md": 10},
            H12: {"core/queue.py": 90, "api/routes.py": 40, "README.md": 10},
            H13: {
                "core/queue.py": 90,
                "api/routes.py": 50,
                "README.md": 12,
                "logo.png": None,
            },
        }
        # The commits of each range (base, head).
        self.ranges = {
            (BASE, H11): {C11},
            (H11, H12): {C12},
            (H12, H13): {C13},
            (BASE, H13): {C11, C12, C13},
        }
        self.asked: list[tuple] = []

    def exists_at(self, sha: str, path: str) -> bool:
        self.asked.append(("exists_at", sha, path))
        return path in self.files.get(sha, {})

    def line_count(self, sha: str, path: str) -> int | None:
        self.asked.append(("line_count", sha, path))
        return self.files.get(sha, {}).get(path)

    def in_range(self, sha: str, base: str, head: str) -> bool:
        self.asked.append(("in_range", sha, base, head))
        return sha in self.ranges.get((base, head), set())


def facts() -> verdicts.SnapshotFacts:
    prs = {
        11: verdicts.PrFacts(11, 1, H11, BASE),
        12: verdicts.PrFacts(12, 2, H12, H11),
        13: verdicts.PrFacts(13, 3, H13, H12),
    }
    return verdicts.SnapshotFacts(SS, DIGEST, SLUG, BASE, H13, prs, (11, 12, 13))


def pr_packet(**over) -> dict:
    return {
        "id": "p1",
        "scope": "pr",
        "pr_number": 12,
        "prs": [],
        "commit": C12,
        "severity": "Important",
        "file": "core/queue.py",
        "line_start": 41,
        "line_end": 58,
        "evidence": "queue() returns 200 for a locked task",
        "acceptance_criterion": "POST /queue answers 409",
        "required_correction": "return 409",
        "required_tests": ["E2E: queue a locked task"],
        "summary_plain": "A locked task can be queued.",
        **over,
    }


def stack_packet(**over) -> dict:
    return pr_packet(
        **{
            "scope": "stack",
            "pr_number": None,
            "prs": [11, 13],
            "commit": None,
            "file": "api/routes.py",
            "line_start": 3,
            "line_end": 4,
            **over,
        }
    )


def note(**over) -> dict:
    return {"pr_number": 13, "file": "README.md", "line": 12, "text": "Nit.", **over}


def body(binding: dict, *, step_id: str = STEP, **over) -> dict:
    return {
        "schema": "switchboard.stack_verdict/1",
        "step_id": step_id,
        **binding,
        "verdict": "corrections_required",
        "summary_plain": "One finding.",
        "contract_checks": [{"item": "tests", "result": "finding", "note": "p1"}],
        "packets": [pr_packet(pr_number=binding["pr_number"] or 12)],
        "notes": [],
        **over,
    }


def pr_binding(number: int = 12) -> dict:
    return verdicts.binding_for(facts(), "pr", number)


def stack_binding() -> dict:
    return verdicts.binding_for(facts(), "stack")


def validated(raw: dict) -> dict:
    """What the reader hands Core: the strict model's dump."""
    return schemas.StackVerdictOut.model_validate(raw).model_dump(by_alias=True)


def check(
    raw: dict,
    *,
    kind: str = "review_pr",
    binding: dict | None = None,
    git: FakeGit | None = None,
    step_id: str = STEP,
) -> list[str]:
    if binding is None:
        binding = pr_binding() if kind == "review_pr" else stack_binding()
    return verdicts.check_stack_verdict(
        step_id=step_id,
        step_kind=kind,
        binding=binding,
        body=validated(raw),
        facts=facts(),
        git=git or FakeGit(),
    )


# --- 11: bindings and step inputs -------------------------------------------


def test_bindings_name_the_pr_range_or_the_combined_range():
    assert pr_binding(12) == {
        "repository": SLUG,
        "snapshot_id": SS,
        "snapshot_digest": DIGEST,
        "scope": "pr",
        "pr_number": 12,
        "reviewed_sha": H12,
        "base_sha": H11,
    }
    assert stack_binding() == {
        "repository": SLUG,
        "snapshot_id": SS,
        "snapshot_digest": DIGEST,
        "scope": "stack",
        "pr_number": None,
        "reviewed_sha": H13,
        "base_sha": BASE,
    }
    with pytest.raises(KeyError):
        verdicts.binding_for(facts(), "pr", 99)
    with pytest.raises(ValueError):
        verdicts.binding_for(facts(), "repo")


def test_step_inputs_carry_position_count_and_binding():
    f = facts()
    assert verdicts.pr_step_input(f, 2) == {
        "snapshot_id": SS,
        "position": 2,
        "count": 3,
        "pr_number": 12,
        "binding": pr_binding(12),
    }
    assert verdicts.combined_step_input(f) == {
        "snapshot_id": SS,
        "count": 3,
        "binding": stack_binding(),
    }


@pytest.mark.parametrize("position", [0, -1, 4, True, "1"])
def test_a_position_outside_the_stack_is_refused(position):
    # 0 would otherwise read order[-1]: the top PR under the bottom's label.
    with pytest.raises(ValueError):
        verdicts.pr_step_input(facts(), position)


@pytest.mark.parametrize(
    "kind, step_input, want",
    [
        ("stack_gate", {"snapshot_id": SS, "count": 3}, ("review_pr", 1)),
        ("review_pr", {"position": 1, "count": 3}, ("review_pr", 2)),
        ("review_pr", {"position": 2, "count": 3}, ("review_pr", 3)),
        ("review_pr", {"position": 3, "count": 3}, ("review_combined", None)),
        ("review_pr", {"position": 1, "count": 1}, None),
        ("review_combined", {"count": 3}, None),
    ],
)
def test_next_step_follows_the_recipe(kind, step_input, want):
    assert verdicts.next_step(kind, step_input) == want


@pytest.mark.parametrize(
    "kind, step_input",
    [
        ("review_pr", {"position": 4, "count": 3}),
        ("review_pr", {"position": 0, "count": 3}),
        ("review_pr", {"count": 3}),
        ("review_pr", {"position": "1", "count": 3}),
        ("stack_gate", {"count": 0}),
        ("stack_gate", {}),
        ("plan", {"count": 3}),
    ],
)
def test_next_step_refuses_malformed_input(kind, step_input):
    with pytest.raises(ValueError):
        verdicts.next_step(kind, step_input)


def test_the_step_inputs_round_trip_through_the_check():
    f = facts()
    for position in (1, 2, 3):
        si = verdicts.pr_step_input(f, position)
        n = si["pr_number"]
        commit = {11: C11, 12: C12, 13: C13}[n]
        raw = body(si["binding"], packets=[pr_packet(pr_number=n, commit=commit)])
        assert check(raw, binding=si["binding"]) == [], n
    si = verdicts.combined_step_input(f)
    raw = body(si["binding"], packets=[stack_packet()])
    assert check(raw, kind="review_combined", binding=si["binding"]) == []


# --- 1: foreign or stale verdicts -------------------------------------------


@pytest.mark.parametrize(
    "key, wrong",
    [
        ("repository", "evil/app"),
        ("snapshot_id", "ss_ffffffffffff"),
        ("snapshot_digest", "sha256:" + "e" * 64),
        ("scope", "stack"),
        ("pr_number", 13),
        ("reviewed_sha", H13),
        ("base_sha", BASE),
    ],
)
def test_each_binding_field_must_match_and_nothing_else_is_checked(key, wrong):
    git = FakeGit()
    raw = body(pr_binding(), **{key: wrong})
    raw["packets"] = [pr_packet(file="no/such/file.py")]
    problems = check(raw, git=git)
    assert len(problems) == 1, problems
    assert f"`{key}`" in problems[0] and repr(pr_binding()[key]) in problems[0]
    assert git.asked == []  # a foreign verdict is not examined further


def test_another_steps_verdict_is_refused():
    git = FakeGit()
    problems = check(body(pr_binding(), step_id=OTHER_STEP), git=git)
    assert len(problems) == 1 and repr(STEP) in problems[0]
    assert git.asked == []


def test_a_verdict_for_an_older_snapshot_is_refused():
    old = {
        **pr_binding(),
        "snapshot_id": "ss_aaaaaaaaaaaa",
        "snapshot_digest": "sha256:" + "f" * 64,
    }
    problems = check(body(old))
    assert len(problems) == 2
    assert all("copy it from the Binding block" in p for p in problems)


# --- 10: Core's binding against the facts -----------------------------------


@pytest.mark.parametrize(
    "kind, binding",
    [
        ("review_pr", {**pr_binding(), "reviewed_sha": H13}),
        ("review_pr", {**pr_binding(), "snapshot_id": "ss_ffffffffffff"}),
        ("review_pr", {**pr_binding(), "pr_number": 99}),
        ("review_pr", stack_binding()),
        ("review_combined", pr_binding()),
        ("review_combined", {**stack_binding(), "base_sha": H11}),
        ("plan", pr_binding()),
        ("review_pr", {k: v for k, v in pr_binding().items() if k != "base_sha"}),
    ],
)
def test_a_step_binding_that_disagrees_with_the_snapshot_is_an_invariant(kind, binding):
    raw = body(pr_binding())
    raw.update(binding)  # the agent echoed Core's (wrong) binding faithfully
    with pytest.raises(InvariantBroken):
        verdicts.check_stack_verdict(
            step_id=STEP,
            step_kind=kind,
            binding=binding,
            body=validated(raw),
            facts=facts(),
            git=FakeGit(),
        )


# --- 2: verdict consistency -------------------------------------------------


def test_approved_with_a_packet_is_a_schema_error():
    with pytest.raises(ValidationError, match="approved"):
        validated(body(pr_binding(), verdict="approved"))


def test_corrections_required_without_a_packet_is_a_problem():
    problems = check(body(pr_binding(), packets=[]))
    assert len(problems) == 1 and "at least one packet" in problems[0]


def test_approved_without_packets_and_with_notes_passes():
    raw = body(
        pr_binding(),
        verdict="approved",
        packets=[],
        notes=[note(pr_number=12, file="README.md", line=3)],
    )
    assert check(raw) == []


# --- 3: a per-PR reviewer reporting another PR ------------------------------


@pytest.mark.parametrize(
    "packet",
    [
        stack_packet(),
        pr_packet(pr_number=13, commit=C13),
        pr_packet(prs=[12]),
        pr_packet(pr_number=None),
    ],
    ids=["stack-scope", "another-pr", "prs-set", "no-pr"],
)
def test_a_pr_review_reports_only_its_own_pr(packet):
    problems = check(body(pr_binding(), packets=[packet]))
    assert len(problems) == 1
    assert "put problems in other PRs in notes" in problems[0]


# --- 4: the combined review --------------------------------------------------


@pytest.mark.parametrize(
    "packet, needle",
    [
        (stack_packet(prs=[13]), "at least two PRs"),
        (stack_packet(prs=[13, 99]), "at least two PRs"),
        (stack_packet(prs=[13, 13]), "at least two PRs"),
        (stack_packet(prs=[]), "at least two PRs"),
        (stack_packet(pr_number=12), "pr_number must be null or one of prs"),
        (pr_packet(pr_number=99), "pr_number must be one of [11, 12, 13]"),
        (pr_packet(prs=[11, 12]), "prs must be []"),
    ],
)
def test_combined_scope_rules(packet, needle):
    problems = check(body(stack_binding(), packets=[packet]), kind="review_combined")
    assert any(needle in p for p in problems), problems


def test_combined_review_may_report_a_single_pr_finding():
    packets = [
        pr_packet(
            id="p1",
            pr_number=11,
            commit=C11,
            file="core/queue.py",
            line_start=1,
            line_end=80,
        ),
        stack_packet(id="p2", pr_number=13),
    ]
    assert check(body(stack_binding(), packets=packets), kind="review_combined") == []


# --- 5: location ---------------------------------------------------------------


def test_a_file_is_checked_at_the_prs_own_head():
    git = FakeGit()
    # api/routes.py exists at #12's head; the per-PR check must not use #13.
    assert (
        check(
            body(
                pr_binding(),
                packets=[pr_packet(file="api/routes.py", line_start=1, line_end=40)],
            ),
            git=git,
        )
        == []
    )
    assert ("exists_at", H12, "api/routes.py") in git.asked
    problems = check(
        body(
            pr_binding(11),
            packets=[
                pr_packet(
                    pr_number=11,
                    commit=C11,
                    file="api/routes.py",
                    line_start=1,
                    line_end=2,
                )
            ],
        ),
        binding=pr_binding(11),
    )
    assert len(problems) == 1 and f"does not exist at {H11}" in problems[0]


def test_a_line_past_the_end_at_the_prs_head_is_refused():
    # #13 has 50 lines in api/routes.py, #12 only 40: a per-PR reviewer citing
    # top-of-stack line numbers is caught.
    p = pr_packet(file="api/routes.py", line_start=45, line_end=50)
    problems = check(body(pr_binding(), packets=[p]))
    assert len(problems) == 1 and "has 40 lines" in problems[0]


def test_an_uncounted_file_is_not_line_checked():
    p = stack_packet(file="logo.png", line_start=1, line_end=10_000)
    assert check(body(stack_binding(), packets=[p]), kind="review_combined") == []


def test_a_packet_without_a_file_must_cite_a_path():
    bad = pr_packet(
        file=None, line_start=None, line_end=None, commit=None, evidence="it is broken"
    )
    problems = check(body(pr_binding(), packets=[bad]))
    assert len(problems) == 1 and "cite a path" in problems[0]
    good = pr_packet(
        file=None,
        line_start=None,
        line_end=None,
        commit=None,
        evidence="see core/queue.py:41",
    )
    assert check(body(pr_binding(), packets=[good])) == []


# --- 6: commits ------------------------------------------------------------------


def test_a_pr_packet_with_a_file_needs_a_commit():
    problems = check(body(pr_binding(), packets=[pr_packet(commit=None)]))
    assert len(problems) == 1 and "commit is required" in problems[0]
    assert f"{H11}..{H12}" in problems[0]


def test_another_prs_commit_is_refused_with_the_range():
    problems = check(body(pr_binding(), packets=[pr_packet(commit=C11)]))
    assert len(problems) == 1 and f"{C11} is not in {H11}..{H12}" in problems[0]


def test_a_stack_packet_commit_is_optional_but_must_be_in_the_combined_range():
    ok = [stack_packet(commit=None), stack_packet(id="p2", commit=C12)]
    assert check(body(stack_binding(), packets=ok), kind="review_combined") == []
    bad = [stack_packet(commit="f" * 40)]
    problems = check(body(stack_binding(), packets=bad), kind="review_combined")
    assert len(problems) == 1 and f"is not in {BASE}..{H13}" in problems[0]


# --- 7: notes ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "n, needle",
    [
        (note(pr_number=99), "pr_number must be one of [11, 12, 13]"),
        (
            note(pr_number=11, file="api/routes.py", line=None),
            f"does not exist at {H11}",
        ),
        (note(pr_number=None, file="gone.py", line=None), f"does not exist at {H13}"),
        (note(pr_number=12, file="README.md", line=11), "has 10 lines"),
    ],
)
def test_bad_notes_are_refused(n, needle):
    problems = check(body(pr_binding(), notes=[n]))
    assert len(problems) == 1 and needle in problems[0], problems


def test_notes_may_name_other_prs_and_the_stack():
    notes = [
        note(),
        note(pr_number=None, file=None, line=None),
        note(pr_number=11, file="README.md", line=None),
    ]
    assert check(body(pr_binding(), notes=notes)) == []


# --- 8, 9: structure, paths and caps ----------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../secret",
        "a/../../b",
        "a/..",
        "./core/queue.py",
        "a//b",
        "a/",
        "a/./b",
        "~/x",
        "a\\b",
        "a\nb",
        "a\x00b",
        "",
        "x" * 501,
    ],
)
def test_paths_must_be_plain_relative_paths(path):
    with pytest.raises(ValidationError):
        validated(body(pr_binding(), packets=[pr_packet(file=path)]))
    with pytest.raises(ValidationError):
        validated(body(pr_binding(), notes=[note(file=path)]))


def test_a_dotted_name_is_still_a_path():
    p = pr_packet(file=".github/workflows/ci.yml")
    assert validated(body(pr_binding(), packets=[p]))["packets"][0]["file"] == p["file"]


@pytest.mark.parametrize(
    "over",
    [
        {"packets": [pr_packet(id=f"p{i}") for i in range(51)]},
        {"notes": [note() for _ in range(51)]},
        {"packets": [stack_packet(prs=list(range(1, 22)))]},
        {"packets": [pr_packet(required_tests=["t"] * 21)]},
        {"packets": [pr_packet(required_tests=[])]},
        {"packets": [pr_packet(evidence="x" * 4001)]},
        {"packets": [pr_packet(summary_plain="")]},
        {"summary_plain": "x" * 4001},
        {"notes": [note(text="x" * 2001)]},
        {"packets": [pr_packet(commit="a" * 39)]},
        {"packets": [pr_packet(commit="A" * 40)]},
        {"packets": [pr_packet(id="p1"), pr_packet(id="p1")]},
        {"packets": [pr_packet(id="x1")]},
        {"packets": [pr_packet(scope="repo")]},
        {"packets": [pr_packet(severity="Minor")]},
        {"packets": [pr_packet(pr_number=0)]},
        {"packets": [pr_packet(pr_number=True)]},
        {"packets": [pr_packet(pr_number="12")]},
        {"packets": [pr_packet(line_start=5, line_end=4)]},
        {"packets": [pr_packet(line_start=5, line_end=None)]},
        {"packets": [pr_packet(file=None, line_start=1, line_end=2)]},
        {"packets": [pr_packet(extra="x")]},
        {"notes": [note(line=0)]},
        {"notes": [note(extra=1)]},
        {"scope": "repo"},
        {"step_id": "st_" + "0" * 40},
        {"step_id": "../../x"},
        {"snapshot_id": "ss_../x"},
        {"snapshot_digest": "sha256:" + "d" * 63},
        {"reviewed_sha": "1" * 64},
        {"repository": ""},
        {"verdict": "ACCEPT_WITH_REVIEWER_FIX"},
        {"contract_checks": [{"item": "x", "result": "pass"}] * 41},
        {"extra": True},
    ],
    ids=lambda o: next(iter(o)),
)
def test_the_schema_is_strict_and_capped(over):
    with pytest.raises(ValidationError):
        validated(body(pr_binding(), **over))


def test_every_key_is_required_and_the_alias_is_the_only_name():
    raw = body(pr_binding())
    for key in list(raw):
        short = {k: v for k, v in raw.items() if k != key}
        with pytest.raises(ValidationError):
            validated(short)
    p = pr_packet()
    for key in list(p):
        with pytest.raises(ValidationError):
            validated(
                body(pr_binding(), packets=[{k: v for k, v in p.items() if k != key}])
            )
    renamed = {("schema_" if k == "schema" else k): v for k, v in raw.items()}
    with pytest.raises(ValidationError):
        validated(renamed)


# --- 12: facts from rows ------------------------------------------------------------


def snapshot_row(**over) -> SnapshotRow:
    fields = dict(
        id=SS,
        review_id="sr_000000000001",
        seq=1,
        task_id="t_1",
        workflow_id="wf_1",
        digest=DIGEST,
        base_ref="main",
        base_sha=BASE,
        combined_base_sha=BASE,
        top_head_sha=H13,
        agent_config_paths=(),
        freshness="current",
        changes=(),
        checked_at=None,
        notified_at=None,
        superseded_by=None,
        taken_at="2026-10-05T00:00:00+00:00",
    )
    fields.update(over)
    return SnapshotRow(**fields)


def pr_row(
    position: int, number: int, head: str, diff_base: str, **over
) -> SnapshotPrRow:
    fields = dict(
        snapshot_id=SS,
        position=position,
        number=number,
        url=f"https://github.com/{SLUG}/pull/{number}",
        title="t",
        author="a",
        state="OPEN",
        is_draft=False,
        is_cross_repo=False,
        base_ref="main",
        base_sha=diff_base,
        head_ref=f"stack-{number}",
        head_sha=head,
        diff_base_sha=diff_base,
        commits=(),
        commits_total=1,
        files=(),
        files_total=0,
        insertions=0,
        deletions=0,
        agent_config_paths=(),
        body_excerpt="",
    )
    fields.update(over)
    return SnapshotPrRow(**fields)


def rows() -> list[SnapshotPrRow]:
    # Deliberately out of order: from_rows sorts by position.
    return [pr_row(3, 13, H13, H12), pr_row(1, 11, H11, BASE), pr_row(2, 12, H12, H11)]


def test_facts_from_rows_equal_the_hand_built_facts():
    assert verdicts.SnapshotFacts.from_rows(SLUG, snapshot_row(), rows()) == facts()


@pytest.mark.parametrize(
    "prs",
    [
        [
            pr_row(1, 11, H11, BASE, snapshot_id="ss_ffffffffffff"),
            pr_row(2, 12, H12, H11),
        ],
        [pr_row(1, 11, H11, BASE), pr_row(2, 11, H12, H11)],
        [pr_row(1, 11, H11, BASE), pr_row(3, 12, H12, H11)],
        [],
    ],
    ids=["foreign-row", "duplicate-number", "gap", "empty"],
)
def test_facts_from_bad_rows_are_refused(prs):
    with pytest.raises(ValueError):
        verdicts.SnapshotFacts.from_rows(SLUG, snapshot_row(), prs)


def test_facts_from_a_taken_snapshot():
    def spr(position, number, head, diff_base):
        meta = PrMeta(
            number,
            f"https://github.com/{SLUG}/pull/{number}",
            "t",
            "a",
            "OPEN",
            False,
            False,
            "main",
            f"stack-{number}",
            head,
            "",
        )
        return SnapshotPr(
            position,
            meta,
            diff_base,
            diff_base,
            (),
            0,
            (FileChange("x", 1, 0),),
            1,
            1,
            0,
            (),
        )

    taken = TakenSnapshot(
        id=SS,
        repo_slug=SLUG,
        prs=(spr(1, 11, H11, BASE), spr(2, 12, H12, H11), spr(3, 13, H13, H12)),
        base_ref="main",
        base_sha=BASE,
        combined_base_sha=BASE,
        top_head_sha=H13,
        agent_config_paths=(),
        digest=DIGEST,
    )
    assert verdicts.SnapshotFacts.from_taken(taken) == facts()


# --- 13: the reader ------------------------------------------------------------------


def write_verdict(ws: Path, raw: dict, step_id: str = STEP) -> None:
    d = outputs.ensure_out_dir(ws, step_id)
    (d / "verdict.json").write_text(json.dumps(raw))


def test_the_reader_reads_and_validates_a_stack_verdict(tmp_path):
    raw = body(pr_binding())
    write_verdict(tmp_path, raw)
    r = outputs.read_step_output("stack_verdict", tmp_path, STEP)
    assert r.ok, r.problems
    assert r.schema == "switchboard.stack_verdict/1"
    assert r.body == validated(raw)


def test_the_reader_normalises_harness_labels(tmp_path):
    write_verdict(tmp_path, body(pr_binding(), verdict="REWORK_REQUIRED"))
    r = outputs.read_step_output("stack_verdict", tmp_path, STEP)
    assert r.ok, r.problems
    assert r.body["verdict"] == "corrections_required"
    write_verdict(tmp_path, body(pr_binding(), verdict="ACCEPT_WITH_REVIEWER_FIX"))
    r = outputs.read_step_output("stack_verdict", tmp_path, STEP)
    assert not r.ok and any("reviewer-fix" in p for p in r.problems)


@pytest.mark.parametrize(
    "over, needle",
    [
        ({"extra": 1}, "extra"),
        ({"scope": "repo"}, "scope"),
        ({"packets": [pr_packet(commit="a" * 39)]}, "commit"),
        ({"packets": [pr_packet(), pr_packet()]}, "unique"),
        ({"step_id": OTHER_STEP}, "another step"),
    ],
)
def test_the_reader_refuses_bad_verdicts(tmp_path, over, needle):
    write_verdict(tmp_path, body(pr_binding(), **over))
    r = outputs.read_step_output("stack_verdict", tmp_path, STEP)
    assert not r.ok and any(needle in p for p in r.problems), r.problems


# --- 14: the committed JSON Schema ------------------------------------------------


def test_the_committed_stack_verdict_schema_matches_the_model():
    doc = schemas.json_schema("stack_verdict")
    assert doc["$id"] == "switchboard.stack_verdict/1"
    assert doc["additionalProperties"] is False
    packaged = Path(schemas.__file__).parent / "schemas" / "stack-verdict-1.json"
    assert json.loads(packaged.read_text()) == doc
    assert packaged.read_text() == json.dumps(doc, indent=2, sort_keys=True) + "\n"
    assert schemas.FILES["stack_verdict"] == ("verdict.json",)
