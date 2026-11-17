# 088 · Crew inbox: rule on the platform's crew asks from Switchboard

**Status:** design approved in session 2026-11-17, spec for review. **Effort:** M (two small
platform PRs, one Switchboard PR). **First of three:** the crew inbox (this spec), then
Switchboard hosting the platform's crew loops, then the all-agents view of a running crew.
Those two get their own specs.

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
- **Only the operator acts.** A ruling is written only from an operator's click or typed
  answer, in Switchboard's own process, with his keys.
  - No agent, loop or orchestrator tool can call `crew rule`.
  - Neither key reaches a worker: `SLACK_USER_TOKEN` is added to the scrub list.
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

## Out of scope

- **Running crew loops in Switchboard**, the decider and the launcher's part. That is the
  next spec. Protocol 9's `supervisor.md` §4a forbids an orchestrator reaching into loops,
  so Switchboard will act as the host launcher with a `switchboard` harness value. The
  orchestrator will not command roles.
- **The all-agents crew view.** That is the third spec.
- **Approving PR verdicts.** These stay on GitHub, and the cards link there.
- **Other people's slices.** The config takes one person.
- **Fixing the platform's stale `.agents/skills/crew-*` copies.** Those are still
  protocol 8, including `crew-merge-captain`. It is a separate platform follow-up.

## Needs the operator (defaults in force until they answer)

1. **Whose Linear key is in `~/jo-bots/.env`.** The default assumes it is your own personal
   key. A shared bot key would make "in writing" true only as a format check (rulings.md
   §3), so `crew rule` would refuse T2.
2. **Who reviews the platform PRs.** P1 and P2 go to `staging`. The default is to open them
   as drafts naming the Protocol row's owner from people.md as reviewer.
