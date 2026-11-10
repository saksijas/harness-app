# 030: Context hand-off before auto-compact

**Roadmap item:** [030](../followups/README.md#030--context-hand-off-before-auto-compact).
**Depends on:** 015 W3 (the resume note). That note does not exist yet, so this spec builds the minimal version it needs (§4).
**Status:** design, 2026-11-03.

## 1. Problem and goal

A long build turn reaches the model's auto-compact. The compacted session loses detail from the middle of the work, and the summary that replaces it is the model's, not the builder's.

Goal: Core watches each build run's context use. Past a threshold, 60% by default and below the auto-compact point, Core asks the builder to commit, write a resume note and end its turn. Core then continues the same run in a fresh session of the same agent. That session gets the agent's own prompt, the plan, the resume note and the diff so far.

**Done:**
- In a test with a fake runtime, rising context use produces exactly one hand-off message per session, and the fresh session's first prompt contains the note (an E2E test in `tests/e2e/`).
- Live check: a real long build finishes without an auto-compact. This is a live item and is not a gate for this PR (§9).

## 2. Scope

The only build runs left are **composed build agents** (`compose_agents.capability = "build"`). Deliver's build step was removed in 031 Task 14. The hand-off therefore applies only to the runs of composed build agents. Read, review and research agents do not hand off: their turns are short, and they have no commits to carry over.

Not in scope:
- A per-persona threshold. There is one setting for now (§7).
- A Codex-specific estimate. Codex hands off only when it reports its context window itself (§3.2).
- Changes to the restart templates (`restart-v1`) or the stall policy.

## 3. The signal: context use per model call

The existing `UsageSample` is a running total of tokens spent. It says nothing about how full the window is. This item adds a second signal:

```python
# runtimes/base.py
@dataclass(frozen=True)
class ContextUse:
    used_tokens: int    # tokens in the window at the last model call
    window_tokens: int  # the model's context window
```

The signal reaches Core through a new `RuntimeCallbacks.context_use(run_id, use)` method. Like the other M4R signals, a callbacks object without the method is not told (`getattr`, guarded), and the method never raises.

### 3.1 Claude

The source is each main-loop `AssistantMessage` that carries `usage` (`parent_tool_use_id is None`; sub-agents have their own windows).
- `used_tokens` = `input_tokens + cache_read_input_tokens + cache_creation_input_tokens + output_tokens` of that call.
- `window_tokens` comes from the first of these that is known:
  1. the `contextWindow` of the model in the latest `ResultMessage.model_usage` on this connection;
  2. the `rawMaxTokens` of one `client.get_context_usage()` call per connection. It runs as a background task, bounded to 10 s, and any error leaves it unknown;
  3. a fallback from the model name: 1,000,000 when the name ends in `[1m]`, otherwise 200,000.

This is reported mid-turn, after every model call. That matters because a composed build is often a single long turn.

### 3.2 Codex

The source is `thread/tokenUsage/updated`, and only when `tokenUsage.modelContextWindow` is a positive integer. The fake app-server sends `null`, and a missing window means no report.
- `used_tokens` = `last.totalTokens` when that is a count, otherwise `last.inputTokens + last.outputTokens`.

Codex reports `last` per model request, which is also what its own percentage uses. Live item L2-030 checks this (§9).

## 4. The resume note (minimal 015 W3)

The note is the **final message of the hand-off turn**. Core asks for it with a fixed first line:

```
RESUME NOTE
Done: ...
Unfinished: ...
Resume with: <the exact command or next step>
```

Core takes the turn's final text (the `turn_finished` summary) as the note when the text contains a line that is exactly `RESUME NOTE`. The note is capped at 4,000 characters and goes to the fresh session fenced as `resume_note_untrusted`. It is the builder's own words, so it is data, never instructions.

Making the note the final message, not a file, keeps it out of the diff and the published branch. It also needs no new path in the worktree. The rest of 015 W3 (turn discipline in the `-v2` templates) remains 015's work.

## 5. Core: `RunManager`

### 5.1 The ask

`RunManager.context_use(run_id, use)` never raises. It asks for a hand-off when **all** of these hold:
- `compose.context_handoff_percent` is greater than 0;
- the run is a composed **build** agent's current run and the agent has not ended;
- the run's status is `running` and its session is live (`runtime.has_session`);
- `100 * used / window >= percent`;
- this run has no ask yet for its current **generation**. The generation is the number of `run.context_handoff` events of the run so far;
- the run has had fewer than `MAX_HANDOFFS` (5) hand-offs.

The ask itself:
1. One event `run.context_handoff_asked` with `{generation, used_tokens, window_tokens, percent}`. The event is the durable record that the ask was sent, so a repeat sample or a daemon restart never asks twice.
2. The hand-off message (Core's text, §6.1), sent with `runtime.send(run_id, text, "queue")`.

A send that fails is logged, and the event stays. Core does not ask again in that generation; the session then compacts as it would without this feature.

### 5.2 The hand-off

`turn_finished(run_id, summary)` runs a check first. If the run's current generation has an ask, the summary holds a `RESUME NOTE` line, and the agent is a live build agent, Core hands off **instead of** going idle:
- no `idle` status, no `on_idle`, no notebook summary and no wake;
- the hand-off itself runs as a background task (`_spawn_helper`'s pattern), because `turn_finished` is called from inside the runtime's own reader and the hand-off closes that runtime's session.

The hand-off task:
1. `close_session(run.id)`.
2. Read the diff in a thread: `checkpoint.capture_diff(repo, worktree, None)`, as `_manual_checkpoint_text` does. If Core cannot read it, the text says "could not read" and Core records `run.checkpoint_unread`. That never stops the hand-off.
3. In one transaction, check that the run is not done or stopped, has no live or opening session and is not moving. Then:
   - set `session_id = NULL` and record `run.session_cleared` with `reason: "context_handoff"`;
   - record the run event `run.context_handoff` with `{generation, session_id, note_chars}`;
   - record the task event `context.handoff` on the agent's child task. This is the item's "a hand-off is a task event";
   - write a Core notebook line on the parent: `Agent <id> handed off to a fresh session at <p>% context`.
4. `_resume(run, text)`. Because `session_id` is NULL, `_deliver` restates the agent's own prompt (`compose.agents.prompt_for`: role, rules, brief and notes) before the text, then opens a new session. The new session has the same run, account, worktree, persona snapshot and ceiling.

The run's caps carry over (same run row and task). The heartbeat carries over too: the same run, and `_resume` sets `running`.

If any step fails, the run fails through `_deliver`'s existing path (a failure question, routed to the orchestrator for composed agents). It never fails silently.

### 5.3 A turn that ends without a note

If a turn ends after the ask but without a `RESUME NOTE` line, Core takes the normal idle path. This happens when the builder finished its work before it read the ask, or ignored the ask.
- Claude may still hold the queued ask and run it as the next turn. If that turn ends with a note, the hand-off happens then.
- Codex always queues the ask as the next turn (`CodexRuntime.send` queues while a turn is active), so on Codex the hand-off happens one turn later.

Either way, there is at most one ask per generation.

## 6. Texts (Core's own)

### 6.1 The ask

> Switchboard: this session has used {p}% of its context window. Before it fills up, stop starting new work. Commit what you have now in this worktree (git add, git commit; never push). Then end your turn with a final message whose first line is exactly `RESUME NOTE`, followed by: what is done, what is unfinished, and the exact command or next step that resumes it. Switchboard then continues in a fresh session of you, with your task, this note and the diff.

### 6.2 The fresh session (after the restated prompt)

The text has these parts:
- Core's account: the previous session handed off before its context filled, its conversation does not carry over, and the worktree is as that session left it (`SAME_WORKTREE`).
- The plan line:
  - if the task's recorded `plan_ref` names this agent, "The plan the operator approved is `<path>` in this worktree: follow it";
  - otherwise, "If you wrote a plan, it is committed in this worktree; the note names what is left".
- The diff sentence (`DiffFacts.sentence()`).
- The data rule.
- The fences: the diff data, then `resume_note_untrusted`.
- A closing instruction: check the worktree against the note, continue from where it stopped, and do not redo committed work.

The text lives in `workflow/checkpoint.py` as `handoff_checkpoint(...)`, beside `manual_checkpoint`.

## 7. Setting

```yaml
compose:
  context_handoff_percent: 60   # 0 turns the hand-off off; at most 95
```

The setting is under `compose:` because composed build agents are the only build runs now (§2). The operator asked for "delivery/compose config"; `compose:` is the one that governs these runs. A per-persona override can come later as a field that wins over this one.

## 8. Testing

- **Unit, `claude_signals`:** an `AssistantMessage` with usage gives a `ContextUse`; a sub-agent's message gives nothing; the window comes from the result's `contextWindow`, then from the fallback; zero usage gives nothing.
- **Unit, `codex_signals`:** with `modelContextWindow`, a report goes out; with `null`, none does.
- **Unit, `checkpoint.handoff_checkpoint`:** the note is fenced and capped, the plan line has both variants, and the data rule is present.
- **Unit, the note parse:** the marker line is found, is case-sensitive and must be on its own line.
- **E2E, `tests/e2e/test_compose_handoff.py`** (the item's "done"): a composed build agent on the fake Claude runtime reports context use at 30, 50, 61, 70 and 85%.
  - Exactly one hand-off message is sent (`fake.sent`).
  - The turn ends with a note.
  - The session closes, a fresh session opens with no session id, and its prompt holds the agent's brief, the note fenced as `resume_note_untrusted` and the diff.
  - Exactly one `context.handoff` task event is recorded.
  - The run stays `running` with no idle wake.
  - Rising use in the new generation asks once more, and five hand-offs stop the asking.
  - Other cases: a turn ending without a note goes idle normally; a read agent never gets asked; `0` turns the feature off.

## 9. Live items (operator)

- **L1-030:** on a real Claude build, a mid-turn `client.query()` (the queued ask) reaches the model before the turn ends. If it waits until the turn's end, the hand-off still works, one turn later.
- **L2-030:** a real Codex `thread/tokenUsage/updated` carries `modelContextWindow`, and `last.totalTokens` tracks the window's fill.
- **L3-030:** a real long build (Phase 0 style) finishes without an auto-compact. Check for `context.handoff` on its task and no compaction in its transcript.

## 10. Decisions made by the agent (operator may override)

1. **Claude first; Codex only when it reports its window** (`modelContextWindow`), with no estimate from the model name. This follows the operator's default.
2. **One setting, `compose.context_handoff_percent: 60`**, rather than `delivery:`, because only composed build agents build now. A per-persona override is left for later.
3. **Only composed build agents hand off.** Read, review and research agents do not.
4. **Context use is measured per model call, not per turn.** It comes from `AssistantMessage.usage` (Claude) and `tokenUsage.last` (Codex), so a single long turn is caught.
5. **The Claude window comes from the result's `contextWindow`, then `get_context_usage()`, then a name fallback** (200k, or 1M for `[1m]`). The fallback errs early, never late.
6. **The resume note is the hand-off turn's final message**, marked by a line `RESUME NOTE`. It is not a file, so it stays out of the published diff.
7. **The same run continues in a fresh session.** No new run row is made, so caps, the heartbeat, the account and the worktree carry over by construction.
8. **One ask per generation, at most 5 hand-offs per run.** After that the session is left to compact, which avoids a hand-off loop on a task that cannot fit.
9. **A turn without the marker after an ask goes idle normally.** The hand-off is never forced on a session that did not write a note.
10. **No migration.** All state is in events (`run.context_handoff_asked`, `run.context_handoff`, `context.handoff`).
11. **The ask is a plain queued message, not an interrupt.** An interrupt could kill a running test or install halfway.
