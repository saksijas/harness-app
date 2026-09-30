# INFRA-477 candidate notes

The diagnosis is in `docs/infra-477-diagnosis.md`. This file covers
what changed, what a person sees, and the trade-offs left for a
decision.

## What changed

| Where | Change |
|---|---|
| `resources.py` | Adds `read_os_memory_pressure()`, one `sysctl -n kern.memorystatus_vm_pressure_level` call mapping 1/2/4 to normal/warn/critical and returning `None` otherwise. Adds `read_host_pressure()` / `host_pressure_hold()`, the one predicate. A fresh daemon sample reading yellow or red holds, unless its only causes are the free-disk floor (or a configured load ratio) with available memory above its yellow floor and the kernel not at warn/critical. With no fresh sample, the kernel level is read live: warn/critical hold. When that read also fails, nothing holds. |
| `runtime.py` | The daemon sampler now gets the OS reader, and the daemon's `LeadTerminalWakes` gets the configured policy. The existing classifier turns warn into yellow and critical into red above the GiB floors, and applies its existing hysteresis. |
| `cli.py` `subagent-gate` | Every `Agent` launch, marked or not, asks the predicate after the freeze check. A reason → exit 2 with the hold message. Any failure in the check → allow. The gate and `host-pressure` share one read (`_read_host_pressure_for`), which uses a `mode=ro` connection of its own, so an unmarked launch never creates, migrates or write-locks the state database. With no loadable config, both skip the sample and use the live kernel level alone. |
| `lead_children.py` | Under a hold (judged by the configured freshness via `host_policy`), `children.refill` still reports the completion, carries `hold` and never a `selected`. |
| `channel_hub.py` | The refill summary appends `; hold new children: host memory pressure <level>`. |
| `lead_wakes.py` | `commit_slot_refill` commits nothing under a hold. The hold is checked after the stale slot-refill supersede, so a stale wake is still retired during a hold. The configured freshness comes from `host_policy`. The next sweep after pressure clears (daemon tick, child stop or Stop hook) offers the slot as before. |
| `command_permits.py` | Adds `<class>.waiting/<pid>-<permit>` markers while `acquire` blocks, and `CommandPermits.waiting(class)`, which counts live waiters and prunes dead markers. Acquisition behaviour is unchanged. |
| `cli.py` `host-pressure` | New command. Prints `host: pressure=... os=... new_children=open|held (...) [disk=low (...; not held: holding children frees no disk)] heavy: typecheck=R running/Q queued` (or `--json`). `--wait` blocks until new children may launch: exit 0, or exit 3 at `--timeout` (default 30 min). |
| `cli.py` `roles status` | Prints the same `host:` line, and `--json` carries `host`. |

No migration, no table, no daemon, and no process is ever signalled.

## What happens at yellow (or red)

- **A new child launch** is held. Claude Code shows the lead:
  `subagent gate: new child held: host memory pressure yellow. Running
  children are untouched. Run `hermes-orchestrator host-pressure --wait`
  in the background and retry this launch when it exits (it exits once
  pressure is green).`
- **Children already running** are not touched.
- **The refill** a completing child produces still wakes the waiting
  lead with the fact, but asks for nothing:
  `children.refill: 1 complete, 1 outstanding; hold new children: host
  memory pressure yellow`.
- **Graph-selected slot offers** (`commit_slot_refill`) stop.
- **Low disk alone does not hold.** Holding children frees no disk, so
  a yellow or red caused only by the free-disk floor leaves launches
  open. The `host:` line says so:
  `disk=low (free disk 11.0 GiB at or below the 12 GiB floor; not held:
  holding children frees no disk)`.

## Clearing story

- A person sees the hold in the lead's tool result, in `roles status`
  (`new_children=held (host memory pressure yellow)`) and in
  `hermes-orchestrator host-pressure`.
- They run nothing. The hold is not a stored state. It is the newest
  fresh sample's reading, so it clears when the daemon samples green
  (after `hysteresis_samples`, default 2, calmer samples). After that:
  the lead's background `host-pressure --wait` exits 0 and the lead
  retries; the next slot-refill sweep offers any graph-selected slot;
  the next refill carries its selection again.
- With a missing, stale (older than `resource_sample_freshness_minutes`)
  or unreadable sample, the hold reads the kernel level live. Warn or
  critical holds, and the hold clears as soon as the kernel reads normal
  again. If that read also fails, nothing holds. With the daemon down,
  nothing can hold forever, and a stalled daemon no longer releases
  every hold at once.
- **No override.** There is nothing stuck to override: stale evidence
  already fails open, and overriding a real kernel warning is how the
  2026-09-22 crash happened. If the operator wants one, the smallest
  version is a `host-pressure --release-for <minutes>` marker that the
  one predicate reads. That is one command and needs no table.

## Decisions for the operator (each with a recommendation)

1. **Stale or missing sample: read the kernel live (decided after
   critique 06795cef).** A launch is never held on evidence older than
   the freshness bound. Instead, the gate reads `sysctl` itself (0.00 s,
   and it cannot stick because it is live). Fail-open remains only when
   that read also fails.
2. **The gate reads the daemon sample first, and `sysctl` only when no sample is fresh.** It keeps
   one classification (the GiB floors, the OS level and hysteresis) and
   avoids flapping. The cost is up to one daemon tick of lag.
   *Recommendation: keep it.*
3. **Swap-growth bound stays unset.**
   `yellow_swap_growth_gib_per_hour` already exists and works. The
   kernel level already accounts for compressor and swap pressure, and
   a per-tick swap delta is noisy. Setting it also changes the policy
   hash that role packages bind. *Recommendation: leave it unset, and
   revisit if a yellow is ever missed while swap climbs.*
4. **Heavy-command limit stays N=1 per class, not the ticket's N=2.**
   `command-permit run` already queues host-wide, and it is in use (313
   acquisitions today; the longest wait was about 41 min). Raising N to
   2 would loosen today's serialization. *Recommendation: keep N=1. If
   throughput matters more than headroom, add a count per class as its
   own change.*
5. **Resumes are not held.** A `SendMessage` resume of an existing child is
   not held. It continues work already counted in the ledger.
   *Recommendation: keep it that way.*
6. **Yellow is common today.** The last 24 h of live samples were 149
   yellow, 13 red and 1401 green, and adding the kernel level can only
   add yellows. So new children will be held roughly 10% of the time or
   more. *Recommendation: accept this. It is the memory lever the
   ticket asks for.* If it proves too tight, raise the GiB floors in
   `policies.yaml` instead of weakening the gate.

## Critique (06795cef) disposition

| Finding | Disposition |
|---|---|
| Blocker | None found. The hold still cannot outlive its evidence, including the new live-kernel fallback, because that read is live. |
| Important 1: a disk-only yellow holds every child and is reported as memory pressure | **Fixed.** The hold considers memory only. A band whose only causes are the disk floor (or a configured load ratio), with memory above its yellow floor and the kernel not at warn/critical, does not hold. The `host:` line names `disk=low (...)`. No migration: the row's `available_memory_bytes` and `disk_json` decide. Trade: if memory is recovering inside the hysteresis window while disk is also low, the hold releases one or two samples early. Tests: `test_a_disk_only_band_never_holds_but_memory_still_does`, `test_the_host_line_names_a_disk_low_band_and_the_gate_lets_children_through`. |
| Important 2 (decision): a daemon stall opens every hold at once | **Decided and fixed: read the kernel live.** With no fresh sample, `sysctl kern.memorystatus_vm_pressure_level` is read in the gate, the refill and the slot sweep. Warn/critical hold. A failed read still never holds. Tests: `test_a_stale_sample_falls_back_to_the_live_kernel_level`, `test_a_stale_sample_and_a_live_warn_hold_the_gate_and_the_wait`. |
| Decision: the kernel signal lags | **Recorded** in diagnosis section 1. The memory floor, not the kernel level, would have held launches about 6 minutes before the crash. |
| Decision: "held" is a refused tool call, and the queue lives in the lead's context | **Accepted** as recommended. |
| Decision: the untagged gate reaches every Agent call on every hooked profile; no override | **Accepted, and no override is added.** Important 1 removes the one sustained non-memory cause (disk). The `--release-for` command stays documented above in case a sustained non-harness memory yellow is ever seen. |
| Decision: flapping (13% held, median 152 s) | **Accepted.** Hysteresis stays at 2 samples. |
| Minor 1: the slot-refill hold runs before the stale-wake supersede | **Fixed.** The hold is checked after `_supersede_stale_slot_refills`. Test: `test_a_held_slot_refill_still_supersedes_a_stale_directive`. |
| Minor 2: the gate and the status disagree when the config fails to load | **Fixed.** Both use one read. With no loadable config, neither reads the daemon sample, because there is no configured state dir, freshness or floors to judge it by. Both use the live kernel level alone, the same rule as a stale sample. So both say open unless the kernel warns, and then both say held. Test: `test_gate_and_status_agree_when_the_config_does_not_load`. |
| Minor 3: refill and slot-refill use the 5-minute default | **Fixed.** `LeadChildTracker` and `LeadTerminalWakes` take `host_policy`. The child-stop hook, the Stop-boundary sweep and the daemon runtime pass the configured policy. Tests: `test_the_refill_judges_the_sample_by_the_configured_freshness`, `test_the_slot_refill_judges_the_sample_by_the_configured_freshness`. |
| Minor 4: acceptance 1 is proven only by a source-text grep | **Fixed.** `test_runtime_sampler_classifies_kernel_level_2_yellow_and_4_red` builds the daemon through `open_runtime`, fakes only the `sysctl` output (1/2/4), and asserts green/yellow/red from the real tick. |
| Too defensive | None. |
| Q6: 167 failures in the related modules on head and parent (test_channel_hub and test_hook_install ordering pollution) | **Not chased.** They are pre-existing, and both files pass alone. See the report for this run's counts. |

## Tests

`tests/test_host_pressure.py` injects the reading at the OS reader, the
one boundary production reads, and drives the real classifier, the real
`OrchestratorService.tick` persistence, the real `subagent-gate` CLI
entry, the real `child_completed` refill and the real
`commit_slot_refill` through normal → yellow → normal. It asserts the
launch is held and then released, the refill carries the hold, the
slot offer stops and then resumes, the running child stays `started`,
a disk-only band never holds, a stale sample falls back to the live
kernel level, the gate and the status agree without a config, the
configured freshness is used, a held sweep still supersedes a stale
wake, and `open_runtime`'s sampler classifies kernel levels 2 and 4.
The live kernel read is replaced suite-wide by an autouse seam in
`tests/conftest.py`, so no test depends on the host's pressure. It also covers the reader mapping, the
waiter count, and dead-marker pruning.
