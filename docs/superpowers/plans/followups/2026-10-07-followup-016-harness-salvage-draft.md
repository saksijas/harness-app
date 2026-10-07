<!-- Recovered draft. A Switchboard plan-mode run wrote this to its worktree's .switchboard/plan.md; the worktree was removed, and the text was recovered from the run's final message. Not reviewed. -->

# Brainstorm + plan followup 016: Harness salvage

Task t_b03799526a05 · done

I wrote the design and the plan to `.switchboard/`. No product source was changed and nothing was committed.

**How I read 016:** it's a map, not a feature. Its own "done" is that you pick items and each one becomes a follow-up. So the plan has two parts:

- **Part A (docs only):** every Top-10 item gets a home. Existing follow-ups (001, 002, 003, 004, 007, 008, 013) get a "From 016" section linking the restored doc and the rules to keep. New follow-ups: 017 (dead-man's switch), 018 (drain and reboot recovery) and 019 (`explain` and `stuck`). 016 moves to `planned`.
- **Part B, first build slice ("M6a, jobs and alerts", about 7 tasks in 4 waves):**
  1. A job table owned by the daemon, in `switchboard.yaml` only. Each job runs in its own process group with a timeout and a clean environment, and a daemon restart never runs a slot twice. Job commands get the same checks as M4R event hooks.
  2. `switchboard db check` as the first job.
  3. `switchboard watchdog`, run by a systemd timer. It reads a file the daemon rewrites every tick and messages Telegram when the daemon stops ticking.
  4. A minimum gap between repeat notices of the same kind (account and job notices only; questions and "PR opened" are never held back).
  5. A new `spend` limit type for monthly spend caps.

**A real bug, and the reason item 5 is in the first slice:** the monthly-spend message the Harness quotes also contains "session limit resets 12:20am". Switchboard's classifier (`core/cooldowns.py`) reads that as a **session** limit and cools the account for at most 5 hours. Only you can clear a spend cap, so the account gets picked again and fails over and over. The fix makes it an 8-day cooldown that ends only with `account enable --clear-cooldown`, because a healthy probe never shortens a cooldown.

**Assumptions:**
- The job table comes first, before 004 and the usage census.
- Usage census (item 1) and setup tokens (item 5) wait in 007. Both reverse the rule in `cooldowns.py` that Switchboard never reads an account's token.
- Host pressure and test selection go to 013.
- Model-specific weekly caps go to 007, because account selection doesn't know about models yet.

**Open questions (the design lists them all):**
1. May the daemon read Claude tokens or hand workers a long-lived token? This blocks items 1 and 5.
2. Is "M6a" the right name, and do you want the job table before 004?
3. Is a "not working" message after a deliberate `systemctl stop` acceptable until drain mode exists?
4. Should M6a include a daily backup job with pruning? Today `backup` never prunes, so I left it out.
5. Are the defaults right: 30 minutes between account notices, 60 between job notices, watchdog repeat every 120 minutes, daemon counted as down after 5 minutes?
6. Is deferring model-specific caps to 007 fine?

A few spots in the plan need the implementer to read the code first: how the M4 capacity tests inject a rate limit, whether `procprobe` exposes a process start time, and whether `TelegramApi` accepts a transport. Repeated permission prompts cut some of my reading short, so these weren't confirmed. None of them changes the design. For running the plan, I recommend one fresh agent per task with a review after each, in the 4 waves, because tasks 3–6 all edit the daemon's tick loop.

Files are in `.switchboard/`:
- 016-design.md
- 016-plan.md
