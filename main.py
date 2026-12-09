import asyncio
import html
import os
import secrets
import sqlite3
from datetime import datetime
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel
from starlette.status import HTTP_303_SEE_OTHER
import uvicorn

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "change-this-password")
ADMIN_HOST = os.getenv("ADMIN_HOST", "0.0.0.0")
ADMIN_PORT = int(os.getenv("PORT") or os.getenv("ADMIN_PORT", "8080"))
DB_PATH = os.getenv("DB_PATH", "shop.sqlite3")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://yumup-production.up.railway.app").strip()

if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в переменных окружения")
if ADMIN_PASSWORD == "change-this-password":
    print("ВНИМАНИЕ: поменяй ADMIN_PASSWORD перед публикацией!")


def db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS products(
            id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT NOT NULL,
            name TEXT NOT NULL, price TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)""")
        c.execute("""CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            username TEXT, full_name TEXT, category TEXT, product TEXT, price TEXT,
            details TEXT, status TEXT NOT NULL DEFAULT 'Новая',
            created_at TEXT NOT NULL)""")
        count = c.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        if count == 0:
            seed = [
                ("Номера", "🇺🇸 США", "60 звёзд"),
                ("Номера", "🇬🇧 Великобритания", "70 звёзд"),
                ("Номера", "🇮🇩 Индонезия", "35 звёзд"),
                ("Номера", "🇰🇿 Казахстан", "50 звёзд"),
                ("Почты", "Gmail", "40 звёзд"),
                ("Почты", "Outlook", "30 звёзд"),
                ("Почты", "Yandex", "35 звёзд"),
                ("Почты", "Proton", "45 звёзд"),
                ("Мессенджеры", "Telegram", "20 звёзд"),
                ("Мессенджеры", "WhatsApp", "25 звёзд"),
                ("Мессенджеры", "Viber", "20 звёзд"),
                ("Мессенджеры", "Signal", "30 звёзд"),
                ("Активация Gram", "Активация Gram", "25 звёзд"),
            ]
            c.executemany("INSERT INTO products(category,name,price) VALUES(?,?,?)", seed)


class OrderForm(StatesGroup):
    details = State()


def kb_categories():
    with db() as c:
        cats = [r[0] for r in c.execute("SELECT DISTINCT category FROM products WHERE active=1 ORDER BY id")]
    rows = [[InlineKeyboardButton(text=x, callback_data="cat:" + x)] for x in cats]
    if WEBAPP_URL.startswith("https://"):
        rows.append([InlineKeyboardButton(text="Открыть Web App", web_app=WebAppInfo(url=WEBAPP_URL))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_reply_webapp():
    if not WEBAPP_URL.startswith("https://"):
        return None
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Открыть магазин (Web App)", web_app=WebAppInfo(url=WEBAPP_URL))]],
        resize_keyboard=True,
    )


def kb_products(category):
    with db() as c:
        rows = c.execute("SELECT id,name,price FROM products WHERE category=? AND active=1 ORDER BY id", (category,)).fetchall()
    buttons = [[InlineKeyboardButton(text=f"{r['name']} — {r['price']}", callback_data=f"prod:{r['id']}")] for r in rows]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


async def notify_admins(
    order_id: int,
    category: str,
    product: str,
    price: str,
    details: str,
    user_id: int = 0,
    username: str = "",
    full_name: str = "Мини-приложение",
):
    if not ADMIN_IDS:
        print(f"ВНИМАНИЕ: ADMIN_IDS не настроен. Заказ №{order_id} сохранён в базе, но уведомление не отправлено.")
        return
    who = f"@{username}" if username else "username не указан"
    link_html = f"\n<a href='tg://user?id={user_id}'>Написать клиенту</a>" if user_id else ""
    msg = (
        f"🛒 <b>Новая заявка №{order_id}</b>\n"
        f"Товар: {html.escape(product)}\nКатегория: {html.escape(category)}\n"
        f"Цена: {html.escape(price)}\nКлиент: {html.escape(full_name or 'Клиент')} ({html.escape(who)})\n"
        f"ID: <code>{user_id}</code>\nКомментарий: {html.escape(details[:1500])}"
        f"{link_html}"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, msg, parse_mode="HTML")
        except Exception as e:
            print(f"Не удалось отправить уведомление админу {aid}: {e}")


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Добро пожаловать! Выбери категорию товара или открой мини-приложение.\n\n"
        "После выбора оформишь заявку, а менеджер свяжется с тобой в личных сообщениях.",
        reply_markup=kb_categories(),
    )
    rk = kb_reply_webapp()
    if rk:
        await message.answer("Быстрый запуск мини-приложения:", reply_markup=rk)


@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@dp.message(Command("admin"))
async def admin_link(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return await message.answer("Нет доступа.")
    await message.answer(f"Web App: {html.escape(WEBAPP_URL)}\nПанель управления: {html.escape(WEBAPP_URL)}/admin")


@dp.callback_query(F.data == "home")
async def home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("Выбери категорию:", reply_markup=kb_categories())
    await call.answer()


@dp.callback_query(F.data.startswith("cat:"))
async def category(call: CallbackQuery):
    category_name = call.data[4:]
    await call.message.edit_text(
        f"Категория: {html.escape(category_name)}\nВыбери позицию:",
        reply_markup=kb_products(category_name),
        parse_mode="HTML",
    )
    await call.answer()


@dp.callback_query(F.data.startswith("prod:"))
async def product(call: CallbackQuery, state: FSMContext):
    pid = int(call.data.split(":")[1])
    with db() as c:
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        await call.answer("Эта позиция сейчас недоступна.", show_alert=True)
        return
    await state.update_data(product_id=pid)
    await state.set_state(OrderForm.details)
    await call.message.answer(
        f"Вы выбрали: <b>{html.escape(p['name'])}</b>\nЦена: <b>{html.escape(p['price'])}</b>\n\n"
        "Напиши одним сообщением, что нужно учесть в заказе. Если дополнительных пожеланий нет, напиши «Без комментария».",
        parse_mode="HTML",
    )
    await call.answer()


@dp.message(OrderForm.details)
async def create_order(message: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("product_id")
    with db() as c:
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            await state.clear()
            return await message.answer("Позиция уже недоступна. Нажми /start и выбери другую.")
        u = message.from_user
        text = (message.text or "")[:1500]
        cur = c.execute(
            """INSERT INTO orders(user_id,username,full_name,category,product,price,details,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                u.id,
                u.username or "",
                u.full_name,
                p["category"],
                p["name"],
                p["price"],
                text,
                datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            ),
        )
        order_id = cur.lastrowid
    await state.clear()
    await message.answer(f"✅ Заявка №{order_id} создана. Менеджер свяжется с тобой в личке.")
    await notify_admins(
        order_id=order_id,
        category=p["category"],
        product=p["name"],
        price=p["price"],
        details=text,
        user_id=u.id,
        username=u.username or "",
        full_name=u.full_name or "",
    )


@dp.message()
async def fallback(message: Message):
    await message.answer("Нажми /start, чтобы открыть каталог или Web App.")


security = HTTPBasic()


def check_auth(credentials: HTTPBasicCredentials):
    good_user = secrets.compare_digest(credentials.username.encode(), b"admin")
    good_pass = secrets.compare_digest(credentials.password.encode(), ADMIN_PASSWORD.encode())
    if not (good_user and good_pass):
        raise HTTPException(status_code=401, detail="Неверный логин или пароль", headers={"WWW-Authenticate": "Basic"})
    return True


def admin_page(body):
    return """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Админ-панель</title><style>
    *{box-sizing:border-box}body{margin:0;background:#101012;color:#eee;font:15px Arial,sans-serif}
    main{max-width:1100px;margin:35px auto;padding:0 16px}h1{font-size:26px}h2{font-size:19px;margin-top:30px}
    .card{background:#1b1b1f;border:1px solid #333338;border-radius:14px;padding:16px;margin:12px 0}
    input,select{background:#111114;color:#eee;border:1px solid #45454b;border-radius:8px;padding:10px;margin:4px;max-width:100%}
    button{background:#eee;color:#111;border:0;border-radius:8px;padding:10px 14px;cursor:pointer;margin:4px}
    button.secondary{background:#303036;color:#eee}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:9px;border-bottom:1px solid #38383d;vertical-align:top}
    .muted{color:#aaa}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
    a{color:#ddd}.danger{background:#4b2222;color:white}
    @mediamax-width:700pxtd,th{padding:6px}}
    </style></head><body><main>""" + body + "</main></body></html>"


# Вставляем твой дизайн и скрипт анимаций из HTML-файла
MINI_APP_HTML_TEMPLATE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Номера и Gram — мини-приложение</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{box-sizing:border-box;color-scheme:dark;background:#060607;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}
*{box-sizing:inherit}
body{margin:0;min-height:100vh;color:#f2f2f3;font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,system-ui,sans-serif}
body::before{content:"";position:fixed;inset:0;z-index:-1;background:
 radial-gradient(320px 320px at 12% 8%,rgba(255,255,255,.17),transparent 70%),
 radial-gradient(380px 380px at 95% 42%,rgba(160,165,175,.19),transparent 70%),
 radial-gradient(360px 360px at 20% 92%,rgba(200,200,205,.12),transparent 70%),#060607}
main{max-width:430px;margin:auto;padding:24px 16px 32px;display:flex;flex-direction:column;gap:12px}
h1{margin:0 0 6px;font-size:26px;font-weight:600;letter-spacing:-.02em}
.card,.tile,.back,input{background:linear-gradient(145deg,rgba(255,255,255,.10),rgba(255,255,255,.035));border:1px solid rgba(255,255,255,.11);border-top-color:rgba(255,255,255,.24);-webkit-backdrop-filter:blur(24px) saturate(120%);backdrop-filter:blur(24px) saturate(120%);box-shadow:0 12px 32px rgba(0,0,0,.35)}
.card{border-radius:20px;padding:16px;display:flex;flex-direction:column;gap:10px}
.row{flex-direction:row;align-items:center;justify-content:space-between}
button,input{font:inherit;color:inherit;min-height:48px;border-radius:14px}
button{background:#ececee;color:#0a0a0b;border:1px solid transparent;font-weight:600;padding:0 18px;cursor:pointer;transition:transform .12s,opacity .12s}
button:active{transform:scale(.98);opacity:.85}
button:focus-visible,input:focus-visible{outline:2px solid #fff;outline-offset:2px}
.ghost{background:rgba(255,255,255,.07);color:#f2f2f3;border-color:rgba(255,255,255,.14)}
input{padding:0 14px;width:100%;box-shadow:none}
input::placeholder{color:#85858d}
.muted{color:#a3a3ab;font-size:14px}
.warn{color:#d4d4d9;font-size:14px;border-left:2px solid #8b8b93;padding-left:10px;text-align:left}
.warn:empty{display:none}
.seg{display:flex;gap:4px;padding:4px;border-radius:16px;background:rgba(0,0,0,.35);border:1px solid rgba(255,255,255,.09)}
.seg button{flex:1;min-height:40px;border-radius:12px;background:none;color:#a3a3ab}
.seg button[aria-pressed="true"]{background:rgba(255,255,255,.15);color:#fff;border-color:rgba(255,255,255,.18)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.tile{display:flex;flex-direction:column;align-items:flex-start;justify-content:space-between;gap:10px;aspect-ratio:1;min-width:0;border-radius:26px;padding:16px;color:inherit;text-align:left;font-weight:400}
.tile:last-child:nth-child(odd){grid-column:1/-1;justify-self:center;width:calc(50% - 6px)}
.tile>svg{flex:none;width:52px;height:52px;padding:13px;border-radius:16px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.12)}
.tile span{display:flex;flex-direction:column;gap:2px}
.tile b{font-weight:600;line-height:1.25}
.tile .muted{font-size:13px;line-height:1.3}
.grid{margin:auto 0}
main:has(.grid){min-height:100vh;min-height:100dvh}
@media (max-width:359px){.tile{padding:12px;border-radius:20px}.tile>svg{width:40px;height:40px;padding:9px;border-radius:12px}.tile b{font-size:14px}.tile .muted{font-size:12px}}
svg{fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.back{align-self:flex-start;min-height:44px;color:#f2f2f3;font-weight:500}
h2{margin:10px 0 0;font-size:19px;font-weight:600}
.big{font-size:34px;font-weight:600;letter-spacing:-.02em}
.late{opacity:0;visibility:hidden;animation:up .5s 3.4s forwards}
@keyframes up{from{opacity:0;visibility:visible;transform:translateY(20px)}to{opacity:1;visibility:visible;transform:none}}
@media (prefers-reduced-motion:reduce){.late{animation-duration:.01s;animation-delay:0s}}
#phil{display:block;width:min(100%,340px);aspect-ratio:1;margin:8px auto;image-rendering:auto}
.live{display:flex;align-items:center;gap:10px;height:36px;max-width:398px;width:calc(100% - 32px);margin:10px auto 0;padding:0 4px;border-radius:12px;background:#141416;border:1px solid #35353a;font-size:13px;font-weight:500;color:#f2f2f3;white-space:nowrap;-webkit-font-smoothing:antialiased}
.live b{flex:none;display:flex;align-items:center;gap:6px;height:26px;padding:0 9px;border-radius:8px;background:#f2f2f3;color:#0a0a0b;font-size:11px;font-weight:800;letter-spacing:.08em}
.live b::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;animation:blink 1.6s ease-in-out infinite}
.live>span{flex:1;overflow:hidden;-webkit-mask-image:linear-gradient(90deg,transparent,#000 20px,#000 calc(100% - 20px),transparent);mask-image:linear-gradient(90deg,transparent,#000 20px,#000 calc(100% - 20px),transparent)}
.live div{display:flex;width:max-content;animation:flow 28s linear infinite}
.live div span{padding-right:56px}
@keyframes blink{50%{opacity:.25}}
@keyframes flow{from{transform:translateX(-50%)}to{transform:none}}
@media (prefers-reduced-motion:reduce){.live div,.live b::before{animation:none}}
main:has(.grid){min-height:calc(100vh - 46px);min-height:calc(100dvh - 46px)}
#phil{width:100%;height:auto;display:block}
.bal{padding:24px 20px;gap:6px}
.bal .big{font-size:52px;line-height:1.1}
.spent{gap:0;padding:14px 16px}
.more{display:grid;grid-template-rows:0fr;transition:grid-template-rows .42s cubic-bezier(.2,.8,.2,1)}
.more>.inner{min-height:0;overflow:hidden}
.plist{display:flex;flex-direction:column;gap:8px;padding-top:12px}
.item{display:flex;flex-direction:column;gap:2px;padding:12px 14px;border-radius:14px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.1);opacity:0;transform:translateY(-8px);transition:opacity .2s,transform .2s}
.spent.open .more{grid-template-rows:1fr}
.spent.open .item{opacity:1;transform:none;transition:opacity .4s calc(var(--i,0)*60ms + .1s),transform .4s cubic-bezier(.2,.8,.2,1) calc(var(--i,0)*60ms + .1s)}
.foot{display:flex;align-items:center;justify-content:space-between;margin-top:8px}
.bal.spent{padding:24px 20px 16px;gap:6px}
.bal .foot{justify-content:flex-end;gap:12px;margin-top:12px}
.chev{width:44px;padding:0;display:grid;place-items:center;border-radius:50%}
.chev svg{transition:transform .42s cubic-bezier(.2,.8,.2,1)}
.spent.open .chev svg{transform:rotate(180deg)}
@media (prefers-reduced-motion:reduce){.more,.item,.chev svg{transition:none!important}}
.opts{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.opts button[aria-pressed="true"]{background:#ececee;color:#0a0a0b}
.link{padding:12px 14px;border-radius:14px;background:rgba(0,0,0,.35);border:1px solid rgba(255,255,255,.1);font-size:14px;overflow-wrap:anywhere;color:#d4d4d9}
.podium{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;align-items:end;padding-top:4px}
.pod{display:flex;flex-direction:column;align-items:center;gap:6px;min-width:0;text-align:center}
.pn{display:flex;align-items:center;justify-content:center;gap:4px;max-width:100%;font-size:13px;color:#d4d4d9}
.pn span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pn svg{flex:none;width:18px;height:18px;color:#f2f2f3}
.pb{width:100%;display:grid;place-items:start center;padding-top:10px;border-radius:14px 14px 4px 4px;font-size:28px;font-weight:700;background:linear-gradient(180deg,rgba(255,255,255,.22),rgba(255,255,255,.05));border:1px solid rgba(255,255,255,.14);border-bottom-color:rgba(255,255,255,.05)}
.p1 .pb{height:124px;background:linear-gradient(180deg,#f2f2f3,rgba(242,242,243,.3));color:#0a0a0b}
.p2 .pb{height:90px}
.p3 .pb{height:64px}
.pod.me .pb{box-shadow:0 0 0 2px rgba(255,255,255,.6)}
.pa{display:flex;flex-direction:column;font-size:12px;color:#a3a3ab;line-height:1.3}
.pa b{font-size:14px;color:#f2f2f3;font-weight:600}
.steps{margin:0;padding-left:20px;display:flex;flex-direction:column;gap:8px;color:#d4d4d9;font-size:14px}
:root{background:#000}
body{color:#fff}
body::before{background:#000}
h1{font-size:34px;font-weight:800;letter-spacing:-.045em;line-height:1.05;margin:4px 0 8px}
h2{font-weight:700;letter-spacing:-.02em}
.muted{color:#9a9a9a}
.card,.tile,.back,input{-webkit-backdrop-filter:none;backdrop-filter:none;box-shadow:none}
.card{background:#0d0d0d;border:1px solid #2a2a2a;border-radius:10px;color:#fff}
.card.row{background:none;border:0;border-bottom:1px solid #2a2a2a;border-radius:0;padding:16px 2px}
#list{gap:0!important}
button{background:#fff;color:#000;border-radius:999px;font-weight:700;letter-spacing:-.01em}
.ghost{background:transparent;color:#fff;border:1.5px solid #fff}
.back{background:none;border:0;color:#fff;min-height:36px;padding:0;font-weight:600;letter-spacing:.02em}
input{background:#000;border:1px solid #444;border-radius:12px}
input:focus{border-color:#fff}
.seg{background:#000;border:1px solid #fff;border-radius:999px;padding:3px}
.seg button{border-radius:999px;color:#fff;background:none}
.seg button[aria-pressed="true"]{background:#fff;color:#000;border-color:#fff}
.opts button[aria-pressed="false"]{background:transparent;color:#fff;border:1.5px solid #555}
.warn{border-left:2px solid #fff;color:#fff}
.live{background:#000;border-color:#fff}
.tile{position:relative;overflow:hidden}
.tile::after{content:"↗";position:absolute;top:14px;right:18px;font-size:22px;font-weight:700}
.tile:nth-child(1){grid-column:1/-1;aspect-ratio:auto;min-height:168px;background:#fff;color:#000;border:0;border-radius:30px}
.tile:nth-child(1)>svg{background:#000;color:#fff;border-color:#000;border-radius:50%}
.tile:nth-child(1) b{font-size:24px;letter-spacing:-.03em}
.tile:nth-child(1) .muted{color:#444}
.tile:nth-child(2){background:#000;border:2px solid #fff;border-radius:30px 8px 30px 8px}
.tile:nth-child(3){background:#1a1a1a;border:1px solid #3a3a3a;border-radius:8px 30px 8px 30px}
.tile:nth-child(3)>svg,.tile:nth-child(2)>svg{border-radius:50%;background:#fff;color:#000;border-color:#fff}
.tile:nth-child(4){grid-column:1/-1;aspect-ratio:auto;min-height:84px;flex-direction:row;align-items:center;justify-content:flex-start;gap:14px;background:transparent;border:1.5px dashed #777;border-radius:999px;padding:14px 22px}
.tile:nth-child(4)::after{content:"→";top:50%;transform:translateY(-50%)}
.tile:nth-child(4)>svg{border-radius:50%;background:transparent;border-color:#777}
.bal{background:#fff;color:#000;border-color:#fff;border-radius:26px}
.bal .big{font-size:60px;font-weight:800;letter-spacing:-.05em}
.bal .muted,.bal .foot .muted{color:#555}
.bal .foot b{color:#000!important}
.bal .ghost{background:transparent;color:#000;border-color:#000}
.bal .item{background:#f0f0f0;border-color:#ddd;color:#000}
.bal .item .muted{color:#555}
.item,.rank,.link{background:#111;border-color:#2a2a2a;border-radius:8px}
.rank.r1 i{background:#fff;color:#000}
.pb{background:#161616;border:1px solid #333;border-radius:8px 8px 0 0}
.p1 .pb{background:#fff;color:#000;border-color:#fff}
.pod.me .pb{box-shadow:0 0 0 2px #fff}
body{color:#e6e6e8}
h1{color:#f0f0f2}
.card{color:#e6e6e8}
button{background:#cfcfd3;color:#0a0a0b}
.ghost{background:transparent;color:#e6e6e8;border:1.5px solid #5a5a5e}
.back{color:#bdbdc2}
.seg{border-color:#3a3a3e}
.seg button{color:#a8a8ad}
.seg button[aria-pressed="true"]{background:#2e2e32;color:#fff;border-color:#4a4a4e}
.opts button[aria-pressed="true"]{background:#2e2e32;color:#fff;border:1.5px solid #8a8a8e}
.opts button[aria-pressed="false"]{border-color:#3a3a3e;color:#bdbdc2}
.warn{border-left-color:#8a8a8e;color:#d0d0d4}
.live{border-color:#3a3a3e}
.live b{background:#cfcfd3}
.tile::after{color:#8a8a8e}
.tile:nth-child(1){background:#1d1d20;color:#f0f0f2;border:1px solid #3a3a3e}
.tile:nth-child(1)>svg{background:#2e2e32;color:#f0f0f2;border-color:#4a4a4e}
.tile:nth-child(1) .muted{color:#9a9a9f}
.tile:nth-child(2){border:1px solid #5a5a5e}
.tile:nth-child(3){background:#131315;border-color:#2e2e32}
.tile:nth-child(3)>svg,.tile:nth-child(2)>svg{background:#2e2e32;color:#e6e6e8;border-color:#4a4a4e}
.tile:nth-child(4){border-color:#4a4a4e}
.tile:nth-child(4)>svg{border-color:#4a4a4e}
.bal{background:#1d1d20;color:#f0f0f2;border-color:#3a3a3e}
.bal .muted,.bal .foot .muted{color:#9a9a9f}
.bal .foot b{color:#f0f0f2!important}
.bal .ghost{color:#e6e6e8;border-color:#5a5a5e}
.bal .item{background:#27272b;border-color:#3a3a3e;color:#e6e6e8}
.bal .item .muted{color:#9a9a9f}
.rank.r1 i{background:#cfcfd3}
.p1 .pb{background:#bdbdc2;border-color:#bdbdc2}
.pod.me .pb{box-shadow:0 0 0 2px #8a8a8e}
.lvt{display:flex;justify-content:space-between;align-items:center;gap:10px}
.lvt em{font-style:normal;font-size:12px;font-weight:700;padding:4px 10px;border-radius:999px;background:#2e2e32;color:#e6e6e8}
.lvbar{position:relative;height:6px;border-radius:3px;background:#2a2a2e;margin:14px 10% 8px}
.lvbar i{position:absolute;left:0;top:0;bottom:0;border-radius:3px;background:#cfcfd3;transition:width .6s cubic-bezier(.2,.8,.2,1)}
.lvbar u{position:absolute;top:50%;width:14px;height:14px;margin:-7px 0 0 -7px;border-radius:50%;background:#0d0d0d;border:2px solid #3a3a3e;text-decoration:none}
.lvbar u.on{background:#cfcfd3;border-color:#cfcfd3}
.lvl{display:grid;grid-template-columns:repeat(5,1fr);text-align:center;font-size:11px;line-height:1.35;color:#9a9a9f}
.lvl b{display:block;font-size:11px;font-weight:600;color:#bdbdc2}
.lvl .on b{color:#fff}
.thx{display:flex;flex-direction:column;align-items:center;gap:10px;text-align:center;padding-top:20px}
.thxc{position:relative;width:150px;height:150px;display:grid;place-items:center;margin-bottom:10px}
.thxc::before{content:"";position:absolute;inset:-34px;border-radius:50%;background:radial-gradient(circle,rgba(255,255,255,.16),transparent 65%);opacity:0;animation:thxg 1.4s ease-out .8s forwards}
.thxc svg{position:relative;width:130px;height:130px;stroke:#f0f0f2;stroke-width:5;fill:none}
.thxc .c{stroke-dasharray:327;stroke-dashoffset:327;transform:rotate(-90deg);transform-origin:center;animation:thxc .8s cubic-bezier(.6,0,.2,1) .1s forwards}
.thxc .k{stroke-dasharray:80;stroke-dashoffset:80;stroke-width:7;animation:thxc .45s cubic-bezier(.6,0,.2,1) .85s forwards}
.thxc i{position:absolute;inset:6px;border-radius:50%;border:1.5px solid #cfcfd3;opacity:0;animation:thxr 1.6s ease-out .9s forwards}
.thxc i:nth-child(2){animation-delay:1.1s}
.thxc i:nth-child(3){animation-delay:1.3s}
.thxc s{position:absolute;left:50%;top:50%;width:6px;height:6px;margin:-3px;border-radius:50%;background:#e6e6e8;opacity:0;animation:thxs .9s cubic-bezier(.2,.8,.2,1) .9s forwards}
.thx>h1,.thx>.thxs,.thx>p,.thx>.card,.thx>.muted,.thx>button{opacity:0;animation:thxu .6s cubic-bezier(.2,.8,.2,1) var(--d,1s) forwards}
.thx>h1{margin:6px 0 0}
.thxs{font-size:60px;font-weight:800;letter-spacing:-.05em;line-height:1.05}
.thxp{margin:0;color:#bdbdc2}
.thxb{width:100%;flex-direction:row;justify-content:space-between;align-items:center;margin-top:8px}
.thxb b{font-size:22px}
.thx>button{width:100%;margin-top:6px}
@keyframes thxc{to{stroke-dashoffset:0}}
@keyframes thxr{0%{opacity:.7;transform:scale(.7)}100%{opacity:0;transform:scale(2)}}
@keyframes thxs{0%{opacity:1;transform:rotate(var(--a)) translateY(0) scale(1)}100%{opacity:0;transform:rotate(var(--a)) translateY(calc(var(--r) * -1)) scale(.3)}}
@keyframes thxg{0%{opacity:0;transform:scale(.6)}40%{opacity:1}100%{opacity:.55;transform:scale(1)}}
@keyframes thxu{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:none}}
@media (prefers-reduced-motion:reduce){.thx *,.thxc::before{animation-duration:.01s!important;animation-delay:0s!important}}
.fl{font-size:1.3em;margin-right:8px;vertical-align:-.1em}
</style>
</head>
<body>
<div class="live" id="live"><b>LIVE</b><span><div></div></span></div>
<main id="app"></main>
<script>
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) { tg.ready(); tg.expand(); }
const tgUser = tg && tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user : null;

const app=document.getElementById('app');
const countries=[['США',60,'0,9'],['Великобритания',70,'1,05'],['Индонезия',35,'0,5'],['Казахстан',50,'0,75']];
const FL={'США':'🇺🇸','Великобритания':'🇬🇧','Индонезия':'🇮🇩','Казахстан':'🇰🇿'};
const fl=n=>tab==='nums'&&FL[n]?`<span class="fl">${FL[n]}</span>`:'';
const mails=[['Gmail',40,'0,6'],['Outlook',30,'0,45'],['Yandex',35,'0,5'],['Proton',45,'0,7']];
const msgs=[['Telegram',20,'0,3'],['WhatsApp',25,'0,4'],['Viber',20,'0,3'],['Signal',30,'0,45']];
let mk='mail',tsel=250;
const set=()=>tab==='mail'?(mk==='msg'?msgs:mails):countries;
let cur='stars';
const LV=[['Новичок',0,0],['Активный',250,3],['Опытный',1000,5],['Профи',3000,8],['Легенда',7000,10]];
const lvl=()=>{let i=0;LV.forEach((l,j)=>{if(wallet.topped>=l[1])i=j});return i};
const dsc=()=>LV[lvl()][2]/100;
const sS=c=>Math.round(c[1]*(1-dsc()));
const sG=c=>Math.round(parseFloat(c[2].replace(',','.'))*100*(1-dsc()));
const price=c=>cur==='stars'?sS(c)+' звёзд':gr(sG(c))+' Gram';
const switcher=()=>`<div class="seg">${[['stars','Звёзды'],['gram','Gram']].map(([k,n])=>`<button data-cur="${k}" aria-pressed="${k===cur}">${n}</button>`).join('')}</div>`;
let paid=0,pending=null,tab='home',pick=null,note='',history_=[];
try{const s=JSON.parse(localStorage.getItem('demo'));if(Array.isArray(s))history_=s}catch(e){}
const save=()=>{try{localStorage.setItem('demo',JSON.stringify(history_))}catch(e){}};
let wallet={stars:500,gram:1000,spentStars:0,spentGram:0,topped:0};
try{Object.assign(wallet,JSON.parse(localStorage.getItem('demo-wallet')))}catch(e){}
const gr=n=>(n/100).toLocaleString('ru-RU');
const card=(h,c='')=>`<div class="card ${c}">${h}</div>`;
const icons={
 nums:'<rect x="6" y="2" width="12" height="20" rx="3"/><path d="M11 18h2"/>',
 gram:'<rect x="3" y="6" width="18" height="14" rx="3"/><path d="M6 6l10-3v3M16 13h2"/>',
 mail:'<rect x="3" y="5" width="18" height="14" rx="3"/><path d="M4 8l8 6 8-6"/>',
 profile:'<circle cx="12" cy="8" r="4"/><path d="M4 21c1-4 4-6 8-6s7 2 8 6"/>'};
const tile=(k,t,d)=>`<button class="tile" data-go="${k}"><svg viewBox="0 0 24 24" aria-hidden="true">${icons[k]}</svg><span><b>${t}</b><span class="muted">${d}</span></span></button>`;
const back=(to='home',t='Меню')=>`<button class="back" data-go="${to}">‹ ${t}</button>`;
const views={
home:()=>`<div class="grid">`+tile('nums','Виртуальные номера','Выбор страны')+
 tile('mail','Почты и сообщения','Выбор сервиса')+
 tile('gram','Активация Gram','25 звёзд')+
 tile('profile','Профиль','Баланс и покупки')+`</div>`,
nums:()=>shop(),mail:()=>shop(),
gram:()=>back()+`<h1>Активация Gram</h1>`+card(`<label for="a">Ваш юзернейм в Telegram</label><input id="a" placeholder="@username" autocomplete="off" autocapitalize="none" spellcheck="false"><span class="warn" role="alert" id="err"></span><button data-pay>Оплатить 25 звёзд</button>`)+card(`<b>Как проходит оплата</b><ol class="steps"><li>Вы нажимаете «Оплатить 25 звёзд».</li><li>С вами связывается менеджер.</li><li>Вы оплачиваете 25 звёзд.</li><li>Вы получаете активацию кошелька.</li><li>Отвечаем в порядке очереди, стараемся как можно быстрее.</li></ol><span class="warn">Никому не отправляйте секретную фразу или коды из Telegram.</span>`),
wait:()=>back()+`<h1 style="text-align:center">Заявка на активацию</h1><canvas id="phil" width="400" height="400" aria-hidden="true"></canvas><p class="muted" id="cap" style="text-align:center;margin:-8px 0 0">Собираем заявку…</p><div class="card late" style="text-align:center"><span>Заявка отправлена менеджеру.</span><a href="/admin" class="muted">Панель управления (/admin)</a></div>`,
buy:()=>`<h1 style="text-align:center;margin-top:8px">Оформляем покупку</h1><canvas id="phil" width="400" height="400" aria-hidden="true"></canvas><p class="muted" id="cap" role="status" style="text-align:center;margin:-8px 0 0">Оформляем покупку…</p>`,
thanks:()=>`<div class="thx"><div class="thxc"><i></i><i></i><i></i><svg viewBox="0 0 120 120" aria-hidden="true"><circle class="c" cx="60" cy="60" r="52"/><path class="k" d="M36 62l16 16 32-36"/></svg>${[...Array(14)].map((_,j)=>`<s style="--a:${j*(360/14)}deg;--r:${j%2?88:104}px"></s>`).join('')}</div><h1 style="--d:1s">Спасибо за пополнение</h1><div class="thxs" style="--d:1.1s">+${paid} ★</div><p class="thxp" style="--d:1.25s">Деньги поступили на ваш счёт</p><div class="card thxb" style="--d:1.45s"><span class="muted">Баланс</span><b>${wallet.stars} ★</b></div><span class="muted" style="--d:1.6s">Уровень: ${LV[lvl()][0]} · скидка ${LV[lvl()][2]}%</span><button data-go="profile" style="--d:1.75s">Готово</button></div>`,
profile:()=>back()+`<h1>Профиль</h1>`+card(`<span class="muted">Баланс</span><span class="big">${wallet.stars} ★</span><span>${gr(wallet.gram)} Gram</span>
 <div class="more" id="more"><div class="inner"><div class="plist">`+(history_.length?history_.map((_,i)=>`<div class="item h" style="--i:${i}"><b></b><span class="muted"></span></div>`).join('')+`<button class="ghost" data-clear>Очистить историю</button>`:`<div class="item" style="--i:0"><span>Покупок пока нет.</span></div><button class="ghost" data-go="nums">Выбрать номер</button>`)+`</div></div></div>
 <div class="foot"><span class="muted" style="text-align:right">Потрачено за всё время<br><b style="color:#f2f2f3;font-weight:600">${wallet.spentStars} ★ · ${gr(wallet.spentGram)} Gram</b></span><button class="ghost chev" data-toggle aria-expanded="false" aria-controls="more" aria-label="Показать мои покупки"><svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg></button></div>`,'bal spent')+`<button data-go="topup">Пополнить</button><button class="ghost" data-go="support">Поддержка</button>`+topCard()+levelCard()+refCard(),
topup:()=>back('profile','Профиль')+`<h1>Пополнение</h1>`+card(`<span class="muted">Выберите сумму</span><div class="opts">${[100,250,500,1000].map(n=>`<button class="ghost" data-amt="${n}" aria-pressed="${n===tsel}">${n} ★</button>`).join('')}</div><button data-topup>Пополнить на ${tsel} ★</button><span class="muted">Демо: реальные деньги не списываются.</span>`),
support:()=>back('profile','Профиль')+`<h1>Поддержка</h1>`+card(`<span>Напишите менеджеру в боте или откройте панель управления.</span><a href="/admin" class="muted">Панель управления (/admin)</a><span class="warn">Никому не отправляйте секретную фразу или коды из Telegram.</span>`)
};
function topCard(){
 const r=[['@al***x',5200],['@ma***a',3100],['@se***n',1800]];
 if(wallet.topped)r.push(['Вы',wallet.topped,1]);
 r.sort((a,b)=>b[1]-a[1]);
 const t=r.slice(0,3),conv=n=>gr(Math.round(n*1.5)),crown='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8l4 4 5-7 5 7 4-4-2 11H5z"/></svg>';
 const pod=(i)=>{const u=t[i];return u?`<div class="pod p${i+1}${u[2]?' me':''}"><span class="pn">${i===0?crown:''}<span>${u[0]}</span></span><div class="pb">${i+1}</div><span class="pa"><b>${u[1].toLocaleString('ru-RU')} ★</b>${conv(u[1])} Gram</span></div>`:''};
 return card(`<b>Топ-3 по пополнениям</b><div class="podium">${pod(1)}${pod(0)}${pod(2)}</div><span class="muted">Ваши пополнения: ${wallet.topped} ★ · ${conv(wallet.topped)} Gram</span><span class="muted">Курс: 1 ★ ≈ 0,015 Gram (демо)</span>`)
}
function levelCard(){
 const i=lvl(),c=LV[i],n=LV[i+1],f=n?Math.min(1,(wallet.topped-c[1])/(n[1]-c[1])):1,p=Math.min(100,(i+f)*25);
 return card(`<div class="lvt"><b>Уровень: ${c[0]}</b><em>Скидка ${c[2]}%</em></div><div class="lvbar"><i style="width:${p}%"></i>${LV.map((_,j)=>`<u class="${j<=i?'on':''}" style="left:${j*25}%"></u>`).join('')}</div><div class="lvl">${LV.map((l,j)=>`<span class="${j===i?'on':''}"><b>${l[0]}</b>${l[2]?'−'+l[2]+'%':'0%'}</span>`).join('')}</div><span class="muted">${n?'До уровня «'+n[0]+'» осталось '+(n[1]-wallet.topped)+' ★ пополнений':'Максимальный уровень, скидка 10%'}</span>`,'lv')
}
function refCard(){
 return card(`<b>Пригласите друзей</b><span class="muted">Отправьте ссылку друзьям. Когда друг пополнит баланс, вы получите бонус 10% от его первого пополнения.</span><div class="link">__WEBAPP_URL__</div><button data-copy="__WEBAPP_URL__">Скопировать ссылку</button><span class="muted">Приглашено: 0 · Бонусов: 0 ★</span>`)
}
function shop(){
 const m=tab==='mail',g=mk==='msg',L=set(),w=m?(g?'Мессенджер':'Почта'):'Номер',ph=m?(g?'Поиск мессенджера':'Поиск почты'):'Поиск страны';
 const kseg=m?`<div class="seg">${[['mail','Почты'],['msg','Сообщения']].map(([k,n])=>`<button data-mk="${k}" aria-pressed="${k===mk}">${n}</button>`).join('')}</div>`:'';
 return pick!==null?back(tab,'Назад')+`<h1>Подтвердите покупку</h1>`+card(`<b>${w}: ${fl(L[pick][0])}${L[pick][0]}</b>${switcher()}<span>${price(L[pick])}</span><button data-buy>Оплатить</button><button class="ghost" data-go="${tab}">Отмена</button>`):
 back()+`<h1>${m?'Почты и сообщения':'Номера'}</h1>${kseg}${switcher()}<input id="q" aria-label="${ph}" placeholder="${ph}"><div id="list" style="display:flex;flex-direction:column;gap:12px">${list('')}</div>`}
function list(q){const r=set().map((c,i)=>[c,i]).filter(([c])=>c[0].toLowerCase().includes(q.trim().toLowerCase()));
 return r.map(([c,i])=>card(`<span><b>${fl(c[0])}${c[0]}</b><br><span class="muted">${price(c)}</span></span><button data-pick="${i}">Купить</button>`,'row')).join('')||'<span class="muted">Ничего не найдено. Измените запрос.</span>'}
async function sendOrder(payload){
 try{
  const body = Object.assign({
   user_id: tgUser ? tgUser.id : 0,
   username: tgUser && tgUser.username ? tgUser.username : '',
   full_name: tgUser ? [tgUser.first_name, tgUser.last_name].filter(Boolean).join(' ') : 'Мини-приложение'
  }, payload);
  const r=await fetch('/api/order',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  return await r.json();
 }catch(e){return {ok:false}}
}
function render(){
 app.innerHTML=(note?card(note):'')+views[tab]();
 if(tab==='wait')startPhil();
 if(tab==='thanks'){const el=app.querySelector('.thxs');if(el&&!matchMedia('(prefers-reduced-motion: reduce)').matches){const t0=performance.now()+1100;(function f(n){const k=Math.min(1,Math.max(0,(n-t0)/1000));el.textContent='+'+Math.round(paid*(1-Math.pow(1-k,3)))+' ★';if(k<1&&el.isConnected)requestAnimationFrame(f)})(performance.now());el.textContent='+0 ★'}}
 if(tab==='buy')startPhil(()=>setTimeout(()=>{const p=pending;pending=null;if(p)done(p.t,p.d)},1100),'Покупка выполнена');
 if(tab==='profile')app.querySelectorAll('.h').forEach((el,i)=>{const h=history_[i];if(h){el.querySelector('b').textContent=h.t;el.querySelector('span').textContent=h.d}});
}
function done(t,d){history_.unshift({t,d});save();tab='profile';pick=null;note='Готово. Заявка создана.';render();scrollTo(0,0)}
document.addEventListener('input',e=>{if(e.target.id==='q')document.getElementById('list').innerHTML=list(e.target.value)});
document.addEventListener('click',async e=>{
 const b=e.target.closest('button');if(!b)return;const d=b.dataset;
 if(d.go){tab=d.go;pick=null;note='';render();scrollTo(0,0)}
 else if(d.mk){mk=d.mk;pick=null;note='';render()}
 else if(d.amt){tsel=+d.amt;render()}
 else if('topup' in d){wallet.stars+=tsel;wallet.topped+=tsel;try{localStorage.setItem('demo-wallet',JSON.stringify(wallet))}catch(e){}
  history_.unshift({t:'Пополнение',d:'+'+tsel+' ★ (демо)'});save();paid=tsel;tab='thanks';note='';render();scrollTo(0,0)}
 else if(d.cur){cur=d.cur;note='';render()}
 else if(d.pick){pick=+d.pick;note='';render();scrollTo(0,0)}
 else if('buy' in d){const c=set()[pick],k=cur,sum=k==='stars'?sS(c):sG(c);
  if(wallet[k]<sum){note='Недостаточно средств на балансе.';render();scrollTo(0,0);return}
  wallet[k]-=sum;wallet[k==='stars'?'spentStars':'spentGram']+=sum;
  try{localStorage.setItem('demo-wallet',JSON.stringify(wallet))}catch(e){}
  const cat=tab==='mail'?(mk==='msg'?'Мессенджеры':'Почты'):'Номера';
  const res=await sendOrder({category:cat,product:c[0],price:price(c),details:'Оплата через мини-приложение'});
  const num=res.order_id?' #'+res.order_id:'';
  pending={t:(tab==='mail'?(mk==='msg'?'Мессенджер: ':'Почта: '):'Номер: ')+c[0]+num,d:price(c)};note='';tab='buy';render();scrollTo(0,0)}
 else if('pay' in d){const a=document.getElementById('a'),v=a.value.trim().replace(/^@/,''),err=document.getElementById('err');
  if(/\s/.test(v)){a.value='';err.textContent='Нужен только юзернейм. Секретную фразу не вводите.'}
  else if(!/^[A-Za-z][A-Za-z0-9_]{3,31}$/.test(v))err.textContent='Введите юзернейм латиницей, например @username.';
  else{const res=await sendOrder({category:'Активация Gram',product:'Активация Gram',price:'25 звёзд',details:'Telegram: @'+v});
  const num=res.order_id?' #'+res.order_id:'';
  history_.unshift({t:'Активация Gram'+num,d:'@'+v+', ждёт оплаты, 25 звёзд'});save();tab='wait';note='';render();scrollTo(0,0)}}
 else if('copy' in d){const t=d.copy||'__WEBAPP_URL__',ok=()=>b.textContent='Скопировано',no=()=>b.textContent='Не удалось, выделите вручную';navigator.clipboard?navigator.clipboard.writeText(t).then(ok,no):no()}
 else if('toggle' in d){const o=b.closest('.spent').classList.toggle('open');b.setAttribute('aria-expanded',o);b.setAttribute('aria-label',o?'Скрыть мои покупки':'Показать мои покупки')}
 else if('clear' in d){history_=[];save();note='';render()}
});

const LIPS_PTS=[[202.82,199.13,209,168,220,1,2.88],[147.6,149.54,86,69,88,0,2.05],[224.23,205.89,72,29,85,1,2.03],[146.47,177.71,218,202,230,0,2.94],[224.23,212.65,86,59,97,1,2.11],[200.56,214.9,186,123,190,1,2.69],[207.33,230.68,225,201,226,1,2.92],[228.74,213.78,46,16,48,1,1.8],[264.8,256.6,145,93,149,0,2.43],[244.52,261.11,194,159,198,1,2.74],[185.91,183.35,113,85,120,1,2.25],[243.39,164.19,255,255,255,0,3.1],[166.75,236.32,193,160,212,0,2.83],[217.47,219.41,233,187,238,1,2.99],[169.01,117.98,138,105,138,0,2.37],[251.28,262.24,148,87,145,1,2.43],[216.34,116.86,255,255,255,0,3.1],[237.75,252.1,110,64,112,1,2.2],[241.13,236.32,77,45,89,1,2.06],[214.09,216.03,213,171,213,1,2.84],[225.36,235.19,255,255,255,1,3.1],[232.12,244.21,204,158,203,1,2.78],[265.93,257.73,255,255,255,0,3.1],[212.96,222.79,81,54,91,1,2.07],[241.13,264.49,203,176,210,1,2.82],[228.74,201.38,48,22,53,1,1.83],[212.96,217.16,63,0,69,1,1.93],[253.53,106.71,248,204,255,0,3.1],[268.18,258.86,104,60,111,0,2.2],[166.75,106.71,102,76,120,0,2.25],[232.12,228.43,43,6,48,1,1.8],[215.21,101.08,255,255,255,0,3.1],[210.71,204.76,54,23,59,1,1.87],[279.45,259.98,69,45,70,0,1.94],[224.23,253.22,103,73,105,1,2.16],[189.29,204.76,165,138,172,1,2.58],[227.61,209.27,210,168,215,1,2.85],[178.02,103.33,255,255,255,0,3.1],[224.23,203.63,255,216,255,1,3.1],[187.04,202.51,137,79,147,1,2.42],[229.87,248.71,64,10,72,1,1.95],[148.72,214.9,75,49,80,0,2.0],[243.39,106.71,183,145,180,0,2.65],[221.98,108.97,45,1,53,0,1.83],[228.74,218.29,224,206,230,1,2.94],[205.07,226.17,249,222,255,1,3.1],[184.79,106.71,119,85,121,0,2.26],[228.74,252.1,228,184,236,1,2.98],[206.2,217.16,63,32,70,1,1.94],[278.33,148.41,163,142,168,0,2.55],[214.09,212.65,166,126,175,1,2.6],[220.85,116.86,241,195,255,0,3.1],[172.39,194.62,54,23,61,1,1.88],[210.71,230.68,98,84,103,1,2.15],[226.48,99.95,255,255,255,0,3.1],[242.26,122.49,255,247,255,0,3.1],[134.07,205.89,225,205,230,0,2.94],[207.33,208.14,45,12,48,1,1.8],[139.71,163.06,62,47,69,0,1.93],[240.01,254.35,255,229,255,1,3.1],[236.63,218.29,255,255,255,1,3.1],[225.36,103.33,255,255,255,0,3.1],[201.69,205.89,255,255,255,1,3.1],[238.88,262.24,121,87,127,1,2.3],[219.72,195.75,94,68,96,1,2.1],[233.25,231.81,118,64,132,1,2.33],[210.71,149.54,47,36,54,0,1.84],[219.72,235.19,138,65,141,1,2.38],[193.8,198.0,177,134,193,1,2.71],[242.26,238.57,47,19,56,1,1.85],[218.6,185.6,63,44,64,1,1.9],[226.48,112.35,255,227,255,0,3.1],[228.74,208.14,60,33,70,1,1.94],[221.98,219.41,180,144,181,1,2.64],[144.21,174.33,255,255,255,0,3.1],[224.23,225.05,45,10,60,1,1.88],[250.15,245.33,136,104,148,1,2.43],[166.75,101.08,248,222,255,0,3.1],[223.1,106.71,103,79,105,0,2.16],[166.75,97.7,117,70,146,0,2.42],[230.99,243.08,46,0,50,1,1.81],[216.34,231.81,126,75,121,1,2.29],[212.96,105.59,153,134,165,0,2.54],[189.29,210.4,93,63,92,1,2.08],[184.79,185.6,37,9,51,1,1.82],[250.15,255.48,102,63,94,1,2.14],[223.1,227.3,88,55,91,1,2.07],[223.1,223.92,255,255,255,1,3.1],[199.44,191.24,43,0,49,1,1.81],[129.56,125.87,105,62,121,0,2.26],[282.83,264.49,52,11,62,0,1.89],[216.34,228.43,158,111,162,1,2.52],[73.21,164.19,94,70,103,0,2.15],[253.53,257.73,32,0,50,1,1.81],[223.1,225.05,154,113,162,1,2.52],[236.63,228.43,73,50,86,1,2.04],[197.18,181.1,86,67,87,0,2.05],[237.75,263.37,87,63,90,1,2.06],[254.66,254.35,255,249,255,1,3.1],[144.21,143.9,50,46,51,0,1.82],[175.77,121.37,42,17,48,0,1.8],[181.4,200.25,255,251,255,1,3.1],[185.91,204.76,48,30,54,1,1.84],[148.72,156.3,228,214,230,0,2.94],[255.79,201.38,53,46,52,0,1.83],[226.48,231.81,193,145,194,1,2.72],[243.39,165.32,245,228,247,0,3.05],[234.37,248.71,73,49,75,1,1.97],[285.09,264.49,255,255,255,0,3.1],[153.23,222.79,161,128,161,0,2.51],[245.64,156.3,169,134,175,0,2.6],[219.72,232.94,50,0,60,1,1.88],[238.88,240.83,166,104,171,1,2.57],[132.94,157.43,181,174,184,0,2.65],[245.64,252.1,255,255,255,1,3.1],[258.04,256.6,244,204,250,0,3.07],[227.61,239.7,151,87,149,1,2.45],[116.04,205.89,255,255,255,0,3.1],[95.75,191.24,142,117,148,0,2.43],[203.94,218.29,166,126,158,1,2.54],[192.67,198.0,104,56,133,1,2.33],[199.44,113.48,255,247,255,0,3.1],[230.99,222.79,103,51,98,1,2.15],[234.37,229.56,105,68,116,1,2.23],[138.58,137.14,180,156,182,0,2.64],[253.53,254.35,62,0,65,1,1.91],[245.64,257.73,144,101,157,1,2.49],[169.01,97.7,67,15,66,0,1.92],[209.58,149.54,72,57,79,0,2.0],[245.64,265.62,219,173,216,1,2.87],[237.75,239.7,91,55,89,1,2.07],[244.52,158.56,67,33,77,0,1.98],[230.99,247.59,255,255,255,1,3.1],[210.71,187.86,185,143,186,1,2.67],[216.34,211.52,195,144,204,1,2.78],[247.9,174.33,201,190,205,0,2.79],[128.44,214.9,130,100,132,0,2.33],[233.25,254.35,83,49,89,1,2.06],[251.28,247.59,197,174,210,1,2.82],[232.12,148.41,248,235,251,0,3.07],[225.36,214.9,255,232,255,1,3.1],[245.64,258.86,121,84,126,1,2.29],[166.75,231.81,196,149,200,0,2.75],[221.98,221.67,87,52,96,1,2.1],[194.93,199.13,255,255,255,1,3.1],[172.39,150.67,66,41,75,0,1.97],[205.07,225.05,55,22,58,1,1.86],[227.61,241.95,132,77,145,1,2.41],[234.37,228.43,43,6,51,1,1.82],[220.85,101.08,255,255,255,0,3.1],[144.21,117.98,115,55,135,0,2.35],[238.88,229.56,162,140,170,1,2.57],[215.21,210.4,59,15,68,1,1.93],[232.12,207.02,119,78,125,1,2.28],[216.34,213.78,120,75,134,1,2.34],[246.77,249.84,138,98,146,1,2.42],[173.52,152.92,219,208,224,0,2.91],[221.98,232.94,61,10,66,1,1.91],[260.29,276.89,83,23,95,1,2.1],[211.83,225.05,250,200,250,1,3.07],[130.69,142.78,136,109,143,0,2.4],[230.99,250.97,41,0,56,1,1.85],[233.25,204.76,53,18,44,1,1.83],[253.53,248.71,76,41,81,1,2.01],[184.79,187.86,103,77,115,1,2.22],[176.9,98.83,118,87,122,0,2.27],[147.6,160.81,255,255,255,0,3.1],[229.87,252.1,133,76,141,1,2.38],[221.98,237.44,233,176,241,1,3.01],[242.26,256.6,165,140,176,1,2.6],[219.72,238.57,255,255,255,1,3.1],[230.99,204.76,69,44,77,1,1.98],[205.07,104.46,88,57,95,0,2.1],[227.61,218.29,255,255,255,1,3.1],[278.33,263.37,249,200,255,0,3.1],[153.23,113.48,41,10,48,0,1.8],[244.52,259.98,131,99,145,1,2.41],[244.52,148.41,199,173,204,0,2.78],[235.5,225.05,149,118,158,1,2.49],[244.52,159.68,218,190,227,0,2.92],[273.82,148.41,98,74,101,0,2.13],[136.33,164.19,51,38,48,0,1.82],[181.4,196.87,255,229,255,1,3.1],[167.88,186.73,178,167,185,1,2.66],[255.79,273.51,61,27,57,1,1.88],[182.53,192.37,255,255,255,1,3.1],[218.6,107.84,165,157,171,0,2.57],[225.36,238.57,67,10,78,1,1.99],[233.25,247.59,43,0,53,1,1.83],[212.96,213.78,214,174,213,1,2.84],[185.91,211.52,81,72,82,1,2.01],[220.85,232.94,60,16,67,1,1.92],[251.28,255.48,192,140,197,1,2.74],[249.02,149.54,70,50,75,0,1.97],[261.42,276.89,44,3,72,1,1.95],[246.77,177.71,255,255,255,0,3.1],[229.87,226.17,214,177,222,1,2.89],[199.44,203.63,193,159,199,1,2.75],[255.79,259.98,235,202,230,1,2.97],[218.6,220.54,250,198,254,1,3.09],[187.04,106.71,255,255,255,0,3.1],[265.93,255.48,225,194,230,0,2.94],[121.67,128.13,167,110,159,0,2.55],[249.02,117.98,102,76,105,0,2.16],[250.15,261.11,80,38,81,1,2.01],[235.5,111.22,255,240,255,0,3.1],[238.88,221.67,60,30,59,1,1.88],[196.06,199.13,230,213,232,1,2.96],[214.09,213.78,81,39,82,1,2.01],[223.1,101.08,129,112,131,0,2.32],[207.33,205.89,160,129,167,1,2.55],[211.83,209.27,165,133,177,1,2.61],[210.71,210.4,255,226,255,1,3.1],[147.6,164.19,255,255,255,0,3.1],[212.96,211.52,121,85,122,1,2.27],[167.88,112.35,255,255,255,0,3.1],[264.8,285.9,194,161,197,0,2.74],[235.5,249.84,105,68,116,1,2.23],[233.25,232.94,125,61,134,1,2.34],[217.47,220.54,255,255,255,1,3.1],[252.4,270.13,254,218,255,1,3.1],[152.1,160.81,255,255,255,0,3.1],[210.71,104.46,114,99,126,0,2.29],[245.64,176.59,255,255,255,0,3.1],[236.63,229.56,179,151,189,1,2.69],[247.9,156.3,255,255,255,0,3.1],[219.72,229.56,145,106,148,1,2.43],[103.64,143.9,63,27,75,0,1.97],[215.21,221.67,84,16,94,1,2.09],[176.9,230.68,110,85,104,0,2.19],[150.98,163.06,47,24,60,0,1.88],[191.55,204.76,153,117,165,1,2.54],[212.96,194.62,255,203,255,1,3.1],[176.9,111.22,92,61,100,0,2.13],[227.61,245.33,58,17,64,1,1.9],[176.9,107.84,184,157,188,0,2.68],[155.48,128.13,141,101,142,0,2.39],[228.74,250.97,255,255,255,1,3.1],[194.93,190.11,241,213,255,1,3.1],[221.98,152.92,255,255,255,0,3.1],[228.74,102.21,187,154,189,0,2.69],[197.18,192.37,129,98,136,1,2.35],[232.12,229.56,126,82,133,1,2.33],[219.72,239.7,255,255,255,1,3.1],[193.8,188.98,183,148,198,1,2.74],[235.5,209.27,43,27,49,1,1.81],[172.39,234.06,59,28,66,0,1.91],[132.94,212.65,64,49,68,0,1.93],[143.09,172.08,234,219,238,0,2.99],[236.63,231.81,250,210,255,1,3.1],[238.88,102.21,61,19,61,0,1.88],[225.36,205.89,103,67,115,1,2.22],[220.85,226.17,88,52,103,1,2.15],[249.02,258.86,134,109,142,1,2.39],[221.98,203.63,51,29,59,1,1.87],[233.25,221.67,255,243,255,1,3.1],[242.26,156.3,162,137,166,0,2.54],[221.98,225.05,53,17,56,1,1.85],[236.63,261.11,113,71,117,1,2.23],[232.12,204.76,202,160,203,1,2.77],[147.6,205.89,43,33,51,0,1.82],[267.06,127.0,209,158,214,0,2.84],[234.37,227.3,69,32,77,1,1.98],[210.71,225.05,255,201,255,1,3.1],[250.15,250.97,255,247,255,1,3.1],[230.99,252.1,75,31,84,1,2.03],[230.99,239.7,148,106,149,1,2.43],[181.4,199.13,131,84,136,1,2.35],[263.67,283.65,63,37,66,1,1.91],[221.98,199.13,59,19,61,1,1.88],[234.37,256.6,171,144,182,1,2.64],[251.28,249.84,89,55,95,1,2.1],[220.85,230.68,43,0,49,1,1.81],[232.12,225.05,64,34,63,1,1.9],[134.07,214.9,227,183,234,0,2.97],[227.61,235.19,170,134,184,1,2.65],[218.6,235.19,194,127,188,1,2.72],[207.33,207.02,193,161,207,1,2.8],[225.36,247.59,255,218,255,1,3.1],[200.56,198.0,197,139,205,1,2.79],[190.42,185.6,149,104,163,1,2.52],[129.56,127.0,255,255,255,0,3.1],[253.53,250.97,127,66,141,1,2.38],[150.98,166.44,142,125,144,0,2.4],[227.61,247.59,97,57,99,1,2.12],[243.39,255.48,48,0,50,1,1.81],[241.13,258.86,74,52,84,1,2.03],[244.52,107.84,55,29,60,0,1.88],[208.45,222.79,234,178,238,1,2.99],[181.4,186.73,104,74,106,1,2.17],[189.29,185.6,75,48,84,1,2.03],[234.37,222.79,255,255,255,1,3.1],[214.09,223.92,205,168,214,1,2.84],[230.99,246.46,186,132,194,1,2.72],[263.67,122.49,148,112,152,0,2.45],[227.61,238.57,138,81,133,1,2.37],[254.66,249.84,197,160,207,1,2.8],[200.56,207.02,209,188,220,1,2.88],[163.37,102.21,255,255,255,0,3.1],[147.6,168.7,255,255,255,0,3.1],[196.06,108.97,255,235,255,0,3.1],[244.52,176.59,101,92,107,0,2.17],[259.17,269.0,102,80,110,1,2.19],[283.96,266.75,225,183,229,0,2.94],[139.71,169.83,255,255,255,0,3.1],[224.23,227.3,255,255,255,1,3.1],[226.48,209.27,97,55,98,1,2.11],[219.72,230.68,255,250,255,1,3.1],[228.74,249.84,219,200,218,1,2.87],[200.56,219.41,118,90,127,1,2.3],[187.04,194.62,213,169,225,1,2.91],[208.45,201.38,74,41,77,1,1.98],[233.25,222.79,255,255,255,1,3.1],[216.34,227.3,255,255,255,1,3.1],[235.5,106.71,255,221,255,0,3.1],[253.53,253.22,223,173,226,1,2.92],[267.06,285.9,242,209,244,0,3.03],[238.88,248.71,49,22,56,1,1.85],[235.5,219.41,121,89,133,1,2.33],[162.25,108.97,136,92,145,0,2.41],[182.53,103.33,255,255,255,0,3.1],[144.21,152.92,226,211,226,0,2.92],[146.47,176.59,217,201,233,0,2.96],[247.9,259.98,37,0,49,1,1.81],[209.58,216.03,255,255,255,1,3.1],[129.56,214.9,66,40,68,0,1.93],[218.6,186.73,201,174,202,1,2.77],[202.82,112.35,255,255,255,0,3.1],[280.58,265.62,255,255,255,0,3.1],[241.13,125.87,75,49,80,0,2.0],[156.61,225.05,195,166,209,0,2.81],[167.88,116.86,255,255,255,0,3.1],[215.21,225.05,255,239,255,1,3.1],[224.23,208.14,207,176,211,1,2.82],[132.94,211.52,255,246,255,0,3.1],[242.26,253.22,221,175,226,1,2.92],[182.53,123.62,255,250,255,0,3.1],[203.94,223.92,92,59,92,1,2.08],[223.1,243.08,26,0,52,1,1.83],[135.2,165.32,92,85,93,0,2.08],[229.87,220.54,140,124,152,1,2.45],[235.5,236.32,67,30,76,1,1.98],[268.18,262.24,101,74,101,0,2.13],[216.34,199.13,255,231,255,1,3.1],[285.09,266.75,51,0,53,0,1.83],[189.29,196.87,166,109,174,1,2.59],[167.88,111.22,141,109,155,0,2.47],[259.17,128.13,255,255,255,0,3.1],[189.29,235.19,81,62,80,1,2.01],[208.45,214.9,255,255,255,1,3.1],[244.52,248.71,41,5,53,1,1.83],[205.07,182.22,191,175,203,1,2.77],[139.71,160.81,255,241,253,0,3.1],[240.01,155.17,57,32,63,0,1.9],[246.77,243.08,255,255,255,1,3.1],[221.98,196.87,79,48,86,1,2.04],[227.61,244.21,66,29,77,1,1.98],[202.82,201.38,68,37,72,1,1.95],[147.6,138.27,58,55,59,0,1.87],[212.96,219.41,231,180,238,1,2.99],[217.47,241.95,131,91,130,1,2.32],[194.93,207.02,255,255,255,1,3.1],[227.61,152.92,165,155,170,0,2.57],[217.47,187.86,91,61,93,1,2.08],[225.36,227.3,255,240,255,1,3.1],[150.98,160.81,255,255,255,0,3.1],[220.85,223.92,50,15,54,1,1.84],[249.02,244.21,59,28,64,1,1.9],[225.36,204.76,255,255,255,1,3.1],[185.91,205.89,152,133,164,1,2.53],[209.58,226.17,255,255,255,1,3.1],[189.29,186.73,177,141,192,1,2.7],[208.45,221.67,255,255,255,1,3.1],[220.85,238.57,114,55,116,1,2.23],[243.39,252.1,44,0,63,1,1.9],[216.34,225.05,214,164,216,1,2.86],[217.47,221.67,102,61,110,1,2.19],[235.5,214.9,255,235,255,1,3.1],[236.63,253.22,255,255,255,1,3.1],[180.28,226.17,48,39,50,1,1.81],[96.88,157.43,255,255,255,0,3.1],[234.37,114.6,113,87,114,0,2.22],[148.72,168.7,255,255,255,0,3.1],[185.91,106.71,224,199,230,0,2.94],[245.64,253.22,253,217,255,1,3.1],[180.28,230.68,146,129,146,1,2.42],[255.79,258.86,255,255,255,1,3.1],[153.23,160.81,165,150,169,0,2.56],[137.45,108.97,73,45,83,0,2.02],[149.85,160.81,137,122,141,0,2.38],[198.31,191.24,221,176,235,1,2.97],[220.85,103.33,255,255,255,0,3.1],[201.69,193.49,175,140,180,1,2.63],[227.61,230.68,86,50,89,1,2.06],[232.12,221.67,194,138,193,1,2.72],[225.36,209.27,153,105,150,1,2.46],[206.2,111.22,85,72,86,0,2.04],[163.37,122.49,255,226,255,0,3.1],[243.39,121.37,104,62,105,0,2.16],[221.98,210.4,170,129,165,1,2.57],[226.48,213.78,255,255,255,1,3.1],[224.23,200.25,52,24,59,1,1.87],[205.07,186.73,255,244,255,1,3.1],[211.83,107.84,255,255,255,0,3.1],[250.15,259.98,255,244,255,1,3.1],[242.26,236.32,246,211,250,1,3.07],[254.66,264.49,141,106,145,1,2.41],[226.48,238.57,255,244,255,1,3.1],[241.13,239.7,253,211,254,1,3.09],[200.56,204.76,224,200,226,1,2.92],[232.12,214.9,42,22,50,1,1.81],[144.21,164.19,255,255,255,0,3.1],[228.74,244.21,255,229,255,1,3.1],[269.31,134.89,36,10,48,0,1.8],[218.6,187.86,60,38,62,1,1.89],[221.98,201.38,204,171,204,1,2.78],[234.37,245.33,255,224,255,1,3.1],[152.1,105.59,130,96,140,0,2.38],[259.17,254.35,221,175,226,0,2.92],[194.93,200.25,255,255,255,1,3.1],[209.58,154.05,244,233,248,0,3.06],[220.85,205.89,255,252,255,1,3.1],[224.23,204.76,255,216,255,1,3.1],[215.21,222.79,116,66,118,1,2.24],[200.56,201.38,70,46,69,1,1.94],[247.9,243.08,42,11,49,1,1.81],[198.31,108.97,255,255,255,0,3.1],[226.48,217.16,239,193,244,1,3.03],[209.58,190.11,115,65,126,1,2.29],[209.58,105.59,142,127,142,0,2.39],[244.52,266.75,130,95,125,1,2.32],[242.26,261.11,158,134,159,1,2.5],[116.04,198.0,63,45,68,0,1.93],[261.42,275.76,126,83,139,1,2.37],[221.98,231.81,191,150,199,1,2.75],[116.04,138.27,166,129,190,0,2.69],[229.87,244.21,255,250,255,1,3.1],[205.07,108.97,196,170,197,0,2.74],[211.83,230.68,67,34,67,1,1.92],[207.33,211.52,255,255,255,1,3.1],[215.21,216.03,255,255,255,1,3.1],[228.74,238.57,71,34,79,1,2.0],[225.36,231.81,97,32,97,1,2.11],[214.09,152.92,255,255,255,0,3.1],[244.52,105.59,51,24,55,0,1.85],[219.72,207.02,111,71,106,1,2.2],[191.55,192.37,107,89,112,1,2.2],[201.69,220.54,113,78,122,1,2.27],[129.56,137.14,82,51,87,0,2.05],[212.96,196.87,241,204,246,1,3.04],[223.1,210.4,255,255,255,1,3.1],[286.21,264.49,70,45,76,0,1.98],[210.71,209.27,255,243,255,1,3.1],[262.55,282.52,173,144,170,1,2.59],[100.26,148.41,159,122,170,0,2.57],[157.74,231.81,79,51,89,0,2.06],[233.25,226.17,48,7,54,1,1.84],[286.21,265.62,126,77,122,0,2.29],[214.09,209.27,255,235,255,1,3.1],[243.39,264.49,81,40,87,1,2.05],[198.31,209.27,60,38,62,1,1.89],[218.6,219.41,135,93,139,1,2.37],[225.36,193.49,255,246,255,1,3.1],[92.37,154.05,152,131,163,0,2.52],[187.04,112.35,175,145,174,0,2.6],[92.37,152.92,211,171,217,0,2.86],[215.21,239.7,155,115,153,1,2.47],[215.21,234.06,66,14,70,1,1.94],[261.42,278.02,157,104,166,1,2.54],[217.47,211.52,150,101,143,1,2.44],[255.79,252.1,108,67,118,1,2.24],[255.79,159.68,180,164,184,0,2.65],[238.88,261.11,84,50,89,1,2.06],[120.55,207.02,90,71,91,0,2.07],[233.25,235.19,240,189,236,1,3.01],[220.85,236.32,68,5,76,1,1.98],[226.48,204.76,54,30,57,1,1.86],[241.13,154.05,52,27,58,0,1.86],[120.55,140.52,200,181,215,0,2.85],[81.1,164.19,205,174,214,0,2.84],[203.94,200.25,84,50,91,1,2.07],[246.77,178.84,255,255,255,0,3.1],[207.33,106.71,103,73,105,0,2.16],[201.69,219.41,213,181,225,1,2.91],[234.37,209.27,208,185,221,1,2.89],[243.39,253.22,53,4,69,1,1.93],[216.34,117.98,255,210,255,0,3.1],[245.64,112.35,41,19,52,0,1.83],[212.96,220.54,255,255,255,1,3.1],[229.87,223.92,55,11,53,1,1.85],[236.63,101.08,255,255,255,0,3.1],[206.2,203.63,243,194,249,1,3.06],[226.48,230.68,255,255,255,1,3.1],[237.75,241.95,242,184,250,1,3.07],[226.48,106.71,255,255,255,0,3.1],[226.48,240.83,183,133,194,1,2.72],[165.63,114.6,148,127,159,0,2.5],[153.23,149.54,57,38,58,0,1.86],[196.06,202.51,81,71,91,1,2.07],[197.18,104.46,214,195,215,0,2.85],[240.01,262.24,57,26,64,1,1.9],[256.91,258.86,231,195,235,1,2.97],[265.93,132.63,126,93,126,0,2.29],[250.15,270.13,55,33,54,1,1.85],[230.99,245.33,45,0,53,1,1.83],[234.37,250.97,255,255,255,1,3.1],[147.6,216.03,255,241,255,0,3.1],[230.99,231.81,87,56,92,1,2.08],[251.28,157.43,255,255,255,0,3.1],[232.12,243.08,250,204,249,1,3.07],[223.1,228.43,47,15,61,1,1.88],[189.29,203.63,35,12,48,1,1.8],[234.37,246.46,246,213,249,1,3.06],[149.85,177.71,95,84,102,0,2.14],[181.4,205.89,53,42,60,1,1.88],[230.99,106.71,255,222,255,0,3.1],[241.13,127.0,109,90,113,0,2.21],[260.29,273.51,49,4,66,1,1.91],[219.72,148.41,97,88,98,0,2.11],[104.77,198.0,112,85,116,0,2.23],[211.83,216.03,92,36,90,1,2.08],[223.1,240.83,79,11,89,1,2.06],[128.44,125.87,60,29,69,0,1.93],[214.09,143.9,63,50,62,0,1.9],[234.37,117.98,138,96,138,0,2.37],[274.94,149.54,54,39,58,0,1.86],[235.5,218.29,117,83,124,1,2.28],[244.52,264.49,255,236,255,1,3.1],[224.23,246.46,198,150,196,1,2.74],[184.79,193.49,110,77,113,1,2.21],[255.79,257.73,255,255,255,1,3.1],[217.47,217.16,42,12,61,1,1.88],[235.5,250.97,103,65,116,1,2.23],[236.63,232.94,255,255,255,1,3.1],[233.25,249.84,255,229,255,1,3.1],[227.61,255.48,145,109,150,1,2.44],[259.17,124.75,255,245,255,0,3.1],[205.07,196.87,250,216,255,1,3.1],[249.02,266.75,161,121,159,1,2.51],[190.42,204.76,255,255,255,1,3.1],[251.28,256.6,255,238,255,1,3.1],[185.91,185.6,255,236,255,1,3.1],[129.56,133.76,255,255,255,0,3.1],[135.2,116.86,47,16,55,0,1.85],[147.6,177.71,255,255,255,0,3.1],[254.66,271.25,255,247,255,1,3.1],[218.6,225.05,70,37,66,1,1.94],[255.79,253.22,94,55,97,1,2.11],[216.34,234.06,66,28,82,1,2.01],[235.5,210.4,90,65,94,1,2.09],[215.21,99.95,205,178,213,0,2.84],[273.82,137.14,86,49,91,0,2.07],[154.36,216.03,202,167,208,0,2.81],[209.58,201.38,43,6,51,1,1.82],[240.01,239.7,255,251,255,1,3.1],[190.42,186.73,255,255,255,1,3.1],[245.64,262.24,112,90,122,1,2.27],[137.45,107.84,198,153,215,0,2.85],[184.79,235.19,46,27,49,1,1.81],[244.52,246.46,226,189,231,1,2.95],[238.88,228.43,80,52,87,1,2.05],[110.4,152.92,58,40,63,0,1.9],[129.56,136.02,71,46,77,0,1.98],[224.23,211.52,99,73,111,1,2.2],[205.07,218.29,255,255,255,1,3.1],[187.04,190.11,104,82,122,1,2.27],[181.4,154.05,255,255,255,0,3.1],[223.1,238.57,255,250,255,1,3.1],[214.09,230.68,105,56,102,1,2.16],[240.01,243.08,72,37,74,1,1.96],[172.39,149.54,255,255,255,0,3.1],[203.94,117.98,73,62,82,0,2.01],[214.09,214.9,93,51,98,1,2.11],[246.77,165.32,255,255,255,0,3.1],[178.02,111.22,255,239,255,0,3.1],[216.34,194.62,53,18,48,1,1.83],[268.18,296.05,109,79,108,0,2.18],[297.48,281.4,255,232,255,0,3.1],[225.36,237.44,43,0,49,1,1.81],[205.07,223.92,143,111,155,1,2.47],[200.56,220.54,53,26,60,1,1.88],[183.66,137.14,54,49,51,0,1.84],[199.44,195.75,60,27,60,1,1.88],[211.83,195.75,204,165,203,1,2.78],[192.67,207.02,68,37,76,1,1.98],[183.66,119.11,141,97,150,0,2.44],[225.36,211.52,47,6,53,1,1.83],[176.9,239.7,255,255,255,0,3.1],[221.98,234.06,68,14,82,1,2.01],[135.2,210.4,97,79,102,0,2.14],[173.52,194.62,219,194,227,1,2.92],[197.18,182.22,230,204,235,1,2.97],[194.93,193.49,255,255,255,1,3.1],[236.63,262.24,129,99,131,1,2.32],[123.93,127.0,110,73,118,0,2.24],[103.64,196.87,237,191,239,0,3.0],[210.71,213.78,110,76,116,1,2.23],[193.8,211.52,80,71,81,1,2.01],[260.29,255.48,50,0,58,0,1.86],[197.18,149.54,46,35,51,0,1.82],[235.5,261.11,83,44,86,1,2.04],[216.34,220.54,166,110,167,1,2.55],[200.56,203.63,53,18,59,1,1.87],[241.13,229.56,66,32,60,1,1.91],[121.67,137.14,181,156,187,0,2.67],[217.47,192.37,87,63,88,1,2.05],[143.09,123.62,255,255,255,0,3.1],[218.6,238.57,255,255,255,1,3.1],[201.69,200.25,95,62,98,1,2.11],[175.77,188.98,255,250,255,1,3.1],[215.21,231.81,255,245,255,1,3.1],[139.71,172.08,57,44,58,0,1.86],[182.53,148.41,255,255,255,0,3.1],[242.26,232.94,135,99,138,1,2.37],[167.88,102.21,255,255,255,0,3.1],[225.36,192.37,57,40,59,1,1.87],[182.53,191.24,52,27,58,1,1.86],[192.67,122.49,255,247,255,0,3.1],[169.01,130.38,48,39,48,0,1.8],[234.37,249.84,255,255,255,1,3.1],[234.37,230.68,39,2,50,1,1.81],[183.66,192.37,255,255,255,1,3.1],[207.33,222.79,114,83,119,1,2.25],[216.34,217.16,170,133,181,1,2.64],[225.36,236.32,215,178,223,1,2.9],[176.9,196.87,53,27,65,1,1.91],[247.9,246.46,166,137,165,1,2.54],[211.83,123.62,205,153,217,0,2.86],[217.47,201.38,147,103,159,1,2.5],[139.71,128.13,86,59,93,0,2.08],[246.77,259.98,62,5,60,1,1.89],[221.98,208.14,192,157,198,1,2.74],[153.23,111.22,216,181,228,0,2.93],[219.72,223.92,255,255,255,1,3.1],[214.09,220.54,255,255,255,1,3.1],[209.58,191.24,255,244,255,1,3.1],[179.15,190.11,191,171,199,1,2.75],[251.28,264.49,255,216,255,1,3.1],[143.09,160.81,255,255,255,0,3.1],[203.94,105.59,42,17,53,0,1.83],[110.4,192.37,49,31,54,0,1.84],[229.87,245.33,115,61,126,1,2.29],[189.29,195.75,84,26,89,1,2.06],[250.15,132.63,181,150,189,0,2.69],[279.45,263.37,67,23,79,0,2.0],[243.39,102.21,172,110,177,0,2.61],[208.45,210.4,135,110,143,1,2.4],[295.23,276.89,125,99,130,0,2.32],[205.07,207.02,255,255,255,1,3.1],[197.18,211.52,178,138,187,1,2.67],[224.23,223.92,124,91,127,1,2.3],[260.29,258.86,248,192,247,0,3.06],[191.55,110.1,119,103,123,0,2.27],[179.15,191.24,225,200,236,1,2.98],[188.17,196.87,48,13,54,1,1.84],[265.93,138.27,37,16,48,0,1.8],[131.82,211.52,52,39,53,0,1.83],[256.91,257.73,111,60,106,1,2.2],[251.28,263.37,74,26,83,1,2.02],[192.67,199.13,119,96,137,1,2.36],[238.88,250.97,210,137,230,1,2.94],[233.25,230.68,255,250,255,1,3.1],[154.36,157.43,255,255,255,0,3.1],[246.77,266.75,72,32,70,1,1.95],[211.83,213.78,94,59,98,1,2.11],[176.9,112.35,110,79,117,0,2.23],[218.6,228.43,99,39,88,1,2.12],[268.18,293.79,182,146,181,0,2.64],[187.04,244.21,63,60,64,1,1.9],[79.98,164.19,66,39,76,0,1.98],[197.18,216.03,119,85,119,1,2.25],[251.28,165.32,255,255,255,0,3.1],[197.18,112.35,200,186,202,0,2.77],[196.06,200.25,142,123,159,1,2.5],[197.18,201.38,255,224,255,1,3.1],[228.74,234.06,181,123,176,1,2.64],[162.25,112.35,252,215,255,0,3.1],[240.01,263.37,121,87,126,1,2.29],[262.55,116.86,127,76,137,0,2.36],[243.39,237.44,47,5,48,1,1.8],[102.52,148.41,177,127,177,0,2.61],[221.98,230.68,188,139,183,1,2.68],[233.25,211.52,83,48,87,1,2.05],[243.39,254.35,61,4,72,1,1.95],[226.48,234.06,151,97,144,1,2.45],[114.91,142.78,255,255,255,0,3.1],[253.53,265.62,131,91,133,1,2.33],[261.42,122.49,69,37,64,0,1.93],[234.37,213.78,136,100,139,1,2.37],[252.4,161.94,121,100,132,0,2.33],[273.82,257.73,107,90,109,0,2.18],[214.09,195.75,239,188,249,1,3.06],[144.21,158.56,255,234,255,0,3.1],[201.69,212.65,67,32,69,1,1.93],[179.15,106.71,134,106,141,0,2.38],[205.07,201.38,48,30,53,1,1.83],[162.25,116.86,172,138,178,0,2.62],[268.18,122.49,128,84,136,0,2.35],[157.74,239.7,48,24,51,0,1.82],[270.44,259.98,43,0,53,0,1.83],[173.52,193.49,52,30,60,1,1.88],[253.53,266.75,255,255,255,1,3.1],[234.37,111.22,255,255,255,0,3.1],[220.85,231.81,29,0,48,1,1.8],[228.74,245.33,219,175,231,1,2.95],[172.39,116.86,241,205,244,0,3.03],[279.45,147.29,142,117,150,0,2.44],[227.61,250.97,189,156,192,1,2.7],[193.8,201.38,108,91,119,1,2.25],[179.15,182.22,63,39,64,1,1.9],[197.18,200.25,87,59,104,1,2.15],[205.07,202.51,255,255,255,1,3.1],[252.4,152.92,247,223,248,0,3.06],[172.39,107.84,192,148,204,0,2.78],[206.2,196.87,187,154,189,1,2.69],[192.67,205.89,54,19,64,1,1.9],[291.85,274.63,61,28,58,0,1.88],[180.28,182.22,208,182,208,1,2.81],[236.63,219.41,255,228,255,1,3.1],[229.87,200.25,170,145,176,1,2.6],[197.18,210.4,231,187,240,1,3.01],[227.61,123.62,255,218,255,0,3.1],[199.44,200.25,99,80,98,1,2.12],[194.93,191.24,52,34,58,1,1.86],[254.66,250.97,205,156,219,1,2.87],[256.91,255.48,89,33,80,1,2.06],[143.09,219.41,63,38,71,0,1.95],[206.2,219.41,155,120,159,1,2.5],[198.31,198.0,106,70,115,1,2.22],[158.87,98.83,144,84,151,0,2.45],[261.42,280.27,114,88,115,1,2.22],[234.37,234.06,255,239,255,1,3.1],[236.63,221.67,183,144,186,1,2.67],[240.01,107.84,230,189,227,0,2.94],[232.12,247.59,255,255,255,1,3.1],[210.71,218.29,166,115,176,1,2.6],[229.87,237.44,255,255,255,1,3.1],[245.64,102.21,243,202,251,0,3.07],[218.6,203.63,152,105,156,1,2.48],[171.26,99.95,170,166,179,0,2.62],[220.85,97.7,112,80,120,0,2.25],[207.33,209.27,136,102,132,1,2.35],[219.72,204.76,255,255,255,1,3.1],[242.26,246.46,93,67,94,1,2.09],[148.72,182.22,250,236,252,0,3.08],[128.44,121.37,182,148,200,0,2.75],[282.83,265.62,36,0,48,0,1.8],[214.09,222.79,115,55,124,1,2.28],[215.21,217.16,255,247,255,1,3.1],[208.45,191.24,105,49,109,1,2.18],[216.34,125.87,105,68,116,0,2.23],[271.56,258.86,106,73,109,0,2.18],[183.66,117.98,248,197,255,0,3.1],[216.34,201.38,193,144,199,1,2.75],[269.31,261.11,71,30,77,0,1.98],[224.23,201.38,61,27,66,1,1.91],[201.69,194.62,255,255,255,1,3.1],[216.34,241.95,202,167,196,1,2.77],[128.44,134.89,242,227,246,0,3.04],[238.88,155.17,46,27,49,0,1.81],[116.04,133.76,203,168,212,0,2.83],[226.48,97.7,108,71,118,0,2.24],[200.56,216.03,88,31,96,1,2.1],[234.37,210.4,255,255,255,1,3.1],[217.47,234.06,52,19,55,1,1.85],[250.15,154.05,62,47,69,0,1.93],[262.55,281.4,116,77,115,1,2.23],[250.15,165.32,255,255,255,0,3.1],[175.77,187.86,48,42,45,1,1.8],[235.5,227.3,52,12,54,1,1.84],[229.87,201.38,255,255,255,1,3.1],[209.58,200.25,76,39,84,1,2.03],[227.61,102.21,255,255,255,0,3.1],[101.39,191.24,249,216,252,0,3.08],[208.45,119.11,65,26,66,0,1.91],[221.98,223.92,121,82,124,1,2.28],[238.88,157.43,107,94,108,0,2.18],[205.07,222.79,82,68,90,1,2.06],[169.01,113.48,255,255,255,0,3.1],[205.07,177.71,185,174,195,0,2.72],[211.83,217.16,255,182,255,1,3.1],[208.45,226.17,60,42,65,1,1.91],[176.9,226.17,65,47,61,0,1.91],[230.99,216.03,202,176,220,1,2.88],[203.94,196.87,47,22,55,1,1.85],[210.71,123.62,63,29,65,0,1.91],[220.85,228.43,190,175,198,1,2.74],[134.07,123.62,82,52,81,0,2.01],[215.21,220.54,129,61,138,1,2.37],[241.13,106.71,56,22,51,0,1.85],[144.21,110.1,95,59,104,0,2.15],[236.63,112.35,62,39,75,0,1.97],[153.23,227.3,177,138,180,0,2.63],[199.44,198.0,116,74,121,1,2.26],[241.13,257.73,49,15,59,1,1.87],[242.26,247.59,255,255,255,1,3.1],[258.04,275.76,255,251,255,1,3.1],[152.1,116.86,48,38,53,0,1.83],[228.74,210.4,255,220,255,1,3.1],[210.71,192.37,101,74,102,1,2.14],[226.48,243.08,237,206,242,1,3.02],[219.72,220.54,46,0,49,1,1.81],[247.9,262.24,255,245,255,1,3.1],[176.9,115.73,141,110,149,0,2.43],[132.94,210.4,255,255,255,0,3.1],[144.21,157.43,255,255,255,0,3.1],[198.31,202.51,255,255,255,1,3.1],[260.29,132.63,163,132,170,0,2.57],[236.63,249.84,100,66,105,1,2.16],[209.58,222.79,152,105,156,1,2.48],[162.25,101.08,255,255,255,0,3.1],[232.12,227.3,202,166,203,1,2.77],[290.72,269.0,218,199,221,0,2.89],[217.47,218.29,41,12,55,1,1.85],[157.74,227.3,98,71,108,0,2.18],[215.21,219.41,56,14,70,1,1.94],[227.61,198.0,255,238,255,1,3.1],[144.21,124.75,220,198,233,0,2.96],[243.39,265.62,66,40,68,1,1.93],[253.53,122.49,90,62,100,0,2.13],[245.64,247.59,42,0,55,1,1.85],[258.04,132.63,255,255,255,0,3.1],[218.6,246.46,115,87,107,1,2.22],[212.96,228.43,255,198,255,1,3.1],[188.17,194.62,255,221,255,1,3.1],[166.75,112.35,168,143,176,0,2.6],[219.72,225.05,135,98,143,1,2.4],[243.39,151.79,59,49,69,0,1.93],[235.5,255.48,255,255,255,1,3.1],[101.39,190.11,68,41,72,0,1.95],[217.47,193.49,255,255,255,1,3.1],[228.74,222.79,255,255,255,1,3.1],[215.21,199.13,156,120,165,1,2.54],[242.26,263.37,237,188,243,1,3.02],[212.96,225.05,48,0,58,1,1.86],[178.02,196.87,125,87,143,1,2.4],[192.67,121.37,254,205,255,0,3.1],[245.64,243.08,213,185,224,1,2.91],[162.25,99.95,64,20,71,0,1.95],[189.29,111.22,188,169,192,0,2.7],[125.06,132.63,189,143,192,0,2.7],[235.5,96.57,237,181,240,0,3.01],[138.58,165.32,253,238,251,0,3.09],[208.45,220.54,236,187,232,1,2.98],[230.99,201.38,113,73,115,1,2.22],[203.94,225.05,53,17,54,1,1.84],[193.8,207.02,255,255,255,1,3.1],[153.23,229.56,76,41,85,0,2.03],[256.91,259.98,87,51,86,1,2.05],[207.33,210.4,255,255,255,1,3.1],[247.9,254.35,200,158,216,1,2.86],[139.71,168.7,255,255,255,0,3.1],[256.91,267.87,114,87,125,1,2.28],[259.17,275.76,255,255,255,1,3.1],[202.82,200.25,255,221,255,1,3.1],[147.6,170.95,255,255,255,0,3.1],[218.6,236.32,171,96,171,1,2.57],[209.58,214.9,255,255,255,1,3.1],[203.94,204.76,74,43,81,1,2.01],[229.87,246.46,81,27,91,1,2.07],[259.17,274.63,255,212,255,1,3.1],[158.87,102.21,215,153,215,0,2.85],[229.87,240.83,126,73,127,1,2.3],[215.21,232.94,255,255,255,1,3.1],[221.98,188.98,169,138,174,1,2.59],[163.37,103.33,255,226,255,0,3.1],[253.53,252.1,207,145,212,1,2.83],[247.9,173.21,255,255,255,0,3.1],[145.34,116.86,125,73,132,0,2.33],[244.52,238.57,255,255,255,1,3.1],[258.04,138.27,71,32,70,0,1.95],[128.44,210.4,75,49,80,0,2.0],[154.36,116.86,255,255,255,0,3.1],[260.29,129.25,40,24,54,0,1.84],[136.33,165.32,255,255,255,0,3.1],[220.85,241.95,255,255,255,1,3.1],[203.94,205.89,255,255,255,1,3.1],[250.15,252.1,132,69,157,1,2.49],[129.56,121.37,255,249,255,0,3.1],[255.79,264.49,255,255,255,1,3.1],[191.55,113.48,120,107,123,0,2.27],[144.21,226.17,192,151,200,0,2.75],[242.26,241.95,253,217,255,1,3.1],[137.45,111.22,93,73,98,0,2.11],[141.96,122.49,144,95,161,0,2.51],[232.12,232.94,65,12,77,1,1.98],[132.94,216.03,255,240,255,0,3.1],[218.6,205.89,111,76,113,1,2.21],[210.71,152.92,255,251,255,0,3.1],[210.71,110.1,104,72,121,0,2.26],[148.72,229.56,137,109,132,0,2.36],[228.74,246.46,61,21,67,1,1.92],[255.79,205.89,91,83,102,0,2.14],[203.94,210.4,68,40,78,1,1.99],[262.55,256.6,193,131,198,0,2.74],[209.58,217.16,136,110,141,1,2.38],[214.09,232.94,125,98,132,1,2.33],[207.33,122.49,136,100,139,0,2.37],[236.63,252.1,196,159,204,1,2.78],[220.85,198.0,152,113,167,1,2.55],[251.28,173.21,140,130,141,0,2.38],[216.34,108.97,255,255,255,0,3.1],[237.75,219.41,77,26,69,1,1.98],[233.25,258.86,162,134,169,1,2.56],[208.45,212.65,57,32,67,1,1.92],[225.36,96.57,88,68,97,0,2.11],[192.67,211.52,58,51,59,1,1.87],[215.21,191.24,176,141,182,1,2.64],[162.25,143.9,53,38,53,0,1.83],[203.94,226.17,153,123,155,1,2.47],[214.09,184.48,48,29,47,1,1.8],[176.9,97.7,210,181,209,0,2.82],[202.82,132.63,192,154,185,0,2.7],[256.91,152.92,101,84,103,0,2.15],[247.9,112.35,179,148,187,0,2.67],[237.75,253.22,194,160,199,1,2.75],[214.09,217.16,170,112,176,1,2.6],[237.75,240.83,255,255,255,1,3.1],[205.07,187.86,104,82,117,1,2.23],[205.07,203.63,221,177,228,1,2.93],[246.77,167.57,255,255,255,0,3.1],[216.34,200.25,255,250,255,1,3.1],[191.55,205.89,72,35,91,1,2.07],[201.69,223.92,64,46,70,1,1.94],[109.28,143.9,160,108,174,0,2.59],[178.02,195.75,216,176,227,1,2.92],[139.71,211.52,100,85,108,0,2.18],[219.72,198.0,164,139,175,1,2.6],[226.48,247.59,255,255,255,1,3.1],[225.36,252.1,78,39,77,1,1.99],[212.96,106.71,255,245,255,0,3.1],[176.9,195.75,80,55,88,1,2.05],[244.52,258.86,36,0,48,1,1.8],[252.4,256.6,255,255,255,1,3.1],[208.45,184.48,70,53,70,1,1.94],[190.42,195.75,154,129,160,1,2.5],[201.69,115.73,52,38,57,0,1.86],[236.63,256.6,163,129,165,1,2.54],[208.45,207.02,255,255,255,1,3.1],[274.94,262.24,255,255,255,0,3.1],[230.99,253.22,221,192,224,1,2.91],[246.77,261.11,197,147,197,1,2.74],[278.33,261.11,104,63,110,0,2.19],[181.4,106.71,52,34,58,0,1.86],[238.88,258.86,255,241,255,1,3.1],[223.1,114.6,101,70,108,0,2.18],[255.79,250.97,63,29,73,1,1.96],[226.48,254.35,238,202,242,1,3.02],[192.67,239.7,73,63,74,1,1.96],[147.6,183.35,255,255,255,0,3.1],[249.02,262.24,76,41,85,1,2.03],[191.55,195.75,160,141,162,1,2.52],[254.66,269.0,255,218,255,1,3.1],[247.9,253.22,60,12,70,1,1.94],[198.31,129.25,51,29,43,0,1.82],[216.34,221.67,62,3,74,1,1.96],[138.58,125.87,130,99,135,0,2.35],[114.91,138.27,53,24,78,0,1.99],[267.06,284.78,127,100,135,0,2.35],[253.53,262.24,233,198,232,1,2.96],[227.61,216.03,36,12,61,1,1.88],[214.09,196.87,142,98,154,1,2.47],[229.87,247.59,138,84,146,1,2.42],[247.9,265.62,52,24,59,1,1.87],[236.63,234.06,54,30,53,1,1.84],[267.06,259.98,161,117,168,0,2.55],[242.26,159.68,255,244,255,0,3.1],[209.58,209.27,86,59,95,1,2.1],[153.23,148.41,180,161,179,0,2.63],[218.6,217.16,154,126,171,1,2.57],[228.74,211.52,53,18,59,1,1.87],[138.58,138.27,255,234,255,0,3.1],[252.4,262.24,234,162,220,1,2.97],[240.01,244.21,255,255,255,1,3.1],[147.6,221.67,82,45,93,0,2.08],[152.1,163.06,68,57,77,0,1.98],[228.74,223.92,66,24,67,1,1.92],[219.72,245.33,59,34,57,1,1.87],[167.88,151.79,186,179,189,0,2.69],[232.12,231.81,255,200,255,1,3.1],[147.6,185.6,255,255,255,0,3.1],[238.88,239.7,70,21,66,1,1.94],[242.26,231.81,109,83,110,1,2.19],[190.42,202.51,60,8,77,1,1.98],[220.85,239.7,50,13,61,1,1.88],[229.87,212.65,76,50,77,1,1.98],[200.56,184.48,145,129,159,1,2.5],[144.21,115.73,130,86,139,0,2.37],[175.77,230.68,255,255,255,0,3.1],[240.01,257.73,255,234,255,1,3.1],[210.71,203.63,44,7,55,1,1.85],[263.67,282.52,255,255,255,0,3.1],[187.04,239.7,164,127,169,1,2.56],[232.12,222.79,144,105,147,1,2.42],[244.52,254.35,44,0,51,1,1.82],[143.09,216.03,73,58,80,0,2.0],[192.67,154.05,255,255,255,0,3.1],[243.39,259.98,255,255,255,1,3.1],[218.6,229.56,255,255,255,1,3.1],[172.39,111.22,232,175,240,0,3.01],[218.6,98.83,202,177,210,0,2.82],[246.77,263.37,255,255,255,1,3.1],[190.42,201.38,63,28,69,1,1.93],[176.9,187.86,51,45,46,1,1.82],[237.75,235.19,189,136,195,1,2.72],[227.61,214.9,46,26,71,1,1.95],[262.55,280.27,66,16,68,1,1.93],[223.1,239.7,118,55,126,1,2.29],[223.1,232.94,110,60,129,1,2.31],[147.6,159.68,255,255,255,0,3.1],[218.6,147.29,106,95,110,0,2.19],[246.77,175.46,255,255,255,0,3.1],[193.8,194.62,169,148,180,1,2.63],[229.87,249.84,157,106,166,1,2.54],[242.26,248.71,255,255,255,1,3.1],[247.9,261.11,116,76,122,1,2.27],[258.04,274.63,172,137,171,1,2.58],[226.48,96.57,255,255,255,0,3.1],[184.79,192.37,203,179,205,1,2.79],[221.98,114.6,236,177,250,0,3.07],[230.99,225.05,117,66,122,1,2.27],[120.55,205.89,255,255,255,0,3.1],[201.69,183.35,42,34,48,1,1.8],[201.69,213.78,255,255,255,1,3.1],[238.88,235.19,249,210,252,1,3.08],[235.5,256.6,255,255,255,1,3.1],[210.71,223.92,57,6,62,1,1.89],[215.21,228.43,48,0,46,1,1.8],[249.02,253.22,100,58,114,1,2.22],[247.9,102.21,177,135,177,0,2.61],[247.9,249.84,66,29,71,1,1.95],[235.5,238.57,211,170,213,1,2.84],[181.4,201.38,193,134,207,1,2.8],[245.64,241.95,219,187,231,1,2.95],[183.66,116.86,255,215,255,0,3.1],[218.6,212.65,48,23,59,1,1.87],[208.45,108.97,255,255,255,0,3.1],[241.13,232.94,254,229,255,1,3.1],[214.09,235.19,68,37,75,1,1.97],[190.42,205.89,165,124,163,1,2.54],[146.47,160.81,255,234,255,0,3.1],[202.82,193.49,44,19,50,1,1.81],[216.34,218.29,39,0,48,1,1.8],[147.6,134.89,59,34,65,0,1.91],[233.25,243.08,255,232,255,1,3.1],[196.06,198.0,116,89,124,1,2.28],[224.23,192.37,76,60,82,1,2.01],[109.28,138.27,189,107,194,0,2.72],[219.72,231.81,127,99,144,1,2.4],[258.04,267.87,255,255,255,1,3.1],[221.98,228.43,90,77,91,1,2.07],[209.58,202.51,173,143,175,1,2.6],[217.47,227.3,255,235,255,1,3.1],[203.94,111.22,90,66,92,0,2.08],[205.07,212.65,255,246,255,1,3.1],[96.88,190.11,130,109,141,0,2.38],[244.52,252.1,214,156,222,1,2.89],[194.93,208.14,146,115,153,1,2.46],[249.02,169.83,147,130,149,0,2.43],[176.9,244.21,151,128,149,0,2.45],[281.71,167.57,90,85,98,0,2.11],[132.94,217.16,85,61,87,0,2.05],[210.71,227.3,182,111,189,1,2.69],[112.66,139.4,54,29,52,0,1.84],[251.28,252.1,165,105,177,1,2.61],[245.64,246.46,237,204,237,1,2.99],[249.02,107.84,255,255,255,0,3.1],[201.69,107.84,255,255,255,0,3.1],[234.37,259.98,255,255,255,1,3.1],[218.6,214.9,117,83,124,1,2.28],[218.6,245.33,54,22,47,1,1.84],[240.01,236.32,59,23,60,1,1.88],[237.75,218.29,110,70,102,1,2.19],[269.31,187.86,48,31,45,0,1.8],[189.29,113.48,47,26,58,0,1.86],[237.75,243.08,55,5,66,1,1.91],[208.45,110.1,231,218,229,0,2.95],[207.33,202.51,67,32,66,1,1.92],[235.5,222.79,75,48,82,1,2.01],[219.72,103.33,255,255,255,0,3.1],[211.83,218.29,141,72,156,1,2.48],[249.02,246.46,255,255,255,1,3.1],[92.37,186.73,255,222,255,0,3.1],[259.17,115.73,153,112,159,0,2.5],[265.93,127.0,127,73,138,0,2.37],[206.2,211.52,255,255,255,1,3.1],[209.58,207.02,73,57,84,1,2.03],[232.12,219.41,221,170,226,1,2.92],[236.63,237.44,186,146,188,1,2.68],[254.66,107.84,104,51,105,0,2.16],[221.98,102.21,255,255,255,0,3.1],[176.9,234.06,90,63,91,0,2.07],[237.75,225.05,148,112,149,1,2.43],[215.21,190.11,192,155,197,1,2.74],[211.83,119.11,53,21,46,0,1.83],[197.18,196.87,114,80,114,1,2.22],[163.37,148.41,218,205,219,0,2.87],[263.67,281.4,183,144,186,0,2.67],[146.47,163.06,127,96,136,0,2.35],[241.13,245.33,47,6,57,1,1.86],[252.4,263.37,99,40,99,1,2.12],[176.9,238.57,221,179,221,0,2.89],[237.75,244.21,75,44,80,1,2.0],[278.33,262.24,66,20,71,0,1.95],[193.8,200.25,255,255,255,1,3.1],[130.69,138.27,172,138,178,0,2.62],[241.13,253.22,255,255,255,1,3.1],[207.33,220.54,83,48,84,1,2.03],[260.29,122.49,51,21,53,0,1.83],[273.82,149.54,65,46,66,0,1.91],[246.77,247.59,186,142,195,1,2.72],[277.2,261.11,136,95,142,0,2.39],[258.04,253.22,56,4,57,0,1.86],[189.29,106.71,255,255,255,0,3.1],[207.33,105.59,48,15,48,0,1.8],[148.72,183.35,123,110,124,0,2.28],[244.52,250.97,148,89,166,1,2.54],[211.83,221.67,104,71,101,1,2.15],[243.39,159.68,255,255,255,0,3.1],[153.23,231.81,65,39,70,0,1.94],[258.04,121.37,234,202,241,0,3.01],[270.44,262.24,248,217,253,0,3.09],[144.21,225.05,176,121,169,0,2.6],[226.48,255.48,208,174,210,1,2.82],[148.72,119.11,123,72,132,0,2.33],[178.02,105.59,100,63,105,0,2.16],[220.85,220.54,255,239,255,1,3.1],[221.98,96.57,234,212,242,0,3.02],[148.72,103.33,43,5,56,0,1.85],[203.94,186.73,255,255,255,1,3.1],[218.6,216.03,255,243,255,1,3.1],[218.6,204.76,178,143,180,1,2.63],[273.82,128.13,158,134,160,0,2.5],[254.66,266.75,59,28,66,1,1.91],[130.69,134.89,232,205,239,0,3.0],[273.82,259.98,213,172,221,0,2.89],[150.98,156.3,158,144,165,0,2.54],[230.99,256.6,88,51,93,1,2.08],[208.45,200.25,255,255,255,1,3.1],[143.09,110.1,43,2,49,0,1.81],[224.23,228.43,247,211,255,1,3.1],[144.21,165.32,255,255,255,0,3.1],[233.25,229.56,88,54,98,1,2.11],[250.15,166.44,58,24,60,0,1.88],[228.74,243.08,103,50,119,1,2.25],[223.1,209.27,255,255,255,1,3.1],[230.99,217.16,214,200,219,1,2.87],[251.28,168.7,255,255,255,0,3.1],[172.39,103.33,255,255,255,0,3.1],[105.9,145.03,51,27,52,0,1.83],[216.34,212.65,255,255,255,1,3.1],[217.47,230.68,202,168,221,1,2.89],[244.52,256.6,81,25,82,1,2.01],[208.45,216.03,255,243,255,1,3.1],[220.85,235.19,255,212,255,1,3.1],[188.17,193.49,57,44,54,1,1.86],[251.28,170.95,90,73,90,0,2.06],[187.04,201.38,254,193,255,1,3.1],[243.39,248.71,255,245,255,1,3.1],[196.06,182.22,131,107,130,1,2.32],[223.1,237.44,255,255,255,1,3.1],[206.2,202.51,255,255,255,1,3.1],[230.99,248.71,186,140,200,1,2.75],[144.21,163.06,242,223,254,0,3.09],[134.07,216.03,255,235,255,0,3.1],[215.21,209.27,255,250,255,1,3.1],[176.9,121.37,241,197,250,0,3.07],[234.37,211.52,145,104,145,1,2.41],[167.88,127.0,255,255,255,0,3.1],[249.02,161.94,66,37,85,0,2.03],[184.79,105.59,255,255,255,0,3.1],[190.42,203.63,151,101,162,1,2.52],[218.6,154.05,194,183,198,0,2.74],[246.77,257.73,238,186,252,1,3.08],[230.99,210.4,81,49,63,1,2.01],[251.28,257.73,167,131,172,1,2.58],[198.31,214.9,85,55,87,1,2.05],[226.48,212.65,235,212,248,1,3.06],[166.75,191.24,54,45,54,1,1.84],[219.72,217.16,231,202,245,1,3.04],[143.09,164.19,161,146,165,0,2.54],[134.07,116.86,255,177,255,0,3.1],[221.98,211.52,50,16,44,1,1.81],[215.21,200.25,206,164,220,1,2.88],[203.94,113.48,255,250,255,0,3.1],[226.48,207.02,138,106,155,1,2.47],[201.69,103.33,70,52,76,0,1.98],[157.74,226.17,255,252,255,0,3.1],[298.61,283.65,113,85,120,0,2.25],[251.28,265.62,117,61,105,1,2.23],[238.88,254.35,54,29,65,1,1.91],[243.39,256.6,253,205,250,1,3.09],[247.9,152.92,255,255,255,0,3.1],[215.21,218.29,61,14,68,1,1.93],[148.72,107.84,255,235,255,0,3.1],[240.01,255.48,173,144,170,1,2.59],[172.39,187.86,217,177,228,1,2.93],[229.87,250.97,247,195,255,1,3.1],[229.87,152.92,47,40,48,0,1.8],[225.36,210.4,89,49,87,1,2.06],[201.69,138.27,81,68,82,0,2.01],[273.82,142.78,255,211,255,0,3.1],[183.66,193.49,255,250,255,1,3.1],[224.23,232.94,39,0,58,1,1.86],[152.1,161.94,255,255,255,0,3.1],[148.72,221.67,70,39,77,0,1.98],[228.74,237.44,231,200,239,1,3.0],[147.6,152.92,255,255,255,0,3.1],[224.23,213.78,156,123,159,1,2.5],[236.63,254.35,137,90,142,1,2.39],[247.9,149.54,129,101,136,0,2.35],[230.99,207.02,70,51,82,1,2.01],[224.23,235.19,255,251,255,1,3.1],[143.09,108.97,136,88,145,0,2.41],[189.29,187.86,93,65,107,1,2.17],[232.12,106.71,244,202,246,0,3.04],[183.66,187.86,104,91,107,1,2.17],[194.93,205.89,189,149,200,1,2.75],[188.17,195.75,255,236,255,1,3.1],[290.72,270.13,255,255,255,0,3.1],[247.9,248.71,120,87,122,1,2.27],[200.56,194.62,71,40,80,1,2.0],[249.02,267.87,198,150,196,1,2.74],[199.44,192.37,154,111,167,1,2.55],[209.58,225.05,192,133,194,1,2.72],[226.48,218.29,251,223,255,1,3.1],[253.53,116.86,255,255,255,0,3.1],[218.6,218.29,36,0,51,1,1.82],[300.87,290.41,113,103,114,0,2.22],[182.53,194.62,62,40,81,1,2.01],[237.75,221.67,246,204,246,1,3.04],[143.09,173.21,255,255,255,0,3.1],[175.77,231.81,55,33,54,0,1.85],[219.72,196.87,255,246,255,1,3.1],[259.17,125.87,255,255,255,0,3.1],[236.63,248.71,243,199,255,1,3.1],[238.88,222.79,62,37,66,1,1.91],[217.47,236.32,255,234,255,1,3.1],[233.25,250.97,246,203,255,1,3.1],[143.09,112.35,74,48,92,0,2.08],[230.99,254.35,152,128,153,1,2.46],[173.52,199.13,91,84,90,1,2.07],[152.1,157.43,255,255,255,0,3.1],[243.39,258.86,57,29,64,1,1.9],[104.77,154.05,51,36,59,0,1.87],[244.52,253.22,149,89,158,1,2.49],[154.36,112.35,255,255,255,0,3.1],[259.17,267.87,149,130,153,1,2.46],[158.87,117.98,224,189,228,0,2.93],[264.8,257.73,228,175,234,0,2.97],[221.98,236.32,90,36,104,1,2.15],[199.44,201.38,255,249,255,1,3.1],[229.87,243.08,48,0,61,1,1.88],[236.63,103.33,174,139,183,0,2.65],[281.71,262.24,244,210,250,0,3.07],[172.39,186.73,248,206,248,1,3.06],[216.34,223.92,203,167,206,1,2.79],[251.28,270.13,255,255,255,1,3.1],[202.82,194.62,174,141,186,1,2.67],[245.64,239.7,96,71,104,1,2.15],[109.28,198.0,114,90,116,0,2.23],[249.02,167.57,63,44,78,0,1.99],[219.72,216.03,255,255,255,1,3.1],[264.8,280.27,72,33,74,0,1.96],[235.5,228.43,177,138,180,1,2.63],[216.34,103.33,120,98,135,0,2.35],[234.37,223.92,59,6,57,1,1.87],[227.61,232.94,74,39,78,1,1.99],[228.74,204.76,59,40,58,1,1.87],[206.2,108.97,255,255,255,0,3.1],[238.88,249.84,172,108,186,1,2.67],[202.82,115.73,112,84,119,0,2.25],[247.9,107.84,210,173,218,0,2.87],[233.25,252.1,66,30,78,1,1.99],[254.66,253.22,83,41,84,1,2.03],[169.01,115.73,255,255,255,0,3.1],[199.44,210.4,69,28,75,1,1.97],[225.36,245.33,66,30,83,1,2.02],[188.17,190.11,188,150,201,1,2.76],[259.17,112.35,236,195,244,0,3.03],[150.98,157.43,255,255,255,0,3.1],[210.71,208.14,49,24,58,1,1.86],[219.72,101.08,247,238,248,0,3.06],[226.48,201.38,63,35,70,1,1.94],[247.9,175.46,54,45,56,0,1.85],[247.9,267.87,255,243,255,1,3.1],[243.39,117.98,255,255,255,0,3.1],[217.47,185.6,154,128,155,1,2.47],[92.37,158.56,116,83,116,0,2.23],[200.56,208.14,62,64,70,1,1.94],[215.21,108.97,70,48,83,0,2.02],[240.01,253.22,53,35,59,1,1.87],[245.64,248.71,124,79,131,1,2.32],[158.87,122.49,70,62,76,0,1.98],[246.77,241.95,255,255,255,1,3.1],[210.71,186.73,232,190,233,1,2.96],[217.47,212.65,255,223,255,1,3.1],[103.64,195.75,231,192,232,0,2.96],[188.17,191.24,33,11,48,1,1.8],[237.75,232.94,229,178,234,1,2.97],[191.55,186.73,156,120,161,1,2.51],[225.36,248.71,181,152,179,1,2.64],[244.52,239.7,255,255,255,1,3.1],[247.9,258.86,66,15,73,1,1.96],[197.18,203.63,247,253,255,1,3.1],[193.8,111.22,137,110,147,0,2.42],[223.1,222.79,145,111,155,1,2.47],[262.55,259.98,158,117,164,0,2.53],[245.64,106.71,60,34,65,0,1.91],[200.56,108.97,255,231,255,0,3.1],[233.25,223.92,54,18,58,1,1.86],[226.48,198.0,105,79,105,1,2.16],[270.44,133.76,255,255,255,0,3.1],[247.9,157.43,226,211,230,0,2.94],[229.87,222.79,255,255,255,1,3.1],[211.83,194.62,134,83,128,1,2.34],[224.23,238.57,106,38,116,1,2.23],[128.44,122.49,197,143,220,0,2.88],[98.01,191.24,57,40,66,0,1.91],[201.69,214.9,255,208,255,1,3.1],[228.74,123.62,77,44,77,0,1.98],[130.69,127.0,147,106,157,0,2.49],[153.23,230.68,255,243,255,0,3.1],[219.72,97.7,46,15,53,0,1.83],[223.1,241.95,44,0,63,1,1.9],[245.64,245.33,255,228,255,1,3.1],[233.25,218.29,150,93,156,1,2.48],[153.23,112.35,214,179,220,0,2.88],[230.99,96.57,255,244,255,0,3.1],[144.21,156.3,255,247,255,0,3.1],[192.67,200.25,86,73,87,1,2.05],[224.23,193.49,255,246,255,1,3.1],[146.47,159.68,70,44,75,0,1.97],[212.96,205.89,185,152,188,1,2.68],[214.09,231.81,132,91,138,1,2.37],[250.15,246.46,113,87,116,1,2.23],[203.94,209.27,255,243,255,1,3.1],[214.09,221.67,255,224,255,1,3.1],[274.94,138.27,44,0,51,0,1.82],[223.1,98.83,46,21,52,0,1.83],[162.25,216.03,161,100,175,0,2.6],[251.28,248.71,255,255,255,1,3.1],[232.12,217.16,237,201,236,1,2.99],[230.99,213.78,146,127,161,1,2.51],[109.28,201.38,255,255,255,0,3.1],[226.48,208.14,255,222,255,1,3.1],[208.45,208.14,77,57,86,1,2.04],[153.23,110.1,56,19,65,0,1.91],[280.58,262.24,148,107,154,0,2.47],[243.39,236.32,108,82,120,1,2.25],[241.13,248.71,161,127,167,1,2.55],[240.01,259.98,187,152,192,1,2.7],[221.98,209.27,255,220,249,1,3.1],[263.67,121.37,128,93,130,0,2.32],[254.66,256.6,62,12,65,1,1.91],[161.12,229.56,103,89,112,0,2.2],[179.15,122.49,83,32,90,0,2.06],[221.98,220.54,255,255,255,1,3.1],[202.82,209.27,255,252,255,1,3.1],[254.66,205.89,51,42,57,0,1.86],[208.45,190.11,122,70,126,1,2.29],[230.99,200.25,58,33,55,1,1.86],[240.01,258.86,255,255,255,1,3.1],[230.99,202.51,55,21,61,1,1.88],[146.47,166.44,198,162,202,0,2.77],[247.9,247.59,67,33,77,1,1.98],[260.29,272.38,255,255,255,1,3.1],[211.83,186.73,161,128,161,1,2.51],[210.71,127.0,95,51,105,0,2.16],[254.66,273.51,72,39,72,1,1.95],[218.6,202.51,44,0,51,1,1.82],[242.26,239.7,36,15,55,1,1.85],[230.99,257.73,207,176,214,1,2.84],[187.04,151.79,63,49,68,0,1.93],[218.6,149.54,81,64,81,0,2.01],[229.87,257.73,255,255,255,1,3.1],[128.44,129.25,52,17,58,0,1.86],[211.83,220.54,137,117,145,1,2.41],[169.01,111.22,57,28,73,0,1.96],[254.66,270.13,68,12,89,1,2.06],[190.42,191.24,134,100,153,1,2.46],[240.01,106.71,198,165,184,0,2.74],[161.12,239.7,127,88,126,0,2.3],[139.71,216.03,186,159,197,0,2.74],[254.66,159.68,160,141,164,0,2.53],[227.61,249.84,91,51,93,1,2.08],[253.53,256.6,68,15,77,1,1.98],[255.79,265.62,237,212,246,1,3.04],[215.21,201.38,110,79,115,1,2.22],[109.28,142.78,192,147,206,0,2.79],[234.37,254.35,49,5,61,1,1.88],[83.36,157.43,255,199,255,0,3.1],[214.09,191.24,214,165,228,1,2.93],[252.4,266.75,98,60,93,1,2.11],[104.77,148.41,94,60,112,0,2.2],[249.02,252.1,61,9,73,1,1.96],[221.98,205.89,110,68,111,1,2.2],[219.72,214.9,162,135,162,1,2.52],[233.25,205.89,139,82,131,1,2.37],[226.48,237.44,76,23,88,1,2.05],[260.29,279.14,114,90,113,1,2.22],[271.56,143.9,48,22,53,0,1.83],[145.34,165.32,255,255,255,0,3.1],[237.75,248.71,254,220,255,1,3.1],[208.45,204.76,68,43,74,1,1.96],[211.83,235.19,49,23,49,1,1.81],[259.17,129.25,165,143,180,0,2.63],[175.77,235.19,192,155,197,0,2.74],[242.26,234.06,71,18,72,1,1.95],[252.4,254.35,49,0,61,1,1.88],[135.2,160.81,198,184,203,0,2.77],[228.74,219.41,82,43,81,1,2.01],[224.23,209.27,255,255,255,1,3.1],[220.85,190.11,182,148,187,1,2.67],[227.61,219.41,226,188,218,1,2.92],[221.98,235.19,101,49,118,1,2.24],[249.02,249.84,80,45,86,1,2.04],[224.23,236.32,222,164,225,1,2.91],[201.69,199.13,153,116,164,1,2.53],[235.5,259.98,198,142,197,1,2.74],[246.77,252.1,214,172,215,1,2.85],[253.53,249.84,160,111,174,1,2.59],[125.06,129.25,61,26,63,0,1.9],[299.74,290.41,135,125,136,0,2.35],[294.1,275.76,255,255,255,0,3.1],[254.66,257.73,226,180,231,1,2.95],[235.5,254.35,108,76,122,1,2.27],[226.48,152.92,255,255,255,0,3.1],[269.31,297.17,123,106,119,0,2.27],[206.2,213.78,54,19,60,1,1.88],[203.94,207.02,255,255,255,1,3.1],[223.1,246.46,175,146,168,1,2.6],[234.37,113.48,255,255,255,0,3.1],[126.18,122.49,92,44,89,0,2.08],[183.66,194.62,82,63,94,1,2.09],[145.34,168.7,255,245,255,0,3.1],[263.67,262.24,90,63,91,0,2.07],[113.79,141.65,78,61,87,0,2.05],[252.4,265.62,85,29,76,1,2.03],[236.63,241.95,238,186,242,1,3.02],[227.61,217.16,255,255,255,1,3.1],[217.47,200.25,239,199,255,1,3.1],[227.61,248.71,60,21,63,1,1.9],[258.04,259.98,88,55,91,1,2.07],[240.01,225.05,52,27,58,1,1.86],[236.63,239.7,73,22,78,1,1.99],[244.52,255.48,236,173,240,1,3.01],[181.4,192.37,44,0,49,1,1.81],[220.85,196.87,255,246,255,1,3.1],[128.44,117.98,93,44,107,0,2.17],[233.25,114.6,54,34,63,0,1.9],[208.45,211.52,151,132,154,1,2.47],[202.82,186.73,124,95,121,1,2.28],[229.87,225.05,50,13,59,1,1.87],[137.45,129.25,255,255,255,0,3.1],[259.17,273.51,40,6,61,1,1.88],[226.48,214.9,255,241,255,1,3.1],[226.48,219.41,136,113,154,1,2.47],[202.82,204.76,202,178,204,1,2.78],[85.61,182.22,255,255,255,0,3.1],[221.98,249.84,205,172,205,1,2.79],[221.98,191.24,71,52,75,1,1.97],[182.53,200.25,255,238,255,1,3.1],[214.09,229.56,255,217,255,1,3.1],[209.58,210.4,132,106,137,1,2.36],[197.18,202.51,255,255,255,1,3.1],[157.74,238.57,48,35,51,0,1.82],[211.83,211.52,48,17,55,1,1.85],[245.64,255.48,217,173,227,1,2.92],[209.58,235.19,152,134,157,1,2.49],[228.74,221.67,255,255,255,1,3.1],[182.53,193.49,241,207,251,1,3.07],[221.98,240.83,133,93,139,1,2.37],[246.77,256.6,127,77,146,1,2.42],[230.99,214.9,76,40,90,1,2.06],[192.67,149.54,64,47,64,0,1.9],[209.58,213.78,252,221,255,1,3.1],[96.88,152.92,255,255,255,0,3.1],[245.64,182.22,223,210,222,0,2.9],[230.99,221.67,96,39,88,1,2.1],[254.66,267.87,181,145,185,1,2.66],[224.23,239.7,93,22,100,1,2.13],[211.83,105.59,255,255,255,0,3.1],[243.39,246.46,53,30,66,1,1.91],[128.44,132.63,255,255,255,0,3.1],[108.15,201.38,52,39,53,0,1.83],[229.87,241.95,43,0,48,1,1.8],[247.9,255.48,130,91,143,1,2.4],[224.23,226.17,150,104,153,1,2.46],[173.52,143.9,75,72,79,0,2.0],[287.34,152.92,162,131,169,0,2.56],[234.37,236.32,90,39,95,1,2.1],[233.25,261.11,68,49,65,1,1.93],[258.04,276.89,87,62,98,1,2.11],[193.8,216.03,218,199,221,1,2.89],[211.83,101.08,195,172,208,0,2.81],[237.75,250.97,64,15,78,1,1.99],[221.98,227.3,191,152,184,1,2.7],[176.9,185.6,51,41,52,1,1.83],[232.12,230.68,255,255,255,1,3.1],[169.01,125.87,130,89,136,0,2.35],[128.44,216.03,229,202,233,0,2.96],[234.37,232.94,73,46,84,1,2.03],[197.18,204.76,45,39,58,1,1.86],[183.66,107.84,210,172,226,0,2.92],[182.53,201.38,130,86,142,1,2.39],[240.01,231.81,66,46,71,1,1.95],[247.9,160.81,255,255,255,0,3.1],[187.04,195.75,226,183,239,1,3.0],[202.82,119.11,144,118,149,0,2.43],[228.74,236.32,60,26,65,1,1.91],[240.01,238.57,255,229,255,1,3.1],[211.83,116.86,255,218,255,0,3.1],[125.06,121.37,137,89,135,0,2.36],[173.52,99.95,255,255,255,0,3.1],[201.69,208.14,255,255,255,1,3.1],[205.07,205.89,180,154,180,1,2.63],[229.87,214.9,126,87,112,1,2.29],[221.98,200.25,255,240,255,1,3.1],[243.39,238.57,242,198,249,1,3.06],[227.61,221.67,203,163,204,1,2.78],[162.25,236.32,157,126,164,0,2.53],[84.48,157.43,255,211,255,0,3.1],[172.39,112.35,211,162,217,0,2.86],[249.02,263.37,53,16,58,1,1.86],[230.99,227.3,255,255,255,1,3.1],[227.61,220.54,87,32,80,1,2.05],[162.25,111.22,126,90,138,0,2.37],[219.72,234.06,193,127,198,1,2.74],[261.42,279.14,255,255,255,1,3.1],[198.31,211.52,247,192,255,1,3.1],[76.6,163.06,69,52,71,0,1.95],[184.79,182.22,51,31,52,1,1.83],[237.75,222.79,252,221,255,1,3.1],[205.07,198.0,234,209,238,1,2.99],[134.07,211.52,255,232,255,0,3.1],[229.87,202.51,227,188,230,1,2.94],[260.29,270.13,52,18,54,1,1.84],[198.31,115.73,47,17,49,0,1.81],[221.98,226.17,44,9,48,1,1.8],[241.13,235.19,76,54,91,1,2.07],[193.8,113.48,255,255,255,0,3.1],[274.94,263.37,255,251,255,0,3.1],[162.25,220.54,239,191,251,0,3.07],[198.31,200.25,153,118,159,1,2.5],[218.6,194.62,103,73,105,1,2.16],[171.26,202.51,129,112,125,1,2.31],[220.85,203.63,220,171,234,1,2.97],[215.21,223.92,255,255,255,1,3.1],[246.77,248.71,255,255,255,1,3.1],[215.21,212.65,52,8,59,1,1.87],[223.1,235.19,34,0,48,1,1.8],[145.34,107.84,115,69,120,0,2.25],[205.07,210.4,255,255,255,1,3.1],[209.58,220.54,172,126,175,1,2.6],[173.52,148.41,235,222,236,0,2.98],[203.94,208.14,255,255,255,1,3.1],[190.42,196.87,255,255,255,1,3.1],[116.04,204.76,112,88,113,0,2.21],[200.56,192.37,70,44,75,1,1.97],[220.85,219.41,183,132,188,1,2.68],[200.56,202.51,92,67,100,1,2.13],[224.23,210.4,255,255,255,1,3.1],[252.4,269.0,255,228,255,1,3.1],[93.5,157.43,120,89,125,0,2.28],[225.36,208.14,71,32,70,1,1.95],[210.71,182.22,64,55,65,1,1.91],[240.01,228.43,231,193,224,1,2.95],[247.9,263.37,197,157,196,1,2.74],[249.02,259.98,160,132,175,1,2.6],[244.52,249.84,44,0,68,1,1.93],[245.64,238.57,87,68,91,1,2.07],[234.37,258.86,255,255,255,1,3.1],[237.75,247.59,68,51,70,1,1.94],[216.34,214.9,55,6,61,1,1.88],[148.72,176.59,255,255,255,0,3.1],[201.69,195.75,116,89,126,1,2.29],[208.45,205.89,255,255,255,1,3.1],[148.72,179.97,240,229,245,0,3.04],[87.87,158.56,62,10,61,0,1.89],[211.83,182.22,255,255,255,1,3.1],[158.87,111.22,48,9,47,0,1.8],[238.88,112.35,191,151,181,0,2.7],[110.4,149.54,97,50,118,0,2.24],[96.88,154.05,191,156,200,0,2.75],[229.87,227.3,177,143,182,1,2.64],[221.98,248.71,51,29,46,1,1.82],[201.69,216.03,186,126,198,1,2.74],[138.58,116.86,255,211,255,0,3.1],[205.07,185.6,104,80,107,1,2.17],[250.15,263.37,102,65,112,1,2.2],[191.55,198.0,255,255,255,1,3.1],[245.64,256.6,164,119,180,1,2.63],[217.47,226.17,164,133,171,1,2.57],[201.69,207.02,255,255,255,1,3.1],[194.93,108.97,255,255,255,0,3.1],[134.07,212.65,62,45,64,0,1.9],[249.02,245.33,255,255,255,1,3.1],[146.47,165.32,255,255,255,0,3.1],[253.53,167.57,108,82,115,0,2.22],[217.47,208.14,255,255,255,1,3.1],[225.36,249.84,187,138,195,1,2.72],[188.17,112.35,44,24,49,0,1.81],[235.5,244.21,255,255,255,1,3.1],[229.87,231.81,78,24,72,1,1.98],[254.66,133.76,47,25,52,0,1.83],[232.12,248.71,71,24,78,1,1.99],[216.34,113.48,255,255,255,0,3.1],[214.09,218.29,115,63,115,1,2.23],[192.67,209.27,255,232,255,1,3.1],[145.34,158.56,255,255,255,0,3.1],[176.9,184.48,142,107,156,1,2.48],[228.74,239.7,145,103,144,1,2.42],[249.02,163.06,255,255,255,0,3.1],[258.04,264.49,85,46,85,1,2.04],[183.66,232.94,132,103,128,1,2.31],[125.06,125.87,125,84,131,0,2.32],[230.99,240.83,241,196,245,1,3.03],[227.61,213.78,89,45,87,1,2.06],[137.45,125.87,225,180,231,0,2.95],[247.9,161.94,104,76,102,0,2.15],[238.88,108.97,114,83,108,0,2.19],[201.69,211.52,255,255,255,1,3.1],[235.5,248.71,69,36,78,1,1.99],[240.01,111.22,105,65,97,0,2.16],[156.61,234.06,49,33,57,0,1.86],[262.55,134.89,255,255,255,0,3.1],[242.26,257.73,164,134,173,1,2.59],[187.04,234.06,57,38,59,1,1.87],[206.2,115.73,255,246,255,0,3.1],[214.09,227.3,58,13,67,1,1.92],[217.47,209.27,139,89,144,1,2.41],[209.58,205.89,255,255,255,1,3.1],[237.75,230.68,255,255,255,1,3.1],[230.99,116.86,255,255,255,0,3.1],[206.2,104.46,255,255,255,0,3.1],[208.45,213.78,82,36,88,1,2.06],[197.18,191.24,144,117,154,1,2.47],[237.75,245.33,51,14,55,1,1.85],[256.91,123.62,255,255,255,0,3.1],[199.44,104.46,255,255,255,0,3.1],[220.85,227.3,255,255,255,1,3.1],[153.23,161.94,255,255,255,0,3.1],[191.55,193.49,255,232,255,1,3.1],[207.33,191.24,166,127,171,1,2.57],[180.28,113.48,255,244,255,0,3.1],[192.67,208.14,255,255,255,1,3.1],[224.23,234.06,255,255,255,1,3.1],[226.48,232.94,225,181,227,1,2.92],[252.4,264.49,88,43,92,1,2.08],[198.31,203.63,165,135,175,1,2.59],[258.04,266.75,210,164,209,1,2.82],[232.12,249.84,111,64,121,1,2.26],[219.72,110.1,255,255,255,0,3.1],[209.58,203.63,255,255,255,1,3.1],[210.71,219.41,255,255,255,1,3.1],[205.07,219.41,115,91,120,1,2.25],[235.5,247.59,106,69,113,1,2.2],[226.48,203.63,255,255,255,1,3.1],[223.1,218.29,88,36,89,1,2.06],[136.33,121.37,79,48,84,0,2.03],[227.61,111.22,255,255,255,0,3.1],[229.87,230.68,255,255,255,1,3.1],[253.53,164.19,255,255,255,0,3.1],[235.5,230.68,146,102,150,1,2.44],[246.77,264.49,179,138,180,1,2.63],[125.06,127.0,213,174,218,0,2.87],[226.48,236.32,255,255,255,1,3.1],[210.71,196.87,239,205,244,1,3.03],[225.36,246.46,108,58,108,1,2.18],[207.33,182.22,102,88,103,1,2.14],[228.74,230.68,255,255,255,1,3.1],[247.9,163.06,255,255,255,0,3.1],[158.87,232.94,160,121,164,0,2.53],[217.47,204.76,255,255,255,1,3.1],[193.8,191.24,62,40,71,1,1.95],[176.9,188.98,255,255,255,1,3.1],[215.21,211.52,255,255,255,1,3.1],[200.56,193.49,255,241,255,1,3.1],[252.4,268.12,255,232,255,1,3.1],[146.47,120.24,187,126,189,0,2.69],[136.33,119.11,115,61,123,0,2.27],[197.18,194.62,255,230,255,1,3.1],[209.58,219.41,255,255,255,1,3.1],[105.9,195.75,241,198,243,0,3.02],[226.48,225.05,255,255,255,1,3.1],[156.61,115.73,190,144,199,0,2.75],[226.48,228.43,255,255,255,1,3.1],[138.58,121.37,166,112,174,0,2.59],[181.4,194.62,74,56,81,1,2.01],[190.42,193.49,179,144,188,1,2.68],[163.37,111.22,255,255,255,0,3.1],[221.98,230.68,255,255,255,1,3.1],[220.85,204.76,84,48,89,1,2.06],[214.09,186.73,115,91,116,1,2.23],[192.67,204.76,125,84,132,1,2.32],[217.47,202.51,58,34,63,1,1.89],[143.09,165.32,255,255,255,0,3.1],[187.04,199.13,255,255,255,1,3.1],[225.36,121.37,187,145,193,0,2.71],[125.06,128.13,255,255,255,0,3.1],[179.15,232.94,162,126,158,0,2.52],[268.18,261.11,246,193,249,0,3.07],[191.55,107.84,255,255,255,0,3.1],[243.39,163.06,255,255,255,0,3.1],[214.09,202.51,56,28,60,1,1.88],[207.33,218.29,88,61,95,1,2.1],[224.23,112.35,232,186,238,0,3.0],[245.64,250.97,117,67,116,1,2.24],[252.4,261.11,105,63,108,1,2.18],[227.61,203.63,131,91,132,1,2.32],[247.9,257.73,115,67,125,1,2.28],[223.1,210.4,105,71,106,1,2.17],[190.42,199.13,255,255,255,1,3.1],[191.55,209.27,255,255,255,1,3.1],[176.9,102.21,255,255,255,0,3.1],[237.75,152.92,69,48,68,0,1.93],[217.47,203.63,195,154,193,1,2.72],[197.18,205.89,255,255,255,1,3.1],[230.99,220.54,235,193,238,1,2.99],[216.34,209.27,76,41,80,1,2.0],[263.67,261.11,226,184,225,0,2.92],[212.96,154.05,195,180,197,0,2.74],[176.9,108.97,255,255,255,0,3.1],[264.8,125.87,221,173,221,0,2.89],[147.6,151.79,239,227,242,0,3.02],[132.94,137.14,255,244,255,0,3.1],[136.33,213.78,86,60,85,0,2.05],[223.1,150.67,255,255,255,0,3.1],[223.1,220.54,255,255,255,1,3.1],[218.6,184.48,144,119,145,1,2.41],[243.39,122.49,255,255,255,0,3.1],[221.98,218.29,255,255,255,1,3.1],[253.53,163.06,255,255,255,0,3.1],[203.94,201.38,255,248,255,1,3.1],[184.79,191.24,187,147,199,1,2.74],[139.71,217.16,255,255,255,0,3.1],[252.4,259.98,176,125,181,1,2.63],[211.83,210.4,50,15,59,1,1.87],[215.21,214.9,255,255,255,1,3.1],[199.44,108.97,255,255,255,0,3.1],[189.29,112.35,233,200,240,0,3.01],[198.31,201.38,255,255,255,1,3.1],[207.33,204.76,255,255,255,1,3.1],[154.36,159.68,255,255,255,0,3.1],[237.75,249.84,180,145,185,1,2.66],[197.18,187.86,255,222,255,1,3.1],[176.9,106.71,255,255,255,0,3.1],[146.47,214.9,198,170,213,0,2.83],[227.61,150.67,255,255,255,0,3.1],[246.77,156.3,181,158,185,0,2.66],[138.58,113.48,200,141,211,0,2.82],[236.63,115.73,255,255,255,0,3.1],[228.74,106.71,255,255,255,0,3.1],[233.25,102.21,255,255,255,0,3.1],[242.26,108.97,114,72,113,0,2.21],[206.2,216.03,255,255,255,1,3.1],[243.39,243.08,255,255,255,1,3.1],[153.23,117.98,255,237,255,0,3.1],[192.67,196.87,255,255,255,1,3.1],[232.12,235.19,255,255,255,1,3.1],[223.1,217.16,255,255,255,1,3.1],[185.91,188.98,255,255,255,1,3.1],[178.02,193.49,255,255,255,1,3.1],[202.82,107.84,255,255,255,0,3.1],[184.79,237.44,77,58,76,1,1.98],[254.66,174.33,73,63,75,0,1.96],[225.36,221.67,255,255,255,1,3.1],[249.02,257.73,255,255,255,1,3.1],[245.64,254.35,255,255,255,1,3.1],[253.53,261.11,173,131,173,1,2.58],[135.2,217.16,133,105,134,0,2.34],[189.29,192.37,255,255,255,1,3.1],[234.37,253.22,199,153,205,1,2.79],[206.2,107.84,255,255,255,0,3.1],[146.47,211.52,255,244,255,0,3.1],[221.98,229.56,255,255,255,1,3.1],[238.88,244.21,255,255,255,1,3.1],[256.91,128.13,234,193,239,0,3.0],[246.77,160.81,255,255,255,0,3.1],[228.74,230.68,255,255,255,1,3.1],[211.83,205.89,255,255,255,1,3.1],[136.33,128.13,189,144,194,0,2.72],[184.79,196.87,255,255,255,1,3.1],[144.21,177.71,255,255,255,0,3.1],[236.63,250.97,255,255,255,1,3.1],[232.12,115.73,255,255,255,0,3.1],[147.6,179.97,255,255,255,0,3.1],[148.72,114.6,255,220,255,0,3.1],[147.6,174.33,255,255,255,0,3.1],[214.09,112.35,255,255,255,0,3.1],[243.39,261.11,255,255,255,1,3.1],[229.87,121.37,255,241,255,0,3.1],[189.29,108.97,255,255,255,0,3.1],[199.44,194.62,255,255,255,1,3.1],[188.17,199.13,255,255,255,1,3.1],[229.87,232.94,255,255,255,1,3.1],[144.21,119.11,255,233,255,0,3.1],[223.1,108.97,255,255,255,0,3.1],[203.94,203.63,255,255,255,1,3.1],[227.61,205.89,255,255,255,1,3.1],[146.47,219.41,255,255,255,0,3.1],[253.53,161.94,255,255,255,0,3.1],[161.12,105.59,255,255,255,0,3.1],[243.39,120.24,255,255,255,0,3.1],[244.52,262.24,255,255,255,1,3.1],[224.23,115.73,255,255,255,0,3.1],[235.5,243.08,255,255,255,1,3.1],[251.28,163.06,255,255,255,0,3.1],[249.02,158.56,255,255,255,0,3.1],[246.77,154.05,255,255,255,0,3.1],[242.26,250.97,255,255,255,1,3.1],[214.09,116.86,255,255,255,0,3.1],[250.15,248.71,255,255,255,1,3.1],[185.91,196.87,255,255,255,1,3.1],[199.44,111.22,255,255,255,0,3.1],[209.58,208.14,255,255,255,1,3.1],[176.9,119.11,255,255,255,0,3.1],[143.09,115.73,255,255,255,0,3.1],[237.75,115.73,255,255,255,0,3.1],[250.15,157.43,255,255,255,0,3.1],[211.83,214.9,255,255,255,1,3.1],[234.37,225.05,255,255,255,1,3.1],[251.28,254.35,255,255,255,1,3.1],[247.9,158.56,255,255,255,0,3.1],[227.61,114.6,255,255,255,0,3.1],[196.06,112.35,255,255,255,0,3.1],[198.31,205.89,255,255,255,1,3.1],[233.25,213.78,255,255,255,1,3.1],[146.47,218.29,255,255,255,0,3.1],[185.91,110.1,255,255,255,0,3.1],[188.17,108.97,255,255,255,0,3.1],[230.99,229.56,255,255,255,1,3.1],[242.26,245.33,255,255,255,1,3.1],[251.28,169.83,255,255,255,0,3.1],[249.02,163.06,255,255,255,0,3.1],[247.9,154.05,255,255,255,0,3.1],[246.77,158.56,255,255,255,0,3.1],[146.47,168.7,255,255,255,0,3.1],[138.58,128.13,255,255,255,0,3.1],[243.39,115.73,255,255,255,0,3.1],[242.26,113.48,255,255,255,0,3.1],[242.26,119.11,255,255,255,0,3.1],[226.48,116.86,255,255,255,0,3.1],[179.15,108.97,255,255,255,0,3.1],[174.65,106.71,255,255,255,0,3.1],[169.01,106.71,255,255,255,0,3.1],[150.98,165.32,255,255,255,0,3.1],[234.37,108.97,255,255,255,0,3.1],[244.52,174.33,255,255,255,0,3.1],[242.26,173.21,255,255,255,0,3.1],[237.75,172.08,255,255,255,0,3.1],[234.37,172.08,255,255,255,0,3.1],[227.61,173.21,255,255,255,0,3.1],[214.09,173.21,255,255,255,0,3.1],[208.45,172.08,255,255,255,0,3.1],[199.44,172.08,255,255,255,0,3.1],[176.9,172.08,255,255,255,0,3.1],[170.13,172.08,255,255,255,0,3.1],[165.63,172.08,255,255,255,0,3.1],[158.87,172.08,255,255,255,0,3.1],[246.77,174.33,255,255,255,0,3.1],[238.88,172.08,255,255,255,0,3.1],[224.23,173.21,255,255,255,0,3.1],[210.71,172.08,255,255,255,0,3.1],[205.07,173.21,255,255,255,0,3.1],[189.29,172.08,255,255,255,0,3.1],[156.61,172.08,255,255,255,0,3.1],[244.52,175.46,255,255,255,0,3.1],[240.01,173.21,255,255,255,0,3.1],[220.85,173.21,255,255,255,0,3.1],[184.79,172.08,255,255,255,0,3.1],[154.36,173.21,255,255,255,0,3.1],[249.02,172.08,255,255,255,0,3.1],[146.47,173.21,255,255,255,0,3.1],[253.53,172.08,255,255,255,0,3.1],[188.17,173.21,255,255,255,0,3.1],[249.02,174.33,255,255,255,0,3.1],[240.01,174.33,255,255,255,0,3.1],[218.6,174.33,255,255,255,0,3.1],[201.69,174.33,255,255,255,0,3.1],[187.04,174.33,255,255,255,0,3.1],[179.15,174.33,255,255,255,0,3.1],[173.52,174.33,255,255,255,0,3.1],[162.25,174.33,255,255,255,0,3.1],[148.72,174.33,255,255,255,0,3.1],[247.9,173.21,255,255,255,0,3.1],[225.36,174.33,255,255,255,0,3.1],[219.72,174.33,255,255,255,0,3.1],[207.33,174.33,255,255,255,0,3.1],[174.65,174.33,255,255,255,0,3.1],[164.5,174.33,255,255,255,0,3.1],[159.99,174.33,255,255,255,0,3.1],[241.13,174.33,255,255,255,0,3.1],[226.48,174.33,255,255,255,0,3.1],[194.93,174.33,255,255,255,0,3.1],[166.75,174.33,255,255,255,0,3.1],[153.23,174.33,255,255,255,0,3.1],[252.4,174.33,255,255,255,0,3.1],[229.87,174.33,255,255,255,0,3.1],[216.34,174.33,255,255,255,0,3.1],[211.83,174.33,255,255,255,0,3.1],[198.31,174.33,255,255,255,0,3.1],[190.42,174.33,255,255,255,0,3.1],[181.4,174.33,255,255,255,0,3.1],[178.02,174.33,255,255,255,0,3.1],[167.88,174.33,255,255,255,0,3.1],[161.12,174.33,255,255,255,0,3.1],[255.79,174.33,255,255,255,0,3.1],[232.12,174.33,255,255,255,0,3.1],[203.94,174.33,255,255,255,0,3.1],[250.15,174.33,255,255,255,0,3.1],[228.74,174.33,255,255,255,0,3.1],[182.53,174.33,255,255,255,0,3.1],[155.48,174.33,255,255,255,0,3.1]];
function startPhil(onDone,endCap){const c=document.getElementById('phil');if(!c)return;const ctx=c.getContext('2d'),W=c.width,H=c.height,off=matchMedia('(prefers-reduced-motion: reduce)').matches;
 const cap=document.getElementById('cap');if(cap&&endCap)setTimeout(()=>cap.textContent=endCap,3400);
 const N=LIPS_PTS.length,T=520,D=1900,S=900,E=3400,G=120,R=26;let h=1337;const rnd=()=>(h=(h*1664525+1013904223)>>>0)/4294967296;
 const sc=Math.min(W,H)/400,S0=74*sc,S1=245*sc,a0=Math.PI/2,a1=a0+Math.PI*2,phi=Math.PI*(3-Math.sqrt(5));
 const tgts=LIPS_PTS.map(([x,y,r,g,b,m,sz])=>({x:x*sc,y:y*sc,r,g,b,m,sz:sz*sc*1.12}));
 const ps=tgts.map((t,i)=>{const f=(i+.5)/N,th=a0+f*(a1-a0),rr=S0+(S1-S0)*Math.sqrt(f),a=i*phi,d=Math.sqrt(i/N)*68*sc;
  return{sx:W/2+Math.cos(th)*rr+Math.cos(a)*d,sy:H/2+Math.sin(th)*rr+Math.sin(a)*d,tx:t.x,ty:t.y,r:t.r,g:t.g,b:t.b,m:t.m,sz:t.sz,del:(i/N)*D+(rnd()-.5)*220,ph:rnd()*6.28,sp:.7+rnd()*.9,dr:1.2+rnd()*2.2,da:rnd()*6.28}});
 const e0=performance.now();let raf;
 function frame(now){const t=now-e0;ctx.clearRect(0,0,W,H);
  const g=ctx.createRadialGradient(W/2,H/2,0,W/2,H/2,165*sc),ga=off?1:Math.min(1,Math.max(0,(t-S)/(E-S)));
  g.addColorStop(0,`rgba(255,255,255,${(.075*ga).toFixed(4)})`);g.addColorStop(1,'rgba(255,255,255,0)');ctx.fillStyle=g;ctx.fillRect(0,0,W,H);
  for(const p of ps){let x,y,al,sz=p.sz;
   if(off){x=p.tx;y=p.ty;al=1}
   else if(t<T){const k=Math.min(1,Math.max(0,t/T)),e=k<.5?4*k*k*k:1-Math.pow(-2*k+2,3)/2,a=p.ph+t*.002*p.sp,rr=p.dr*Math.sin(Math.min(1,t/600)*Math.PI);
    x=p.sx+(p.tx-p.sx)*e+Math.cos(a)*rr;y=p.sy+(p.ty-p.sy)*e+Math.sin(a)*rr;al=Math.min(1,k*1.6)}
   else if(t<T+p.del){const a=p.ph+t*.0015*p.sp;x=p.tx+Math.cos(a)*p.dr;y=p.ty+Math.sin(a)*p.dr;al=1}
   else{const k=Math.min(1,Math.max(0,(t-T-p.del)/S)),e=1-Math.pow(1-k,3),a=p.ph+t*.0012*p.sp,rr=p.dr*(1-k*.5);
    x=p.tx+Math.cos(a)*rr;y=p.ty+Math.sin(a)*rr;al=1-e*(p.m?0:1);if(p.m)sz=p.sz*(1-e*.45)}
   if(al>.01){ctx.globalAlpha=Math.min(1,Math.max(0,al));ctx.fillStyle=`rgb(${p.r},${p.g},${p.b})`;
    ctx.beginPath();ctx.arc(x,y,sz,0,Math.PI*2);ctx.fill()}}
  if(!off&&t>E+G){const k=Math.min(1,Math.max(0,(t-E-G)/550)),e=1-Math.pow(1-k,2);
   ctx.save();ctx.globalAlpha=e;ctx.strokeStyle='#ffffff';ctx.lineWidth=3.5*sc;ctx.lineCap='round';ctx.lineJoin='round';
   ctx.beginPath();ctx.arc(W/2,H/2,R*sc,-Math.PI/2,-Math.PI/2+Math.PI*2*e);ctx.stroke();
   if(k>.65){const ck=Math.min(1,(k-.65)/.35);ctx.globalAlpha=e*ck;ctx.beginPath();
    ctx.moveTo(W/2-10*sc,H/2+1*sc);ctx.lineTo(W/2-3*sc,H/2+8*sc);ctx.lineTo(W/2+11*sc,H/2-7*sc);ctx.stroke()}
   ctx.restore()}
  ctx.globalAlpha=1;
  if(!off&&t<E+G+650)raf=requestAnimationFrame(frame);else if(onDone)onDone()}
 raf=requestAnimationFrame(frame)}
render();
const liveItems=['@al***x пополнил баланс на 500 ★','Куплен номер: США · 60 ★','@ma***a активировал Gram','Куплен сервис: Gmail · 40 звёзд','@se***n пополнил баланс на 1 000 ★','Куплен номер: Казахстан · 50 ★'];
(function(){const box=document.querySelector('#live div');if(!box)return;const chunk=()=>liveItems.map(t=>`<span>${t}</span>`).join('');box.innerHTML=chunk()+chunk();
 if(matchMedia('(prefers-reduced-motion: reduce)').matches){const el=document.getElementById('live');if(el)el.style.display='none'}})();
</script>
</body>
</html>
"""


def get_mini_app_html() -> str:
    safe_url = html.escape(WEBAPP_URL, quote=True)
    return MINI_APP_HTML_TEMPLATE.replace("__WEBAPP_URL__", safe_url)


app = FastAPI()


class WebOrderIn(BaseModel):
    category: str
    product: str
    price: str
    details: str = "Оформлено через мини-приложение"
    user_id: Optional[int] = 0
    username: Optional[str] = ""
    full_name: Optional[str] = "Мини-приложение"


@app.get("/", response_class=HTMLResponse)
def mini_app():
    return get_mini_app_html()


@app.get("/health")
def health():
    return {"status": "ok", "webapp_url": WEBAPP_URL}


@app.post("/api/order")
async def api_order(order: WebOrderIn):
    uid = int(order.user_id or 0)
    uname = (order.username or "").strip().lstrip("@")
    fname = (order.full_name or "Мини-приложение").strip()
    cat = (order.category or "WebApp").strip()[:100]
    prod = (order.product or "Заказ").strip()[:150]
    price_val = (order.price or "").strip()[:80]
    det = (order.details or "Оформлено через мини-приложение").strip()[:1500]
    with db() as c:
        cur = c.execute(
            """INSERT INTO orders(user_id,username,full_name,category,product,price,details,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (uid, uname, fname, cat, prod, price_val, det, datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")),
        )
        order_id = cur.lastrowid
    await notify_admins(
        order_id=order_id,
        category=cat,
        product=prod,
        price=price_val,
        details=det,
        user_id=uid,
        username=uname,
        full_name=fname,
    )
    return JSONResponse({"ok": True, "order_id": order_id})


@app.get("/admin", response_class=HTMLResponse)
def admin_panel(credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        products = c.execute("SELECT * FROM products ORDER BY category, id").fetchall()
        orders = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 100").fetchall()

    prod_rows = "".join(
        f"<tr><td>{p['id']}</td><td>{html.escape(p['category'])}</td><td>{html.escape(p['name'])}</td>"
        f"<td>{html.escape(p['price'])}</td><td>{'Да' if p['active'] else 'Нет'}</td>"
        f"<td><form method='post' action='/admin/product/{p['id']}/toggle' style='display:inline'>"
        f"<button class='secondary' type='submit'>{'Скрыть' if p['active'] else 'Включить'}</button></form>"
        f"<form method='post' action='/admin/product/{p['id']}/delete' style='display:inline'>"
        f"<button class='danger' type='submit'>Удалить</button></form></td></tr>"
        for p in products
    ) or "<tr><td colspan='6' class='muted'>Товаров пока нет</td></tr>"

    order_rows = ""
    for o in orders:
        who = f"@{html.escape(o['username'])}" if o["username"] else html.escape(o["full_name"] or "Клиент")
        tg_link = f"<br><a href='tg://user?id={o['user_id']}'>Написать ({o['user_id']})</a>" if o["user_id"] else ""
        opts = "".join(
            f"<option value='{st}' {'selected' if o['status'] == st else ''}>{st}</option>"
            for st in ("Новая", "В работе", "Выполнена", "Отменена")
        )
        order_rows += (
            f"<tr><td>#{o['id']}</td><td class='muted'>{html.escape(o['created_at'])}</td>"
            f"<td>{who}{tg_link}</td>"
            f"<td><b>{html.escape(o['product'])}</b><br><span class='muted'>{html.escape(o['category'])} · {html.escape(o['price'])}</span></td>"
            f"<td>{html.escape(o['details'])}</td>"
            f"<td><form method='post' action='/admin/order/{o['id']}/status' class='row'>"
            f"<select name='status'>{opts}</select><button class='secondary' type='submit'>ОК</button></form></td></tr>"
        )
    if not order_rows:
        order_rows = "<tr><td colspan='6' class='muted'>Заявок пока нет</td></tr>"

    body = (
        f"<h1>Панель управления</h1><p class='muted'>Логин: <code>admin</code> · Web App: <code>{html.escape(WEBAPP_URL)}</code></p>"
        "<h2>Добавить товар</h2><div class='card'><form method='post' action='/admin/product/add' class='row'>"
        "<input name='category' placeholder='Категория (например: Номера)' required>"
        "<input name='name' placeholder='Название (например: 🇩🇪 Германия)' required>"
        "<input name='price' placeholder='Цена (например: 65 звёзд)' required>"
        "<button type='submit'>Добавить</button></form></div>"
        f"<h2>Товары ({len(products)})</h2><div class='card'><table><thead><tr>"
        "<th>ID</th><th>Категория</th><th>Название</th><th>Цена</th><th>Активен</th><th>Действия</th>"
        f"</tr></thead><tbody>{prod_rows}</tbody></table></div>"
        f"<h2>Заявки ({len(orders)})</h2><div class='card'><table><thead><tr>"
        "<th>№</th><th>Время</th><th>Клиент</th><th>Товар</th><th>Комментарий</th><th>Статус</th>"
        f"</tr></thead><tbody>{order_rows}</tbody></table></div>"
    )
    return admin_page(body)


@app.post("/admin/product/add")
def add_product(
    category: str = Form(...),
    name: str = Form(...),
    price: str = Form(...),
    credentials: HTTPBasicCredentials = Depends(security),
):
    check_auth(credentials)
    with db() as c:
        c.execute(
            "INSERT INTO products(category,name,price,active) VALUES(?,?,?,1)",
            (category.strip(), name.strip(), price.strip()),
        )
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/admin/product/{pid}/toggle")
def toggle_product(pid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("UPDATE products SET active = CASE WHEN active=1 THEN 0 ELSE 1 END WHERE id=?", (pid,))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/admin/product/{pid}/delete")
def delete_product(pid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("DELETE FROM products WHERE id=?", (pid,))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/admin/order/{oid}/status")
def set_order_status(
    oid: int,
    status: str = Form(...),
    credentials: HTTPBasicCredentials = Depends(security),
):
    check_auth(credentials)
    if status not in ("Новая", "В работе", "Выполнена", "Отменена"):
        return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)
    with db() as c:
        c.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


async def run_all():
    init_db()
    config = uvicorn.Config(app, host=ADMIN_HOST, port=ADMIN_PORT, log_level="info")
    server = uvicorn.Server(config)
    await asyncio.gather(
        dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types()),
        server.serve(),
    )


if __name__ == "__main__":
    asyncio.run(run_all())
