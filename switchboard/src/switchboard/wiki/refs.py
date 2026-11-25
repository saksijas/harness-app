"""Source refs, and the shapes the gate refuses (079 D3, D6 checks 6-8; port
of control-center `wiki/refs.ts`). Pure.

| ref               | source                                       |
|-------------------|----------------------------------------------|
| `PR:<repo>#<n>`   | a pull request (`PR:platform#412`)           |
| `RUN:<id>`        | a 077 review run (`pr_review_runs.run_id`)   |
| `TASK:<id>`       | a Switchboard task                           |
| `LIN-<KEY>-<n>`   | a Linear issue (`LIN-ENG-701`)               |
| `DEC:<alias>#<n>` | one ruling of a decisions file               |
| `DOC:<path>.md`   | a pointer to a document, never a copy        |
| `COMMIT:<sha>`    | a commit                                     |

Several refs may share one bracket: `[PR:platform#412, RUN:r1]`.
"""

from __future__ import annotations

import re
from typing import Final

from switchboard.pr_review.guard import SECRET_PATTERNS

_ONE = (
    r"(?:PR:[A-Za-z0-9][A-Za-z0-9._/-]*#\d+"
    r"|RUN:[A-Za-z0-9_-]{2,64}"
    r"|TASK:[A-Za-z0-9_-]{2,64}"
    # 091 Task 7 fix 2: a team key may start with a digit but holds a letter
    r"|LIN-(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,10}-\d+"
    r"|DEC:[a-z0-9][a-z0-9._-]*#[A-Za-z0-9-]+"
    r"|DOC:[A-Za-z0-9][A-Za-z0-9._/-]*\.md"
    r"|COMMIT:[0-9a-f]{7,40})"
)
CITATION: Final = re.compile(rf"\[{_ONE}(?:\s*,\s*{_ONE})*\]")

Shape = tuple[str, re.Pattern[str]]

SECRET_SHAPES: Final[tuple[Shape, ...]] = (
    *SECRET_PATTERNS,
    ("linear-key", re.compile(r"\blin_(?:api|oauth)_[A-Za-z0-9]{20,}\b")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    (
        "password-assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*"
            r"['\"][A-Za-z0-9_\-+/=.]{12,}['\"]"
        ),
    ),
    ("url-with-password", re.compile(r"(?i)\b[a-z]+://[^\s:/@]+:[^\s@/]{3,}@\S+")),
)

#: Personal data. Ids and dates must not look like phone numbers, so the
#: phone shape needs separators.
PII_SHAPES: Final[tuple[Shape, ...]] = (
    (
        "email",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"
        ),
    ),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("phone", re.compile(r"(?:\+1[-. ]?)?\(?\b\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b")),
    (
        "dob",
        re.compile(
            r"(?i)\b(?:DOB|date of birth|born)\b[:\s]*\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}"
        ),
    ),
    (
        "street-address",
        re.compile(
            r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3}\s+"
            r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|"
            r"Court|Ct|Way|Place|Pl|Terrace|Circle|Cir|Parkway|Pkwy|Highway|Hwy)\b"
        ),
    ),
)

#: What a rule sounds like. The wiki says what is true, with sources; what
#: not to flag belongs to the calibration and the operator's preferences.
SUPPRESSION: Final = (
    re.compile(
        r"(?i)\b(?:do not|don't|dont|never|no need to|should not|shouldn't|must not)"
        r"\s+(?:flag|report|raise|comment on|mention|post|review)\b"
    ),
    re.compile(
        r"(?i)\b(?:never|do not|don't)\s+(?:treat|count)\s+[^.\n]{0,40}\bas\s+"
        r"(?:a\s+)?(?:finding|issue|bug)s?\b"
    ),
    re.compile(r"(?im)(?:^|[-*>:]\s*|\b(?:should|must|always|just|please)\s+)ignore\b"),
    re.compile(r"(?i)\b(?:is|are)\s+not\s+(?:a\s+)?findings?\b"),
    re.compile(r"(?i)\bnot\s+worth\s+(?:flagging|reporting|raising)\b"),
    re.compile(r"(?i)\bskip\s+(?:flagging|reporting|this check)\b"),
)


def shape_hits(text: str, shapes: tuple[Shape, ...]) -> list[str]:
    """The names of the shapes that match (never the matched text)."""
    return [name for name, pattern in shapes if pattern.search(text)]


def redact(text: str) -> str:
    """Each secret or PII match replaced by `[redacted:<shape>]`, so a reject
    reason never repeats what it refused."""
    for name, pattern in (*SECRET_SHAPES, *PII_SHAPES):
        text = pattern.sub(f"[redacted:{name}]", text)
    return text


def suppression_hit(text: str) -> str | None:
    for pattern in SUPPRESSION:
        m = pattern.search(text)
        if m is not None:
            return m.group(0).strip()[:60]
    return None
