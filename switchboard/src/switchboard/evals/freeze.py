"""The held-out freeze, anchored outside the set (P3 Task 1, fix round 1).

`set.yaml` declares `held_out_digest` and `split_frozen_at`, but a set can
rewrite both. So the first `check` at or after `split_frozen_at` records
`{set_name, held_out_digest, frozen_at}` in `<eval_dir>/freeze.json`, and
every later check compares against that record. Moving `split_frozen_at` to
null or later after a record exists is refused. `eval refreeze --reason`
is the one way to accept a deliberate change; it logs to `freeze-log.jsonl`.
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


def check_freeze(
    es: EvalSet, eval_dir: Path, now: datetime | None = None
) -> list[Problem]:
    """Held-out problems. Records the freeze on the first check at or after
    `split_frozen_at` (when the declared digest matches the tasks)."""
    now = now or datetime.now(UTC)
    name, frozen = es.spec.name, es.spec.split_frozen_at
    actual = es.held_out_digest()
    try:
        records = _read(eval_dir)
    except FreezeError as exc:
        return [Problem("set", "held_out", str(exc))]
    rec = records.get(name)
    if rec is None:
        if frozen is None or now < frozen:
            return []
        if actual != es.declared_held_out_digest:
            return [
                Problem(
                    "set",
                    "held_out",
                    f"the held-out tasks changed after split_frozen_at "
                    f"{frozen.isoformat()}: digest {actual} is not the declared "
                    f"{es.declared_held_out_digest}",
                )
            ]
        records[name] = {
            "set_name": name,
            "held_out_digest": actual,
            "frozen_at": frozen.isoformat(),
        }
        _write(eval_dir, records)
        return []
    problems = []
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


def refreeze(
    es: EvalSet, eval_dir: Path, reason: str, now: datetime | None = None
) -> dict:
    """Record the current held-out digest; append the change to the log."""
    now = now or datetime.now(UTC)
    if not reason.strip():
        raise FreezeError("a reason is required")
    if es.load_problems:
        raise FreezeError("fix the set's own problems first (switchboard eval check)")
    records = _read(eval_dir)
    old = records.get(es.spec.name)
    frozen = es.spec.split_frozen_at or now
    new = {
        "set_name": es.spec.name,
        "held_out_digest": es.held_out_digest(),
        "frozen_at": frozen.isoformat(),
    }
    records[es.spec.name] = new
    _write(eval_dir, records)
    entry = {
        "at": now.isoformat(),
        "set_name": es.spec.name,
        "old": old["held_out_digest"] if old else None,
        "new": new["held_out_digest"],
        "reason": reason.strip(),
    }
    with (eval_dir / LOG).open("a") as f:
        f.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry
