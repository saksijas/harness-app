"""The Linear key file in isolation (M4L Task 3, spec §3.2; Review Focus 2).

The key file is the gh token's twin, so it is tested on its own before the
CLI. Failure modes, written down before the code:

Reading (`read_key`):
1. The key is read through a symlink: the directory or `api_key` points at
   a file someone else controls, or the key is hard-linked from elsewhere
   (a second name outlives logout and may be readable).
2. A loose mode (dir not 0700, file not 0600) or a foreign owner is
   accepted, so a worker or another user could read or swap the key.
3. A FIFO or a directory named `api_key` blocks the daemon or is "read".
4. A huge file is read whole; a value that is not a personal key (an OAuth
   token, a key with a space, an empty file) is passed on as a key.
5. A problem or fix text quotes the key (it ends up in doctor, the API,
   logs). The fingerprint is the key.
6. One trailing newline (what `echo` writes) is refused.

Writing (`write_key`, `disable_key`):
7. A partial `api_key` is left after a failed write (the temp is renamed in
   only when complete), or the file is created with the umask's mode.
8. The write follows a symlink planted at the temp or the final name, or
   writes into a symlinked or loose directory.
9. An existing key is overwritten or deleted instead of moved aside; logout
   deletes the key file (never-delete rule); a second move aside the same
   second overwrites the first.
10. A malformed key is written.
"""

import os
import stat
import threading
from pathlib import Path

import pytest

from switchboard.config import Config, Settings
from switchboard.linear import auth

KEY = "lin_api_" + "Ab3" * 12
KEY2 = "lin_api_" + "Zy9" * 12


def cfg(tmp_path: Path, d: Path | None, **extra) -> Config:
    s = Settings(
        db_path=tmp_path / "state" / "s.db",
        worktree_root=tmp_path / "w",
        tailscale_login="op@example.com",
        linear_config_dir=d,
        **extra,
    )
    return Config(settings=s, accounts=[], repos=[])


@pytest.fixture
def keydir(tmp_path: Path) -> Path:
    d = tmp_path / "linear"
    d.mkdir(mode=0o700)
    os.chmod(d, 0o700)
    return d


def put(d: Path, text: str, mode: int = 0o600) -> Path:
    p = d / auth.KEY_FILE
    p.write_text(text)
    os.chmod(p, mode)
    return p


def mode(p: Path) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


def no_key_in(got: auth.KeyRead) -> None:
    text = f"{got.problem} {got.fix} {got.fingerprint}"
    assert KEY not in text and "lin_api" not in text and "lin_oauth" not in text
    assert "Ab3Ab3" not in text


# --- reading ---------------------------------------------------------------


def test_good_key_reads_with_a_fingerprint(tmp_path, keydir):
    put(keydir, KEY + "\n")  # (6) one trailing newline
    got = auth.read_key(cfg(tmp_path, keydir))
    assert got.key == KEY and got.problem is None and got.fix is None
    assert len(got.fingerprint) == 16 and got.fingerprint not in KEY
    put(keydir, KEY)
    assert auth.read_key(cfg(tmp_path, keydir)).fingerprint == got.fingerprint
    put(keydir, KEY2)
    assert auth.read_key(cfg(tmp_path, keydir)).fingerprint != got.fingerprint


BREAKAGES = [
    "dir_mode", "dir_symlink", "dir_owner", "file_mode", "symlink",
    "hardlink", "fifo", "directory", "huge", "space", "oauth", "empty", "crlf",
    "two_lines",
]  # fmt: skip


@pytest.mark.parametrize("breakage", BREAKAGES)
def test_bad_key_files_are_refused_without_echoing_the_key(tmp_path, keydir, breakage):
    d = keydir
    owner = None
    if breakage == "dir_mode":
        put(keydir, KEY)
        os.chmod(keydir, 0o755)
    elif breakage == "dir_symlink":
        put(keydir, KEY)
        d = tmp_path / "linear-link"
        d.symlink_to(keydir)
    elif breakage == "dir_owner":
        put(keydir, KEY)
        owner = os.geteuid() + 4242  # doctor passes the daemon user's uid
    elif breakage == "file_mode":
        put(keydir, KEY, 0o644)
    elif breakage == "symlink":
        real = put(tmp_path, KEY)
        (keydir / auth.KEY_FILE).symlink_to(real)
    elif breakage == "hardlink":
        real = put(tmp_path, KEY)
        os.link(real, keydir / auth.KEY_FILE)
    elif breakage == "fifo":
        os.mkfifo(keydir / auth.KEY_FILE, 0o600)
    elif breakage == "directory":
        (keydir / auth.KEY_FILE).mkdir(mode=0o700)
    elif breakage == "huge":
        put(keydir, KEY + "x" * 4000)
    elif breakage == "space":
        put(keydir, KEY[:20] + " " + KEY[20:])
    elif breakage == "oauth":
        put(keydir, "lin_oauth_" + "x" * 40)
    elif breakage == "empty":
        put(keydir, "")
    elif breakage == "crlf":
        put(keydir, KEY + "\r\n")
    else:
        put(keydir, KEY + "\n" + KEY + "\n")
    result: list[auth.KeyRead] = []
    # (3) a FIFO must not block: read in a thread with a deadline.
    t = threading.Thread(
        target=lambda: result.append(auth.read_key(cfg(tmp_path, d), owner_uid=owner)),
        daemon=True,
    )
    t.start()
    t.join(5)
    assert result, "read_key blocked"
    got = result[0]
    assert got.key is None and got.problem and got.fix
    assert got.fingerprint == "bad"
    no_key_in(got)


def test_off_and_absent(tmp_path, keydir):
    off = auth.read_key(cfg(tmp_path, None))
    assert off.fingerprint == "off" and off.key is None
    assert "linear_config_dir" in off.problem and "switchboard linear login" in off.fix
    absent = auth.read_key(cfg(tmp_path, keydir))
    assert absent.fingerprint == "absent" and "switchboard linear login" in absent.fix
    gone = auth.read_key(cfg(tmp_path, tmp_path / "nope"))
    assert gone.fingerprint == "absent" and "does not exist" in gone.problem


def test_dir_problems_and_default_dir(tmp_path, keydir, monkeypatch):
    me = os.geteuid()
    assert auth.dir_problems(keydir, owner_uid=me) == []
    os.chmod(keydir, 0o750)
    assert any("0700" in p for p in auth.dir_problems(keydir, owner_uid=me))
    os.chmod(keydir, 0o700)
    assert any("owned" in p for p in auth.dir_problems(keydir, owner_uid=me + 1))
    link = tmp_path / "l"
    link.symlink_to(keydir)
    assert any("symlink" in p for p in auth.dir_problems(link, owner_uid=me))
    put(tmp_path, KEY)
    assert any(
        "not a directory" in p
        for p in auth.dir_problems(tmp_path / auth.KEY_FILE, owner_uid=me)
    )
    assert any(
        "does not exist" in p for p in auth.dir_problems(tmp_path / "x", owner_uid=me)
    )
    # Laptop: beside the database (laptop home confinement denies the state
    # dir); server: SERVER_DIR, read at call time.
    assert auth.default_dir(cfg(tmp_path, None)) == tmp_path / "state" / "linear"
    monkeypatch.setattr(auth, "SERVER_DIR", tmp_path / "srv" / "linear")
    server = cfg(
        tmp_path, None, worker_user="sbworker", worker_cli=Path("/x/worker-cli")
    )
    assert auth.default_dir(server) == tmp_path / "srv" / "linear"


# --- writing ---------------------------------------------------------------


def test_write_moves_the_old_key_aside_and_disable_never_deletes(tmp_path, keydir):
    old_umask = os.umask(0)  # (7) the mode is set, not left to the umask
    try:
        assert auth.write_key(keydir, KEY, stamp="20261004T000000Z") is None
        moved = auth.write_key(keydir, KEY2, stamp="20261004T000001Z")
    finally:
        os.umask(old_umask)
    assert moved == keydir / "api_key.replaced-20261004T000001Z"
    assert moved.read_text() == KEY + "\n"
    assert (keydir / "api_key").read_text() == KEY2 + "\n"
    assert mode(keydir / "api_key") == 0o600 and mode(moved) == 0o600
    assert auth.read_key(cfg(tmp_path, keydir)).key == KEY2
    gone = auth.disable_key(keydir, stamp="20261004T000002Z")
    assert gone == keydir / "api_key.disabled-20261004T000002Z"
    assert gone.read_text() == KEY2 + "\n" and not (keydir / "api_key").exists()
    assert sorted(p.name for p in keydir.iterdir()) == [
        "api_key.disabled-20261004T000002Z",
        "api_key.replaced-20261004T000001Z",
    ]
    assert auth.disable_key(keydir, stamp="20261004T000003Z") is None  # nothing there


def test_same_stamp_twice_keeps_both_old_keys(keydir):
    stamp = "20261004T000000Z"
    auth.write_key(keydir, KEY, stamp=stamp)
    first = auth.write_key(keydir, KEY2, stamp=stamp)
    second = auth.write_key(keydir, KEY, stamp=stamp)
    assert first != second and first.read_text() == KEY + "\n"
    assert second.read_text() == KEY2 + "\n"
    auth.disable_key(keydir, stamp=stamp)
    auth.write_key(keydir, KEY2, stamp=stamp)
    third = auth.disable_key(keydir, stamp=stamp)
    names = sorted(p.name for p in keydir.iterdir())
    assert len(names) == 4 and third.name in names and "api_key" not in names


def test_write_never_follows_a_planted_symlink(tmp_path, keydir):
    target = tmp_path / "attacker"
    target.write_text("untouched")
    stamp = "20261004T000000Z"
    (keydir / f"api_key.tmp-{stamp}").symlink_to(target)
    auth.write_key(keydir, KEY, stamp=stamp)
    assert target.read_text() == "untouched"
    assert (keydir / "api_key").read_text() == KEY + "\n"
    assert not (keydir / "api_key").is_symlink()
    # A symlink at the final name is moved aside (a link, not its target).
    os.rename(keydir / "api_key", keydir / "kept")
    (keydir / "api_key").symlink_to(target)
    moved = auth.write_key(keydir, KEY2, stamp="20261004T000001Z")
    assert moved is not None and moved.is_symlink()
    assert target.read_text() == "untouched"
    assert auth.read_key(cfg(tmp_path, keydir)).key == KEY2


@pytest.mark.parametrize("breakage", ["loose", "symlink", "missing", "bad_key"])
def test_write_refuses_bad_dirs_and_bad_keys(tmp_path, keydir, breakage):
    d, key = keydir, KEY
    if breakage == "loose":
        os.chmod(keydir, 0o755)
    elif breakage == "symlink":
        d = tmp_path / "link"
        d.symlink_to(keydir)
    elif breakage == "missing":
        d = tmp_path / "missing"
    else:
        key = "lin_oauth_" + "x" * 40
    with pytest.raises(auth.KeyFileError) as exc:
        auth.write_key(d, key, stamp="20261004T000000Z")
    assert "lin_" not in str(exc.value)
    assert list(keydir.iterdir()) == []  # (7) nothing partial left


def test_a_failed_write_leaves_no_api_key(keydir, monkeypatch):
    real_write = os.write

    def broken(fd, data):
        real_write(fd, data[:5])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(auth.os, "write", broken)
    with pytest.raises(auth.KeyFileError) as exc:
        auth.write_key(keydir, KEY, stamp="20261004T000000Z")
    monkeypatch.undo()
    assert "lin_" not in str(exc.value)
    assert not (keydir / "api_key").exists()
    # The partial temp file is kept (never-delete rule), owner-only.
    temps = list(keydir.iterdir())
    assert [p.name for p in temps] == ["api_key.tmp-20261004T000000Z"]
    assert mode(temps[0]) == 0o600


# M4L wave-1 fixes (minor): logout checks the directory like login does: a
# loose or foreign key dir is refused (KeyFileError), nothing is moved.
def test_disable_refuses_a_loose_key_directory(keydir):
    auth.write_key(keydir, KEY, stamp="20261004T000000Z")
    os.chmod(keydir, 0o755)
    with pytest.raises(auth.KeyFileError) as info:
        auth.disable_key(keydir, stamp="20261004T000001Z")
    assert "0700" in str(info.value) and KEY not in str(info.value)
    assert (keydir / "api_key").read_text() == KEY + "\n"
    os.chmod(keydir, 0o700)
    assert auth.disable_key(keydir, stamp="20261004T000002Z") is not None


def test_disable_refuses_a_symlinked_key_directory(tmp_path, keydir):
    auth.write_key(keydir, KEY, stamp="20261004T000000Z")
    link = tmp_path / "link"
    link.symlink_to(keydir)
    with pytest.raises(auth.KeyFileError):
        auth.disable_key(link, stamp="20261004T000001Z")
    assert (keydir / "api_key").exists()


# end M4L wave-1 fixes (minor)
