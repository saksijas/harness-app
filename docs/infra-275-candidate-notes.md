# INFRA-275: bound ClaudeCodeLocal context input for an explicit Run

## Entry point

`work-context --session <id>` and `orientation --session <id>` both resolve
their caller identity through one shared helper,
`_hook_session_and_cwd(args, command=...)` in `src/hermes_orchestrator/cli.py`.
Both commands then hand the resolved `(session, cwd)` to
`_resolve_authenticated_seat`, which is unchanged by this fix.

## The defect

Before this change, `_hook_session_and_cwd` only skipped stdin when
`args.session` was set AND stdin was a tty. A non-tty `--session` invocation
(the normal case: hooks and wrapper scripts never attach a tty) still fell
through to a blocking `sys.stdin.read()` looking for a hook JSON payload. A
caller that held its stdin pipe open — as happened for 5+ minutes during the
INFRA-262 correction handling incident — hung `work-context` forever, even
though `--session` had already named the exact session to resolve and stdin
was never going to be consulted.

## The fix

- Explicit `--session` now returns `(str(session), None)` immediately, before
  stdin is touched at all. The `cwd` component is `None`, so
  `_resolve_authenticated_seat`'s existing `cwd or os.getcwd()` fallback
  applies — the same fallback the pre-existing interactive/tty `--session`
  path already relied on. No new identity-inference behavior was added.
- Without `--session`, hook-style stdin parsing is preserved but now goes
  through `_read_bounded_stdin`: a bounded total wait (`select.select` on the
  real fd, 2.0s deadline) and a bounded size cap (64KB). A stream with no
  real fd (e.g. an in-memory test double) falls back to a direct bounded
  `.read()`, since there is nothing to block on.
- Exceeding the wait or the size cap, or decoding invalid UTF-8, raises a
  typed `_HookPayloadRefused` with a one-line message identifying which
  bound was hit (`"... exceeded the bounded wait (2.0s)"` /
  `"... exceeded the bounded size (65536 bytes)"`). Syntactically invalid
  JSON after a successful bounded read is refused separately as
  `"<command>: malformed hook payload on stdin: <error>"`. Both refusals
  exit 1 with no stdout.
- No fallback identity inference was added anywhere in this path. Foreign-
  session refusal (a `--session` naming a different, independently live seat)
  is unchanged: it is still enforced entirely inside
  `_resolve_authenticated_seat`/`bound_seat_at_explained`, which this change
  does not touch.

## State change

None. `_hook_session_and_cwd` and `_read_bounded_stdin` are both read-only:
no new table, column, or write path. The fix is confined to how the CLI
parses its own input before handing a `(session, cwd)` pair to the existing,
unchanged authentication boundary.

## Tests

`tests/test_cli.py` adds five subprocess-based tests that spawn the real
`hermes_orchestrator.cli.main` entry point as a genuine OS process (matching
the existing `test_command_permit_run_sigint_reaps_wrapped_child_before_
permit_frees` pattern), using real seeded fixtures from
`tests.test_lead_children` (`seed_active_cell`, `seed_live_channel`,
`seed_live_anchor`) and `tests.test_cli._seed_second_seat`:

- `test_work_context_session_bypasses_a_held_open_stdin_pipe` — direct
  reproduction of the incident: stdin held open, never written, never
  closed while the process runs; explicit `--session` still returns
  correct context well inside a bounded `proc.wait(timeout=10)`.
- `test_work_context_session_refuses_a_foreign_session_despite_a_held_open_pipe`
  — the bypass does not weaken authentication: a `--session` naming a
  second, independently live seat is still refused, from the same
  held-open pipe.
- `test_work_context_hook_stdin_bounded_wait_refuses_a_partial_payload` —
  no `--session`; a syntactically incomplete payload on a pipe that is
  never closed can only return via the bounded-wait deadline firing
  (`"bounded wait"` in stderr), not EOF.
- `test_work_context_hook_stdin_refuses_a_malformed_payload` — no
  `--session`; invalid JSON on a promptly-closed pipe refuses with the
  typed `"malformed hook payload"` message.
- `test_work_context_hook_stdin_bounded_valid_payload_still_resolves` — no
  `--session`; an ordinary valid, promptly-closed hook payload still
  resolves correctly under the new bounded reader.

Every new test uses exactly one blocking wait
(`proc.wait(timeout=...)`/`communicate(timeout=...)`) as its oracle — no
sleep loops.

Seven pre-existing tests in `tests/test_cli.py` combined an explicit
`--session` with a hook-style JSON payload's `cwd` field purely to satisfy
`_resolve_authenticated_seat`'s `cwd`-fallback authentication path. Since
`--session` now bypasses stdin entirely, those tests were updated to set the
intended cwd with `monkeypatch.chdir(...)` before the (now stdin-bypassing)
call, instead of via the payload. No behavioral assertion in any of them
changed.

## Cases skipped and why

`outcome-consume` has its own, separate inline stdin-reading block in
`src/hermes_orchestrator/cli.py` that duplicates the same blocking-read
shape this issue reports, but it does not call `_hook_session_and_cwd` and
`outcome-consume` never takes an explicit `--session` (it is a pure hook
command). It is out of scope for this change: the issue is specifically
about bounding `ClaudeCodeLocal` context input for an explicit `--session`
Run, and fixing `outcome-consume`'s own duplicate would be a second,
independent change against a command with different semantics. Left
untouched, filed as a candidate follow-up rather than folded in here, to
keep this diff small.
