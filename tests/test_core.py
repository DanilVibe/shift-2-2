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



def test_login_rate_limit_ignores_untrusted_forwarded_for_header():
    from starlette.requests import Request

    request = Request({
        "type": "http", "method": "POST", "path": "/api/session",
        "headers": [(b"x-forwarded-for", b"203.0.113.99")],
        "client": ("198.51.100.10", 1234), "server": ("test", 80),
        "scheme": "http", "query_string": b"",
    })
    assert shift.client_ip(request) == "198.51.100.10"


def test_month_range_rejects_invalid_month():
    with pytest.raises(shift.HTTPException) as exc:
        shift.month_range(2027, 13)
    assert exc.value.status_code == 400


def test_stats_count_base_and_extra_shift_separately():
    first = date(2027, 1, 1)
    last = date(2027, 1, 4)
    saved = {"2027-01-01": "extra_night"}
    stats = shift.build_stats(saved, {}, {}, first, last, shift.ANCHOR, shift.CYCLE, 1792)
    assert stats["night"] == 1
    assert stats["extra_night"] == 1
    assert stats["day"] == 1
    assert stats["recovery"] == 1
    assert stats["off"] == 1


def test_telegram_init_data_signature_is_verified(monkeypatch):
    import hashlib
    import hmac
    import json
    import time
    from urllib.parse import urlencode

    token = "test-bot-token"
    monkeypatch.setattr(shift, "BOT_TOKEN", token)
    values = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": 123456}, separators=(",", ":")),
        "query_id": "test-query",
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    assert shift.validate_init_data(urlencode(values)) == 123456


def test_telegram_init_data_rejects_tampered_signature(monkeypatch):
    import json
    import time
    from urllib.parse import urlencode

    monkeypatch.setattr(shift, "BOT_TOKEN", "test-bot-token")
    values = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": 123456}),
        "hash": "0" * 64,
    }
    with pytest.raises(shift.HTTPException) as exc:
        shift.validate_init_data(urlencode(values))
    assert exc.value.status_code == 401


def test_health_reports_postgres_failure_as_unhealthy(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def unavailable_db():
        raise RuntimeError("database unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr(shift, "USE_PG", True)
    monkeypatch.setattr(shift, "get_db", unavailable_db)

    result = asyncio.run(shift.health())
    assert result == {
        "ok": False,
        "db": "postgres",
        "db_configured": "postgres",
        "db_ok": False,
    }



def test_sqlite_schema_initializes_and_persists_test_record(monkeypatch, tmp_path):
    db_path = tmp_path / "isolated-test.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)

    async def scenario():
        await shift.init_db()
        async with shift.get_db() as db:
            await db.run(
                "INSERT INTO shifts(user_id, shift_date, kind) VALUES(?,?,?)",
                777001, "2027-01-01", "day",
            )
            await db.commit()
        async with shift.get_db() as db:
            rows = await db.fetch(
                "SELECT shift_date, kind FROM shifts WHERE user_id=?", 777001
            )
        assert rows == [("2027-01-01", "day")]

    asyncio.run(scenario())
    assert db_path.exists()


def test_postgres_placeholder_conversion():
    assert shift.to_pg("SELECT * FROM shifts WHERE user_id=? AND shift_date=?") == (
        "SELECT * FROM shifts WHERE user_id=$1 AND shift_date=$2"
    )

def test_full_settings_save_updates_settings_and_products_together(monkeypatch, tmp_path):
    db_path = tmp_path / "full-settings.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)

    payload = shift.FullSettingsUpdate(
        anchor="2027-01-01",
        cycle=["day", "night", "recovery", "off"],
        rate=1800,
        products=[
            shift.ProductIn(
                key="custom",
                name="Тестовый продукт",
                plan=12000,
                points=3.5,
                items=[shift.ProductItem(key="a", name="Компонент", kg=200)],
            )
        ],
    )

    async def scenario():
        await shift.init_db()
        result = await shift.update_full_settings(payload, user_id=777002)
        assert result == {"ok": True}
        async with shift.get_db() as db:
            settings = await db.fetch(
                "SELECT anchor_date, cycle, rate_per_point FROM user_settings WHERE user_id=?",
                777002,
            )
            products = await db.fetch(
                "SELECT preset_key, name, plan_kg FROM custom_presets WHERE user_id=?",
                777002,
            )
        assert settings == [("2027-01-01", '["day", "night", "recovery", "off"]', 1800.0)]
        assert products == [("custom", "Тестовый продукт", 12000.0)]

    asyncio.run(scenario())

def test_legacy_production_history_gets_snapshot_and_survives_template_removal(monkeypatch, tmp_path):
    import aiosqlite

    db_path = tmp_path / "legacy-production.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)

    async def scenario():
        async with aiosqlite.connect(db_path) as conn:
            await conn.execute(
                "CREATE TABLE production (user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, "
                "preset TEXT NOT NULL, plan_kg DOUBLE PRECISION NOT NULL, pallets TEXT NOT NULL, "
                "PRIMARY KEY(user_id, shift_date))"
            )
            await conn.execute(
                "INSERT INTO production(user_id, shift_date, preset, plan_kg, pallets) "
                "VALUES(?,?,?,?,?)",
                (777003, "2027-01-02", "daezh", 16000, '{"a": 2}'),
            )
            await conn.commit()

        await shift.init_db()
        async with shift.get_db() as db:
            rows = await db.fetch(
                "SELECT preset_snapshot FROM production WHERE user_id=? AND shift_date=?",
                777003, "2027-01-02",
            )
            assert rows and rows[0][0]
            history = await shift.load_prod(
                db, 777003, date(2027, 1, 1), date(2027, 1, 31), {}
            )
        assert history["2027-01-02"]["name"] == "Даеж"
        assert history["2027-01-02"]["kg"] == 600
        assert history["2027-01-02"]["points"] == 0.15

    asyncio.run(scenario())


def test_new_production_record_keeps_custom_preset_snapshot(monkeypatch, tmp_path):
    db_path = tmp_path / "custom-snapshot.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)

    async def scenario():
        await shift.init_db()
        settings = shift.FullSettingsUpdate(
            anchor="2027-01-01",
            cycle=["day", "night", "recovery", "off"],
            rate=1792,
            products=[
                shift.ProductIn(
                    key="myproduct", name="Старое название", plan=1000, points=4,
                    items=[shift.ProductItem(key="a", name="Старый компонент", kg=100)],
                )
            ],
        )
        await shift.update_full_settings(settings, user_id=777004)
        await shift.update_production(
            shift.ProdUpdate(date="2027-01-03", preset="myproduct", plan_kg=1000, pallets={"a": 5}),
            user_id=777004,
        )
        changed = shift.FullSettingsUpdate(
            anchor="2027-01-01",
            cycle=["day", "night", "recovery", "off"],
            rate=1792,
            products=[],
        )
        await shift.update_full_settings(changed, user_id=777004)
        async with shift.get_db() as db:
            history = await shift.load_prod(
                db, 777004, date(2027, 1, 1), date(2027, 1, 31), {}
            )
        record = history["2027-01-03"]
        assert record["name"] == "Старое название"
        assert record["kg"] == 500
        assert record["points"] == 2

    asyncio.run(scenario())

def test_telegram_init_data_rejects_future_auth_date(monkeypatch):
    import hashlib
    import hmac
    import json
    import time
    from urllib.parse import urlencode

    token = "test-bot-token"
    monkeypatch.setattr(shift, "BOT_TOKEN", token)
    values = {
        "auth_date": str(int(time.time()) + 3600),
        "user": json.dumps({"id": 123456}, separators=(",", ":")),
    }
    check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    with pytest.raises(shift.HTTPException) as exc:
        shift.validate_init_data(urlencode(values))
    assert exc.value.status_code == 401


def test_login_code_can_only_be_consumed_once(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from starlette.requests import Request

    db_path = tmp_path / "single-use-login.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)
    monkeypatch.setattr(shift, "_login_attempts", shift.defaultdict(shift.deque))

    request = Request({
        "type": "http", "method": "POST", "path": "/api/session",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test", 80),
        "scheme": "http", "query_string": b"",
    })

    async def scenario():
        await shift.init_db()
        async with shift.get_db() as db:
            await db.run(
                "INSERT INTO login_codes(code, user_id, expires_at) VALUES(?,?,?)",
                "ABCDEFGH", 777005,
                (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            )
            await db.commit()
        session = await shift.create_session(shift.LoginRequest(code="ABCDEFGH"), request)
        assert len(session["token"]) >= 40
        with pytest.raises(shift.HTTPException) as exc:
            await shift.create_session(shift.LoginRequest(code="ABCDEFGH"), request)
        assert exc.value.status_code == 400

    asyncio.run(scenario())


def test_expired_login_code_cannot_create_session(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone
    from starlette.requests import Request

    db_path = tmp_path / "expired-login-code.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)
    monkeypatch.setattr(shift, "_login_attempts", shift.defaultdict(shift.deque))
    request = Request({
        "type": "http", "method": "POST", "path": "/api/session",
        "headers": [], "client": ("127.0.0.1", 1234), "server": ("test", 80),
        "scheme": "http", "query_string": b"",
    })

    async def scenario():
        await shift.init_db()
        expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        async with shift.get_db() as db:
            await db.run(
                "INSERT INTO login_codes(code, user_id, expires_at) VALUES(?,?,?)",
                "EXPIRED1", 777009, expired,
            )
            await db.commit()
        with pytest.raises(shift.HTTPException) as exc:
            await shift.create_session(shift.LoginRequest(code="EXPIRED1"), request)
        assert exc.value.status_code == 400
        async with shift.get_db() as db:
            sessions = await db.fetch("SELECT token FROM sessions WHERE user_id=?", 777009)
        assert sessions == []

    asyncio.run(scenario())


def test_expired_session_is_rejected_and_deleted(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    db_path = tmp_path / "expired-session.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)

    async def scenario():
        await shift.init_db()
        old = (datetime.now(timezone.utc) - timedelta(days=shift.SESSION_TTL // 86400 + 1)).isoformat()
        async with shift.get_db() as db:
            await db.run(
                "INSERT INTO sessions(token, user_id, created_at) VALUES(?,?,?)",
                "expired-token", 777006, old,
            )
            await db.commit()
        with pytest.raises(shift.HTTPException) as exc:
            await shift.get_user("session expired-token")
        assert exc.value.status_code == 401
        async with shift.get_db() as db:
            rows = await db.fetch("SELECT token FROM sessions WHERE token=?", "expired-token")
        assert rows == []

    asyncio.run(scenario())

def test_backup_export_contains_only_requested_users_data(monkeypatch, tmp_path):
    import json
    from datetime import datetime, timezone

    db_path = tmp_path / "backup-export.sqlite"
    monkeypatch.setattr(shift, "USE_PG", False)
    monkeypatch.setattr(shift, "DB_PATH", str(db_path))
    monkeypatch.setattr(shift, "pool", None)
    monkeypatch.setattr(shift, "ACTIVE_PG", False)

    async def scenario():
        await shift.init_db()
        async with shift.get_db() as db:
            await db.run(
                "INSERT INTO shifts(user_id, shift_date, kind) VALUES(?,?,?)",
                777007, "2027-01-01", "night",
            )
            await db.run(
                "INSERT INTO shifts(user_id, shift_date, kind) VALUES(?,?,?)",
                777008, "2027-01-01", "day",
            )
            await db.run(
                "INSERT INTO sessions(token, user_id, created_at) VALUES(?,?,?)",
                "private-session-token", 777007, datetime.now(timezone.utc).isoformat(),
            )
            await db.commit()
        response = await shift.export_backup(user_id=777007)
        backup = json.loads(response.body)
        assert backup["format"] == "shift-2-2-backup"
        assert backup["shifts"] == [{"date": "2027-01-01", "kind": "night"}]
        assert "sessions" not in backup
        assert "private-session-token" not in response.body.decode()

    asyncio.run(scenario())



def test_postgres_migrates_legacy_schema_when_database_is_available(monkeypatch):
    import os
    dsn = os.getenv("SHIFT_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("PostgreSQL integration service is not configured")

    import asyncpg

    async def scenario():
        # This database is a disposable CI service, never a production database.
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP TABLE IF EXISTS production")
            await conn.execute("DROP TABLE IF EXISTS combo")
            await conn.execute(
                "CREATE TABLE production (user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, "
                "preset TEXT NOT NULL, plan_kg DOUBLE PRECISION NOT NULL, pallets TEXT NOT NULL, "
                "PRIMARY KEY(user_id, shift_date))"
            )
            await conn.execute(
                "INSERT INTO production(user_id, shift_date, preset, plan_kg, pallets) "
                "VALUES($1,$2,$3,$4,$5)",
                777010, "2027-01-02", "daezh", 16000, '{"a": 2}',
            )
            await conn.execute(
                "CREATE TABLE combo (user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, "
                "PRIMARY KEY(user_id, shift_date))"
            )
        finally:
            await conn.close()

        monkeypatch.setattr(shift, "DATABASE_URL", dsn)
        monkeypatch.setattr(shift, "USE_PG", True)
        monkeypatch.setattr(shift, "ACTIVE_PG", False)
        monkeypatch.setattr(shift, "pool", None)
        await shift.init_db()
        try:
            async with shift.get_db() as db:
                production = await db.fetch(
                    "SELECT preset_snapshot FROM production WHERE user_id=? AND shift_date=?",
                    777010, "2027-01-02",
                )
                combo_columns = await db.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='combo' "
                    "AND column_name='points'"
                )
                combo_default = await db.fetch(
                    "SELECT column_default, is_nullable FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name='combo' "
                    "AND column_name='points'"
                )
            assert production and production[0][0]
            assert combo_columns == [("points",)]
            assert combo_default == [("0", "NO")]
        finally:
            await shift.pool.close()
            shift.pool = None
            shift.ACTIVE_PG = False

    asyncio.run(scenario())
