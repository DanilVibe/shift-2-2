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
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("shift")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# На Render RENDER_EXTERNAL_URL подставляется автоматически
APP_URL = (os.getenv("APP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
INIT_DATA_MAX_AGE = 7 * 24 * 3600  # initData старше 7 дней не принимаем

# ---- хранилище -------------------------------------------------------------
# DATABASE_URL (Postgres, например Neon) — данные хранятся навсегда.
# Без него используется файл SQLite (на бесплатном Render он стирается при перезапуске!).
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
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
    if USE_PG:
        async with pool.acquire() as c:
            yield DB(c, True)
    else:
        async with aiosqlite.connect(DB_PATH) as c:
            yield DB(c, False)


async def init_db():
    global pool
    if USE_PG:
        import asyncpg
        # statement_cache_size=0 — совместимость с пулером соединений Neon
        pool = await asyncpg.create_pool(clean_dsn(DATABASE_URL), min_size=1, max_size=5,
                                         statement_cache_size=0)
        log.info("DB: Postgres (постоянное хранилище)")
    else:
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        log.warning("DB: SQLite %s — на бесплатном Render данные пропадут при перезапуске. "
                    "Задайте DATABASE_URL.", os.path.abspath(DB_PATH))
    async with get_db() as db:
        await db.run("""CREATE TABLE IF NOT EXISTS shifts (
            user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY(user_id, shift_date))""")
        await db.run("""CREATE TABLE IF NOT EXISTS production (
            user_id BIGINT NOT NULL, shift_date TEXT NOT NULL, preset TEXT NOT NULL,
            plan_kg DOUBLE PRECISION NOT NULL, pallets TEXT NOT NULL,
            PRIMARY KEY(user_id, shift_date))""")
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
        if not USE_PG:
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


def calc_prod(preset: str, plan: float, pallets: dict):
    p = PRESETS[preset]
    if p.get("manual"):
        return 0.0, round(float(pallets.get("points", 0) or 0), 2)
    kg = sum(float(pallets.get(i["key"], 0) or 0) * i["kg"] for i in p["items"])
    points = round(kg / plan * p.get("points", POINTS_PER_PLAN), 2) if plan > 0 else 0.0
    return round(kg, 1), points


def base_shift(d: date) -> str:
    return CYCLE[(d - ANCHOR).days % 4]


async def load_prod(db: DB, user_id: int, first: date, last: date) -> dict:
    rows = await db.fetch(
        "SELECT shift_date, preset, plan_kg, pallets FROM production "
        "WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, first.isoformat(), last.isoformat())
    out = {}
    for sd, pr, plan, pj in rows:
        if pr not in PRESETS:
            continue
        pal = json.loads(pj or "{}")
        kg, pts = calc_prod(pr, plan, pal)
        out[sd] = {"preset": pr, "name": PRESETS[pr]["name"], "plan": plan, "pallets": pal, "kg": kg, "points": pts}
    return out


async def load_month(db: DB, user_id: int, first: date, last: date):
    a, b = first.isoformat(), last.isoformat()
    saved = {r[0]: r[1] for r in await db.fetch(
        "SELECT shift_date, kind FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ?", user_id, a, b)}
    prod = await load_prod(db, user_id, first, last)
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
        if time.time() - int(pairs.get("auth_date", "0")) > INIT_DATA_MAX_AGE:
            raise HTTPException(401, "Сессия устарела, откройте приложение заново")
        return int(json.loads(pairs["user"])["id"])
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(401, "Не удалось определить пользователя")


async def get_user(authorization: str = Header(default="")) -> int:
    if authorization.startswith("tma "):
        return validate_init_data(authorization[4:])
    if authorization.startswith("session "):
        token = authorization[8:]
        async with get_db() as db:
            rows = await db.fetch("SELECT user_id FROM sessions WHERE token=?", token)
        if not rows:
            raise HTTPException(401, "Сессия недействительна, войдите по новому коду")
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
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def check_rate_limit(ip: str):
    now = time.time()
    dq = _login_attempts[ip]
    while dq and now - dq[0] > RATE_LIMIT_WINDOW:
        dq.popleft()
    if len(dq) >= RATE_LIMIT_MAX:
        raise HTTPException(429, "Слишком много попыток входа, подождите минуту и попробуйте снова")
    dq.append(now)
    if len(_login_attempts) > 5000:  # защита от утечки памяти при большом потоке случайных IP
        for k in list(_login_attempts)[:1000]:
            if not _login_attempts[k]:
                del _login_attempts[k]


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
    # Лёгкий пинг базы: держит Neon "прогретой" между запросами пользователя
    # (бесплатная база Neon засыпает после простоя, как и сам сервис Render).
    db_ok = True
    if USE_PG:
        try:
            async with get_db() as db:
                await db.fetch("SELECT 1")
        except Exception as e:
            log.warning("health db ping failed: %s", e)
            db_ok = False
    return {"ok": True, "db": "postgres" if USE_PG else "sqlite", "db_ok": db_ok}


@app.get("/api/presets")
async def presets():
    return PRESETS


class LoginRequest(BaseModel):
    code: str


@app.post("/api/session")
async def create_session(payload: LoginRequest, request: Request):
    check_rate_limit(client_ip(request))
    code = payload.code.strip().upper().replace(" ", "")
    if not code:
        raise HTTPException(400, "Введите код")
    async with get_db() as db:
        rows = await db.fetch("SELECT user_id, expires_at FROM login_codes WHERE code=?", code)
        if not rows:
            raise HTTPException(400, "Неверный код")
        user_id, expires_at = rows[0]
        if datetime.now(timezone.utc) > datetime.fromisoformat(str(expires_at)):
            await db.run("DELETE FROM login_codes WHERE code=?", code)
            await db.commit()
            raise HTTPException(400, "Код устарел, запросите новый командой /login в боте")
        await db.run("DELETE FROM login_codes WHERE code=?", code)  # код одноразовый
        token = secrets.token_urlsafe(32)
        await db.run("INSERT INTO sessions(token, user_id, created_at) VALUES(?,?,?)",
                     token, int(user_id), datetime.now(timezone.utc).isoformat())
        await db.commit()
    return {"token": token}


def build_days(saved, prod, combos, first, last):
    days, d = [], first
    while d <= last:
        iso, auto = d.isoformat(), base_shift(d)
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


def build_goal(target_money: float, stats: dict, first: date, last: date):
    if not target_money or target_money <= 0:
        return None
    today = date.today()
    remaining_workdays = 0
    d = max(first, today)
    while d <= last:
        if base_shift(d) in ("day", "night"):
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


def build_stats(saved, prod, combos, first, last):
    counts = {"day": 0, "night": 0, "recovery": 0, "off": 0, "extra_night": 0, "extra_day": 0}
    d = first
    while d <= last:
        kind = saved.get(d.isoformat())
        counts[kind if kind in OVERRIDES else base_shift(d)] += 1
        if kind in EXTRAS:
            counts[kind] += 1
        d += timedelta(days=1)
    prod_pts = sum(p["points"] for p in prod.values())
    combo_pts = sum(combos.values())
    counts["prod_points"] = round(prod_pts, 2)
    counts["combo_points"] = round(combo_pts, 2)
    counts["points"] = round(prod_pts + combo_pts, 2)
    counts["money"] = round((prod_pts + combo_pts) * RATE)
    counts["rate"] = RATE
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
        saved, prod, combos = await load_month(db, user_id, first, last)
        rows = await db.fetch(
            "SELECT target_money FROM goals WHERE user_id=? AND year=? AND month=?", user_id, year, month)
    stats = build_stats(saved, prod, combos, first, last)
    goal = build_goal(float(rows[0][0]), stats, first, last) if rows else None
    return {
        "year": year, "month": month,
        "days": build_days(saved, prod, combos, first, last),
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
        saved, prod, combos = await load_month(db, user_id, first, last)
    return {"year": year, "month": month, "days": build_days(saved, prod, combos, first, last)}


@app.post("/api/shift")
async def update_shift(payload: ShiftUpdate, user_id: int = Depends(get_user)):
    try:
        d = date.fromisoformat(payload.date)
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    if payload.kind not in ALLOWED:
        raise HTTPException(400, "Неизвестный тип смены")
    async with get_db() as db:
        if payload.kind == "reset" or (payload.kind in OVERRIDES and payload.kind == base_shift(d)):
            await db.run("DELETE FROM shifts WHERE user_id=? AND shift_date=?", user_id, d.isoformat())
        else:
            await db.run("INSERT INTO shifts(user_id, shift_date, kind) VALUES(?,?,?) "
                         "ON CONFLICT(user_id, shift_date) DO UPDATE SET kind=excluded.kind",
                         user_id, d.isoformat(), payload.kind)
        await db.commit()
    return {"ok": True}


@app.get("/api/stats")
async def stats(year: int, month: int, user_id: int = Depends(get_user)):
    first, last = month_range(year, month)
    async with get_db() as db:
        saved, prod, combos = await load_month(db, user_id, first, last)
    return build_stats(saved, prod, combos, first, last)


@app.post("/api/production")
async def update_production(payload: ProdUpdate, user_id: int = Depends(get_user)):
    try:
        d = date.fromisoformat(payload.date)
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    upsert = ("INSERT INTO production(user_id, shift_date, preset, plan_kg, pallets) VALUES(?,?,?,?,?) "
              "ON CONFLICT(user_id, shift_date) DO UPDATE SET preset=excluded.preset, "
              "plan_kg=excluded.plan_kg, pallets=excluded.pallets")
    async with get_db() as db:
        if payload.preset == "none":
            await db.run("DELETE FROM production WHERE user_id=? AND shift_date=?", user_id, d.isoformat())
        else:
            if payload.preset not in PRESETS:
                raise HTTPException(400, "Неизвестная продукция")
            if PRESETS[payload.preset].get("manual"):
                try:
                    v = float(payload.pallets.get("points", 0) or 0)
                except (TypeError, ValueError):
                    raise HTTPException(400, "Неверные баллы")
                if not 0 <= v <= 100:
                    raise HTTPException(400, "Неверные баллы")
                await db.run(upsert, user_id, d.isoformat(), payload.preset, 0.0, json.dumps({"points": v}))
            else:
                if not (0 < payload.plan_kg <= 1_000_000):
                    raise HTTPException(400, "Неверный план")
                clean = {}
                for i in PRESETS[payload.preset]["items"]:
                    try:
                        v = float(payload.pallets.get(i["key"], 0) or 0)
                    except (TypeError, ValueError):
                        raise HTTPException(400, "Неверное число поддонов")
                    if not 0 <= v <= 10000:
                        raise HTTPException(400, "Неверное число поддонов")
                    clean[i["key"]] = v
                await db.run(upsert, user_id, d.isoformat(), payload.preset, float(payload.plan_kg), json.dumps(clean))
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
