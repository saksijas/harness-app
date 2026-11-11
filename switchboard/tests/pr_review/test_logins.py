"""Login failover over Switchboard accounts and the fleet's cooldowns
(077 Task 6)."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core import account_state as st
from switchboard.core import capacity, cooldowns
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.pr_review import logins
from switchboard.pr_review.config import (
    BUILTIN_PROFILES,
    AccountsConfig,
    ExecutionProfile,
    PrReviewConfig,
    RoleProfile,
)
from switchboard.pr_review.logins import (
    AllLoginsHeld,
    Candidate,
    CoreFleet,
    FailoverSession,
    LoopFleet,
    session_factory,
)
from switchboard.pr_review.sessions import (
    ClaudeSession,
    CodexSession,
    CredentialProblem,
    SessionFailed,
    SessionInput,
    SessionOutput,
    Usage,
    UsageLimited,
)

NOW = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
CODEX_PROFILE = ExecutionProfile(
    reviewer=RoleProfile(provider="codex", model="gpt-6-astra", effort="high"),
    verifier=RoleProfile(provider="codex", model="gpt-6-astra", effort="medium"),
)


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    # A reset time with no zone is the operator's zone (cooldowns.local_zone).
    monkeypatch.setenv("TZ", "UTC")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    # accounts.yaml order, providers interleaved on purpose.
    def account(alias: str, provider: str) -> AccountConfig:
        return AccountConfig(
            alias=alias, provider=provider, config_dir=tmp_path / alias
        )

    return Config(
        settings=Settings(
            db_path=tmp_path / "sb.db",
            worktree_root=tmp_path / "worktrees",
            tailscale_login="me@example.com",
        ),
        accounts=[
            account("claude-a", "claude"),
            account("codex-a", "codex"),
            account("claude-b", "claude"),
            account("claude-c", "claude"),
        ],
        repos=[],
    )


@pytest.fixture
def core(tmp_path: Path, config: Config) -> Core:
    c = Core(connect(tmp_path / "db.sqlite"), clock=lambda: NOW)
    capacity.sync_accounts(c, config.accounts)
    return c


def _cfg(**accounts: Any) -> PrReviewConfig:
    return PrReviewConfig(repos=("o/r",), accounts=AccountsConfig(**accounts))


def _request(tmp_path: Path) -> SessionInput:
    return SessionInput(
        cwd=tmp_path,
        inputs_dir=tmp_path,
        git_dir=tmp_path,
        private_dir=tmp_path / "private",
        prompt="review",
        schema={},
        model="role-model",
        effort="high",
        timeout_s=60,
        max_turns=5,
    )


class Fake:
    """A session that replays outcomes: an exception to raise, or ok."""

    def __init__(self, provider: str, account: str, *outcomes: Any) -> None:
        self.provider = provider
        self.account = account
        self.outcomes = list(outcomes)
        self.requests: list[SessionInput] = []

    def __call__(self, request: SessionInput) -> SessionOutput:
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, BaseException):
            raise outcome
        return SessionOutput(
            raw={"ok": True},
            usage=Usage(known=True, cost_usd=0.5),
            duration_ms=10,
            account=self.account,
        )


def _cand(fake: Fake, model: str = "m") -> Candidate:
    return Candidate(fake.provider, fake.account, model, "high", fake)


def _order(session: FailoverSession) -> list[str]:
    return [c.account for c in session.candidates]


# -- order ---------------------------------------------------------------------


def test_order_role_provider_then_other(core, config):
    build = session_factory(
        CODEX_PROFILE, _cfg(fallback="any"), config, core, token_for=lambda a: "tok"
    )
    session = build("reviewer")
    assert _order(session) == ["codex-a", "claude-a", "claude-b", "claude-c"]
    first, *rest = session.candidates
    assert isinstance(first.session, CodexSession)
    assert first.model == "gpt-6-astra"
    assert all(isinstance(c.session, ClaudeSession) for c in rest)
    # A Claude login takes the built-in Claude model when the profile has none.
    assert rest[0].model == BUILTIN_PROFILES["mixed"].reviewer.model

    mixed = session_factory(
        BUILTIN_PROFILES["mixed"], _cfg(), config, core, token_for=lambda a: "tok"
    )
    assert _order(mixed("reviewer")) == ["claude-a", "claude-b", "claude-c", "codex-a"]
    assert _order(mixed("verifier")) == ["codex-a", "claude-a", "claude-b", "claude-c"]


def test_explicit_alias_list_is_the_try_order(core, config):
    build = session_factory(
        BUILTIN_PROFILES["claude"],
        _cfg(claude=("claude-c", "claude-a"), codex="none"),
        config,
        core,
        token_for=lambda a: "tok",
    )
    assert _order(build("reviewer")) == ["claude-c", "claude-a"]


def test_fallback_none_uses_only_own_provider(core, config):
    build = session_factory(
        BUILTIN_PROFILES["claude"],
        _cfg(fallback="none"),
        config,
        core,
        token_for=lambda a: "tok",
    )
    # `none`: no failover at all -- the role's first login only.
    assert _order(build("reviewer")) == ["claude-a"]
    same = session_factory(
        BUILTIN_PROFILES["claude"],
        _cfg(fallback="same_provider"),
        config,
        core,
        token_for=lambda a: "tok",
    )
    assert _order(same("reviewer")) == ["claude-a", "claude-b", "claude-c"]


def test_fallback_none_picks_first_usable_login(core, config, tmp_path):
    build = session_factory(
        BUILTIN_PROFILES["claude"],
        _cfg(fallback="none"),
        config,
        core,
        token_for=lambda a: None if a == "claude-a" else "tok",
    )
    session = build("reviewer")
    assert _order(session) == ["claude-b"]
    fake = Fake("claude", "claude-b")
    only = session.candidates[0]
    session.candidates = [replace(only, session=fake)]
    assert session(_request(tmp_path)).account == "claude-b"


def test_claude_without_review_token_skipped(core, config, tmp_path):
    build = session_factory(
        BUILTIN_PROFILES["claude"],
        _cfg(fallback="same_provider"),
        config,
        core,
        token_for=lambda a: None if a == "claude-a" else "tok",
    )
    session = build("reviewer")
    a, b, _ = session.candidates
    assert a.session is None and a.skip == "no review token"
    fake = Fake("claude", "claude-b")
    session.candidates = [a, Candidate("claude", "claude-b", b.model, "high", fake)]
    out = session(_request(tmp_path))
    assert out.account == "claude-b"
    assert [(c.account, c.outcome, c.detail) for c in session.calls] == [
        ("claude-a", "skipped", "no review token"),
        ("claude-b", "ok", ""),
    ]


# -- skips and failover --------------------------------------------------------


def test_skips_cooling_disabled_logged_out(core, tmp_path):
    cooldowns.apply_limit(
        core, "claude-a", cooldowns.Limit("session", NOW + timedelta(hours=2), "x")
    )
    st.set_disabled(core, "claude-b", True, "operator")
    capacity.mark_unusable(core, "claude-c")
    fakes = [
        Fake("claude", "claude-a"),
        Fake("claude", "claude-b"),
        Fake("claude", "claude-c"),
        Fake("codex", "codex-a"),
    ]
    session = FailoverSession("reviewer", [_cand(f) for f in fakes], core)
    out = session(_request(tmp_path))
    assert out.account == "codex-a" and out.provider == "codex"
    assert [f.requests for f in fakes[:3]] == [[], [], []]
    outcomes = [(c.account, c.outcome) for c in session.calls]
    assert outcomes == [
        ("claude-a", "skipped"),
        ("claude-b", "skipped"),
        ("claude-c", "skipped"),
        ("codex-a", "ok"),
    ]
    assert "cooldown until 2026-11-11 12:00Z" in session.calls[0].detail
    assert "disabled" in session.calls[1].detail
    assert "needs login" in session.calls[2].detail
    assert len(out.skipped) == 3


def test_limit_mid_call_moves_on_and_writes_fleet_cooldown(core, tmp_path):
    codex = Fake("codex", "codex-a", UsageLimited("usage limit · resets 3pm"))
    claude = Fake("claude", "claude-a")
    session = FailoverSession("verifier", [_cand(codex), _cand(claude)], core)
    out = session(_request(tmp_path))
    assert out.account == "claude-a" and out.provider == "claude"
    assert [c.outcome for c in session.calls] == ["usage_limited", "ok"]
    state = st.get_state(core, "codex-a")
    assert datetime.fromisoformat(state.cooldown_until) == NOW.replace(hour=15)
    # The whole fleet sees it: a builder is refused codex-a.
    assert capacity.pick_account(core, "codex") is None
    assert capacity.unusable_reason(core, "codex-a").startswith("other cooldown")
    # The review's next call skips codex-a without calling it.
    session(_request(tmp_path))
    assert len(codex.requests) == 1
    assert [c.outcome for c in session.calls[2:]] == ["skipped", "ok"]


def test_limit_reset_word_is_read(core, tmp_path):
    codex = Fake(
        "codex", "codex-a", UsageLimited("codex is at its limit", reset="2:30pm")
    )
    session = FailoverSession(
        "verifier", [_cand(codex), _cand(Fake("claude", "claude-a"))], core
    )
    session(_request(tmp_path))
    until = st.get_state(core, "codex-a").cooldown_until
    assert datetime.fromisoformat(until) == NOW.replace(hour=14, minute=30)


def test_limit_without_reset_holds_one_hour(core, tmp_path):
    codex = Fake("codex", "codex-a", UsageLimited("you've hit your usage limit"))
    session = FailoverSession(
        "verifier", [_cand(codex), _cand(Fake("claude", "claude-a"))], core
    )
    session(_request(tmp_path))
    until = st.get_state(core, "codex-a").cooldown_until
    assert datetime.fromisoformat(until) == NOW + timedelta(hours=1)


def test_credential_problem_marks_unhealthy_and_moves_on(core, tmp_path):
    codex = Fake("codex", "codex-a", CredentialProblem("no auth.json"))
    claude = Fake("claude", "claude-a")
    session = FailoverSession("verifier", [_cand(codex), _cand(claude)], core)
    out = session(_request(tmp_path))
    assert out.account == "claude-a"
    state = st.get_state(core, "codex-a")
    assert (state.health, state.health_detail) == ("auth", "no auth.json")
    assert [c.outcome for c in session.calls] == ["credential_problem", "ok"]
    # Held for reviews until the health monitor says otherwise.
    assert capacity.unusable_reason(core, "codex-a").startswith("needs login")
    session(_request(tmp_path))
    assert len(codex.requests) == 1


def test_claude_credential_problem_leaves_fleet_health(core, tmp_path):
    # A Claude review credential is the review token, not the account's
    # own login: a builder's login is not marked dead for it.
    claude = Fake("claude", "claude-a", CredentialProblem("token unavailable"))
    session = FailoverSession(
        "reviewer", [_cand(claude), _cand(Fake("claude", "claude-b"))], core
    )
    assert session(_request(tmp_path)).account == "claude-b"
    assert st.get_state(core, "claude-a").health != "auth"
    assert session.calls[0].outcome == "credential_problem"


def test_other_error_is_raised_not_failed_over(core, tmp_path):
    codex = Fake("codex", "codex-a", SessionFailed("bad json"))
    claude = Fake("claude", "claude-a")
    session = FailoverSession("verifier", [_cand(codex), _cand(claude)], core)
    with pytest.raises(SessionFailed, match="bad json"):
        session(_request(tmp_path))
    assert claude.requests == []
    assert [c.outcome for c in session.calls] == ["failed"]
    assert st.get_state(core, "codex-a").cooldown_until is None


def test_all_held_raises_with_earliest_reset(core, tmp_path):
    early = NOW + timedelta(minutes=40)
    cooldowns.apply_limit(
        core, "claude-a", cooldowns.Limit("session", NOW + timedelta(hours=3), "x")
    )
    cooldowns.apply_limit(core, "claude-b", cooldowns.Limit("session", early, "x"))
    capacity.mark_unusable(core, "claude-c")
    codex = Fake("codex", "codex-a", UsageLimited("limit", reset="4pm"))
    fakes = [
        codex,
        Fake("claude", "claude-a"),
        Fake("claude", "claude-b"),
        Fake("claude", "claude-c"),
    ]
    session = FailoverSession("reviewer", [_cand(f) for f in fakes], core)
    with pytest.raises(AllLoginsHeld) as caught:
        session(_request(tmp_path))
    held = caught.value
    assert held.earliest_reset == early
    assert len(held.detail) == 4 and held.detail[0].startswith("codex-a")
    # The ported pipeline reads an all-held failure as "unavailable".
    assert isinstance(held, UsageLimited) and len(held.skipped) == 4


def test_all_logged_out_has_no_reset(core, tmp_path):
    capacity.mark_unusable(core, "claude-a")
    session = FailoverSession("reviewer", [_cand(Fake("claude", "claude-a"))], core)
    with pytest.raises(AllLoginsHeld) as caught:
        session(_request(tmp_path))
    assert caught.value.earliest_reset is None


def test_review_call_does_not_take_run_slot(core, tmp_path):
    task = core.create_task("T", "app")
    core.create_run(task.id, "codex", "build", "codex-a", "/wt", "b")  # max_runs 1
    assert capacity.pick_account(core, "codex") is None  # full for builders
    assert capacity.unusable_reason(core, "codex-a") is None
    runs = core.conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"]
    codex = Fake("codex", "codex-a")
    out = FailoverSession("verifier", [_cand(codex)], core)(_request(tmp_path))
    assert out.account == "codex-a"
    assert core.conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"] == runs


def test_call_carries_candidate_model_and_records_usage(core, tmp_path):
    claude = Fake("claude", "claude-a")
    session = FailoverSession(
        "verifier", [Candidate("claude", "claude-a", "opus", "max", claude)], core
    )
    out = session(_request(tmp_path))
    assert (claude.requests[0].model, claude.requests[0].effort) == ("opus", "max")
    assert out.model == "opus"
    record = session.calls[0]
    assert (record.provider, record.account, record.model) == (
        "claude",
        "claude-a",
        "opus",
    )
    assert record.usage is not None and record.usage.cost_usd == 0.5
    assert record.to_json()["outcome"] == "ok"


# -- thread safety -------------------------------------------------------------


def test_loop_fleet_runs_core_writes_on_the_loop(core, tmp_path):
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()
    seen: list[threading.Thread] = []

    async def on_loop() -> CoreFleet:
        return CoreFleet(core)  # bound to the loop's thread, like the daemon's

    inner = asyncio.run_coroutine_threadsafe(on_loop(), loop).result(5)
    real = inner.record_limit

    def spy(alias: str, error: UsageLimited) -> datetime:
        seen.append(threading.current_thread())
        return real(alias, error)

    inner.record_limit = spy  # type: ignore[method-assign]
    try:
        fleet = LoopFleet(inner, loop)
        codex = Fake("codex", "codex-a", UsageLimited("limit", reset="3pm"))
        session = FailoverSession(
            "verifier", [_cand(codex), _cand(Fake("claude", "claude-a"))], fleet
        )
        out: list[SessionOutput] = []
        worker = threading.Thread(
            target=lambda: out.append(session(_request(tmp_path)))
        )
        worker.start()
        worker.join(10)
        assert out and out[0].account == "claude-a"
        assert seen == [loop_thread]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(5)
        loop.close()
    assert st.get_state(core, "codex-a").cooldown_until is not None


def test_module_has_no_private_limit_book():
    assert not hasattr(logins, "LimitBook")


def test_core_fleet_refuses_another_thread(core):
    fleet = CoreFleet(core)
    caught: list[BaseException] = []

    def worker() -> None:
        try:
            fleet.hold("claude-a")
        except BaseException as error:
            caught.append(error)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)
    assert len(caught) == 1 and isinstance(caught[0], RuntimeError)
    assert "wrap it in LoopFleet" in str(caught[0])
    assert fleet.hold("claude-a") is None  # its own thread still works


def test_fleet_timeout_records_failed_call(core, tmp_path):
    class Stuck(CoreFleet):
        def record_limit(self, alias: str, error: UsageLimited) -> datetime:
            raise TimeoutError

    codex = Fake("codex", "codex-a", UsageLimited("limit"))
    session = FailoverSession(
        "verifier", [_cand(codex), _cand(Fake("claude", "claude-a"))], Stuck(core)
    )
    with pytest.raises(TimeoutError):
        session(_request(tmp_path))
    assert [(c.account, c.outcome) for c in session.calls] == [("codex-a", "failed")]
    assert "account state unavailable" in session.calls[0].detail


def test_fallback_none_with_no_usable_login_says_why(core, config, tmp_path):
    """077 F17: AllLoginsHeld keeps the "no review token" reasons."""
    build = session_factory(
        BUILTIN_PROFILES["claude"],
        _cfg(fallback="none"),
        config,
        core,
        token_for=lambda a: None,
    )
    session = build("reviewer")
    with pytest.raises(AllLoginsHeld) as held:
        session(_request(tmp_path))
    assert "no review token" in str(held.value.detail)
