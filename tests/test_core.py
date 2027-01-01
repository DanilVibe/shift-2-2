import asyncio
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as shift


def test_default_shift_cycle_is_stable():
    anchor = date(2026, 12, 3)
    assert [shift.base_shift(anchor.fromordinal(anchor.toordinal() + i)) for i in range(4)] == [
        "day", "night", "recovery", "off"
    ]


def test_custom_cycle_repeats():
    anchor = date(2027, 1, 1)
    cycle = ["day", "off", "night"]
    assert shift.base_shift(date(2027, 1, 4), anchor, cycle) == "day"


def test_production_points_are_calculated_from_pallets():
    kg, points = shift.calc_prod("candy35", 13900, {"a": 1})
    assert kg == 288
    assert points == 0.08


def test_manual_points_are_preserved():
    kg, points = shift.calc_prod("manual", 0, {"points": 2.75})
    assert kg == 0
    assert points == 2.75


def test_month_range_handles_december():
    first, last = shift.month_range(2026, 12)
    assert first == date(2026, 12, 1)
    assert last == date(2026, 12, 31)


def test_postgres_configured_but_inactive_never_opens_sqlite(monkeypatch, tmp_path):
    db_path = tmp_path / "must-not-be-created.sqlite"
    monkeypatch.setattr(shift, "USE_PG", True)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))

    async def scenario():
        with pytest.raises(RuntimeError, match="refusing to use a separate SQLite"):
            async with shift.get_db():
                pass

    asyncio.run(scenario())
    assert not db_path.exists()


def test_postgres_acquire_failure_never_falls_back_to_sqlite(monkeypatch, tmp_path):
    db_path = tmp_path / "must-not-be-created.sqlite"

    class BrokenPool:
        async def acquire(self):
            raise OSError("database unavailable")

    monkeypatch.setattr(shift, "USE_PG", True)
    monkeypatch.setattr(shift, "ACTIVE_PG", True)
    monkeypatch.setattr(shift, "pool", BrokenPool())
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))

    async def scenario():
        with pytest.raises(RuntimeError, match="no data was written"):
            async with shift.get_db():
                pass

    asyncio.run(scenario())
    assert not db_path.exists()
