"""Bindings, step inputs and Core checks for stack verdicts (M4b spec §7.2).

Pure, except through the `GitFacts` the caller passes in (git: call
`check_stack_verdict` from a thread).

Rules this module keeps (the verdict is untrusted agent output):
- The envelope is bound to the step: `step_id` and every `BINDING_KEYS`
  field must equal the step's `input["binding"]` exactly. A mismatch is a
  foreign or stale verdict: the problems name the expected values and nothing
  else in it is examined. Core never corrects a verdict.
- The step's binding itself must agree with the snapshot facts and the step
  kind; when it does not, that is Core's bug (`InvariantBroken`), never a pass.
- Every PR number a finding names must be a PR of the snapshot; a per-PR
  reviewer may only report its own PR (others go in notes).
- Files and line ranges are checked at the head of the packet's PR (or the
  top head for a stack packet), never at a SHA the verdict names; commits
  must lie in that PR's range (or the combined range).
"""

import re
from dataclasses import dataclass
from typing import Any, Protocol

from switchboard.workflow.stack.types import SnapshotPrRow, SnapshotRow, TakenSnapshot

BINDING_KEYS = (
    "repository",
    "snapshot_id",
    "snapshot_digest",
    "scope",
    "pr_number",
    "reviewed_sha",
    "base_sha",
)
# The scope each review step kind reviews.
STEP_SCOPES = {"review_pr": "pr", "review_combined": "stack"}
# A path-like token in a packet's evidence (M4 review.PATH_TOKEN).
PATH_TOKEN = re.compile(r"[\w./-]+\.\w+(:\d+)?")


class GitFacts(Protocol):
    """The git questions the check asks (Task 5's `RepoGitFacts`). Each must
    answer False / None, not raise, for an unknown object."""

    def exists_at(self, sha: str, path: str) -> bool: ...
    def line_count(self, sha: str, path: str) -> int | None: ...
    def in_range(self, sha: str, base: str, head: str) -> bool: ...


@dataclass(frozen=True)
class PrFacts:
    number: int
    position: int
    head_sha: str
    diff_base_sha: str


@dataclass(frozen=True)
class SnapshotFacts:
    id: str
    digest: str
    repo_slug: str
    combined_base_sha: str
    top_head_sha: str
    prs: dict[int, PrFacts]  # by PR number
    order: tuple[int, ...]  # PR numbers, bottom first

    @classmethod
    def from_taken(cls, t: TakenSnapshot) -> "SnapshotFacts":
        prs = [
            PrFacts(p.number, p.position, p.head_sha, p.diff_base_sha) for p in t.prs
        ]
        return cls._build(
            t.id, t.digest, t.repo_slug, t.combined_base_sha, t.top_head_sha, prs
        )

    @classmethod
    def from_rows(
        cls, slug: str, s: SnapshotRow, prs: list[SnapshotPrRow]
    ) -> "SnapshotFacts":
        foreign = [p.number for p in prs if p.snapshot_id != s.id]
        if foreign:
            raise ValueError(
                f"PR rows {foreign} belong to another snapshot than {s.id}"
            )
        facts = [
            PrFacts(p.number, p.position, p.head_sha, p.diff_base_sha) for p in prs
        ]
        return cls._build(
            s.id, s.digest, slug, s.combined_base_sha, s.top_head_sha, facts
        )

    @classmethod
    def _build(
        cls,
        id: str,
        digest: str,
        slug: str,
        combined_base: str,
        top_head: str,
        prs: list[PrFacts],
    ) -> "SnapshotFacts":
        ordered = sorted(prs, key=lambda p: p.position)
        if not ordered:
            raise ValueError(f"snapshot {id} has no PRs")
        if [p.position for p in ordered] != list(range(1, len(ordered) + 1)):
            raise ValueError(f"snapshot {id}: PR positions are not 1..{len(ordered)}")
        by = {p.number: p for p in ordered}
        if len(by) != len(ordered):
            raise ValueError(f"snapshot {id}: a PR number appears twice")
        order = tuple(p.number for p in ordered)
        return cls(id, digest, slug, combined_base, top_head, by, order)


def binding_for(
    f: SnapshotFacts, scope: str, pr_number: int | None = None
) -> dict[str, Any]:
    """What the reviewer must echo. `KeyError` for a PR outside the snapshot."""
    if scope == "pr":
        pr = f.prs[pr_number]  # type: ignore[index]
        reviewed, base = pr.head_sha, pr.diff_base_sha
    elif scope == "stack":
        pr_number, reviewed, base = None, f.top_head_sha, f.combined_base_sha
    else:
        raise ValueError(f"unknown scope {scope!r}")
    return {
        "repository": f.repo_slug,
        "snapshot_id": f.id,
        "snapshot_digest": f.digest,
        "scope": scope,
        "pr_number": pr_number,
        "reviewed_sha": reviewed,
        "base_sha": base,
    }


def _count(value: Any, what: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{what} must be a positive integer, not {value!r}")
    return value


def pr_step_input(f: SnapshotFacts, position: int) -> dict[str, Any]:
    """The input of the `review_pr` step for the PR at `position` (1 = bottom)."""
    _count(position, "position")
    if position > len(f.order):
        raise ValueError(f"position {position} is outside 1..{len(f.order)}")
    number = f.order[position - 1]
    return {
        "snapshot_id": f.id,
        "position": position,
        "count": len(f.order),
        "pr_number": number,
        "binding": binding_for(f, "pr", number),
    }


def combined_step_input(f: SnapshotFacts) -> dict[str, Any]:
    return {
        "snapshot_id": f.id,
        "count": len(f.order),
        "binding": binding_for(f, "stack"),
    }


def next_step(
    step_kind: str, step_input: dict[str, Any]
) -> tuple[str, int | None] | None:
    """The recipe (spec §1.3), from the step's own input: (kind, position),
    or None when the review is finished. Malformed input is a ValueError."""
    count = _count(step_input.get("count"), "count")
    if step_kind == "stack_gate":
        return ("review_pr", 1)
    if step_kind == "review_pr":
        position = _count(step_input.get("position"), "position")
        if position > count:
            raise ValueError(f"position {position} is outside 1..{count}")
        if position < count:
            return ("review_pr", position + 1)
        return ("review_combined", None) if count >= 2 else None
    if step_kind == "review_combined":
        return None
    raise ValueError(f"{step_kind!r} is not a stack review step")


def _invariant(text: str) -> Exception:
    from switchboard.workflow.engine import InvariantBroken

    return InvariantBroken(text)


def _check_binding(step_kind: str, binding: Any, facts: SnapshotFacts) -> None:
    """Core's own binding must be the one the snapshot gives this step."""
    scope = STEP_SCOPES.get(step_kind)
    if scope is None:
        raise _invariant(f"{step_kind!r} steps do not take stack verdicts")
    if not isinstance(binding, dict) or set(binding) != set(BINDING_KEYS):
        raise _invariant(f"the {step_kind} step has no complete binding")
    try:
        want = binding_for(facts, scope, binding["pr_number"])
    except KeyError:
        want = None
    if binding != want:
        raise _invariant(
            f"the {step_kind} step's binding does not match snapshot {facts.id}"
        )


def check_stack_verdict(
    *,
    step_id: str,
    step_kind: str,
    binding: dict[str, Any],
    body: dict[str, Any] | None,
    facts: SnapshotFacts,
    git: GitFacts,
) -> list[str]:
    """Every problem with a schema-valid stack verdict (empty: none). `body`
    is the strict model's dump (`outputs.read_step_output`)."""
    _check_binding(step_kind, binding, facts)
    if not isinstance(body, dict):
        return ["no verdict was read"]
    problems: list[str] = []
    # Rule 1: the binding first. A foreign or stale verdict stops here.
    if body.get("step_id") != step_id:
        problems.append(
            f"`step_id` is {body.get('step_id')!r}; it must be exactly {step_id!r}"
            " (this review step; copy it from the Binding block)"
        )
    for key in BINDING_KEYS:
        if body.get(key) != binding[key]:
            problems.append(
                f"`{key}` is {body.get(key)!r}; it must be exactly {binding[key]!r}"
                " (copy it from the Binding block)"
            )
    if problems:
        return problems
    packets, verdict = body["packets"], body["verdict"]
    # Rule 2 (approved with packets is already a schema error).
    if verdict == "corrections_required" and not packets:
        problems.append(
            "corrections_required needs at least one packet; answer approved when"
            " there are no blocking findings"
        )
    for p in packets:
        problems += _packet(p, step_kind, binding, facts, git)
    for i, n in enumerate(body["notes"], 1):
        problems += _note(i, n, facts, git)
    return problems


def _location(
    what: str, sha: str, file: str | None, line_end: int | None, git: GitFacts
) -> list[str]:
    if file is None:
        return []
    if not git.exists_at(sha, file):
        return [f"{what}: `{file}` does not exist at {sha}"]
    if line_end is not None:
        lines = git.line_count(sha, file)
        if lines is not None and line_end > lines:
            return [
                f"{what}: `{file}` has {lines} lines at {sha}; line {line_end} is"
                " past the end"
            ]
    return []


def _packet(
    p: dict[str, Any],
    step_kind: str,
    binding: dict[str, Any],
    facts: SnapshotFacts,
    git: GitFacts,
) -> list[str]:
    pid, out = f"packet {p['id']}", []
    order = list(facts.order)
    # Rule 3: scope.
    if step_kind == "review_pr" and (
        p["scope"] != "pr" or p["prs"] or p["pr_number"] != binding["pr_number"]
    ):
        return [
            f'{pid}: in this PR review every packet has scope "pr", pr_number'
            f" {binding['pr_number']} and prs []; put problems in other PRs in notes"
        ]
    if p["scope"] == "stack":
        prs = p["prs"]
        if len(set(prs)) < 2 or len(set(prs)) != len(prs) or not set(prs) <= set(order):
            out.append(
                f"{pid}: a stack packet names at least two PRs of this stack in prs,"
                f" each once (from {order})"
            )
        if p["pr_number"] is not None and p["pr_number"] not in prs:
            out.append(f"{pid}: pr_number must be null or one of prs")
        sha, base, head = (
            facts.top_head_sha,
            facts.combined_base_sha,
            facts.top_head_sha,
        )
    else:
        pr = facts.prs.get(p["pr_number"])
        if pr is None:
            return [f"{pid}: pr_number must be one of {order}"]
        if p["prs"]:
            out.append(f'{pid}: prs must be [] for scope "pr"')
        sha, base, head = pr.head_sha, pr.diff_base_sha, pr.head_sha
    # Rule 4: location, at the SHA Core measured.
    file = p["file"]
    if file is None:
        if not PATH_TOKEN.search(p["evidence"]):
            out.append(
                f"{pid}: a packet without a file must cite a path in evidence (for"
                " example `core/queue.py:41`)"
            )
    else:
        out += _location(pid, sha, file, p["line_end"], git)
    # Rule 5: the commit.
    commit = p["commit"]
    if commit is None:
        if p["scope"] == "pr" and file is not None:
            out.append(
                f"{pid}: commit is required: the commit in {base}..{head} that"
                " introduced the problem"
            )
    elif not git.in_range(commit, base, head):
        out.append(f"{pid}: commit {commit} is not in {base}..{head}")
    return out


def _note(i: int, n: dict[str, Any], facts: SnapshotFacts, git: GitFacts) -> list[str]:
    number = n["pr_number"]
    if number is not None and number not in facts.prs:
        return [f"note {i}: pr_number must be one of {list(facts.order)}"]
    sha = facts.prs[number].head_sha if number is not None else facts.top_head_sha
    return _location(f"note {i}", sha, n["file"], n["line"], git)
