"""028 Task 1: classify a failed required check against the base commit.

Pure (spec 2026-11-03-028 §3). For a required command that failed at the
head, Core runs it once at the base; the two results (and, when the base
passed, one confirming re-run at the head) give one class:

- ``broken``: the command cannot run at the base either (it could not be
  launched there, or both runs are environment failures);
- ``inherited``: the base fails the same way (§3.1);
- ``regression``: the base passes and the re-run fails too, or the base
  fails differently;
- ``flaky``: the base passes and the re-run passes;
- ``unclassified``: no base to compare with.

Failing test ids (§3.2) are read from the kept output tail only. They are
text the candidate's command printed: cleaned, cut and capped here, and
never hashed into a receipt.
"""

import re
from dataclasses import dataclass
from typing import Literal

from switchboard.workflow.validation import (
    CommandResult,
    CommandSpec,
    canonical,
    environment_failure,
    sha256_hex,
)

Class = Literal["regression", "inherited", "flaky", "broken", "unclassified"]
CLASSES: tuple[Class, ...] = (
    "regression",
    "inherited",
    "flaky",
    "broken",
    "unclassified",
)

ID_MAX = 200
IDS_MAX = 50

_FORMATS = tuple(
    re.compile(p, re.MULTILINE)
    for p in (
        r"^FAILED (\S+)",  # pytest
        r"^\s*--- FAIL: (\S+)",  # go
        r"^test (\S+) \.\.\. FAILED",  # cargo
        r"^\s*FAIL\s+(\S+ > .+?)\s*$",  # vitest file > name
        r"^\s*[\u00d7\u2717] (.+?)(?:\s+\d+ms)?\s*$",  # vitest cross mark
        r"^\s*\u25cf (.+ \u203a .+?)\s*$",  # jest bullet, suite > name
    )
)


def _clean(raw: str) -> str:
    return "".join(ch for ch in raw if ch.isprintable())[:ID_MAX]


def failing_ids(output: str) -> tuple[str, ...] | None:
    """The failing test ids the output names, in order, deduplicated,
    cleaned and capped; None when no known format is seen."""
    found: list[tuple[int, str]] = []
    for pattern in _FORMATS:
        found.extend((m.start(), m.group(1)) for m in pattern.finditer(output))
    if not found:
        return None
    ids: list[str] = []
    for _, raw in sorted(found):
        cleaned = _clean(raw)
        if cleaned and cleaned not in ids:
            ids.append(cleaned)
            if len(ids) == IDS_MAX:
                break
    return tuple(ids) if ids else None


@dataclass(frozen=True)
class Side:
    """One run of one command: at the head, at the base, or the re-run."""

    exit_code: int | None
    timed_out: bool
    could_not_run: bool
    env_cause: str | None
    ids: tuple[str, ...] | None

    @property
    def passed(self) -> bool:
        return not self.could_not_run and not self.timed_out and self.exit_code == 0

    @classmethod
    def ran(cls, exit_code: int | None, timed_out: bool, output: str) -> "Side":
        cause = environment_failure(CommandResult(exit_code, output, timed_out))
        return cls(exit_code, timed_out, False, cause, failing_ids(output))

    @classmethod
    def not_run(cls) -> "Side":
        return cls(None, False, True, None, None)


@dataclass(frozen=True)
class Classified:
    cls: Class
    new_ids: tuple[str, ...] = ()
    shared_ids: tuple[str, ...] = ()


def needs_confirm(base: Side) -> bool:
    """A passing base calls for one confirming re-run at the head."""
    return base.passed


def _same_way(head: Side, base: Side) -> bool:
    if head.timed_out and base.timed_out:
        return True
    if head.timed_out or base.timed_out or head.exit_code != base.exit_code:
        return False
    if head.ids is None or base.ids is None:
        return True
    return set(head.ids) <= set(base.ids)


def classify(head: Side, base: Side | None, confirm: Side | None) -> Classified:
    if base is None:
        return Classified("unclassified")
    if base.could_not_run or (head.env_cause and base.env_cause):
        return Classified("broken")
    if base.passed:
        if confirm is None:
            raise ValueError("a passing base needs a confirming re-run")
        return Classified("flaky" if confirm.passed else "regression")
    if _same_way(head, base):
        return Classified("inherited", shared_ids=head.ids or ())
    if head.ids is not None and base.ids is not None:
        known = set(base.ids)
        return Classified(
            "regression",
            new_ids=tuple(i for i in head.ids if i not in known),
            shared_ids=tuple(i for i in head.ids if i in known),
        )
    return Classified("regression")


def cmd_digest(cmd: CommandSpec) -> str:
    """The base cache key of a command: what it runs, where, for how long."""
    return "sha256:" + sha256_hex(
        canonical({"argv": list(cmd.argv), "cwd": cmd.cwd, "timeout": cmd.timeout})
    )
