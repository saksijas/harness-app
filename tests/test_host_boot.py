"""``hermes_orchestrator.host_boot`` -- the current host's boot time
(INFRA-297)."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

from hermes_orchestrator import host_boot
from hermes_orchestrator.host_boot import (
    parse_linux_proc_stat_btime,
    parse_macos_kern_boottime,
    read_host_boot_time,
)


class TestParseMacosKernBoottime:
    def test_parses_the_sec_field_of_a_real_shaped_line(self) -> None:
        output = "{ sec = 1690000000, usec = 123456 } Wed Jul 26 12:26:40 2023\n"

        result = parse_macos_kern_boottime(output)

        assert result == datetime.fromtimestamp(1690000000, tz=UTC)
        assert result is not None
        assert result.tzinfo is UTC

    def test_parses_when_sec_is_the_only_token_present(self) -> None:
        assert parse_macos_kern_boottime("sec = 42") == datetime.fromtimestamp(
            42, tz=UTC
        )

    def test_none_when_no_sec_token_is_present(self) -> None:
        assert parse_macos_kern_boottime("not the expected shape at all") is None

    def test_none_on_empty_output(self) -> None:
        assert parse_macos_kern_boottime("") is None

    def test_none_when_sec_is_negative(self) -> None:
        # A malformed/nonsensical reading -- never treated as a valid
        # pre-epoch boot time.
        assert parse_macos_kern_boottime("{ sec = -5, usec = 0 }") is None


class TestParseLinuxProcStatBtime:
    SAMPLE_PROC_STAT = (
        "cpu  1234 0 5678 999999 0 0 0 0 0 0\n"
        "cpu0 617 0 2839 499999 0 0 0 0 0 0\n"
        "intr 12345 0 0 0\n"
        "ctxt 987654\n"
        "btime 1690000000\n"
        "processes 4567\n"
        "procs_running 1\n"
        "procs_blocked 0\n"
    )

    def test_parses_the_btime_line_among_other_counters(self) -> None:
        result = parse_linux_proc_stat_btime(self.SAMPLE_PROC_STAT)

        assert result == datetime.fromtimestamp(1690000000, tz=UTC)
        assert result is not None
        assert result.tzinfo is UTC

    def test_none_when_no_btime_line_is_present(self) -> None:
        content = "cpu  1234 0 5678 999999 0 0 0 0 0 0\nctxt 987654\n"

        assert parse_linux_proc_stat_btime(content) is None

    def test_none_on_empty_content(self) -> None:
        assert parse_linux_proc_stat_btime("") is None

    def test_does_not_match_a_btime_prefixed_token_mid_line(self) -> None:
        # ``btime`` must be its own line's leading token -- never a
        # substring match anywhere in the file.
        content = "not_btime_at_all 123\nxbtime 456\n"

        assert parse_linux_proc_stat_btime(content) is None


class TestReadHostBootTime:
    def test_darwin_success_delegates_to_the_macos_parser(
        self, monkeypatch: object
    ) -> None:
        monkeypatch.setattr(host_boot.platform, "system", lambda: "Darwin")

        def fake_run(*args: object, **kwargs: object) -> object:
            return subprocess.CompletedProcess(
                args=["sysctl", "-n", "kern.boottime"],
                returncode=0,
                stdout="{ sec = 1690000000, usec = 0 }\n",
                stderr="",
            )

        monkeypatch.setattr(host_boot.subprocess, "run", fake_run)

        assert read_host_boot_time() == datetime.fromtimestamp(1690000000, tz=UTC)

    def test_darwin_nonzero_returncode_is_none(self, monkeypatch: object) -> None:
        monkeypatch.setattr(host_boot.platform, "system", lambda: "Darwin")

        def fake_run(*args: object, **kwargs: object) -> object:
            return subprocess.CompletedProcess(
                args=["sysctl", "-n", "kern.boottime"],
                returncode=1,
                stdout="",
                stderr="no such sysctl",
            )

        monkeypatch.setattr(host_boot.subprocess, "run", fake_run)

        assert read_host_boot_time() is None

    def test_darwin_subprocess_failure_is_none(self, monkeypatch: object) -> None:
        monkeypatch.setattr(host_boot.platform, "system", lambda: "Darwin")

        def fake_run(*args: object, **kwargs: object) -> object:
            raise subprocess.TimeoutExpired(cmd="sysctl", timeout=2)

        monkeypatch.setattr(host_boot.subprocess, "run", fake_run)

        assert read_host_boot_time() is None

    def test_linux_success_delegates_to_the_linux_parser(
        self, monkeypatch: object
    ) -> None:
        monkeypatch.setattr(host_boot.platform, "system", lambda: "Linux")
        # ``Path`` is immutable/slotted -- patch the CLASS method (not
        # the ``_PROC_STAT_PATH`` instance), scoped to this test only.
        monkeypatch.setattr(
            host_boot.Path,
            "read_text",
            lambda self, *a, **k: "btime 1690000000\n",
        )

        assert read_host_boot_time() == datetime.fromtimestamp(1690000000, tz=UTC)

    def test_linux_read_failure_is_none(self, monkeypatch: object) -> None:
        monkeypatch.setattr(host_boot.platform, "system", lambda: "Linux")

        def raise_oserror(self: object, *args: object, **kwargs: object) -> str:
            raise OSError("no such file")

        monkeypatch.setattr(host_boot.Path, "read_text", raise_oserror)

        assert read_host_boot_time() is None

    def test_unsupported_platform_is_none(self, monkeypatch: object) -> None:
        monkeypatch.setattr(host_boot.platform, "system", lambda: "Windows")

        assert read_host_boot_time() is None

    def test_real_proc_stat_path_is_the_conventional_location(self) -> None:
        assert Path("/proc/stat") == host_boot._PROC_STAT_PATH
