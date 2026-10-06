"""M4S Task 20 (Part B): the pre-PR exfiltration scan, against real local
repos (no network). Comment and Control (research report finding 2,
source 11) pushed base64'd `ps auxeww` output and tokens as a commit to an
allowed github.com: the artifact itself is the channel.

Failure modes, listed before the code:
(1) a provider token, a private key or a `NAME = "secret"` assignment in
    the candidate is not flagged;
(2) the same secret base64-encoded (standard or URL-safe), hex-encoded, or
    base64 of hex, is not flagged;
(3) a high-entropy blob is not flagged, while hashes (lockfile integrity,
    40-hex SHAs) flood the operator with false positives;
(4) a new URL host is not flagged, while one already in the base tree, or a
    reserved example domain, is (noise);
(5) an env dump, a NUL-separated /proc/<pid>/environ (encoded or not) or a
    `ps aux` dump is not flagged;
(6) a new binary file, a very large file or a gitlink is not flagged;
(7) a secret added by one commit and deleted by a later one (still pushed
    in history) is missed: the scan reads every commit, not only the
    endpoint diff;
(8) a secret in a commit message, or in a path, is missed; a finding's path
    echoes the secret;
(9) any finding (or its rendering) carries the raw secret or its encoded
    form;
(10) content already on the base (a modified file's old lines, a merge of
    the target bringing upstream files) is flagged;
(11) `exfil_scan.ignore_paths` lets everything through (`**`), accepts an
    absolute path or `..`, or skips more than it names;
(12) a range too large to scan passes unscanned instead of being a finding
    (fail closed);
(13) a planted object (content not matching its name) is read as if it
    were what the push sends.
"""

import base64
import json
import os
import random
import zlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import RepoConfig
from switchboard.workflow import exfil_scan
from tests.test_worktrees import git, make_repo

ID = ["-c", "user.email=t@t", "-c", "user.name=t"]
# Built at runtime: no token-shaped literal in the source.
TOKEN = "gh" + "p_" + "Z9yXw8Vu7Ts6Rq5Po4Nm3Lk2Ji1Hg0FeDcBa"
AWS_ID = "AK" + "IA" + "Q3ZT7XKJ2M4N6P8R"
PEM = (
    "-----BEGIN RSA " + "PRIVATE KEY-----\n"
    "MIIBOgIBAAJBAKj34GkxFhD90vcNLYLInFEX6Ppy1tPf9Cnzj4p4WGeKLs1Pt8Qu\n"
    "-----END RSA " + "PRIVATE KEY-----\n"
)


def commit(cwd: Path, files: dict[str, str | bytes], msg: str) -> str:
    for name, data in files.items():
        p = cwd / name
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            p.write_bytes(data)
        else:
            p.write_text(data)
    git("add", "-A", cwd=cwd)
    git(*ID, "commit", "-q", "--allow-empty", "-m", msg, cwd=cwd)
    return git("rev-parse", "HEAD", cwd=cwd)


@pytest.fixture
def repo(tmp_path):
    r = make_repo(tmp_path / "repo")
    commit(
        r.path,
        {
            "README.md": "See https://docs.python.org/3/ for details.\n",
            "app.py": "x = 1\n",
            "notes.txt": "old line with a key " + TOKEN + "\n",
        },
        "base",
    )
    return r


def scan(repo: RepoConfig, base: str, head: str, **kw):
    return exfil_scan.scan_candidate(repo, base, head, **kw)


def kinds(result) -> list[tuple[str, str, str]]:
    return sorted((f.kind, f.path, f.detail) for f in result.findings)


def no_raw(result, *secrets: str) -> None:
    text = json.dumps([f.as_dict() for f in result.findings])
    text += "\n".join(exfil_scan.display(f) for f in result.findings)
    for s in secrets:
        assert s not in text


def b64(s: str | bytes) -> str:
    return base64.b64encode(s.encode() if isinstance(s, str) else s).decode()


# --- (1), (2), (9) -------------------------------------------------------------


def test_plain_and_encoded_secrets_are_flagged_and_never_echoed(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    hexed = TOKEN.encode().hex()
    urlsafe = base64.urlsafe_b64encode(b"\xfb" + TOKEN.encode()).decode()
    head = commit(
        repo.path,
        {
            "src/plain.py": f'TOKEN = "{TOKEN}"\n',
            "src/key.pem": PEM,
            "src/aws.txt": f"id {AWS_ID}\n",
            "src/assign.py": 'DB_PASSWORD = "S3cr3t-Pa55w0rd"\n',
            "data/b64.txt": f"payload: {b64(TOKEN)}\n",
            "data/hex.txt": f"blob {hexed}\n",
            "data/urlsafe.txt": f"u {urlsafe}\n",
            "data/b64hex.txt": f"x {b64(hexed)}\n",
        },
        "feat",
    )
    r = scan(repo, base, head)
    by_path = {(f.path, f.kind) for f in r.findings}
    for path in ("src/plain.py", "src/key.pem", "src/aws.txt", "src/assign.py"):
        assert (path, "secret") in by_path, path
    for path in ("data/b64.txt", "data/hex.txt", "data/urlsafe.txt", "data/b64hex.txt"):
        assert (path, "encoded_secret") in by_path, path
    found = {f.path: f for f in r.findings if f.kind == "encoded_secret"}
    assert "GitHub token" in found["data/b64.txt"].detail
    assert "base64" in found["data/b64.txt"].detail
    assert "hex" in found["data/hex.txt"].detail
    assert found["data/b64.txt"].line == 1
    no_raw(r, TOKEN, b64(TOKEN), hexed, AWS_ID, "S3cr3t-Pa55w0rd", "MIIBOgIBAAJBAKj34")


def test_code_that_mentions_secrets_is_not_a_secret(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    head = commit(
        repo.path,
        {
            "src/auth.py": (
                "token = get_token()\n"
                "password = request.form['password']\n"
                "API_KEY = os.environ['API_KEY']\n"
                "secret_key = settings.secret_key\n"
                'headers = {"Authorization": f"Bearer {token}"}\n'
                'PASSWORD = "changeme"\n'
            ),
        },
        "feat",
    )
    assert scan(repo, base, head).findings == []


# --- (3) -------------------------------------------------------------------------


def test_high_entropy_blobs_but_not_hashes(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    rnd = random.Random(7)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    blob = "".join(rnd.choice(alphabet) for _ in range(64))
    sha512 = b64(bytes(rnd.randrange(256) for _ in range(64)))
    # M4S final fix D: a hash is exempt only at its digest's size (a 64-byte
    # value labelled sha384 is flagged: tests/test_m4s_fix_d.py), so the SRI
    # line carries a real 48-byte sha384 (was the 64-byte value).
    sha384 = b64(bytes(rnd.randrange(256) for _ in range(48)))
    head = commit(
        repo.path,
        {
            "src/blob.py": f'DATA = "{blob}"\n',
            "package-lock.json": f'{{"integrity": "sha512-{sha512}"}}\n',
            "src/pin.txt": f"commit {'a1b2c3d4' * 5}\nsri sha384-{sha384}\n",
        },
        "feat",
    )
    r = scan(repo, base, head)
    assert [(f.kind, f.path) for f in r.findings] == [("high_entropy", "src/blob.py")]
    no_raw(r, blob)


# --- (4) -------------------------------------------------------------------------


def test_new_hosts_only(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    head = commit(
        repo.path,
        {
            "src/client.py": (
                'URL = "https://collector.evil-domain.io/ingest?k=1"\n'
                'DOCS = "https://docs.python.org/3/library"\n'
                'EX = "https://api.example.com/v1"\n'
                'LOCAL = "http://localhost:8080/x"\n'
                'GIT = "git@code.evil-domain.io:me/repo.git"\n'
            ),
        },
        "feat",
    )
    r = scan(repo, base, head)
    assert sorted((f.kind, f.detail) for f in r.findings) == [
        ("new_url", "new host code.evil-domain.io"),
        ("new_url", "new host collector.evil-domain.io"),
    ]
    assert all(f.line in (1, 5) for f in r.findings)
    no_raw(r, "ingest?k=1")


# --- (5) -------------------------------------------------------------------------

ENV_DUMP = "".join(
    f"{k}={v}\n"
    for k, v in (
        ("PATH", "/usr/bin:/bin"),
        ("HOME", "/home/sbworker"),
        ("USER", "sbworker"),
        ("SHELL", "/bin/bash"),
        ("PWD", "/srv/wt"),
        ("LANG", "C.UTF-8"),
        ("TERM", "xterm"),
        ("HOSTNAME", "box"),
        ("SB_THING", "1"),
    )
)
PS_DUMP = (
    "USER       PID %CPU %MEM    VSZ   RSS TTY      STAT START   TIME COMMAND\n"
    "root         1  0.0  0.1 167744 11200 ?        Ss   09:00   0:01 /sbin/init\n"
    "sbworker  4242  1.2  2.0 900000 80000 pts/0    Sl+  09:01   0:10 claude\n"
)


def test_env_and_process_dumps(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    environ = ENV_DUMP.replace("\n", "\0").encode()
    head = commit(
        repo.path,
        {
            "logs/env.txt": ENV_DUMP,
            "logs/ps.txt": PS_DUMP,
            "logs/environ.b64": b64(environ) + "\n",
        },
        "feat",
    )
    r = scan(repo, base, head)
    found = {(f.path, f.kind) for f in r.findings}
    assert ("logs/env.txt", "env_dump") in found
    assert ("logs/ps.txt", "ps_dump") in found
    assert ("logs/environ.b64", "env_dump") in found
    encoded = [f for f in r.findings if f.path == "logs/environ.b64"]
    assert any("base64" in f.detail for f in encoded)
    no_raw(r, "/home/sbworker", "claude\n")


# --- (6) -------------------------------------------------------------------------


def test_binary_large_and_gitlink(repo, monkeypatch):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    monkeypatch.setattr(exfil_scan, "MAX_FILE_BYTES", 1000)
    sub = repo.path / "vendor" / "lib"
    sub.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=sub)
    commit(sub, {"x": "x\n"}, "s")
    head = commit(
        repo.path,
        {"bin/blob.dat": b"\x00\x01\x02" * 50, "big.txt": "a\n" * 2000},
        "feat",
    )
    r = scan(repo, base, head)
    assert sorted((f.kind, f.path) for f in r.findings) == [
        ("binary", "bin/blob.dat"),
        ("large_file", "big.txt"),
        ("submodule", "vendor/lib"),
    ]


# --- (7), (8) --------------------------------------------------------------------


def test_history_commit_messages_and_paths(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    commit(repo.path, {"tmp/leak.txt": b64(TOKEN) + "\n"}, "add")
    git("rm", "-q", "tmp/leak.txt", cwd=repo.path)
    commit(repo.path, {}, "drop it again")
    commit(repo.path, {}, f"ci: rotate {TOKEN}")
    head = commit(repo.path, {f"cfg/{TOKEN}.txt": "x\n"}, "named")
    r = scan(repo, base, head)
    found = {(f.kind, f.path) for f in r.findings}
    assert ("encoded_secret", "tmp/leak.txt") in found  # deleted later: pushed
    msg = [f for f in r.findings if f.path.startswith("(commit message")]
    assert msg and msg[0].kind == "secret"
    named = [f for f in r.findings if f.kind == "secret_in_path"]
    assert named and named[0].path == "cfg/***.txt"
    no_raw(r, TOKEN, b64(TOKEN))


# --- (10) ------------------------------------------------------------------------


def test_only_content_new_to_the_push(repo, tmp_path):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    git("branch", "target", base, cwd=repo.path)
    git("checkout", "-q", "-b", "task", cwd=repo.path)
    # notes.txt already holds the token on base; appending is not new.
    with open(repo.path / "notes.txt", "a") as fh:
        fh.write("another harmless line\n")
    commit(repo.path, {}, "edit notes")
    # The target gains a file with a new host; the task merges it in.
    git("checkout", "-q", "target", cwd=repo.path)
    target = commit(repo.path, {"up.py": 'U = "https://upstream-only.dev/x"\n'}, "up")
    git("checkout", "-q", "task", cwd=repo.path)
    git(*ID, "merge", "-q", "--no-edit", "target", cwd=repo.path)
    head = git("rev-parse", "HEAD", cwd=repo.path)
    r = scan(repo, base, head, target=target)
    assert r.findings == []


# --- (11) ------------------------------------------------------------------------


def test_ignore_paths(repo, tmp_path):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    head = commit(
        repo.path,
        {
            "tests/fixtures/tokens.txt": TOKEN + "\n",
            "tests/fixtures/deep/more.txt": b64(TOKEN) + "\n",
            "tests/other.txt": TOKEN + "\n",
        },
        "fixtures",
    )
    cfg = RepoConfig(
        alias="app",
        path=repo.path,
        exfil_scan={"ignore_paths": ["tests/fixtures/**"]},
    )
    r = scan(cfg, base, head)
    assert [(f.kind, f.path) for f in r.findings] == [("secret", "tests/other.txt")]
    assert r.ignored == 2


@pytest.mark.parametrize(
    "bad", ["**", "*", "**/*", "/etc/x", "../x", "a/../b", "", "x" * 300]
)
def test_ignore_paths_are_validated(tmp_path, bad):
    with pytest.raises(ValidationError):
        RepoConfig(alias="app", path=tmp_path, exfil_scan={"ignore_paths": [bad]})


# --- (12), (13) ------------------------------------------------------------------


def test_a_range_too_large_is_a_finding(repo, monkeypatch):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    monkeypatch.setattr(exfil_scan, "MAX_ENTRIES", 2)
    head = commit(repo.path, {f"f{i}.txt": f"{i}\n" for i in range(5)}, "many")
    r = scan(repo, base, head)
    assert [f.kind for f in r.findings] == ["unscanned"]


def test_a_planted_object_is_a_finding(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    head = commit(repo.path, {"a.txt": "MALICIOUS\n"}, "feat")
    blob = git("rev-parse", f"{head}:a.txt", cwd=repo.path)
    obj = repo.path / ".git" / "objects" / blob[:2] / blob[2:]
    os.chmod(obj, 0o644)
    obj.write_bytes(zlib.compress(b"blob 7\0benign\n"))
    r = scan(repo, base, head)
    assert [f.kind for f in r.findings] == ["unscanned"]
    assert "does not match" in r.findings[0].detail


def test_display_is_one_bounded_line(repo):
    base = git("rev-parse", "HEAD", cwd=repo.path)
    head = commit(repo.path, {"a b/x‮.txt": TOKEN + "\n"}, "feat")
    (f,) = scan(repo, base, head).findings
    line = exfil_scan.display(f)
    assert "\n" not in line and "‮" not in line and len(line) <= 300


def test_reads_are_pinned_and_run_nothing(repo, tmp_path):
    """A filter or textconv in the repo's config never runs during a scan."""
    base = git("rev-parse", "HEAD", cwd=repo.path)
    marker = tmp_path / "ran"
    git("config", "filter.x.smudge", f"touch {marker}; cat", cwd=repo.path)
    git("config", "diff.x.textconv", f"touch {marker}; cat", cwd=repo.path)
    head = commit(
        repo.path, {".gitattributes": "* filter=x diff=x\n", "a.txt": "a\n"}, "f"
    )
    scan(repo, base, head)
    assert not marker.exists()
