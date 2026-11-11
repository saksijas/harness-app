from switchboard.pr_review import markers


def test_marker_names() -> None:
    assert markers.AGENT_MARKERS == ("switchboard-pr-review", "harness-pr-review")
    assert markers.WRITE_MARKER == "switchboard-pr-review"


def test_marker_line() -> None:
    assert (
        markers.marker_line("abc123", "rel-1")
        == "<!-- switchboard-pr-review sha=abc123 release=rel-1 -->"
    )


def test_finding_marker() -> None:
    assert markers.finding_marker("F3") == "<!-- switchboard-pr-review finding=F3 -->"


def test_is_agent_body_reads_both_markers() -> None:
    assert markers.is_agent_body("hi\n<!-- switchboard-pr-review sha=a release=b -->")
    assert markers.is_agent_body("<!-- harness-pr-review sha=a release=b -->")
    assert markers.is_agent_body(markers.finding_marker("F1"))


def test_is_agent_body_rejects_others() -> None:
    assert not markers.is_agent_body("plain review text")
    assert not markers.is_agent_body("switchboard-pr-review without a comment")
    assert not markers.is_agent_body("<!-- other-marker sha=a -->")
