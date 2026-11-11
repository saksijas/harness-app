"""Rung 2 (033, spec §4): the Research Scout's stars, adjusted by how often
the operator started or dismissed proposals of the same kind.

The model's rating is never changed; `score` is a separate ranking number.
Only the operator's own decisions count (an auto-started proposal is not
one), so autonomy never feeds its own ranking.

Ways it could fail, written down before the code:
1. a kind with no history moves at all;
2. one decision moves a kind as much as ten;
3. the score leaves 1..5, or an invalid rating gets a score;
4. an auto-start counts as the operator's accept.
"""

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from switchboard.improve.signals import Signal

MAX_SHIFT = 1.5
PRIOR = 4
ACCEPTS = ("started",)
REJECTS = ("dismissed", "skipped")


@dataclass(frozen=True)
class Rate:
    accepted: int = 0
    dismissed: int = 0

    @property
    def n(self) -> int:
        return self.accepted + self.dismissed


def kind_rates(signals: Iterable[Signal]) -> dict[str, Rate]:
    """Accepted (started) and dismissed (dismissed or skipped) per kind, the
    operator's decisions only."""
    acc: dict[str, list[int]] = {}
    for s in signals:
        if s.auto or s.kind not in (*ACCEPTS, *REJECTS):
            continue
        pair = acc.setdefault(s.category, [0, 0])
        pair[0 if s.kind in ACCEPTS else 1] += 1
    return {k: Rate(a, d) for k, (a, d) in acc.items()}


def shift(rate: Rate) -> float:
    """Laplace-smoothed accept rate around 0.5, damped by how many decisions
    there are: in (-MAX_SHIFT, MAX_SHIFT), 0 with no history."""
    p = (rate.accepted + 1) / (rate.n + 2)
    return MAX_SHIFT * (2 * p - 1) * rate.n / (rate.n + PRIOR)


def score(rating: Any, rate: Rate | None) -> float | None:
    """The rating adjusted for its kind, in 1..5 (2 decimals); None for an
    invalid rating."""
    if not isinstance(rating, int) or isinstance(rating, bool) or not 1 <= rating <= 5:
        return None
    adjusted = rating + (shift(rate) if rate is not None else 0.0)
    return round(min(5.0, max(1.0, adjusted)), 2)


def row_score(r: sqlite3.Row, rates: dict[str, Rate]) -> float | None:
    try:
        rating = (
            json.loads(r["evidence_json"] or "{}").get("proposal", {}).get("rating")
        )
    except (ValueError, AttributeError):
        return None
    return score(rating, rates.get(r["kind"]))


def ranked(rows: list[sqlite3.Row], rates: dict[str, Rate]) -> list[sqlite3.Row]:
    """`rows` (store.proposals: rating, then newest) by score; a stable sort,
    so the rating and the newest still break ties."""
    return sorted(rows, key=lambda r: -(row_score(r, rates) or 0.0))
