import asyncio, hashlib, hmac, json, os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
APP_URL = os.getenv("APP_URL", "").rstrip("/")
DB_PATH = os.getenv("DB_PATH", "shifts.db")
ANCHOR = date(2026, 12, 3)  # Known first day shift: day
CYCLE = ["day", "night", "recovery", "off"]
LABELS = {"day": "День", "night": "Ночь", "recovery": "Отсыпной", "off": "Выходной",
          "extra_night": "Доп. ночь", "extra_day": "Доп. день"}
bot = Bot(BOT_TOKEN) if BOT_TOKEN else None
dp = Dispatcher()

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS shifts (
            user_id INTEGER NOT NULL, shift_date TEXT NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY(user_id, shift_date)
        )""")
        await db.commit()

def base_shift(d: date) -> str:
    return CYCLE[(d - ANCHOR).days % 4]

def validate_init_data(init_data: str):
    if not BOT_TOKEN or not init_data:
        raise HTTPException(401, "Откройте приложение через Telegram")
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Нет подписи Telegram")
    data_check = "\\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise HTTPException(401, "Неверная подпись Telegram")
    try:
        user = json.loads(pairs["user"])
        return int(user["id"])
    except Exception:
        raise HTTPException(401, "Не удалось определить пользователя")

def get_user(authorization: str = Header(default="")):
    if not authorization.startswith("tma "):
        raise HTTPException(401, "Нет данных авторизации")
    return validate_init_data(authorization[4:])

class ShiftUpdate(BaseModel):
    date: str
    kind: str  # extra_night, extra_day, reset

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    polling_task = None
    if bot:
        polling_task = asyncio.create_task(dp.start_polling(bot))
    yield
    if polling_task:
        polling_task.cancel()
        try: await polling_task
        except asyncio.CancelledError: pass
        await bot.session.close()

app = FastAPI(title="SHIFT 2/2", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")

@dp.message(CommandStart())
async def start(message: Message):
    if not APP_URL:
        await message.answer("Приложение ещё не настроено: укажите APP_URL в .env")
        return
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📅 Открыть мой график", web_app=WebAppInfo(url=APP_URL))]],
        resize_keyboard=True
    )
    await message.answer(
        "Привет! Это твой календарь SHIFT 2/2. Цикл: день → ночь → отсыпной → выходной.",
        reply_markup=kb
    )

@app.get("/")
async def index():
    return FileResponse("static/index.html")

@app.get("/api/calendar")
async def calendar(year: int, month: int, user_id: int = __import__("fastapi").Depends(get_user)):
    if not 1 <= month <= 12 or not 1900 <= year <= 2200:
        raise HTTPException(400, "Неверный месяц")
    first = date(year, month, 1)
    last = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT shift_date, kind FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ?",
                               (user_id, first.isoformat(), last.isoformat()))
        extras = {r[0]: r[1] for r in await cur.fetchall()}
    days = []
    d = first
    while d <= last:
        primary = base_shift(d)
        days.append({"date": d.isoformat(), "base": primary, "extra": extras.get(d.isoformat())})
        d += timedelta(days=1)
    return {"year": year, "month": month, "days": days}

@app.post("/api/shift")
async def update_shift(payload: ShiftUpdate, user_id: int = __import__("fastapi").Depends(get_user)):
    try: d = date.fromisoformat(payload.date)
    except ValueError: raise HTTPException(400, "Неверная дата")
    if payload.kind not in ("extra_night", "extra_day", "reset"):
        raise HTTPException(400, "Неизвестный тип смены")
    async with aiosqlite.connect(DB_PATH) as db:
        if payload.kind == "reset":
            await db.execute("DELETE FROM shifts WHERE user_id=? AND shift_date=?", (user_id, d.isoformat()))
        else:
            await db.execute("INSERT OR REPLACE INTO shifts(user_id, shift_date, kind) VALUES(?,?,?)",
                             (user_id, d.isoformat(), payload.kind))
        await db.commit()
    return {"ok": True}

@app.get("/api/stats")
async def stats(year: int, month: int, user_id: int = __import__("fastapi").Depends(get_user)):
    first = date(year, month, 1)
    last = date(year + (month == 12), 1 if month == 12 else month + 1, 1) - timedelta(days=1)
    counts = {"day": 0, "night": 0, "recovery": 0, "off": 0, "extra_night": 0, "extra_day": 0}
    d = first
    while d <= last:
        counts[base_shift(d)] += 1
        d += timedelta(days=1)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT kind, COUNT(*) FROM shifts WHERE user_id=? AND shift_date BETWEEN ? AND ? GROUP BY kind",
                               (user_id, first.isoformat(), last.isoformat()))
        for kind, n in await cur.fetchall(): counts[kind] = n
    return counts
