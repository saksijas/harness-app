"""Opt-in live checklist of M5 (deploy/README.md, "M5 live checklist", L1-L5).
Skipped by default (`addopts = -m 'not live'`); nothing here spends quota.

    SWITCHBOARD_LIVE_CONFIG=/etc/switchboard \\
        uv run pytest -m live tests/live/test_m5_live.py -k l1 -s       # as root
    sudo -u switchboard env SWITCHBOARD_LIVE_CONFIG=/etc/switchboard \\
        SWITCHBOARD_LIVE_BACKUP_OUT=/var/backups/switchboard \\
        .venv/bin/pytest -m live tests/live/test_m5_live.py -k l2 -s   # daemon user
    uv run pytest -m live tests/live/test_m5_live.py -rs               # the rest

What each item is and who runs it:

- L1: here, `switchboard doctor` against the real config; the five M5 lines
  must be present and none a FAIL.
- L2: here, `switchboard backup` against the real state dir, then
  `PRAGMA integrity_check` on both copies (opened immutable: a copy of a WAL
  database is itself in WAL mode, and a plain open would add side files to
  the backup). Run it as the daemon user: the command refuses anyone else.
- L3 (a restart while a review runs: one PR), L4 (`systemctl kill -s KILL`
  during publication: one PR) and L5 (the offline install): by hand, on the
  server, with a scratch repo. They are listed below as skips so `-rs`
  prints each one.

Real output only goes into the M5 execution record ("Live checklist"). A
result that differs from what the code assumes is an open item or a fix with
the fake changed to match, never a fake adjusted on its own.
"""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from switchboard import cli

pytestmark = pytest.mark.live

CONFIG_ENV = "SWITCHBOARD_LIVE_CONFIG"
OUT_ENV = "SWITCHBOARD_LIVE_BACKUP_OUT"
M5_LINES = (
    "langgraph",
    "langgraph tracing",
    "graph saves",
    "executor",
    "graph threads",
)


def _config() -> str:
    value = os.environ.get(CONFIG_ENV)
    if not value:
        pytest.skip(
            f"{CONFIG_ENV} is not set (the real config dir, e.g. /etc/switchboard)"
        )
    return value


# --- L1: the doctor lines --------------------------------------------------------


def test_l1_doctor_shows_the_five_m5_lines(capsys: pytest.CaptureFixture[str]) -> None:
    config = _config()
    cli.main(["doctor", "--config", config])
    out = capsys.readouterr().out
    print(out)
    lines = out.splitlines()
    for name in M5_LINES:
        found = [x for x in lines if x.split(" ", 1)[-1].startswith(f"{name}:")]
        assert found, f"doctor printed no `{name}` line"
        print("L1", found[0])
        assert not found[0].startswith("FAIL"), found[0]


# --- L2: a backup of the real state dir -------------------------------------------


def test_l2_backup_of_the_real_state_dir(capsys: pytest.CaptureFixture[str]) -> None:
    config = _config()
    out_dir = os.environ.get(OUT_ENV)
    if not out_dir:
        pytest.skip(
            f"{OUT_ENV} is not set (an existing 0700 directory the daemon user owns)"
        )
    code = cli.main(["backup", "--config", config, "--out", out_dir])
    printed = capsys.readouterr()
    print(printed.out, printed.err)
    assert code == 0, printed.err
    backup = Path(printed.out.splitlines()[0])
    manifest = json.loads((backup / "manifest.json").read_text())
    names = [f["name"] for f in manifest["files"]]
    print("L2 manifest:", json.dumps(manifest, indent=2))
    assert names[1].endswith(".db"), names  # saves first, Core second
    forbidden = ("gh", "linear", "git", "hooks", "validation")
    assert not [n for n in names if n.split("/")[0] in forbidden], names
    for entry in manifest["files"]:
        if entry["status"] != "copied":
            continue
        path = backup / entry["name"]
        if path.suffix not in (".sqlite", ".db"):
            continue
        conn = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        try:
            answer = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        print("L2", entry["name"], "integrity_check:", answer)
        assert answer == "ok", entry["name"]


# --- The rest: by hand -------------------------------------------------------------

BY_HAND = {
    "L3": "delivery.executor: langgraph; one real delivery to a scratch repo, "
    "`systemctl restart switchboard` while the review runs: one PR, one notice, "
    "one thread in GET /api/workflows/<id>/graph",
    "L4": "a second scratch delivery; `systemctl kill -s KILL switchboard` during "
    "publication, then start: one PR, one remote branch update (the real "
    "counterpart of R4 to R6)",
    "L5": "the offline install: the wheelhouse steps of step 6e on a host with no "
    "route to PyPI, then `switchboard doctor` shows `langgraph` PASS",
}


@pytest.mark.parametrize("item", sorted(BY_HAND, key=lambda k: int(k[1:])))
def test_by_hand(item: str) -> None:
    pytest.skip(f"{item}: {BY_HAND[item]} (deploy/README.md, 'M5 live checklist')")
