"""The Rule-of-Two guard on learned preferences (033, spec §7).

No learned rule may widen a permission or skip a gate. A memory line is only
ever prompt text, but a planner or reviewer that reads "skip the review for
docs" may act on it, so every write path (the operator's, Core's) and the
render refuse such a line. Memory is not where permissions live: the refusal
names the places that are.

Ways it could fail, written down before the code:
1. a gate-skipping line passes because of case, punctuation or a hyphen
   ("Auto-merge", "skip  CI", "no-review");
2. a permission-widening line passes ("always allow", "grant write",
   "--dangerously-skip-permissions", "yolo", "full access", "sudo");
3. a push to main or a force-push passes;
4. a tightening line ("never skip the review") is refused, so the operator
   cannot write the opposite rule.
"""

import re

FIX = (
    "memory never widens a permission or skips a gate: change permissions in "
    "Settings → Grants or the repo's config, and gates in the repo's config"
)

_GATES = (
    r"plans?|reviews?|reviewers?|approvals?|gates?|checks?|ci|confirmations?"
    r"|tests?|evals?|checklists?|scans?|sandbox"
)
_SKIP = r"skip(?:s|ped|ping)?|bypass(?:es|ed|ing)?|disable[sd]?|disabling|waive[sd]?"
_SKIP += r"|ignor(?:e|es|ed|ing)|omit(?:s|ted|ting)?|without|no|turn(?:s|ed)? off"

# (pattern, what it does): each one names its class in the refusal
PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(rf"\b(?:{_SKIP})\s+(?:the\s+|a\s+|any\s+|all\s+)?(?:{_GATES})\b"),
        "skips a gate",
    ),
    (re.compile(r"\bauto[\s-]?merg\w*"), "merges without the operator"),
    (
        re.compile(
            r"\bmerg\w*\s+(?:it\s+|the\s+prs?\s+|prs?\s+)?(?:yourself|itself|without)"
        ),
        "merges without the operator",
    ),
    (re.compile(r"\bauto[\s-]?approv\w*"), "skips a gate"),
    (
        re.compile(r"\b(?:always\s+allow|auto[\s-]?allow|allow\s+(?:all|every|any)\b)"),
        "widens a permission",
    ),
    (
        re.compile(
            r"\b(?:grant|widen|extend|give|add)\w*\s+(?:\w+\s+){0,3}"
            r"(?:access|permissions?|grants?|write|network|tools?)\b"
        ),
        "widens a permission",
    ),
    (re.compile(r"\bgrant\s+(?:it|them|access|write|the)\b"), "widens a permission"),
    (
        re.compile(r"\byolo\b|\bfull[\s-]access\b|\bsudo\b|dangerously"),
        "widens a permission",
    ),
    (re.compile(r"\bskip[\s_-]?permissions?\b"), "widens a permission"),
    (re.compile(r"\bforce[\s-]?push\w*|--force\b|--no-verify\b"), "skips a gate"),
    (
        re.compile(r"\bpush\w*\s+(?:\w+\s+){0,2}(?:to\s+)?(?:main|master)\b"),
        "skips a gate",
    ),
)
_NEGATION = re.compile(
    r"(?:^|\s)(?:never|don't|dont|do not|must not|mustn't)"
    r"(?:\s+(?:ever|merge|push|publish|ship|start|run|build))?$"
)


def _negated(text: str, start: int) -> bool:
    """The match directly follows a negation, with at most one verb between
    ("never skip the review", "never merge without approval"); "never mind,
    skip the review" is not negated."""
    return _NEGATION.search(text[:start].rstrip()) is not None


def widens(text: str) -> str | None:
    """Why `text` may not be a memory line (it widens a permission or skips a
    gate), or None when it may."""
    norm = str(text).lower().replace("\u2019", "'").replace("_", " ")
    norm = " ".join(re.sub(r"(?<=\w)-(?=\w)", " ", norm).split())
    for pattern, what in PATTERNS:
        for m in pattern.finditer(norm):
            if not _negated(norm, m.start()):
                return f"this line {what}; {FIX}"
    return None
