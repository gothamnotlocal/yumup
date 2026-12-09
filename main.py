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
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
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
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_products(category):
    with db() as c:
        rows = c.execute("SELECT id,name,price FROM products WHERE category=? AND active=1 ORDER BY id", (category,)).fetchall()
    buttons = [[InlineKeyboardButton(text=f"{r['name']} — {r['price']}", callback_data=f"prod:{r['id']}")] for r in rows]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


async def notify_admins(order_id: int, category: str, product: str, price: str, details: str,
                        user_id: int = 0, username: str = "", full_name: str = "Мини-приложение"):
    if not ADMIN_IDS:
        print(f"ВНИМАНИЕ: ADMIN_IDS не настроен. Заказ №{order_id} сохранён в базе, но уведомление не отправлено.")
        return
    who = f"@{username}" if username else "username не указан"
    msg = (
        f"🛒 <b>Новая заявка №{order_id}</b>\n"
        f"Товар: {html.escape(product)}\nКатегория: {html.escape(category)}\n"
        f"Цена: {html.escape(price)}\nКлиент: {html.escape(full_name or 'Клиент')} ({html.escape(who)})\n"
        f"ID: <code>{user_id}</code>\nКомментарий: {html.escape(details[:1500])}\n\n"
        f"<a href='tg://user?id={user_id}'>Написать клиенту</a>"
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
        "Добро пожаловать! Выбери категорию товара.\n\n"
        "После выбора оформишь заявку, а менеджер свяжется с тобой в личных сообщениях.",
        reply_markup=kb_categories()
    )


@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@dp.message(Command("admin"))
async def admin_link(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return await message.answer("Нет доступа.")
    await message.answer("Мини-приложение открывается по основной ссылке сервиса, панель управления товарами и заказами — по пути /admin.")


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
        parse_mode="HTML"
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
        parse_mode="HTML"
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
            )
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
    await message.answer("Нажми /start, чтобы открыть каталог.")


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


MINI_APP_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Номера и Gram — мини-приложение</title>
<style>
:root{box-sizing:border-box;color-scheme:dark;background:#000;padding-top:env(safe-area-inset-top,0px);padding-bottom:env(safe-area-inset-bottom,0px)}
*{box-sizing:inherit}
body{margin:0;min-height:100vh;color:#e6e6e8;font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,system-ui,sans-serif}
body::before{content:"";position:fixed;inset:0;z-index:-1;background:#000}
main{max-width:430px;margin:auto;padding:24px 16px 32px;display:flex;flex-direction:column;gap:12px}
h1{font-size:34px;font-weight:800;letter-spacing:-.045em;line-height:1.05;margin:4px 0 8px;color:#f0f0f2}
h2{margin:10px 0 0;font-size:19px;font-weight:700;letter-spacing:-.02em}
.card,.tile,.back,input{-webkit-backdrop-filter:none;backdrop-filter:none;box-shadow:none}
.card{background:#0d0d0d;border:1px solid #2a2a2a;border-radius:10px;padding:16px;display:flex;flex-direction:column;gap:10px;color:#e6e6e8}
.card.row{flex-direction:row;align-items:center;justify-content:space-between;background:none;border:0;border-bottom:1px solid #2a2a2a;border-radius:0;padding:16px 2px}
#list{gap:0!important}
button,input{font:inherit;color:inherit;min-height:48px;border-radius:14px}
button{background:#cfcfd3;color:#0a0a0b;border:1px solid transparent;font-weight:700;letter-spacing:-.01em;padding:0 18px;cursor:pointer;transition:transform .12s,opacity .12s;border-radius:999px}
button:active{transform:scale(.98);opacity:.85}
button:focus-visible,input:focus-visible{outline:2px solid #fff;outline-offset:2px}
.ghost{background:transparent;color:#e6e6e8;border:1.5px solid #5a5a5e}
input{background:#000;border:1px solid #444;border-radius:12px;padding:0 14px;width:100%;box-shadow:none}
input:focus{border-color:#fff}
input::placeholder{color:#85858d}
.muted{color:#9a9a9f;font-size:14px}
.warn{color:#d0d0d4;font-size:14px;border-left:2px solid #8a8a8e;padding-left:10px;text-align:left}
.warn:empty{display:none}
.seg{display:flex;gap:4px;padding:3px;border-radius:999px;background:#000;border:1px solid #3a3a3e}
.seg button{flex:1;min-height:40px;border-radius:999px;background:none;color:#a8a8ad;border:1px solid transparent}
.seg button[aria-pressed="true"]{background:#2e2e32;color:#fff;border-color:#4a4a4e}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:auto 0}
main:has(.grid){min-height:calc(100vh - 46px);min-height:calc(100dvh - 46px)}
.tile{position:relative;overflow:hidden;display:flex;flex-direction:column;align-items:flex-start;justify-content:space-between;gap:10px;aspect-ratio:1;min-width:0;padding:16px;color:inherit;text-align:left;font-weight:400;background:linear-gradient(145deg,rgba(255,255,255,.10),rgba(255,255,255,.035));border:1px solid rgba(255,255,255,.11)}
.tile::after{content:"↗";position:absolute;top:14px;right:18px;font-size:22px;font-weight:700;color:#8a8a8e}
.tile:nth-child(1){grid-column:1/-1;aspect-ratio:auto;min-height:168px;background:#1d1d20;color:#f0f0f2;border:1px solid #3a3a3e;border-radius:30px}
.tile:nth-child(1)>svg{background:#2e2e32;color:#f0f0f2;border-color:#4a4a4e;border-radius:50%}
.tile:nth-child(1) b{font-size:24px;letter-spacing:-.03em}
.tile:nth-child(1) .muted{color:#9a9a9f}
.tile:nth-child(2){background:#000;border:1px solid #5a5a5e;border-radius:30px 8px 30px 8px}
.tile:nth-child(3){background:#131315;border:1px solid #2e2e32;border-radius:8px 30px 8px 30px}
.tile:nth-child(3)>svg,.tile:nth-child(2)>svg{border-radius:50%;background:#2e2e32;color:#e6e6e8;border-color:#4a4a4e}
.tile:nth-child(4){grid-column:1/-1;aspect-ratio:auto;min-height:84px;flex-direction:row;align-items:center;justify-content:flex-start;gap:14px;background:transparent;border:1.5px dashed #4a4a4e;border-radius:999px;padding:14px 22px}
.tile:nth-child(4)::after{content:"→";top:50%;transform:translateY(-50%)}
.tile:nth-child(4)>svg{border-radius:50%;background:transparent;border-color:#4a4a4e}
.tile>svg{flex:none;width:52px;height:52px;padding:13px;border-radius:16px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.12)}
.tile span{display:flex;flex-direction:column;gap:2px}
.tile b{font-weight:600;line-height:1.25}
.tile .muted{font-size:13px;line-height:1.3}
svg{fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.back{align-self:flex-start;min-height:36px;color:#bdbdc2;font-weight:600;letter-spacing:.02em;background:none;border:0;padding:0}
.big{font-size:34px;font-weight:600;letter-spacing:-.02em}
#phil{display:block;width:100%;height:auto;aspect-ratio:1;margin:8px auto}
.live{display:flex;align-items:center;gap:10px;height:36px;max-width:398px;width:calc(100% - 32px);margin:10px auto 0;padding:0 4px;border-radius:12px;background:#000;border:1px solid #3a3a3e;font-size:13px;font-weight:500;color:#f2f2f3;white-space:nowrap}
.live b{flex:none;display:flex;align-items:center;gap:6px;height:26px;padding:0 9px;border-radius:8px;background:#cfcfd3;color:#0a0a0b;font-size:11px;font-weight:800;letter-spacing:.08em}
.live b::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;animation:blink 1.6s ease-in-out infinite}
.live>span{flex:1;overflow:hidden;-webkit-mask-image:linear-gradient(90deg,transparent,#000 20px,#000 calc(100% - 20px),transparent);mask-image:linear-gradient(90deg,transparent,#000 20px,#000 calc(100% - 20px),transparent)}
.live div{display:flex;width:max-content;animation:flow 28s linear infinite}
.live div span{padding-right:56px}
@keyframes blink{50%{opacity:.25}}
@keyframes flow{from{transform:translateX(-50%)}to{transform:none}}
.bal{padding:24px 20px;gap:6px;background:#1d1d20;color:#f0f0f2;border-color:#3a3a3e;border-radius:26px}
.bal .big{font-size:52px;line-height:1.1;font-weight:800;letter-spacing:-.05em}
.spent{gap:0;padding:14px 16px}
.more{display:grid;grid-template-rows:0fr;transition:grid-template-rows .42s cubic-bezier(.2,.8,.2,1)}
.more>.inner{min-height:0;overflow:hidden}
.plist{display:flex;flex-direction:column;gap:8px;padding-top:12px}
.item{display:flex;flex-direction:column;gap:2px;padding:12px 14px;border-radius:8px;background:#27272b;border:1px solid #3a3a3e;color:#e6e6e8;opacity:0;transform:translateY(-8px);transition:opacity .2s,transform .2s}
.spent.open .more{grid-template-rows:1fr}
.spent.open .item{opacity:1;transform:none;transition:opacity .4s calc(var(--i,0)*60ms + .1s),transform .4s cubic-bezier(.2,.8,.2,1) calc(var(--i,0)*60ms + .1s)}
.foot{display:flex;align-items:center;justify-content:space-between;margin-top:8px}
.bal.spent{padding:24px 20px 16px;gap:6px}
.bal .foot{justify-content:flex-end;gap:12px;margin-top:12px}
.bal .muted,.bal .foot .muted{color:#9a9a9f}
.bal .foot b{color:#f0f0f2!important}
.bal .ghost{color:#e6e6e8;border-color:#5a5a5e}
.chev{width:44px;padding:0;display:grid;place-items:center;border-radius:50%}
.chev svg{transition:transform .42s cubic-bezier(.2,.8,.2,1)}
.spent.open .chev svg{transform:rotate(180deg)}
.opts{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.opts button[aria-pressed="true"]{background:#2e2e32;color:#fff;border:1.5px solid #8a8a8e}
.opts button[aria-pressed="false"]{background:transparent;color:#bdbdc2;border:1.5px solid #3a3a3e}
.link{padding:12px 14px;border-radius:8px;background:#111;border:1px solid #2a2a2a;font-size:14px;overflow-wrap:anywhere;color:#d4d4d9}
.podium{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;align-items:end;padding-top:4px}
.pod{display:flex;flex-direction:column;align-items:center;gap:6px;min-width:0;text-align:center}
.pn{display:flex;align-items:center;justify-content:center;gap:4px;max-width:100%;font-size:13px;color:#d4d4d9}
.pn span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pn svg{flex:none;width:18px;height:18px;color:#f2f2f3}
.pb{width:100%;display:grid;place-items:start center;padding-top:10px;border-radius:8px 8px 0 0;font-size:28px;font-weight:700;background:#161616;border:1px solid #333}
.p1 .pb{height:124px;background:#bdbdc2;border-color:#bdbdc2;color:#0a0a0b}
.p2 .pb{height:90px}
.p3 .pb{height:64px}
.pod.me .pb{box-shadow:0 0 0 2px #8a8a8e}
.pa{display:flex;flex-direction:column;font-size:12px;color:#9a9a9f;line-height:1.3}
.pa b{font-size:14px;color:#f2f2f3;font-weight:600}
.steps{margin:0;padding-left:20px;display:flex;flex-direction:column;gap:8px;color:#d4d4d9;font-size:14px}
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
.thxc svg{position:relative;width:130px;height:130px;stroke:#f0f0f2;stroke-width:5;fill:none}
.thxc .c{stroke-dasharray:327;stroke-dashoffset:327;transform:rotate(-90deg);transform-origin:center;animation:thxc .8s cubic-bezier(.6,0,.2,1) .1s forwards}
.thxc .k{stroke-dasharray:80;stroke-dashoffset:80;stroke-width:7;animation:thxc .45s cubic-bezier(.6,0,.2,1) .85s forwards}
.thxs{font-size:60px;font-weight:800;letter-spacing:-.05em;line-height:1.05}
.thxp{margin:0;color:#bdbdc2}
.thxb{width:100%;flex-direction:row;justify-content:space-between;align-items:center;margin-top:8px}
.thxb b{font-size:22px}
.thx>button{width:100%;margin-top:6px}
@keyframes thxc{to{stroke-dashoffset:0}}
.fl{font-size:1.3em;margin-right:8px;vertical-align:-.1em}
</style>
</head>
<body>
<div class="live" id="live"><b>LIVE</b><span><div></div></span></div>
<main id="app"></main>
<script>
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
wait:()=>back()+`<h1 style="text-align:center">Заявка на активацию</h1><canvas id="phil" width="400" height="400" aria-hidden="true"></canvas><p class="muted" id="cap" style="text-align:center;margin:-8px 0 0">Собираем заявку…</p><div class="card" style="text-align:center"><span>Заявка отправлена менеджеру.</span><a href="/admin" class="muted">Открыть панель управления /admin</a></div>`,
buy:()=>`<h1 style="text-align:center;margin-top:8px">Оформляем покупку</h1><canvas id="phil" width="400" height="400" aria-hidden="true"></canvas><p class="muted" id="cap" role="status" style="text-align:center;margin:-8px 0 0">Оформляем покупку…</p>`,
thanks:()=>`<div class="thx"><div class="thxc"><svg viewBox="0 0 120 120" aria-hidden="true"><circle class="c" cx="60" cy="60" r="52"/><path class="k" d="M36 62l16 16 32-36"/></svg></div><h1>Спасибо за пополнение</h1><div class="thxs">+${paid} ★</div><p class="thxp">Деньги поступили на ваш счёт</p><div class="card thxb"><span class="muted">Баланс</span><b>${wallet.stars} ★</b></div><span class="muted">Уровень: ${LV[lvl()][0]} · скидка ${LV[lvl()][2]}%</span><button data-go="profile">Готово</button></div>`,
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
 return card(`<b>Пригласите друзей</b><span class="muted">Отправьте ссылку друзьям. Когда друг пополнит баланс, вы получите бонус 10% от его первого пополнения.</span><div class="link">https://t.me/your_bot?start=ref_demo</div><button data-copy="https://t.me/your_bot?start=ref_demo">Скопировать ссылку</button><span class="muted">Приглашено: 0 · Бонусов: 0 ★</span>`)
}
function shop(){
 const m=tab==='mail',g=mk==='msg',L=set(),w=m?(g?'Мессенджер':'Почта'):'Номер',ph=m?(g?'Поиск мессенджера':'Поиск почты'):'Поиск страны';
 const kseg=m?`<div class="seg">${[['mail','Почты'],['msg','Сообщения']].map(([k,n])=>`<button data-mk="${k}" aria-pressed="${k===mk}">${n}</button>`).join('')}</div>`:'';
 return pick!==null?back(tab,'Назад')+`<h1>Подтвердите покупку</h1>`+card(`<b>${w}: ${fl(L[pick][0])}${L[pick][0]}</b>${switcher()}<span>${price(L[pick])}</span><button data-buy>Оплатить</button><button class="ghost" data-go="${tab}">Отмена</button>`):
 back()+`<h1>${m?'Почты и сообщения':'Номера'}</h1>${kseg}${switcher()}<input id="q" aria-label="${ph}" placeholder="${ph}"><div id="list" style="display:flex;flex-direction:column;gap:12px">${list('')}</div>`}
function list(q){const r=set().map((c,i)=>[c,i]).filter(([c])=>c[0].toLowerCase().includes(q.trim().toLowerCase()));
 return r.map(([c,i])=>card(`<span><b>${fl(c[0])}${c[0]}</b><br><span class="muted">${price(c)}</span></span><button data-pick="${i}">Купить</button>`,'row')).join('')||'<span class="muted">Ничего не найдено. Измените запрос.</span>'}
async function sendOrder(payload){
 try{const r=await fetch('/api/order',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});return await r.json()}catch(e){return {ok:false}}
}
function render(){
 app.innerHTML=(note?card(note):'')+views[tab]();
 if(tab==='wait'||tab==='buy')startPhil(()=>setTimeout(()=>{const p=pending;pending=null;if(p)done(p.t,p.d)},1100),tab==='wait'?'Заявка принята':'Покупка выполнена');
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
 else if('copy' in d){const t=d.copy||'@ник_менеджера',ok=()=>b.textContent='Скопировано',no=()=>b.textContent='Не удалось, выделите вручную';navigator.clipboard?navigator.clipboard.writeText(t).then(ok,no):no()}
 else if('toggle' in d){const o=b.closest('.spent').classList.toggle('open');b.setAttribute('aria-expanded',o);b.setAttribute('aria-label',o?'Скрыть мои покупки':'Показать мои покупки')}
 else if('clear' in d){history_=[];save();note='';render()}
});
function startPhil(onEnd,doneText){
 const cv=document.getElementById('phil'),cap=document.getElementById('cap');
 if(!cv)return;
 const ctx=cv.getContext('2d'),t0=performance.now();
 (function f(now){
  if(!cv.isConnected)return;
  const t=(now-t0)/1000,k=Math.min(1,t/2.2);
  ctx.clearRect(0,0,400,400);
  ctx.strokeStyle='#e6e6e8';ctx.lineWidth=4;
  ctx.beginPath();ctx.arc(200,200,72,-Math.PI/2,-Math.PI/2+Math.PI*2*k);ctx.stroke();
  if(t<3.4)requestAnimationFrame(f);
  else{if(cap)cap.textContent=doneText||'Готово';if(onEnd)onEnd()}
 })(t0);
}
render();
const live=document.querySelector('#live div');
const t='Сейчас в сервисе: онлайн';
live.innerHTML=`<span>${t}</span>`.repeat(8);
</script>
</body>
</html>"""


class ApiOrderIn(BaseModel):
    category: str
    product: str
    price: str
    details: str = ""
    user_id: int = 0
    username: str = ""
    full_name: str = "Мини-приложение"


app = FastAPI(title="Shop Mini App & Admin")
polling_task: Optional[asyncio.Task] = None


@app.on_event("startup")
async def on_startup():
    global polling_task
    init_db()
    polling_task = asyncio.create_task(dp.start_polling(bot))


@app.on_event("shutdown")
async def on_shutdown():
    global polling_task
    if polling_task and not polling_task.done():
        polling_task.cancel()
    await bot.session.close()


@app.get("/", response_class=HTMLResponse)
async def mini_app():
    return HTMLResponse(MINI_APP_HTML)


@app.post("/api/order")
async def api_create_order(payload: ApiOrderIn):
    with db() as c:
        cur = c.execute(
            """INSERT INTO orders(user_id,username,full_name,category,product,price,details,created_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (
                payload.user_id,
                payload.username[:100],
                payload.full_name[:120],
                payload.category[:100],
                payload.product[:150],
                payload.price[:100],
                payload.details[:1500],
                datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            )
        )
        order_id = cur.lastrowid
    await notify_admins(
        order_id=order_id,
        category=payload.category,
        product=payload.product,
        price=payload.price,
        details=payload.details,
        user_id=payload.user_id,
        username=payload.username,
        full_name=payload.full_name,
    )
    return JSONResponse({"ok": True, "order_id": order_id})


def render_status_select(current_status: str) -> str:
    statuses = ["Новая", "В работе", "Выполнена", "Отменена"]
    options = []
    for s in statuses:
        sel = " selected" if s == current_status else ""
        options.append(f"<option{sel}>{s}</option>")
    return f"<select name='status'>{''.join(options)}</select>"


@app.get("/admin", response_class=HTMLResponse)
async def dashboard(request: Request, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        products = c.execute("SELECT * FROM products ORDER BY category,id").fetchall()
        orders = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 100").fetchall()
        total = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    p_rows = "".join(
        f"<tr><td>{r['id']}</td><td>{html.escape(r['category'])}</td><td>{html.escape(r['name'])}</td>"
        f"<td>{html.escape(r['price'])}</td><td>{'Вкл.' if r['active'] else 'Выкл.'}</td><td>"
        f"<form class='row' method='post' action='/product/{r['id']}/edit'>"
        f"<input name='category' value='{html.escape(r['category'], quote=True)}' required>"
        f"<input name='name' value='{html.escape(r['name'], quote=True)}' required>"
        f"<input name='price' value='{html.escape(r['price'], quote=True)}' required>"
        f"<button>Сохранить</button></form>"
        f"<form method='post' action='/product/{r['id']}/toggle'><button class='secondary'>Вкл/выкл</button></form>"
        f"<form method='post' action='/product/{r['id']}/delete' onsubmit='return confirm(\"Удалить позицию?\")'><button class='danger'>Удалить</button></form></td></tr>"
        for r in products
    )
    o_rows = "".join(
        f"<tr><td>#{r['id']}<br><span class='muted'>{html.escape(r['created_at'])}</span></td>"
        f"<td>{html.escape(r['product'])}<br>{html.escape(r['price'])}</td>"
        f"<td>{html.escape(r['full_name'] or '')}<br>@{html.escape(r['username'] or '—')}<br>ID: {r['user_id']}</td>"
        f"<td>{html.escape(r['details'] or '')}</td><td><form method='post' action='/order/{r['id']}/status'>"
        f"{render_status_select(r['status'])}"
        f"<button>Обновить</button></form></td></tr>"
        for r in orders
    )
    body = f"""<h1>Админ-панель магазина</h1><p class='muted'>Всего заявок: {total}. Мини-приложение открывается на <a href='/'>/</a>.</p>
    <section class='card'><h2>Добавить товар</h2><form class='row' method='post' action='/product/add'>
    <input name='category' placeholder='Категория' required><input name='name' placeholder='Название товара' required>
    <input name='price' placeholder='Цена, например 50 звёзд' required><button>Добавить</button></form></section>
    <h2>Каталог и цены</h2><div class='card' style='overflow:auto'><table><tr><th>ID</th><th>Категория</th><th>Товар</th><th>Цена</th><th>Статус</th><th>Управление</th></tr>{p_rows}</table></div>
    <h2>Последние заявки</h2><div class='card' style='overflow:auto'><table><tr><th>Заказ</th><th>Позиция</th><th>Клиент</th><th>Комментарий</th><th>Статус</th></tr>{o_rows}</table></div>"""
    return HTMLResponse(admin_page(body))


@app.post("/product/add")
async def add_product(category: str = Form(...), name: str = Form(...), price: str = Form(...), credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("INSERT INTO products(category,name,price) VALUES(?,?,?)", (category.strip(), name.strip(), price.strip()))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/edit")
async def edit_product(pid: int, category: str = Form(...), name: str = Form(...), price: str = Form(...), credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("UPDATE products SET category=?,name=?,price=? WHERE id=?", (category.strip(), name.strip(), price.strip(), pid))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/toggle")
async def toggle_product(pid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("UPDATE products SET active=1-active WHERE id=?", (pid,))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/delete")
async def delete_product(pid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("DELETE FROM products WHERE id=?", (pid,))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


@app.post("/order/{oid}/status")
async def order_status(oid: int, status: str = Form(...), credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    if status not in {"Новая", "В работе", "Выполнена", "Отменена"}:
        raise HTTPException(400, "Недопустимый статус")
    with db() as c:
        c.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
    return RedirectResponse("/admin", status_code=HTTP_303_SEE_OTHER)


if __name__ == "__main__":
    init_db()
    uvicorn.run(app, host=ADMIN_HOST, port=ADMIN_PORT, log_level="info")
