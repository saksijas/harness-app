# 088 · Crew in Switchboard: the inbox, hosted loops and the crew view

**Status:** design approved in session 2026-11-17, spec for review. **Effort:** L (four
platform PRs, four Switchboard phases). The operator brought all of it into scope on
2026-11-17. It ships in phases, and each phase is useful on its own:

| Phase | What | Platform PR | Switchboard |
| --- | --- | --- | --- |
| 1 | Crew inbox: your asks, rulings, verdicts; everyone's slices read-only | P1 `needs --json --open`, P2 `crew rule` | §2–§5, §6 |
| 2 | Protocol 9 skills for every harness | P3 skills sync | none |
| 3 | Switchboard hosts your crew loops (the host actuator) | P4 `switchboard` harness | §7 |
| 4 | Crew view: every loop live; the orchestrator watches | none | §8 |

## The request

The operator (Mustafa) is an owner on the platform's crew protocol 9
(`jo-solutions/platform`, `docs/protocol/`). Asks and rulings addressed to him pile up:
rulings.md §4 counts 33 asks addressed to him in a week, 2 signed by him, 15 answered by
others and 15 open. He asked for crew to run inside Switchboard with an inbox for its
rulings and asks, and agreed to build the inbox first, on its own.

Decided in session:

- Approach A: Switchboard is the screen and `crew.py` does the work. Reads come from
  `crew needs`, writes from a new `crew rule`. No protocol logic is copied into Switchboard.
- Answers are recorded on Linear and projected once to Slack `#slop` (the `rulings` thread)
  through `crew post`.
- The web inbox plus Telegram.
- Tokens come from the daemon's environment or from an env file.
- **Scope (added 2026-11-17):**
  - hosting crew loops;
  - the crew view;
  - approving PR verdicts;
  - other people's slices;
  - fixing the platform's stale `.agents/skills/crew-*` copies.
- **Supervisor shape:** Switchboard is the host actuator. Protocol 9 retired per-person LLM
  supervisors (`supervisor.md` §3). The fleet's one decider is Michael's seat, and §4a
  forbids an orchestrator that reaches into loop sessions. So Switchboard does what
  `crew agent --tick` does on a host, the orchestrator watches and surfaces, and nothing
  instructs a role.
- **Loop access:** a crew lane with the operator's own identity. Only crew loops in the
  platform repo get the operator's `gh` login and the `LINEAR_API_KEY`, `SLACK_USER_TOKEN`
  and `CIRCLE_TOKEN` keys, plus Docker, which is what they get on his Mac in Claude Code
  today. All other Switchboard agents keep today's rules.

## What exists today (read before deciding anything)

- **Protocol.** `docs/protocol/rulings.md` (tiers, one home, actors, sittings) and
  `grammar.md` (the `?`, `ruled` and `needs` lines).
  - A ruling is a comment on the Linear issue. The Slack lines are projections.
  - A T2 ask closes only on a named person's `ruled` line.
  - Every ruling ends with an actor: `(NAME, in session | in writing | on LOOP's rec)`,
    `(LOOP, standing authority)` or `(engine, default)`. A bare `(NAME)` is refused.
- **`crew needs [--person NAME] [--post]`** (`scripts/crew/crew.py`, `needs_items`, about line
  9457). It builds a person's slice from Linear and `gh`. Items have:
  - fields `{person, issue, kind, question, default, byDate, ageHours, pr, subject}`;
  - `kind` in `NEEDS_KINDS = (T2, T1-past, T1-unreadable, alarm, decided)`.

  It prints text only. It lists a T1 ask **only once its by-date has passed**.
- **`crew apply-default`** (NEW-2262). It writes `ruled <subject>: default applied: <d>
  (engine, default)` on the issue and projects it once to `rulings`. It is the model for
  `crew rule`'s write path.
- **`crew post THREAD LINE`** (`post`, about line 2000). It lints the line against `LINE_HEADS`,
  claims an idempotency key in `state/posted/`, and sends with the person's `xoxp-` user
  token. Bot tokens are refused.
- **Credentials.** `crew.py` reads `LINEAR_API_KEY` and `SLACK_USER_TOKEN` from the
  environment, then from `~/jo-bots/.env`. On the operator's laptop that file has both.
- **Switchboard.** It has an adapter only for the standalone `saksijas/crew` engine
  (`core/crew.py`, `core/crew_link.py`, `crew.enabled`). That engine is unrelated to the
  platform's `crew.py`, and nothing in Switchboard calls the platform script.
  - Reusable pieces: slow calls run as jobs (075d, `POST` returns 202), snapshot reads with
    `as_of` and `refreshing`, `attention.py` (Interrupt, Unread, Drop), `inbox.py`, and
    `QuestionCard` / `DecisionsList` in the UI.
  - Telegram has buttons.
  - `runtimes/env.py` already scrubs `LINEAR_*`, `GH_*` and `GITHUB_*` from workers.
- **Jo Admin "Asks"** (NEW-1883, #2447) is the platform's own per-person view and is in
  development. This inbox reads and writes the same Linear record, so the two agree. When
  Asks lands, the operator can use either.

## Rules this keeps

- **Linear is the record.** Switchboard stores no ruling of its own. It keeps a read
  snapshot and a local "skipped" mark.
- **Only the operator rules.** A ruling or verdict is written only from an operator's click
  or typed answer, in Switchboard's own process, with his keys.
  - No orchestrator tool and no non-crew agent can call `crew rule` or approve a PR.
  - The keys reach no worker outside the crew lane (§7): `SLACK_USER_TOKEN` and
    `CIRCLE_TOKEN` are added to the scrub list for every other run.
  - Crew loops can technically post `ruled` lines, as they can on his Mac. The protocol's
    own checks (`crew post`'s lint, and T2 closing only on a person's line) are what bind
    them.
- **No reaching into loops.** Switchboard launches, stops and rotates loops by the policy
  file, the controls document and stop codes, the way `crew agent --tick` does. Neither
  the orchestrator nor Switchboard ever messages or steers a running loop.
- **T2 one at a time.** A T2 ask is never bulk-answered and never gets "apply default"
  (it has none).
- **Reads are fast.** The page reads the snapshot. `crew` never runs in a request.
- **Protocol logic stays in `crew.py`.** Switchboard does not parse rulings, match asks or
  build lines. It passes the operator's answer and the actor kind, and shows `crew`'s
  refusal word for word.

## §1 Platform changes (two PRs to `jo-solutions/platform`, base `staging`)

**P1 · `crew needs --json [--open]`.**
- `--json` prints `{asOf, since, nextSitting, items: [...], unread: [...]}`.
  - The items are `needs_items`' dicts as they are today.
  - Each item gains `askId` (the Linear comment id of the ask, or null for alarms and
    decided lines), `title` (the issue's title, so the card can name it in plain words),
    `rec` (`{loop, answer}` when the ask carries a loop's recommendation, else null) and
    `url`.
- `--open` also lists open T1 asks whose by-date has **not** passed, as kind `T1`, placed
  after `T1-unreadable`.
- Exit codes are unchanged: 0, 1 when partial, 2 when a credential is missing.
- Tests go in `test_crew.py`, the repo's way.

**P2 · `crew rule ASK-ID --answer TEXT --how in-writing|on-rec [--rec-loop LOOP] [--supersedes RULING-ID] [--dry-run] [--json]`.**
- It reads the ask's issue and checks that the ask is still open (`open_asks`).
- It builds the ruling in the ask's form. The actor is `(NAME, in writing)` or
  `(NAME, on LOOP's rec)`, where NAME is the person whose user token is used (read from
  `auth.test`).
- It writes the Linear comment, then projects `ruled <subject>: <answer> (<actor>)` once
  through `post('rulings', …)`.
- **Refusals:**
  - the ask is already closed;
  - T2 asked with an actor other than the person's own;
  - NAME is not the ask's owner or a backup;
  - the lint fails;
  - a bot token is used.
- `--supersedes` writes a reversal, a new ruling naming the old one. Both stay.
- `--json` prints `{linear: ok|error, slack: posted|duplicate|error, ruling, line, reason}`.
  "Linear ok, Slack error" is a distinct result. A rerun posts only the Slack line, because
  the idempotency key keeps it from posting twice.
- **Forward or defer** is the same command with `--forward NAME | --defer SITTING`. It writes
  the protocol's re-address or deferral comment and posts no `ruled` line. If the protocol
  has no written form for defer, P2 ships forward only, and defer waits for that form.

## §2 Switchboard: config, reads, writes

```yaml
crew_platform:
  enabled: true
  repo: platform              # repos.yaml alias; read-only use, no agents run there for 088
  person: Mustafa             # crew's spelling (people.md)
  python: /usr/bin/python3    # stdlib only, 3.10+
  env_file: ~/jo-bots/.env    # used for a key the daemon's environment does not set
  refresh_minutes: 10
  timeout_s: 60
```

- **Keys.**
  - `LINEAR_API_KEY` and `SLACK_USER_TOKEN` come from the daemon's environment. The
    daemon's self-restart (`execv`) keeps them.
  - For a key the environment does not set, they come from `env_file`, read when each job
    runs, so a token can be rotated without a restart.
  - They are passed only to the `crew` subprocess. `doctor` reports each key's source and
    never its value.
- **Snapshot job.** `crew_platform.refresh` runs
  `python3 -I scripts/crew/crew.py needs --person Mustafa --json --open` in the repo
  checkout, at `origin/staging` as fetched by the existing repo refresher.
  - It runs every `refresh_minutes`, and at each sitting (10:00 and 17:00 ET on weekdays,
    10:00 ET at weekends).
  - It stores the snapshot in a new table `crew_needs_snapshots` (one row per run, the last 50
    kept).
  - A failed or partial run keeps the previous items, with `stale_since` and the reason.
- **Rule job.** `POST /api/crew-platform/rule {ask_id, answer, how, rec_loop?, supersedes?}`
  returns 202 with a job id.
  - The job runs `crew rule … --json`, records the result as a `crew_platform.ruled` event,
    then refreshes the snapshot.
  - `POST /api/crew-platform/rule/bulk {ask_ids, how: default}` accepts only T1 items; any
    T2 id is refused with 422. It runs one `crew rule` per ask, in sequence.
- **Reads.** `GET /api/crew-platform/inbox` returns `{as_of, refreshing, stale_since,
  next_sitting, groups}` from the snapshot, minus the asks skipped locally.
- **Skip.** Skipping an ask records `crew_platform.skipped {ask_id, until_changed}`. The ask
  comes back when its comments change.

## §3 The inbox page (`/app/crew/inbox`)

Built with the `switchboard-ui` skill, `DESIGN.md` and `COPY.md`, from `QuestionCard` and
`DecisionsList`. There is a count badge on the nav item: T2, plus past-due T1, plus alarms.

- **Header:** "as of 10:12 · refreshing", the next sitting ("17:00 ET · in 3 h"), and
  Refresh.
- **Groups, in order:**
  1. **Needs you (T2):** no default. An alarm chip shows past the sitting.
  2. **Past due (T1-past, T1-unreadable):** "default applies at 13:00" while
     `apply-default` has not yet run.
  3. **Open (T1):** due at their sitting.
  4. **Alarms.**
  5. **Decided without you:** your loops' `decided` lines since the last sitting.
- **Card contents:**
  - the plain-words name first, then the id ("the inbox read-state issue (NEW-1069)");
  - the question, the default, the recommendation when there is one, and the age;
  - links to the issue and PR.
- **Card actions:**
  - **Apply default** (T1 only): `--how in-writing`, answer = default;
  - **Take recommendation**: `--how on-rec`;
  - **Answer**: a text box, `--how in-writing`;
  - **Forward** (and **Defer** once P2 has it);
  - **Skip**.
  - A decided line has **Reverse**, which is Answer plus `--supersedes`.
- **Bulk:** select T1 cards, then "Apply defaults (n)". T2 cards have no checkbox.
- **Results:**
  - "Ruled on Linear · posted to #slop".
  - "Ruled on Linear · Slack not posted", with a Retry Slack button.
  - A refusal shows `crew`'s reason as it was written.

## §4 Telegram

- **Messages.** Switchboard sends a message for an item that is new in a snapshot, or a T1
  that just became past due. It never sends the same item twice; the key is
  `ask_id + kind`.
  - The buttons are Apply default (T1), Take rec (when there is one), Answer (opens a reply
    prompt), Skip and Open.
  - These go through the same rule job.
- **Sitting summary.** At each sitting: "Mustafa: 3 T2 · 5 T1 · 2 decided · open inbox".
- **Quiet hours.** Nothing is sent 23:00–06:00 ET (the protocol's quiet hours). Items found
  then are sent at 06:00.
- **Attention.** T2 and past-due items are Interrupt. Open T1 and decided lines are Unread.
  Alarms are Interrupt.

## §5 Errors

| What happens | What the operator sees | State |
| --- | --- | --- |
| `crew needs` fails or times out | last snapshot, "stale since 10:02 · <reason>" | snapshot kept |
| partial read (`unread` non-empty) | items shown, plus a "not read: …" line | snapshot saved with `unread` |
| missing key | banner "host: credential SLACK_USER_TOKEN" (`crew`'s words) | no job runs that needs it |
| Linear ok, Slack failed | "Slack not posted" and Retry Slack | event records both |
| ask closed meanwhile | "already ruled: <ruling>" and the card leaves | refresh |
| T2 in a bulk request | 422 "a T2 ask is answered one at a time" | nothing written |
| repo checkout missing or `crew.py` absent | doctor FAIL, page explains | feature idle |

## Tests (E2E first, AGENTS.md)

- **`tests/e2e/crew_inbox_harness.py` (`CrewInboxWorld`)** runs the real daemon against a
  throwaway config. `crew_platform.python` points at a fake `crew` script that serves
  recorded `needs --json` documents and appends each `rule` call to a log.
- **Scenarios:**
  1. snapshot to inbox groups and badge;
  2. T1 apply-default;
  3. T2 typed answer;
  4. take recommendation;
  5. bulk refused when it includes a T2;
  6. Linear ok and Slack failed, then Retry Slack;
  7. stale snapshot after a failed read;
  8. skip until changed;
  9. Telegram buttons through the same job, and quiet hours held to 06:00;
  10. no worker environment carries `LINEAR_API_KEY` or `SLACK_USER_TOKEN`.
- **Artifact:** `tests/e2e/artifacts/crew_inbox.e2e.json`.
- **Web:** the page's Playwright check through the existing web suite (the controller runs
  it).
- **Platform:** P1 and P2 tests in `scripts/crew/test_crew.py`, against recorded Linear
  answers.

## §6 Verdicts and other people's slices (phase 1)

- **Verdicts.** A PR waiting on your verdict (`need_verdicts`) gets an **Approve verdict**
  button, alongside the link to GitHub.
  - The button is shown only when `.github/verdict-classes.json` (read from
    `origin/staging`) lists your GitHub login for that PR's class.
  - Clicking it opens a confirmation showing the class, the PR title, the head sha, and the
    diff stat.
  - Confirming runs `gh pr review N --approve --body "verdict: <class> (Mustafa, in writing)"`
    as a job, under your own `gh` login: the daemon's `gh` with `gh_config_dir` unset, or
    the `crew_platform.gh_config_dir` you point it at.
  - Before posting, it re-checks that the PR's head is still the sha you saw, and refuses if
    it moved.
  - Request changes and comments stay on GitHub.
  - It is never bulk and never from Telegram. Telegram's card for a verdict is a link.
- **Everyone's slices.** A person picker on the inbox page. It reads
  `crew needs --json --open` without `--person` (one snapshot holds every slice) and shows
  another person's slice **read-only**: no actions, just "theirs to rule" and links. It
  makes rulings.md §4's backups visible, since a T2 ask past its sitting widens to its
  backup, and when that backup is you, it moves into your slice through `crew needs` itself.
- **The badge** counts only your slice.

## §7 Switchboard hosts your crew loops (phase 3)

**Platform PR P4 · a `switchboard` harness for `crew agent --tick`.**
- `HARNESSES` becomes `('claude', 'codex', 'switchboard')`.
- For a loop whose policy entry names `switchboard`, the tick's three host calls go to
  Switchboard's CLI instead of `claude`:

| Today (`claude`) | `switchboard` harness |
| --- | --- |
| `claude agents --json` | `switchboard crew-loop list --json`: `[{id, name, status: busy\|idle\|waiting\|exited, transcript, context_tokens, started_at}]` |
| `claude --bg -n LOOP --permission-mode M <NO_ASK> <prompt>` | `switchboard crew-loop launch LOOP --prompt-file F [--account A] [--resume-note N]` |
| `claude stop <id>` | `switchboard crew-loop stop <id> --code C` |

- Rotation reads `context_tokens` from the list, rather than parsing a Claude transcript.
  Everything else stays in `crew.py`: the policy file, controls, the restart table, rotation
  ceilings, `host check`, roster lines and `learned` lines.
- Tests go in `test_crew.py`, with a fake `switchboard` CLI.

**Switchboard side.**
- **Ticking.** Switchboard runs `crew agent --tick --apply` itself, every 5 minutes, as a
  job (supervisor.md §3: the person schedules the tick, and Switchboard's config is his
  word). It runs with `CREW_STATE_DIR=~/switchboard-state/crew` and the policy file
  `~/switchboard-state/crew/agent/policy.json`, which `switchboard crew-loop policy` writes
  from config:

  ```yaml
  crew_platform:
    loops:                       # the host's policy; the controls doc's fleet line picks 1..N
      builder: {count: 2, account: claude-a}
      reviewer: {count: 1, account: claude-c}
      briefer: {count: 1, account: claude-c}
      qa: {count: 0}
  ```

  Loop names are `mustafa-<role><n>` (`mustafa-b1`). The tick prints each step, and
  Switchboard stores the output as `crew.tick` events so the crew view (§8) can show why a
  loop started or stopped.
- **A crew loop** is a new run kind, `crew_loop`. It is one Claude Agent SDK session per
  launch, on the named Switchboard account, with:
  - **cwd:** a worktree of the platform repo off `origin/staging`, under `worktree_root`.
    The skills are relative to the checkout root, and `crew stack up` refuses the main
    checkout.
  - **prompt:** exactly `crew prompt`'s start sentence, plus the resume note when one is
    given.
  - **access (the crew lane):** full access with skip-permissions, the way `full_access`
    and `skip_permissions` already work on the laptop, and **`AskUserQuestion` removed**,
    since protocol 9 loops never ask in session.
    - Env adds the operator's `gh` login (not the daemon's agent login), `LINEAR_API_KEY`,
      `SLACK_USER_TOKEN`, `CIRCLE_TOKEN`, `E2E_EMAIL`/`E2E_PASSWORD`, `CREW_STATE_DIR`
      and Docker.
    - Core's `git push` and `gh pr` denials do not apply in this lane. Every `gh`, `git push`
      and `crew post` command is still recorded (`run.runtime.gh_write`, `crew.loop.wrote`).
    - Doctor WARNs `crew lane: loops run as you` once.
  - **lifetime:** it runs until the loop stops itself (`crew stop --code`) or the tick stops
    it. There is no 4-hour wait cap; parks are the loop's own `crew wait`, and an hour-long
    park ends the session as `parked`. A session that exits without `crew stop` shows as
    `exited` in the list, and the tick handles it as it does today.
  - **capacity:** it counts against the account's `max_concurrent_runs`, like any run. A
    launch refused for capacity returns non-zero, which the tick turns into its own `hold`
    and alarm lines.
- **Your controls.** These are local, and are not the fleet's `order 66`, which only
  Michael, Dhaval or Oscar may set.
  - **Pause my crew:** the tick runs dry, and live loops finish to their next line and stop
    `off`.
  - **Stop my crew now:** each loop is stopped with `crew stop --code off`.
  - **Resume:** brings the loops back.
  - They are in the crew view, on Telegram (`/crew pause|stop|resume`), and in the
    orchestrator tools `crew_host_pause|stop|resume`. The tools run on your own message
    only, like `crew_drain` today. Fleet-wide drain and `order 66` stay in the controls
    document.

## §8 The crew view (phase 4)

The page is `/app/crew`; the inbox (§3) is its first tab.
- **Your loops:** one row per loop, showing:
  - name and role;
  - state (running / parked on `<condition>` / stopped `<code>`);
  - account and its usage percentage;
  - context tokens against the role's ceiling;
  - the current job (issue or PR, from the loop's last `pull` or `ready` line);
  - the last line it posted;
  - the next tick step ("restart at 14:05 (limit reset)").

  Opening a row shows the live transcript, the existing `AgentView` with its Ask side
  panel. Ask never touches the loop. There is **no Steer box** on a crew loop (§ Rules).
- **The fleet:** everyone's loops from `crew status --fleet`, the roster heartbeats,
  read-only, grouped by person, with parked and stopped counts. They are snapshotted
  like the inbox.
- **The tick log:** the last 50 `crew.tick` steps with their reasons.
- **The gauges** the decider reads, as reported by `crew status --fleet` and `crew needs`:
  pullable, review depth, the constraint stage, and asks past due.
- **The orchestrator** gets read tools `crew_fleet`, `crew_loops` and `crew_needs`, usable
  in any wake. It wakes on `crew.loop.stopped` with an error or host code and on a T2 alarm,
  and tells you in chat. It can pause, stop or resume your crew on your own message (§7).
  It never messages a loop, never edits the controls document, and never rules.
- **Telegram:** a loop stopping with `error` or `host: credential X` is an Interrupt.
  Parks and rotations are silent.

## §9 Phase 2 · protocol 9 skills for every harness (platform PR P3)

`.agents/skills/crew-*`, which Codex and other harnesses read, still holds protocol 8 text
for the builder, planner, reviewer, QA and supervisor roles, plus a retired
`crew-merge-captain`. P3 does three things:
- It makes `.agents/skills/crew-<role>` match `.claude/skills/crew-<role>`. It uses
  symlinks if the repo already uses them for skills, and copies otherwise.
- It removes `crew-merge-captain`, which the scheduler replaces in protocol 9.
- It adds a `crew --selftest` check that fails when the two trees differ.

Switchboard then reads the `.claude` copies, through its sessions' working directory.

## Tests for phases 2–4

- **P3:** the selftest check, plus a test in `test_crew.py`.
- **P4:** `test_crew.py` with a fake `switchboard` CLI, covering:
  - launch, list and stop;
  - rotation by `context_tokens`;
  - an `exited` session restarted by its code;
  - a capacity refusal becoming a `hold`.
- **Switchboard:** `CrewHostWorld` E2E runs the real daemon, a recorded `crew agent --tick`
  (a fake `crew.py` that prints recorded steps and calls the real `switchboard crew-loop`
  CLI) and a fake Agent SDK runtime. It covers:
  - the tick launching two loops;
  - a loop stopping `limit` and coming back at its reset;
  - a rotation at the ceiling with a resume note;
  - Pause, which finishes the next line and stops `off`;
  - Stop now;
  - the crew lane's environment carrying the keys while a non-crew agent's environment
    does not;
  - `AskUserQuestion` absent from a crew loop's tools;
  - the crew view rows and the tick log;
  - the orchestrator's wake on an `error` stop.

  Artifact: `crew_host.e2e.json`.
- **Not run per task:** a live smoke on the real platform repo with one reviewer loop,
  launched by the real tick. It is listed in the report, and the operator runs it with a
  one-loop policy.

## Out of scope

- **The fleet's decider.** It is Michael's single seat through protocol 9. Switchboard never
  runs it.
- **Ruling for anyone else, or `order 66`.** Both are human-only, and neither is yours.
- **Per-loop identities** (access.md §1, NEW-1610). Loops run as you until those exist.
- **Request changes or comments on a verdict PR.** These stay on GitHub.

## Needs the operator (defaults in force until they answer)

1. **Whose Linear key is in `~/jo-bots/.env`.** The default assumes it is your own personal
   key. A shared bot key would make "in writing" true only as a format check (rulings.md
   §3), so `crew rule` would refuse T2.
2. **Who reviews the platform PRs.** P1–P4 go to `staging`. The default is to open them as
   drafts naming the Protocol row's owner from people.md as reviewer. P4 adds a harness, so
   it also names Michael, who holds the decider seat.
3. **Your starting fleet.** The default `loops:` is 2 builders, 1 reviewer, 1 briefer and
   0 QA. The controls document's `fleet` line for Mustafa still picks how many of those run.
4. **Which accounts the loops use.** The default puts builders on claude-a, and the
   reviewer and briefer on claude-c. The orchestrator stays where it is.
