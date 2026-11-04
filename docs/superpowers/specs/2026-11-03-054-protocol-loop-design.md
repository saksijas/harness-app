# 054 Protocol loop: Switchboard measures, tunes and versions its own rules

**Date:** 2026-11-03. **Roadmap:** [054](../followups/README.md#054--protocol-loop-switchboard-measures-tunes-and-versions-its-own-rules). **Engine:** crew v1.1 ([saksijas/crew#6](https://github.com/saksijas/crew/pull/6), `v1.1/s1`, `crew 0.1.1`): `crew knob register|get`, `crew metric put`, the learner's 24-hour trials and its rule-proposal PRs. **Builds on:** 052's adapter (PR #167, `core/crew.py`, `core/crew_link.py`, the `crew:` block) and 034's gate (`core/gate.py`, `core/interrupts.py`). **Plan:** [054 plan](../plans/2026-11-03-054-plan.md).

This is the Switchboard side. crew decides which knob to try, keeps or reverts it, and drafts rule proposals. Switchboard measures, says what may be tuned and within which bounds, reads the values back, and judges rule proposals with 008's evals. **Everything here is off unless `crew.enabled` is on**, apart from the read-only `switchboard scorecard` command.

## What crew offers (read from `v1.1/s1`)

| Call | JSON (`--json`) |
|---|---|
| `crew knob register switchboard.<name> --value V (--min A --max B \| --choices x,y) [--signal M --threshold T --direction up\|down]` | `{ok, lines}`; refusal `bad_knob` (bad name, `min > max`, value outside bounds, signal without threshold or direction). Registering again replaces the row (`insert or replace`). |
| `crew knob get switchboard.<name>` | `{ok, name, value, min, max, choices}`: the value with `knobs.lock.yaml` applied and clamped into the bounds. Refusal `unknown_knob`. |
| `crew metric put switchboard.<name> <number> [--day YYYY-MM-DD]` | `{ok, lines}` |

The learner moves a knob only when its **signal** metric is at or over its threshold, one step (an eighth of the range, at least 1; the next or previous choice), for 24 hours, and reverts when crew's objective (gate pass rate, then tokens per merged PR, then time to merge) gets worse. A knob at its bound cannot step. Rule proposals are PRs on branch `crew/proposal-<day>-<kind>` in the pack's `learner.repo`, adding `docs/proposals/<day>-<kind>.md`. crew never merges them.

**What crew does not offer** (crew follow-ups, below): pinning a knob, the trial state of a knob in `knob get --json`, and proposals that edit the rule files themselves.

## 1. The scorecard (`core/scorecard.py`)

`compute(core, day=None)` gives one UTC day (default today) from Core's rows only. No crew call, no GitHub call.

| Row | Definition | Source |
|---|---|---|
| gate k/n | each check's newest result recorded before the end of the day; k = passes | `gate_results` (034) |
| merged | PRs whose watch saw the merge that day | `pr_watch_notices` key `merged`, `at` |
| fix rounds per delivery | for each PR merged that day, the fix-up tasks started on its watch (`pr_watch.fixup_started`), averaged; none merged: no value | `events` |
| review findings by class | stack-review findings created that day, by `kind`; PR review items that arrived that day (not baseline, not ignored), by `pr_<kind>` | `stack_findings`, `pr_watch_items` |
| restacks, conflicts | a stacked PR retargeted after the PR below merged (`compose.pr_retargeted`); a retarget that failed and needs a hand (`compose.pr_retarget_failed`) | `events` |
| stops by reason code | runs that ended that day (their latest terminal `run.status` event), coded with 052's `crew_link.reason_code` | `events` |
| interrupts | 034's count for that day (`interrupts.first_seen`) | as 034 |
| tokens per merged PR | for each PR merged that day with a task, the counted tokens (input + output + cache write, as `usage.counted_tokens`) of the task and its children, averaged | `run_usage` |
| time to merge | median minutes from the watch's creation to the merged notice | `pr_watches`, `pr_watch_notices` |

Shown on **Home** as a **Scorecard** tile next to the Gate tile (only while crew is on, so Home is unchanged otherwise), on **`switchboard scorecard [--day D] [--json]`** and on `GET /api/scorecard`.

**Metric names** for crew: `switchboard.gate_passed`, `switchboard.gate_total`, `switchboard.gate_rate` (k/n, 0 when n is 0), `switchboard.merged`, `switchboard.fix_rounds`, `switchboard.findings.<class>`, `switchboard.restacks`, `switchboard.conflicts`, `switchboard.stops.<code>`, `switchboard.interrupts`, `switchboard.tokens_per_merged_pr`, `switchboard.time_to_merge_min`. A row with no value (nothing merged) is not sent. Names are lowercased and every character crew's name pattern refuses becomes `_` (`stops.error:failed` → `stops.error_failed`, `rotate:context` → `rotate_context`).

**Reported nightly:** the job `scorecard_report` (the existing jobs runner, every 15 minutes, registered only with crew on) sends today's metrics once per UTC day from 22:30 UTC, half an hour before crew's learner runs at 23:00. kv `scorecard.reported_day` holds the last day sent. crew down: the day is not marked, so the next pass tries again. A metric crew refuses is logged and the day is still marked (a refusal does not change on a retry; E1). A day that was never sent before midnight is not sent later (crew has already learnt it).

## 2. The knob registry (`core/knobs.py`)

Each knob is a config key, crew's name `switchboard.<key>`, its bounds or choices, and optionally a signal. The defaults come from the config, not from code.

| Knob (config key) | Default | Bounds | Signal (threshold, direction) | Read where |
|---|---|---|---|---|
| `agents.ask_per_day` | 40 | 10..100 | none | `core/agent_ask.py` |
| `tasks.retry_limit` | 3 | 1..5 | `switchboard.stops.error_failed` (3, down) | `core/recovery.py` |
| `compose.context_handoff_percent` (030's hand-off) | 60 | 50..80 | `switchboard.stops.rotate_context` (3, up) | `core/runs.py` |
| `stall_minutes` | 20 | 10..40 | `switchboard.stops.stale` (3, up) | `Settings.silent_minutes()` callers in the stall checks (`core/heartbeat.py`, `core/runs.py`) |
| `max_concurrent_runs` | 2 | 1..4 | `switchboard.conflicts` (2, down) | `core/runs.py`, `core/heartbeat.py`, `compose/agents.py` |
| `pr_watch.judge_model` (the review model) | `claude-haiku-5-5` | `claude-haiku-5-5`, `claude-sonnet-5-5` | `switchboard.fix_rounds` (2, up) | `prwatch/judge.py` |
| `helpers.max_per_task` | 3 | 1..6 | none | `helpers/decide.py` |
| `helpers.max_open_per_task` | 1 | 1..3 | none | `helpers/decide.py` |

A knob without a signal is registered (crew lists it, a later signal can be added) but crew's learner never picks it. 054's roadmap text lists 030's threshold as 0.5..0.8; the config key is a percent, so the bounds are 50..80.

**Never a knob.** `knobs.DENIED` is a deny list checked whenever a knob is defined (import time for the table, and `knobs.define()` for anything added later): any key under `egress`, `sandbox`, `hooks`, `connectors`, `grants`, `permissions`, `security`, `rule_of_two`, `repo_guard`, `mcp`, `crew`, `budget`, `worker_user`, `codex_worker_user`, `tailscale_login`, `gh_config_dir`, `linear_config_dir`, and any key containing `token`, `secret`, `allow`, `deny`, `auth`, `trust`, `password` or `key`. A denied key raises `KnobDenied`; a test walks every name in the deny list.

**One read function.** `knobs.value(core, config, key)` is the only way code reads a knob's value:
1. crew off, or the key not a knob: the config value;
2. pinned: the config value;
3. the config value outside the knob's bounds: the config value (crew refuses to register it, so it is never tuned; the card says `default outside bounds`; E2);
4. otherwise the value crew last gave for it (kv `knobs.crew.<key>`, written by the sync), if it is the config value's type and inside the bounds or choices; anything else: the config value.

It is synchronous (one kv read), so the read sites do not change shape. A read site that has only `Settings` (no Core) gets a value passed in by its caller.

**The sync.** The job `knobs_sync` (every 10 minutes, crew on only) registers every knob with crew (value from the config, bounds, signal) and then reads `crew knob get` for each, writing kv `knobs.crew.<key>` (`{value, at}`). crew down: nothing is written and the last values stay (reads fail open; a value is only ever inside its bounds). Registering every pass is safe: crew replaces the row, and its lock file still overlays the value.

**Pinning (Switchboard side).** crew has no pin. A pin is kv `knobs.pinned.<key>`. A pinned knob is (a) read as its config value whatever crew says, and (b) registered with crew with **collapsed bounds** (`--min V --max V`, or `--choices V`), so crew's learner cannot step it (a knob at both bounds has no step) and crew's lock value, if any, is clamped back to V. Pinning and unpinning re-register that knob at once when crew is reachable, else at the next sync. Unpinning restores the real bounds.

**Trial state.** `crew knob get --json` does not say whether a trial is running. The Knobs card says what Switchboard can know: `pinned`, `crew off`, `not synced`, `at default` (crew's value is the config value) or `moved by crew` (a trial or a kept change), with when it was read. The real trial state is a crew follow-up.

**Settings → Advanced → Knobs** card (read-only, shown only while crew is on): one row per knob with the effective value, the config default, crew's value, the bounds, the state and a **Pin** toggle (`POST /api/knobs/{key}/pin {pinned}`). The values change only in the config file or through crew.

## 3. Versioned operating rules ("protocol N")

**The manifest** `docs/protocol/protocol.yaml` holds `version: N` and the rule files, each with its kind and the 008 eval set that judges a change to it:

| Path | Kind | Eval set |
|---|---|---|
| `switchboard/src/switchboard/personas_seed.yaml` | persona prompt seeds | `delivery` |
| `docs/review-checklist.md` | review checklist | `delivery` |
| `switchboard/config.example/switchboard.yaml` | Core defaults | `delivery` |

`core/protocol.py` loads and validates it (relative paths inside the repo, no duplicates, `version` ≥ 1, an eval set name per file) and matches a PR's changed files to rule files. A test keeps the manifest valid and every path real. A rule PR that changes a rule file also bumps `version` (the manifest says so; Switchboard does not enforce it).

**The proposal watcher** is the job `protocol_proposals` (every 30 minutes, crew on only). For each configured repo with a `github:` slug, it reads the manifest from the repo's local checkout (`<repo.path>/docs/protocol/protocol.yaml`; none: the comment says so; E3) and lists open PRs (`gh pr list --state open --json number,url,headRefName,headRefOid,files`). A PR is crew's rule proposal when its head branch starts `crew/proposal-`. For each new head of such a PR it:
1. adds the label `protocol` (creating the label once per repo with `gh label create --force`);
2. matches its changed files to the manifest;
3. no rule file changed: posts one comment "touches no protocol file, so no eval ran" (crew v1.1's proposals only add `docs/proposals/…`; see the follow-ups);
4. rule files changed: runs the eval set of each through the **eval runner** and posts one comment with the result per set (passed k/n, failed k/n, or why it is pending);
5. never merges, approves or closes. The operator merges.

State is migration **37**'s `protocol_reviews` (repo, number, head SHA, state, result JSON, comment time): one row per PR head. A new head of the same PR is judged again. A `pending` result is tried again on later passes and its comment is posted once; the result comment follows when it is done.

**The eval runner** is an interface (`run(eval_set, repo_path, head_sha) -> EvalOutcome`), so tests use a fake. The daemon's runner (`protocol.CliEvalRunner`):
- **no claude account** in `accounts.yaml` → `pending: eval pending: no account` (the job does not fail);
- the set name not in `crew.protocol_eval_sets` (a map of name → absolute set directory) → `pending: no eval set <name> configured`;
- otherwise it adds a detached git worktree of the PR head under `<worktree_root>/protocol-evals/<sha>` (fetching the SHA first), and runs `switchboard eval run --set <dir> --split dev --yes --max-usd <crew.protocol_eval_max_usd>` with `PYTHONPATH=<worktree>/switchboard/src`, so the PR head's persona seeds and defaults are what runs; it reads `finished <id>: k/n counted attempts passed`. Exit 2 or anything unreadable is `error` with the reason. The worktree is removed after.
- `crew.protocol_eval: false` turns the runner off (`pending: evals off`).

New config (`crew:` block, all optional): `protocol_eval: true`, `protocol_eval_max_usd: 5.0` (0.5..50), `protocol_eval_sets: {}`.

## Decisions

- D1. **Off unless crew is on.** No job is registered, the tile and the Knobs card are hidden, and `knobs.value` returns the config value. `switchboard scorecard` works without crew (it reads Core only).
- D2. **Scorecard from Core only**, per UTC day, with the definitions above. 054's "tests and Look specs green on main" is not in Core's data; the gate row is 034's checks only.
- D3. **Fix rounds** are PR-watch fix-up tasks (`pr_watch.fixup_started`), per PR merged that day. Composed tasks have no other recorded "round".
- D4. **Conflicts** are failed restacks (`compose.pr_retarget_failed`): the one conflict Core records. Merge conflicts inside agents' worktrees are not recorded as rows.
- D5. **Tokens per merged PR** counts the merged PR's task family, not the day's total spend.
- D6. **Nightly at 22:30 UTC**, once per UTC day, before crew's 23:00 learner. A missed day is not sent late.
- D7. **The review model knob is `pr_watch.judge_model`**, the PR watcher's review judge: the only review model that is a config key (the reviewer persona's model is a persona row, not config).
- D8. **Knob values are cached in kv** by a 10-minute sync, so `knobs.value` is synchronous and never calls crew.
- D9. **A crew value that is out of bounds or of the wrong type is ignored** (the config value is used): crew clamps too, this is the second check.
- D10. **Pinning is Switchboard's**: kv plus collapsed bounds at crew, so crew cannot step it and its lock clamps back.
- D11. **Signals** chosen per knob (table). Knobs without an obvious signal get none, so crew does not tune them yet.
- D12. **Proposal PRs are found by branch prefix** `crew/proposal-` (crew's own naming), in every configured repo with a `github:` slug.
- D13. **Evals run on the PR head** in a detached worktree with `PYTHONPATH` pointing at its package, capped by `protocol_eval_max_usd`, on by default per the brief, switchable with `crew.protocol_eval`.
- D14. **No orchestrator tool**: nothing in 054 is an action the orchestrator needs, so the tool count and prompt-hash pins stay.
- D15. **Migration 37** (`protocol_reviews`). Pins, crew values and the reported day are kv rows.

## Tests

Fake crew (`tests/fakes/fake_crew.py`) gains `knob register|get|list` and `metric put`, with crew's bounds check, `insert or replace`, the lock overlay (`lock` state), clamping, and `FakeCrew.trial(key, direction)` doing crew's step (None at a bound). A fake eval runner returns what a test sets, and a fake gh runner answers `pr list`, `label create`, `pr edit --add-label` and `pr comment`, and records every argv (a `pr merge` would fail the test).

E2E world (`tests/e2e/test_protocol_world.py`, real Core and the daemon's jobs, fake crew, fake gh, fake eval runner):
1. seeded rows give the expected scorecard;
2. the nightly job pushes the metrics to the fake crew;
3. a trial value from crew changes the effective retry limit (and the Retry refusal uses it);
4. a pinned knob is registered with collapsed bounds, crew cannot step it, and its lock value is ignored;
5. a security key cannot be registered;
6. a rule-proposal PR is labelled and gets the eval comment (and a no-account runner gives "eval pending: no account"); nothing merges.

## crew follow-ups (for the crew repo; not done here)

1. `crew knob pin <name> [--off]`: a pinned knob is never picked by the learner (Switchboard collapses the bounds instead).
2. `crew knob get --json` and `knob list --json` with the trial state: `trial_until`, the old value, and the last outcome (kept/reverted).
3. Rule proposals that edit the files a client names (a `paths` list per client, or the client's `docs/protocol/protocol.yaml`), in the client's repo, so Switchboard's evals have a rule change to judge. v1.1 only adds `docs/proposals/<day>-<kind>.md` in `learner.repo`.
4. A label or a marker on proposal PRs (`crew-proposal`) instead of the branch prefix.
5. `crew metric put` taking many metrics in one call (`--json-in`), so the nightly report is one subprocess, not ~15.
