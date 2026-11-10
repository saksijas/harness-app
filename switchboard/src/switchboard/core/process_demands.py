"""070: a process demand never blocks (spec 2026-11-10-070 D1).

Pure and deterministic: no model call, no I/O. `of` reads one review
finding's text (or a verdict's text): a request to split the PR, or to add
spec or documentation gating, that names no defect and is short, is a
process demand. Conservative on purpose: a miss blocks as before; a false
hit would hide a real finding. The phrase list is Core text, versioned
with the prompts (`VERSION`). Core's response is in the two review gates:
compose/agents.ComposeAgentHandler.handle_tool (the notebook line) and
review_gh/flow._post (the GitHub conversation)."""

import re
from dataclasses import dataclass
from typing import Any

VERSION = "070.2"
TEXT_MAX = 300  # a longer finding is rarely *only* a process demand
KINDS = ("split", "spec", "docs")
REASONS = {
    "split": "a request to split the PR",
    "spec": "a request for spec gating",
    "docs": "a request for documentation gating",
}

# Review fix (tip fe6fa278): a substring match declined real defects that
# named "split", "spec" or "docs" in passing. Now every clause of the text
# must be one of the templates below in full (or a filler), the text names
# no code (backticks, calls, paths, file:line, identifiers) and no defect.
# When unsure, it is not a process demand.
_PR = r"(?:pr|pull request)"
_PRS = r"(?:prs|pull requests)"
_MANY = rf"(?:(?:smaller|separate|multiple|several|two) (?:{_PRS}|parts|pieces)|two)"
_NOUN = r"(?:spec|specification|design doc|design document|rfc|adr)"
_THIS = r"(?: for (?:this|it|this change|the change))?"
_GATE = r"(?:first|before (?:building|merging|this lands|it lands)(?: it)?)"
_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("split", rf"split (?:this|the) {_PR}(?: (?:up|apart))?(?: into {_MANY})?"),
    ("split", rf"split (?:out )?(?:this|the) (?:\w+ ){{0,3}}(?:change|changes|work"
              rf"|refactor|part)(?: out)? into (?:its own {_PR}|a separate {_PR}"
              rf"|separate {_PRS})"),
    ("split", rf"break (?:this|the) (?:{_PR}|change) (?:up|apart)(?: into {_MANY})?"),
    ("split", rf"break it (?:up|apart)(?: into {_MANY})?"),
    ("split", rf"(?:this|the) {_PR} is too (?:large|big)(?: to review)?"),
    ("split", rf"(?:this|the) {_PR} (?:should|must|needs to) be split"
              rf"(?: (?:up|into {_MANY}))?"),
    ("spec", rf"(?:add|write) (?:a|an) {_NOUN}{_THIS}(?: {_GATE})?"),
    ("spec", rf"(?:this|the) (?:{_PR}|change) (?:needs|requires|lacks|has no"
             rf"|is missing) (?:a |an )?{_NOUN}(?: {_GATE})?"),
    ("spec", rf"needs (?:a |an )?{_NOUN}(?: approval)?(?: {_GATE})?"),
    ("spec", rf"there is no {_NOUN}{_THIS}"),
    ("spec", rf"(?:write|add) a plan {_GATE}"),
    ("spec", rf"get (?:the|a) (?:{_NOUN}|plan) approved(?: {_GATE})?"),
    ("docs", rf"document (?:this|it)(?: in the (?:readme|docs))? {_GATE}"),
    ("docs", rf"(?:needs|add) (?:documentation|docs) {_GATE}"),
)  # fmt: skip
_COMPILED = tuple((k, re.compile(t, re.I)) for k, t in _TEMPLATES)
_FILLER = re.compile(
    r"please|thanks|get it approved|it is too (?:large|big)(?: to review)?"
    r"|it is hard to review|(?:to make it |so it is )?easier to review"
    r"|for review|first|before merging",
    re.I,
)
_CLAUSE = re.compile(r"[.!?;:,]+|\s+(?:and|then)\s+", re.I)
_LEAD = re.compile(r"^(?:please|also|and|then)\s+", re.I)
# Code named: backticks, a call, a path, file:line, an identifier, a digit.
_CODE = re.compile(r"`|\w\(|/|\\|\w:\d|\b\w+_\w+\b|\w\.\w|\d")
# Any of these and the text names a defect: never a process demand.
_DEFECT = re.compile(
    r"\b(?:bugs?|buggy|crash\w*|fail\w*|broken|breaks|breaking|wrong|incorrect\w*"
    r"|regress\w*|leak\w*|secur\w*|vulnerab\w*|race|deadlock\w*|exceptions?"
    r"|errors?|data\s+loss|lost|loses|tests?|untested|injection|unsafe|never"
    r"|check\w*|missing|drops?|ignores?|twice|instead|does not|doesn't|should not"
    r"|must not|null|none|timeout|lock|retry|rollback|refus\w*|off-by-one)\b",
    re.I,
)


@dataclass(frozen=True)
class Demand:
    kind: str  # split | spec | docs
    reason: str  # Core's one short reason


def _clause_kind(clause: str) -> str | None:
    """The demand kind `clause` is in full, "" for a filler, None else."""
    c = _LEAD.sub("", clause.strip())
    if not c or _FILLER.fullmatch(c):
        return ""
    for kind, pat in _COMPILED:
        if pat.fullmatch(c):
            return kind
    return None


def of(text: str) -> Demand | None:
    """The process demand `text` only asks for, or None (when unsure)."""
    said = " ".join(str(text or "").split())
    if not said or len(said) > TEXT_MAX or _CODE.search(said):
        return None
    if _DEFECT.search(said):
        return None
    kinds: list[str] = []
    for clause in _CLAUSE.split(said):
        kind = _clause_kind(clause)
        if kind is None:
            return None
        if kind:
            kinds.append(kind)
    return Demand(kinds[0], REASONS[kinds[0]]) if kinds else None


def split(
    findings: list[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], Demand]], list[dict[str, Any]]]:
    """A verdict's findings as (process demands with theirs, the rest)."""
    demands, rest = [], []
    for f in findings:
        # review fix: a finding pinned to a file or line is about code
        pinned = f.get("path") is not None or f.get("line") is not None
        d = None if pinned else of(str(f.get("text") or ""))
        if d is None:
            rest.append(f)
        else:
            demands.append((f, d))
    return demands, rest


def passes(body: dict[str, Any]) -> list[str]:
    """The demands' kinds when a `changes` verdict holds process demands
    only (its findings, or with none its text), and no follow-up; else []."""
    if body.get("kind") != "changes" or body.get("followups"):
        return []
    findings = body.get("findings") or []
    if findings:
        demands, rest = split(findings)
        return [] if rest else [d.kind for _, d in demands]
    d = of(str(body.get("text") or ""))
    return [d.kind] if d is not None else []


def reason(d: Demand) -> str:
    return f"process demand (070): {d.reason}; it never blocks"


def review_line(agent_id: str, kinds: list[str]) -> str:
    """The notebook's verdict line of a `changes` verdict that passes."""
    named = ", ".join(dict.fromkeys(kinds))
    return (
        f"{agent_id} review: approve (070: {len(kinds)} process demand(s)"
        f" declined: {named})"
    )
