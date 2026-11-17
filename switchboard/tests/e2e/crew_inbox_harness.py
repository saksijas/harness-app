"""088 T11: the Crew desk against a real daemon.

`CrewInboxWorld` is M4S's world (the real Claude runtime on a capturing SDK
client, so a manual run's env can be read) plus a platform checkout whose
`scripts/crew/crew.py` is the contract fake (tests/fixtures/
fake_crew_contract.py). The daemon runs its real adapter, the real protocol
bridge and the real jobs, API and Telegram channel against it; the fakes
sit only at the edges: Linear and Slack inside the fake crew (its files
`.fake_linear.json` and `.fake_posted.json` are what Linear and the thread
hold), gh (`FakeGh`), the Telegram Bot API and the agent runtime.

Ways the world could lie, written first:
1. a scenario change does not reach the next bridge process (the fake reads
   `.fake_crew.json` at import: each bridge call is a new process, so a
   rewrite is seen by the next call; the daemon's first refresh runs at
   start, so the world drains the jobs before a test writes anything);
2. the daemon's own scheduled refresh races a test's explicit one and the
   transcript shows its order: every read goes through `refresh()`, which
   waits for the job, and a test drains the job runner after moving the
   clock;
3. the fake accepts what crew would refuse (a protocol it does not model):
   rulings, closed asks and backups are decided by the real bridge, only
   crew's functions are the fake's, so the checks here are about Switchboard
   (what it sends, stores and shows), not about crew's rules;
4. the keys reach a manual run because the fake never looks at them: the
   daemon's environment carries both keys, and the run's env is read from
   the SDK options the runtime built;
5. a dropped write looks like a pass: every write is read back from the
   fake Linear (`linear()`) and the fake thread (`thread()`);
6. quiet hours pass because the clock is where the test left it: the clock
   is moved explicitly and its ET time recorded.
"""

import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from switchboard.core import job_store
from tests.e2e.fa_harness import effective_env  # noqa: F401
from tests.e2e.m4s_harness import M4SWorld
from tests.test_crew_bridge import ask  # a comment's ask entry

FAKE = Path(__file__).parent.parent / "fixtures" / "fake_crew_contract.py"
LINEAR_KEY = "lin_api_e2e_secret_value"
SLACK_TOKEN = "xoxp-e2e-secret-value"
KEYS = {"LINEAR_API_KEY": LINEAR_KEY, "SLACK_USER_TOKEN": SLACK_TOKEN}
NOON = datetime(2026, 11, 17, 16, 0, tzinfo=UTC)  # 11:00 ET, a Tuesday

T2 = ask("c-1", "NEW-1 Q1", "Ship it?", ["Mustafa"])
T1 = ask("c-2", "NEW-1 Q2", "Name it?", ["Mustafa"], tier="T1", default="snake")


def issues(*comments: dict, ident: str = "NEW-1") -> list[dict]:
    return [{"identifier": ident, "comments": list(comments)}]


class CrewInboxWorld(M4SWorld):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        scenario: dict,
        person: str = "Mustafa",
        **kw: Any,
    ):
        super().__init__(tmp_path, monkeypatch, claude="capture", **kw)
        self.platform = tmp_path / "platform"
        (self.platform / "scripts" / "crew").mkdir(parents=True)
        shutil.copy(FAKE, self.platform / "scripts" / "crew" / "crew.py")
        subprocess.run(["git", "init", "-q", str(self.platform)], check=True)
        self.set_scenario(scenario)
        for name, value in KEYS.items():
            monkeypatch.setenv(name, value)
        self.clock.now = NOON
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        data["repos"].append(
            {"alias": "platform", "path": str(self.platform),
             "github": "jo-solutions/platform"}
        )  # fmt: skip
        path.write_text(yaml.safe_dump(data))
        self.edit_settings(
            crew_platform={
                "enabled": True,
                "repo": "platform",
                "person": person,
                "python": sys.executable,
                "timeout_s": 30,
            }
        )

    # --- the fake crew's files ---------------------------------------------

    def set_scenario(self, scenario: dict, reset: bool = False) -> None:
        """Write the scenario; `reset` forgets the comments written so far
        (the fake reads Linear from its own file once it exists)."""
        if self.client is not None:  # a job still reading would see the new one
            self.wait(
                lambda: not self.rows("SELECT 1 FROM jobs WHERE status = 'running'"),
                "the running jobs to end",
            )
            self.drain()
        if reset:
            (self.platform / ".fake_linear.json").unlink(missing_ok=True)
        (self.platform / ".fake_crew.json").write_text(json.dumps(scenario))

    def _file(self, name: str, default: Any) -> Any:
        path = self.platform / name
        return json.loads(path.read_text()) if path.exists() else default

    def linear(self) -> list[str]:
        """The comments the daemon wrote through crew, oldest first."""
        return [
            c["body"]
            for i in self._file(".fake_linear.json", [])
            for c in i["comments"]
            if "body" in c
        ]

    def thread(self) -> list[str]:
        """The lines posted to the Slack thread."""
        return [line for line, _key in self._file(".fake_posted.json", [])]

    def crew_reads(self) -> int:
        path = self.platform / ".fake_called"
        return len(path.read_text().split()) if path.exists() else 0

    # --- the daemon --------------------------------------------------------

    def start(self) -> Any:
        client = super().start()
        from tests.test_crew_verdicts import HEAD, FakeGh  # noqa: F401

        self.gh = FakeGh()
        self.manager.gh_runner = self.gh  # read per call by the API's refresh
        # the daemon's own first reads (the refresh and the sitting job) have
        # run before a test writes anything
        for name in ("crew_platform.refresh", "crew_platform.sitting"):
            self.wait(
                lambda n=name: self.call(self.core.get_kv, f"jobs.{n}.last_run"),
                f"the {name} job's first run",
            )
        self.drain()
        return client

    def drain(self) -> None:
        self.call(self.app.state.jobs.drain)

    def rows(self, sql: str, *args: Any) -> list[dict]:
        return [
            dict(r)
            for r in self.call(lambda: self.core.conn.execute(sql, args).fetchall())
        ]

    def job(self, job_id: str, seconds: float = 20) -> job_store.Job:
        def done() -> job_store.Job | None:
            j = self.call(job_store.get, self.core, job_id)
            return j if j is not None and j.status in ("done", "failed") else None

        return self.wait(done, f"job {job_id}", seconds)

    # --- acting ------------------------------------------------------------

    def refresh(self) -> job_store.Job:
        """Read now (the desk's Refresh); waits for the job."""
        self.drain()
        r = self.api("POST", "/api/crew-platform/refresh")
        assert r.status_code == 202, r.text
        return self.job(r.json()["job_id"])

    def inbox(self, person: str | None = None) -> dict:
        r = self.api(
            "GET", "/api/crew-platform/inbox" + (f"?person={person}" if person else "")
        )
        assert r.status_code == 200, r.text
        return r.json()

    def rule(
        self, ask_id: str, answer: str = "", how: str = "in-writing"
    ) -> job_store.Job:
        r = self.api(
            "POST", "/api/crew-platform/rule",
            json={"ask_id": ask_id, "answer": answer, "how": how},
        )  # fmt: skip
        assert r.status_code == 202, r.text
        return self.job(r.json()["job_id"])

    def ids(self, inbox: dict) -> dict[str, list[str]]:
        return {
            g: [a["ask_id"] or a["question"] for a in v]
            for g, v in inbox["groups"].items()
            if v
        }

    def cards(self) -> list[dict]:
        kinds = ("T2:", "T1-past:", "T1-unreadable:", "alarm:")
        return [m for m in self.telegram.sent if m["text"].startswith(kinds)]
