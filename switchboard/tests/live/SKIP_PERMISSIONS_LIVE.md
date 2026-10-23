# Live check: skip-permissions mode on the bundled Claude CLI

`test_bypass_permissions_still_routes_ask_and_hook_decisions` in
`test_claude_live.py` checks the CLI behaviour skip-permissions mode rests
on (plan step 1). Re-run it after every CLI upgrade; if it fails, set
`skip_permissions: false` in switchboard.yaml until the design is fixed.

- Run: 2026-10-23T15:06:46Z, bundled CLI `2.1.285 (Claude Code)`
  (`claude_agent_sdk/_bundled/claude --version`), account `claude-c`.
- Command, from `switchboard/`, with every `GIT_*` variable unset:

      SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=~/switchboard-accounts/claude-c \
        uv run pytest -s -m live \
        "tests/live/test_claude_live.py::test_bypass_permissions_still_routes_ask_and_hook_decisions"

- What each assertion showed:
  1. a Bash command the hook lets through runs with no `can_use_tool` call:
     `plain.txt` was written and `echo plain-ok` is not among the calls;
  2. a hook `deny` blocks the call: `denied.txt` does not exist;
  3. a hook `ask` reaches `can_use_tool`: `echo ASKME` is among the calls, the
     operator was asked (`permission`) and `asked.txt` was written;
  4. AskUserQuestion reaches the operator (`decision`) and the answer comes
     back: the reply was "blue".

Full output:

```
============================= test session starts ==============================
platform darwin -- Python 3.13.17, pytest-9.1.1, pluggy-1.6.0
rootdir: /Users/mustafamahmutovic/switchboard-worktrees/harness-app/t_5ea993126550/switchboard
configfile: pyproject.toml
plugins: asyncio-1.3.0, langsmith-0.14.4, anyio-4.15.1
asyncio: mode=Mode.AUTO, debug=False, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collected 1 item

tests/live/test_claude_live.py can_use_tool calls: [('Bash', 'echo ASKME > asked.txt'), ('AskUserQuestion', '')]
questions: ['permission', 'decision']
.

============================== 1 passed in 10.37s ==============================
```
