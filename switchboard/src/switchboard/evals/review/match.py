"""Findings, references, candidate pairs and the per-PR metrics (P3 Task 7).

- A **finding** is a packet of the replayed verdict (`file`, `line_start`..
  `line_end`, its `summary_plain` and `evidence`), or a note with a file
  (non-blocking remarks: human reviews hold those too).
- A **reference** is a human comment of the task's reference file (harvest:
  `id`, `path`, `line`, `body`, `outcome` of `fixed | dismissed | unknown`).
- **Candidate pairs** (code, no model): each finding against each reference
  with the same file and a line within `LINE_WINDOW`, or a text similarity
  of at least `MIN_SIMILARITY`. Similarity is the Jaccard index of the two
  texts' lowercase word sets (words of 3+ letters or digits).
- The judge says `same | different` per pair; only `same` is a match.

Metrics per PR (`metrics`):
- `recall_fixed`: of the `fixed` references, the share some finding matched
  (None with no fixed reference), and `fixed_matched`, the count;
- `false_alarms` / `false_alarm_rate`: findings that matched no reference,
  i.e. that no human raised. Shown, never scored as wrong: a reviewer can be
  right where the humans were silent (rate None with no findings);
- `dismissed_matched` / `unknown_matched`: references of those outcomes some
  finding matched, shown apart from recall.

Ways the numbers could lie, written down before the code:
1. a dismissed or unknown comment counted in recall: recall reads only
   `fixed` references;
2. a candidate pair counted as a match without the judge: only pairs judged
   `same` match;
3. one finding matching two references counted as two false alarms avoided,
   or one reference matched twice counted twice: both sides are sets;
4. a finding with no file (`file: null`) never paired: it still pairs on
   text similarity.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LINE_WINDOW = 12
MIN_SIMILARITY = 0.3
OUTCOMES = ("fixed", "dismissed", "unknown")
_WORD = re.compile(r"[a-z0-9_]{3,}")


@dataclass(frozen=True)
class Finding:
    id: str
    file: str | None
    line_start: int | None
    line_end: int | None
    text: str

    def where(self) -> str:
        if self.file is None:
            return "(no file)"
        if self.line_start is None:
            return self.file
        if self.line_end in (None, self.line_start):
            return f"{self.file}:{self.line_start}"
        return f"{self.file}:{self.line_start}-{self.line_end}"


@dataclass(frozen=True)
class Reference:
    id: str
    path: str | None
    line: int | None
    body: str
    outcome: str

    def where(self) -> str:
        if self.path is None:
            return "(the PR conversation)"
        return self.path if self.line is None else f"{self.path}:{self.line}"


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def findings_of(verdict: dict[str, Any]) -> list[Finding]:
    """The packets, then the notes with a file, of a `verdict.json` body."""
    out: list[Finding] = []
    for p in verdict.get("packets") or []:
        if not isinstance(p, dict):
            continue
        text = "\n".join(str(p[k]) for k in ("summary_plain", "evidence") if p.get(k))
        file = p.get("file") if isinstance(p.get("file"), str) else None
        start = _int(p.get("line_start"))
        out.append(
            Finding(str(p.get("id") or f"p{len(out) + 1}"), file, start,
                    _int(p.get("line_end")) or start, text)
        )  # fmt: skip
    for i, n in enumerate(verdict.get("notes") or [], start=1):
        if isinstance(n, dict) and isinstance(n.get("file"), str):
            line = _int(n.get("line"))
            out.append(Finding(f"n{i}", n["file"], line, line, str(n.get("text", ""))))
    return out


def load_references(path: Path) -> list[Reference]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for c in data.get("comments", []):
        outcome = c.get("outcome")
        out.append(
            Reference(
                str(c["id"]),
                c.get("path") if isinstance(c.get("path"), str) else None,
                _int(c.get("line")),
                str(c.get("body", "")),
                outcome if outcome in OUTCOMES else "unknown",
            )
        )
    return out


def similarity(a: str, b: str) -> float:
    wa, wb = set(_WORD.findall(a.lower())), set(_WORD.findall(b.lower()))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _line_distance(f: Finding, r: Reference) -> int | None:
    if f.line_start is None or r.line is None:
        return None
    end = f.line_end if f.line_end is not None else f.line_start
    lo, hi = min(f.line_start, end), max(f.line_start, end)
    if lo <= r.line <= hi:
        return 0
    return min(abs(r.line - lo), abs(r.line - hi))


def is_candidate(f: Finding, r: Reference) -> bool:
    if f.file is not None and f.file == r.path:
        d = _line_distance(f, r)
        if d is not None and d <= LINE_WINDOW:
            return True
    return similarity(f.text, r.body) >= MIN_SIMILARITY


def candidate_pairs(
    findings: list[Finding], refs: list[Reference]
) -> list[tuple[Finding, Reference]]:
    return [(f, r) for f in findings for r in refs if is_candidate(f, r)]


def metrics(
    findings: list[Finding],
    refs: list[Reference],
    judged: list[tuple[Finding, Reference, str]],
) -> dict[str, Any]:
    """The per-PR numbers from the pairs the judge decided."""
    same = [(f, r) for f, r, v in judged if v == "same"]
    matched_f = {f.id for f, _ in same}
    matched_r = {r.id for _, r in same}
    by_outcome = {o: [r for r in refs if r.outcome == o] for o in OUTCOMES}
    fixed = by_outcome["fixed"]
    alarms = [f for f in findings if f.id not in matched_f]
    return {
        "recall_fixed": (
            round(sum(1 for r in fixed if r.id in matched_r) / len(fixed), 4)
            if fixed
            else None
        ),
        "fixed_matched": sum(1 for r in fixed if r.id in matched_r),
        "false_alarms": len(alarms),
        "false_alarm_rate": (
            round(len(alarms) / len(findings), 4) if findings else None
        ),
        "dismissed_matched": sum(
            1 for r in by_outcome["dismissed"] if r.id in matched_r
        ),
        "unknown_matched": sum(1 for r in by_outcome["unknown"] if r.id in matched_r),
    }
