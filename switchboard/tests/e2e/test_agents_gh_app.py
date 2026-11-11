"""036: agents' gh signs in with a per-task GitHub App installation token
(core/agent_gh.AppTokenCredential), never the daemon's login, when
`github_app` is set (spec 2026-11-11-036, Tests 1-7).

One GhWorld (`app` full access, `lib` not; GH_TOKEN of the operator in the
env) with `github_app` set and GitHub's token API an httpx.MockTransport
(`agent_gh.TRANSPORT`): no network.

Failure modes written down before the code:
1. the run still gets the daemon's login (GH_CONFIG_DIR, an allowRead of
   the gh dir), or the operator's GH_TOKEN, instead of the minted token;
2. the mint asks for too much: another repo, `contents: write`, an `act`
   permission on a `read` run; or the JWT is not the App's (iss, exp);
3. a token leaks: into the artifact, an event, a log or the worktree;
4. the cache serves another task's token, or a token about to expire;
5. a failed or wrong answer (500, another repo, wider permissions, an
   expired token) still gives gh, or falls back to the daemon's login;
6. a GitHub outage is asked again at every open (no backoff);
7. the key is readable: not in denyRead, or the guard lets a Bash line
   name it;
8. doctor still lists the gh-login-file risk, or says nothing of a bad key.
"""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from switchboard import config as config_mod
from switchboard import doctor
from switchboard.core import agent_gh
from switchboard.doctor import CommandResult
from switchboard.runtimes import gh_guard
from tests.e2e.fa_harness import GH_TOKEN, effective_env
from tests.e2e.gh_harness import GhWorld
from tests.e2e.m4_harness import SLUG
from tests.e2e.test_full_access import write_config

ARTIFACT = "agents_gh_app"
APP_ID, INSTALLATION = 4242, 777
READ = {
    "contents": "read", "pull_requests": "read", "issues": "read",
    "actions": "read", "checks": "read", "metadata": "read",
}  # fmt: skip
ACT = {**READ, "pull_requests": "write", "issues": "write", "actions": "write"}


def key_pair(path: Path) -> rsa.RSAPublicKey:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    return key.public_key()


class TokenApi:
    """GitHub's `POST /app/installations/{id}/access_tokens`."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.mode = "ok"
        self.minted: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        auth = request.headers.get("authorization", "")
        self.calls.append({"path": request.url.path, "auth": auth, "body": body})
        if self.mode == "500":
            return httpx.Response(500, json={"message": "boom"})
        token = f"ghs_{len(self.minted):04d}" + "Z" * 32
        self.minted.append(token)
        repo = f"octo/{body['repositories'][0]}"
        if self.mode == "wrong repo":
            repo = "octo/lib"
        perms = dict(body["permissions"])
        if self.mode == "wider":
            perms["contents"] = "write"
        expires = time.time() + (-5 if self.mode == "expired" else 3600)
        return httpx.Response(
            201,
            json={
                "token": token,
                "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires)),
                "permissions": perms,
                "repositories": [{"full_name": repo}],
            },
        )


def app_facts(w: GhWorld, run_id: str, key: Path, token: str) -> dict:
    options = w.claude_client(run_id).options
    env = effective_env(options)
    fs = (options.sandbox or {}).get("filesystem", {})
    return {
        "GH_TOKEN is the minted token": env.get("GH_TOKEN") == token,
        "not the operator's GH_TOKEN": env.get("GH_TOKEN") != GH_TOKEN,
        "GITHUB_TOKEN blank": env.get("GITHUB_TOKEN") == "",
        "no GH_CONFIG_DIR": not env.get("GH_CONFIG_DIR"),
        "sandboxed": options.sandbox is not None,
        "allowRead has the gh dir": str(w.gh_dir) in fs.get("allowRead", []),
        "denyRead has the gh dir": str(w.gh_dir) in fs.get("denyRead", []),
        "denyRead has the key": str(key) in fs.get("denyRead", []),
    }


def test_agents_gh_app(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    key = tmp_path / "app.pem"
    public = key_pair(key)
    api = TokenApi()
    monkeypatch.setattr(agent_gh, "TRANSPORT", httpx.MockTransport(api))
    monkeypatch.setattr(agent_gh, "_MINTERS", {})
    w = GhWorld(tmp_path, monkeypatch)
    w.edit_settings(
        github_app={
            "app_id": APP_ID, "installation_id": INSTALLATION,
            "private_key_path": str(key),
        }
    )  # fmt: skip
    w.start()
    try:
        assert w.config.settings.github_app is not None
        # 1. the planner reads and the builder acts, each on its own token
        planner = w.start_on("Planner on app (036)", "app", mode="plan")["id"]
        task, builder = w.manual_builder("Queue 036 (app token)")
        assert w.gh_of(planner) == ["read", None]
        assert w.gh_of(builder) == ["act", None]
        p_token, b_token = api.minted[0], api.minted[1]
        planner_facts = app_facts(w, planner, key, p_token)
        assert planner_facts == {
            "GH_TOKEN is the minted token": True, "not the operator's GH_TOKEN": True,
            "GITHUB_TOKEN blank": True, "no GH_CONFIG_DIR": True, "sandboxed": True,
            "allowRead has the gh dir": False, "denyRead has the gh dir": True,
            "denyRead has the key": True,
        }, planner_facts  # fmt: skip
        builder_facts = app_facts(w, builder, key, b_token)
        assert builder_facts["GH_TOKEN is the minted token"], builder_facts
        assert builder_facts["no GH_CONFIG_DIR"] and not builder_facts["sandboxed"]
        spec = w.spec(builder)
        assert spec.gh.credential.describe() == agent_gh.APP_SOURCE == "github_app"
        assert spec.gh.registered_slugs == (SLUG,)  # D6: the task's repo only
        assert b_token not in repr(spec.gh.credential)
        events = w.run_events(builder, agent_gh.ACCESS_EVENT)
        assert events == [
            {"level": "act", "login_source": "github_app", "own_pr": None}
        ], events
        w.record(
            "1 the planner reads and the builder acts on minted tokens; no gh dir",
            planner=w.gh_of(planner), planner_env=planner_facts,
            builder=w.gh_of(builder), builder_env=builder_facts,
            registered=list(spec.gh.registered_slugs), events=events,
        )  # fmt: skip

        # 2. the mint: the App's JWT, the installation, one repo, the level's
        # permissions, never contents: write
        assert len(api.calls) == 2, api.calls
        bodies = []
        for call in api.calls:
            assert call["path"] == f"/app/installations/{INSTALLATION}/access_tokens"
            scheme, token = call["auth"].split(" ", 1)
            claims = jwt.decode(token, public, algorithms=["RS256"])
            assert scheme == "Bearer" and claims["iss"] == str(APP_ID)
            assert 0 < claims["exp"] - claims["iat"] <= 600
            bodies.append(call["body"])
        assert bodies == [
            {"repositories": ["app"], "permissions": READ},
            {"repositories": ["app"], "permissions": ACT},
        ], bodies
        w.record("2 the mint asks for one repo and the level's permissions",
                 bodies=bodies)  # fmt: skip

        # 3. no token in the store, the worktree or the artifact
        rows = w.call(lambda: w.core.conn.execute("SELECT * FROM events").fetchall())
        dump = "\n".join(str(tuple(r)) for r in rows)
        assert "ghs_" not in dump
        tree = Path(w.call(w.core.get_task, task).worktree or tmp_path / "none")
        if tree.exists():
            for p in tree.rglob("*"):
                if p.is_file() and ".git" not in p.parts:
                    assert "ghs_" not in p.read_text(errors="ignore"), p

        # 4. the cache: the next open reuses the task's token; one about to
        # expire is minted again
        n = len(api.calls)
        assert w.spec(builder).gh.credential.env()["GH_TOKEN"] == b_token
        assert len(api.calls) == n
        later = time.time() + 3600 - agent_gh.REFRESH_MARGIN + 1
        monkeypatch.setattr(agent_gh, "_clock", lambda: later)
        fresh = w.spec(builder).gh.credential.env()["GH_TOKEN"]
        assert fresh != b_token and len(api.calls) == n + 1
        monkeypatch.setattr(agent_gh, "_clock", time.time)
        w.record("4 a token is reused per task, and minted again near expiry",
                 reused=True, reminted=True)  # fmt: skip

        # 5, 6. fail closed: no gh, never the daemon's login; a failure is
        # not asked again for FAIL_BACKOFF
        failed = {}
        for mode in ("500", "wrong repo", "wider", "expired"):
            api.mode = mode
            other = SimpleNamespace(id=f"t_{mode.replace(' ', '_')}", repo="app",
                                    parent_id=None)  # fmt: skip
            n = len(api.calls)
            got = agent_gh.access_for(w.core, w.config, other, capability="read_only")
            again = agent_gh.access_for(w.core, w.config, other, capability="read_only")
            failed[mode] = {"gh": got, "asked again": len(api.calls) - n > 1}
            assert got is None and again is None, mode
        assert not any(v["asked again"] for v in failed.values()), failed
        api.mode = "ok"
        w.record("5 a failed or wrong mint: no gh, and not asked again at once",
                 failed=failed)  # fmt: skip

        # 7. the guard refuses a Bash line or a Read that names the key
        access = w.spec(planner).gh
        assert key in access.secret_paths and w.gh_dir in access.secret_paths
        assert gh_guard.reads_secret(f"cat {key}", access)
        assert gh_guard.tool_reads_secret("Read", {"file_path": str(key)}, access, None)
        back = agent_gh.GhAccess.from_json(access.to_json())
        assert back.secret_paths == access.secret_paths
        w.record("7 the key is in denyRead and the guard refuses naming it",
                 guarded=True)  # fmt: skip
    finally:
        w.stop()

    # 8. doctor: the App, no gh-login-file risk; a bad or loose key warns
    w.record("8 doctor", lines=doctor_lines(tmp_path, key))
    w.write_artifact(ARTIFACT)


def doctor_lines(tmp_path: Path, key: Path) -> dict:
    status = "github.com\n  ✓ Logged in to github.com account sb-bot (keyring)\n"
    repos = [{"alias": "app", "github": "octo/app"}]

    def runner(argv: list[str]) -> CommandResult:
        return CommandResult(0, status, "")

    def line(name: str, key_path: Path) -> list:
        app = {"app_id": APP_ID, "installation_id": INSTALLATION,
               "private_key_path": str(key_path)}  # fmt: skip
        cfg = write_config(
            tmp_path / f"doc-{name}",
            {"gh_config_dir": str(tmp_path / "gh"), "github_app": app}, repos,
        )  # fmt: skip
        assert key_path in cfg.sandbox_deny_read()
        [c] = doctor.agents_gh_checks(cfg, runner)
        verdict = "WARN" if c.warn else ("ok" if c.ok else "FAIL")
        return [verdict, c.detail.replace(str(tmp_path), "<tmp>")]

    ok = line("ok", key)
    assert ok[0] == "ok" and doctor.AGENTS_GH_RISK not in ok[1], ok
    assert ok[1].startswith(
        f"agents use a per-task GitHub App token (app {APP_ID}, installation"
        f" {INSTALLATION}; the task's repo only, at most 1 h) on full-access repos:"
        " app"
    ), ok
    assert "as sb-bot" in ok[1]
    bad = tmp_path / "bad.pem"
    bad.write_text("not a key")
    bad.chmod(0o600)
    broken = line("bad", bad)
    assert broken[0] == "WARN" and "cannot sign" in broken[1], broken
    missing = line("missing", tmp_path / "nope.pem")
    assert missing[0] == "WARN" and "cannot sign" in missing[1], missing
    key.chmod(0o640)
    loose = line("loose", key)
    key.chmod(0o600)
    assert loose[0] == "WARN" and f"chmod 600 {tmp_path}" not in loose[1]
    assert "chmod 600 <tmp>/app.pem" in loose[1], loose
    return {"ok": ok, "bad key": broken, "missing key": missing, "loose key": loose}


def test_no_github_app_keeps_the_daemon_login(tmp_path, monkeypatch) -> None:
    """Absent config: today's ConfigDirCredential, and no mint at all."""
    monkeypatch.setattr(config_mod, "MACOS", True)
    api = TokenApi()
    monkeypatch.setattr(agent_gh, "TRANSPORT", httpx.MockTransport(api))
    gh = tmp_path / "gh"
    cfg = write_config(tmp_path / "c", {"gh_config_dir": str(gh)},
                       [{"alias": "app", "github": "octo/app"}])  # fmt: skip
    task = SimpleNamespace(id="t_x", repo="app", parent_id=None)
    access = agent_gh.access_for(None, cfg, task, capability="read_only")
    assert access is not None and api.calls == []
    assert isinstance(access.credential, agent_gh.ConfigDirCredential)
    assert access.credential.env()["GH_CONFIG_DIR"] == str(gh)
    assert access.credential.env()["GH_TOKEN"] == ""  # blanked, as before
