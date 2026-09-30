# INFRA-436 candidate notes — slice 1 only

The measurement, the premise verdict and the full slice list are in
`docs/infra-436-diagnosis.md`. This file records what this candidate changes and
what it deliberately does not.

## What slice 1 does

Every managed lead seat now launches under a context ceiling. The ceiling reaches
the process as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, which Claude Code 2.1.280 reads
at process start and which makes it auto-summarize at that size instead of at the
top of its 1M window.

Measured effect, from replaying the real per-call growth steps of six live lead
sessions (9,702 growth steps, 9,936 API calls) against the measured
post-compaction floor of 55,000 tokens:

| | mean context per message | vs today |
| --- | --- | --- |
| today (ceiling ≈966k) | 486,466 | — |
| default ceiling 200,000 | 129,848 | **3.7x less** |

Applied to the measured 11.28B cache-read tokens/day, the gross figure at
200,000 is about 8.2B tokens/day (11.28B x (1 - 1/3.72)); the 8.7B quoted in the
diagnosis was for the 160,000 first proposed. Three deductions the first draft of these notes did not make
(critique 54b1b7f1, question 6):

1. **The Coordinator is not covered.** Its binding is `role='orchestrator'` with
   `session_id='harness-architecture-coordinator'`, its session id is not a
   UUID, and it has **zero** `managed_launches` rows — it never passes through
   `CmuxLeadSeater` / `_activate_lead_seat`, which is the only boundary this
   slice touches. The 11.28B/day is the `lead/coordinator` bucket and the
   Coordinator is ~1.58B (~14%) of it, so the honest steady-state figure is
   **about 7.1B/day** at the shipped 200,000 ((11.28B - 1.58B) x (1 - 1/3.72));
   the critique's ~7.5B is the same deduction at 160,000. Covering the Coordinator is a different
   boundary and a different slice.
2. **Nothing takes effect until a seat relaunches** — deliberate (see "Why the
   launch environment"), but it means the effect arrives over roughly a day: the
   live rate is 6 managed launches across 4 distinct sessions in the last 24h
   against 2 active lead seats.
3. **Thrashing is the fail mode, and it is not far off.** With a ~55k floor a
   200k window leaves ~145k of working room. Against the measured rate of one
   compaction per ~596 API calls, a 200k ceiling is one per 67 — roughly **9x
   more compaction than today** (150,000 would be ~13x). Claude Code carries two
   circuit breakers for this, both in the installed 2.1.280 binary: the thrash
   detector ("the context refilled to the limit within 3 turns of the previous
   compact, 3 times in a row") and `compact_auto_prefix_overflow` ("fixed prefix
   ~N > threshold M — compaction cannot help"). **This slice ships with no way
   to observe either the benefit or that failure from inside the harness** —
   slice 2 is what would, and it is deferred. Until it lands the only view is
   `operator-tools/token-cost.py` from outside.

### Why 200,000 and not 160,000

The ceiling reaches the process as `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, and Claude
Code reads it from `process.env`. That is **process-wide**: a subagent runs in
the lead's own process, so the lead's ceiling is its children's ceiling too.
The measured subagent mean is 170,107 tokens per message (7.34B cache_read over
43,157 messages) — *above* the 160,000 this candidate first proposed. 200,000
sits above that mean, so a child is not forced to compact mid-task, and a
compacted child has no handoff and no re-brief the way a lead does. The cost of
the higher ceiling is small: the replay still gives 129,848 tokens per message,
a 3.72x improvement, against 103,845 at 150,000.

Stated plainly, because it is a constraint on the slice rather than a defect in
it: **if subagents must be excluded, no process-level mechanism can do it.**
Both `process.env` and Claude Code's own `autoCompactWindow` are process-wide,
so excluding children would need a different approach entirely — a per-child
mechanism this slice does not have and cannot grow.

The value stays derived and configurable rather than a magic literal: it is
`PolicyConfig.context_window_tokens`, the context window this policy already
declares for a bound model, asserted by
`test_the_policy_ceiling_is_the_one_the_policy_already_implied`, and the
subagent bound is asserted by
`test_the_default_ceiling_does_not_force_a_subagent_to_compact`.

### The diff

* `src/hermes_orchestrator/cmux.py` — the ceiling token joins the managed env
  prefix grammar, mirroring INFRA-398's lane-role token exactly: one composer
  (`managed_resume_env_prefix`), one stripper
  (`resume_command_after_managed_env_prefix`), one shared value grammar
  (`auto_compact_window_token`), and the derived command bound
  (`managed_resume_command_max_length`) grows by the token's maximum width.
  `DEFAULT_LEAD_CONTEXT_CEILING_TOKENS = 200_000` lives here, beside the grammar,
  so the launch default and the policy default cannot drift.
* `src/hermes_orchestrator/config.py` — `PolicyConfig.lead_context_ceiling_tokens`,
  defaulting to that constant, and **bounded to the range Claude Code actually
  honours**: `0` (disabled) or 100,000–1,000,000. The bound is not defensive
  padding, it is the only way a configuration can mean what it says. Outside
  that range the binary does not refuse, it silently means something else —
  `claude --help` documents `--autocompact <auto|tokens>` as "100k–1M tokens",
  the env resolver clamps up with `Math.max(min, effective)` so a configured
  50,000 is a 100,000 cap, and a value past the 7-digit token grammar composes
  no key at all, so the seat launches with **no ceiling**. An out-of-range value
  now fails the settings load with a message naming the range.
* `src/hermes_orchestrator/lead_restart.py`, `src/hermes_orchestrator/cli.py` —
  `production_managed_launch_evidence` takes and forwards the ceiling, and the
  three sites that configure it (`adopt-hooks`, `restore-channel`,
  `restart-stalled-lead`) pass `settings.policy.lead_context_ceiling_tokens`.
  This is the fix for the critique's blocker: a respawn does not resend the
  stored command, it **replaces** the stored command's managed env prefix with
  one this builder rebuilds, so a ceiling that is not rebuilt here is stripped
  off the seat by its own restart — on the one path a context-heavy lead
  actually takes. Threaded exactly as INFRA-398 threaded `lane_role`, and for
  exactly the same reason.
* `src/hermes_orchestrator/cmux_surfaces.py` — `_managed_launch_env` (the one
  managed launch boundary) carries the key when the caller names a ceiling;
  `_activate_lead_seat`, `CmuxLeadSeater` and `CmuxSurfaceReconciler` thread it.
* `src/hermes_orchestrator/runtime.py`, `src/hermes_orchestrator/cli.py` — the two
  production construction sites pass `settings.policy.lead_context_ceiling_tokens`.
* `tests/test_lead_context_ceiling.py` — new, including
  `test_the_stored_resume_command_carries_the_ceiling_across_a_respawn`, which drives
  a real `RestartStalledLead` (not the composer) and fails without the kwarg
  above.
* `tests/test_channel_restore.py` — `test_the_context_ceiling_tracks_the_policy_across_a_restore`,
  the same property through a full `restore-channel` run wired with the
  production evidence builder; `verified_run` now
  forwards extra `RestoreChannel` options.
* `tests/test_cmux_surfaces.py` — the shared `seater()` helper grows the same
  optional argument (absent by default, so every existing test composes the exact
  environment it always did).
* `tests/test_cmux.py` — the derived-bound test recomputes
  `RESPAWN_COMMAND_MAX_LENGTH` from its components, so it gains the ceiling
  token at its widest admissible value (3,423 → 3,463 characters). That test
  failing was the intended signal that the command bound moved.

### Why the launch environment and not `settings.json`

Claude Code also accepts the ceiling as an `autoCompactWindow` *setting*, and the
harness already writes managed settings (`hook_install.py`). That route was
rejected: Claude Code re-resolves the setting at each turn start, so writing it
would change a **live** lead's behaviour mid-session. The launch environment is
read once at process start, so **this candidate cannot affect any running seat**
— every lead keeps its current behaviour until its next launch.

### No new mechanism

No migration, no table, no CLI surface, no delivery. In particular the issue's
stated dependency on INFRA-421's `lead-instruct` inbox is not needed: nothing is
delivered to the lead at all.

### Clearing command

Set `policy.lead_context_ceiling_tokens: 0` and relaunch the seat. The launch then
carries no ceiling key, and the composed and stored command is byte-identical to
what it was before this slice — asserted by
`test_a_launch_with_no_ceiling_stores_the_command_it_always_did` and
`test_a_seat_created_without_a_ceiling_is_unchanged`. This is why the ceiling is a
policy field rather than a constant: the environment variable takes precedence
over the in-pane `/autocompact`, so an operator inside the pane cannot raise it
back without a relaunch, and there has to be a supported way out.

"Relaunch" means any of the four boundaries, not only a new session. The ceiling
is composed at one place (`_managed_launch_env`) and **re-derived from the
current policy** at the one place that rebuilds a managed env prefix
(`production_managed_launch_evidence`), which `adopt-hooks`,
`restart-stalled-lead` and `restore-channel` all respawn through. So policy `0`
clears a ceiling, and a raised policy reaches a seat, on every one of them —
each case asserted, restart and restore.

The one thing policy `0` cannot do is change a **running** process: the
environment is read at exec, by design (see above), so a seat keeps whatever
ceiling it was launched with until its next launch.

A sub-100,000 value is not a way to clear it and is refused rather than
accepted: Claude Code would raise it to 100,000, so a settings file saying
`50000` would not be a 50k cap.

### Compatibility with the running fleet

Both directions are tested:

* a stored command written **before** this slice (no ceiling token) still parses
  to exactly the same `claude ...` argv, so `seat_workspaces`'s anchor match and
  every respawn path keep proving seat identity
  (`test_a_stored_command_without_a_ceiling_still_parses`);
* a stored command written **after** it still validates, still fits the shared
  command bound, and still strips back to the same argv
  (`test_the_stored_resume_command_carries_the_ceiling_and_still_parses`) —
  and the argv a respawn proves seat identity from is unchanged whether the
  prefix gains, keeps, changes or loses the ceiling token (asserted in both the
  restart and the restore tests).

The seat-**adoption** path records no ceiling, and does so by saying nothing
rather than by guarding: the env it builds reaches only `record_managed_launch`,
which reads exactly two keys (`CMUX_CLAUDE_HOOKS_DISABLED` and
`CMUX_CLAUDE_HOOK_CMUX_BIN`) and has no ceiling column, so an explicit
`auto_compact_window=0` there could not change a byte of any row. The first
candidate passed it with eight lines of comment; the critique showed it guarded
nothing and it is deleted. The substantive fact stands on its own: an adopted
process read its own environment at its own launch and nothing durable says what
that was, and the next real launch of that seat carries the current ceiling.

## Critique (54b1b7f1) disposition

| # | Finding | Disposition |
| --- | --- | --- |
| **B1** (blocker) | `production_managed_launch_evidence` rebuilt the managed env without the ceiling, and `RestartStalledLead` replaces the stored command's prefix with it — so a restart stripped the cap off exactly the stalled, context-heavy lead it exists for. The test named for the property never built a `RestartStalledLead`. | **Fixed.** `auto_compact_window` threaded through the builder and passed at all three `cli.py` sites, mirroring INFRA-398's `lane_role`. The composer-only assertions move to `test_the_stored_resume_command_carries_the_ceiling_and_still_parses`, and the name `test_the_stored_resume_command_carries_the_ceiling_across_a_respawn` now belongs to a test that drives the real `RestartStalledLead` path — it fails without the kwarg. |
| **I1** (important) | `Field(ge=0)` with no upper bound against a 7-digit grammar: `10000000` validated and launched with **no** ceiling; a sub-100k value is silently raised by the binary. | **Fixed on the existing field.** Bounded to `0` or 100,000–1,000,000 — Claude Code's own range — with the sub-minimum half as a `PolicyConfig` validator, because a disjoint domain cannot be one `Field` constraint. No new check at the launch boundary; the refusal branch in `managed_resume_env_prefix` is unchanged. |
| **I2** (important) | The ceiling is process-wide and very likely caps subagents, whose measured mean (170,107) is above the proposed 160,000 default. The critique could not settle it from this machine — 0 sidechain records of any kind, so absent rather than negative evidence. | **Operator decision: default is 200,000.** It sits above the measured subagent mean, so a child is not forced to compact mid-task, and the replay still gives 129,848 per message (3.72x) against 103,845 at 150,000. The value stays derived (`context_window_tokens`) and configurable. Recorded plainly above: if subagents must be excluded, no process-level mechanism can do it. |
| **I3** (important) | Policy `0` did not clear a ceiling through `channel_restore`, which recomposes with `env={}` and keeps the stored prefix verbatim — so a restored seat kept whatever ceiling it was born with. | **Fixed by B1, with evidence and a test, and no change to `channel_restore.py`.** The command that recomposition produces is intermediate: `RestoreChannel` respawns through its own `RestartStalledLead`, which replaces that prefix with the evidence builder's. `test_the_context_ceiling_tracks_the_policy_across_a_restore` proves it end to end through a full restore wired with the production `production_managed_launch_evidence` over a real profile registry, and its non-zero cases fail when the builder stops forwarding the kwarg (checked by mutation; the policy-`0` case passes under that mutation by construction, since dropping the kwarg also composes no ceiling — what it proves is that a stored ceiling does not survive the restore). The critique's probe measured the composer, not the command that is sent. |
| **M1** (minor) | "~24 compactions in `dd1dd2b4` alone" is 6; 15 across the five sessions. | **Corrected** in the diagnosis, with the per-session counts, and reframed: the measured rate is one compaction per ~596 API calls, so the shipped 200,000 ceiling is roughly **9x more compaction than today** (150,000 would be ~13x). That is a large increase, not a marginal one, and thrashing is the fail mode. |
| **D1** (too defensive) | `auto_compact_window=0` plus eight lines of comment on the adoption path guards nothing — that env reaches only `record_managed_launch`, which reads two keys and has no ceiling column. | **Deleted**, argument and comment. The reasoning survives as one sentence of prose above. |

## What is deferred

* **Slice 2 — a zero-token context meter.** Read the seat's own transcript
  `jsonl` (the read `child_evidence.py` already performs), derive occupancy with
  the existing `context.derive_context_occupancy`, record `context_evidence`.
  Without it the acceptance of this issue can only be checked from outside, with
  `operator-tools/token-cost.py`.
* **Slice 3 — give the existing engine its signal.** `context.py`'s complete
  `healthy → prepare → rotation_pending → rotate_now` engine has never run in
  production (`context_evidence`: 0 rows) because `cells.py:2646` returns for
  classic seats before the only loop that feeds it. Wiring it is what turns a
  ceiling into a managed rotation with a handoff — and it is the slice that can
  change what a running lead sees, so it needs its own gate and its own clearing
  command.
* **Slice 4 — cut the growth rate.** 14.42% of the lead bill is the harness's own
  read surfaces, 7.24% of it leads hand-writing SQL against `state.db`.

## Open decision for the operator

How low the ceiling goes is an inherent trade, not a defect, and section 5 of the
diagnosis lays out the measured options: 150,000 (4.6x, a compaction every ~44
API calls, meets the issue's stated 150k), 200,000 (3.7x, every ~67), 250,000
(3.2x, every ~91), 300,000 (2.7x, every ~116, closest to one compaction per
candidate). This candidate ships **200,000** — settled above, and one line to
change. Note that it does *not* meet the issue's literal "sustained under 150k"
acceptance on the ctx/msg reading; it meets the bound this slice's tests assert
(a predicted mean of 127,500 against the measured floor) and it keeps the
process-wide ceiling above the measured subagent mean, which 150k does not.

The related correction the diagnosis raises — that the issue's "never
mid-candidate" boundary and its "sustained under 150k" acceptance cannot both
hold — is a decision for you, not something this candidate settles.
