"""Permission presets over the grants API, end to end (repolish Task 23).

The picker (web/components/PresetPicker.tsx) is a shortcut: it GETs the grants,
DELETEs this repo's active stored grants one by one, then POSTs the preset's
one grant. This test makes the same calls against the real daemon and reads
back, through `grants.find` (the very check `policy.decide` makes), exactly
which (role, kind) pairs each preset covers.

Ways it can fail, written before the test:
1. a preset covers a kind its sentence does not name (Edit freely covers
   bash or other_tool; Edit and run covers other_tool), or a role it leaves out;
2. a preset covers another repo;
3. applied twice, a preset leaves two grants in force;
4. switching presets leaves the old grant in force ("Ask me first" with bash
   still allowed);
5. a pending proposal is revoked or granted by a preset change;
6. a grant that has expired is still found as covering;
7. `yolo: true` is created or revoked through the preset calls (it is
   repos.yaml only: DELETE on its config grant is refused);
8. a grant API error (an expiry in the past) changes the grants in force.
"""

from datetime import timedelta

from switchboard.core import grants
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4r_harness import M4RWorld as World

ARTIFACT = "repolish_presets"
ROLES = list(grants.ROLES)
EDIT = ["read", "edit_in_worktree"]
EDIT_RUN = [*EDIT, "bash"]
HEADERS = {}


def covered(w: World, repo: str = "app") -> dict[str, list[str]]:
    """Per role, the kinds a grant in force covers right now."""
    return {
        role: sorted(
            kind
            for kind in grants.KINDS
            if w.call(grants.find, w.core, w.config, repo, role, kind)
        )
        for role in ROLES
    }


def in_force(w: World) -> list[dict]:
    r = w.api("GET", "/api/grants")
    assert r.status_code == 200, r.text
    return r.json()["active"]


def apply(w: World, target: str, minutes: int | None = 60) -> list[str]:
    """What the picker does; returns its writes in order."""
    writes: list[str] = []
    for g in in_force(w):
        if g["source"] == "config" or g["repo"] != "app":
            continue
        r = w.api("DELETE", f"/api/grants/{g['id']}")
        assert r.status_code == 200, r.text
        writes.append("DELETE")
    if target != "ask":
        expires = None
        if minutes is not None:
            expires = (w.call(w.core.clock) + timedelta(minutes=minutes)).isoformat()
        kinds = EDIT if target == "edit" else EDIT_RUN
        r = w.api(
            "POST",
            "/api/grants",
            json={"repo": "app", "roles": ROLES, "kinds": kinds,
                  "expires_at": expires, "reason": f"preset: {target}"},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        writes.append("POST")
    return writes


def test_presets_create_exactly_the_grants_they_name(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        # a pending proposal the presets must leave alone
        proposal = w.call(
            lambda: grants.propose(
                w.core, repo="app", roles=["planner"], kinds=["bash"], reason="asked"
            )
        )
        assert covered(w) == {r: [] for r in ROLES}
        w.record("0 ask me first: nothing is covered", covered=covered(w))

        writes = apply(w, "edit")
        assert covered(w) == {r: sorted(EDIT) for r in ROLES}
        assert not [k for r in ROLES for k in covered(w)[r] if "bash" in k]
        assert covered(w, "other") == {r: [] for r in ROLES}
        w.record("1 edit freely: reads and edits; every command kind still asks",
                 writes=writes, covered=covered(w),
                 other_repo=covered(w, "other"))  # fmt: skip

        writes = apply(w, "edit_run")
        assert covered(w) == {r: sorted(EDIT_RUN) for r in ROLES}
        assert len(in_force(w)) == 1
        w.record("2 edit and run: adds bash only, the old grant revoked first",
                 writes=writes, covered=covered(w))  # fmt: skip

        apply(w, "edit_run")
        assert len(in_force(w)) == 1  # applied twice: still one grant
        w.record("3 applied twice: exactly one grant", grants_in_force=len(in_force(w)))

        writes = apply(w, "edit", minutes=None)
        assert covered(w) == {r: sorted(EDIT) for r in ROLES}
        assert [g["expires_at"] for g in in_force(w)] == [None]
        w.record("4 back to edit: bash is no longer allowed, no expiry",
                 writes=writes, covered=covered(w))  # fmt: skip

        writes = apply(w, "ask")
        assert covered(w) == {r: [] for r in ROLES}
        assert in_force(w) == []
        w.record("5 ask me first revokes and creates nothing",
                 writes=writes, covered=covered(w))  # fmt: skip

        # a proposal is still pending, untouched by every change above
        r = w.api("GET", "/api/grants").json()
        assert [p["id"] for p in r["proposed"]] == [proposal.id]
        assert r["proposed"][0]["status"] == "proposed"
        w.record("6 the proposal is still pending", proposed=len(r["proposed"]))

        # a grant that expires mid-view stops covering
        apply(w, "edit_run", minutes=1)
        assert covered(w)["builder"] == sorted(EDIT_RUN)
        w.clock.advance(timedelta(seconds=61))
        assert covered(w) == {r: [] for r in ROLES}
        w.record("7 expired after a minute: nothing covered", covered=covered(w))

        # an API error changes nothing
        before = in_force(w)
        bad = w.api(
            "POST",
            "/api/grants",
            json={"repo": "app", "roles": ROLES, "kinds": EDIT,
                  "expires_at": "2000-01-01T00:00:00+00:00", "reason": "preset: edit"},
        )  # fmt: skip
        assert bad.status_code == 422
        assert in_force(w) == before
        w.record("8 an expiry in the past is refused (422); nothing changed",
                 status=bad.status_code, grants_in_force=len(in_force(w)))  # fmt: skip
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "presets")


def test_yolo_is_repos_yaml_only(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.edit_repo(yolo=True)
    w.start()
    try:
        [config] = [g for g in in_force(w) if g["source"] == "config"]
        assert config["id"] == "yolo:app"
        # a preset never touches it: the picker skips config grants...
        assert apply(w, "ask") == []
        assert [g["id"] for g in in_force(w)] == ["yolo:app"]
        # ...and the API refuses a DELETE of it if anything tried
        r = w.api("DELETE", "/api/grants/yolo:app")
        assert r.status_code == 409
        assert [g["id"] for g in in_force(w)] == ["yolo:app"]
        w.record(
            "1 yolo grant is config-only: ask writes nothing, DELETE refused",
            in_force=[g["id"] for g in in_force(w)],
            delete_status=r.status_code,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "yolo")
