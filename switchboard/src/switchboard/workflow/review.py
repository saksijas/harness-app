"""Verdict checks, correction sets and Core-made packets (M4 Task 14; spec
§5.5, §4.4, §6.4-6.6). Pure, except `check_verdict`'s `exists_at` callback
(git; call `check_verdict` from a thread).

Rules this module keeps:
- A verdict is bound to the review step's binding (`repository`, `branch`,
  `reviewed_sha`, `base_sha`, `evidence_digest`) and to the step's id. Any
  mismatch is a problem naming the field and the exact expected value (the
  follow-up prompt shows it); Core never corrects a verdict.
- Files are checked at the binding's `reviewed_sha`, never at a SHA the
  verdict names.
- A re-review covers only the prior correction set plus regressions in the
  delta: every prior ref resolved or unresolved exactly once, new packets
  only on delta files (or `regression_of` a delta file).
- Packet refs are stable: `vd_…/pN` (review), `va_…/cN` (validation),
  `q_…/c1` (an agent-config deny); unresolved prior packets keep theirs.
- Nothing for publication (PR number, URL, branch to push) is ever read from
  a verdict: the schema has no such field and `branch` is only compared.
"""

import re
from collections.abc import Callable
from typing import Any

from switchboard.workflow.records import Receipt, Step

BINDING_FIELDS = ("repository", "branch", "reviewed_sha", "base_sha", "evidence_digest")
# A path-like token in a packet's evidence (`core/runs.py:12`, `README.md`).
PATH_TOKEN = re.compile(r"[\w./-]+\.\w+(:\d+)?")
EVIDENCE_TAIL_LINES = 200


def binding_for(view: Any, candidate: Any, validation: Any) -> dict[str, str]:
    """What the reviewer must echo (the review step adds its own step id)."""
    return {
        "repository": view.task.repo,
        "branch": candidate.branch,
        "reviewed_sha": candidate.head_sha,
        "base_sha": candidate.base_sha,
        "evidence_digest": validation.evidence_digest,
    }


def _binding(step: Step) -> dict[str, str]:
    binding = step.input.get("binding")
    if not isinstance(binding, dict) or not all(k in binding for k in BINDING_FIELDS):
        from switchboard.workflow.engine import InvariantBroken

        raise InvariantBroken(f"review step {step.id} has no binding to check against")
    return binding


def _refs_once(
    named: list[str], wanted: list[str], what: str, problems: list[str]
) -> None:
    missing = [r for r in wanted if r not in named]
    if missing:
        problems.append(
            f"{what} does not name {', '.join(missing)}: mark every packet of the"
            " prior correction set resolved or unresolved, exactly once"
        )
    duplicate = sorted({r for r in named if named.count(r) > 1})
    if duplicate:
        problems.append(
            f"{what} names {', '.join(duplicate)} more than once: name each prior"
            " packet exactly once"
        )
    unknown = sorted({r for r in named if r not in wanted})
    if unknown:
        known = ", ".join(wanted) or "none"
        problems.append(
            f"{what} names {', '.join(unknown)}, which is not in the prior"
            f" correction set (its packets are: {known})"
        )


def check_verdict(
    step: Step,
    body: dict,
    *,
    prior: Any | None,
    prior_set: list[dict],
    delta: list[str],
    exists_at: Callable[[str, str], bool],
) -> list[str]:
    """Every problem with a schema-valid verdict for `step` (empty: none).
    `prior` is the verdict a re-review answers (None on a first review),
    `prior_set` the correction set the builder answered for it, `delta` the
    files changed between the prior reviewed SHA and this candidate."""
    binding = _binding(step)
    problems: list[str] = []
    # Rule 2: the binding, first (it is what a stale or foreign verdict gets
    # wrong, and the follow-up must lead with it).
    for key in BINDING_FIELDS:
        got, want = body.get(key), binding[key]
        if got != want:
            problems.append(
                f"`{key}` is {got!r}; it must be exactly {want!r} (copy it from"
                " the Binding block)"
            )
    if body.get("step_id") != step.id:
        problems.append(
            f"`step_id` is {body.get('step_id')!r}; it must be exactly {step.id!r}"
            " (this review step; copy it from the Binding block)"
        )
    sha = binding["reviewed_sha"]
    packets: list[dict] = list(body.get("packets") or [])
    resolutions: list[dict] = list(body.get("resolved") or [])
    unresolved = [r for r in resolutions if r.get("status") == "unresolved"]
    # Rule 1.
    label = body.get("verdict")
    if label == "approved" and packets:
        problems.append("an approved verdict has no packets: remove them or answer"
                        " corrections_required")  # fmt: skip
    if label == "approved" and unresolved:
        refs = ", ".join(str(r.get("packet_id")) for r in unresolved)
        problems.append(
            f"an approved verdict cannot leave prior packets unresolved ({refs}):"
            " answer corrections_required"
        )
    if label == "corrections_required" and not packets and not unresolved:
        problems.append(
            "corrections_required needs at least one packet (a new one, or a prior"
            " packet marked unresolved)"
        )
    # Rule 3: the packets.
    ids = [str(p.get("id")) for p in packets]
    duplicate = sorted({i for i in ids if ids.count(i) > 1})
    if duplicate:
        problems.append(
            f"packet ids must be unique: {', '.join(duplicate)} is used more than once"
        )
    for p in packets:
        pid, file = p.get("id"), p.get("file")
        start, end = p.get("line_start"), p.get("line_end")
        if start is not None and end is not None and start > end:
            problems.append(f"packet {pid}: line_start {start} is after line_end {end}")
        if file is None:
            if not PATH_TOKEN.search(str(p.get("evidence") or "")):
                problems.append(
                    f"packet {pid} has no file, so its evidence must cite at least"
                    " one path (for example `core/runs.py:12`)"
                )
        elif not exists_at(sha, str(file)):
            problems.append(
                f"packet {pid}: file {file!r} does not exist at reviewed_sha {sha};"
                " name a file of the reviewed commit (or null for something missing)"
            )
    # Rule 4: the re-review scope.
    named = [str(r.get("packet_id")) for r in resolutions]
    if prior is None:
        if named:
            problems.append(
                "`resolved` must be empty on a first review (there is no prior"
                f" correction set); it names {', '.join(named)}"
            )
    else:
        wanted = [str(p.get("ref")) for p in prior_set]
        _refs_once(named, wanted, "`resolved`", problems)
        in_delta = set(delta)
        listed = ", ".join(sorted(in_delta)) or "no files"
        for p in packets:
            file, reg = p.get("file"), p.get("regression_of")
            if file in in_delta or (reg is not None and reg in in_delta):
                continue
            problems.append(
                f"packet {p.get('id')} is outside the delta: a re-review opens new"
                " packets only for regressions in the changed files (file in the"
                f" delta, or regression_of a delta file); the delta is: {listed}"
            )
    return problems


def correction_set(verdict_id: str, body: dict, *, prior_set: list[dict]) -> list[dict]:
    """The next correction set: the verdict's new packets with stable refs
    (`<verdict id>/<packet id>`), then every prior packet the verdict marked
    unresolved, carried with its own ref."""
    new = [
        {**p, "ref": f"{verdict_id}/{p['id']}", "carried": False}
        for p in body.get("packets") or []
    ]
    unresolved = {
        str(r.get("packet_id"))
        for r in body.get("resolved") or []
        if r.get("status") == "unresolved"
    }
    carried = [{**p, "carried": True} for p in prior_set if p.get("ref") in unresolved]
    return new + carried


def _failure_line(r: Receipt) -> str:
    argv = " ".join(r.argv)
    if r.timed_out:
        return f"`{argv}` (required check {r.name}) timed out"
    return f"`{argv}` (required check {r.name}) exited {r.exit_code}"


def validation_packets(validation_id: str, receipts: list[Receipt]) -> list[dict]:
    """One Critical packet per failed required command (spec §5.5); an
    advisory failure never becomes one."""
    out: list[dict] = []
    for r in receipts:
        if not r.required or r.status != "failed":
            continue
        argv = " ".join(r.argv)
        tail = "\n".join((r.output_tail or "").splitlines()[-EVIDENCE_TAIL_LINES:])
        evidence = _failure_line(r) + (f"; the last lines:\n{tail}" if tail else "")
        out.append(
            {
                "id": f"c{r.seq}",
                "ref": f"{validation_id}/c{r.seq}",
                "severity": "Critical",
                "file": None,
                "line_start": None,
                "line_end": None,
                "regression_of": None,
                "evidence": evidence,
                "acceptance_criterion": f"`{argv}` exits 0 within its timeout",
                "required_correction": f"make `{r.name}` pass without weakening it",
                "required_tests": [argv],
                "summary_plain": f"The required check {r.name} failed.",
                "carried": False,
            }
        )
    return out


def agent_config_packet(question_id: str, paths: list[str]) -> dict:
    """The packet a denied agent-configuration change becomes (spec §4.4)."""
    listed = ", ".join(paths)
    return {
        "id": "c1",
        "ref": f"{question_id}/c1",
        "severity": "Critical",
        "file": None,
        "line_start": None,
        "line_end": None,
        "regression_of": None,
        # M4S Task 18: the gate covers CI config too (spec §2 wording).
        "evidence": (
            f"The operator denied the change to agent or CI configuration: {listed}"
        ),
        "acceptance_criterion": (
            f"the task branch no longer changes {listed} against its base"
        ),
        "required_correction": (
            f"revert the agent or CI configuration changes ({listed}); keep the"
            " rest of the work"
        ),
        "required_tests": [f"git diff --stat <base>..HEAD -- {' '.join(paths)}"],
        "summary_plain": (
            "The operator did not allow this change to agent or CI configuration;"
            " undo it."
        ),
        # end M4S Task 18
        "carried": False,
    }
