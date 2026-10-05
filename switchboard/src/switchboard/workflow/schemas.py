"""Strict output contracts for agent steps (plan, build report, verdict).

These pydantic models are the validators; the JSON Schema files under
`schemas/` are generated from them (`write_json_schemas`) and committed, so
agents can be pointed at a file and a test catches a model edit that was not
regenerated. Only structural rules live here: binding and re-review rules
(reviewed SHA, base, evidence digest, carried packets) are Core's
(`review.check_verdict`).
"""

import json
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

SHA_RE = r"^[0-9a-f]{40}$"
DIGEST_RE = r"^sha256:[0-9a-f]{64}$"
# A verdict packet (vd_.../p3), a Core validation packet (va_.../c1) or the
# packet Core writes when the operator denies an agent-config change
# (q_.../c1, named after that question).
PACKET_REF_RE = r"^(vd|va|q)_[0-9a-f]{12}/(p|c)[0-9]{1,3}$"
PACKET_ID_RE = r"^p[0-9]{1,3}$"
# M4 security review: Task 2's step ids (store.new_id("st"): 12 lowercase hex).
STEP_ID_RE = r"^st_[0-9a-f]{12}$"


def _text(lo: int, hi: int) -> Any:
    return Annotated[str, StringConstraints(min_length=lo, max_length=hi)]


Sha = Annotated[str, StringConstraints(pattern=SHA_RE)]
Digest = Annotated[str, StringConstraints(pattern=DIGEST_RE)]
PacketRef = Annotated[str, StringConstraints(pattern=PACKET_REF_RE)]
StepId = Annotated[str, StringConstraints(pattern=STEP_ID_RE)]


class Strict(BaseModel):
    # M4 security review: no populate_by_name, so `schema_` is an extra key.
    model_config = ConfigDict(extra="forbid", strict=True)


class PlanOut(Strict):
    schema_: Literal["switchboard.plan/1"] = Field(alias="schema")
    step_id: StepId
    plan_file: Literal["plan.md"]
    summary_plain: _text(1, 4000)
    acceptance_criteria: list[_text(1, 1000)] = Field(min_length=1, max_length=50)
    risks: list[_text(0, 1000)] = Field(max_length=50)
    open_decisions: list[str] = Field(max_length=0)


class TestRun(Strict):
    __test__ = False  # not a pytest class

    command: _text(0, 1000)
    outcome: Literal["passed", "failed", "not_run"]
    note: _text(0, 2000) = ""


class Addressed(Strict):
    packet_id: PacketRef
    status: Literal["fixed", "disputed"]
    note: _text(0, 2000)


class BuildOut(Strict):
    schema_: Literal["switchboard.build/1"] = Field(alias="schema")
    step_id: StepId
    summary_plain: _text(1, 4000)
    claimed_head_sha: Sha | None
    tests_run: list[TestRun] = Field(max_length=50)
    addressed: list[Addressed] = Field(max_length=100)
    blockers: list[_text(0, 2000)] = Field(max_length=20)


class Packet(Strict):
    id: Annotated[str, StringConstraints(pattern=PACKET_ID_RE)]
    severity: Literal["Critical", "Important"]
    file: _text(0, 500) | None
    line_start: Annotated[int, Field(ge=1)] | None
    line_end: Annotated[int, Field(ge=1)] | None
    regression_of: _text(0, 500) | None
    evidence: _text(1, 4000)
    acceptance_criterion: _text(1, 2000)
    required_correction: _text(1, 4000)
    required_tests: list[_text(0, 1000)] = Field(min_length=1, max_length=20)
    summary_plain: _text(1, 2000)

    @model_validator(mode="after")
    def _lines(self) -> "Packet":
        if (self.line_start is None) != (self.line_end is None):
            raise ValueError("line_start and line_end must both be set or both be null")
        if self.line_start is not None:
            if self.file is None:
                raise ValueError("line_start/line_end need a file")
            if self.line_start > self.line_end:
                raise ValueError("line_start must not be after line_end")
        return self


class Resolution(Strict):
    packet_id: PacketRef
    status: Literal["resolved", "unresolved"]
    note: _text(0, 2000) = ""


class Note(Strict):
    file: _text(0, 500) | None
    line: Annotated[int, Field(ge=1)] | None
    text: _text(1, 2000)


class ContractCheck(Strict):
    item: _text(1, 200)
    result: Literal["pass", "finding", "n/a"]
    note: _text(0, 2000) = ""


class VerdictOut(Strict):
    schema_: Literal["switchboard.verdict/1"] = Field(alias="schema")
    step_id: StepId
    repository: _text(1, 200)
    branch: _text(1, 255)
    reviewed_sha: Sha
    base_sha: Sha
    evidence_digest: Digest
    verdict: Literal["approved", "corrections_required"]
    summary_plain: _text(1, 4000)
    contract_checks: list[ContractCheck] = Field(max_length=40)
    packets: list[Packet] = Field(max_length=50)
    resolved: list[Resolution] = Field(max_length=100)
    notes: list[Note] = Field(max_length=50)

    @model_validator(mode="after")
    def _structure(self) -> "VerdictOut":
        ids = [p.id for p in self.packets]
        if len(set(ids)) != len(ids):
            raise ValueError("packet ids must be unique")
        if self.verdict == "approved" and self.packets:
            raise ValueError("an approved verdict carries no packets")
        return self


# M4b Task 6: stack review verdicts (M4b spec §7). Untrusted agent output:
# every key required (null where empty), every list and string capped, file
# paths plain and relative (they are looked up as `<sha>:<path>`, where `./`
# would mean the daemon's cwd). Binding, scope, location and commit rules are
# Core's (`stack.verdicts.check_stack_verdict`).
SNAPSHOT_ID_RE = r"^ss_[0-9a-f]{12}$"
SnapshotId = Annotated[str, StringConstraints(pattern=SNAPSHOT_ID_RE)]
PrNumber = Annotated[int, Field(ge=1, le=2**31 - 1)]


def _rel_path(value: str) -> str:
    if value.startswith(("/", "~")):
        raise ValueError("file must be a path relative to the repository root")
    if any(ord(c) < 0x20 or c in "\x7f\\" for c in value):
        raise ValueError("file must not contain control characters or backslashes")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("file must not have empty, `.` or `..` components")
    return value


RelPath = Annotated[
    str, StringConstraints(min_length=1, max_length=500), AfterValidator(_rel_path)
]


class StackPacket(Strict):
    id: Annotated[str, StringConstraints(pattern=PACKET_ID_RE)]
    scope: Literal["pr", "stack"]
    pr_number: PrNumber | None
    prs: list[PrNumber] = Field(max_length=20)
    commit: Sha | None
    severity: Literal["Critical", "Important"]
    file: RelPath | None
    line_start: Annotated[int, Field(ge=1)] | None
    line_end: Annotated[int, Field(ge=1)] | None
    evidence: _text(1, 4000)
    acceptance_criterion: _text(1, 2000)
    required_correction: _text(1, 4000)
    required_tests: list[_text(1, 1000)] = Field(min_length=1, max_length=20)
    summary_plain: _text(1, 2000)

    @model_validator(mode="after")
    def _lines(self) -> "StackPacket":
        if (self.line_start is None) != (self.line_end is None):
            raise ValueError("line_start and line_end must both be set or both be null")
        if self.line_start is not None:
            if self.file is None:
                raise ValueError("line_start/line_end need a file")
            if self.line_start > self.line_end:
                raise ValueError("line_start must not be after line_end")
        return self


class StackNote(Strict):
    pr_number: PrNumber | None
    file: RelPath | None
    line: Annotated[int, Field(ge=1)] | None
    text: _text(1, 2000)


class StackVerdictOut(Strict):
    schema_: Literal["switchboard.stack_verdict/1"] = Field(alias="schema")
    step_id: StepId
    repository: _text(1, 200)
    snapshot_id: SnapshotId
    snapshot_digest: Digest
    scope: Literal["pr", "stack"]
    pr_number: PrNumber | None
    reviewed_sha: Sha
    base_sha: Sha
    verdict: Literal["approved", "corrections_required"]
    summary_plain: _text(1, 4000)
    contract_checks: list[ContractCheck] = Field(max_length=40)
    packets: list[StackPacket] = Field(max_length=50)
    notes: list[StackNote] = Field(max_length=50)

    @model_validator(mode="after")
    def _structure(self) -> "StackVerdictOut":
        ids = [p.id for p in self.packets]
        if len(set(ids)) != len(ids):
            raise ValueError("packet ids must be unique")
        if self.verdict == "approved" and self.packets:
            raise ValueError("an approved verdict carries no packets")
        return self


# end M4b Task 6


# Harness reviewer labels (schemas/review-verdict.json) read as M4 labels.
HARNESS_LABELS = {"ACCEPT": "approved", "REWORK_REQUIRED": "corrections_required"}


def normalise_verdict_label(raw: dict) -> tuple[dict, list[str]]:
    """A copy of `raw` with a Harness verdict label mapped to M4's."""
    body = dict(raw)
    label = body.get("verdict")
    problems: list[str] = []
    if isinstance(label, str):
        if label in HARNESS_LABELS:
            body["verdict"] = HARNESS_LABELS[label]
        elif label == "ACCEPT_WITH_REVIEWER_FIX":
            problems.append(
                "verdict: reviewer-fix verdicts are not accepted in M4 (spec §6.7);"
                " answer approved or corrections_required"
            )
    return body, problems


SCHEMAS: dict[str, type[Strict]] = {
    "plan": PlanOut,
    "build_report": BuildOut,
    "verdict": VerdictOut,
    "stack_verdict": StackVerdictOut,  # M4b Task 6
}
FILES: dict[str, tuple[str, ...]] = {
    "plan": ("plan.json", "plan.md"),
    "build_report": ("build.json",),
    "verdict": ("verdict.json",),
    "stack_verdict": ("verdict.json",),  # M4b Task 6
}
SCHEMA_IDS: dict[str, str] = {
    "plan": "switchboard.plan/1",
    "build_report": "switchboard.build/1",
    "verdict": "switchboard.verdict/1",
    "stack_verdict": "switchboard.stack_verdict/1",  # M4b Task 6
}
_SCHEMA_FILES = {
    "plan": "plan-1.json",
    "build_report": "build-1.json",
    "verdict": "verdict-1.json",
    "stack_verdict": "stack-verdict-1.json",  # M4b Task 6
}


def json_schema(kind: str) -> dict:
    doc = SCHEMAS[kind].model_json_schema(by_alias=True)
    return {"$id": SCHEMA_IDS[kind], **doc}


def write_json_schemas(dir: Path) -> list[Path]:
    """Write plan-1.json, build-1.json, verdict-1.json and (M4b Task 6)
    stack-verdict-1.json into `dir`.

    Regenerate the committed files after a model edit (from switchboard/):
    uv run python -c "from pathlib import Path;
    from switchboard.workflow.schemas import write_json_schemas;
    write_json_schemas(Path('src/switchboard/workflow/schemas'))"
    """
    written = []
    for kind, name in _SCHEMA_FILES.items():
        path = dir / name
        path.write_text(json.dumps(json_schema(kind), indent=2, sort_keys=True) + "\n")
        written.append(path)
    return written
