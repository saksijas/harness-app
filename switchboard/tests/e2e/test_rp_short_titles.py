"""repolish Task 3: short titles (spec §7.3), served on the overview."""

# ruff: noqa: E501
import json
import os

from switchboard.core.models import short_title
from tests.e2e.m4_harness import ARTIFACTS, World

TITLES = [
    "Docs PR: fix docs drift against the code (schema 11, migration 11 upgrade note, hooks, checks)",
    "Docs PR: spec and plan for followup 010 (GitHub Issues intake, M4G)",
    "Dashboard Chat: manageable long history (day groups, fold, Latest, filter, toolbar, fresh start)",
    "Worktree/branch when creating task",
    "Plan for a fork kind of an app",
    "Cleanup task",
    "Docs PR:",
    "(wip)",
    "—",
    "",
    "Supercalifragilisticexpialidociousnessly long",
    "Añadir soporte para émojis 🎉 en los títulos de las tareas",
    "fix: the queue answers 409. Then also update the docs",
]


def test_rp_short_titles(tmp_path, monkeypatch):
    rows = [[t, short_title(t)] for t in TITLES]
    for _, s in rows:
        assert len(s) <= 28
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api(
            "POST", "/api/tasks", json={"title": TITLES[0], "repo": "app", "body": "x"}
        )
        assert r.status_code in (200, 201), r.text
        task = r.json()
        overview = w.api("GET", "/api/overview").json()
        served = [
            t["short_title"]
            for t in overview["drafts"] + overview["queue"]
            if t["id"] == task["id"]
        ]
    finally:
        w.stop()
    assert len(served) == 1
    rendered = (
        json.dumps(
            {"rows": rows, "served": served},
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )
    path = ARTIFACTS / "rp_short_titles.e2e.json"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        path.write_text(rendered)
    assert path.read_text() == rendered
