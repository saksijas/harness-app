"""057: every wake-cost switch off (spec 2026-11-04-057), for the worlds
built before it: they test the wake paths as built. The 057 worlds
(tests/e2e/wakecost_harness.py) run the defaults."""

LEGACY_WAKES = {
    "wake_coalesce_s": 0, "wake_skip_routine": False, "limit_quiet": False,
    "wake_rewake_s": 0, "max_wakes_per_hour": 0, "wake_slim": False,
}  # fmt: skip
