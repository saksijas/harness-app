# Research radar

This directory tracks what the wider ecosystem is actually using, so Switchboard keeps improving from outside signals and not just from its own runs. The aim is **adoption, not "best"**: projects with many stars and forks and fast growth, approaches people keep writing about, and ways of working that teams have converged on.

## How to use it

1. Copy **[radar-prompt.md](radar-prompt.md)** into any agent that can browse: Claude, Codex, or a deep-research tool. Give it one topic from the topic list, or let it do a broad sweep.
2. The agent writes one report using **[report-template.md](report-template.md)**. Save it as `reports/YYYY-MM-DD-<topic>.md`.
3. Every few reports, run the **digest** step from the prompt's last section. It merges reports into `radar.md`, a running list sorted by how strong the evidence is.
4. Anything worth acting on becomes a follow-up in `../followups/`. Follow-up 003 (self-improvement) reads this directory as one of its inputs.

The Research Scout (follow-up 032, HOW-IT-WORKS §4d) also writes here: each study's report arrives as a draft task that adds `reports/YYYY-MM-DD-<project>-study.md`, starting with a `**Source:** github.com/<owner>/<repo>` line. Keep that line in hand-written reports too: the Scout reads it to skip projects already studied and to follow them up later.

## Rules for reports

- **Cite everything:** a URL plus the date you saw it. Write numbers as "stars 41.2k (2026-10-05)", never just "popular".
- **Adoption beats opinion:** stars, forks, star growth, downloads, contributors, issues and PR activity, and who uses it in production. A single blog post is a weak signal; say so.
- **Mark uncertainty:** use "unverified", "one source" or "vendor claim". Never invent numbers.
- **Never run code** from the repos you research. Read only.
- **Keep it short:** a report is around 1–2 pages. The digest is the long view.
