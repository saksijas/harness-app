"""The demo world (P5a Task 6): a throwaway daemon with realistic-looking
work and no real secrets, for the UX reviewer's screenshots.

`seed_demo(state_dir)` writes a config, a database and `demo.json` (the ids
the page list needs) under `state_dir`. `python -m switchboard.improve.demo
--state DIR --port N` seeds, then serves it on 127.0.0.1:N. Nothing in it
reaches GitHub, Linear, Telegram or a model: the PR watcher and the improve
jobs are off, the only runtime is a stand-in, and the repo is a name.
"""

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from switchboard.config import PrWatchSettings, load_config
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.improve import store
from switchboard.jobs import backlog

TASKS = (
    ("Add a dark mode to the settings page", "queued", "claude"),
    ("Fix the broken link in the welcome email", "draft", "claude"),
    ("Write a short guide for new team members", "draft", "codex"),
)
FINDINGS = (
    ("copy", "The word worktree is unexplained", "Say 'a separate project copy'."),
    ("ui", "Send button is small on a phone", "Make the button easier to tap."),
)  # fmt: skip


def write_config(state_dir: Path, dashboard_dir: Path | None = None) -> Path:
    cfg = state_dir / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    (state_dir / "claude-demo").mkdir(exist_ok=True)
    settings: dict[str, Any] = {
        "db_path": str(state_dir / "demo.db"),
        "worktree_root": str(state_dir / "worktrees"),
        "tailscale_login": "me@example.com",
        "repos_file": str(cfg / "repos.yaml"),
        "orchestrator_enabled": False,
        "pr_watch": {"enabled": False},
        "improve": {"enabled": False},
    }
    if dashboard_dir is not None:
        settings["dashboard_dir"] = str(dashboard_dir)
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump(settings))
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": [{
        "alias": "claude-demo", "provider": "claude",
        "config_dir": str(state_dir / "claude-demo")}]}))  # fmt: skip
    (state_dir / "app").mkdir(exist_ok=True)
    (cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": [{
        "alias": "app", "path": str(state_dir / "app")}]}))  # fmt: skip
    return cfg


def seed_demo(state_dir: Path, *, dashboard_dir: Path | None = None) -> dict[str, str]:
    """Config, database and demo.json under `state_dir`; returns the ids
    (`task` is the one the task page is screenshotted for)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = write_config(state_dir, dashboard_dir)
    config = load_config(cfg)
    now = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)
    conn = connect(config.settings.db_path)
    try:
        core = Core(conn, lambda: now)
        ids = [
            core.create_task(title, "app", queued=state == "queued", runtime=rt).id
            for title, state, rt in TASKS
        ]
        core.start_watch(
            slug="octo/app", number=7, url="https://github.com/octo/app/pull/7",
            task_id=None, origin="manual", settings=PrWatchSettings(),
        )  # fmt: skip
        with core.tx():
            for i, (kind, title, detail) in enumerate(FINDINGS):
                store.upsert_finding_tx(
                    conn, source="ux", kind=kind, fingerprint=f"demo:{i}",
                    title=title, summary=detail, detail_md=detail,
                    evidence={}, now=now + timedelta(minutes=i),
                )  # fmt: skip
        backlog.add(core, "app", backlog.DEFAULT_PERSONA, "Tidy the README headings.")
        out = {"task": ids[0]}
        (state_dir / "demo.json").write_text(json.dumps(out))
        return out
    finally:
        conn.close()


class _NoRuntime:
    """Stands in for an agent runtime: the demo never starts a run."""

    callbacks: Any = None


def main() -> None:
    import uvicorn

    from switchboard.app import build

    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    seed_demo(args.state)
    config = load_config(args.state / "cfg")
    app, _ = build(config, {"claude": _NoRuntime()}, environ={})
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
