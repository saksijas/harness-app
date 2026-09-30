#!/usr/bin/env python3
"""Daily token-cost census CLI (INFRA-555).

Thin wrapper around :mod:`hermes_orchestrator.token_census`, the tested
library this script defers all accounting logic to -- see that module's
docstring for the methodology (INFRA-552 weights, role/cause
vocabulary) and why ``review.settled`` receipts, not ``ci_merge_ledger``,
are the merged-candidate join source.

Run from a checkout of this repo (so ``hermes_orchestrator`` is
importable -- e.g. ``uv run python operator-tools/token-census.py``);
see ``docs/infra-555-candidate-notes.md`` for the deploy step that
points the existing usage-census LaunchAgent at this script instead of
copying it (copying it standalone would need ``hermes_orchestrator``
vendored onto ``PYTHONPATH`` separately).

Usage: token-census.py [--days N] [--out usage/token-latest.md] [...]
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running this script directly out of a checkout without an
# install step (`uv run python operator-tools/token-census.py`), the
# same way `hermes-impact`/`harness` are console-script entry points for
# an installed environment but this stays a plain path-based script, per
# the issue's own request for a `token-census` SCRIPT.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from hermes_orchestrator.token_census import main

if __name__ == "__main__":
    raise SystemExit(main())
