"""repolish Task 2: the status words (spec §2). The artifact is the one list
the TypeScript table is checked against (web/lib/status.test.ts reads it)."""

import json
import os

from switchboard.status import STATUSES, status_label
from tests.e2e.m4_harness import ARTIFACTS


def test_rp_status():
    rows = [[s, status_label(s)] for s in STATUSES]
    rows += [["quiet", status_label("quiet", 12)], ["quiet", status_label("quiet", 0)]]
    rows += [["unknown-kind", status_label("unknown-kind")]]
    rendered = json.dumps({"labels": rows}, indent=2, sort_keys=True) + "\n"
    path = ARTIFACTS / "rp_status.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
    assert all(label for _, label in rows)
