from __future__ import annotations

import subprocess

import pytest

from switchboard.pr_review import secrets
from switchboard.pr_review.config import CredentialRef


def test_keychain_ref_runs_security_and_strips(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "xoxb-secret\n", "")

    monkeypatch.setattr(secrets, "_run", runner)
    value = secrets.resolve_secret(CredentialRef(keychain="svc/acct"))
    assert value == "xoxb-secret"
    assert calls == [
        ["security", "find-generic-password", "-s", "svc", "-a", "acct", "-w"]
    ]


def test_missing_keychain_item_never_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        secrets,
        "_run",
        lambda argv: subprocess.CompletedProcess(argv, 44, "", "not found xoxb-leak"),
    )
    with pytest.raises(secrets.SecretMissing) as caught:
        secrets.resolve_secret(CredentialRef(keychain="svc/acct"))
    assert "keychain svc/acct" in str(caught.value)
    assert "xoxb-leak" not in str(caught.value)


def test_env_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PR_TOKEN", " abc ")
    monkeypatch.setattr(secrets, "_run", lambda argv: pytest.fail("no subprocess"))
    assert secrets.resolve_secret(CredentialRef(env="PR_TOKEN")) == "abc"
    monkeypatch.delenv("PR_TOKEN")
    with pytest.raises(secrets.SecretMissing, match="PR_TOKEN"):
        secrets.resolve_secret(CredentialRef(env="PR_TOKEN"))
