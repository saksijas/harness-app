#!/usr/bin/env python3
"""Offline replay harness CLI (INFRA-557 slice 2).

Thin wrapper around :mod:`hermes_orchestrator.child_replay`, the tested
library this script defers all planning/running/judging/reporting logic
to -- see that module's docstring for the corpus input contract and the
safety rails (never targets the live checkout or a ``~/.claude*`` path;
never invokes ``claude`` for real except via ``--execute``, which an
operator runs deliberately -- this script is never invoked with
``--execute`` by any build, test, or CI step).

Run from a checkout of this repo (so ``hermes_orchestrator`` is
importable -- e.g. ``uv run python operator-tools/child-replay.py``).

Usage:
  child-replay.py --corpus corpus.jsonl [--models haiku,sonnet,opus]
  child-replay.py --corpus corpus.jsonl --execute --out results.jsonl \
      [--max-replays N] [--budget F] [--run-judge] [--judge-model opus]
  child-replay.py --report --results results.jsonl [--report-out report.md]
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running this script directly out of a checkout without an
# install step, the same way operator-tools/token-census.py stays a
# plain path-based script rather than a console-script entry point.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from hermes_orchestrator.child_replay import main

if __name__ == "__main__":
    raise SystemExit(main())
