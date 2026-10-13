"""M4L scenario 5: auth and secrecy (plan Task 14; spec U5, L7, §3.2).

Two worlds, one artifact (`m4l_auth`, `worlds.off` and `worlds.key`):

- off: no `linear_config_dir`: `GET /api/linear` says off with the fix,
  every other Linear route is 409, and M4 works unchanged (a dashboard
  delivery reaches its plan gate).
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

import dataclasses
import json
import logging
import sys

from switchboard.core.workspace_env import IDENTITY_NAMES  # P1 Task 1
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.env import codex_env, scrubbed_overrides
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow.validation import CommandSpec, SandboxCheckRunner
from tests.e2e.m4_harness import ARTIFACTS, write_world_artifact
from tests.e2e.m4l_harness import (
    KEY,
    LinearWorld,
    assert_no_key,
    plan_to_gate,
    recorded_texts,
)

ART = "m4l_auth"
NEW_KEY = "lin_api_" + "N" * 40
LEAK_NAMES = ("LINEAR_API_KEY", "SWITCHBOARD_LINEAR_API_KEY", "LINEAR_WORKSPACE_TOKEN")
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
        # M4 unchanged: a dashboard delivery reaches its plan gate.
        w.admit("Queue answers 409", "Make POST /queue answer 409.")
        gate = plan_to_gate(w, set())
        assert gate["body"]["gate"] == "plan"
        assert w.telegram_texts() == ["🧭 Queue answers 409 · delivery"]
        assert w.linear_fake.requests == []
        w.checkpoint(
            "1 Linear off: the API says so, M4 works",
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


def test_m4l_auth_key(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    for name in LEAK_NAMES:
        monkeypatch.setenv(name, KEY)
    w = LinearWorld(tmp_path, monkeypatch)
    w.start()
    try:
        api = Api(w)
        issue = w.issue("Refuse queueing a locked task")
        w.poll()
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        run = w.wait(lambda: w.run_of(plan), "the plan run row")
        spec, prompt = _spec_of(w, run["id"])
        # P1 Task 1: RunSpec.env holds the run identity names and nothing else
        assert set(spec.env) <= set(IDENTITY_NAMES)
        # end P1 Task 1
        assert KEY not in repr(spec) and KEY not in prompt

        # Claude: the SDK merges {**os.environ, **options.env}: blanked.
        opts = ClaudeRuntime.for_config(w.config).isolation(
            spec.config_dir, spec.git_dir
        )
        assert all(opts["env"][n] == "" for n in LEAK_NAMES)
        assert KEY not in json.dumps(opts, default=str)
        assert all(scrubbed_overrides()[n] == "" for n in LEAK_NAMES)
        # Codex: an allowlist.
        cenv = codex_env(spec.config_dir)
        assert not any(n.startswith(("LINEAR_", "SWITCHBOARD_LINEAR_")) for n in cenv)
        assert KEY not in json.dumps(cenv)
        # The key dir is denied to every sandboxed command.
        deny = [str(p) for p in w.config.sandbox_deny_read()]
        assert str(w.key_dir) in deny
        cmd = CommandSpec("unit", (sys.executable, "-V"), ".", 60, True, False)
        launches = {
            mode: SandboxCheckRunner(w.config, mode).launch(w.repo_path, cmd)
            for mode in ("macos", "linux")
        }
        launches["direct (test runner)"] = w.check_runner.launch(w.repo_path, cmd)
        for mode, launch in launches.items():
            assert not any(n.startswith("LINEAR_") for n in launch.env), mode
            assert KEY not in json.dumps([launch.argv, launch.env]), mode
        real_dir = str(w.key_dir.resolve())
        assert any(real_dir in a for a in launches["macos"].argv)
        assert real_dir in launches["linux"].argv
        w.checkpoint(
            "1 the plan run: no worker sees the key",
            spec_fields=sorted(f.name for f in dataclasses.fields(spec)),
            claude_env={n: opts["env"][n] for n in LEAK_NAMES},
            codex_env=sorted(cenv),
            check_env={m: sorted(lch.env) for m, lch in launches.items()},
        )

        # The key is revoked in Linear: one notice, polling paused.
        w.linear_fake.revoke_key(KEY)
        sent = len(w.telegram.sent)
        w.poll()
        w.wait(lambda: len(w.telegram.sent) > sent, "the notice")
        st = api("GET", "/api/linear").json()
        assert [st["configured"], st["signed_in"]] == [True, False]
        assert st["problem"] == "Linear rejected the API key"
        assert st["fix"] == "switchboard linear login"
        requests = len(w.linear_fake.requests)
        for _ in range(2):  # M4L final fixes (1): "Poll now" would try again
            w.poll(force=False)
            w.pump()
        assert len(w.linear_fake.requests) == requests  # paused: nothing sent
        r = api("POST", "/api/linear/deliver", json={"issue": issue.identifier})
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["reason"] == "Linear rejected the API key"
        assert len(w.linear_fake.requests) == requests
        assert w.telegram_texts()[sent:] == [NOTICE]
        w.checkpoint("2 the key revoked: paused, one notice", status=st)

        # `linear login` again: the new key is read on the next poll.
        w.write_key(NEW_KEY)
        w.poll()
        st = api("GET", "/api/linear").json()
        assert [st["configured"], st["signed_in"], st["problem"]] == [True, True, None]
        assert len(w.linear_fake.requests) > requests
        assert w.telegram_texts()[sent:] == [NOTICE]
        assert api("GET", f"/api/tasks/{w.workflow()['task_id']}").status_code == 200
        api("GET", "/api/linear/issues")
        w.checkpoint("3 a new key: resumed without a restart", status=st)

        # Linear saw both keys; nothing Switchboard recorded holds either.
        assert w.linear_fake.seen_keys == {KEY, NEW_KEY}
        texts = recorded_texts(w)
        texts["log"] = caplog.text
        texts["api"] = "\n".join(api.texts)
        assert texts["log"]  # the capture is on
        assert_no_key(texts, KEY, NEW_KEY)
        write_world_artifact(w, ART, "key")
        assert_no_key({"artifact": (ARTIFACTS / f"{ART}.e2e.json").read_text()},
                      KEY, NEW_KEY)  # fmt: skip
    finally:
        w.stop()
