"""INFRA-622: operator notifications off-screen.

Every behavior test drives a real entry point: the daemon's composed tick
(``cli._daemon_operator_notify_tick`` built from ``load_settings``), the
``tools notify`` command, or ``_run_daemon``'s maintenance pass. Each uses
a disposable ``Database.open``-migrated file and a configured tmp repo;
every network boundary is a fake.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli as cli_module
from hermes_orchestrator import operator_notify
from hermes_orchestrator.cli import main
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.operator_notify import (
    ADAPTER,
    NotificationsConfig,
    NotificationsConfigError,
    load_notifications_config,
)
from hermes_orchestrator.project_decommission import remaining_work_blockers
from hermes_orchestrator.stall_surface import LEAD_IDLE_STALL_MINUTES
from hermes_orchestrator.system_winddown import remaining_work

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
GIB = 1024**3
TOKEN = "123456:FAKE-bot-token-never-real-0123456789"


class Clock:
    def __init__(self, at: datetime = NOW) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def advance(self, **delta: float) -> None:
        self.at += timedelta(**delta)


@pytest.fixture
def repo(configured_repo: tuple[Path, Path]) -> tuple[Path, Path]:
    return configured_repo


def _write_config(repo: Path, text: str) -> None:
    (repo / "config" / "notifications.yaml").write_text(text, encoding="utf-8")


@pytest.fixture
def env(repo: tuple[Path, Path]) -> Iterator[Any]:
    """A configured repo with notifications on (journal sink) and its
    migrated state database."""

    root, state_dir = repo
    _write_config(
        root,
        "enabled: true\n"
        "dashboard_url: https://harness.example.test/dashboard\n"
        "merged_projects: [demo]\n",
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")

    class Env:
        pass

    value = Env()
    value.root = root  # type: ignore[attr-defined]
    value.state_dir = state_dir  # type: ignore[attr-defined]
    value.database = database  # type: ignore[attr-defined]
    value.clock = Clock()  # type: ignore[attr-defined]
    try:
        yield value
    finally:
        database.close()


def _tick(
    env: Any,
    *,
    http_post: Any = None,
    environ: Mapping[str, str] | None = None,
) -> Callable[[], None]:
    settings = load_settings(env.root, env.state_dir)
    tick = cli_module._daemon_operator_notify_tick(
        settings,
        now=env.clock,
        http_post=http_post,
        environ=environ,
    )
    assert tick is not None
    return tick


def _journal(env: Any) -> list[dict[str, Any]]:
    path = env.state_dir / "notifications" / "sent.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _rows(env: Any) -> list[Any]:
    return env.database.execute(
        "SELECT * FROM external_effects WHERE adapter = ? ORDER BY created_at",
        (ADAPTER,),
    ).fetchall()


# -- seeds -------------------------------------------------------------------


def _decision(env: Any, decision_id: str, *, issue_id: str = "ENG-1") -> None:
    with env.database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions (decision_id, issue_id, "
            "project_key, cell_id, session_id, actor, choice, status, "
            "recorded_at, category, question) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                decision_id,
                issue_id,
                "demo",
                "cell-1",
                "session-cell-1",
                "lead",
                "confirm",
                "pending",
                (env.clock() - timedelta(minutes=1)).isoformat(),
                "coordinator_action",
                f"ship {issue_id} behind the flag?",
            ),
        )


def _resolve_decision(env: Any, decision_id: str) -> None:
    with env.database.transaction() as connection:
        connection.execute(
            "UPDATE operator_decisions SET status = 'approved' WHERE decision_id = ?",
            (decision_id,),
        )


def _ledger(env: Any, merge_sha: str, state: str) -> None:
    stamp = (env.clock() - timedelta(minutes=30)).isoformat()
    with env.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger (project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, recorded_at, updated_at, packet_json, "
            "correction_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "demo",
                merge_sha,
                "owner/demo",
                7,
                "main",
                f"candidate-{merge_sha}",
                "feature-branch",
                state,
                "circleci workflow failed" if state == "failed" else None,
                stamp,
                stamp,
                None,
                None,
            ),
        )


def _event(env: Any, event_type: str, session: str, payload: dict[str, Any]) -> None:
    with env.database.transaction() as connection:
        EventStore(env.database).append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="lead_session",
                aggregate_id=session,
                payload=payload,
                actor="lead",
                occurred_at=env.clock().isoformat(),
            ),
        )


def _stalled_seat(env: Any) -> None:
    stamp = (env.clock() - timedelta(days=1)).isoformat()
    with env.database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells (cell_id, project_key, state, "
            "session_id, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            ("cell-1", "demo", "active", "session-cell-1", stamp, stamp),
        )
    stopped = env.clock() - timedelta(minutes=LEAD_IDLE_STALL_MINUTES + 5)
    _decision(env, "decision-stall")
    with env.database.transaction() as connection:
        connection.execute(
            "UPDATE operator_decisions SET recorded_at = ? WHERE decision_id = ?",
            ((stopped - timedelta(minutes=1)).isoformat(), "decision-stall"),
        )
    with env.database.transaction() as connection:
        EventStore(env.database).append(
            connection,
            EventInput(
                event_type="lead_turn.stopped",
                aggregate_type="lead_session",
                aggregate_id="session-cell-1",
                payload={},
                actor="lead",
                occurred_at=stopped.isoformat(),
            ),
        )


def _shortfall(env: Any) -> None:
    _event(
        env,
        "lead_seat.worker_shortfall",
        "session-cell-1",
        {
            "shortfall": True,
            "project_key": "demo",
            "cell_id": "cell-1",
            "active": 0,
            "target": 3,
            "waiting": ["ENG-2", "ENG-3"],
        },
    )


def _sample(
    database: Database,
    at: datetime,
    *,
    pressure: str = "green",
    memory: int = 64 * GIB,
    disk: int = 500 * GIB,
    sample_id: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO resource_samples(sample_id, sampled_at, pressure, "
            "available_memory_bytes, total_memory_bytes, swap_used_bytes, "
            "load_one, logical_cpus, disk_json, managed_rss_bytes) "
            "VALUES (?, ?, ?, ?, ?, 0, 0.1, 8, ?, 1)",
            (
                sample_id or f"s-{at.isoformat()}",
                at.isoformat(),
                pressure,
                memory,
                128 * GIB,
                json.dumps({"/": disk}),
            ),
        )


def _memory_pressure(env: Any) -> None:
    _sample(env.database, env.clock() - timedelta(minutes=2), pressure="red", memory=1)
    _sample(env.database, env.clock() - timedelta(minutes=1), pressure="red", memory=1)


def _disk_pressure(env: Any) -> None:
    _sample(env.database, env.clock() - timedelta(minutes=1), disk=10 * GIB)


def _console_down(env: Any) -> None:
    (env.root / "config" / "jobs.yaml").write_text(
        "console:\n  command: [/bin/true]\n", encoding="utf-8"
    )
    finished = (env.clock() - timedelta(minutes=10)).isoformat()
    with env.database.transaction() as connection:
        connection.execute(
            "INSERT INTO background_jobs(name, kind, schedule, run_count, "
            "last_started_at, last_finished_at, last_outcome, "
            "consecutive_failures, updated_at) "
            "VALUES ('console', 'supervised', 'supervised', 4, ?, ?, "
            "'exited', 2, ?)",
            (finished, finished, finished),
        )


SEEDS: dict[str, tuple[Callable[[Any], None], str]] = {
    "decision_needed": (lambda env: _decision(env, "decision-1"), "Decision needed"),
    "candidate_merged": (lambda env: _ledger(env, "a" * 40, "resolved"), "Merged"),
    "integration_ci_red": (
        lambda env: _ledger(env, "b" * 40, "failed"),
        "Integration CI red",
    ),
    "seat_stalled": (_stalled_seat, "Seat stalled"),
    "worker_shortfall": (_shortfall, "Seat short of workers"),
    "dashboard_down": (_console_down, "Dashboard down"),
    "host_pressure_memory": (_memory_pressure, "host memory pressure red"),
    "host_pressure_disk": (_disk_pressure, "below the 25 GiB heavy-job floor"),
}


# -- off by default ------------------------------------------------------------


def test_absent_config_composes_nothing_and_writes_nothing(
    repo: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    root, state_dir = repo
    settings = load_settings(root, state_dir)
    assert settings.notifications == NotificationsConfig()
    assert settings.notifications_error is None
    assert cli_module._daemon_operator_notify_tick(settings) is None

    assert main(["--repo-root", str(root), "--state-dir", str(state_dir),
                 "tools", "notify", "--json"]) == 0  # fmt: skip
    assert json.loads(capsys.readouterr().out) == {"enabled": False}
    assert not (state_dir / "notifications").exists()


def test_invalid_config_is_reported_and_leaves_notifications_off(
    repo: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    root, state_dir = repo
    _write_config(root, "enabled: true\nbot_token: nope\n")
    settings = load_settings(root, state_dir)
    assert not settings.notifications.enabled
    assert "notifications.yaml" in (settings.notifications_error or "")
    assert cli_module._daemon_operator_notify_tick(settings) is None
    assert main(["--repo-root", str(root), "--state-dir", str(state_dir),
                 "tools", "notify"]) == 2  # fmt: skip
    assert "notifications config refused" in capsys.readouterr().err


@pytest.mark.parametrize(
    "document, fragment",
    [
        ("sink: {kind: telegram, chat_id: '1'}", "exactly one"),
        (
            "sink: {kind: telegram, chat_id: '1', credential_env: A, "
            "credential_file: /x}",
            "exactly one",
        ),
        ("sink: {kind: telegram, chat_id: '1', credential_env: 'no-dash'}", "name"),
        ("sink: {kind: telegram, chat_id: '1', credential_file: rel}", "absolute"),
        ("sink: {kind: telegram, chat_id: '1', token: x, credential_env: A}", "token"),
        ("dashboard_url: ftp://x", "http"),
        ("sink: {kind: journal, path: rel/sent.jsonl}", "absolute"),
        ("kinds: {not_a_kind: {enabled: false}}", "not_a_kind"),
    ],
)
def test_config_refuses_bad_shapes(
    tmp_path: Path, document: str, fragment: str
) -> None:
    (tmp_path / "notifications.yaml").write_text(document, encoding="utf-8")
    with pytest.raises(NotificationsConfigError, match=fragment):
        load_notifications_config(tmp_path)


# -- one message per kind --------------------------------------------------------


@pytest.mark.parametrize("seed", sorted(SEEDS))
def test_each_kind_produces_exactly_one_message(env: Any, seed: str) -> None:
    kind = "host_pressure" if seed.startswith("host_pressure") else seed
    make, text = SEEDS[seed]
    make(env)
    tick = _tick(env)

    tick()
    env.clock.advance(hours=2)
    tick()  # the same evidence again: nothing new
    env.clock.advance(hours=2)
    tick()

    lines = [line for line in _journal(env) if line["kind"] == kind]
    assert len(lines) == 1, _journal(env)
    [line] = lines
    assert text in line["text"]
    assert line["text"].startswith("Harness: ")
    assert line["link"].startswith("https://harness.example.test/dashboard")
    assert line["text"].endswith(f"Dashboard: {line['link']}")
    [row] = [row for row in _rows(env) if row["operation"] == kind]
    response = json.loads(row["response_json"])
    assert row["state"] == "completed"
    assert response["outcome"] == "sent"
    assert response["send_id"] == line["send_id"]


def test_decision_message_deep_links_its_task(env: Any) -> None:
    _decision(env, "decision-1", issue_id="ENG-9")
    _tick(env)()
    [line] = _journal(env)
    assert line["link"] == "https://harness.example.test/dashboard/tasks/demo/ENG-9"
    assert "ship ENG-9 behind the flag?" in line["text"]


def test_daemon_down_is_reported_only_by_the_outside_pass(
    repo: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """``tools notify`` (run by a scheduler outside the daemon) reports a
    stale daemon tick; the daemon's own pass never does."""

    root, state_dir = repo
    _write_config(root, "enabled: true\n")
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        _sample(database, datetime.now(UTC) - timedelta(hours=1))
        settings = load_settings(root, state_dir)
        tick = cli_module._daemon_operator_notify_tick(settings)
        assert tick is not None
        tick()
        assert not (state_dir / "notifications" / "sent.jsonl").exists()
    finally:
        database.close()

    base = ["--repo-root", str(root), "--state-dir", str(state_dir)]
    assert main([*base, "tools", "notify", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["sent"] == ["daemon_down"]
    assert main([*base, "tools", "notify", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == []
    lines = (state_dir / "notifications" / "sent.jsonl").read_text().splitlines()
    [line] = [json.loads(line) for line in lines]
    assert line["kind"] == "daemon_down"
    assert "daemon has not completed a tick" in line["text"]
    assert line["link"] == "http://127.0.0.1:8787/dashboard"


def test_daemon_down_is_quiet_while_the_system_is_wound_down(
    repo: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    root, state_dir = repo
    _write_config(root, "enabled: true\n")
    state_dir.mkdir(parents=True, exist_ok=True)
    database = Database.open(state_dir / "state.db")
    try:
        _sample(database, datetime.now(UTC) - timedelta(hours=1))
        from hermes_orchestrator.system_winddown import request_wind_down

        request_wind_down(
            database, events=EventStore(database), actor="operator", reason="test"
        )
    finally:
        database.close()
    base = ["--repo-root", str(root), "--state-dir", str(state_dir)]
    assert main([*base, "tools", "notify", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["sent"] == []


# -- dedup, rate limit, clearing ----------------------------------------------


def test_a_duplicate_is_suppressed(env: Any) -> None:
    _decision(env, "decision-1")
    tick = _tick(env)
    tick()
    # A fresh composition (a daemon restart) sees the same decision.
    env.clock.advance(hours=1)
    _tick(env)()
    env.clock.advance(hours=1)
    tick()
    assert len(_journal(env)) == 1
    assert len(_rows(env)) == 1


def test_the_rate_limit_defers_and_coalesces_without_dropping(env: Any) -> None:
    _decision(env, "decision-1", issue_id="ENG-1")
    tick = _tick(env)
    tick()
    assert len(_journal(env)) == 1

    env.clock.advance(seconds=61)
    _decision(env, "decision-2", issue_id="ENG-2")
    _decision(env, "decision-3", issue_id="ENG-3")
    tick()
    assert len(_journal(env)) == 1  # inside the 300 s window
    pending = [row for row in _rows(env) if row["state"] == "pending"]
    assert len(pending) == 2

    env.clock.advance(seconds=240)  # 301 s after the first send
    tick()
    journal = _journal(env)
    assert len(journal) == 2
    second = journal[1]["text"]
    assert second.startswith("Harness: Decision needed (2)")
    assert "ENG-2" in second and "ENG-3" in second
    # Two notices, one message: the link is the dashboard, not a task.
    assert journal[1]["link"] == "https://harness.example.test/dashboard"
    assert all(row["state"] == "completed" for row in _rows(env))


def test_the_window_is_per_kind_and_configurable(env: Any) -> None:
    _write_config(
        env.root,
        "enabled: true\ndashboard_url: https://harness.example.test/dashboard\n"
        "kinds:\n  decision_needed: {window_seconds: 0}\n"
        "  integration_ci_red: {enabled: false}\n",
    )
    _decision(env, "decision-1")
    _ledger(env, "b" * 40, "failed")
    tick = _tick(env)
    tick()
    env.clock.advance(seconds=61)
    _decision(env, "decision-2")
    tick()
    assert [line["kind"] for line in _journal(env)] == ["decision_needed"] * 2


def test_a_condition_gone_before_its_window_opens_is_not_sent_late(env: Any) -> None:
    _decision(env, "decision-1")
    tick = _tick(env)
    tick()
    env.clock.advance(seconds=61)
    _decision(env, "decision-2")
    tick()  # deferred by the window
    _resolve_decision(env, "decision-2")
    env.clock.advance(seconds=61)
    tick()  # the source no longer has it: cleared
    env.clock.advance(hours=1)
    tick()
    assert len(_journal(env)) == 1
    outcomes = sorted(json.loads(row["response_json"])["outcome"] for row in _rows(env))
    assert outcomes == ["cleared", "sent"]


def test_a_failing_source_does_not_clear_its_pending_notices(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _decision(env, "decision-1")
    tick = _tick(env)
    tick()
    env.clock.advance(seconds=61)
    _decision(env, "decision-2")
    tick()  # decision-2 pending behind the window

    def broken(reader: Any, ctx: Any) -> list[Any]:
        raise RuntimeError("source unavailable")

    monkeypatch.setitem(operator_notify.COLLECTORS, "decision_needed", broken)
    env.clock.advance(seconds=300)
    tick()
    assert "source unavailable" in capsys.readouterr().err
    # Not cleared: still delivered once the window opened.
    assert len(_journal(env)) == 2


# -- crash, replay and competition ------------------------------------------------


class _Crash(BaseException):
    """A process death: nothing in the notifier catches it."""


def test_a_crash_between_record_and_send_sends_once(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _decision(env, "decision-1")
    original = operator_notify.OperatorNotifier._drain

    def crash(self: Any, now: datetime, report: Any) -> None:
        raise _Crash

    monkeypatch.setattr(operator_notify.OperatorNotifier, "_drain", crash)
    with pytest.raises(_Crash):
        _tick(env)()
    [row] = _rows(env)
    assert row["state"] == "pending" and row["claim_owner"] is None
    assert _journal(env) == []

    monkeypatch.setattr(operator_notify.OperatorNotifier, "_drain", original)
    env.clock.advance(seconds=61)
    tick = _tick(env)
    tick()
    env.clock.advance(hours=1)
    tick()
    assert len(_journal(env)) == 1


@pytest.mark.parametrize("delivered_before_crash", [False, True])
def test_a_crash_after_the_claim_resends_the_same_batch_once(
    env: Any, monkeypatch: pytest.MonkeyPatch, delivered_before_crash: bool
) -> None:
    _decision(env, "decision-1")
    original = operator_notify.JournalSink.deliver

    def crash(self: Any, message: Any) -> None:
        if delivered_before_crash:
            original(self, message)
        raise _Crash

    monkeypatch.setattr(operator_notify.JournalSink, "deliver", crash)
    with pytest.raises(_Crash):
        _tick(env)()
    [row] = _rows(env)
    owner = row["claim_owner"]
    assert row["state"] == "pending" and owner.startswith("send:")
    monkeypatch.setattr(operator_notify.JournalSink, "deliver", original)

    # Restarted inside the claim's lifetime: nothing is sent twice.
    env.clock.advance(seconds=61)
    tick = _tick(env)
    tick()
    assert len(_journal(env)) == (1 if delivered_before_crash else 0)

    # Past it: THAT batch goes out under its own send id, exactly once.
    env.clock.advance(seconds=300)
    tick()
    env.clock.advance(hours=1)
    tick()
    [line] = _journal(env)
    assert line["send_id"] == owner.removeprefix("send:")
    [row] = _rows(env)
    assert row["state"] == "completed" and row["claim_owner"] is None


def test_a_competing_pass_never_sends_a_claimed_batch(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _decision(env, "decision-1")
    competitor = _tick(env)
    original = operator_notify.JournalSink.deliver
    ran: list[bool] = []

    def deliver_while_competing(self: Any, message: Any) -> None:
        if not ran:
            ran.append(True)
            competitor()  # the other pass runs mid-send
        original(self, message)

    monkeypatch.setattr(operator_notify.JournalSink, "deliver", deliver_while_competing)
    _tick(env)()
    assert ran == [True]
    assert len(_journal(env)) == 1


# -- the Telegram transport and the credential ----------------------------------


class _FakeTelegram:
    def __init__(self, replies: list[tuple[int, dict[str, Any]] | Exception]) -> None:
        self.replies = replies
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(
        self, url: str, body: bytes, headers: Mapping[str, str]
    ) -> tuple[int, bytes]:
        self.calls.append((url, json.loads(body)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, payload = reply
        return status, json.dumps(payload).encode()


def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"subprocess started: {args!r}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)


def test_telegram_sends_through_the_boundary_and_never_leaks_the_token(
    env: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _no_subprocess(monkeypatch)
    _write_config(
        env.root,
        "enabled: true\ndashboard_url: https://harness.example.test/dashboard\n"
        "sink:\n  kind: telegram\n  chat_id: '4242'\n"
        "  credential_env: HARNESS_TEST_TELEGRAM\n",
    )
    config_text = (env.root / "config" / "notifications.yaml").read_text()
    assert TOKEN not in config_text
    fake = _FakeTelegram(
        [
            OSError(f"connect failed for https://api.telegram.org/bot{TOKEN}/x"),
            (401, {"ok": False, "description": f"Unauthorized {TOKEN}"}),
            (200, {"ok": True}),
        ]
    )
    environ = {"HARNESS_TEST_TELEGRAM": TOKEN}
    _decision(env, "decision-1")
    tick = _tick(env, http_post=fake, environ=environ)

    tick()  # transport error
    [row] = _rows(env)
    first = json.loads(row["response_json"])
    assert row["state"] == "pending" and first["attempts"] == 1
    assert "[redacted]" in first["last_error"]

    env.clock.advance(seconds=61)
    tick()  # HTTP 401; the next attempt backs off 120 s
    assert len(fake.calls) == 2
    env.clock.advance(seconds=61)
    tick()  # still backing off: no call
    assert len(fake.calls) == 2
    env.clock.advance(seconds=60)
    tick()  # delivered
    assert len(fake.calls) == 3
    url, body = fake.calls[-1]
    assert url == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert body["chat_id"] == "4242"
    assert (
        "Dashboard: https://harness.example.test/dashboard/tasks/demo/ENG-1"
        in (body["text"])
    )
    [row] = _rows(env)
    assert json.loads(row["response_json"])["outcome"] == "sent"

    captured = capsys.readouterr()
    everything = "\n".join(
        [
            captured.out,
            captured.err,
            caplog.text,
            json.dumps([dict(row) for row in _rows(env)]),
            json.dumps(
                [
                    dict(row)
                    for row in env.database.execute("SELECT * FROM events").fetchall()
                ]
            ),
        ]
    )
    assert "send failed" in captured.err
    assert TOKEN not in everything
    assert not (env.state_dir / "notifications").exists()


def test_a_missing_credential_is_a_retried_failure_not_a_crash(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_subprocess(monkeypatch)
    secret_file = env.root / "telegram-token"
    _write_config(
        env.root,
        "enabled: true\nsink:\n  kind: telegram\n  chat_id: '4242'\n"
        f"  credential_file: {secret_file}\n",
    )
    fake = _FakeTelegram([(200, {"ok": True})])
    _decision(env, "decision-1")
    tick = _tick(env, http_post=fake, environ={})
    tick()
    assert fake.calls == []
    [row] = _rows(env)
    assert "unreadable" in json.loads(row["response_json"])["last_error"]

    secret_file.write_text(TOKEN + "\n", encoding="utf-8")
    env.clock.advance(seconds=61)
    tick()
    assert len(fake.calls) == 1
    assert TOKEN not in capsys.readouterr().err


# -- composition and gates ---------------------------------------------------------


def test_the_daemon_maintenance_pass_calls_the_notify_tick_off_the_loop() -> None:
    """A send can block for seconds; the maintenance pass awaits the
    tick in a worker thread so the event loop keeps running."""

    calls: list[int] = []

    class _Service:
        def start(self) -> object:
            return None

        def tick(self) -> object:
            return None

    asyncio.run(
        cli_module._run_daemon(
            _Service(),  # type: ignore[arg-type]
            once=True,
            interval=1,
            operator_notify_tick=lambda: calls.append(threading.get_ident()),
        )
    )
    assert calls
    assert threading.get_ident() not in calls


def test_the_daemon_tick_self_throttles(env: Any) -> None:
    tick = _tick(env)
    tick()
    _decision(env, "decision-1")
    env.clock.advance(seconds=30)
    tick()
    assert _journal(env) == []
    env.clock.advance(seconds=31)
    tick()
    assert len(_journal(env)) == 1


def test_a_pending_notice_never_holds_wind_down_or_decommission(env: Any) -> None:
    _decision(env, "decision-1")
    with env.database.transaction() as connection:
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, target, "
            "state, request_json, created_at, updated_at) VALUES "
            "('operator_notify:x:1', ?, 'decision_needed', 'demo/ENG-1', "
            "'pending', '{\"subject\": \"demo/ENG-1\"}', ?, ?)",
            (ADAPTER, NOW.isoformat(), NOW.isoformat()),
        )
    with env.database.transaction() as connection:
        items = remaining_work(connection)
        blockers = remaining_work_blockers(
            connection, project_key="demo", live_sessions=(), live_cells=()
        )
    assert not [item for item in items if item.kind == "external_effect"]
    assert not [b for b in blockers if b.kind == "external_effect"]


# -- pre-submit critique regressions ---------------------------------------------


def _set_console(env: Any, **columns: Any) -> None:
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with env.database.transaction() as connection:
        connection.execute(
            f"UPDATE background_jobs SET {assignments} WHERE name = 'console'",
            tuple(columns.values()),
        )


def test_a_condition_back_after_it_was_cleared_is_sent_once(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recorded, the send fails, the condition goes (cleared), then the
    same condition returns: the cleared row is due again and goes out
    exactly once when the transport works."""

    _console_down(env)
    original = operator_notify.JournalSink.deliver
    transport = {"down": True}

    def flaky(self: Any, message: Any) -> None:
        if transport["down"]:
            raise operator_notify.NotifySendError("transport down")
        original(self, message)

    monkeypatch.setattr(operator_notify.JournalSink, "deliver", flaky)
    tick = _tick(env)
    tick()
    [row] = _rows(env)
    assert row["state"] == "pending"
    assert json.loads(row["response_json"])["attempts"] == 1

    _set_console(env, last_outcome="running")
    env.clock.advance(seconds=61)
    tick()
    [row] = _rows(env)
    assert row["state"] == "completed"
    assert json.loads(row["response_json"])["outcome"] == "cleared"

    # Down again inside the same failure run: the same effect id.
    _set_console(
        env,
        last_outcome="exited",
        run_count=5,
        consecutive_failures=3,
        last_finished_at=(env.clock() - timedelta(minutes=5)).isoformat(),
    )
    transport["down"] = False
    env.clock.advance(seconds=61)
    tick()
    env.clock.advance(hours=2)
    tick()
    [line] = _journal(env)
    assert line["kind"] == "dashboard_down"
    [row] = _rows(env)
    response = json.loads(row["response_json"])
    assert row["state"] == "completed" and response["outcome"] == "sent"
    assert response["send_id"] == line["send_id"]


@pytest.mark.parametrize("interleave", ["competitor_mid_send", "both_see_expired"])
def test_two_passes_recovering_one_expired_claim_deliver_once(
    env: Any, monkeypatch: pytest.MonkeyPatch, interleave: str
) -> None:
    _decision(env, "decision-1")
    original = operator_notify.JournalSink.deliver

    def crash(self: Any, message: Any) -> None:
        raise _Crash

    monkeypatch.setattr(operator_notify.JournalSink, "deliver", crash)
    with pytest.raises(_Crash):
        _tick(env)()
    [row] = _rows(env)
    owner = row["claim_owner"]
    env.clock.advance(seconds=400)  # the claim (300 s) has expired

    first, second = _tick(env), _tick(env)
    deliveries: list[str] = []
    competed: list[bool] = []

    def counting(self: Any, message: Any) -> None:
        deliveries.append(message.send_id)
        if interleave == "competitor_mid_send" and not competed:
            competed.append(True)
            second()  # the other pass runs while this one is mid-send
        original(self, message)

    monkeypatch.setattr(operator_notify.JournalSink, "deliver", counting)
    if interleave == "both_see_expired":
        expired = operator_notify.OperatorNotifier._expired_claims

        def seen_then_compete(self: Any, now: datetime) -> list[str]:
            owners = expired(self, now)
            if not competed:
                competed.append(True)
                second()  # it saw the same expired claim, and goes first
            return owners

        monkeypatch.setattr(
            operator_notify.OperatorNotifier, "_expired_claims", seen_then_compete
        )
    first()
    assert competed == [True]
    # Counted at the sink boundary: the journal's own send-id dedup would
    # hide a second HTTP-style delivery.
    assert deliveries == [owner.removeprefix("send:")]
    [row] = _rows(env)
    assert row["state"] == "completed" and row["claim_owner"] is None


def _disable_decisions(env: Any) -> None:
    _write_config(
        env.root,
        "enabled: true\ndashboard_url: https://harness.example.test/dashboard\n"
        "kinds:\n  decision_needed: {enabled: false}\n",
    )


def test_a_disabled_kind_clears_its_pending_notices_and_sends_nothing(
    env: Any,
) -> None:
    _decision(env, "decision-1")
    _tick(env)()
    env.clock.advance(seconds=61)
    _decision(env, "decision-2")
    _tick(env)()  # deferred by the 300 s window
    assert len(_journal(env)) == 1

    _disable_decisions(env)
    env.clock.advance(hours=1)
    _tick(env)()
    env.clock.advance(hours=1)
    _tick(env)()
    assert len(_journal(env)) == 1
    outcomes = sorted(json.loads(row["response_json"])["outcome"] for row in _rows(env))
    assert outcomes == ["cleared", "sent"]


def test_a_disabled_kind_does_not_resend_an_expired_claim(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _decision(env, "decision-1")
    original = operator_notify.JournalSink.deliver

    def crash(self: Any, message: Any) -> None:
        raise _Crash

    monkeypatch.setattr(operator_notify.JournalSink, "deliver", crash)
    with pytest.raises(_Crash):
        _tick(env)()
    monkeypatch.setattr(operator_notify.JournalSink, "deliver", original)

    _disable_decisions(env)
    env.clock.advance(seconds=400)
    _tick(env)()
    assert _journal(env) == []
    [row] = _rows(env)
    assert row["state"] == "completed" and row["claim_owner"] is None
    assert json.loads(row["response_json"])["outcome"] == "cleared"


def test_a_malformed_token_never_reaches_a_url_or_a_log(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A token with an embedded newline flattens to a different string,
    so scrubbing it would miss; it is refused by shape before any URL is
    built, with a fixed error that quotes nothing."""

    _no_subprocess(monkeypatch)
    _write_config(
        env.root,
        "enabled: true\nsink:\n  kind: telegram\n  chat_id: '4242'\n"
        "  credential_env: HARNESS_TEST_TELEGRAM\n",
    )
    head, tail = "123456:FAKEheadNeverLogged", "FAKEtailNeverLogged"
    fake = _FakeTelegram([(200, {"ok": True})])
    _decision(env, "decision-1")
    tick = _tick(
        env, http_post=fake, environ={"HARNESS_TEST_TELEGRAM": f"{head}\n{tail}"}
    )
    tick()
    assert fake.calls == []
    [row] = _rows(env)
    last_error = json.loads(row["response_json"])["last_error"]
    assert "not a bot token" in last_error
    err = capsys.readouterr().err
    assert "send failed" in err
    for piece in (head, tail, "FAKEhead", "FAKEtail"):
        assert piece not in last_error and piece not in err


def test_dashboard_down_reads_only_the_console_row(env: Any) -> None:
    _console_down(env)
    finished = (env.clock() - timedelta(minutes=10)).isoformat()
    with env.database.transaction() as connection:
        connection.execute(
            "UPDATE background_jobs SET last_outcome = 'running' WHERE name = 'console'"
        )
        connection.execute(
            "INSERT INTO background_jobs(name, kind, schedule, run_count, "
            "last_started_at, last_finished_at, last_outcome, "
            "consecutive_failures, updated_at) "
            "VALUES ('other', 'supervised', 'supervised', 3, ?, ?, "
            "'exited', 3, ?)",
            (finished, finished, finished),
        )
    _tick(env)()
    assert _journal(env) == []
    assert _rows(env) == []
