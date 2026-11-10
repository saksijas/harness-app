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

VERSION = "070.1"
TEXT_MAX = 600  # a longer finding is rarely *only* a process demand
KINDS = ("split", "spec", "docs")
REASONS = {
    "split": "a request to split the PR",
    "spec": "a request for spec gating",
    "docs": "a request for documentation gating",
}

_PR = r"(?:prs?|pull\s+requests?|change|changes|diff)"
_SPEC = r"(?:specs?|specification|design\s+doc(?:ument)?s?|rfcs?|adrs?|plan)"
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("split", re.compile(rf"\bsplit\b[^.;:]*\b{_PR}\b", re.I)),
    (
        "split",
        re.compile(
            r"\b(?:break|carve)\s+(?:it|this|the\s+\w+|this\s+\w+)\s+"
            r"(?:up|apart)\b",
            re.I,
        ),
    ),
    (
        "split",
        re.compile(
            r"\b(?:smaller|separate|multiple|several|its\s+own)\s+"
            r"(?:prs?|pull\s+requests?)\b",
            re.I,
        ),
    ),
    ("split", re.compile(r"\btoo\s+(?:large|big)\s+(?:to|for)\s+review\b", re.I)),
    (
        "spec",
        re.compile(
            r"\b(?:add|write|draft|needs?|requires?|missing|lacks?|no|"
            rf"without)\s+(?:an?\s+|the\s+)?(?:\w+\s+)?{_SPEC}\b",
            re.I,
        ),
    ),
    ("spec", re.compile(rf"\b{_SPEC}\s+(?:first|approval)\b", re.I)),
)
_DOCS = re.compile(r"\b(?:docs?|documentation|document\s+(?:this|it))\b", re.I)
_GATE = re.compile(
    r"\b(?:before\s+(?:merg\w*|landing|building|it\s+lands|this\s+lands)|first"
    r"|approv\w*|gat(?:e|ed|ing)|until)\b",
    re.I,
)
# Any of these and the text names a defect: never a process demand.
_DEFECT = re.compile(
    r"\b(?:bugs?|buggy|crash\w*|fail\w*|broken|breaks|breaking|wrong|incorrect\w*"
    r"|regress\w*|leak\w*|secur\w*|vulnerab\w*|race|deadlock\w*|exceptions?"
    r"|errors?|data\s+loss|lost|loses|missing\s+tests?|untested|injection"
    r"|unsafe|never\s+(?:checks?|stops?|ends?|returns?))\b",
    re.I,
)


@dataclass(frozen=True)
class Demand:
    kind: str  # split | spec | docs
    reason: str  # Core's one short reason


def of(text: str) -> Demand | None:
    """The process demand `text` only asks for, or None."""
    said = " ".join(str(text or "").split())
    if not said or len(said) > TEXT_MAX or _DEFECT.search(said):
        return None
    for kind, pat in _PATTERNS:
        if pat.search(said):
            return Demand(kind, REASONS[kind])
    if _DOCS.search(said) and _GATE.search(said):
        return Demand("docs", REASONS["docs"])
    return None


def split(
    findings: list[dict[str, Any]],
) -> tuple[list[tuple[dict[str, Any], Demand]], list[dict[str, Any]]]:
    """A verdict's findings as (process demands with theirs, the rest)."""
    demands, rest = [], []
    for f in findings:
        d = of(str(f.get("text") or ""))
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
