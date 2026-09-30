"""INFRA-261 Requirement 4: a wrapper embedding the launch command must
never create an ambiguous two-process liveness result.

``names_seat_session``'s argv-boundary matching alone keeps a
cmux/login/shell wrapper from ever matching (its argv packs the whole
launch text into one token). ``scan_claude_roots``'s lineage collapse
then handles the remaining case -- a genuinely resident ``claude``
shim that is a live ancestor of the real root -- by keeping only the
deepest matching candidate in each chain, leaving true ambiguity (two
matching candidates with no ancestor relationship) as the only case
``live_claude_root`` still raises on.
"""

from __future__ import annotations

import pytest

from hermes_orchestrator.process_identity import (
    ClaudeRootAmbiguous,
    ProcessCandidate,
    live_claude_root,
    live_claude_root_argv,
    names_seat_session,
    scan_claude_roots,
)

SESSION = "11111111-2222-4333-8444-555555555555"
OTHER_SESSION = "22222222-3333-4333-9444-666666666666"


def _fake_processes(*candidates: ProcessCandidate):
    def _source():
        return candidates

    return _source


class TestScanClaudeRoots:
    def test_a_login_wrapper_with_the_launch_text_never_counts_as_a_second_process(
        self,
    ) -> None:
        wrapper = ProcessCandidate(
            pid=10,
            ppid=1,
            argv=("/bin/zsh", "-lc", f"claude --resume {SESSION} --settings {{}}"),
        )
        real_claude = ProcessCandidate(
            pid=20,
            ppid=10,
            argv=(
                "/Users/x/.local/bin/claude",
                "--resume",
                SESSION,
                "--settings",
                "{}",
            ),
        )
        processes = _fake_processes(wrapper, real_claude)

        roots = scan_claude_roots(SESSION, processes=processes)

        assert roots == (real_claude,)
        assert live_claude_root(SESSION, processes=processes) == real_claude

    def test_a_resident_shim_ancestor_collapses_to_the_deepest_matching_root(
        self,
    ) -> None:
        shim = ProcessCandidate(
            pid=10,
            ppid=1,
            argv=("claude", "--resume", SESSION),
        )
        root = ProcessCandidate(
            pid=20,
            ppid=10,
            argv=("claude", "--resume", SESSION),
        )
        processes = _fake_processes(shim, root)

        roots = scan_claude_roots(SESSION, processes=processes)

        assert roots == (root,)
        assert live_claude_root(SESSION, processes=processes) == root

    def test_a_resident_shim_ancestor_collapses_through_an_unrelated_intermediate_hop(
        self,
    ) -> None:
        """The intermediate hop (a plain shell relaunching claude)
        does not itself name the session, so it never appears among
        the scanned session-matching candidates -- but the ancestor
        walk still traverses it via the full process table's ppid
        links, so the shim is still recognized as an ancestor of the
        root and collapsed away."""

        shim = ProcessCandidate(pid=10, ppid=1, argv=("claude", "--resume", SESSION))
        intermediate = ProcessCandidate(
            pid=15, ppid=10, argv=("/bin/sh", "-c", "exec claude")
        )
        root = ProcessCandidate(pid=20, ppid=15, argv=("claude", "--resume", SESSION))
        processes = _fake_processes(shim, intermediate, root)

        roots = scan_claude_roots(SESSION, processes=processes)

        assert roots == (root,)

    def test_two_unrelated_matching_roots_are_genuinely_ambiguous(self) -> None:
        first = ProcessCandidate(pid=30, ppid=1, argv=("claude", "--resume", SESSION))
        second = ProcessCandidate(pid=40, ppid=1, argv=("claude", "--resume", SESSION))
        processes = _fake_processes(first, second)

        roots = scan_claude_roots(SESSION, processes=processes)
        assert set(roots) == {first, second}

        with pytest.raises(ClaudeRootAmbiguous) as excinfo:
            live_claude_root(SESSION, processes=processes)
        assert excinfo.value.session_id == SESSION
        assert set(excinfo.value.candidates) == {first, second}

    def test_a_session_id_only_inside_a_settings_path_token_never_matches(self) -> None:
        embedded = ProcessCandidate(
            pid=50,
            ppid=1,
            argv=(
                "/Users/x/.local/bin/claude",
                "--settings",
                f"/tmp/{SESSION}/settings.json",
            ),
        )
        processes = _fake_processes(embedded)

        assert scan_claude_roots(SESSION, processes=processes) == ()
        assert live_claude_root(SESSION, processes=processes) is None

    def test_a_process_naming_a_different_session_never_matches(self) -> None:
        foreign = ProcessCandidate(
            pid=60, ppid=1, argv=("claude", "--resume", OTHER_SESSION)
        )
        processes = _fake_processes(foreign)

        assert scan_claude_roots(SESSION, processes=processes) == ()
        assert live_claude_root(SESSION, processes=processes) is None

    def test_no_matching_process_returns_no_root(self) -> None:
        processes = _fake_processes()
        assert scan_claude_roots(SESSION, processes=processes) == ()
        assert live_claude_root(SESSION, processes=processes) is None


class TestLiveClaudeRootArgv:
    def test_returns_the_roots_argv(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import hermes_orchestrator.process_identity as process_identity_module

        root = ProcessCandidate(
            pid=20, ppid=10, argv=("/Users/x/.local/bin/claude", "--resume", SESSION)
        )
        monkeypatch.setattr(
            process_identity_module,
            "live_claude_root",
            lambda session_id, **kwargs: root,
        )

        assert live_claude_root_argv(SESSION) == list(root.argv)

    def test_returns_empty_on_no_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import hermes_orchestrator.process_identity as process_identity_module

        monkeypatch.setattr(
            process_identity_module,
            "live_claude_root",
            lambda session_id, **kwargs: None,
        )

        assert live_claude_root_argv(SESSION) == []

    def test_returns_empty_on_ambiguity_and_logs_pids_only(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import hermes_orchestrator.process_identity as process_identity_module

        candidates = (
            ProcessCandidate(pid=30, ppid=1, argv=("claude", "--resume", SESSION)),
            ProcessCandidate(pid=40, ppid=1, argv=("claude", "--resume", SESSION)),
        )

        def _raise(session_id: str, **kwargs: object) -> ProcessCandidate | None:
            raise ClaudeRootAmbiguous(session_id, candidates)

        monkeypatch.setattr(process_identity_module, "live_claude_root", _raise)

        assert live_claude_root_argv(SESSION) == []

        captured = capsys.readouterr()
        assert "30" in captured.err
        assert "40" in captured.err
        assert SESSION in captured.err


class TestNamesSeatSession:
    def test_a_wrapper_whose_argv_packs_the_launch_text_into_one_token_never_matches(
        self,
    ) -> None:
        wrapper_argv = ("/bin/zsh", "-lc", f"claude --resume {SESSION}")
        assert names_seat_session(wrapper_argv, SESSION) is False

    def test_a_direct_claude_launch_naming_the_session_matches(self) -> None:
        argv = ("/Users/x/.local/bin/claude", "--resume", SESSION)
        assert names_seat_session(argv, SESSION) is True

    def test_the_session_id_must_be_the_selector_flags_own_slot(self) -> None:
        argv = (
            "/Users/x/.local/bin/claude",
            "--settings",
            f"/tmp/{SESSION}/settings.json",
        )
        assert names_seat_session(argv, SESSION) is False


def test_seat_session_named_reads_the_session_a_claude_launch_names() -> None:
    """INFRA-430: the same recognizer as ``names_seat_session``, asked
    "whose seat is this process?" so the hub can address a foreign
    sidecar identity finding to the lead that actually hosts it."""

    from hermes_orchestrator.process_identity import seat_session_named

    session = "dd1dd2b4-fb6c-41e0-8f6d-ce75728f6174"
    # cmux's own post-restart restore, and a Harness managed launch.
    assert (
        seat_session_named(
            ("/Users/x/.local/bin/claude", "--resume", session, "--model", "x")
        )
        == session
    )
    assert seat_session_named(("env", "claude", "--session-id", session)) == session
    # A shell wrapper packs the launch into one token; a non-claude
    # process and a claude launch without a selector name nobody.
    assert seat_session_named(("zsh", "-lc", f"claude --resume {session}")) is None
    assert seat_session_named(("node", "worker.js", "--resume", session)) is None
    assert seat_session_named(("/Users/x/.local/bin/claude", "--continue", "x")) is None
    assert seat_session_named(()) is None
    # The TypeScript twin (seat-identity.ts hostSessionFromCommand) takes
    # a selector's token only when it is a session uuid, and lowercases
    # it; these two must agree token for token or they will drift.
    assert seat_session_named(("claude", "--resume", "latest")) is None
    assert seat_session_named(("claude", "--resume", "--model", "fable")) is None
    assert (
        seat_session_named(("claude", "--resume", session.upper(), "--model", "x"))
        == session
    )


def test_both_seat_recognizers_are_the_same_rule() -> None:
    """INFRA-430 correction ec769a6c: ``seat_session_named`` no longer
    carries its own copy of ``names_seat_session``'s recognizer -- both
    ask ``_selected_sessions``. The two must therefore agree on every
    argv shape the recognizer decides: the executable check, the
    argv-boundary (selector-flag slot) check, and the wrapper case.
    """

    from hermes_orchestrator.process_identity import seat_session_named

    session = "11111111-2222-4333-8444-555555555555"
    shapes: tuple[tuple[str, ...], ...] = (
        ("claude", "--resume", session),
        ("/Users/x/.local/bin/claude", "--resume", session, "--model", "x"),
        ("env", "claude", "--session-id", session),
        ("zsh", "-lc", f"claude --resume {session}"),
        ("node", "worker.js", "--resume", session),
        ("claude", "--continue", session),
        ("claude", "--settings", f"/tmp/{session}/settings.json"),
        (),
    )
    for argv in shapes:
        assert names_seat_session(argv, session) is (
            seat_session_named(argv) == session
        ), argv

    # Where they intentionally differ, they differ only in what they ask
    # OF a selected token, never in which token is selected: a selector
    # slot holding something that is not a session uuid names nobody for
    # the hub's "whose seat is this?" question, while the predicate still
    # answers the caller's own exact-string question about it.
    assert names_seat_session(("claude", "--resume", "latest"), "latest") is True
    assert seat_session_named(("claude", "--resume", "latest")) is None


def test_a_codex_seat_is_named_by_its_harness_profile() -> None:
    """Codex seats: ``codex -p harness-<seat uuid>`` names the HARNESS seat
    session, the twin of ``seat-identity.ts``'s Codex case. A resumed
    seat's trailing native Codex id is never read as the session."""

    from hermes_orchestrator.process_identity import (
        names_seat_session,
        seat_session_named,
    )

    seat = "dd1dd2b4-fb6c-41e0-8f6d-ce75728f6174"
    native = "01a0ee35-6849-7351-912d-2b945ff3e760"
    codex = "/opt/codex/vendor/aarch64-apple-darwin/bin/codex"
    bypass = "--dangerously-bypass-approvals-and-sandbox"

    fresh = (codex, "-p", f"harness-{seat}", bypass)
    resumed = (codex, "-p", f"harness-{seat.upper()}", bypass, "resume", native)
    assert seat_session_named(fresh) == seat
    assert seat_session_named(resumed) == seat
    assert names_seat_session(fresh, seat) is True
    assert names_seat_session(resumed, native) is False
    assert seat_session_named(("codex", "--profile", f"harness-{seat}")) == seat

    assert seat_session_named((codex, "-p", f"work-{seat}", bypass)) is None
    assert seat_session_named((codex, "-p", "harness-latest", bypass)) is None
    assert seat_session_named(("/bin/mycodex", "-p", f"harness-{seat}", "x")) is None
    assert seat_session_named((codex, "resume", seat, "x")) is None
    assert seat_session_named(("zsh", "-lc", f"codex -p harness-{seat}")) is None
