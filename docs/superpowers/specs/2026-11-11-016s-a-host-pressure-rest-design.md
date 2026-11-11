# 016s-a: the rest of host-pressure admission

**Date:** 2026-11-11. **Builds on:** #217 ([016 salvage](2026-11-11-016-salvage-reviews-builders-design.md), D3). Operator-approved brief; no approval round.

## What

1. **Disk floor.** `host_pressure.read_free_disk(*paths)` takes the lowest `shutil.disk_usage` free bytes across the state dir and the worktrees root. Settings `yellow_free_disk_gib`, `red_free_disk_gib`.
2. **Load ratio.** `read_load_ratio()` is `os.getloadavg()[0] / os.cpu_count()`. Settings `yellow_load_ratio`, `red_load_ratio` (a ceiling, so red must not be below yellow).
3. **Worst wins.** `assess` takes the worst level across memory, disk and load and names the cause; `observe` keeps the one hysteresis (`calm_samples`) over that combined level. The hold message and the `host.pressure` event carry the cause. A signal whose settings are unset is not read and does not count.
4. **Checkpoint on red.** `observe` marks a checkpoint due only on the transition into red; `request_checkpoints` (called from the daemon tick) sends each running `build` run one message through `RunManager.send(..., "queue", source="core")` and clears the mark. Once per red entry, never on later samples; never an interrupt or a stop. Setting `checkpoint_on_red`, default false.
5. **Typecheck permit.** `testsel.full_permit(root, cls)` gains a class; `typecheck` uses `sb-test/typecheck.lock`, so one `tsc --noEmit` per repository at a time, independent of the full-suite permit.

## Decisions

- Default off: all new settings are None/false. The typecheck permit has no settings file (devtools), so it is enabled by `SB_TEST_TYPECHECK_PERMIT=1`.
- "Running builder" is a run with status `running` and role `build`.
- Checkpoint delivery goes through `manager.send` with `source="core"`; a send that fails (run closed meanwhile, stop-all on) is skipped, the rest still get it.
- `classify(settings, free)` stays, memory only, for existing callers.

## Tests

`tests/test_016s_a_pressure.py`: disk alone and load alone each drive yellow and red with hysteresis; worst level wins and names the cause; unset signals are off; the checkpoint message is sent once per red entry (and not to plan or idle runs); the typecheck permit serializes two holders and is independent of the full permit. The existing 016 e2e keeps passing.
