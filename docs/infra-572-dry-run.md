# INFRA-572 -- `work-graph linear-reconcile` dry-run report

This is the dry run required by INFRA-572's acceptance criteria, run with
`--no-linear` against a read-only backup of the live state database, using
the **active** config at `/Users/josystem/Work/hermes-start-lane-recovery/
config/projects.yaml` (see the "Launcher repo root" note: the old checkout
under `~/hermes-orchestrator` carries a stale `roles.yaml`). That config
defines `pr2-reboot`; it has no `pr2` entry at all.

## How it was produced

```
sqlite3 -readonly ~/.local/share/hermes-orchestrator/state.db \
  ".backup <scratch>/infra572-state.db"
cp <scratch>/infra572-state.db <scratch>/state/state.db
uv run python -c "from hermes_orchestrator.cli import main; main([
    '--repo-root', '/Users/josystem/Work/hermes-start-lane-recovery',
    '--state-dir', '<scratch>/state',
    'work-graph', 'linear-reconcile', '--project', '<project>',
    '--no-linear', '--json',
])"
```

The live db was never opened for writing; only `sqlite3 -readonly ... .backup`
touched it, and every command below ran against the throwaway copy. This
checkout's bundled migrations reach `0137`, matching the backup's own
`schema_migrations` max (`137`), so `Database.open` opened it directly --
no schema-drift workaround was needed for this run.

### Linear reads: not attempted

`--no-linear` was used for every run, so Linear was never contacted
(`get_issues` and `list_open_issues` are both provably unreached -- this is
exactly what `test_no_linear_flag_skips_linear_reads_and_still_reports_stale`
in `tests/test_graph_plan_reconcile.py` proves at the unit level). This
environment has no Linear credential (no route to the real Keychain --
`hermes-orchestrator-linear`/`default` -- and brief-common.md forbids
touching it regardless), so **`closable` and `missing` were not exercised
live in this dry run**: both report their skip reason
(`"linear issue/team reads skipped (--no-linear or unavailable)"`) rather
than real counts. Only `stale` -- graph-only, no Linear access needed --
reflects real data, and even that is `0` for both projects below at the
default 30-day threshold (see the supplement).

## `--project pr2-reboot --no-linear --json`

```json
{"project_key": "pr2-reboot", "generated_at": "2026-09-25T20:19:32.613966+00:00", "stale_days": 30, "closable": {"count": 0, "items": [], "error": "linear issue reads skipped (--no-linear or unavailable)"}, "missing": {"count": 0, "items": [], "error": "linear team reads skipped (--no-linear or unavailable)"}, "stale": {"count": 0, "items": []}}
```

## `--project agent-orchestration --no-linear --json`

```json
{"project_key": "agent-orchestration", "generated_at": "2026-09-25T20:19:37.957691+00:00", "stale_days": 30, "closable": {"count": 0, "items": [], "error": "linear issue reads skipped (--no-linear or unavailable)"}, "missing": {"count": 0, "items": [], "error": "linear team reads skipped (--no-linear or unavailable)"}, "stale": {"count": 0, "items": []}}
```

## Supplement: raw db introspection (not CLI output)

Numbers the CLI's own `stale`/`closable` counts above do not surface with
`--no-linear` (the candidate query itself is graph-only and safe to read
directly; only the Linear-side status check is skipped):

```
project_key            planned   oldest planned updated_at         closable candidates*  admitted_issues
pr2-reboot                  284   2026-09-18T22:02:30.991788+00:00                   268               93
agent-orchestration           7   2026-09-23T12:05:02.771550+00:00                     1               255
```

\* planned, issue-bound, not yet in `admitted_issues` -- the same query
`build_report`'s `closable` set reads from before checking each issue's
Linear status; NOT itself proof any of them are Done/Canceled, since
Linear was never read in this run.

Both projects' planned nodes are all newer than the default 30-day
threshold in this backup (`stale=0` for both), consistent with the CLI
output above.

## Refusal check: unconfigured project

```
$ work-graph linear-reconcile --project pr2 --no-linear --json
work-graph linear-reconcile: unknown project 'pr2'
exit code: 2
```

`pr2` is not a key in the active config (only `pr2-reboot` is); this matches
`test_unknown_project_is_refused` in `tests/test_graph_plan_reconcile.py`.

## Reviewer live run (Linear reads enabled)

Re-run by the Merger without `--no-linear`, against a fresh
`sqlite3 -readonly ... .backup` copy on 2026-09-25. The first attempt
failed the `missing` read with Linear `400 GRAPHQL_VALIDATION_FAILED`
(`$team` declared `String!` where `team.id` expects `ID`); the reviewer
fix declares it `ID!`. With that fix:

```
project              closable  missing  stale  errors
agent-orchestration         0       52      0  none
pr2-reboot                  1      560      0  none
```

The one pr2-reboot closable step is `roadmap:pr2:1all-2993` (1ALL-2993,
Done -> done). `missing` counts every open issue on the shared Linear team
with no node or admitted row in any project.
