"""077 Task 11: GET /api/pr-reviews (read-only).

Failure modes, written before the code:
1. accounts come from the wrong run or include calls without an account;
2. a missing or disabled config does not answer {"enabled": false, "items": []};
3. the output carries a config value (Slack token) or the review body;
4. the detail lacks runs, or an unknown id is not a 404.
"""

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.pr_review.store import PrReviewStore
from switchboard.web.api import api_router
from tests.test_stream import H

SECRET = "xoxb-super-secret-token"


def _yaml(enabled: bool) -> str:
    return (
        f"enabled: {str(enabled).lower()}\n"
        "repos: [octo/app]\n"
        "slack:\n"
        '  app_token: { env: "SB_T11_SLACK" }\n'
        '  bot_token: { env: "SB_T11_SLACK" }\n'
    )


def _world(config, core, tmp_path, yaml_text, reviewer=None):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    if yaml_text is not None:
        (cfg_dir / "pr-review.yaml").write_text(yaml_text)
    config._config_dir = cfg_dir  # the private attr load_config sets
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {})
    manager.pr_reviewer = reviewer  # app.py sets the daemon's service
    app = FastAPI()
    app.include_router(api_router(manager), prefix="/api")
    return TestClient(app)


def _run(
    store,
    request_id,
    run_id,
    calls,
    findings,
    *,
    url="https://github.com/octo/app/pull/7#r1",
):
    store.finish(
        request_id,
        request_state="posted",
        detail=None,
        run={
            "run_id": run_id, "request_id": request_id, "repo": "octo/app",
            "pr_number": 7, "head_sha": "abc", "release_id": run_id,
            "profile_id": "p", "profile_hash": "h", "prompts_hash": "h",
            "code_hash": "h", "outcome": "posted", "final_status": "request-changes",
            "findings_json": json.dumps(findings), "calls_json": json.dumps(calls),
            "body_markdown": "BODY-TEXT", "github_review_url": url,
            "started_at": "2026-11-11T10:00:00+00:00",
            "finished_at": "2026-11-11T10:05:00+00:00",
        },
        effects=[],
    )  # fmt: skip


@pytest.fixture
def seeded(config, core, tmp_path, monkeypatch):
    monkeypatch.setenv("SB_T11_SLACK", SECRET)
    running = SimpleNamespace(running=True, connected=True, last_event_at=None)
    client = _world(config, core, tmp_path, _yaml(True), reviewer=running)
    store = PrReviewStore(core)
    rid, _ = store.insert_request(
        source="cli", requester="u", requester_name="Ana", repo="octo/app", pr_number=7
    )
    _run(store, rid, "run-old", [{"account": "claude-z"}], [])
    _run(
        store, rid, "run-new",
        [
            {"account": "claude-a"},
            {"account": "claude-b"},
            {"account": "claude-a"},
            {"account": None},
        ],
        [{"severity": "blocking"}, {"severity": "non-blocking"}],
    )  # fmt: skip
    return client, rid


def test_list_shows_accounts_used(seeded):
    client, rid = seeded
    r = client.get("/api/pr-reviews", headers=H)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["enabled"] is True
    (item,) = got["items"]
    assert item["id"] == rid and item["repo"] == "octo/app" and item["pr_number"] == 7
    assert item["accounts"] == ["claude-a", "claude-b"]
    assert (item["findings"], item["blocking"]) == (2, 1)
    assert item["status"] == "request-changes" and item["state"] == "posted"
    assert item["requester_name"] == "Ana"
    assert item["review_url"].endswith("#r1")


def test_state_filter(seeded):
    client, _ = seeded
    assert client.get("/api/pr-reviews?state=failed", headers=H).json()["items"] == []


def test_detail_has_runs_and_404(seeded):
    client, rid = seeded
    got = client.get(f"/api/pr-reviews/{rid}", headers=H).json()
    assert [r["run_id"] for r in got["runs"]] == ["run-old", "run-new"]
    assert got["runs"][1]["accounts"] == ["claude-a", "claude-b"]
    assert client.get("/api/pr-reviews/nope", headers=H).status_code == 404


def test_no_secret_or_body_in_output(seeded):
    client, rid = seeded
    text = (
        client.get("/api/pr-reviews", headers=H).text
        + client.get(f"/api/pr-reviews/{rid}", headers=H).text
    )
    assert SECRET not in text and "BODY-TEXT" not in text


OFF = {"running": False, "connected": False, "last_event_at": None}


def test_missing_file_returns_not_set_up(config, core, tmp_path):
    client = _world(config, core, tmp_path, None)
    r = client.get("/api/pr-reviews", headers=H)
    assert r.status_code == 200
    assert r.json() == {
        "enabled": False, "configured": False, "service": OFF, "items": [],
    }  # fmt: skip
    assert client.get("/api/pr-reviews/x", headers=H).status_code == 404


# -- 077 F2/F14: the service's state; the list whenever the file exists ------------


@pytest.mark.parametrize("yaml_text", [_yaml(True), "enabled: false\nrepos: [a/b]\n"])
def test_a_reviewer_that_is_not_running_still_lists(config, core, tmp_path, yaml_text):
    """A CLI dry run is listed while the daemon's reviewer is off."""
    client = _world(config, core, tmp_path, yaml_text)
    store = PrReviewStore(core)
    rid, _ = store.insert_request(
        source="cli", requester="u", repo="octo/app", pr_number=7, state="dry_run"
    )
    got = client.get("/api/pr-reviews", headers=H).json()
    assert got["enabled"] is False and got["configured"] is True
    assert got["service"] == OFF
    assert [i["id"] for i in got["items"]] == [rid]
    assert client.get(f"/api/pr-reviews/{rid}", headers=H).status_code == 200


def test_the_running_service_state_is_shown(config, core, tmp_path, monkeypatch):
    monkeypatch.setenv("SB_T11_SLACK", SECRET)
    reviewer = SimpleNamespace(
        running=True, connected=True, last_event_at=1_762_855_200.0
    )
    client = _world(config, core, tmp_path, _yaml(True), reviewer=reviewer)
    got = client.get("/api/pr-reviews", headers=H).json()
    assert got["enabled"] is True and got["configured"] is True
    assert got["service"] == {
        "running": True,
        "connected": True,
        "last_event_at": "2025-11-11T10:00:00+00:00",
    }
    reviewer.connected = False
    got = client.get("/api/pr-reviews", headers=H).json()
    assert got["service"]["connected"] is False and got["enabled"] is True
