# 052 Fleet rules: Switchboard runs under crew (the adapter)

**Date:** 2026-11-03. **Roadmap:** [052](../followups/README.md#052--fleet-rules-for-switchboard-built-work), "Decision (operator, 2026-11-03): Switchboard uses crew". **Engine:** the standalone `saksijas/crew` repo, v1 (stacked PRs crew#2–#5, tip `v1/s4-learn`, `crew 0.1.0`). **Plan:** [052 plan](../plans/2026-11-03-052-plan.md). **Not here:** 054 (scorecard, knobs, metrics through `crew knob`/`crew metric`).

crew enforces the fleet rules (drain, stop-all, WIP cap, captain list, reason-coded stops). Switchboard only gets an adapter that calls the `crew` CLI. With `crew.enabled: false` (the default) nothing changes.

## crew's interface as built (read from `v1/s4-learn`)

| Call | Output | Exit |
|---|---|---|
| `crew --version` | `crew 0.1.0` | 0 |
| `crew status` | text: `drain: off` or `drain: ON (by W at T): reason`, the same for `stop-all:`, then `sessions:` rows `  <id> <role> <account> <repo> WIP n/cap  claims …  seen …`, then `captain queue (N):` rows | 0 |
| `crew join --role builder\|reviewer\|captain --account A --repo R --no-install` | stdout `export CREW_SESSION=<id>` | 0 |
| `crew claim <issue> --repo R --branch B` (with `CREW_SESSION`) | `claimed #n: …` | 0; refusal `crew: <reason>` on stderr, exit 2 (`drain is on`, `2 PRs waiting: review or restack one (…)`, `#n is claimed by …`) |
| `crew ready <pr> --repo R` (with `CREW_SESSION`) | `#n is ready for review` | 0 / 2 (`claim first: …`) |
| `crew stop --reason <code> [--note]` (with `CREW_SESSION`) | `stopped …` | 0 / 2 |
| `crew drain [--reason]`, `crew undrain`, `crew stop-all [--off]` | one line | 0 |
| `crew captain` | `1. #45 owner/repo  <reason>` rows, or `captain queue is empty` | 0 |

Stop codes: `limit | duplicate | stale | done | error:<text> | rotate:context | manual | off`. There is no JSON output.

## Config

```yaml
crew:
  enabled: false        # default: Switchboard behaves exactly as before
  bin: /abs/path/crew   # required (absolute) when enabled
  timeout_s: 5          # per call, 0.5–60
  home: null            # CREW_HOME for crew's subprocess; null: crew's own default (~/.crew)
```

Doctor adds a `crew` line: `off` when disabled; with it on, `crew 0.1.0 at <bin>` or a failure (missing, not executable, `--version` failed).

## Adapter (`core/crew.py`)

`Crew(settings)` runs `bin` with `asyncio.create_subprocess_exec` (no shell), `cwd=/`, stdin closed, a `timeout_s` kill, and an env of `PATH`, `HOME`, `GH_CONFIG_DIR` (when set), `CREW_HOME` (when `home` is set) and `CREW_SESSION` (per call). It never inherits the rest of the daemon's environment. Exit 2 with `crew: …` is a **refusal** (`CrewRefusal(text)`); anything else that is not 0, a timeout, or a missing binary is **unavailable** (`CrewUnavailable`).

**Failure policy (as crew's hook):** gated actions fail **closed**, reads fail **open**.
- Gated (closed): the start gate (status read for drain/stop-all/WIP), `join`, `claim`. Unavailable → "crew unavailable (…): nothing starts while crew.enabled is on".
- Open: `stop` (retried by the tick until it lands), `ready`, `captain`, Home's status. A failure is logged and shown, never raised into a run.

## Sessions, stops (migration 36)

`crew_sessions(run_id PK → runs, session_id, role, account, joined_at, stop_code, stop_note, stopped_at)`.

- **Join:** every run `RunManager._start` opens joins after the account is chosen and before the run row is written: role from the run's capability (`build` → `builder`, anything else → `reviewer`), account from the run, repo the repo's `github` slug. A task with `github_issue` then claims it (`--branch` = the run's branch). The row is written right after `create_run`; a start that aborts after the join stops the session `error:start aborted`.
- **Stop:** whenever a run with a live crew session is `done`, `stopped` or `failed`, Core runs `crew stop` with a code from the run's latest `run.status` event (050's `by`/`reason`, and `error_kind`). `RunManager.stop` and `failed` trigger it at once; a sweep in the daemon tick catches every other path (stall stops, caps, step closes, crash restarts) and retries failures.

| Switchboard (latest `run.status`) | crew code |
|---|---|
| status `done` | `done` |
| `reason: rotate:context` (030) | `rotate:context` |
| `error_kind: stalled` or `reason: stalled` | `stale` |
| `error_kind: rate_limit` | `limit` |
| stopped `by: operator` or `orchestrator` (other reasons) | `manual` |
| stopped by core, `reason` `close`, `step closed`, `output accepted` or none | `done` |
| any other `error_kind` (failed or stopped), e.g. `crash`, `auth`, `budget` | `error:<error_kind>` |
| stopped by core with another reason (`crash_restart`, `output rejected`, …) | `error:<reason>` |

## Gates

One check, `CrewLink.refusal(role, account)`, from one `crew status` read: stop-all, then drain, then the lane's WIP (claims summed over live sessions with the same role and account ≥ the `/cap` crew prints → `WIP cap: n PRs waiting (builder on main, cap 2): review or restack one`). Then, at a start, the claim's own refusal text.

- **RunManager starts:** in `_start`, after the account is chosen, before any worktree or run. A refusal raises `CrewRefused` (a `RuntimeUnavailable`), so every existing caller shows the text: the orchestrator's `start_run`, the API's 409, compose's `spawn` ("agent X could not start: …").
- **The queue:** `pump_queue` reads the gate once first; drain or stop-all hold the whole queue (nothing parked). A per-task `CrewRefused` leaves the task queued and skips it this tick.
- **Compose spawns:** `spawn_agent` checks first and returns `no agent spawned: <reason>` as a tool error, before any record. The lane's WIP needs the account, which is chosen at the start, so a WIP refusal arrives from the start as `agent tN could not start: WIP cap: …` (the agent is recorded and ended "could not start").
- **Helper requests:** `request_agent` checks first and tells the asking agent `No helper started: <reason>`.
- **PRs:** after Core opens a composed task's PR (`compose/publish.open_pr`), Core calls `crew ready <n>` with the session of the task's run on that branch (fail open: the result carries `crew: <note>`). Merges are **not** automated (auto-merge waits for 035 and CI). The Home captain queue shows whether crew lists a PR.

## Controls

- `crew drain`, `crew undrain`, `crew stop-all`, and lifting stop-all (`crew stop-all --off`) through `CrewLink`, which records a `crew.control` event (who, via) and, on stop-all, **interrupts every running run** (`RunManager.interrupt`). The tick notices a stop-all turned on outside Switchboard (the operator's shell) and interrupts too, once per episode.
- While stop-all is on, `RunManager.send` refuses messages that are not the operator's own (`StopAllOn`, a `RunClosed`), so a compose wake cannot restart an interrupted agent.
- **Home:** a "Fleet" section (only when crew is enabled): drain and stop-all state, Drain / Undrain / Stop all buttons (Lift stop-all while it is on), and the captain queue. Phone and desktop.
- **Telegram:** `/drain [reason]`, `/undrain`, `/stopall`, `/stopall off`.
- **Orchestrator tools** `crew_drain {reason?}`, `crew_undrain`, `crew_stop_all`: user-wake tools (only on the operator's own message), audited with `operator_ask`. The orchestrator cannot lift stop-all.
- **API:** `GET /api/crew` → `{enabled, available, error, drain, stop_all, captain: [{position, number, repo, reason}]}`; `POST /api/crew/{drain|undrain|stop-all|stop-all-off}` (as the operator via the web).

## Update for crew v1.1 (2026-11-03, saksijas/crew#6)

The adapter now uses crew v1.1's client API. These replace the text parsing (D2), the WIP summing (D4) and the tick-only stop-all detection:
- every call passes `--json`; a refusal is `{ok: false, code, reason}` on exit 2, and exit 3 means unavailable;
- gates are `crew check [--role --account]` (stop-all, drain, the lane's WIP, counted by crew with `wip_scope: lane`); doctor warns on `wip_scope: session` and refuses crew older than 0.1.1;
- after `crew ready` (a PR without a claim is linked to the lane), `crew captain check <n> --enqueue` fills crew's captain queue;
- `$CREW_HOME/stop-all` is polled every second (one `stat()`); the tick's status read is the fallback.

The decisions of that change are D11–D15 in the execution record. The interface table above describes crew v1.

## Decisions (defaults chosen; "don't wait on me")

- D1. Off by default; `bin` must be absolute when on (config error otherwise). `timeout_s` 5.
- D2. Parse crew's text output (no JSON in v1). The parser is the only place that knows the format; a format it cannot read is "unavailable" (fail closed for gates).
- D3. One crew session per run (as asked), with `--no-install`: crew's PreToolUse hook is **not** installed in Switchboard worktrees (Switchboard's own hook guard would refuse a worktree with new hooks, and Core is the enforcer for its runs).
- D4. crew counts WIP per session, and a fresh run's session holds no claims. So the WIP cap is checked **per lane** (role + account) by summing the WIP of live sessions in `crew status`, and through `crew claim` for issue tasks. Only issue tasks hold claims, so only they count toward WIP.
- D5. Roles: `build` → `builder`, every other capability → `reviewer`. Switchboard never joins as `captain`.
- D6. The reason-code table above; an unknown core stop is `done` only for the listed reasons, otherwise `error:<reason>`.
- D7. A failed run gets its stop (`error:…`, `limit`, `stale`) at the failure, from its `failed` event, even while it waits on its failure question or is retried later in the same run; the retried run is not re-joined.
- D8. Stop-all lifted only by the operator (Home, Telegram, shell), never by the orchestrator.
- D9. `crew ready` only from compose's `open_pr` (the one place Core opens a PR for a run's branch). Docs PRs have no run session and are skipped.
- D10. The Fleet section polls `GET /api/crew` every 15 s, and every control refetches it.

## Tests

A fake crew binary (`tests/fakes/fake_crew.py`, a Python script with a shebang) keeps its state in `$CREW_HOME/fake_crew.json` and logs every call. Tests never run the real crew or touch `~/.crew`. Unit tests: config and doctor, the adapter (refusal, unavailable, timeout, env, parsers), the link (gate, join, stop codes, sweep, controls), the API, Telegram, the tool. E2E world `test_crew_world` on the real daemon (ComposeWorld): drain blocks a compose spawn; stop-all interrupts live runs; a stop records its code; the WIP cap refusal reaches the orchestrator as text; crew disabled changes nothing. Look spec `look-crew.spec.ts`: Home's Fleet section, phone and desktop, light and dark.
