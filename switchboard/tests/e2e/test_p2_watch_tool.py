"""P2 Task 5: the `watch_pr` and `pr_watch_status` orchestrator tools.

Ways it can fail, written before the code:
1. a second call for the same PR starts a second watch (double notices);
2. a bad URL (wrong host, an issue URL, free text) crashes the tool or
   starts a watch instead of returning a tool error;
3. the status of an unwatched PR reads as a state instead of `not_watched`;
4. the two tools are not in the orchestrator's closed, classified tool list
   (Orchestrator repo tools: watch_pr is a user-wake tool since then).
"""

from switchboard.orchestrator import policy
from tests.e2e.p2_harness import P2World

ARTIFACT = "p2_watch_tool"
URL = "https://github.com/o/app/pull/7"


def test_orchestrator_watch_pr_tool(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        brain = w.brain

        # Orchestrator repo tools, a deliberate change: watch_pr starts Core's
        # polling, so it runs only in a user-message wake; the status stays
        # ungated.
        def call(name, args):
            return w.call(brain.call_in_wake, "user_message", name, args)

        assert "watch_pr" in policy.USER_WAKE_TOOLS
        assert "pr_watch_status" in policy.UNGATED_TOOLS
        w.record("0 watch_pr is a user-wake tool, pr_watch_status ungated",
                 tools=["watch_pr", "pr_watch_status"])  # fmt: skip
        # end Orchestrator repo tools

        out = call("pr_watch_status", {"url": URL})
        w.record("1 unwatched", result=out["content"][0]["text"])

        first = call("watch_pr", {"url": URL})
        assert not first.get("is_error"), first
        (row,) = w.watch_rows()
        assert row["origin"] == "manual" and row["state"] == "watching"
        w.record("2 first call", result=first["content"][0]["text"], row=row)

        again = call("watch_pr", {"url": "o/app#7"})
        assert '"new": false' in again["content"][0]["text"]
        assert len(w.watch_rows()) == 1
        w.record("3 second call (short form): not new",
                 result=again["content"][0]["text"])  # fmt: skip

        status = call("pr_watch_status", {"url": URL + "/files"})
        w.record("4 status", result=status["content"][0]["text"])

        bad = []
        for url in ("https://gitlab.com/o/app/pull/7", "https://github.com/o/app/issues/7",
                    "o/app", "https://github.com/o/app/pull/0", "x"):  # fmt: skip
            out = call("watch_pr", {"url": url})
            assert out["is_error"] is True, url
            bad.append([url, out["content"][0]["text"][:40]])
        assert len(w.watch_rows()) == 1
        w.record("5 bad urls are tool errors", bad=bad)
        w.record("6 calls", calls=[[c["tool"], c["is_error"]] for c in w.brain_calls])
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
