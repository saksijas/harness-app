"""Opt-in (M3c Task 11): one real sandboxed `cat` of a file in $HOME.

Spends one model turn on the configured Claude account, so it only runs with
`-m live` and SWITCHBOARD_LIVE_CONFIG pointing at a laptop-mode config dir
(no worker_user, sandbox enabled, home_confinement auto) whose first claude
account is logged in. It writes `~/.switchboard-doctor/canary.txt` and
`<worktree_root>/_doctor/control.txt` (reused, never deleted), exactly as
`switchboard doctor --canary` does.
"""

import os
from pathlib import Path

import pytest

from switchboard.config import load_config
from switchboard.doctor import home_canary

pytestmark = pytest.mark.live


async def test_a_real_sandboxed_cat_of_home_is_denied():
    cfg_dir = os.environ.get("SWITCHBOARD_LIVE_CONFIG")
    if not cfg_dir:
        pytest.skip(
            "set SWITCHBOARD_LIVE_CONFIG to a laptop-mode config dir with a "
            "logged-in claude account"
        )
    check = await home_canary(load_config(Path(cfg_dir)))
    # PASS needs both: the $HOME read denied AND the worktree control read
    # working (a broken sandbox denies everything); WARN means inconclusive.
    assert check.ok and not check.warn, check.detail
