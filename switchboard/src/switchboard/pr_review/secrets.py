"""Resolve a credential reference to its secret, only at the moment of use.

A reference is ``{keychain: "<service>/<account>"}`` or ``{env: "<NAME>"}``.
The value is never logged, never put in argv, and never in an error.
"""

from __future__ import annotations

import os
import subprocess

from switchboard.pr_review.config import SecretRef


class SecretMissing(Exception):
    """The reference could not be resolved. Carries the reference text only."""

    def __init__(self, ref_text: str) -> None:
        super().__init__(ref_text)
        self.ref_text = ref_text


def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """The subprocess seam: tests replace it, so none touches the Keychain."""

    return subprocess.run(argv, capture_output=True, text=True, timeout=15)


def resolve_secret(ref: SecretRef) -> str:
    text = ref.describe()
    if ref.env is not None:
        value = os.environ.get(ref.env, "").strip()
        if not value:
            raise SecretMissing(f"{text} is not set")
        return value
    assert ref.keychain is not None
    service, account = ref.keychain.split("/", 1)
    try:
        done = _run(
            ["security", "find-generic-password", "-s", service, "-a", account, "-w"]
        )
    except (OSError, subprocess.SubprocessError):
        raise SecretMissing(f"{text} could not be read") from None
    value = done.stdout.strip() if done.returncode == 0 else ""
    if not value:
        raise SecretMissing(f"{text} is missing or empty")
    return value
