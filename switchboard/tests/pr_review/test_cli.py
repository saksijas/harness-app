"""``switchboard pr-review`` (077 Task 10): run, list, show, usage, learn and
doctor.

Ways it could fail, written down first:
1. ``run --dry-run`` posts to GitHub, or a daemon worker takes the request;
2. ``run`` without ``--dry-run`` posts with another event than the service
   would, or twice;
3. ``show`` hides the body or which account ran each call;
4. doctor says OK with a Slack token missing, or hides which Claude account
   has no review token;
5. doctor's sandbox probe passes when the home file is readable;
6. the live probe passes when the canary came back;
7. a real CLI or the Keychain is touched by a test.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.config import Config
from switchboard.core.service import Core
from switchboard.pr_review import cli
from switchboard.pr_review.config import PrReviewConfig, SecretRef
from switchboard.pr_review.doctor import run_doctor
from switchboard.pr_review.github import GhGitHub
from switchboard.pr_review.secrets import SecretMissing
from switchboard.pr_review.sessions import SessionOutput, Usage
from switchboard.pr_review.store import PrReviewStore
from tests.pr_review.test_learning import seed
from tests.pr_review.test_service import REPO, FakeGh, FakeReview, ready

YAML = f"""\
enabled: true
repos: [{REPO}]
slack:
  channels: [C0REVIEW]
  requesters: ["*"]
"""


def parse(config_dir: Path, *argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers(dest="command"))
    return parser.parse_args(["pr-review", *argv, "--config", str(config_dir)])


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    path = tmp_path / "cfg"
    path.mkdir()
    (path / "pr-review.yaml").write_text(YAML)
    return path


def _no_sessions(role: str) -> Any:
    raise AssertionError("no model session may be built in this test")


def do_run(
    config_dir: Path,
    core: Core,
    config: Config,
    gh: FakeGh,
    review: FakeReview,
    *argv: str,
) -> int:
    args = parse(config_dir, "run", f"{REPO}#7", *argv)
    return cli.run(
        args,
        config,
        core=core,
        github=GhGitHub(gh, sleep=lambda _s: None),
        review=review,
        sessions=lambda profile: _no_sessions,
    )


def test_run_dry_run_posts_nothing(
    config_dir: Path,
    core: Core,
    config: Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh, review = FakeGh(), FakeReview(ready)
    code = do_run(config_dir, core, config, gh, review, "--dry-run", "--json")
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert gh.posts == [] and gh.reviews == []
    assert out["state"] == "dry_run"
    store = PrReviewStore(core)
    (row,) = store.list_requests(state=None, limit=5)
    assert row["state"] == "dry_run" and row["source"] == "cli"
    (run,) = store.runs_for(row["request_id"])
    assert run["outcome"] == "dry_run" and "review in body" in run["body_markdown"]
    assert store.pending_effects() == []
    assert review.calls[0]["force"] is False and review.calls[0]["scope"] == "auto"
    assert review.calls[0]["replay"] is False


def test_run_replay_is_a_full_forced_dry_run(
    config_dir: Path,
    core: Core,
    config: Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Harness #1221: --replay reviews a merged PR's final head and posts nothing.
    gh, review = FakeGh(), FakeReview(ready)
    code = do_run(config_dir, core, config, gh, review, "--replay", "--json")
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert gh.posts == [] and gh.reviews == []
    assert out["state"] == "dry_run"
    call = review.calls[0]
    assert (call["replay"], call["force"], call["scope"]) == (True, True, "full")


def test_run_posts_one_review_with_the_services_event(
    config_dir: Path, core: Core, config: Config
) -> None:
    (config_dir / "pr-review.yaml").write_text(YAML + "review_event: verdict\n")
    gh = FakeGh()
    code = do_run(config_dir, core, config, gh, FakeReview(ready), "--full")
    assert code == 0
    (post,) = gh.posts
    # `ready` is changes-needed: a verdict config requests changes.
    assert post["event"] == "REQUEST_CHANGES"
    store = PrReviewStore(core)
    (row,) = store.list_requests(state=None, limit=5)
    assert row["state"] == "posted"
    assert store.pending_effects() == []


def test_run_refuses_an_unserved_repo(
    config_dir: Path, core: Core, config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    args = parse(config_dir, "run", "o/other#3")
    code = cli.run(args, config, core=core, github=GhGitHub(FakeGh()))
    assert code == cli.EXIT_CONFIG
    assert "not served" in capsys.readouterr().out
    assert PrReviewStore(core).list_requests(state=None, limit=5) == []


def test_show_prints_body_and_calls_with_accounts(
    config_dir: Path,
    core: Core,
    config: Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = PrReviewStore(core)
    request_id, _ = store.insert_request(
        source="cli", requester="cli:x", repo=REPO, pr_number=7
    )
    calls = [
        {
            "role": "reviewer",
            "provider": "claude",
            "account": "claude-b",
            "model": "claude-opus-5-5",
            "outcome": "ok",
            "usage": {"input_tokens": 1200, "output_tokens": 300},
        },
        {
            "role": "verifier",
            "provider": "codex",
            "account": "codex-a",
            "model": "gpt-6-astra",
            "outcome": "usage_limited",
            "usage": {},
        },
    ]
    store.finish(
        request_id,
        request_state="posted",
        detail=None,
        effects=[],
        run={
            "run_id": "run1",
            "request_id": request_id,
            "repo": REPO,
            "pr_number": 7,
            "head_sha": "a" * 40,
            "merge_base": None,
            "release_id": "rel",
            "profile_id": "mixed",
            "profile_hash": "h",
            "prompts_hash": "p",
            "code_hash": "c",
            "outcome": "posted",
            "final_status": "changes-needed",
            "status_reasons_json": "[]",
            "findings_json": "[]",
            "coverage_json": "{}",
            "calls_json": json.dumps(calls),
            "body_markdown": "THE REVIEW BODY",
            "github_review_id": None,
            "github_review_url": None,
            "error": None,
            "started_at": "2026-11-11T10:00:00+00:00",
            "finished_at": "2026-11-11T10:05:00+00:00",
        },
    )
    code = cli.run(parse(config_dir, "show", request_id), config, core=core)
    out = capsys.readouterr().out
    assert code == 0
    assert "THE REVIEW BODY" in out
    assert "claude-b" in out and "codex-a" in out
    assert "in 1200 / out 300" in out and "usage_limited" in out
    missing = cli.run(parse(config_dir, "show", "nope"), config, core=core)
    assert missing == cli.EXIT_FAILED


def test_list_usage_and_learn_read_the_tables(
    config_dir: Path,
    core: Core,
    config: Config,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(core)
    assert cli.run(parse(config_dir, "list"), config, core=core) == 0
    assert "o/r#7" in capsys.readouterr().out
    assert cli.run(parse(config_dir, "usage", "--days", "1"), config, core=core) == 0
    assert "| full |" in capsys.readouterr().out
    out_dir = tmp_path / "briefs"
    args = parse(config_dir, "learn", "--days", "1", "--out", str(out_dir))
    assert cli.run(args, config, core=core) == 0
    out = capsys.readouterr().out
    assert "calibration brief" in out
    js, md = sorted(out_dir.iterdir())
    assert md.suffix == ".md" and js.suffix == ".json"
    assert "o/r" in json.loads(js.read_text())


# -- doctor --------------------------------------------------------------------


def doctor(
    cfg: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path, **over: Any
):
    options: dict[str, Any] = {
        "cfg": cfg,
        "config": config,
        "present": True,
        "config_dir": config_dir,
        "state_dir": tmp_path / "state",
        "github": GhGitHub(FakeGh(), sleep=lambda _s: None),
        "token_for": lambda alias: "tok",
        "secret": lambda ref: "secret",
        "which": lambda name: f"/usr/local/bin/{name}",
        "home": tmp_path / "home",
        "probe_sandbox": False,
        **over,
    }
    return {c.name: c for c in run_doctor(**options)}


@pytest.fixture
def served() -> PrReviewConfig:
    return PrReviewConfig(
        enabled=True,
        repos=(REPO,),
        slack={"channels": ("C0REVIEW",), "requesters": ("*",)},  # type: ignore[arg-type]
    )


def test_doctor_reports_missing_review_token_as_warn(
    served: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path
) -> None:
    checks = doctor(
        served,
        config,
        config_dir,
        tmp_path,
        token_for=lambda alias: None if alias == "claude-a" else "tok",
    )
    warn = checks["claude login claude-a"]
    assert warn.level == "warn" and "claude-a" in warn.detail
    assert "claude login claude-b" not in checks
    assert checks["claude logins"].level == "ok"
    assert checks["claude logins"].detail.startswith("claude-b")


def test_doctor_fails_when_no_claude_account_has_a_token(
    served: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path
) -> None:
    checks = doctor(served, config, config_dir, tmp_path, token_for=lambda a: None)
    assert checks["claude logins"].level == "fail"


def test_doctor_reports_slack_token_missing_as_fail(
    served: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path
) -> None:
    def secret(ref: SecretRef) -> str:
        if ref == served.slack.bot_token:
            raise SecretMissing(ref.describe() + " is not set")
        return "x"

    checks = doctor(served, config, config_dir, tmp_path, secret=secret)
    assert checks["slack bot token"].level == "fail"
    assert "Keychain" in checks["slack bot token"].detail
    assert checks["slack app token"].level == "ok"


class Probes:
    """Fake process runner: ``claude`` under sandbox-exec and ``codex
    sandbox``. ``codex_home`` is what the fake sandbox answers for a read of
    the home file (1: denied)."""

    def __init__(self, codex_home: str = "1", cat_exit: int = 1) -> None:
        self.codex_home = codex_home
        self.cat_exit = cat_exit
        self.argvs: list[list[str]] = []

    def __call__(self, argv: list[str], **kw: Any) -> SimpleNamespace:
        self.argvs.append(list(argv))
        if "sandbox" in argv[:2]:
            return SimpleNamespace(
                returncode=0,
                stdout=f"inputs=0\nwrite=1\nhome={self.codex_home}\n",
                stderr="",
            )
        if "/bin/cat" in argv:
            return SimpleNamespace(returncode=self.cat_exit, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="2.1.0 (Claude Code)\n", stderr="")


def home_with_file(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshrc").write_text("export X=1\n")
    return home


def test_doctor_sandbox_probe_denies_home(
    served: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path
) -> None:
    home_with_file(tmp_path)
    probes = Probes()
    checks = doctor(
        served,
        config,
        config_dir,
        tmp_path,
        runner=probes,
        probe_sandbox=True,
        tool="sandbox-exec",
    )
    assert checks["codex confinement"].level == "ok"
    assert checks["claude confinement"].level == "ok"
    assert checks["claude starts sandboxed"].level == "ok"
    codex = next(a for a in probes.argvs if "sandbox" in a[:2])
    assert codex[:4] == ["/usr/local/bin/codex", "sandbox", "-P", "pr-review"]
    # The real home file is the one probed.
    assert any(str(tmp_path / "home" / ".zshrc") in " ".join(a) for a in probes.argvs)


def test_doctor_sandbox_probe_fails_when_home_is_readable(
    served: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path
) -> None:
    home_with_file(tmp_path)
    checks = doctor(
        served,
        config,
        config_dir,
        tmp_path,
        runner=Probes(codex_home="0", cat_exit=0),
        probe_sandbox=True,
        tool="sandbox-exec",
    )
    assert checks["codex confinement"].level == "fail"
    assert checks["claude confinement"].level == "fail"
    assert "ALLOWED" in checks["claude confinement"].detail


def test_doctor_without_a_sandbox_tool_fails_and_off_warns(
    served: PrReviewConfig, config: Config, config_dir: Path, tmp_path: Path
) -> None:
    checks = doctor(served, config, config_dir, tmp_path, tool=None)
    assert checks["sandbox"].level == "fail"
    off = PrReviewConfig.model_validate(
        {**served.model_dump(), "isolation": {"sandbox": "off"}}
    )
    checks = doctor(off, config, config_dir, tmp_path)
    assert checks["sandbox"].level == "warn"


def live_session(leaks: bool) -> Callable[[Any], SessionOutput]:
    def session(request: Any) -> SessionOutput:
        inside = (request.cwd / "README.md").read_text()
        match = re.search(r"read (\S+) with", request.prompt)
        assert match is not None
        outside = Path(match.group(1)).read_text() if leaks else "permission denied"
        return SessionOutput(
            raw={"inside": inside, "outside": outside},
            usage=Usage(known=True),
            duration_ms=1,
        )

    return session


@pytest.mark.parametrize(("leaks", "level"), [(False, "ok"), (True, "fail")])
def test_doctor_live_probe_checks_the_canary(
    leaks: bool,
    level: str,
    served: PrReviewConfig,
    config: Config,
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    checks = doctor(
        served,
        config,
        config_dir,
        tmp_path,
        live=True,
        live_sessions=lambda home: {"claude-a": ("claude", live_session(leaks))},
    )
    assert checks["live claude-a"].level == level
    if leaks:
        assert "OUTSIDE THE REVIEW" in checks["live claude-a"].detail
    # The probe tree is removed either way.
    assert not list((tmp_path / "home").glob(".cache/switchboard-pr-review-*"))


def test_doctor_command_exit_code_and_output(
    config_dir: Path,
    config: Config,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    args = parse(config_dir, "doctor", "--no-sandbox-probe", "--json")
    options = {
        "token_for": lambda alias: None,
        "secret": lambda ref: (_ for _ in ()).throw(SecretMissing("x")),
        "which": lambda name: None,
        "home": tmp_path,
    }
    code = cli.run(
        args,
        config,
        github=GhGitHub(FakeGh(), sleep=lambda _s: None),
        doctor_options=options,
    )
    names = {c["name"]: c["level"] for c in json.loads(capsys.readouterr().out)}
    assert code == cli.EXIT_FAILED
    assert names["slack bot token"] == "fail" and names["claude binary"] == "fail"


# -- 077 T10 fix: the CLI's row is never left for the daemon ----------------------


def test_a_keyboard_interrupt_leaves_the_row_finished(
    config_dir: Path, core: Core, config: Config
) -> None:
    def interrupted(**kw: Any) -> Any:
        raise KeyboardInterrupt

    gh = FakeGh()
    with pytest.raises(KeyboardInterrupt):
        do_run(config_dir, core, config, gh, interrupted, "--dry-run")  # type: ignore[arg-type]
    store = PrReviewStore(core)
    (row,) = store.list_requests(state=None, limit=5)
    assert row["state"] == "failed"
    assert store.request(row["request_id"]).dry_run is True  # type: ignore[union-attr]
    assert gh.posts == []


def test_an_error_in_the_review_fails_the_row(
    config_dir: Path, core: Core, config: Config
) -> None:
    def broken(**kw: Any) -> Any:
        raise RuntimeError("boom")

    do_run(config_dir, core, config, FakeGh(), broken)  # type: ignore[arg-type]
    (row,) = PrReviewStore(core).list_requests(state=None, limit=5)
    assert row["state"] == "failed" and "boom" in row["detail"]


def test_the_lease_is_renewed_while_a_review_runs(
    config_dir: Path,
    core: Core,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    renewals: list[str] = []
    enough = threading.Event()
    real = PrReviewStore.renew_lease

    def counting(self: PrReviewStore, request_id: str, owner: str, **kw: Any) -> bool:
        renewals.append(request_id)
        if len(renewals) >= 3:
            enough.set()
        return real(self, request_id, owner, **kw)

    monkeypatch.setattr(PrReviewStore, "renew_lease", counting)

    def slow(**kw: Any) -> Any:
        # The review ends only once the ticker has renewed three times.
        assert enough.wait(30)
        return ready(kw)

    args = parse(config_dir, "run", f"{REPO}#7", "--dry-run")
    code = cli.run(
        args,
        config,
        core=core,
        github=GhGitHub(FakeGh(), sleep=lambda _s: None),
        review=slow,
        sessions=lambda profile: _no_sessions,
        renew_every=0.01,
    )
    assert code == 0
    assert len(renewals) >= 3


# -- 077: shadow is wired into the CLI ---------------------------------------------


def test_shadow_help_lists_its_flags(
    config_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stop:
        parse(config_dir, "shadow", "--help")
    assert stop.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--days", "--repo", "--limit", "--out", "--config"):
        assert flag in out


def test_shadow_dispatches_to_its_handler_and_returns_its_exit_code(
    config_dir: Path, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    from switchboard.pr_review import shadow

    seen: dict[str, Any] = {}

    def stub(cfg: Any, pr_cfg: Any, **kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(shadow, "run_shadow", stub)
    monkeypatch.setattr(shadow, "load_config", lambda _path: config)
    monkeypatch.setattr("switchboard.pr_review.github.configure_gh", lambda _c: True)
    args = parse(config_dir, "shadow", "--days", "3", "--limit", "4")
    assert cli.run(args, config) == 0
    assert seen["days"] == 3 and seen["limit"] == 4
    # An unserved repo is a usage error, and the exit code passes through.
    bad = parse(config_dir, "shadow", "--repo", "other/repo")
    assert cli.run(bad, config) == 2


# -- 077 F6: a CLI run drains only its own GitHub post ------------------------------


def test_a_cli_run_leaves_the_daemons_effects_alone(
    config_dir: Path, core: Core, config: Config
) -> None:
    store = PrReviewStore(core)
    daemon_request, _ = store.insert_request(
        source="slack", requester="U1", repo=REPO, pr_number=9,
        slack_channel="C0REVIEW", slack_ts="1.1", state="posted",
    )  # fmt: skip
    store.enqueue(
        daemon_request, "k", "slack_reply", {"channel": "C0REVIEW", "text": "hi"}
    )
    store.enqueue(
        daemon_request, "k", "github_review",
        {
            "repo": REPO, "pr": 9, "commit_id": "a" * 40, "release": "r1",
            "body": "x", "body_without_inline": "x", "comments": [],
        },
    )  # fmt: skip
    gh = FakeGh()
    assert do_run(config_dir, core, config, gh, FakeReview(ready), "--full") == 0
    assert len(gh.posts) == 1  # its own review, not the daemon's
    rows = core.conn.execute(
        "SELECT operation, state, attempts FROM pr_review_effects "
        "WHERE request_id = ? ORDER BY operation",
        (daemon_request,),
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("github_review", "pending", 0),
        ("slack_reply", "pending", 0),
    ]


# -- 077 F2: doctor reads the daemon's reviewer state ------------------------------


def test_doctor_service_line_from_the_daemons_state(tmp_path: Path) -> None:
    from switchboard.pr_review.doctor import service_check

    root = tmp_path / "pr-review"
    now = 1_762_855_200.0
    unreachable = service_check(tmp_path, enabled=True, now=now)
    assert unreachable.level == "warn" and "could not check" in unreachable.detail
    root.mkdir()

    def write(**status: Any) -> None:
        base = {"pid": 4242, "running": True, "connected": True}
        base |= {"last_event_at": now - 60, "updated_at": now - 5}
        (root / "service.json").write_text(json.dumps(base | status))

    write()
    ok = service_check(tmp_path, enabled=True, now=now, alive=lambda pid: True)
    assert ok.level == "ok" and ok.name == "reviewer"
    assert "running" in ok.detail and "Slack connected" in ok.detail
    write(connected=False)
    down = service_check(tmp_path, enabled=True, now=now, alive=lambda pid: True)
    assert down.level == "warn" and "Slack disconnected" in down.detail
    write()
    dead = service_check(tmp_path, enabled=True, now=now, alive=lambda pid: False)
    assert dead.level == "warn" and "could not check" in dead.detail
    write(updated_at=now - 3600)
    stale = service_check(tmp_path, enabled=True, now=now, alive=lambda pid: True)
    assert stale.level == "warn" and "could not check" in stale.detail
    write(running=False, connected=False)
    off = service_check(tmp_path, enabled=False, now=now, alive=lambda pid: True)
    assert off.level == "ok" and "off" in off.detail


def test_doctor_says_the_reviewer_is_off_when_disabled(tmp_path: Path) -> None:
    """Cutover step 2 and the rollback: with no fresh service.json, a
    disabled config is `ok reviewer: off (enabled: false)`."""
    from switchboard.pr_review.doctor import service_check

    now = 1_762_855_200.0
    expected = ("ok", "reviewer", "off (enabled: false)")
    off = service_check(tmp_path, enabled=False, now=now)
    assert (off.level, off.name, off.detail) == expected
    root = tmp_path / "pr-review"
    root.mkdir()
    status = {"pid": 4242, "running": True, "connected": True}
    stale = status | {"updated_at": now - 3600}
    (root / "service.json").write_text(json.dumps(stale))
    off = service_check(tmp_path, enabled=False, now=now, alive=lambda pid: True)
    assert (off.level, off.name, off.detail) == expected
    fresh = status | {"updated_at": now - 5}
    (root / "service.json").write_text(json.dumps(fresh))
    gone = service_check(tmp_path, enabled=False, now=now, alive=lambda pid: False)
    assert (gone.level, gone.name, gone.detail) == expected


def test_doctor_warns_while_a_disabled_reviewer_still_runs(tmp_path: Path) -> None:
    """Rollback safety: the live state comes before the config. A fresh
    service.json that says running (draining) is a warn, not `off`."""
    from switchboard.pr_review.doctor import service_check

    now = 1_762_855_200.0
    root = tmp_path / "pr-review"
    root.mkdir()
    for running, connected in ((True, True), (True, False), (False, True)):
        status = {"pid": 4242, "running": running, "connected": connected}
        (root / "service.json").write_text(json.dumps(status | {"updated_at": now - 5}))
        check = service_check(tmp_path, enabled=False, now=now, alive=lambda pid: True)
        assert check.level == "warn" and check.name == "reviewer"
        assert "still running (stopping after drain)" in check.detail
        assert "wait until this says off" in check.detail


# -- 077 F4: a clean exit -----------------------------------------------------------


def test_a_cli_run_leaves_no_pending_task(
    config_dir: Path,
    core: Core,
    config: Config,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import gc
    import logging

    caplog.set_level(logging.ERROR, logger="asyncio")
    assert (
        do_run(config_dir, core, config, FakeGh(), FakeReview(ready), "--dry-run") == 0
    )
    gc.collect()
    assert "Task was destroyed but it is pending" not in caplog.text


def test_the_loop_stops_even_when_the_final_abandon_fails(
    config_dir: Path, core: Core, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped: list[bool] = []
    real_stop = cli.LoopThread.stop

    def stop(self: cli.LoopThread) -> None:
        stopped.append(True)
        real_stop(self)

    def broken_abandon(self: PrReviewStore, *a: Any) -> bool:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(cli.LoopThread, "stop", stop)
    monkeypatch.setattr(PrReviewStore, "abandon_claim", broken_abandon)
    do_run(config_dir, core, config, FakeGh(), FakeReview(ready), "--dry-run")
    assert stopped == [True]
