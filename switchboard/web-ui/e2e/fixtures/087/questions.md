# Customer call: scheduled reports questions

2026-11-12 · Operator · for Customer finance team

## Before the call

Let them present first, then check each answer against the questions below.

Every question has an example to read out, and a backup question in case the first answer is vague. Answers marked Default are what we built on: a different answer changes a setting, not code, unless the row says otherwise.

**What we know about Customer finance team today**

- They ask for the same report every morning. (the spec, §1)
- Their team works across two time zones. (the spec, §5.1)

The sample numbers here are synthetic: ask them to replace them with a real case.

## The flow we built

```mermaid
flowchart LR
  A[Pick a schedule] --> B[Wait for the hour]
  B --> C[Receive the report]
  C --> B
```

*P1* The flow we built

Check that they work in this order. If not, the rest of this doc changes.

## Questions

### 1. When reports go out

**1. Do you need weekly reports as well as daily ones?**

Today a report is asked for by hand.

- *Example:* A weekly report every Monday at 07:00 (sample numbers)

  | Week | Sent |
  | --- | --- |
  | 1 | Mon 07:00 |
  | 2 | Mon 07:00 |

  - Rule: Sample numbers, not a real case.
- *Backup:* Which report would you schedule first, and how often?
- *Why it matters:* Weekly adds a day picker to the screen.
- *Options:* Daily only; Daily and weekly
- *Our recommendation:* Daily and weekly
- *Our default:* Daily and weekly. (spec Q1)
- *If the answer is different:* Only the picker changes.
- *Answer:*

### 2. Time zones

**2. Which time zone should the send hour follow?**

Your team works across two time zones.

- *Example:* A 07:00 report for readers in two zones (sample numbers)
  - Before: Both get it at the same moment.
  - After: Each gets it at 07:00 local time.
- *Backup:* If two readers share a report, who should get it first?
- *Why it matters:* It decides when each reader sees the report.
- *Options:* Each reader's own; One for the whole account
- *Our recommendation:* Each reader's own
- *Our default:* Each reader's own time zone. (spec Q2)
- *If the answer is different:* The send hour follows the account setting instead.
- *Answer:*

## Leave the call with

- [ ] One sample report with personal data removed.
- [ ] The hours their teams start work.
- [ ] The scope of the first release.
- [ ] One real past case to use as the acceptance test.

---

To share: ask Claude Code to publish page dp_0123456789ab (`switchboard doc-pages export dp_0123456789ab --out ~/Desktop`).
