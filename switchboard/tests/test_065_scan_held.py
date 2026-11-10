"""065 scan skips what GitHub holds: the pre-PR scan reads only commits
GitHub does not hold yet, with GitHub's own word (ls-remote) as the proof.

Incident (2026-11-06, jo-loans): a plan task stacked on open PR #4775 by
merging its head; the merge commit GitHub had created and signed was
flagged (its gpgsig's 64-character base64 line), though the push uploads
nothing new for it.

Failure modes pinned:
(1) a signed commit GitHub advertises (a PR head) is still scanned;
(2) the same signed commit, not advertised, is no longer flagged;
(3) a failing ls-remote drops the scan back to less than today (it must
    flag as before) or raises / echoes its error;
(4) a local object planted under an advertised name vouches for commits
    GitHub does not hold;
(5) a new commit on top of what GitHub holds is no longer scanned;
(6) the push path (check_range) does not pass what measure found.
"""

import random
import string
import subprocess

from switchboard.core.worktrees import WorktreeError
from switchboard.orchestrator import push_branch
from switchboard.workflow import exfil_scan, gitops
from tests.test_gitops import remote  # noqa: F401  (fixture)
from tests.test_m4s_fix_d import hash_commit, plant, raw_commit
from tests.test_worktrees import _ENV, git

ID = ["-c", "user.email=t@t", "-c", "user.name=t"]
TOKEN = "gh" + "p_" + "Z9yXw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0FeDcBa"


def blob64() -> str:
    rng = random.Random(65)
    alphabet = string.ascii_letters + string.digits + "+/"
    return "".join(rng.choice(alphabet) for _ in range(64))


def signed_merge(repo, parent: str) -> str:
    """A commit like the one GitHub signs in the web UI (gpgsig header)."""
    tree = git("rev-parse", f"{parent}^{{tree}}", cwd=repo.path)
    sig = (
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n "
        + blob64()
        + "\n =AbCd\n -----END PGP SIGNATURE-----\n"
    )
    return hash_commit(repo, raw_commit(tree, parent, sig.encode(), b"Merge #7\n"))


def advertise(cwd, bare, sha: str, ref: str) -> None:
    subprocess.run(
        ["git", "push", "-q", str(bare), f"{sha}:{ref}"],
        cwd=cwd,
        check=True,
        capture_output=True,
        env=_ENV,
    )


def stack_on(repo, parent: str, files: dict[str, str]) -> str:
    git("checkout", "-q", "-B", "work", parent, cwd=repo.path)
    for name, text in files.items():
        (repo.path / name).write_text(text)
    git("add", "-A", cwd=repo.path)
    git(*ID, "commit", "-q", "-m", "stacked task", cwd=repo.path)
    return git("rev-parse", "HEAD", cwd=repo.path)


def sig_flagged(result, sha: str) -> bool:
    return any(f.path == f"(commit {sha[:12]} gpgsig)" for f in result.findings)


# 065 scan skips what GitHub holds


def test_an_advertised_signed_commit_is_not_scanned_but_new_work_is(remote):  # noqa: F811
    repo, auth, _src, bare = remote
    base = git("rev-parse", "HEAD", cwd=repo.path)
    signed = signed_merge(repo, base)
    advertise(repo.path, bare, signed, "refs/pull/7/head")
    head = stack_on(repo, signed, {"new.py": f'TOKEN = "{TOKEN}"\n'})
    # today: flagged (the incident)
    assert sig_flagged(exfil_scan.scan_candidate(repo, base, head, target=base), signed)
    held = gitops.held_commits(auth, repo, "octo/app")
    assert signed in held and base in held
    r = exfil_scan.scan_candidate(repo, base, head, target=base, held=held)
    assert not sig_flagged(r, signed)
    # the new commit on top is still read in full
    assert ("secret", "new.py") in {(f.kind, f.path) for f in r.findings}


def test_held_drops_what_this_repo_does_not_have(remote):  # noqa: F811
    repo, auth, src, bare = remote
    (src / "only-remote.txt").write_text("x\n")
    git("add", "-A", cwd=src)
    git(*ID, "commit", "-q", "-m", "elsewhere", cwd=src)
    elsewhere = git("rev-parse", "HEAD", cwd=src)
    advertise(src, bare, elsewhere, "refs/pull/8/head")
    held = gitops.held_commits(auth, repo, "octo/app")
    assert elsewhere not in held and held


def test_the_same_signed_commit_not_advertised_is_still_flagged(remote):  # noqa: F811
    repo, auth, _src, _bare = remote
    base = git("rev-parse", "HEAD", cwd=repo.path)
    signed = signed_merge(repo, base)
    head = stack_on(repo, signed, {"new.py": "x = 1\n"})
    held = gitops.held_commits(auth, repo, "octo/app")
    assert signed not in held
    r = exfil_scan.scan_candidate(repo, base, head, target=base, held=held)
    assert sig_flagged(r, signed)


def test_a_failing_ls_remote_keeps_the_scan_and_never_leaks(remote, monkeypatch):  # noqa: F811
    repo, auth, _src, bare = remote
    base = git("rev-parse", "HEAD", cwd=repo.path)
    signed = signed_merge(repo, base)
    advertise(repo.path, bare, signed, "refs/pull/7/head")
    head = stack_on(repo, signed, {"new.py": "x = 1\n"})
    assert gitops.held_commits(auth, repo, "octo/missing") == ()

    def boom(*_a, **_k):
        raise WorktreeError("fatal: https://x-access-token:SEKRIT@github.com/ 403")

    monkeypatch.setattr(gitops, "_remote", boom)
    held = gitops.held_commits(auth, repo, "octo/app")  # never raises
    assert held == ()
    r = exfil_scan.scan_candidate(repo, base, head, target=base, held=held)
    assert sig_flagged(r, signed)
    assert "SEKRIT" not in repr(r)


def test_a_planted_object_under_an_advertised_name_vouches_for_nothing(remote):  # noqa: F811
    repo, auth, _src, bare = remote
    base = git("rev-parse", "HEAD", cwd=repo.path)
    signed = signed_merge(repo, base)  # never on the remote
    head = stack_on(repo, signed, {"new.py": "x = 1\n"})
    # a real commit GitHub holds, then its local object rewritten to claim
    # the unadvertised signed commit as its parent
    git("checkout", "-q", "-B", "decoy", base, cwd=repo.path)
    (repo.path / "decoy.txt").write_text("d\n")
    git("add", "-A", cwd=repo.path)
    git(*ID, "commit", "-q", "-m", "decoy", cwd=repo.path)
    decoy = git("rev-parse", "HEAD", cwd=repo.path)
    advertise(repo.path, bare, decoy, "refs/heads/decoy")
    tree = git("rev-parse", f"{base}^{{tree}}", cwd=repo.path)
    plant(repo, decoy, b"commit", raw_commit(tree, signed, b"", b"decoy\n"))
    held = gitops.held_commits(auth, repo, "octo/app")
    assert decoy in held
    r = exfil_scan.scan_candidate(repo, base, head, target=base, held=held)
    assert sig_flagged(r, signed)


def test_check_range_passes_what_measure_found(remote):  # noqa: F811
    repo, auth, _src, bare = remote
    base = git("rev-parse", "HEAD", cwd=repo.path)
    signed = signed_merge(repo, base)
    advertise(repo.path, bare, signed, "refs/pull/7/head")
    head = stack_on(repo, signed, {"new.py": "x = 1\n"})
    held = gitops.held_commits(auth, repo, "octo/app")
    m = push_branch.Measured(head, base, None, 2, 0)
    chk = push_branch.check_range(repo, m)
    assert any(f.path == f"(commit {signed[:12]} gpgsig)" for f in chk.findings)
    m = push_branch.Measured(head, base, None, 2, 0, held=held)
    chk = push_branch.check_range(repo, m)
    assert not any(f.path == f"(commit {signed[:12]} gpgsig)" for f in chk.findings)


# end 065
