"""052 Task 1: the `crew:` block and doctor's crew line.

Ways it can fail: on by default; on without a binary; a relative bin
(crew run from whatever cwd); doctor silent or crashing when crew is
missing."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard import doctor
from switchboard.config import CrewSettings
from tests.crew_fixtures import fake_crew


def test_off_by_default():
    c = CrewSettings()
    assert c.enabled is False and c.bin is None and c.timeout_s == 5


def test_enabled_needs_an_absolute_bin():
    with pytest.raises(ValidationError, match=r"needs crew\.bin"):
        CrewSettings(enabled=True)
    with pytest.raises(ValidationError, match="absolute"):
        CrewSettings(enabled=True, bin=Path("crew"))
    with pytest.raises(ValidationError):
        CrewSettings(enabled=True, bin=Path("/x/crew"), timeout_s=0)


def test_doctor_crew_line(tmp_path):
    assert doctor.crew_check(CrewSettings()) == doctor.Check(
        "crew", True, "off (crew.enabled: false)"
    )
    fake = fake_crew(tmp_path)
    got = doctor.crew_check(fake.settings)
    assert got.ok and got.detail == f"crew 0.1.2 at {fake.bin}, wip_scope lane"
    fake.set(wip_scope="session")  # 052 v1.1: the WIP cap would never fill
    got = doctor.crew_check(fake.settings)
    assert got.ok and "wip_scope is session: set `wip_scope: lane`" in got.detail
    fake.set(wip_scope="lane", version="crew 0.1.1")  # 054 needs crew v1.2
    got = doctor.crew_check(fake.settings)
    assert not got.ok and "too old" in got.detail and "0.1.2 or later" in got.detail
    gone = doctor.crew_check(CrewSettings(enabled=True, bin=tmp_path / "nope"))
    assert not gone.ok and "cannot run" in gone.detail


# 054 Task 4: the protocol evals' settings
def test_protocol_eval_defaults_and_absolute_sets():
    import pytest
    from pydantic import ValidationError

    from switchboard.config import CrewSettings

    c = CrewSettings()
    assert (c.protocol_eval, c.protocol_eval_max_usd, c.protocol_eval_sets) == (
        True,
        5.0,
        {},
    )
    assert CrewSettings(
        protocol_eval_sets={"delivery": "/srv/evals"}
    ).protocol_eval_sets
    with pytest.raises(ValidationError, match="absolute"):
        CrewSettings(protocol_eval_sets={"delivery": "evals"})
    with pytest.raises(ValidationError):
        CrewSettings(protocol_eval_max_usd=100)
