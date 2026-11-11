"""058: PgClient against a real throwaway Postgres (`initdb` in a temp dir,
a Unix socket only). Skipped where the tools are missing or the server cannot
start (the macOS agent sandbox denies shared memory).

Ways it can fail, written before the code:
1. a copy is not a copy (rows missing), or the template still takes
   connections;
2. `drop` refuses a template (IS_TEMPLATE must be cleared first), or fails on
   a name that is not there;
3. a `.sql` dump and a custom-format dump do not both restore;
4. a server error reaches the caller as its text instead of a reason class.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from switchboard.config import AppDbConfig
from switchboard.core import app_db

BIN = next(
    (
        d
        for d in (
            os.environ.get("SB_TEST_PG_BIN"),
            "/opt/homebrew/opt/postgresql@17/bin",
            "/usr/lib/postgresql/17/bin",
            "/usr/lib/postgresql/16/bin",
        )
        if d and Path(d, "initdb").exists()
    ),
    None,
)
PORT = 25858


@pytest.fixture(scope="module")
def cluster():
    if BIN is None:
        pytest.skip("no Postgres tools")
    data = Path(tempfile.mkdtemp(prefix="sbpg"))
    try:  # a short dir: a socket path over 103 bytes is refused
        sock = Path(tempfile.mkdtemp(prefix="sbs", dir="/tmp"))
    except OSError:
        sock = Path(tempfile.mkdtemp(prefix="sbs"))
    try:
        init = subprocess.run(
            [f"{BIN}/initdb", "-D", str(data), "-A", "trust", "-U", "postgres"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        if init.returncode != 0:
            pytest.skip("initdb cannot run here")
        opts = f"-p {PORT} -k {sock} -c listen_addresses=''"
        up = subprocess.run(
            [f"{BIN}/pg_ctl", "-D", str(data), "-w", "-o", opts,
             "-l", str(data / "log"), "start"],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        if up.returncode != 0:
            pytest.skip("postgres cannot start here")
        yield AppDbConfig(
            admin_url=f"postgresql://postgres@:{PORT}/postgres?host={sock}",
            bin_dir=BIN,
        )
    finally:
        subprocess.run(
            [f"{BIN}/pg_ctl", "-D", str(data), "-m", "immediate", "stop"],
            capture_output=True, check=False,
        )  # fmt: skip
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(sock, ignore_errors=True)


def psql(cfg: AppDbConfig, db: str, sql: str) -> str:
    pg = app_db.PgClient(cfg)
    out = subprocess.run(
        [f"{BIN}/psql", "-X", "-At", "-d", pg.url(db), "-c", sql],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return out.stdout.strip()


def test_template_copy_reset_and_drop(cluster, tmp_path):
    pg = app_db.PgClient(cluster)
    sql = tmp_path / "stage.sql"
    sql.write_text("CREATE TABLE loans(id int); INSERT INTO loans VALUES (1),(2);\n")
    pg.drop("sbt_app_s1")
    pg.create_empty("sbt_app_s1")
    pg.restore("sbt_app_s1", sql)
    pg.seal("sbt_app_s1")
    pg.drop_plain("sb_app_t_1")
    pg.create_from("sb_app_t_1", "sbt_app_s1")
    assert psql(cluster, "sb_app_t_1", "SELECT count(*) FROM loans") == "2"
    with pytest.raises(subprocess.CalledProcessError):
        psql(cluster, "sbt_app_s1", "SELECT 1")  # the template takes no session
    # a custom-format dump of the copy restores too
    custom = tmp_path / "copy.dump"
    subprocess.run(
        [f"{BIN}/pg_dump", "-Fc", "-f", str(custom), "-d", pg.url("sb_app_t_1")],
        check=True,
    )
    pg.drop("sbt_app_s2")
    pg.create_empty("sbt_app_s2")
    pg.restore("sbt_app_s2", custom)
    pg.seal("sbt_app_s2")
    psql(cluster, "sb_app_t_1", "INSERT INTO loans VALUES (3)")
    pg.drop_plain("sb_app_t_1")  # a reset: drop, copy again
    pg.create_from("sb_app_t_1", "sbt_app_s2")
    assert psql(cluster, "sb_app_t_1", "SELECT count(*) FROM loans") == "2"
    # a template drops (IS_TEMPLATE cleared first); a missing name is fine
    pg.drop("sbt_app_s1")
    pg.drop("sbt_app_s1")
    assert not pg.exists("sbt_app_s1")
    pg.drop_plain("sb_app_t_1")
    pg.drop("sbt_app_s2")


def test_server_errors_are_reason_classes(cluster):
    pg = app_db.PgClient(cluster)
    with pytest.raises(app_db.PgFailed) as exc:
        pg.create_from("sb_app_t_2", "sbt_app_nope")
    assert exc.value.reason == "missing"
