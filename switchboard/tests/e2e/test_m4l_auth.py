"""M4L scenario 5: auth and secrecy (plan Task 14; spec U5, L7, §3.2).

031 Task 14: the key world drove a Linear delivery's plan run; it went with
Deliver (no tracker token reaches any worker, for every intake source:
tests/test_rule_of_two.py::test_tracker_tokens_never_reach_a_worker).

One world, one artifact (`m4l_auth`, `worlds.off`):

- off: no `linear_config_dir`: `GET /api/linear` says off with the fix,
  and every other Linear route is 409.
- key: the key file is the only credential. With `LINEAR_API_KEY`,
  `SWITCHBOARD_LINEAR_API_KEY` and another `LINEAR_*` name set in the
  daemon's environment (holding the key itself), no worker can see them:
  the Claude options env blanks them (`ClaudeRuntime.isolation`, the
  `isolation_options` a run's spec gets), `codex_env` drops them, both
  laptop check sandboxes (macOS profile, bwrap argv) and their launch env
  have none of them and deny the key dir, and the dir is in
  `sandbox_deny_read()`. (`RunSpec` has no `env` field: plan drift; the
  FakeRuntime's spec and prompt are searched for the key instead.) Then the
  key is revoked in Linear (HTTP 401): polling pauses with one Telegram
  notice, `GET /api/linear` says signed out with "switchboard linear
  login"; a new key in the key file resumes on the next poll.

Secrecy: neither key appears in the database (every table, `iterdump`,
events included), the captured log, any API response of the scenario, the
Telegram fake, the orchestrator's prompts, any agent prompt or RunSpec, or
the artifact, although Linear saw both.

Failure modes: Linear's absence breaking M4; a key reaching a worker
environment, a sandboxed check or a log line; a poll loop hammering Linear
with a rejected key; a notice per poll; a rotated key that needs a restart.
"""


from switchboard.runtimes.fake import FakeRuntime
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4l_harness import (
    LinearWorld,
)

ART = "m4l_auth"
NOTICE = (
    "Linear rejected the API key; Switchboard stopped reading Linear. "
    "Fix: switchboard linear login"
)


class Api:
    """`w.api`, keeping every response body of the scenario."""

    def __init__(self, w: LinearWorld) -> None:
        self.w = w
        self.texts: list[str] = []

    def __call__(self, method: str, path: str, json: object = None):
        r = self.w.api(method, path, json=json)
        self.texts.append(f"{method} {path} {r.status_code} {r.text}")
        return r


def test_m4l_auth_off(tmp_path, monkeypatch):
    w = LinearWorld(tmp_path, monkeypatch)
    w.edit_settings(linear_config_dir=None)
    w.start()
    try:
        api = Api(w)
        assert w.linear is None
        st = api("GET", "/api/linear").json()
        assert [st["configured"], st["signed_in"]] == [False, False]
        assert st["problem"] == "Linear is off (linear_config_dir is not set)"
        assert st["fix"] == "switchboard linear login, then restart the daemon"
        off = [
            api("POST", "/api/linear/poll"),
            api("GET", "/api/linear/issues"),
            api("POST", "/api/linear/deliver", json={"issue": "ENG-1"}),
        ]
        assert [r.status_code for r in off] == [409, 409, 409]
        assert {r.json()["detail"] for r in off} == {"Linear is off"}
        # 031 Task 14: Linear's absence changes nothing else (was: a
        # dashboard delivery reaches its plan gate; Deliver went with B)
        assert w.linear_fake.requests == []
        w.record(
            "1 Linear off: the API says so",
            api=[t.split(" ", 3)[:3] for t in api.texts],
            status=st,
        )
        write_world_artifact(w, ART, "off")
    finally:
        w.stop()


def _spec_of(w: LinearWorld, run_id: str):
    for rt in w.runtimes.values():
        if isinstance(rt, FakeRuntime):
            for spec, prompt in rt.started:
                if spec.run_id == run_id:
                    return spec, prompt
    raise AssertionError(f"no started run {run_id}")


