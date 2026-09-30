# INFRA-476 candidate notes

Builder leads launch on Opus: an `opus` model tier, and the implementer
templates set to it. Fable stays on the merger/reviewer templates.

## The mismatch this fixes

The issue reported that `role_topology` validates a template's
`model_tier` against the runtime's `config/model-tiers.yaml`, which
defined only haiku/sonnet/fable, while `claude.py._MODEL_TIERS` already
included `opus`. That is correct, and there was a second, harder side to
it the brief did not mention: `model_tiers.load_model_tiers` required the
tier set to be **exactly** `{haiku, sonnet, fable}`, so simply adding an
`opus:` block to the config would have made the whole file refuse to
load (`ValueError`), which in turn makes `config._topology_known_tiers`
fall back to its own hard-coded list and `claude.configured_model_tiers`
return `{}`. Three hand-maintained lists of tier names had to agree, and
one of them could not even be extended.

They are now one list.

## What changed

**`config/model-tiers.yaml`** — new `opus` tier: `model: "opus"`,
`default_effort: "medium"`, `policy: "the Builder lead and the rest of
implementation"`.

**`src/hermes_orchestrator/model_tiers.py`**

- `_REQUIRED_TIERS` is now a **minimum**, not an exact set: a config must
  still define haiku/sonnet/fable (packets and templates name them
  directly), but a tier beyond those three is loaded and validated like
  any other instead of refusing the file. This is what keeps a config
  root whose `model-tiers.yaml` predates a newly declared tier working:
  it loads, and only the template naming the undefined tier is
  diagnosed, by name, rather than every tier's configured effort
  silently reverting to the unconfigured default.
- New `KNOWN_TIER_NAMES = ("fable", "haiku", "opus", "sonnet")`: the tier
  names the runtime itself recognizes, independent of any config file.

**`src/hermes_orchestrator/claude.py`** — `_MODEL_TIERS` is now
`frozenset(KNOWN_TIER_NAMES)` instead of its own literal.

**`src/hermes_orchestrator/config.py`** — `_DEFAULT_TOPOLOGY_TIER_NAMES`
(the known-tier fallback used when a config root has no readable
`model-tiers.yaml`) is now `KNOWN_TIER_NAMES` instead of a second
hand-maintained literal. Without this, every test that copies the
committed `config/roles.yaml` into a tmp config root with no tier file
would diagnose `unknown model tier 'opus'` — and so would a real config
root that never shipped the tier file.

**`config/roles.yaml`** — `implementer`, `pr2-reboot-implementer` and
`harness-lead` each move from `model: fable` / `model_tier: fable` to
`model: opus` / `model_tier: opus`. `merger` (`gpt-5.6-sol`) and
`claude-merger` (`claude-fable-5-1`) are untouched.

**`src/hermes_orchestrator/subagent_packets.py`** — see below.

## `PACKET_MODEL_TIERS`: yes, packets validate against it

`SubagentPackets.plan` checks `if model_tier not in PACKET_MODEL_TIERS:
raise PacketRefused(f"unknown model tier {model_tier!r}")`
(`subagent_packets.py`, in the `planned` insert path), so a tier absent
from that tuple cannot be launched as a child at all. `opus` is
therefore added: `("haiku", "sonnet", "opus", "fable")`. Nothing else
about what children do changed.

## Live config: what the operator must paste

The runtime reads its configuration from the repo_path checkout
`/Users/josystem/hermes-orchestrator`, whose `config/roles.yaml` is
**locally modified** (it is a hand-managed variant: two implementer-kind
templates, no `pr2-reboot-implementer`, project `pr2` rather than
`pr2-reboot`), so merging this branch will NOT update it. Its
`config/model-tiers.yaml` is unmodified and one commit behind, so a pull
there would pick the new tier up on its own — but pasting is what makes
the order safe.

**Paste the tier first, then the templates.** A `roles.yaml` naming a
tier the tier file does not define is not fatal (`load_settings` records
`topology_error` and falls back to the legacy role bindings, and `roles
status` prints `topology invalid (legacy defaults in effect)`), but the
Builders would keep launching on the legacy `fable` default until it is
fixed.

### 1. `/Users/josystem/hermes-orchestrator/config/model-tiers.yaml`

Insert this block immediately **before** the existing `  fable:` line:

```yaml
  opus:
    model: "opus"
    default_effort: "medium"
    policy: "the Builder lead and the rest of implementation"
```

### 2. `/Users/josystem/hermes-orchestrator/config/roles.yaml`

Under `templates:`, in **both** the `implementer:` and `harness-lead:`
blocks, replace

```yaml
    model: fable
    model_tier: fable
```

with

```yaml
    model: opus
    model_tier: opus
```

Leave `merger:` (`model: gpt-5.6-sol`) exactly as it is. That live file
has no `pr2-reboot-implementer` template; the committed one in this
branch does, and it is set to opus there.

### 3. Verify

```
hermes roles validate
hermes roles status
```

`roles validate` must exit 0. `roles status` will report
`model: desired opus observed fable` **drift** for every Builder seat
that is already bound to a fable package — see below.

## Expected drift on already-bound seats

`role_reconcile` compares a bound seat generation's frozen package
against the desired template (`if template.model != model: "model:
desired ... observed ..."`). Every currently running Builder seat is
bound to a `fable` package, so after this lands `roles status` reports
drift for it until the seat is rotated or relaunched, at which point
`bind_seat` binds an opus package. That is the intended signal, not a
fault: a bound generation deliberately keeps its own frozen package
until the next ordinary replacement.

## Checked and clear

- **Capacity accounting is not keyed by the launch model.** Every caller
  of `cells.record_provider_limit_observation[_in]` (the watchdog, the
  `provider-probe` CLI) relies on its `model: str = "fable"` default; no
  caller passes a seat's argv model, so `(profile_alias, model)` capacity
  rows and `account_switch`'s `evidence.latest(alias, "fable")` lookups
  are unaffected by Builders launching as `--model opus`.
  `seat_capacity.SeatAuthority.model` does read `--model` out of the argv,
  but only to cross-check it against the seat's own stored launch command
  (both sides come from the same composition).
- **The command grammar accepts it.** `opus` matches
  `cmux_surfaces._MODEL_VALUE_PATTERN` and `launch_packages.MODEL_PATTERN`.
- **The legacy facade is untouched.** `role_bindings._LEGACY_DEFAULTS`
  still resolves `implementer` to `fable`; only the topology moves. An
  unconfigured deployment, and the INFRA-254 fallback a broken topology
  falls back to, resolve exactly what they did before. Changing that
  default was out of scope; it is worth a separate decision if the
  operator wants the fallback on Opus too.

## Acceptance

- `tests/test_role_topology.py::test_committed_topology_puts_every_implementer_template_on_opus`
  — the committed topology loads with all three implementer templates on
  `opus`, every implementing-kind template is covered, and both merger
  templates are asserted unchanged.
- `tests/test_role_topology.py::test_a_template_on_a_tier_the_config_does_not_define_is_diagnosed`
  — the original failure mode still diagnoses by name.
- `tests/test_cli.py::test_a_relaunched_builder_lead_starts_on_opus` —
  the acceptance test: a config root carrying the committed
  `config/roles.yaml` → `roles status --json` with `topology_error: null`
  and `drift: 0` → the resolved implementer binding → the snapshot
  `SeatPackageBinder.preview_snapshot` resolves for the next generation →
  `LaunchPackageMaterializer.preview` (the two calls
  `runtime._preview_replacement_package` makes for a rotation) → the
  composed classic command carries `--model opus` and matches the
  classic-seat grammar.
- `tests/test_model_tiers.py::test_the_committed_tiers_are_exactly_the_runtime_known_tier_names`
  — the three lists can never drift apart again.
- `tests/test_subagent_packets.py::test_create_accepts_every_configured_tier`
  — every known tier plans as a packet.

## Deferred

- Nothing about what Fable children do, and nothing in the lead prompt
  (both out of scope per the issue).
- Whether `role_bindings._LEGACY_DEFAULTS["implementer"]` should follow
  the templates to Opus — an operator decision, not a bug.
