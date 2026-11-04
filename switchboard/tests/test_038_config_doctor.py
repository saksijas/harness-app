"""038 Task 1: `review.fallback`, `review.fallback_after_min`, shared
accounts, and doctor's `review fallback` line.

Ways it can fail: the fallback is off by default (reviews keep waiting on a
drained Codex account); a typo in `fallback` is accepted; a shared account
without a reason is refused; doctor says nothing about a shared account, or
says Claude is preferred when the operator chose `wait`."""

import pytest
from pydantic import ValidationError

from switchboard import doctor
from switchboard.config import AccountConfig, Config, ReviewSettings, Settings


def _config(tmp_path, *, shared: bool, reason: str | None = None, **review):
    return Config(
        settings=Settings(
            db_path=tmp_path / "d.db",
            worktree_root=tmp_path / "w",
            tailscale_login="me@example.com",
            review=review,
        ),
        accounts=[
            AccountConfig(alias="claude-a", provider="claude", config_dir=tmp_path),
            AccountConfig(
                alias="codex-a",
                provider="codex",
                config_dir=tmp_path / "cx",
                shared=shared,
                shared_reason=reason,
            ),
        ],
        repos=[],
    )


def test_fallback_defaults_to_claude_after_ten_minutes():
    r = ReviewSettings()
    assert r.fallback == "claude"
    assert r.fallback_after_min == 10
    assert ReviewSettings(fallback="wait", fallback_after_min=0).fallback == "wait"
    with pytest.raises(ValidationError):
        ReviewSettings(fallback="codex")
    with pytest.raises(ValidationError):
        ReviewSettings(fallback_after_min=-1)


def test_an_account_can_be_shared_with_or_without_a_reason(tmp_path):
    a = AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path)
    assert a.shared is False and a.shared_reason is None
    b = AccountConfig(
        alias="codex-a", provider="codex", config_dir=tmp_path, shared=True
    )
    assert b.shared and b.shared_label == "shared with another tool"
    c = AccountConfig(
        alias="codex-a", provider="codex", config_dir=tmp_path, shared=True,
        shared_reason="the jo-reviewer bot",
    )  # fmt: skip
    assert c.shared_label == "shared with another tool (the jo-reviewer bot)"
    with pytest.raises(ValidationError):
        AccountConfig(
            alias="x", provider="codex", config_dir=tmp_path, shared_reason="x" * 201
        )


def test_doctor_says_nothing_without_a_shared_account(tmp_path):
    assert doctor.review_fallback_checks(_config(tmp_path, shared=False)) == []


def test_doctor_says_reviews_prefer_claude(tmp_path):
    cfg = _config(tmp_path, shared=True, reason="jo-reviewer")
    [line] = doctor.review_fallback_checks(cfg)
    assert line.name == "review fallback"
    assert line.ok and not line.warn
    assert line.detail == (
        "codex-a: shared with another tool (jo-reviewer); reviews prefer Claude"
    )


def test_doctor_says_reviews_wait_with_fallback_wait(tmp_path):
    cfg = _config(tmp_path, shared=True, fallback="wait")
    [line] = doctor.review_fallback_checks(cfg)
    assert line.detail == (
        "codex-a: shared with another tool; reviews wait for it (review.fallback: wait)"
    )


def test_the_line_is_in_run_checks(tmp_path, monkeypatch):
    cfg = _config(tmp_path, shared=True)
    monkeypatch.setattr(doctor, "_run_checks_before_review_fallback",
                        lambda *a, **k: [])  # fmt: skip
    names = [c.name for c in doctor.run_checks(cfg, {}, lambda argv: None)]
    assert names == ["review fallback"]


def test_doctor_says_reviews_wait_without_a_claude_account(tmp_path):
    cfg = _config(tmp_path, shared=True)
    cfg.accounts.pop(0)
    [line] = doctor.review_fallback_checks(cfg)
    assert line.detail.endswith("(no Claude account to fall back to)")
