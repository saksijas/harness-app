# A plan-approval wake can call its composed-task tools on its first turn

Date: 2026-11-03. Task t_db4bad6d4f62. The incident: jo-loans task
t_4664f952d86a (ONE-1718), build agent t_dae79e1a2cc6, plan commit
1f56a130b5. The plan approval (q_62fc0c0258b7) was answered at about 22:44 UTC.

## What happened

The operator approved the plan. Core turned the answer into a
`compose.answered` wake (`workflow/engine.py:1537` →
`compose/wakes.py` `ComposeWaker.answered` → `wake`, a `task_event`). The
orchestrator's session for it called `message_agent`, `note` and `wait_for`.
Each call failed with `No such tool available`. It then told the operator
the tools were missing, and the task sat until the operator wrote again.

Evidence: the orchestrator read that wake's CLI transcript
(`claude-c/projects/...orchestrator/3d691cba-....jsonl`, CLI 2.1.285, sdk-py,
bypassPermissions). The build agent cannot read the account dir from its
sandbox, so these lines are as reported:
- L10 22:44:43.212, the turn's first `prompt_snapshot`: no
  `mcp__switchboard__*` tool.
- L13 to L18, 22:44:48 to 22:44:50: `tool_use` named `message_agent`, `note`
  and `wait_for`. All three are **bare** names with no `mcp__switchboard__`
  prefix, and each one got `No such tool available`.
- L19 22:44:50.890, the next `prompt_snapshot`: the full `mcp__switchboard__*`
  set, followed by `deferred_tools_delta` (L20).
- L26: `mcp__switchboard__reply_to_user` succeeds. The model never retried
  with the prefixed names.

The orchestrator has since repeated the bare-name half: in a wake whose
tools were loaded, its first `message_agent` call got the same error.

What Core gives the session is right. `policy.session_tools("task_event")`
(`orchestrator/policy.py:331-333`) holds every composed-task tool. So does
`ClaudeBrain.ephemeral("task_event").options().allowed_tools`; I checked
the real brain's options, and `tests/test_compose_wake_classes.py:146` pins
this. The fault is in what the model sees and when it sees it.

## Root cause

Two faults, both on the task-event session:

1. **The task-event prompt names the tools bare and never gives their real
   names.** The chat prompt says `Your tools (mcp__switchboard__*): ...`
   (`orchestrator/prompt.py:49`), and so does the question prompt
   (`orchestrator/prompt.py:249`). The task-event wake's prompt is
   `_TASK_PREAMBLE + COMPOSE_RULES` (`compose/prompt.py:93-121`), and
   `COMPOSE_RULES` (`compose/prompt.py:23-90`) lists `spawn_agent`,
   `message_agent`, `wait_for`, `note`, … with no prefix anywhere. Core's own
   refusal texts also name bare tools, e.g. `approval.NO_PLAN` ("call
   request_plan_approval") and `caps.AT_TURN_CAP` ("call ask_operator or
   finish"). The model copies the name it read. Under bypassPermissions the
   CLI answers a bare name with `No such tool available`, and that error
   gives no hint of the real name.
2. **The first prompt goes out before the switchboard MCP server's tools
   have loaded.** `ClaudeBrain.open` (`orchestrator/claude_brain.py:371-415`)
   calls `client.connect()`. Then, only in a connector session (and the
   task-event session is one, `_CONNECTOR_WAKES`, `claude_brain.py:65`), it
   reads `get_mcp_status()` in `check_servers`
   (`runtimes/connector_session.py:92`) to switch off unlisted claude.ai
   connectors. Nothing waits for Switchboard's own server to be `connected`
   with its tools. `_attempt_fresh` (`orchestrator/agent.py:1002-1030`) then
   sends the prompt at once. With `strict_mcp_config=False` (the connector
   session) the CLI loads servers as they come and announces late tools by
   `deferred_tools_delta`. So the first turn can start with no
   `mcp__switchboard__*` tool at all (L10 against L19). Even a prefixed
   call made then would have failed.

Either fault alone can strand the wake. The plan-approval wake is the one
that shows it because it is the first wake whose job is to act at once
(`message_agent` the build agent). A wake that begins with reads gives the
tools time to load.

## The fix

1. **Real names in the task-event prompt** (`compose/prompt.py`,
   `_TASK_PREAMBLE`): one line with the chat prompt's wording: `Your tools
   are mcp__switchboard__<name>: the names below are short for them (call
   mcp__switchboard__message_agent, not message_agent).` `COMPOSE_RULES`
   stays as it is (the chat prompt carries it too, after its own prefix
   line), so its tests and the F22 rule hold. This is an eval gate path
   (F24): the PR carries an Eval delta block (`switchboard eval cite RUN`),
   or says why the operator has to run it.
2. **Wait for Switchboard's tools before the first prompt**
   (`orchestrator/claude_brain.py`, `open`). After `connect()`, and in
   every session (connector or not), poll `client.get_mcp_status()` until
   the `switchboard` server is `connected` and its `tools` include every
   name this session is shown (`_visible()`). Poll every 0.2 s, for at most
   `mcp_ready_timeout` (new class attribute, 20 s). If it is not ready by
   then, `open` closes the client and raises; `_attempt_fresh` already logs
   that as a failed attempt and retries once (`agent.py:702-704`). That
   beats running a turn with no tools. `check_servers` reads the status it
   gets after that, so a connector session does not query it twice. A
   client without `get_mcp_status` (the test fakes) skips the wait.
3. **A bare call names the real tool.** A bare call never reaches Core, and
   the CLI writes the `No such tool available` text, so Core cannot change
   that reply. Fix 1 is what stops the bare call. Core's own refusal texts
   that name a tool stay as they are: they now match the short names the
   prompt explains.

Not changed: the policy sets, the wake routing, `ComposeWaker`, the scope
rule. They were right.

## Regression test (written first, failing on main)

What could fail: (a) the task-event session is not shown a composed-task
tool; (b) its prompt names a tool that is not a real tool name, or never
gives the prefix; (c) the first prompt goes out before the switchboard
server's tools have loaded; (d) a server that never loads makes the turn run
anyway; (e) a wake of another kind changes.

- **E2E** `switchboard/tests/e2e/test_compose_wakes.py`,
  `test_plan_approval_wake_tools_from_the_first_turn` (ComposeWorld). This
  needs one small harness change: `ComposeBrain` gets `ephemeral(kind)` as
  `ClaudeBrain` has it, recording `session_kind`. Without it the
  Orchestrator reuses the user's brain, so the harness never runs a real
  task-event session. With the change, every wake in the harness runs in
  its own session, as in production. The test approves the plan by tapping
  Approve (`approved_task`), which wakes the orchestrator with
  `compose.answered`. It asserts that the wake's session kind is
  `task_event`, that its shown tools (the brain's `policy.session_tools`
  view) include spawn_agent, message_agent, stop_agent, wait_for, note,
  request_plan_approval, ask_operator, push_branch, open_pr, finish and the
  reads, and that the scripted `message_agent`, `note` and `wait_for` of
  that wake's first turn all succeed (`brain_calls` with no `is_error`).
  The build agent gets the message. Its artifact,
  `tests/e2e/artifacts/compose_plan_approval_tools.e2e.json`, records the
  wake kind, reason, shown tools and call results. The test covers (a) and
  (e).
- **Isolated** (the CLI is an external boundary)
  `switchboard/tests/test_compose_wake_classes.py`:
  - `test_task_prompt_tool_names_resolve`: every tool name
    `task_system_prompt` mentions resolves, with `MCP_PREFIX`, to a tool the
    task-event session is shown or one it lists as operator-only, and the
    prompt states the `mcp__switchboard__` prefix. Covers (b).
  - `test_open_waits_for_switchboard_tools`: a fake client whose
    `get_mcp_status` reports `switchboard` as `pending` twice, then
    `connected` with its tools. `open` returns only after that, and `ask`'s
    `query` comes after the last status read. Covers (c).
  - `test_open_fails_when_switchboard_never_loads`: the fake stays
    `pending`, so `open` raises after `mcp_ready_timeout` (set to 0.3 s in
    the test), closes the client and never calls `query`. Covers (d).

Run with `uv run python -m switchboard.devtools.testsel touched` from
`switchboard/`. The harness change touches `compose_harness.py`, not
`m4_harness`. If the tier still escalates (exit 3), the report says so, so
the operator can start `ci` by hand.
