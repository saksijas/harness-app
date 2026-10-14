"""The eval results on disk (P3 Task 5, draft §3.7): local only, files only.

    <eval_dir>/ledger.jsonl            the append-only index of runs
    <eval_dir>/runs/<id>/run.json      the run's options, fingerprint, status
    <eval_dir>/runs/<id>/results.jsonl one row per attempt
    <eval_dir>/runs/<id>/report.md     the run's own summary
    <eval_dir>/runs/<id>/instance/     the attempts' eval state dirs

Every row and `run.json` carry `format: 1` (draft §4, result-format
drift): a reader refuses a format it does not know instead of misreading it.

Ways the files could lie, written down before the code:
1. a half-written `run.json` after a crash: written to a temp file and
   renamed;
2. a torn last line in a `.jsonl` (a crash mid-append): readers skip a last
   line that is not JSON, and each append ends with a newline and an fsync,
   so a row is either whole or ignored;
3. two attempts' rows for one attempt id after `--resume`: the runner reads
   the done ids first and never writes a second row;
4. a row of an unknown format read as this one: `FormatError`.
"""

import json
import os
from pathlib import Path
from typing import Any

FORMAT = 1
LEDGER = "ledger.jsonl"
RUNS = "runs"
RUN_JSON = "run.json"
RESULTS = "results.jsonl"
REPORT = "report.md"
INSTANCE = "instance"


class FormatError(ValueError):
    """A results file of a format this Switchboard cannot read."""


def run_dir(eval_dir: Path, run_id: str) -> Path:
    return eval_dir / RUNS / run_id


def _check(row: dict[str, Any], where: Path) -> dict[str, Any]:
    if row.get("format") != FORMAT:
        raise FormatError(f"{where}: format {row.get('format')!r}, expected {FORMAT}")
    return row


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    """One whole row, flushed to disk before returning."""
    row = {"format": FORMAT, **row}
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, sort_keys=True) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Every row; a torn last line (a crash mid-append) is skipped, a torn
    line before it is an error."""
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    rows = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if i == len(lines) - 1:
                break
            raise FormatError(f"{path}: line {i + 1} is not JSON") from None
        rows.append(_check(row, path))
    return rows


def write_json(path: Path, record: dict[str, Any]) -> None:
    record = {"format": FORMAT, **record}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    os.replace(tmp, path)


def read_json(path: Path) -> dict[str, Any]:
    return _check(json.loads(path.read_text(encoding="utf-8")), path)


def ledger_rows(eval_dir: Path) -> list[dict[str, Any]]:
    return read_jsonl(eval_dir / LEDGER)


def last_finished_run(eval_dir: Path) -> str | None:
    """The id of the most recent run whose ledger says it finished."""
    rows = ledger_rows(eval_dir)
    finished = [r["run_id"] for r in rows if r.get("event") == "finished"]
    return finished[-1] if finished else None
