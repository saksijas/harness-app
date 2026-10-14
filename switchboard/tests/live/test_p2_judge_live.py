"""P2 Task 7: one real judge call (Haiku, no tools, one turn) on a tiny
fixture. Opt-in: `-m live` with SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR set."""

import os
from pathlib import Path

import pytest

from switchboard.config import PrWatchSettings
from switchboard.prwatch import judge
from switchboard.runtimes.sandbox import isolation_options
from switchboard.workflow.prompting import fence

pytestmark = pytest.mark.live

HEAD = "a" * 40


async def test_judge_rules_a_tiny_fixture():
    config_dir = Path(os.environ["SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"])
    block = "\n".join(
        [
            "## Comment C1",
            fence(
                "comment",
                "file: calc.py line 2\nby: alice\n\n"
                "Use integer division here: `total // count`.",
            ),
            "Reply [new]",
            fence("reply", "by: bob\n\ndone"),
            "Diff of the file for C1:",
            fence(
                "diff",
                "commit bbbbbbb\n@@ -2 +2 @@\n-    return total / count\n"
                "+    return total // count",
            ),
        ]
    )
    prompt = judge.render_prompt("octo/app#1", HEAD, [block])
    s = PrWatchSettings()
    text = await judge.ask_model(
        prompt,
        model=s.judge_model,
        timeout_s=180,
        cli_path=None,
        isolation=isolation_options(config_dir, None),
    )
    answer = judge.parse_answer(text)
    assert answer is not None, text
    assert judge._bind(answer, HEAD, HEAD, {"C1"}) is None, text
    assert answer["findings"][0]["verdict"] == "fixed", text
