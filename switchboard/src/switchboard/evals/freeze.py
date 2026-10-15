"""The held-out freeze, anchored outside the set (P3 Task 1, fix rounds 1-2).

`set.yaml` declares `held_out_digest` and `split_frozen_at`, but a set can
rewrite both. So the freeze is recorded outside the set, in
`<eval_dir>/freeze.json`, keyed by the set's resolved directory path (renaming
the set changes nothing). A record is created only by an explicit
`switchboard eval freeze`; `check` never creates one. `check` refuses:
- a set whose `split_frozen_at` has passed but has no record;
- a recorded set whose held-out digest changed, or whose `split_frozen_at` is
  now null or later than the record.
`eval refreeze --reason TEXT` accepts a deliberate change. Both commands append
`{at, set, old, new, reason}` to `<eval_dir>/freeze-log.jsonl`.

Out of scope: deliberately deleting `freeze.json` or editing the log. This is
a single-operator tool; the log is append-only, not tamper-evident.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from switchboard.evals.taskset import EvalSet, Problem

FREEZE = "freeze.json"
LOG = "freeze-log.jsonl"


class FreezeError(Exception):
    pass


def _read(eval_dir: Path) -> dict[str, dict]:
    path = eval_dir / FREEZE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
        return data
    except (OSError, ValueError) as exc:
        raise FreezeError(f"{path} is unreadable ({exc}); fix or remove it") from exc


def _write(eval_dir: Path, data: dict[str, dict]) -> None:
    eval_dir.mkdir(parents=True, exist_ok=True)
    tmp = eval_dir / (FREEZE + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")
    os.replace(tmp, eval_dir / FREEZE)


def _key(es: EvalSet) -> str:
    return str(es.root.resolve())


def check_freeze(
    es: EvalSet, eval_dir: Path, now: datetime | None = None
) -> list[Problem]:
    """Held-out problems. Records nothing."""
    now = now or datetime.now(UTC)
    frozen = es.spec.split_frozen_at
    try:
        rec = _read(eval_dir).get(_key(es))
    except FreezeError as exc:
        return [Problem("set", "held_out", str(exc))]
    if rec is None:
        if frozen is not None and now >= frozen:
            return [
                Problem(
                    "set",
                    "held_out",
                    "held-out split is frozen but not recorded; run "
                    "switchboard eval freeze",
                )
            ]
        return []
    problems = []
    actual = es.held_out_digest()
    recorded_at = datetime.fromisoformat(rec["frozen_at"])
    if frozen is None or frozen > recorded_at:
        problems.append(
            Problem(
                "set",
                "held_out",
                f"split_frozen_at is {frozen.isoformat() if frozen else 'null'} "
                f"but the split froze at {rec['frozen_at']} (recorded in "
                f"{eval_dir / FREEZE}); to accept a change: switchboard eval "
                "refreeze --reason TEXT",
            )
        )
    if actual != rec["held_out_digest"]:
        problems.append(
            Problem(
                "set",
                "held_out",
                f"the held-out tasks changed since the freeze: digest {actual} is "
                f"not the recorded {rec['held_out_digest']}; to accept a change: "
                "switchboard eval refreeze --reason TEXT",
            )
        )
    return problems


def _record(
    es: EvalSet, eval_dir: Path, reason: str, now: datetime | None, first: bool
) -> dict:
    now = now or datetime.now(UTC)
    if not reason.strip():
        raise FreezeError("a reason is required")
    if es.load_problems:
        raise FreezeError("fix the set's own problems first (switchboard eval check)")
    frozen = es.spec.split_frozen_at
    if frozen is None:
        raise FreezeError(
            "set split_frozen_at in set.yaml first: a freeze needs a date"
        )
    records = _read(eval_dir)
    old = records.get(_key(es))
    if first and old is not None:
        raise FreezeError(
            "the split is already recorded; to accept a change run "
            "switchboard eval refreeze --reason TEXT"
        )
    if not first and old is None:
        raise FreezeError("nothing is recorded yet; run switchboard eval freeze")
    actual = es.held_out_digest()
    if first and actual != es.declared_held_out_digest:
        raise FreezeError(
            f"the held-out digest {actual} is not the declared "
            f"{es.declared_held_out_digest}: update held_out_digest in set.yaml"
        )
    new = {
        "set_name": es.spec.name,
        "held_out_digest": actual,
        "frozen_at": frozen.isoformat(),
    }
    records[_key(es)] = new
    _write(eval_dir, records)
    entry = {
        "at": now.isoformat(),
        "set": _key(es),
        "old": old["held_out_digest"] if old else None,
        "new": actual,
        "reason": reason.strip(),
    }
    with (eval_dir / LOG).open("a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def freeze(
    es: EvalSet, eval_dir: Path, reason: str = "initial freeze", now=None
) -> dict:
    """Record the split for the first time (the declared digest must match)."""
    return _record(es, eval_dir, reason, now, first=True)


def refreeze(es: EvalSet, eval_dir: Path, reason: str, now=None) -> dict:
    """Accept a deliberate change to an already recorded split."""
    return _record(es, eval_dir, reason, now, first=False)
