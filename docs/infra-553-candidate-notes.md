# INFRA-553 candidate notes — Token S1 (Coordinator context ceiling)

Parent: INFRA-552. Title: "Token S1: handoff log + clean restart at
boundaries instead of mid-task auto-compact (cap stays as safety net)."
This candidate ships the "cap stays as safety net" half only, extended to
the one managed seat INFRA-436 explicitly left uncovered. The "handoff log
+ clean restart" half is deferred — see "What is not in this candidate"
below.

## What already existed (INFRA-436)

`PolicyConfig.lead_context_ceiling_tokens` (default `200_000`, bounded to
`0` or `100,000`–`1,000,000`) already reaches every
`CmuxLeadSeater`/`CmuxSurfaceReconciler`-managed seat **unconditionally** —
the Builder/implementer lead and the harness lead, plus, because the
ceiling rides the process-wide `CLAUDE_CODE_AUTO_COMPACT_WINDOW`
environment variable, their in-process Agent-tool children too. That
mechanism is untouched by this candidate: nothing in
`src/hermes_orchestrator/cmux.py` or `src/hermes_orchestrator/cmux_surfaces.py`
changed.

`docs/infra-436-candidate-notes.md`'s own deduction 1 names the gap this
candidate closes:

> The Coordinator is not covered. Its binding is `role='orchestrator'`
> with `session_id='harness-architecture-coordinator'`, its session id is
> not a UUID, and it has zero `managed_launches` rows — it never passes
> through `CmuxLeadSeater` / `_activate_lead_seat` ... Covering the
> Coordinator is a different boundary and a different slice.

A claude-code-runtime Coordinator launches through a wholly separate
composer, `orchestrator_workspace.claude_coordinator_pane_command`, which
until this candidate composed only `CLAUDE_CONFIG_DIR` and no ceiling at
all — so a Coordinator (and, process-wide, its own children) ran under a
model's native ~1M context window and compacted only near it, instead of
at the ~200k ceiling the Builder lead already gets.

## What this candidate does

One opt-in, default-off `PolicyConfig` field,
`coordinator_context_ceiling: bool = False`, mirroring INFRA-562's
`worker_strict_mcp_config: bool = False` in shape (a bare bool, no new
numeric field, default off, no committed config yaml sets it).

When `true`, the Coordinator's pane command composes the **same**
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` token, at the **same**
`lead_context_ceiling_tokens` value, through the **same** grammar
(`cmux.auto_compact_window_token`) INFRA-436 already shipped and tested
for the Builder — reusing the mechanism rather than inventing a second
one. There is no separate "coordinator ceiling tokens" field; toggling
the new flag never changes the ceiling *value*, only whether the
Coordinator's boundary applies it at all
(`test_coordinator_context_ceiling_is_independent_of_lead_ceiling`,
`tests/test_config.py`).

### The mechanism, precisely

`ComposedPaneCommand` already carries a small `env: Mapping[str, str]`
layered onto the command text (used for `CLAUDE_CONFIG_DIR`). This
candidate extends that same layering:

* `claude_coordinator_pane_command(..., auto_compact_window: int | None =
  None)` — when `auto_compact_window_token(auto_compact_window)` validates
  (a bare 1–7 digit positive decimal; `None`/`0`/out-of-grammar all answer
  `None`, the existing "off" spelling from `cmux.py`), the resulting
  `CLAUDE_CODE_AUTO_COMPACT_WINDOW=<n>` value is added to `env`. The
  command text itself never changes — the ceiling is never in argv, so it
  is not subject to the pane's own shell quoting.
* `compose_pane_command(...)` — the per-runtime dispatcher — gained the
  same optional parameter and threads it into the claude-code branch only;
  the hermes branch ignores it, since an ordinary hermes pane has no such
  ceiling to carry.
* `OrchestratorWorkspaceLifecycle.__init__` — gained the same optional
  `auto_compact_window` parameter, stored and forwarded at `_compose`, the
  sole chokepoint all three of its call sites (construction and both
  rebuild paths) share.
* `runtime.py` (`open_runtime`) and `cli.py` (the `orchestrator-workspace`
  CLI command) — the only two production construction sites for
  `OrchestratorWorkspaceLifecycle` — both pass
  `settings.policy.lead_context_ceiling_tokens if
  settings.policy.coordinator_context_ceiling else None`, so the daemon
  and the manual CLI boundary always resolve the identical ceiling for the
  identical binding.

Every parameter above defaults to `None`/absent, so every call site that
predates this candidate — and every deployment that has not opted in —
composes byte-identical output, asserted by
`test_claude_coordinator_pane_command_with_no_ceiling_is_byte_identical`
and the pre-existing `test_claude_coordinator_pane_command_exact_composition`
(unchanged, still passing).

### Why the model-alias lever is not available

The ticket also names a "capped model alias" (`opus[1m]` in the ticket's
own words). That is not reachable through this harness's launch grammar.
Every `--model` value this harness ever composes — Builder and Coordinator
alike — passes through a bounded bare-token regex:
`launch_packages.MODEL_PATTERN`, `cmux_surfaces._MODEL_VALUE_PATTERN`, and
`orchestrator_workspace._MODEL_OR_PROVIDER_TOKEN` are all
`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, which forbids `[` and `]` outright.
The configured model tier is already the bare `"opus"` alias
(`config/model-tiers.yaml`, `config/roles.yaml`); there is no
`"opus[1m]"` literal anywhere in this repo's config. `claude --help` was
checked locally and confirms the auto-compact lever instead:
`--autocompact <auto|tokens>`, documented range "100k–1M tokens" — this is
the same lever `CLAUDE_CODE_AUTO_COMPACT_WINDOW`/
`lead_context_ceiling_tokens` already implements and tests, so it is the
one this candidate reuses rather than adding a second, less precise one
(`CLAUDE_CODE_DISABLE_1M_CONTEXT`, also mentioned in Claude Code's
changelog, was considered and rejected for the same reason: it is a
coarser on/off switch where the existing numeric ceiling is already
tunable). The ticket's own framing accepts either lever; this candidate
uses the one this harness's launch grammar can actually carry.

### Children (Agent sub-agent) coverage

`CLAUDE_CODE_AUTO_COMPACT_WINDOW` is read once at Claude Code process
start and is process-wide — this is the same fact INFRA-436 already
established for the Builder lead (see the "Why 200,000 and not 160,000"
section of `docs/infra-436-candidate-notes.md`): a Claude Code Agent-tool
subagent runs inside its parent's own process, so a lead's ceiling is
already its children's ceiling. That is unconditional and untouched by
this candidate. Turning `coordinator_context_ceiling` on extends the same
fact to the Coordinator: its own Agent-tool children (Builder/Coordinator
subagent seats spawned in-process, as opposed to `CmuxLeadSeater`-managed
seats, which are separately-launched processes already covered
unconditionally) inherit the Coordinator's process environment and are
capped the same way. There is no separate child-launch composer in this
codebase to thread a flag through — coverage is a structural consequence
of the env var being process-wide, not a new code path.

### Reviewers are unchanged

Reviewer (merger) seats are seated through `CmuxLeadSeater`, the same
boundary as the Builder — governed unconditionally by
`lead_context_ceiling_tokens`, exactly as before INFRA-553. This
candidate touches zero lines in `cmux.py` or `cmux_surfaces.py`, so a
Reviewer's launch command and ceiling are provably unaffected by the new
flag; the new flag is threaded only into
`orchestrator_workspace.py`/`runtime.py`/`cli.py`'s Coordinator-specific
call sites, which a Reviewer seat never passes through.

## How to enable

```yaml
# config/policies.yaml
coordinator_context_ceiling: true
```

Requires `lead_context_ceiling_tokens` (already `200_000` by default) to
stay non-zero — a `0` ceiling composes no key at all regardless of this
flag, the same "off" spelling `auto_compact_window_token` already defines
for the Builder path. No config yaml in this repo sets the new flag; it
must be set by an operator, and only after the binary running it is one
that already understands the key (the active runtime refuses unknown
config keys).

## Rollback

Set `coordinator_context_ceiling` back to `false` (or omit it — the
default), or set `lead_context_ceiling_tokens: 0` (clears the ceiling for
every seat this policy reaches, Coordinator included). The ceiling is
read once at process start, so a change here never touches an
already-running Coordinator until its next launch — exactly the semantics
INFRA-436 already established for the Builder lead.

## What is not in this candidate: "handoff log + clean restart"

The other half of the ticket's title — replacing mid-task auto-compact
with a clean restart at a boundary, carrying a handoff log forward — is
not implemented here. It does not fit "a small existing hook"; it is
INFRA-436's own deferred **Slice 3**:

> Slice 3 — give the existing engine its signal. `context.py`'s complete
> `healthy → prepare → rotation_pending → rotate_now` engine has never run
> in production (`context_evidence`: 0 rows) because `cells.py:2646`
> returns for classic seats before the only loop that feeds it. Wiring it
> is what turns a ceiling into a managed rotation with a handoff — and it
> is the slice that can change what a running lead sees, so it needs its
> own gate and its own clearing command.

That engine (`context.py`'s state machine) and its feed
(`context_evidence`, gated behind `cells.py`'s early return for classic
seats) are a materially larger, cross-cutting change than this ticket's
scope: they touch a live control loop that can alter a *running* seat's
behavior mid-session (unlike the launch-time-only ceiling this candidate
extends), need their own rollout gate, and were explicitly deferred by
the slice that introduced the ceiling this candidate builds on. Filing it
as a follow-up under INFRA-552 (parent) rather than folding it into this
Token S1 slice keeps the two changes — a launch-time cap extension with
zero behavior change to a running seat, versus a new mid-session control
loop — independently reviewable and independently rollback-able.

## A/B procedure

Not run here (this candidate is a launch-time flag, not a measurement).
Point the same before/after methodology INFRA-436 used — replaying real
per-call growth steps against the measured post-compaction floor — or
INFRA-555's `operator-tools/token-census.py` (see
`docs/infra-555-candidate-notes.md`) at the `lead/coordinator` bucket
specifically: INFRA-436's own measurement already isolated the
Coordinator at ~1.58B of the 11.28B/day `lead/coordinator` total (~14%),
so the expected effect of turning this flag on is that slice of the bill
moving toward the same ~3.7x reduction the Builder lead already sees at
the default 200,000 ceiling. Run `token-census.py --days N` before
enabling `coordinator_context_ceiling`, again after a full day of
Coordinator relaunches under it (the ceiling only reaches a seat at its
*next* launch, same as the Builder), and diff the `lead/coordinator`
bucket between the two reports.

## Tests

* `tests/test_config.py` — `coordinator_context_ceiling` defaults `false`;
  is configurable through `config/policies.yaml`; rejects non-bool values;
  is independent of `lead_context_ceiling_tokens`.
* `tests/test_orchestrator_workspace.py` — flag-off byte-identical
  composition; flag-on carries the exact env key at the exact value;
  `auto_compact_window=0` composes nothing; `compose_pane_command` threads
  it for `claude-code` and ignores it for `hermes`; an end-to-end
  `OrchestratorWorkspaceLifecycle` test
  (`test_coordinator_ceiling_flag_on_carries_the_env_end_to_end`) drives
  the real port and asserts the launched pane's recorded `env` carries
  `CLAUDE_CODE_AUTO_COMPACT_WINDOW` alongside the pre-existing seat env
  names, mirroring the flag-off assertion in the pre-existing
  `test_claude_coordinator_is_proven_and_never_respawned_across_ticks`.
