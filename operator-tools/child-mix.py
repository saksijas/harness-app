#!/usr/bin/env python3
"""Child-task model-mix inventory and baseline CLI (INFRA-557 slice 1).

Thin wrapper around :mod:`hermes_orchestrator.child_mix`, the tested
library this script defers all linkage/classification/metrics logic to
-- see that module's docstring for the parent/child transcript linkage
this reproduces and for exactly what "seats stay on Opus" does and does
not cover in this slice (classification + baseline only; the replay
harness and any model-mix rollout are separate slices).

Run from a checkout of this repo (so ``hermes_orchestrator`` is
importable -- e.g. ``uv run python operator-tools/child-mix.py``).

Usage: child-mix.py [--days N] [--out usage/child-mix-latest.md]
                     [--corpus-out PATH] [--per-class N] [...]
"""

from __future__ import annotations

import sys
from pathlib import Path

# Allow running this script directly out of a checkout without an
# install step (`uv run python operator-tools/child-mix.py`), the same
# path-based convention `token-census.py` uses.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from hermes_orchestrator.child_mix import main

if __name__ == "__main__":
    raise SystemExit(main())
