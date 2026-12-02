import asyncio, hashlib, hmac, json, logging, os, time
from contextlib import asynccontextmanager
from datetime import date, timedelta
from urllib.parse import parse_qsl

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp,
                           Message, ReplyKeyboardRemove, WebAppInfo)
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("shift")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# На Render RENDER_EXTERNAL_URL подставляется автоматически
APP_URL = (os.getenv("APP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
DB_PATH = os.getenv("DB_PATH", "shifts.db")
INIT_DATA_MAX_AGE = 7 * 24 * 3600  # initData старше 7 дней не принимаем

ANCHOR = date(2026, 12, 3)  # 3 декабря 2026 — день (не менять)
CYCLE = ["day", "night", "recovery", "off"]
OVERRIDES = {"day", "night", "recovery", "off"}   # ручная замена основной смены (цикл не сдвигается)
EXTRAS = {"extra_day", "extra_night"}             # дополнительные смены
ALLOWED = OVERRIDES | EXTRAS | {"reset"}

bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()


async def init_db():
    folder = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(folder, exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS shifts (
            user_id INTEGER NOT NULL, shift_date TEXT NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY(user_id, shift_date))""")
        await db.commit()
    log.info("DB: %s", os.path.abspath(DB_PATH))


def base_shift(d: date) -> str:
    return CYCLE[(d - ANCHOR).days % 4]


def validate_init_data(init_data: str) -> int:
    if not BOT_TOKEN:
        raise HTTPException(500, "На сервере не задан BOT_TOKEN")
    if not init_data:
        raise HTTPException(401, "Откройте приложение кнопкой в Telegram")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Нет подписи Telegram")
    # Строки разделяются настоящим переносом строки (раньше было "\\n" — подпись никогда не совпадала)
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


def get_user(authorization: str = Header(default="")) -> int:
    if not authorization.startswith("tma "):
        raise HTTPException(401, "Откройте приложение кнопкой в Telegram")
    return validate_init_data(authorization[4:])


def month_range(year: int, month: int):
    if not (1 <= month <= 12 and 1900 <= year <= 2200):
        raise HTTPException(400, "Неверный месяц")
    first = date(year, month, 1)
    nxt = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return first, nxt - timedelta(days=1)


class ShiftUpdate(BaseModel):
    date: str
    kind: str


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
        # handle_signals=False — иначе aiogram перехватывает сигналы uvicorn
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


app = FastAPI(title="SHIFT 2/2", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


@dp.message(CommandStart())
async def start(message: Message):
    if not APP_URL.startswith("https://"):
        await message.answer("Приложение не настроено: APP_URL должен начинаться с https://")
        return
    # Важно: только inline-кнопка (или кнопка меню) передаёт подписанный initData.
    # Кнопка обычной клавиатуры (ReplyKeyboard) initData НЕ передаёт.
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📅 Открыть мой график", web_app=WebAppInfo(url=APP_URL))]])
    await message.answer("Привет! Это твой календарь SHIFT 2/2.\n"
                         "Цикл: ☀️ день → 🌙 ночь → 😴 отсыпной → 🟢 выходной.",
                         reply_markup=ReplyKeyboardRemove())  # убираем старую кнопку клавиатуры
    await message.answer("Нажми, чтобы открыть:", reply_markup=kb)


@app.get("/")
async def index():
    return FileResponse("static/index.html", headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/calendar")
async def calendar(year: int, month: int, user_id: int = Depends(get_user)):
    first, last = month_range(year, month)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT shift_date, kind FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ?",
            (user_id, first.isoformat(), last.isoformat()))
        saved = {r[0]: r[1] for r in await cur.fetchall()}
    days, d = [], first
    while d <= last:
        iso, auto = d.isoformat(), base_shift(d)
        kind = saved.get(iso)
        days.append({
            "date": iso,
            "auto": auto,                                   # смена по циклу
            "base": kind if kind in OVERRIDES else auto,    # что показываем
            "extra": kind if kind in EXTRAS else None,
        })
        d += timedelta(days=1)
    return {"year": year, "month": month, "days": days}


@app.post("/api/shift")
async def update_shift(payload: ShiftUpdate, user_id: int = Depends(get_user)):
    try:
        d = date.fromisoformat(payload.date)
    except ValueError:
        raise HTTPException(400, "Неверная дата")
    if payload.kind not in ALLOWED:
        raise HTTPException(400, "Неизвестный тип смены")
    async with aiosqlite.connect(DB_PATH) as db:
        # ручное «Основной смены по циклу» = просто удалить запись
        if payload.kind == "reset" or (payload.kind in OVERRIDES and payload.kind == base_shift(d)):
            await db.execute("DELETE FROM shifts WHERE user_id=? AND shift_date=?", (user_id, d.isoformat()))
        else:
            await db.execute("INSERT OR REPLACE INTO shifts(user_id, shift_date, kind) VALUES(?,?,?)",
                             (user_id, d.isoformat(), payload.kind))
        await db.commit()
    return {"ok": True}


@app.get("/api/stats")
async def stats(year: int, month: int, user_id: int = Depends(get_user)):
    first, last = month_range(year, month)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT shift_date, kind FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ?",
            (user_id, first.isoformat(), last.isoformat()))
        saved = {r[0]: r[1] for r in await cur.fetchall()}
    counts = {"day": 0, "night": 0, "recovery": 0, "off": 0, "extra_night": 0, "extra_day": 0}
    d = first
    while d <= last:
        kind = saved.get(d.isoformat())
        counts[kind if kind in OVERRIDES else base_shift(d)] += 1
        if kind in EXTRAS:
            counts[kind] += 1
        d += timedelta(days=1)
    return counts
