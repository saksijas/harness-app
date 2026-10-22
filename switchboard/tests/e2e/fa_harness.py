"""The full-access end-to-end harness (full-access mode, t_89d034dd7471).

`FullAccessWorld` is the Pair capture world (`PairGuardWorld`: the real
ClaudeRuntime with its real `can_use_tool` and PreToolUse hook, the real
CodexRuntime against the scripted app-server, the real RunManager) with:

- `full_access`: the knob. None (the default) leaves `full_access` out of
  switchboard.yaml, so the default in code applies (a macOS laptop's:
  `config.MACOS` is set True); True or False writes it.
  M4's world writer pins `full_access: false` for every other world; this
  one takes the pin out again.
- `app` (inherits the knob) and `lib` (a second clone, `full_access: false`
  and `yolo: true`: today's graded mode, the positive control).
- the operator's environment: SSH_AUTH_SOCK, GH_TOKEN and a model key set
  in the daemon's own environment, so a test can read what a run's env
  passes through or blanks (`effective_env`).
- `codex_envs`: the environment each Codex app-server was started with
  (captured at `CodexRuntime._connection`, the process boundary).
"""

import os
from pathlib import Path
from typing import Any

import yaml

from switchboard import config as config_mod
from switchboard.runtimes.codex import CodexRuntime
from tests.e2e.m4_harness import git
from tests.e2e.pair_harness import PairGuardWorld

ACCOUNTS = ("claude-a", "claude-b", "claude-c", "claude-d", "claude-e", "codex-a")
SSH_SOCK = "/tmp/fa-agent.sock"
GH_TOKEN = "gho_fullaccess_test_token"
MODEL_KEY = "sk-ant-fullaccess-test"


def effective_env(options: Any) -> dict[str, str]:
    """The env the Claude CLI gets: the SDK merges {**os.environ, **env}."""
    return {**os.environ, **(options.env or {})}


class FullAccessWorld(PairGuardWorld):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: Any,
        *,
        full_access: bool | None = None,
        **kw: Any,
    ) -> None:
        kw.setdefault("codex_runtime", "app_server")
        kw.setdefault("accounts", ACCOUNTS)
        super().__init__(tmp_path, monkeypatch, **kw)
        self.edit_settings(max_concurrent_runs=8)
        # fullaccess fixes: unset is on only on a macOS laptop; this world is one
        monkeypatch.setattr(config_mod, "MACOS", True)
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.pop("full_access", None)
        if full_access is not None:
            data["full_access"] = full_access
        path.write_text(yaml.safe_dump(data))
        lib = tmp_path / "repos" / "lib"
        git("clone", "-q", str(self.bare), str(lib), cwd=tmp_path)
        self.lib_path = lib
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        data["repos"].append(
            {"alias": "lib", "path": str(lib), "full_access": False, "yolo": True}
        )
        path.write_text(yaml.safe_dump(data))
        monkeypatch.setenv("SSH_AUTH_SOCK", SSH_SOCK)
        monkeypatch.setenv("GH_TOKEN", GH_TOKEN)
        monkeypatch.setenv("ANTHROPIC_API_KEY", MODEL_KEY)
        self.codex_envs: list[tuple[str, dict[str, str]]] = []
        world = self
        real = CodexRuntime._connection

        def _connection(rt: Any, spec: Any, env: Any, *a: Any, **k: Any) -> Any:
            world.codex_envs.append((spec.run_id, dict(env)))
            return real(rt, spec, env, *a, **k)

        monkeypatch.setattr(CodexRuntime, "_connection", _connection)

    def start_on(
        self, title: str, repo: str, *, runtime: str = "claude", mode: str = "code"
    ) -> dict:
        """A manual task on `repo`, started through the API: its first run."""
        r = self.api(
            "POST",
            "/api/tasks",
            json={"title": title, "repo": repo, "start": True, "mode": mode,
                  "runtime": runtime},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        try:
            runs = self.wait(
                lambda: self.api("GET", f"/api/tasks/{tid}").json()["runs"], title
            )
        except AssertionError:
            raise AssertionError(
                f"{title}: {self.call(self.core.events_for, 'task', tid)}"
            ) from None
        return runs[0]

    def questions(self, run_id: str) -> list[list[str]]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT kind, status FROM questions WHERE run_id = ? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        )
        return [[r["kind"], r["status"]] for r in rows]

    def run_events(self, run_id: str, kind: str) -> list[dict]:
        return [
            {k: v for k, v in e.items() if k not in ("at", "kind")}
            for e in self.call(self.core.events_for, "run", run_id)
            if e["kind"] == kind
        ]

    def codex_env(self, run_id: str) -> dict[str, str]:
        found = [env for rid, env in self.codex_envs if rid == run_id]
        assert found, f"no Codex app-server started for {run_id}"
        return found[-1]
