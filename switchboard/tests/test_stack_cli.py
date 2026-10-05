"""M4b Task 14: `switchboard stack-review add|list|export`, driven through
`cli.main([...])` with a temp config dir (like test_cli.py), against a real
database and a real git repo. `list` and `export` of a started review run
against `stack_world` (M4's world: a real engine holding the same database
open, a real stack reviewed through the engine).

Failure modes, written down before the code:
(1) `add` with a wrong-repo URL, a duplicate, too many URLs, an unknown
    persona name or a persona of the wrong role exits 0, or exits 2 without
    the fix line, or writes a review, task or workflow row anyway;
(2) `add` contacts GitHub: runs `gh`, or runs git `fetch`/`ls-remote`/`push`
    (asserted with a PATH that has no `gh` and a git shim that logs argv);
(3) `add` fails against a database another process holds open (the daemon:
    WAL, as `task add`);
(4) `add` starts the review (a snapshot, an admitted workflow, a step)
    instead of leaving a draft for the dashboard or chat;
(5) `export` of an unknown review or snapshot, or of a PR the snapshot
    does not hold, exits 0 or prints a traceback; a draft does not print
    "Not started yet.";
(6) `export` hides the freshness it used: it must say freshness is as last
    recorded, when it was checked, and that the CLI did not contact GitHub;
    `--out` writes something other than what stdout would print;
(7) `list` on an empty database prints anything or exits non-zero; a
    started review's line has the wrong status, freshness or finding counts
    (notes counted as findings, Critical miscounted);
(8) untrusted text (PR titles, refusal echoes of operator input) reaches the
    terminal with control or bidi characters (an ANSI escape, U+202E).
"""

import shutil
import sqlite3
from pathlib import Path

import pytest
import yaml

from switchboard.cli import main
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.workflow import records as rec
from switchboard.workflow.stack import records as srec
from tests import workflow_fixtures
from tests.test_stack_kind import pr_packet, run_all
from tests.test_worktrees import git, make_repo

world = workflow_fixtures.world
stack_world = workflow_fixtures.stack_world

URLS = [f"https://github.com/octo/app/pull/{n}" for n in (11, 12, 13)]
BAD_CHARS = ("\x1b", "‮", "⁦", "\x07", "\r")


def write_config(tmp_path: Path, *, db_path: Path, repo_path: Path) -> Path:
    d = tmp_path / "cfg"
    d.mkdir()
    (d / "switchboard.yaml").write_text(
        yaml.safe_dump(
            {
                "db_path": str(db_path),
                "worktree_root": str(tmp_path / "wt-cli"),
                "tailscale_login": "me@example.com",
                "web_base_url": "https://sb.example.ts.net/",
            }
        )
    )
    (d / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "alias": "claude-a",
                        "provider": "claude",
                        "config_dir": str(tmp_path / "ca-cli"),
                    }
                ]
            }
        )
    )
    (d / "repos.yaml").write_text(
        yaml.safe_dump(
            {"repos": [{"alias": "app", "path": str(repo_path), "github": "octo/app"}]}
        )
    )
    return d  # fmt: skip


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """A config dir, a repo whose origin is GitHub (never reachable here), and
    a PATH holding only a logging `git` shim: no `gh` at all."""
    repo = make_repo(tmp_path / "repo")
    git("remote", "add", "origin", "https://github.com/octo/app.git", cwd=repo.path)
    # Any fetch would fail at once, never reach the network.
    git("config", "url.file:///nonexistent/.insteadOf", "https://github.com/",
        cwd=repo.path)  # fmt: skip
    real_git = shutil.which("git")
    shim = tmp_path / "bin"
    shim.mkdir()
    log = tmp_path / "git.log"
    (shim / "git").write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexec "{real_git}" "$@"\n'
    )
    (shim / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(shim))
    cfg = write_config(tmp_path, db_path=tmp_path / "sb.db", repo_path=repo.path)
    return cfg, tmp_path / "sb.db", log


def counts(db: Path) -> dict[str, int]:
    conn = connect(db)
    return {
        t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        for t in ("stack_reviews", "tasks", "workflows", "stack_snapshots")
    }


def clean(text: str) -> None:
    for ch in BAD_CHARS:
        assert ch not in text, (ch, text)


# --- add ---------------------------------------------------------------------------


def test_add_creates_a_draft_without_network(cli_env, capsys):
    cfg, db, log = cli_env
    assert main(["stack-review", "add", *URLS, "--config", str(cfg)]) == 0
    out = capsys.readouterr().out.splitlines()
    rid = out[0].split()[3]
    assert rid.startswith("sr_")
    assert out[0] == f"created stack review {rid} (draft): octo/app #11, #12, #13"
    assert out[1] == f"start it: https://sb.example.ts.net/app/stack-reviews/{rid}"
    # (4) a draft only: no snapshot, the workflow not admitted, no step.
    core = Core(connect(db))
    rv = srec.get_review(core, rid)
    assert rv.created_by == "operator" and rv.created_via == "cli"
    assert rv.draft_task_id is not None
    wf = rec.workflow_for_task(core, rv.draft_task_id)
    assert wf.status == "draft" and rec.steps_of(core, wf.id) == []
    assert srec.latest_snapshot(core, rid) is None
    assert counts(db)["stack_snapshots"] == 0
    # (2) no gh on PATH, and git never talked to a remote.
    calls = log.read_text().splitlines()
    assert any("config" in c.split() for c in calls)  # the shim did see git
    for c in calls:
        assert not any(w in c.split() for w in ("fetch", "ls-remote", "push", "pull"))


def test_add_with_named_personas_and_repo_alias(cli_env, capsys):
    cfg, db, _ = cli_env
    assert main(["stack-review", "add", URLS[0], URLS[1], "--repo", "app",
                 "--persona-pr", "stack reviewer", "--persona-stack",
                 "STACK REVIEWER", "--config", str(cfg)]) == 0  # fmt: skip
    rid = capsys.readouterr().out.split()[3]
    core = Core(connect(db))
    rv = srec.get_review(core, rid)
    names = {p: core.conn.execute("SELECT name FROM personas WHERE id = ?",
                                  (i,)).fetchone()[0]
             for p, i in rv.personas.items()}  # fmt: skip
    assert names == {"pr": "Stack Reviewer", "stack": "Stack Reviewer"}


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["https://github.com/octo/other/pull/1"], "not a registered repository"),
        ([URLS[0], URLS[0]], "listed twice"),
        ([f"https://github.com/octo/app/pull/{n}" for n in range(1, 10)], "8"),
        ([*URLS, "--persona-pr", "Nobody"], "unknown persona: Nobody"),
        ([*URLS, "--persona-stack", "Builder"], "role"),
        ([*URLS, "--repo", "nope"], "nope"),
        (["not a url‮\x1b[31m"], ""),
    ],
)
def test_add_refusals_exit_2_with_a_fix_and_write_nothing(cli_env, capsys, args,
                                                          reason):  # fmt: skip
    cfg, db, _ = cli_env
    before = counts(db) if db.exists() else None
    assert main(["stack-review", "add", *args, "--config", str(cfg)]) == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    lines = cap.err.splitlines()
    assert lines[0].startswith("error: ") and reason in lines[0], cap.err
    assert any(line.startswith("fix: ") for line in lines), cap.err
    clean(cap.err)
    after = counts(db)
    assert after["stack_reviews"] == 0 and after["tasks"] == 0
    assert after["workflows"] == 0
    if before is not None:
        assert after == before


def test_add_wrong_order_hint_is_not_needed_for_drafts(cli_env, capsys):
    # Order is checked when the draft starts (it needs GitHub); a draft keeps
    # the operator's order as given.
    cfg, _, _ = cli_env
    assert main(["stack-review", "add", URLS[2], URLS[0], "--config", str(cfg)]) == 0
    assert "#13, #11" in capsys.readouterr().out


# --- list / export over a database the engine holds open --------------------------


@pytest.fixture
async def started(stack_world, tmp_path):
    """A finished review of #11, #12 (#12 with one Critical packet) in a database the
    in-process engine keeps open, plus a CLI config dir on it."""
    sw = stack_world
    a = sw.admit(prs=(11, 12))  # #13 carries agent config (a gate first)
    await sw.w.advance(a.wf_id)
    await run_all(sw, a, first=a.first_step_id,
                  packets={"pr12": [pr_packet(sw, 12)]})  # fmt: skip
    cfg = write_config(
        tmp_path, db_path=sw.w.config.settings.db_path, repo_path=sw.w.repo.path
    )
    return sw, a, cfg


async def test_list_and_export_with_the_daemon_holding_the_db(started, capsys):
    sw, a, cfg = started
    core = sw.core
    assert rec.get_workflow(core, a.wf_id).status == "completed"
    # (8) an adversarial PR title in the stored snapshot.
    core.conn.execute(
        "UPDATE stack_snapshot_prs SET title = ? WHERE snapshot_id = ? AND number = 12",
        ("Lock ‮evil\x1b[2J title\r", a.snapshot_id),
    )
    assert main(["stack-review", "list", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    ss = srec.get_snapshot(core, a.snapshot_id)
    assert out == (
        f"{a.review_id}  octo/app  #11 #12  completed  {ss.freshness}  "
        "1 findings (1 critical)\n"
    )
    # export: rows only; freshness as last recorded, said so.
    assert main(["stack-review", "export", a.review_id, "--config", str(cfg)]) == 0
    md = capsys.readouterr().out
    assert md.startswith("## Switchboard stack review: ")
    assert "The lock leaks." in md
    clean(md)
    checked = ss.checked_at or "never"
    assert md.rstrip("\n").splitlines()[-1] == (
        f"_Freshness as last recorded: {ss.freshness} (checked {checked}). "
        "Exported by the CLI, which does not contact GitHub._"
    )
    before = list(sw.gh_calls())
    # --pr and --snapshot narrow; --out writes the same text to a file.
    out_file = cfg.parent / "export.md"
    assert main(["stack-review", "export", a.review_id, "--snapshot",
                 a.snapshot_id, "--pr", "12", "--out", str(out_file),
                 "--config", str(cfg)]) == 0  # fmt: skip
    assert capsys.readouterr().out == ""
    pr_md = out_file.read_text()
    assert "The lock leaks." in pr_md and "### Cross-stack" not in pr_md
    assert "### PR [#12]" in pr_md and "### PR [#11]" not in pr_md
    assert "### PR [#11]" in md
    clean(pr_md)
    assert sw.gh_calls() == before  # the CLI never called gh


@pytest.mark.parametrize(
    "extra",
    [
        ["sr_nope"],
        ["{rid}", "--snapshot", "ss_000000000000"],
        ["{rid}", "--pr", "99"],
    ],
)
async def test_export_unknown_exits_2(started, capsys, extra):
    _, a, cfg = started
    args = [x.format(rid=a.review_id) for x in extra]
    assert main(["stack-review", "export", *args, "--config", str(cfg)]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err.startswith("error: ")
    assert "Traceback" not in cap.err


def test_export_of_a_draft_says_not_started(cli_env, capsys):
    cfg, _, _ = cli_env
    assert main(["stack-review", "add", *URLS, "--config", str(cfg)]) == 0
    rid = capsys.readouterr().out.split()[3]
    assert main(["stack-review", "export", rid, "--config", str(cfg)]) == 0
    md = capsys.readouterr().out
    assert "Not started yet." in md and "Freshness" not in md
    assert main(["stack-review", "list", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out == (
        f"{rid}  octo/app  #11 #12 #13  draft  -  0 findings (0 critical)\n"
    )


def test_list_on_an_empty_database_prints_nothing(cli_env, capsys):
    cfg, _, _ = cli_env
    assert main(["stack-review", "list", "--config", str(cfg)]) == 0
    assert capsys.readouterr().out == ""


async def test_add_while_the_engine_holds_the_db(started, capsys):
    # (3) the daemon (here: the in-process engine's Core) has the database
    # open; the CLI's draft lands next to the started review (WAL).
    sw, a, cfg = started
    assert main(["stack-review", "add", URLS[0], URLS[1], "--config", str(cfg)]) == 0
    rid = capsys.readouterr().out.split()[3]
    assert {r.id for r in srec.reviews_page(sw.core)} == {rid, a.review_id}
    assert srec.get_review(sw.core, rid).draft_task_id is not None
    assert main(["stack-review", "list", "--config", str(cfg)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith(f"{rid}  octo/app  #11 #12  draft  -  0 findings")


def test_a_held_write_lock_is_one_line_not_a_traceback(cli_env, capsys):
    cfg, db, _ = cli_env
    Core(connect(db))
    other = sqlite3.connect(str(db), timeout=0)
    other.execute("BEGIN IMMEDIATE")
    try:
        rc = main(["stack-review", "add", *URLS, "--config", str(cfg)])
    finally:
        other.execute("ROLLBACK")
        other.close()
    cap = capsys.readouterr()
    assert rc == 2 and "Traceback" not in cap.err
    assert cap.err.startswith("error: cannot use the database")
    assert counts(db)["stack_reviews"] == 0
