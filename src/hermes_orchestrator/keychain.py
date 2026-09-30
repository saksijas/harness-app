"""Read runtime secrets from macOS Keychain without exposing command output."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable


class KeychainItemExists(Exception):
    """An item already exists; writes never overwrite existing credentials."""


class KeychainItemMissing(Exception):
    """A read proved the item absent; the only failure treated as absence."""


class KeychainReadError(Exception):
    """A read failed for any reason other than definite absence."""


class KeychainWriteError(Exception):
    """A write failed; the message never carries command output or secrets."""


# INFRA-434 S1 (I3): ``security -i`` reads one command per stdin line and
# splits it with its OWN rules, not POSIX shell quoting (adjacent quoted
# pieces do not join, a backslash inside single quotes is an escape), so
# no quoting is trusted: every word written to it must be a bare word from
# this URL-safe set, which ``security -i`` passes through verbatim.
_BARE_WORD = re.compile(r"[A-Za-z0-9._~-]+")

# macOS ``security`` exits 44 (errSecItemNotFound) only when the item is
# definitely absent; every other failure (permission, interaction, ...) must
# fail closed rather than read as absence.
_ERR_SEC_ITEM_NOT_FOUND = 44


class Keychain:
    """Minimal generic-password reader for runtime-only credentials."""

    def __init__(
        self,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self._runner = runner

    def read(self, service: str, account: str) -> str:
        """Return one secret without invoking a shell or emitting its value."""

        completed = self._runner(
            [
                "security",
                "find-generic-password",
                "-w",
                "-s",
                service,
                "-a",
                account,
            ],
            capture_output=True,
            check=True,
            text=True,
        )
        secret = completed.stdout.strip()
        if not secret:
            raise ValueError("keychain secret is empty")
        return secret

    def read_classified(self, service: str, account: str) -> str:
        """Read one secret, distinguishing definite absence from other failures."""

        completed = self._runner(
            [
                "security",
                "find-generic-password",
                "-w",
                "-s",
                service,
                "-a",
                account,
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        if completed.returncode == _ERR_SEC_ITEM_NOT_FOUND:
            raise KeychainItemMissing("keychain item not found")
        if completed.returncode != 0:
            # Messages never carry argv, command output, or secret material.
            raise KeychainReadError("keychain read failed")
        secret = completed.stdout.strip()
        if not secret:
            raise KeychainReadError("keychain secret is empty")
        return secret

    def create(self, service: str, account: str, secret: str) -> None:
        """Create one item, failing closed if it exists; never update in place."""

        # INFRA-434 S1 (I3): the secret never rides argv, where any local
        # process can read it (``ps``). ``security -i`` reads the add
        # command from stdin -- the shape ``SecurityCommandCredentialStore``
        # already uses. Its line splitting is not POSIX quoting, so a
        # secret (or service/account) outside :data:`_BARE_WORD` -- a quote,
        # a backslash, a space, a line break -- is refused before anything
        # runs rather than stored altered. Callers generate secrets with
        # ``secrets.token_urlsafe``, which is always a bare word.
        if not all(_BARE_WORD.fullmatch(word) for word in (service, account)):
            raise KeychainWriteError("keychain service and account must be bare words")
        if not _BARE_WORD.fullmatch(secret):
            raise KeychainWriteError(
                "keychain secret must be URL-safe (A-Z a-z 0-9 . _ ~ -)"
            )
        probe = self._runner(
            [
                "security",
                "find-generic-password",
                "-s",
                service,
                "-a",
                account,
            ],
            capture_output=True,
            check=False,
            text=True,
        )
        if probe.returncode == 0:
            raise KeychainItemExists("keychain item already exists")
        command = [
            "add-generic-password",
            "-s",
            service,
            "-a",
            account,
            "-w",
            secret,
        ]
        added = self._runner(
            ["security", "-i"],
            input=" ".join(command) + "\n",
            capture_output=True,
            check=False,
            text=True,
        )
        if added.returncode != 0:
            # Without -U, add refuses duplicates even if one appeared after the
            # probe; surface a message that carries no argv, output, or secret.
            raise KeychainWriteError("keychain add failed")

    def exists(self, service: str, account: str) -> bool:
        """Whether one item exists, WITHOUT reading its secret.

        ``find-generic-password`` without ``-w`` prints attributes only;
        its output is captured and discarded. Exit 44 is definite
        absence; any other failure raises :class:`KeychainReadError`
        rather than reading as absence."""

        probe = self._runner(
            ["security", "find-generic-password", "-s", service, "-a", account],
            capture_output=True,
            check=False,
            text=True,
        )
        if probe.returncode == 0:
            return True
        if probe.returncode == _ERR_SEC_ITEM_NOT_FOUND:
            return False
        raise KeychainReadError("keychain probe failed")

    def replace(self, service: str, account: str, secret: str) -> None:
        """Create or replace one item (INFRA-587 ``credential enroll``).

        The operator's explicit act on a Harness-owned item: unlike
        :meth:`create` it overwrites (``add-generic-password -U``). The
        secret takes the same route as :meth:`create` -- ``security -i``
        reads the command from stdin, never argv -- under the same
        bare-word rule."""

        if not all(_BARE_WORD.fullmatch(word) for word in (service, account)):
            raise KeychainWriteError("keychain service and account must be bare words")
        if not _BARE_WORD.fullmatch(secret):
            raise KeychainWriteError(
                "keychain secret must be URL-safe (A-Z a-z 0-9 . _ ~ -)"
            )
        command = [
            "add-generic-password",
            "-U",
            "-s",
            service,
            "-a",
            account,
            "-w",
            secret,
        ]
        added = self._runner(
            ["security", "-i"],
            input=" ".join(command) + "\n",
            capture_output=True,
            check=False,
            text=True,
        )
        if added.returncode != 0:
            raise KeychainWriteError("keychain replace failed")
