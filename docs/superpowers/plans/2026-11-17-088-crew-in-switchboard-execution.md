# 088 Crew in Switchboard: execution record

Spec: `docs/superpowers/specs/2026-11-17-088-crew-inbox-design.md`.
Plan: `docs/superpowers/plans/2026-11-17-088-crew-in-switchboard.md` (read its Revision 2 first).
Contract: `docs/superpowers/plans/2026-11-17-088-crew-contract.md` (crew.py as on `origin/staging` 380c435562).
Branches: spec `088/crew-inbox-spec`, then `088/crew-inbox`, `088/crew-host`, `088/crew-view`, `088/crew-docs`. PRs #250 (spec and plan), #251 (phase 1, `088/crew-inbox`), #252 (phase 2, `088/crew-host`) and the phase 3 PR (`088/crew-view`, with the docs), each stacked on the one before.

## Revision 2 and why

The original plan changed the platform's `crew.py` first (P1 `crew needs --json --open`, P2 `crew rule`, P3 a `switchboard` harness for `agent --tick`, P4 a loops-related change). Four platform PRs were opened by mistake. The operator ruled that nothing new goes to the platform repo without approval: 088 integrates the protocol as it is on `origin/staging` and does not change it. The PRs P1-P4 were closed and their branches stay local, never pushed.

What changed:
- Dropped: Tasks 1, 2, 3 and 12, the `rec <loop>` tail and **Take recommendation**, **Forward** and **Reverse** (they wrote forms the protocol does not have). The actor is the protocol's own `(Name, in writing)`.
- Principle: run crew's code, never copy it. A Switchboard-owned bridge imports `crew.py` from the platform checkout; a reshaped crew function shows as "protocol changed" and nothing is written.
- New tasks R1 (bridge), R2 (rulings through crew), R3 (the tick hosted through a `claude` shim).
- One crew state dir, `<state>/crew`, shared by bridge, tick and loops. Crew's own scheduled tick must not run on this host.

## Tasks

| Task | What | Commit |
|---|---|---|
| spec, plan, Revision 2, contract | design, plan, protocol-unchanged revision, extracted contract | cfbd9d71, e522d2fc, 6d445512, 38f6a9a3, b668b4b7 |
| T4 | `crew_platform` config, keys (env first, then `env_file`), doctor, Slack/E2E env scrub | 56c3f982; fixes f9fa2f4f, 7eec8ff8 |
| T5 | `crew.py` adapter | 29618f57; fix 4cf7cf42 |
| T6 | storage, migration 53 | e58e1654; fixes 4360354d, d380e192 |
| T7 | refresh job, sittings, Telegram crew cards | dcb352be; fix 37b451c8 |
| T8 | Crew desk API | 6d0d4c6c |
| T9 | verdict approval (web only) | a8667513 |
| R1 | protocol bridge | 58d49634 |
| R2 | rulings written through crew | ecc384b8 |
| T10 | Crew desk, Asks tab | 64c6cd53 |
| T11 | `CrewInboxWorld` E2E; screenshots refreshed after the look server fix | 86816422, 1f31994d |
| T13 | `crew_loop` runs | b40ea9f3 |
| T14 | `switchboard crew-loop` CLI | a1d7cc49 |
| R3 | crew's tick hosted through a `claude` shim | 0140c02e |
| T15 | host controls: Pause, Stop now, Resume | 43d4491d; fix 78e0d4a7 |
| T16 | `CrewHostWorld` E2E | 4936e429 |
| T17 | loops, fleet and tick-log reads, Start a held loop, orchestrator watching | c3759576 |
| T18 | Loops, Fleet and Tick log tabs, the loop detail (transcript, no message box), host controls on the page, per-loop Start, web interrupt refused for crew loops | `509fa08b` |
| docs | README, HOW-IT-WORKS, this record | this commit |

## Decisions

- **T4:** keys read per job, env first then `env_file`; E2E_* and Slack tokens scrubbed from every other run's env (fix 2 updated the brain env test). Optional keys fail only when loops are configured.
- **T5:** `rule` exit 2 reports crew's reason from the JSON, not a generic message.
- **T6:** a snapshot is pruned only when an ok snapshot exists (fix 1), so a failing read never empties the desk.
- **T7:** Skip gets a marker hashed from the ask's changing fields, since crew needs carries no comment count; every slice is read but only yours is sent.
- **T13:** the request pump runs every second; a loop whose session is gone stops without reaching the stall handler's question. Loops are exempt from the stall checker and the task cap.
- **R1:** a stdlib-only separate process under the platform's Python, exit 4 on a missing crew name.
- **R2:** the person's name comes from Slack `auth.test` through `HANDLES`, never config (this also fixed T9's hardcoded "Mustafa").
- **T15 fix 1:** Stop now stops each loop through crew's own `stop LOOP --code off`, so crew's record reads `off`. Crew holds a person's `off` and has no command that lifts it, so Resume reopens the tick only.
- **T17:** the fleet read uses `crew status --fleet` text through the bridge's `status-fleet` verb and copies crew's fleet-selection lines (see follow-ups).
- **Overlap with 052/054:** left as is. 052/054 run the standalone `crew` CLI (`crew:` config, fleet rules, metrics); 088 runs the platform repo's `crew.py` for asks, verdicts and loops. They do not clearly supersede each other, so HOW-IT-WORKS §5g and §5h are unchanged.

## Follow-ups

- Crew `status --fleet --json` would remove T17's copied fleet-selection lines.
- The alarms thread id lives only in crew config.
- Untiered asks are listed but never defaulted.
- Jobs-mode loops (`crew watch`) are out of scope.
- Start against crew's held record needs the live smoke.
- Stop latency on the desk equals `refresh_minutes`.
- A tick timeout can leave straggler `crew-loop` commands.
- Resume is tied to the old account.
- On a phone, a loop card shows "Context:" above the bar's own "Context" label (T18).
- An error from Start or the host controls stays until the next action (T18).
- The "No loops" empty state names the config key `crew_platform.loops` (wording, your call).
- Flaky: `RunDetail.test.tsx`, `look-cli-chat`, one unexplained crew host group failure.
- Failing on main, not from 088: `look-protocol` knobs 8 vs 11; `test_compose_eval` (`evals/set.yaml` missing); `test_compose_restart::test_a_wake_cut_by_the_restart_resumes_once`.

## Not run

- `uv run sb-test full`: pending, the controller's gate.
- The live smoke against the real platform checkout, Linear and Slack: pending the operator's go-ahead.
- Playwright suites beyond the touched look specs.
