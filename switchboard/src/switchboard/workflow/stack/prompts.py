"""Stack review prompts (M4b spec §6.2) on M4's `prompting.compose`.

Drift ruling S3: every value a PR author wrote (titles, descriptions,
authors, branch names, commit subjects, file paths) and every agent-written
finding goes through a data fence. Template slots carry only values
Switchboard makes: PR numbers, positions, counts, SHAs, ids and fixed
sentences, each checked here by type or pattern. Drift ruling S4: review
steps never get `ask_orchestrator`, so `routine=True` is refused."""

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from switchboard.workflow.outputs import out_dir_rel
from switchboard.workflow.prompting import (
    DIGEST_RE,
    ID_RE,
    REPO_INSTRUCTIONS_LABEL,  # M4S Task 19 (re-exported)
    ROUTINE_OFF,
    SHA_RE,
    Composed,
    _check,
    compose,
)
from switchboard.workflow.stack.types import FindingRow, SnapshotPrRow

# M4's `prompting.NAME_RE` was `^[a-z]+-v[0-9]+$`, so the plan's
# `stack-pr-review-v1` / `stack-combined-review-v1` could not load (drift T7).
# P2c Task 3 allows one inner hyphen (`helper-review-v1`); two still fail,
# so these names stand.
PR_TEMPLATE = "stackpr-v1"
COMBINED_TEMPLATE = "stackcombined-v1"

BINDING_KEYS = (
    "repository",
    "snapshot_id",
    "snapshot_digest",
    "scope",
    "pr_number",
    "reviewed_sha",
    "base_sha",
)
SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
FIELD_MAX = 300  # one flattened title, author or ref name inside a fence


# --- checks (slot values) ---------------------------------------------------------


def _int(value: object, what: str, lo: int = 0) -> int:
    if type(value) is not int or value < lo:
        raise ValueError(f"bad {what}: {value!r}")
    return value


def _sha(value: object, what: str) -> str:
    return _check(value, SHA_RE, what)


def _routine(routine: bool) -> str:
    if routine is not False:
        raise ValueError("stack review steps never get ask_orchestrator (ruling S4)")
    return ROUTINE_OFF


# agents gh: the gh line after the routine line (none: unchanged)
def _gh_rules(routine: bool, gh: str | None) -> str:
    text = _routine(routine)
    return f"{text}\n- {gh}" if gh else text


# end agents gh


def _checked_binding(binding: Mapping[str, Any]) -> dict[str, Any]:
    if set(binding) != set(BINDING_KEYS):
        raise ValueError(f"binding must have exactly {', '.join(BINDING_KEYS)}")
    scope = binding["scope"]
    if scope not in ("pr", "stack"):
        raise ValueError(f"bad scope: {scope!r}")
    number = binding["pr_number"]
    if scope == "pr":
        _int(number, "pr_number", 1)
    elif number is not None:
        raise ValueError("a stack binding has pr_number null")
    return {
        "repository": _check(binding["repository"], SLUG_RE, "repository"),
        "snapshot_id": _check(binding["snapshot_id"], ID_RE, "snapshot_id"),
        "snapshot_digest": _check(
            binding["snapshot_digest"], DIGEST_RE, "snapshot_digest"
        ),
        "scope": scope,
        "pr_number": number,
        "reviewed_sha": _sha(binding["reviewed_sha"], "reviewed_sha"),
        "base_sha": _sha(binding["base_sha"], "base_sha"),
    }


def _expect(binding: Mapping[str, Any], want: Mapping[str, Any]) -> None:
    for key, value in want.items():
        if binding[key] != value:
            raise ValueError(
                f"binding {key} is {binding[key]!r}; this prompt is for {value!r}"
            )


def _flat(value: object) -> str:
    """One line of PR-author text, for inside a fence only."""
    return " ".join(str(value).split())[:FIELD_MAX] or "(empty)"


# --- renderers ------------------------------------------------------------------
# render_binding and render_stack_table produce slot text (Switchboard values
# only); the others produce fence bodies.


def render_binding(binding: Mapping[str, Any]) -> str:
    b = _checked_binding(binding)
    return "\n".join(f"{k}: {json.dumps(b[k])}" for k in BINDING_KEYS)


def render_stack_table(prs: Sequence[SnapshotPrRow], current: int | None) -> str:
    """Bottom first: `#11  1a2b3c4..5d6e7f8  3 commits, 4 files`, the full
    range on a second line. Ref names and titles are in `stack_prs_untrusted`."""
    out: list[str] = []
    for pr in sorted(prs, key=lambda p: p.position):
        number = _int(pr.number, "PR number", 1)
        base = _sha(pr.diff_base_sha, "diff base")
        head = _sha(pr.head_sha, "head")
        commits = _int(pr.commits_total, "commit count")
        files = _int(pr.files_total, "file count")
        mark = "  <- this PR" if number == current else ""
        out.append(
            f"#{number}  {base[:7]}..{head[:7]}  {commits} commits, {files} files{mark}"
        )
        out.append(f"     {base}..{head}")
    return "\n".join(out)


def render_stack_prs(prs: Sequence[SnapshotPrRow], current: int | None) -> str:
    out: list[str] = []
    for pr in sorted(prs, key=lambda p: p.position):
        mark = " (this PR)" if pr.number == current else ""
        out.append(f"#{pr.number}{mark} title: {_flat(pr.title)}")
        out.append(f"    author: {_flat(pr.author)}")
        out.append(f"    base <- head: {_flat(pr.base_ref)} <- {_flat(pr.head_ref)}")
    return "\n".join(out) or "(none)"


def _more(listed: int, total: int) -> list[str]:
    return [f"… and {total - listed} more"] if total > listed else []


def render_commits(pr: SnapshotPrRow) -> str:
    lines = [f"{c.sha} {_flat(c.subject)}" for c in pr.commits]
    lines += _more(len(pr.commits), pr.commits_total)
    return "\n".join(lines) or "(none)"


def render_files(files: Sequence[Mapping[str, Any]], total: int | None = None) -> str:
    lines = [
        f"{_flat(f.get('path'))} +{f.get('added', '?')} -{f.get('deleted', '?')}"
        for f in files
    ]
    lines += _more(len(files), total if total is not None else len(files))
    return "\n".join(lines) or "(none)"


def render_findings(findings: Sequence[FindingRow]) -> str:
    out: list[str] = []
    for f in findings:
        if f.kind != "packet":
            continue  # notes omitted
        where = _flat(f.file) if f.file else "(no file)"
        if f.file and f.line_start is not None:
            where += f":{f.line_start}-{f.line_end or f.line_start}"
        pr = f"#{f.pr_number}" if f.pr_number else "stack"
        if f.prs:
            pr += " (PRs " + ", ".join(f"#{n}" for n in f.prs) + ")"
        out.append(
            f"{_flat(f.ref)} [{pr} {f.severity} {where}] {_flat(f.summary_plain)}"
        )
    return "\n".join(out) or "(none)"


def _excerpt(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[:cap] + "\n(truncated)"


def _counts(commits: int, files: int) -> str:
    return f"{_int(commits, 'commit count')} commits, {_int(files, 'file count')} files"


# --- composers ------------------------------------------------------------------


def pr_review_prompt(
    *,
    step_id: str,
    binding: Mapping[str, Any],
    pr: SnapshotPrRow,
    prs: Sequence[SnapshotPrRow],
    checklist: str | None,
    max_body: int,
    routine: bool = False,
    repo_instructions: str | None = None,  # M4S Task 19
    gh: str | None = None,  # agents gh: prompting.gh_line
) -> Composed:
    step_id = _check(step_id, ID_RE, "step_id")
    b = _checked_binding(binding)
    _expect(
        b,
        {
            "scope": "pr",
            "pr_number": pr.number,
            "reviewed_sha": pr.head_sha,
            "base_sha": pr.diff_base_sha,
            "snapshot_id": pr.snapshot_id,
        },
    )
    data = [
        ("stack_prs_untrusted", render_stack_prs(prs, pr.number)),
        ("pr_description_untrusted", _excerpt(pr.body_excerpt, max_body)),
        ("commits_untrusted", render_commits(pr)),
        ("files_untrusted", render_files(pr.files, pr.files_total)),
    ]
    if checklist is not None:
        data.append(("checklist", checklist))
    # M4S Task 19: the repository's instructions at the trusted merge-base,
    # the last section (workflow/repo_instructions).
    if repo_instructions:
        data.append((REPO_INSTRUCTIONS_LABEL, repo_instructions))
    # end M4S Task 19
    return compose(
        PR_TEMPLATE,
        {
            "step_id": step_id,
            "out_dir": out_dir_rel(step_id),
            "pr_number": str(pr.number),
            "position": f"{_int(pr.position, 'position', 1)} of {len(prs)}",
            "diff_base": b["base_sha"],
            "head": b["reviewed_sha"],
            "counts": _counts(pr.commits_total, pr.files_total),
            "stack_table": render_stack_table(prs, pr.number),
            "binding": render_binding(b),
            "routine": _gh_rules(routine, gh),  # agents gh
        },
        data,
    )


def combined_review_prompt(
    *,
    step_id: str,
    binding: Mapping[str, Any],
    prs: Sequence[SnapshotPrRow],
    files: Sequence[Mapping[str, Any]],
    files_total: int | None,
    checklist: str | None,
    findings: Sequence[FindingRow],
    routine: bool = False,
    repo_instructions: str | None = None,  # M4S Task 19
    gh: str | None = None,  # agents gh: prompting.gh_line
) -> Composed:
    step_id = _check(step_id, ID_RE, "step_id")
    if not prs:
        raise ValueError("a combined review needs the stack's PRs")
    order = sorted(prs, key=lambda p: p.position)
    b = _checked_binding(binding)
    _expect(
        b,
        {
            "scope": "stack",
            "reviewed_sha": order[-1].head_sha,
            "base_sha": order[0].diff_base_sha,
            "snapshot_id": order[0].snapshot_id,
        },
    )
    total = files_total if files_total is not None else len(files)
    data = [
        ("stack_prs_untrusted", render_stack_prs(order, None)),
        ("per_pr_findings", render_findings(findings)),
        ("files_untrusted", render_files(files, total)),
    ]
    if checklist is not None:
        data.append(("checklist", checklist))
    # M4S Task 19: the repository's instructions at the trusted merge-base,
    # the last section (workflow/repo_instructions).
    if repo_instructions:
        data.append((REPO_INSTRUCTIONS_LABEL, repo_instructions))
    # end M4S Task 19
    return compose(
        COMBINED_TEMPLATE,
        {
            "step_id": step_id,
            "out_dir": out_dir_rel(step_id),
            "count": f"stack of {len(order)} PRs",
            "combined_base": b["base_sha"],
            "top_head": b["reviewed_sha"],
            "counts": _counts(sum(p.commits_total for p in order), total),
            "stack_table": render_stack_table(order, None),
            "binding": render_binding(b),
            "routine": _gh_rules(routine, gh),  # agents gh
        },
        data,
    )
