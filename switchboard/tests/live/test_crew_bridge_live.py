"""088 R1: the protocol bridge against the real crew.py. Opt-in:
`uv run pytest -m live tests/live/test_crew_bridge_live.py`. Skipped when the
platform checkout (~/Repos/jo-solutions/platform-088, or
SWITCHBOARD_LIVE_PLATFORM) is absent.

It adds a detached `git worktree` of `origin/staging` in a temp dir (nothing
in the platform repo is checked out, changed, committed or pushed; the
worktree is removed afterwards) and runs, through `CrewPlatform`:
- `check`: every crew name the bridge calls exists with its parameters;
- (088 T17) `loops` and `launch-prompt`: crew's role, ceiling and prompt;
- `needs`: with LINEAR_API_KEY (environment, or ~/jo-bots/.env as the env
  file),
  a NeedsDoc whose ask items carry an askId. Without a key it must say
  `host: credential LINEAR_API_KEY`, and the needs half is skipped.

Ways it can fail, written first:
1. crew renamed or reshaped a name the bridge calls (check exits 4);
2. crew's import needs something `python3 -I` from the checkout lacks;
3. crew's items gained or lost a field NeedsDoc reads;
4. the askId join finds no comment id for an ask item.
"""

import os
import pwd
import shutil
import subprocess
from pathlib import Path

import pytest

from switchboard.config import CrewPlatformSettings
from switchboard.core.crew_platform import CrewPlatform, CrewPlatformError

pytestmark = pytest.mark.live

# the real home: the suite's conftest points HOME at a temp dir
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
PLATFORM = Path(
    os.environ.get("SWITCHBOARD_LIVE_PLATFORM")
    or HOME / "Repos/jo-solutions/platform-088"
)
# crew's own key file, given as crew_platform.env_file (the operator's setup)
ENV_FILE = Path(os.environ.get("SWITCHBOARD_LIVE_CREW_ENV") or HOME / "jo-bots/.env")
PYTHON = Path(shutil.which("python3") or "/usr/bin/python3")


@pytest.fixture
def staging(tmp_path):
    if not (PLATFORM / ".git").exists():
        pytest.skip(f"{PLATFORM} is absent")
    tree = tmp_path / "staging"
    git = ["git", "-C", str(PLATFORM)]
    subprocess.run(
        [*git, "worktree", "add", "--detach", str(tree), "origin/staging"],
        check=True, capture_output=True,
    )  # fmt: skip
    try:
        yield tree
    finally:
        subprocess.run(
            [*git, "worktree", "remove", "--force", str(tree)],
            check=False, capture_output=True,
        )  # fmt: skip


async def test_bridge_against_staging(staging, tmp_path):
    plat = CrewPlatform(
        CrewPlatformSettings(
            python=PYTHON,
            timeout_s=300,
            env_file=ENV_FILE if ENV_FILE.is_file() else None,
        ),
        staging,
        tmp_path,
    )
    assert plat.check_sync() == []
    # 088 T17: the crew view's verbs that read no network
    skill = ".claude/skills/crew-builder/SKILL.md"
    info = await plat.loops("Mustafa", {"b1": skill, "reviewer1": skill.replace(
        "builder", "reviewer")})  # fmt: skip
    assert (info.loops["b1"].role, info.loops["b1"].ceiling) == ("builder", 300000)
    assert info.loops["reviewer1"].ceiling == 200000
    prompt = await plat.launch_prompt("b1", "Mustafa", skill)
    assert prompt.startswith("You are crew loop mustafa-b1 on ") and skill in prompt
    # end 088 T17
    try:
        doc = await plat.needs(None)
    except CrewPlatformError as exc:
        if exc.reason == "host: credential LINEAR_API_KEY":
            pytest.skip("check passed; no LINEAR_API_KEY for needs")
        raise
    asks = [i for i in doc.items if i.kind.startswith(("T1", "T2"))]
    print(
        f"needs: {len(doc.items)} item(s), {len(asks)} ask(s), "
        f"{len(doc.unread)} unread, next sitting {doc.next_sitting}"
    )
    assert all(i.ask_id for i in asks), [i for i in asks if not i.ask_id]
