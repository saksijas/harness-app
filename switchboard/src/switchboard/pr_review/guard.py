"""The output guard: nothing that looks like a secret is ever posted.

Runs on the rendered body and every inline comment before an effect is
enqueued. A match blocks the whole post -- it is never redacted and posted,
because a session that saw a secret is something to investigate, not to
paper over. Matches are reported by kind and location only; the matched
text is never repeated anywhere.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

#: Credential shapes. Shared with the console's tailnet read redaction
#: (Harness's ``remote.read_redaction``), so both recognize the same secrets.
SECRET_PATTERNS: Final = (
    ("github-token", re.compile(r"\bgh[opsur]_[A-Za-z0-9]{30,}\b")),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("slack-token", re.compile(r"\bxox[abpres]-[A-Za-z0-9-]{10,}\b")),
    ("slack-app-token", re.compile(r"\bxapp-\d-[A-Za-z0-9-]{10,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("openai-key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    (
        "aws-secret-key",
        re.compile(r"(?i)aws.{0,20}secret.{0,20}[=:]\s*['\"]?[A-Za-z0-9/+]{40}\b"),
    ),
    ("private-key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----")),
)

_PATTERNS: Final = (
    *SECRET_PATTERNS,
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
)


@dataclass(frozen=True)
class GuardMatch:
    kind: str
    location: str


def guard_output(texts: Iterable[tuple[str, str]]) -> tuple[GuardMatch, ...]:
    """``texts`` is ``(location, text)`` pairs; returns every match."""

    matches: list[GuardMatch] = []
    for location, text in texts:
        # A token split across a markdown line break is still a token.
        joined = re.sub(r"\s*\n\s*", "", text)
        for kind, pattern in _PATTERNS:
            if pattern.search(text) or pattern.search(joined):
                matches.append(GuardMatch(kind, location))
    return tuple(matches)
