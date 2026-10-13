"""P1 Task 4 (roadmap 018 W4): doctor's three isolation WARN lines.

Ways it can fail, written before the code:
1. a secret-looking copy-list entry (.env, id_rsa, *.pem, anything named
   secret/credential) raises no WARN, or `.env.test` (the advice) raises one;
2. a hard-coded port in a hook or check argv (localhost:5432, --port 8080,
   -p 80:80) raises no WARN, or `$SB_PORT_BASE` in an argv raises one;
3. `after_create` without `before_remove` raises no WARN, or a repo that has
   both (or neither) raises one;
4. a clean repo gets any `isolation` line, a WARN turns into a FAIL, or a WARN
   has no `; fix:` text.
"""

import yaml

from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.m4s_security_harness import run_cli

ARTIFACT = "p1_doctor_isolation"


def _lines(out: str) -> list[str]:
    return [ln.strip() for ln in out.splitlines() if "isolation " in ln]


def test_doctor_isolation_warnings(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    path = w.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    dirty = data["repos"][0]
    dirty.update(
        alias="dirty",
        workspace={"copy": [".env", "keys/id_rsa_ci", "certs/site.pem", ".env.test"]},
        hooks=[
            {
                "name": "db",
                "phase": "after_create",
                "run": ["sh", "-c", "createdb app --port 5432"],
            }
        ],
    )
    clean = {k: v for k, v in dirty.items() if k not in ("workspace", "hooks")}
    clean["alias"] = "clean"
    clean["hooks"] = [
        {
            "name": "up",
            "phase": "after_create",
            "run": ["sh", "-c", "mk $SB_PORT_BASE"],
        },
        {"name": "down", "phase": "before_remove", "run": ["sh", "-c", "rm-it"]},
    ]
    data["repos"] = [dirty, clean]
    path.write_text(yaml.safe_dump(data))

    _, out, _ = run_cli("doctor", "--config", str(w.cfg))
    lines = _lines(out)
    assert len(lines) == 3, out
    assert all("WARN" in ln for ln in lines), lines
    assert all("; fix: " in ln for ln in lines), lines
    assert not any("clean" in ln for ln in lines)
    joined = "\n".join(lines)
    for fix in (
        "; fix: copy only non-secret files (e.g. .env.test); secrets stay out of "
        "worktrees",
        "; fix: use $SB_PORT_BASE (+0..9)",
        "; fix: add a before_remove hook that drops what after_create creates",
    ):
        assert fix in joined
    assert ".env.test," not in joined and "keys/id_rsa_ci" in joined
    w.record("1 one repo trips all three, the clean one none", lines=lines)
    write_world_artifact(w, ARTIFACT, "doctor")
