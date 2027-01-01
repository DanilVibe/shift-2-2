import asyncio, hashlib, hmac, json, logging, os, secrets, string, time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit, urlunsplit, urlencode

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.filters import Command, CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp,
                           Message, ReplyKeyboardRemove, WebAppInfo)
from collections import defaultdict, deque
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("shift")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# На Render RENDER_EXTERNAL_URL подставляется автоматически
APP_URL = (os.getenv("APP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
INIT_DATA_MAX_AGE = 7 * 24 * 3600  # initData старше 7 дней не принимаем
INIT_DATA_FUTURE_TOLERANCE = 5 * 60
SESSION_TTL = 90 * 24 * 3600  # одноразовый код создаёт сессию на 90 дней

# ---- хранилище -------------------------------------------------------------
# DATABASE_URL (Postgres, например Neon) — данные хранятся навсегда.
# Без него используется файл SQLite (на бесплатном Render он стирается при перезапуске!).
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))  # так задумано переменной окружения
ACTIVE_PG = False  # так происходит на самом деле — проверяется при старте и может переключиться на лету
DB_PATH = os.getenv("DB_PATH", "shifts.db")
pool = None


def clean_dsn(url: str) -> str:
    """Убираем параметры, которые asyncpg не понимает (channel_binding у Neon)."""
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


def to_pg(sql: str) -> str:
    n, out = 0, []
    for ch in sql:
        if ch == "?":
            n += 1
            out.append(f"${n}")
        else:
            out.append(ch)
    return "".join(out)


class DB:
    """Единый интерфейс для SQLite и Postgres. SQL пишем с плейсхолдерами '?'."""
    def __init__(self, conn, pg: bool):
        self.conn, self.pg = conn, pg

    async def fetch(self, sql, *args):
        if self.pg:
            return [tuple(r) for r in await self.conn.fetch(to_pg(sql), *args)]
        cur = await self.conn.execute(sql, args)
        return await cur.fetchall()

    async def run(self, sql, *args):
        if self.pg:
            await self.conn.execute(to_pg(sql), *args)
        else:
            await self.conn.execute(sql, args)

    async def commit(self):
        if not self.pg:
            await self.conn.commit()


@asynccontextmanager
async def get_db():
    # If PostgreSQL is configured, never silently switch to a separate SQLite
    # database. That would make successful writes appear to vanish later.
    if USE_PG:
        if not ACTIVE_PG or pool is None:
            raise RuntimeError(
                "DATABASE_URL is configured, but PostgreSQL is not available; "
                "refusing to use a separate SQLite database."
            )
        try:
            conn = await pool.acquire()
        except Exception as e:
            log.error("DB: PostgreSQL connection unavailable; refusing SQLite fallback: %s", e)
            raise RuntimeError(
                "PostgreSQL is temporarily unavailable; no data was written to a fallback database."
            ) from e
        try:
            yield DB(conn, True)
        finally:
            await pool.release(conn)
        return

    # SQLite is used only when DATABASE_URL is intentionally not configured.
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)) or ".", exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as c:
        yield DB(c, False)


async def init_db():
    global pool, ACTIVE_PG
    if USE_PG:
        import asyncpg
        try:
            # statement_cache_size=0 — совместимость с пулером соединений Neon
            pool = await asyncpg.create_pool(clean_dsn(DATABASE_URL), min_size=1, max_size=5,
                                             statement_cache_size=0, timeout=10)
            ACTIVE_PG = True
            log.info("DB: Postgres (постоянное хранилище)")
        except Exception as e:
            log.critical(
                "DB: PostgreSQL is configured but unavailable; refusing to start "
                "with a separate SQLite database: %s", e
            )
            raise RuntimeError(
                "DATABASE_URL is configured but PostgreSQL could not be reached. "
                "Fix the database connection before starting the application."
            ) from e
    if not USE_PG:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)) or ".", exist_ok=True)
        log.warning(
            "DB: SQLite %s — use a persistent disk or PostgreSQL for production data.",
            os.path.abspath(DB_PATH)
        )
    async with get_db() as db:
        await db.run("""CREATE TABLE IF NOT EXISTS shifts (
            user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY(user_id, shift_date))""")
        await db.run("""CREATE TABLE IF NOT EXISTS production (
            user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, preset TEXT NOT NULL,
            plan_kg DOUBLE PRECISION NOT NULL, pallets TEXT NOT NULL, preset_snapshot TEXT,
            PRIMARY KEY(user_id, shift_date))""")
        if db.pg:
            await db.run("ALTER TABLE production ADD COLUMN IF NOT EXISTS preset_snapshot TEXT")
        else:
            columns = await db.fetch("PRAGMA table_info(production)")
            if not any(row[1] == "preset_snapshot" for row in columns):
                await db.run("ALTER TABLE production ADD COLUMN preset_snapshot TEXT")
        await db.run("""CREATE TABLE IF NOT EXISTS combo (
            user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, points DOUBLE PRECISION NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, shift_date))""")
        await db.run("""CREATE TABLE IF NOT EXISTS login_codes (
            code TEXT PRIMARY KEY, user_id BIGINT NOT NULL, expires_at TEXT NOT NULL)""")
        await db.run("""CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY, user_id BIGINT NOT NULL, created_at TEXT NOT NULL)""")
        await db.run("""CREATE TABLE IF NOT EXISTS goals (
            user_id BIGINT NOT NULL, year INTEGER NOT NULL, month INTEGER NOT NULL,
            target_money DOUBLE PRECISION NOT NULL, PRIMARY KEY(user_id, year, month))""")
        await db.run("""CREATE TABLE IF NOT EXISTS user_settings (
            user_id BIGINT PRIMARY KEY, anchor_date TEXT NOT NULL,
            cycle TEXT NOT NULL, rate_per_point DOUBLE PRECISION NOT NULL)""")
        await db.run("""CREATE TABLE IF NOT EXISTS custom_presets (
            user_id BIGINT NOT NULL, preset_key TEXT NOT NULL, name TEXT NOT NULL,
            plan_kg DOUBLE PRECISION NOT NULL, points_per_plan DOUBLE PRECISION NOT NULL,
            items TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, preset_key))""")
        # Backfill snapshots for existing production rows before future template
        # edits can change their historical calculations.
        legacy_rows = await db.fetch(
            "SELECT user_id, shift_date, preset FROM production WHERE preset_snapshot IS NULL")
        for legacy_user_id, legacy_date, legacy_key in legacy_rows:
            custom = await db.fetch(
                "SELECT name, plan_kg, points_per_plan, items FROM custom_presets "
                "WHERE user_id=? AND preset_key=?", legacy_user_id, legacy_key)
            if custom:
                name, plan, points, items_json = custom[0]
                try:
                    items = json.loads(items_json)
                except (TypeError, ValueError):
                    items = []
                snapshot = {"name": name, "plan": plan, "points": points, "items": items}
            elif legacy_key in PRESETS:
                source = PRESETS[legacy_key]
                snapshot = {
                    "name": source["name"], "plan": source["plan"],
                    "points": source.get("points", POINTS_PER_PLAN),
                    "items": source["items"], "manual": bool(source.get("manual")),
                }
            else:
                continue
            await db.run(
                "UPDATE production SET preset_snapshot=? "
                "WHERE user_id=? AND shift_date=? AND preset_snapshot IS NULL",
                json.dumps(snapshot), legacy_user_id, legacy_date)
        if db.pg:
            await db.run(
                "ALTER TABLE combo ADD COLUMN IF NOT EXISTS points DOUBLE PRECISION NOT NULL DEFAULT 0"
            )
        else:
            try:  # миграция старого файла SQLite
                await db.run("ALTER TABLE combo ADD COLUMN points REAL NOT NULL DEFAULT 0")
            except Exception:
                pass
        await db.commit()


# ---- логика графика ---------------------------------------------------------
ANCHOR = date(2026, 12, 3)  # 3 декабря 2026 — день (не менять)
CYCLE = ["day", "night", "recovery", "off"]
OVERRIDES = {"day", "night", "recovery", "off"}   # ручная замена основной смены (цикл не сдвигается)
EXTRAS = {"extra_day", "extra_night"}             # дополнительные смены
ALLOWED = OVERRIDES | EXTRAS | {"reset"}

# Продукция: баллы = сделанные кг / план смены * баллы за план
POINTS_PER_PLAN = 4
RATE = float(os.getenv("RATE_PER_POINT", "1792"))  # рублей за 1 балл
PRESETS = {
    "daezh":   {"name": "Даеж", "plan": 16000, "items": [{"key": "a", "name": "Даеж", "kg": 300}]},
    "candy35": {"name": "Конфеты 35", "plan": 13900, "items": [{"key": "a", "name": "Конфеты 35", "kg": 288}]},
    "mix":     {"name": "1,5 кг + 4 кг", "plan": 13900,
                "items": [{"key": "a", "name": "1,5 кг", "kg": 240}, {"key": "b", "name": "4 кг", "kg": 288}]},
    "k15":     {"name": "1,5 кг всю смену", "plan": 13900, "items": [{"key": "a", "name": "1,5 кг", "kg": 240}]},
    # 12000 кг = 60 поддонов по 200 кг, за план 3,5 балла
    "shed":    {"name": "Шедевр, кокос", "plan": 12000, "points": 3.5,
                "items": [{"key": "a", "name": "Шедевр, кокос", "kg": 200}]},
    # баллы вводятся напрямую (если забыли, какая была продукция)
    "manual":  {"name": "Баллы вручную", "plan": 0, "points": 0, "manual": True, "items": []},
}


def calc_prod(preset: str, plan: float, pallets: dict, presets: dict = None):
    p = (presets or PRESETS)[preset]
    if p.get("manual"):
        return 0.0, round(float(pallets.get("points", 0) or 0), 2)
    kg = sum(float(pallets.get(i["key"], 0) or 0) * i["kg"] for i in p["items"])
    points = round(kg / plan * p.get("points", POINTS_PER_PLAN), 2) if plan > 0 else 0.0
    return round(kg, 1), points


def base_shift(d: date, anchor: date = None, cycle: list = None) -> str:
    anchor = anchor if anchor is not None else ANCHOR
    cycle = cycle if cycle else CYCLE
    return cycle[(d - anchor).days % len(cycle)]


DEFAULT_PRESETS = PRESETS  # оставляем как стартовый набор для новых пользователей


async def get_settings(db: DB, user_id: int) -> dict:
    """Настройки цикла и ставки пользователя. Если он их не менял — те же
    значения, что были раньше зашиты в коде, так что ничего не меняется,
    пока человек сам не откроет экран настроек."""
    rows = await db.fetch(
        "SELECT anchor_date, cycle, rate_per_point FROM user_settings WHERE user_id=?", user_id)
    if not rows:
        return {"anchor": ANCHOR, "cycle": list(CYCLE), "rate": RATE}
    anchor_s, cycle_s, rate = rows[0]
    try:
        cycle = json.loads(cycle_s)
        if not cycle or not all(c in OVERRIDES for c in cycle):
            cycle = list(CYCLE)
    except Exception:
        cycle = list(CYCLE)
    try:
        anchor = date.fromisoformat(str(anchor_s))
    except Exception:
        anchor = ANCHOR
    return {"anchor": anchor, "cycle": cycle, "rate": float(rate)}


async def get_presets(db: DB, user_id: int) -> dict:
    """Продукция пользователя. Пока он не открыл настройки и не сохранил
    свою — использует тот же набор, что был зашит в коде изначально."""
    rows = await db.fetch(
        "SELECT preset_key, name, plan_kg, points_per_plan, items FROM custom_presets "
        "WHERE user_id=? ORDER BY sort_order, preset_key", user_id)
    if not rows:
        return DEFAULT_PRESETS
    out = {}
    for key, name, plan, pts, items_j in rows:
        try:
            items = json.loads(items_j)
        except Exception:
            items = []
        out[key] = {"name": name, "plan": plan, "points": pts, "items": items}
    out["manual"] = {"name": "Баллы вручную", "plan": 0, "points": 0, "manual": True, "items": []}
    return out


async def load_prod(db: DB, user_id: int, first: date, last: date, presets: dict) -> dict:
    rows = await db.fetch(
        "SELECT shift_date, preset, plan_kg, pallets, preset_snapshot FROM production "
        "WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, first.isoformat(), last.isoformat())
    out = {}
    for sd, pr, plan, pj, snapshot_j in rows:
        pal = json.loads(pj or "{}")
        snapshot = None
        if snapshot_j:
            try:
                snapshot = json.loads(snapshot_j)
            except (TypeError, ValueError):
                snapshot = None
        if snapshot and isinstance(snapshot, dict) and isinstance(snapshot.get("items"), list):
            kg, pts = calc_prod(pr, plan, pal, {pr: snapshot})
            name = snapshot.get("name") or pr
        elif pr in presets:
            kg, pts = calc_prod(pr, plan, pal, presets)
            name = presets[pr]["name"]
        elif pr == "manual":
            kg, pts, name = 0.0, round(float(pal.get("points", 0) or 0), 2), "Баллы вручную"
        else:
            continue
        out[sd] = {"preset": pr, "name": name, "plan": plan, "pallets": pal, "kg": kg, "points": pts}
    return out


async def load_month(db: DB, user_id: int, first: date, last: date, presets: dict):
    a, b = first.isoformat(), last.isoformat()
    saved = {r[0]: r[1] for r in await db.fetch(
        "SELECT shift_date, kind FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, a, b)}
    prod = await load_prod(db, user_id, first, last, presets)
    combos = {r[0]: float(r[1]) for r in await db.fetch(
        "SELECT shift_date, points FROM combo WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, a, b)}
    return saved, prod, combos


# ---- Telegram: проверка подписи --------------------------------------------
bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()


def validate_init_data(init_data: str) -> int:
    if not BOT_TOKEN:
        raise HTTPException(500, "На сервере не задан BOT_TOKEN")
    if not init_data:
        raise HTTPException(401, "Откройте приложение кнопкой в Telegram")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Нет подписи Telegram")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(401, "Неверная подпись Telegram (проверьте BOT_TOKEN)")
    try:
        auth_age = time.time() - int(pairs.get("auth_date", "0"))
        if auth_age > INIT_DATA_MAX_AGE:
            raise HTTPException(401, "Сессия устарела, откройте приложение заново")
        if auth_age < -INIT_DATA_FUTURE_TOLERANCE:
            raise HTTPException(401, "Некорректное время авторизации Telegram")
        return int(json.loads(pairs["user"])["id"])
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Не удалось определить пользователя")


async def get_user(authorization: str = Header(default="")) -> int:
    if authorization.startswith("tma "):
        return validate_init_data(authorization[4:])
    if authorization.startswith("session "):
        token = authorization[8:].strip()
        if not token:
            raise HTTPException(401, "Сессия недействительна, войдите по новому коду")
        async with get_db() as db:
            rows = await db.fetch("SELECT user_id, created_at FROM sessions WHERE token=?", token)
            if rows:
                try:
                    created = datetime.fromisoformat(str(rows[0][1]))
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    expired = (datetime.now(timezone.utc) - created).total_seconds() > SESSION_TTL
                except (TypeError, ValueError):
                    expired = True
                if expired:
                    await db.run("DELETE FROM sessions WHERE token=?", token)
                    await db.commit()
                    rows = []
        if not rows:
            raise HTTPException(401, "Сессия недействительна или истекла, войдите по новому коду")
        return int(rows[0][0])
    raise HTTPException(401, "Откройте приложение кнопкой в Telegram или войдите по коду")


LOGIN_CODE_ALPHABET = "".join(c for c in string.ascii_uppercase + string.digits if c not in "0O1I")
LOGIN_CODE_TTL = 10 * 60  # код действует 10 минут


def make_login_code() -> str:
    return "".join(secrets.choice(LOGIN_CODE_ALPHABET) for _ in range(8))


# Простая защита от перебора кодов: не больше RATE_LIMIT_MAX попыток входа
# с одного адреса за RATE_LIMIT_WINDOW секунд. Хранится в памяти процесса —
# для одного личного сервиса этого достаточно, при перезапуске сбрасывается.
_login_attempts: dict[str, deque] = defaultdict(deque)
RATE_LIMIT_WINDOW = 60
RATE_LIMIT_MAX = 10


def client_ip(request: Request) -> str:
    # Do not trust a client-supplied X-Forwarded-For header without an
    # explicit trusted-proxy boundary; it can be spoofed to evade rate limits.
    return request.client.host if request.client else "unknown"


def check_rate_limit(ip: str):
    now = time.time()
    dq = _login_attempts[ip]
    while dq and now - dq[0] > RATE_LIMIT_WINDOW:
        dq.popleft()
    if len(dq) >= RATE_LIMIT_MAX:
        raise HTTPException(429, "Слишком много попыток входа, подождите минуту и попробуйте снова")
    dq.append(now)
    if len(_login_attempts) > 5000:
        # Prune stale entries for inactive IPs as well as the current client.
        cutoff = now - RATE_LIMIT_WINDOW
        for key in list(_login_attempts):
            entries = _login_attempts[key]
            while entries and entries[0] <= cutoff:
                entries.popleft()
            if not entries:
                del _login_attempts[key]
            if len(_login_attempts) <= 4000:
                break


def month_range(year: int, month: int):
    if not (1 <= month <= 12 and 1900 <= year <= 2200):
        raise HTTPException(400, "Неверный месяц")
    first = date(year, month, 1)
    nxt = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return first, nxt - timedelta(days=1)


class ShiftUpdate(BaseModel):
    date: str
    kind: str


class ProdUpdate(BaseModel):
    date: str
    preset: str          # ключ из PRESETS или "none" (удалить)
    plan_kg: float = 0
    pallets: dict = {}


class ComboUpdate(BaseModel):
    date: str
    on: bool
    points: float = 0


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    task = None
    if bot and APP_URL.startswith("https://"):
        try:  # синяя кнопка меню слева от поля ввода
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="График", web_app=WebAppInfo(url=APP_URL)))
        except Exception as e:
            log.warning("menu button: %s", e)
    if bot:
        task = asyncio.create_task(dp.start_polling(bot, handle_signals=False, close_bot_session=False))
    else:
        log.warning("BOT_TOKEN не задан: бот и авторизация не работают")
    yield
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await bot.session.close()
    if pool:
        await pool.close()


app = FastAPI(title="SHIFT 2/2", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@dp.message(CommandStart())
async def start(message: Message):
    if not APP_URL.startswith("https://"):
        await message.answer("Приложение не настроено: APP_URL должен начинаться с https://")
        return
    # Только inline-кнопка (или кнопка меню) передаёт подписанный initData.
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📅 Открыть мой график", web_app=WebAppInfo(url=APP_URL))]])
    await message.answer("Привет! Это твой календарь SHIFT 2/2.\n"
                         "Цикл: ☀️ день → 🌙 ночь → 😴 отсыпной → 🟢 выходной.",
                         reply_markup=ReplyKeyboardRemove())
    await message.answer("Нажми, чтобы открыть:", reply_markup=kb)


@dp.message(Command("login"))
async def login_cmd(message: Message):
    code = make_login_code()
    expires = (datetime.now(timezone.utc) + timedelta(seconds=LOGIN_CODE_TTL)).isoformat()
    async with get_db() as db:
        # на всякий случай чистим старые просроченные коды этого пользователя
        await db.run("DELETE FROM login_codes WHERE user_id=?", message.from_user.id)
        await db.run("INSERT INTO login_codes(code, user_id, expires_at) VALUES(?,?,?)",
                     code, message.from_user.id, expires)
        await db.commit()
    await message.answer(
        f"Код для входа без Telegram (например, с иконки на экране «Домой»):\n\n"
        f"`{code}`\n\n"
        f"Действует 10 минут и работает один раз. Введите его в приложении на экране входа.",
        parse_mode="Markdown")


@app.get("/")
async def index():
    return FileResponse("static/index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    # Report the configured database truthfully. A failed PostgreSQL check must
    # never be presented as a healthy SQLite-backed application.
    db_ok = True
    try:
        async with get_db() as db:
            await db.fetch("SELECT 1")
    except Exception as e:
        log.warning("health db ping failed: %s", e)
        db_ok = False
    configured_db = "postgres" if USE_PG else "sqlite"
    return {
        "ok": db_ok,
        "db": configured_db,
        "db_configured": configured_db,
        "db_ok": db_ok,
    }


@app.get("/api/presets")
async def presets(user_id: int = Depends(get_user)):
    async with get_db() as db:
        return await get_presets(db, user_id)


class LoginRequest(BaseModel):
    code: str


@app.post("/api/session")
async def create_session(payload: LoginRequest, request: Request):
    check_rate_limit(client_ip(request))
    code = payload.code.strip().upper().replace(" ", "")
    if not code:
        raise HTTPException(400, "Введите код")
    async with get_db() as db:
        # Atomic consume prevents two simultaneous requests from reusing one code.
        consumed = await db.fetch(
            "DELETE FROM login_codes WHERE code=? AND expires_at>? RETURNING user_id",
            code, datetime.now(timezone.utc).isoformat())
        if not consumed:
            raise HTTPException(400, "Неверный или просроченный код, запросите новый командой /login в боте")
        user_id = consumed[0][0]
        token = secrets.token_urlsafe(32)
        await db.run("INSERT INTO sessions(token, user_id, created_at) VALUES(?,?,?)",
                     token, int(user_id), datetime.now(timezone.utc).isoformat())
        await db.commit()
    return {"token": token}


def build_days(saved, prod, combos, first, last, anchor, cycle):
    days, d = [], first
    while d <= last:
        iso, auto = d.isoformat(), base_shift(d, anchor, cycle)
        kind = saved.get(iso)
        days.append({
            "date": iso,
            "auto": auto,
            "base": kind if kind in OVERRIDES else auto,
            "extra": kind if kind in EXTRAS else None,
            "prod": prod.get(iso),
            "combo": combos.get(iso),
        })
        d += timedelta(days=1)
    return days


def build_goal(target_money: float, stats: dict, first: date, last: date, anchor, cycle):
    if not target_money or target_money <= 0:
        return None
    today = date.today()
    remaining_workdays = 0
    d = max(first, today)
    while d <= last:
        if base_shift(d, anchor, cycle) in ("day", "night"):
            remaining_workdays += 1
        d += timedelta(days=1)
    earned = stats.get("money", 0)
    remaining_money = max(0, target_money - earned)
    progress = min(100, round(earned / target_money * 100)) if target_money > 0 else 0
    per_shift = round(remaining_money / remaining_workdays) if remaining_workdays > 0 else None
    return {
        "target_money": target_money,
        "earned": earned,
        "remaining_money": remaining_money,
        "progress": progress,
        "remaining_workdays": remaining_workdays,
        "per_shift": per_shift,
        "reached": earned >= target_money,
    }


def build_stats(saved, prod, combos, first, last, anchor, cycle, rate):
    counts = {"day": 0, "night": 0, "recovery": 0, "off": 0, "extra_night": 0, "extra_day": 0}
    d = first
    while d <= last:
        kind = saved.get(d.isoformat())
        counts[kind if kind in OVERRIDES else base_shift(d, anchor, cycle)] += 1
        if kind in EXTRAS:
            counts[kind] += 1
        d += timedelta(days=1)
    prod_pts = sum(p["points"] for p in prod.values())
    combo_pts = sum(combos.values())
    counts["prod_points"] = round(prod_pts, 2)
    counts["combo_points"] = round(combo_pts, 2)
    counts["points"] = round(prod_pts + combo_pts, 2)
    counts["money"] = round((prod_pts + combo_pts) * rate)
    counts["rate"] = rate
    counts["manual_points"] = round(sum(p["points"] for p in prod.values() if p["preset"] == "manual"), 2)
    counts["kg"] = round(sum(p["kg"] for p in prod.values()))
    counts["combo"] = len(combos)
    return counts


@app.get("/api/month")
async def month_combined(year: int, month: int, user_id: int = Depends(get_user)):
    """Календарь, статистика и цель за один проход: один запрос вместо двух,
    чтобы открытие месяца не ждало двух отдельных обращений к серверу."""
    first, last = month_range(year, month)
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        presets_d = await get_presets(db, user_id)
        saved, prod, combos = await load_month(db, user_id, first, last, presets_d)
        rows = await db.fetch(
            "SELECT target_money FROM goals WHERE user_id=? AND year=? AND month=?", user_id, year, month)
    anchor, cycle, rate = settings["anchor"], settings["cycle"], settings["rate"]
    stats = build_stats(saved, prod, combos, first, last, anchor, cycle, rate)
    goal = build_goal(float(rows[0][0]), stats, first, last, anchor, cycle) if rows else None
    return {
        "year": year, "month": month,
        "days": build_days(saved, prod, combos, first, last, anchor, cycle),
        "stats": stats,
        "goal": goal,
    }


class GoalUpdate(BaseModel):
    year: int
    month: int
    target_money: float = 0


@app.post("/api/goal")
async def set_goal(payload: GoalUpdate, user_id: int = Depends(get_user)):
    month_range(payload.year, payload.month)  # валидация месяца/года
    async with get_db() as db:
        if payload.target_money <= 0:
            await db.run("DELETE FROM goals WHERE user_id=? AND year=? AND month=?",
                         user_id, payload.year, payload.month)
        else:
            if payload.target_money > 100_000_000:
                raise HTTPException(400, "Слишком большая цель")
            await db.run("INSERT INTO goals(user_id, year, month, target_money) VALUES(?,?,?,?) "
                         "ON CONFLICT(user_id, year, month) DO UPDATE SET target_money=excluded.target_money",
                         user_id, payload.year, payload.month, float(payload.target_money))
        await db.commit()
    return {"ok": True}


@app.get("/api/calendar")
async def calendar(year: int, month: int, user_id: int = Depends(get_user)):
    first, last = month_range(year, month)
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        presets_d = await get_presets(db, user_id)
        saved, prod, combos = await load_month(db, user_id, first, last, presets_d)
    return {"year": year, "month": month,
            "days": build_days(saved, prod, combos, first, last, settings["anchor"], settings["cycle"])}


@app.post("/api/shift")
async def update_shift(payload: ShiftUpdate, user_id: int = Depends(get_user)):
    try:
        d = date.fromisoformat(payload.date)
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    if payload.kind not in ALLOWED:
        raise HTTPException(400, "Неизвестный тип смены")
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        if payload.kind == "reset" or (payload.kind in OVERRIDES and payload.kind == base_shift(d, settings["anchor"], settings["cycle"])):
            await db.run("DELETE FROM shifts WHERE user_id=? AND shift_date=?", user_id, d.isoformat())
        else:
            await db.run("INSERT INTO shifts(user_id, shift_date, kind) VALUES(?,?,?) "
                         "ON CONFLICT(user_id, shift_date) DO UPDATE SET kind=excluded.kind",
                         user_id, d.isoformat(), payload.kind)
        await db.commit()
    return {"ok": True}


@app.get("/api/year")
async def year_stats(year: int, user_id: int = Depends(get_user)):
    """Статистика за весь год одним проходом: по одному запросу на каждую
    таблицу вместо 12 отдельных обращений по месяцам."""
    if not 1900 <= year <= 2200:
        raise HTTPException(400, "Неверный год")
    first, last = date(year, 1, 1), date(year, 12, 31)
    a, b = first.isoformat(), last.isoformat()
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        presets_d = await get_presets(db, user_id)
        saved_rows = await db.fetch(
            "SELECT shift_date, kind FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, a, b)
        prod_rows = await db.fetch(
            "SELECT shift_date, preset, plan_kg, pallets, preset_snapshot FROM production "
            "WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, a, b)
        combo_rows = await db.fetch(
            "SELECT shift_date, points FROM combo WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, a, b)
    anchor, cycle, rate = settings["anchor"], settings["cycle"], settings["rate"]

    by_month_saved = {m: {} for m in range(1, 13)}
    for sd, kind in saved_rows:
        by_month_saved[int(sd[5:7])][sd] = kind
    by_month_prod = {m: {} for m in range(1, 13)}
    for sd, pr, plan, pj, snapshot_j in prod_rows:
        pal = json.loads(pj or "{}")
        snapshot = None
        if snapshot_j:
            try:
                snapshot = json.loads(snapshot_j)
            except (TypeError, ValueError):
                snapshot = None
        if snapshot and isinstance(snapshot, dict) and isinstance(snapshot.get("items"), list):
            kg, pts = calc_prod(pr, plan, pal, {pr: snapshot})
            name = snapshot.get("name") or pr
        elif pr in presets_d:
            kg, pts = calc_prod(pr, plan, pal, presets_d)
            name = presets_d[pr]["name"]
        elif pr == "manual":
            kg, pts, name = 0.0, round(float(pal.get("points", 0) or 0), 2), "Баллы вручную"
        else:
            continue
        by_month_prod[int(sd[5:7])][sd] = {"preset": pr, "name": name, "plan": plan,
                                           "pallets": pal, "kg": kg, "points": pts}
    by_month_combo = {m: {} for m in range(1, 13)}
    for sd, pts in combo_rows:
        by_month_combo[int(sd[5:7])][sd] = float(pts)

    months = []
    for m in range(1, 13):
        mf, ml = month_range(year, m)
        st = build_stats(by_month_saved[m], by_month_prod[m], by_month_combo[m], mf, ml, anchor, cycle, rate)
        months.append({"month": m, "points": st["points"], "money": st["money"], "kg": st["kg"]})
    totals = {
        "points": round(sum(mo["points"] for mo in months), 2),
        "money": round(sum(mo["money"] for mo in months)),
        "kg": round(sum(mo["kg"] for mo in months)),
    }
    return {"year": year, "months": months, "totals": totals}


@app.get("/api/stats")
async def stats(year: int, month: int, user_id: int = Depends(get_user)):
    first, last = month_range(year, month)
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        presets_d = await get_presets(db, user_id)
        saved, prod, combos = await load_month(db, user_id, first, last, presets_d)
    return build_stats(saved, prod, combos, first, last, settings["anchor"], settings["cycle"], settings["rate"])


@app.post("/api/production")
async def update_production(payload: ProdUpdate, user_id: int = Depends(get_user)):
    try:
        d = date.fromisoformat(payload.date)
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    upsert = ("INSERT INTO production(user_id, shift_date, preset, plan_kg, pallets, preset_snapshot) "
              "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id, shift_date) DO UPDATE SET preset=excluded.preset, "
              "plan_kg=excluded.plan_kg, pallets=excluded.pallets, preset_snapshot=excluded.preset_snapshot")
    async with get_db() as db:
        presets_d = await get_presets(db, user_id)
        if payload.preset == "none":
            await db.run("DELETE FROM production WHERE user_id=? AND shift_date=?", user_id, d.isoformat())
        else:
            if payload.preset not in presets_d:
                raise HTTPException(400, "Неизвестная продукция")
            if presets_d[payload.preset].get("manual"):
                try:
                    v = float(payload.pallets.get("points", 0) or 0)
                except (TypeError, ValueError):
                    raise HTTPException(400, "Неверные баллы")
                if not 0 <= v <= 100:
                    raise HTTPException(400, "Неверные баллы")
                snapshot = {"name": presets_d[payload.preset]["name"], "plan": 0, "points": 0,
                            "manual": True, "items": []}
                await db.run(upsert, user_id, d.isoformat(), payload.preset, 0.0,
                             json.dumps({"points": v}), json.dumps(snapshot))
            else:
                if not (0 < payload.plan_kg <= 1_000_000):
                    raise HTTPException(400, "Неверный план")
                clean = {}
                for i in presets_d[payload.preset]["items"]:
                    try:
                        v = float(payload.pallets.get(i["key"], 0) or 0)
                    except (TypeError, ValueError):
                        raise HTTPException(400, "Неверное число поддонов")
                    if not 0 <= v <= 10000:
                        raise HTTPException(400, "Неверное число поддонов")
                    clean[i["key"]] = v
                snapshot = {
                    "name": presets_d[payload.preset]["name"],
                    "plan": presets_d[payload.preset]["plan"],
                    "points": presets_d[payload.preset].get("points", POINTS_PER_PLAN),
                    "items": presets_d[payload.preset]["items"],
                }
                await db.run(upsert, user_id, d.isoformat(), payload.preset, float(payload.plan_kg),
                             json.dumps(clean), json.dumps(snapshot))
        await db.commit()
    return {"ok": True}


class SettingsUpdate(BaseModel):
    anchor: str          # дата, с которой начинается первый шаг цикла, YYYY-MM-DD
    cycle: list          # например ["day","night","recovery","off"]
    rate: float          # рублей за один балл


@app.get("/api/export")
async def export_backup(user_id: int = Depends(get_user)):
    """Download only the authenticated user's schedule, earnings and settings."""
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        presets_d = await get_presets(db, user_id)
        shifts = await db.fetch(
            "SELECT shift_date, kind FROM shifts WHERE user_id=? ORDER BY shift_date", user_id)
        production = await db.fetch(
            "SELECT shift_date, preset, plan_kg, pallets, preset_snapshot FROM production "
            "WHERE user_id=? ORDER BY shift_date", user_id)
        combos = await db.fetch(
            "SELECT shift_date, points FROM combo WHERE user_id=? ORDER BY shift_date", user_id)
        goals = await db.fetch(
            "SELECT year, month, target_money FROM goals WHERE user_id=? ORDER BY year, month", user_id)
        custom = await db.fetch(
            "SELECT preset_key, name, plan_kg, points_per_plan, items, sort_order "
            "FROM custom_presets WHERE user_id=? ORDER BY sort_order, preset_key", user_id)

    backup = {
        "format": "shift-2-2-backup",
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "settings": {
            "anchor": settings["anchor"].isoformat(),
            "cycle": settings["cycle"],
            "rate": settings["rate"],
        },
        "presets": [{"key": key, **value} for key, value in presets_d.items()],
        "custom_presets": [
            {"key": key, "name": name, "plan": plan, "points": points,
             "items": json.loads(items_json or "[]"), "sort_order": sort_order}
            for key, name, plan, points, items_json, sort_order in custom
        ],
        "shifts": [{"date": sd, "kind": kind} for sd, kind in shifts],
        "production": [
            {"date": sd, "preset": preset, "plan_kg": plan, "pallets": json.loads(pallets or "{}"),
             "preset_snapshot": json.loads(snapshot) if snapshot else None}
            for sd, preset, plan, pallets, snapshot in production
        ],
        "combo": [{"date": sd, "points": points} for sd, points in combos],
        "goals": [{"year": year, "month": month, "target_money": target} for year, month, target in goals],
    }
    filename = f"shift-2-2-backup-{date.today().isoformat()}.json"
    return JSONResponse(
        content=backup,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/settings")
async def get_settings_ep(user_id: int = Depends(get_user)):
    async with get_db() as db:
        settings = await get_settings(db, user_id)
        presets_d = await get_presets(db, user_id)
    products = [{"key": k, **v} for k, v in presets_d.items() if not v.get("manual")]
    return {"anchor": settings["anchor"].isoformat(), "cycle": settings["cycle"],
            "rate": settings["rate"], "products": products}


@app.post("/api/settings")
async def update_settings(payload: SettingsUpdate, user_id: int = Depends(get_user)):
    try:
        anchor = date.fromisoformat(payload.anchor)
    except ValueError:
        raise HTTPException(400, "Неверная дата начала цикла")
    cycle = [c for c in payload.cycle if c in OVERRIDES]
    if not 1 <= len(cycle) <= 14:
        raise HTTPException(400, "Цикл должен быть от 1 до 14 шагов")
    if not 1 <= payload.rate <= 1_000_000:
        raise HTTPException(400, "Неверная ставка за балл")
    async with get_db() as db:
        await db.run("INSERT INTO user_settings(user_id, anchor_date, cycle, rate_per_point) VALUES(?,?,?,?) "
                     "ON CONFLICT(user_id) DO UPDATE SET anchor_date=excluded.anchor_date, "
                     "cycle=excluded.cycle, rate_per_point=excluded.rate_per_point",
                     user_id, anchor.isoformat(), json.dumps(cycle), float(payload.rate))
        await db.commit()
    return {"ok": True}


class ProductItem(BaseModel):
    key: str
    name: str
    kg: float


class ProductIn(BaseModel):
    key: str
    name: str
    plan: float
    points: float = 4
    items: list[ProductItem]


class ProductsUpdate(BaseModel):
    products: list[ProductIn]


class FullSettingsUpdate(SettingsUpdate):
    products: list[ProductIn]


@app.post("/api/settings/full")
async def update_full_settings(payload: FullSettingsUpdate, user_id: int = Depends(get_user)):
    try:
        anchor = date.fromisoformat(payload.anchor)
    except ValueError:
        raise HTTPException(400, "Неверная дата начала цикла")
    cycle = [c for c in payload.cycle if c in OVERRIDES]
    if not 1 <= len(cycle) <= 14:
        raise HTTPException(400, "Цикл должен быть от 1 до 14 шагов")
    if not 1 <= payload.rate <= 1_000_000:
        raise HTTPException(400, "Неверная ставка за балл")
    if len(payload.products) > 30:
        raise HTTPException(400, "Слишком много продуктов")
    seen = set()
    for p in payload.products:
        key = p.key.strip().lower()
        if not key or not p.name.strip():
            raise HTTPException(400, "У каждого продукта должны быть ключ и название")
        if key in seen:
            raise HTTPException(400, f"Повторяющийся ключ продукта: {key}")
        if key == "manual":
            raise HTTPException(400, "Ключ 'manual' зарезервирован")
        seen.add(key)
        if not (0 < p.plan <= 1_000_000) or not (0 < p.points <= 100):
            raise HTTPException(400, f"Неверный план или баллы у продукта «{p.name}»")
        if not p.items:
            raise HTTPException(400, f"У продукта «{p.name}» должен быть хотя бы один компонент")
        if any(not i.name.strip() or not (0 < i.kg <= 100_000) for i in p.items):
            raise HTTPException(400, f"Неверный компонент у продукта «{p.name}»")

    async def save_all(db):
        await db.run(
            "INSERT INTO user_settings(user_id, anchor_date, cycle, rate_per_point) VALUES(?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET anchor_date=excluded.anchor_date, "
            "cycle=excluded.cycle, rate_per_point=excluded.rate_per_point",
            user_id, anchor.isoformat(), json.dumps(cycle), float(payload.rate))
        await db.run("DELETE FROM custom_presets WHERE user_id=?", user_id)
        for idx, p in enumerate(payload.products):
            items = [{"key": i.key, "name": i.name.strip(), "kg": float(i.kg)} for i in p.items]
            await db.run(
                "INSERT INTO custom_presets(user_id, preset_key, name, plan_kg, points_per_plan, items, sort_order) "
                "VALUES(?,?,?,?,?,?,?)",
                user_id, p.key.strip().lower(), p.name.strip(), float(p.plan),
                float(p.points), json.dumps(items), idx)

    async with get_db() as db:
        if db.pg:
            async with db.conn.transaction():
                await save_all(db)
        else:
            await save_all(db)
            await db.commit()
    return {"ok": True}


@app.post("/api/products")
async def update_products(payload: ProductsUpdate, user_id: int = Depends(get_user)):
    if len(payload.products) > 30:
        raise HTTPException(400, "Слишком много продуктов")
    seen = set()
    for p in payload.products:
        key = p.key.strip().lower()
        if not key or not p.name.strip():
            raise HTTPException(400, "У каждого продукта должны быть ключ и название")
        if key in seen:
            raise HTTPException(400, f"Повторяющийся ключ продукта: {key}")
        if key == "manual":
            raise HTTPException(400, "Ключ 'manual' зарезервирован")
        seen.add(key)
        if not (0 < p.plan <= 1_000_000):
            raise HTTPException(400, f"Неверный план у продукта «{p.name}»")
        if not (0 < p.points <= 100):
            raise HTTPException(400, f"Неверные баллы за план у продукта «{p.name}»")
        if not p.items:
            raise HTTPException(400, f"У продукта «{p.name}» должен быть хотя бы один компонент")
        for i in p.items:
            if not (0 < i.kg <= 100_000):
                raise HTTPException(400, f"Неверный вес поддона у «{i.name}»")
    async with get_db() as db:
        # Keep replacement atomic: a failed insert must not leave the user
        # with a partially deleted product list.
        async def replace_products():
            await db.run("DELETE FROM custom_presets WHERE user_id=?", user_id)
            for idx, p in enumerate(payload.products):
                key = p.key.strip().lower()
                items = [{"key": i.key, "name": i.name, "kg": i.kg} for i in p.items]
                await db.run(
                    "INSERT INTO custom_presets(user_id, preset_key, name, plan_kg, points_per_plan, items, sort_order) "
                    "VALUES(?,?,?,?,?,?,?)",
                    user_id, key, p.name.strip(), float(p.plan), float(p.points), json.dumps(items), idx)
        if db.pg:
            async with db.conn.transaction():
                await replace_products()
        else:
            await replace_products()
            await db.commit()
    return {"ok": True}


@app.post("/api/combo")
async def update_combo(payload: ComboUpdate, user_id: int = Depends(get_user)):
    try:
        d = date.fromisoformat(payload.date)
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    async with get_db() as db:
        if payload.on:
            if not 0 <= payload.points <= 100:
                raise HTTPException(400, "Неверные баллы")
            await db.run("INSERT INTO combo(user_id, shift_date, points) VALUES(?,?,?) "
                         "ON CONFLICT(user_id, shift_date) DO UPDATE SET points=excluded.points",
                         user_id, d.isoformat(), float(payload.points))
        else:
            await db.run("DELETE FROM combo WHERE user_id=? AND shift_date=?", user_id, d.isoformat())
        await db.commit()
    return {"ok": True}
