# switchboard/tests/e2e/test_m5_graph_saves.py (stub; Task 15 replaces the bodies)
"""Graph saves loss and tampering, backup and restore (spec §9, §11.2
scenario 4; B8, S1, S5, S6).

Failure modes: a lost or older saves file replaying an effect, or starting a
second candidate or PR (a); an unreadable save row for one thread that stops
the daemon or loses the old thread's rows (b); a json-tagged save row that
revives an object (b2, S1); a corrupt saves file that fails a delivery, or is
silently replaced, instead of waiting with the move-aside fix (c); the doctor
creating a -wal or -shm file next to a damaged database (c, S4); a restored
older backup pair that pushes or opens a second PR, or a backup that carries
the gh or Linear credentials (d, S6); a saves path outside the state dir
accepted at config load (e, S5). Nothing is ever deleted: a replaced saves
file is renamed aside and old thread rows stay."""

import pytest

# One entry per world: a, b, b2, c, d, e.
ARTIFACT_KEYS = ("m5_graph_saves", ("worlds",))


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_graph_saves_a_file_moved_aside(tmp_path, monkeypatch):
    # World(executor="langgraph"); stop mid-validation
    # rename the saves file aside (os.rename; the old file is kept)
    # start: acceptance creates a fresh file; the thread starts from START
    # assert every node until the open step does nothing (no event, no new run)
    # assert one candidate, one PR; diverged == 0
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_graph_saves_b_corrupt_save_new_generation(tmp_path, monkeypatch):
    # stop; overwrite one thread's newest save blob with junk (raw SQL on the file)
    # start: the workflow gets generation 2 (wf_...:g2)
    # assert the old rows are still in the saves file
    # assert one PR; diverged == 0
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_graph_saves_b2_json_tag_refused(tmp_path, monkeypatch):
    # stop; set that row's type tag to "json" with an {"lc": ...} payload
    # start: the load is refused (SaveFileProblem); generation 2 (S1)
    # assert no object was constructed from the payload
    # assert one PR; diverged == 0
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_graph_saves_c_corrupt_file_waits_then_repairs(tmp_path, monkeypatch):
    # stop; replace the whole saves file with random bytes; start
    # assert acceptance fails on "graph saves"
    # assert the LangGraph delivery waits with the move-aside fix, no failure question
    # acceptance.doctor_checks(...) prints the FAIL line
    # assert the doctor created no -wal/-shm (S4)
    # repair: main(["workflow", "executor", wf, "python", ...]); one tick
    # assert the delivery finishes under Python with one PR
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_graph_saves_d_backup_and_restore(tmp_path, monkeypatch):
    # plant gh/ and linear/ dirs in the state dir
    # main(["backup", ...]) while the delivery waits for review
    # continue to the PR; stop; move the live pair aside; restore the backup pair
    # start: review and publication re-run from Core
    # assert the push is adopted (ls-remote shows the SHA)
    # assert the PR is adopted (gh pr list)
    # assert exactly one PR and one remote update in total
    # assert the manifest's sha256s match the restored files
    # assert the planted gh/ and linear/ dirs are absent from the backup (S6)
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M5 scenario stub: turned green by Task 15")
def test_m5_graph_saves_e_path_outside_state_dir_refused(tmp_path, monkeypatch):
    # a config whose delivery.graph_saves points outside the state dir
    # assert it fails to load, naming the setting (S5)
    # assert no file is created at that path
    pytest.fail("not built yet")
