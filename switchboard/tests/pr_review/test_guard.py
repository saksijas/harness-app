from __future__ import annotations

from switchboard.pr_review.guard import guard_output


def kinds(text: str) -> list[str]:
    return [m.kind for m in guard_output([("body", text)])]


def test_guard_blocks_known_credential_shapes() -> None:
    assert kinds("token ghp_" + "a" * 36) == ["github-token"]
    assert kinds("-----BEGIN RSA PRIVATE KEY-----") == ["private-key"]
    assert kinds("ssn 123-45-6789") == ["ssn"]


def test_guard_passes_clean_text() -> None:
    assert guard_output([("body", "nothing secret here, see src/a.ts:3")]) == ()


def test_guard_blocks_split_key() -> None:
    key = "sk-ant-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    split = f"here is the key {key[:12]}\n{key[12:]} done"
    assert kinds(split) == ["anthropic-key"]
    assert [m.location for m in guard_output([("inline F1", split)])] == ["inline F1"]
