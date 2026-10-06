# INFRA-477 diagnosis: host memory pressure and child spawns

Written before any production change. Evidence is from origin/main at
af33c7f1 and read-only queries of the live state directory on
2026-09-22.

## 1. The OS signal: which one, and what it costs

- `sysctl -n kern.memorystatus_vm_pressure_level` prints `1` on this
  host right now. `/usr/bin/time -p` puts it at `real 0.00`. It is one
  syscall with no parsing, and the kernel's own jetsam and "Memory
  Pressure" graph use this value: 1 normal, 2 warn, 4 critical.
- `memory_pressure` (the CLI) prints a free-percentage report and takes
  noticeably longer. The lead's hand-written `heavy` wrapper uses its
  "free percentage" line, which is not the kernel's level. The sysctl is
  the cheap, reliable reading.
- **The kernel level lags; the memory floor led** (critique 06795cef).
  The unified log (dasd "Memory Pressure Policy", last 24 h) shows
  level 4 (critical) only at 14:54-14:56Z, with the crash at 14:56Z,
  plus 05:03Z and 05:55Z. Level 2 (warn) was never logged all day. The
  daemon samples at 14:53:09Z and 14:57:39Z bracket that critical
  window, so the kernel level would not have been sampled at all. The
  existing available-memory floor already read yellow from 14:49:55Z.
  So the memory-floor signal, not the kernel level, is what would have
  held launches about 6 minutes before the crash. The kernel read is
  still worth having (it is cheap, and it is the only reading when the
  daemon sample is stale), but it is not the signal that would have
  prevented 2026-09-22.

## 2. What already exists (the ticket is partly delivered)

### 2a. Classification already understands the OS level, but nothing feeds it

- `admission.PressureClassifier.classify` (INFRA-168) already turns
  `snapshot.memory_pressure == "warn"` into yellow ("macOS memory
  pressure is warning") and `"critical"` into red, regardless of the
  GiB floors. The GiB floors stay a floor.
- `ResourceSampler` already has a `memory_pressure` reader parameter and
  stores its value on the snapshot.
- **The gap:** `runtime.py` builds `ResourceSampler(...)` with no
  `memory_pressure` reader, and no production reader exists anywhere
  (`grep memorystatus src` finds nothing). So the OS-level branch is
  dead in production, and that matches the ticket's crash timeline
  (green while the compressor and swap were already busy).
- Swap growth also already exists:
  `resource_thresholds.yellow_swap_growth_gib_per_hour` becomes yellow
  when set. It is unset in `config/policies.yaml` (default `None`).

### 2b. Spawn gating exists only for packet-marked launches, and only at red

- `subagent-gate` (the PreToolUse hook on `Agent`) returns straight
  away for any launch without a `packet:<hex>` marker. It never opens
  the state database for those launches.
- For marked launches, `PacketAdmission` gets a `_headroom` check
  (INFRA-253) that refuses on a **fresh red** sample only. A missing or
  stale sample fails open.
- **Production shape (live db, read-only):** in the last 7 days
  `lead_children` recorded **1843** child executions. **None** of them
  carries a `tool_use_id` that matches any `subagent_packets` row. All
  time, only 61 packets exist, 56 of them rejected. In practice, every
  child is spawned **unmarked**. So a pressure gate placed only on the
  packet path, including the existing red headroom, holds nothing in
  production. The gate has to apply to unmarked launches too.

### 2c. The refill signal

- `LeadChildTracker.child_completed` queues `children.refill` for each
  intermediate completion while the lead is waiting. The receipt
  carries `slot_refill_selection`'s graph selection when there is one.
  `channel_hub._control_packet_summary` renders it as
  `children.refill: N complete, M outstanding; selected packet:...`.
- `LeadTerminalWakes.commit_slot_refill` (INFRA-313) turns the same
  selection into a `work_ready` wake for an idle seat. It runs from the
  child-stop hook, the daemon `_maintenance` tick and the Stop hook.
- Neither one reads pressure, so at yellow a lead is still told a slot
  is free and which work to fill it with.

### 2d. Heavy-command serialization is already delivered (ticket premise partly wrong)

- `command_permits.CommandPermits` / `hermes-orchestrator command-permit
  run --class typecheck -- <cmd>` is a host-wide `fcntl.flock` permit
  under `<state_dir>/permits`. It **queues**: it blocks until the permit
  is free and fails only on an explicit `--timeout`.
- It is in heavy production use. The live
  `permits/evidence.jsonl` shows about 877 `typecheck` acquisitions
  (pnpm, env/pytest, node, npm). **313 were acquired today, 136 of them
  waited more than 1 s, and the longest wait was about 41 minutes.**
- So the ticket's "no concurrency limit" is wrong for everything routed
  through the permit. The real limit is N=1 per class, which is
  stricter than the ticket's proposed default of 2.
- The only missing piece is visibility. Nothing reports how many
  commands are *waiting*: waiters write no row until they acquire.

### 2e. Status

`roles status` reports role and seat drift only. It shows no host
pressure and no permit queue. I found no separate "census" command in
`src/`.

## 3. Design (smallest thing, nothing new that can stick)

1. **Feed the OS level.** Add `resources.read_os_memory_pressure()`
   (runs `sysctl -n kern.memorystatus_vm_pressure_level`, maps
   1/2/4 to normal/warn/critical, returns `None` off macOS or on any
   error) and pass it as the sampler's `memory_pressure` reader in
   `runtime.py`. The existing classifier then gives warn → yellow and
   critical → red, with its existing hysteresis (worsen at once, relax
   after `hysteresis_samples`). Swap growth: the mechanism exists. I
   leave the bound unset, because the kernel level already accounts for
   compressor and swap pressure. Setting it is an operator decision
   (see candidate notes).
2. **One hold predicate, one source.**
   `resources.host_pressure_hold(reader, now=, max_age=)` returns a
   short reason when the newest *fresh* daemon sample reads yellow or
   red, and `None` otherwise. A missing, stale or unreadable sample
   returns `None`, the same fail-open rule INFRA-253 already uses.
   Holding on no evidence would be a fail-closed state with nothing to
   clear it.
3. **Gate every child launch on it.** `subagent-gate` calls the
   predicate for every `Agent` launch, marked or unmarked, after the
   freeze check. At yellow or red it exits 2 with an agent-readable
   hold: pressure level, "nothing running was touched", and the one
   command that waits for green. Any failure in the check allows the
   launch.
4. **Refill does not ask for more at yellow.** When the predicate holds,
   `children.refill` still reports the completion (a fact), carries
   `hold` instead of a selection, and its summary says "hold new
   children: host memory pressure <level>". `commit_slot_refill` commits
   nothing. Once pressure is green again, the next daemon-tick
   `commit_slot_refill` commits the selection as usual. That is the
   automatic resume for graph-selected work, with no operator step.
5. **Resume without an operator: `host-pressure --wait`.** The same
   predicate is a CLI command. `host-pressure` prints the current level;
   `host-pressure --wait` blocks until the predicate clears (bounded)
   and exits 0. The gate's hold message tells the lead to run it in the
   background and retry the launch when it exits. The held launch is
   the queue entry, and the lead holds it.
6. **Running children: nothing happens to them.** No code path added
   here stops, pauses or signals a process. Only new launches are held.
7. **Visibility.** `roles status` (text and `--json`) gains one `host:`
   line: pressure level, sample age, whether child launches are held,
   and, for each permit class, the running holder and the waiting count.
   Waiting count: `CommandPermits.acquire` drops a `<class>.waiting/<pid>`
   marker while it blocks and removes it on acquire, timeout or error.
   The count includes live pids only, so a killed waiter never
   inflates it.
8. **No override.** The hold clears itself when the reading clears.
   Stale or missing evidence never holds. So there is no stuck state
   that needs a command. If one is wanted later, it should be one
   command (see candidate notes).

Out of scope, as the ticket says: killing processes, non-harness apps,
per-child memory budgets, any new daemon or table.
