# The composite Stop callback: `stop-callback` and `hooks-verify`

INFRA-291 slice A. A managed Run (`CMUX_CLAUDE_HOOKS_DISABLED=1`) gets no
Stop hooks from `cmux-claude-wrapper` at all -- the wrapper injects nothing
when that variable is set. `stop-callback` is the one Stop hook a managed
profile registers instead: it reproduces, in isolation, the three hooks
`cmux-claude-wrapper` would otherwise have injected, then always runs the
same intake-poll decision last.

Reviewer correction (packet 2), "managed scoping": the SAME settings.json
now serves an unmanaged launch of the identical profile too. `stop-callback`
self-gates on `CMUX_CLAUDE_HOOKS_DISABLED` in its OWN process environment --
steps 1-3 below run only when it reads `"1"` there (a managed launch); an
unmanaged launch runs ONLY step 4, because cmux's own wrapper already
injected the real stop/feed/auto-name hooks directly for it, and duplicating
them would reproduce the very multi-Stop-hook defect this callback exists to
prevent.

## What it runs, in order

Only when `CMUX_CLAUDE_HOOKS_DISABLED=1` is set in this process's own
environment (a managed launch) -- otherwise steps 1-3 do not run at all,
not even as recorded-but-skipped sub-actions:

1. **`<cmux-bin> hooks claude stop`** -- SYNC, 10s timeout. Visible
   stopped/status. Only run when a cmux binary is resolved.
2. **`<cmux-bin> hooks feed --source claude`** -- DETACHED, never waited on.
   Feed telemetry.
3. **`<cmux-bin> hooks claude auto-name`** -- DETACHED, never waited on.
   Only run with `--auto-name`; opt-in AI naming.

Then, always:

4. **The intake-poll decision** -- ALWAYS last, unconditionally. This is
   the exact same decision logic `intake-poll` itself uses
   (`_intake_poll_decision` in `cli.py`), called exactly once.

Step 4's decision is the **sole** determinant of the callback's outcome.
No failure, timeout, exception, or missing cmux binary from steps 1-3 ever
suppresses, delays, reorders, or alters it -- each is isolated and
recorded independently (`stop_callback.SubActionResult`). An exception
from the intake decision itself is not caught; it propagates exactly as it
always has from `intake-poll`.

### Bounded, non-blocking detached hand-off (reviewer correction, packet 3)

Steps 2 and 3 hand their payload to the detached child through an
already-open stdin FILE descriptor, never a pipe this process writes into:
the payload is written to a private (mode 0600) temporary file under the
state dir's own `tmp/`, the child is spawned with that file opened as its
stdin, and the path is unlinked immediately after (POSIX keeps the open
descriptor valid for the child regardless). A real child that never reads
its stdin at all -- a hung or misbehaving `feed`/`auto-name` sub-action --
can therefore never block this callback, even with a payload far larger
than any OS pipe buffer; step 4 still completes within its own bound.

## `cmux-hook`: the self-gating non-Stop adapter (reviewer correction, packet 2)

```
hermes-orchestrator cmux-hook [--cmux-bin PATH] <event-args...>
```

`hooks-install` writes every cmux-equivalent non-Stop lifecycle binding
(`SessionStart`, `SubagentStop`, `SessionEnd`, `Notification`,
`UserPromptSubmit`, the `PreToolUse`/`PostToolUse`/`PermissionRequest`
bindings) as an invocation of this adapter instead of shelling out to cmux
directly. Exactly like `stop-callback`, it runs the real
`cmux hooks <event-args...>` -- forwarding the same stdin, inheriting this
process's stdout/stderr -- ONLY when `CMUX_CLAUDE_HOOKS_DISABLED=1` is set
in its own environment; otherwise it is a silent no-op, exit 0, without
ever touching cmux (an unmanaged launch's wrapper already injected the real
hook for that exact event).

## CLI usage

```
hermes-orchestrator stop-callback [--cmux-bin PATH] [--auto-name] [--json]
```

Reads the Stop hook's JSON payload from stdin. `--cmux-bin` resolves in
this order: the flag, then `$CMUX_CLAUDE_HOOK_CMUX_BIN`, then
`$CMUX_BUNDLED_CLI_PATH`, then `cmux` from `PATH`. A missing binary is
recorded as a sub-action failure; the intake decision still runs.

**Stdout carries a block decision and nothing else** (reviewer correction,
INFRA-291 live-acceptance continuation): a `{"decision": "block", "reason":
...}` object is printed to stdout, exactly one JSON object and no other
bytes. Every allow/no-offer outcome -- no work, `channel_in_flight`,
`channel_not_registered`, or any other `IntakeNoOffer` -- is a **silent
no-op on stdout**: nothing is printed there at all. A bare
`{"decision": "allow", ...}` with the no-offer diagnostics inlined used to
be printed here on an ordinary natural Stop with no work, and failed
Claude Code's own Stop hook JSON validation; it no longer reaches stdout in
any form. `intake-poll` follows the identical contract when it is bound
directly as the Stop hook.

The no-offer diagnostics (reason, pending count, recover argv) move to
stderr instead, and only when there is something to say: the same JSON
form (`{"decision": "allow", "no_offer": ..., "close_reason": ...,
"pending": ..., "recover": [...]}`) under `--json`, else the single
plain-text line `no_offer=... close_reason=... pending=... recover=...`
by default. Sub-action outcomes still never reach stdout either; they stay
diagnostic-only, printed to stderr as their own JSON line
(`{"sub_actions": [...]}`) when `--json` is given, or automatically
whenever at least one sub-action failed -- unrelated to, and printed
independently of, the intake diagnostics above. Exit code is always `0` --
exactly like `intake-poll`, a Stop hook is a no-op on anything short of an
unhandled exception.

## `hooks-verify`

```
hermes-orchestrator hooks-verify (--profile ALIAS | --settings PATH) [--json]
```

Read-only diagnostic: reports the effective Stop callback registration for
one profile's `settings.json`, via
`hook_install.effective_hook_registration`. `--profile` resolves an alias
through `config/profiles.yaml` to that profile's `settings.json`;
`--settings` names a `settings.json` path directly.

Exit code is `0` only when **exactly one** Stop callback is registered;
`1` otherwise (zero -- nothing will ever run this decision logic; or two
or more -- a second, uncoordinated Stop hook would run outside this
callback's isolation). `--json` prints `{"settings", "stop_callback_count",
"stop_callbacks", "managed_diagnostics", "clearing_command"}`; the plain
form prints the same fields one per line.

`managed_diagnostics` is `hook_install.verify_managed_registration`'s
output for the same file (a missing Ponytail review gate included), and
`clearing_command` is `hooks-install` whenever that list is non-empty.
Both are display only and never change the exit code, so a classic
(unmanaged) profile -- which reports every managed binding missing --
exits exactly as before.

## Why isolation matters here

Every sub-action shares one process and one payload, but none of them may
block or corrupt what another sees:

- the SYNC `stop` call is bounded to 10s and its own failure never
  prevents the intake decision from running;
- `feed` and `auto-name` are spawned detached (`start_new_session=True`,
  stdout/stderr discarded) and never awaited -- a hung or slow cmux
  binary on either of those paths cannot delay the Stop hook's own
  return, which is what Claude Code is waiting on;
- every sub-action receives its own copy of the payload bytes, so none of
  them can mutate what the next one (or the intake decision) reads.

See `src/hermes_orchestrator/stop_callback.py` for the exact contract
(`run_stop_callback`, `SubActionResult`, `StopCallbackOutcome`) and
`tests/test_stop_callback.py` for the isolation tests (each sub-action
failure exercised independently, decision precedence, and call ordering).

## What makes a Run "managed", and what it installs (INFRA-291 slice B)

`cmux_surfaces._activate_lead_seat` -- the only launch boundary that ever
creates a lead's cmux workspace -- unconditionally sets
`CMUX_CLAUDE_HOOKS_DISABLED=1` in the launch env. That is what makes the
Run managed: with it set, `cmux-claude-wrapper` injects nothing at all (no
hooks, no `preferredNotifChannel`), so `hook_install.HookInstaller(...,
managed=True)` must write every one of those bindings into the profile's
`settings.json` itself -- both the composite Stop callback above and
every non-Stop hook the wrapper would otherwise have injected
(`hook_install.CMUX_EQUIVALENT_HOOKS`: `SessionStart`, `SessionEnd`,
`Notification`, `UserPromptSubmit`, the `PreToolUse` `CronCreate` guard
and catch-all, `PostToolUse`'s push-notification guard, `PermissionRequest`,
and cmux's own `SubagentStop` feed entry alongside Harness's `child-stop`),
plus `preferredNotifChannel: "notifications_disabled"` at the top level.
A managed install is idempotent and self-healing: re-running it repairs a
stale binding (wrong timeout/async, wrong matcher) and retires both the
legacy direct `intake-poll` Stop command and any cmux-equivalent hook no
longer in the current table, without ever touching a hook Harness did not
write. `hook_install.verify_managed_registration(settings_path)` is the
read-only diagnostic for this whole shape (empty tuple means clean); it
checks strictly more than `hooks-verify`'s Stop-callback-count exit code,
and `hooks-verify` prints its diagnostics.

Every cmux-equivalent hook still shells out to the same cmux binary the
wrapper would have used (`${CMUX_CLAUDE_HOOK_CMUX_BIN:-cmux}`), so the
managed launch env also resolves that binary itself, highest precedence
first: the seat launcher's own configured `cmux.cli[0]` (`cmux_cli`,
threaded into `_activate_lead_seat` once a caller passes it), else
`CMUX_BUNDLED_CLI_PATH` already carried by a cmux surface's own inherited
environment (verified live: the wrapper never exports
`CMUX_CLAUDE_HOOK_CMUX_BIN` itself on the disabled path, but does leave
`CMUX_BUNDLED_CLI_PATH` in place). Neither resolves: the env key is
omitted entirely and each hook command's own shell fallback resolves
`cmux` from `PATH` at hook-run time.
