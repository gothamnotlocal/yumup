import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field
from starlette.status import HTTP_303_SEE_OTHER
import uvicorn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("shop")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "change-this-password")
ADMIN_HOST = os.getenv("ADMIN_HOST", "0.0.0.0")
ADMIN_PORT = int(os.getenv("PORT") or os.getenv("ADMIN_PORT") or "8080")
DB_PATH = os.getenv("DB_PATH", "shop.sqlite3")

if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в переменных окружения")
if ADMIN_PASSWORD == "change-this-password":
    logger.warning("ВНИМАНИЕ: поменяй ADMIN_PASSWORD перед публикацией!")


@contextmanager
def db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    with db() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS products(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                name TEXT NOT NULL,
                price TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                category TEXT,
                product TEXT,
                price TEXT,
                details TEXT,
                stars_amount INTEGER NOT NULL DEFAULT 0,
                telegram_payment_charge_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Новая',
                created_at TEXT NOT NULL
            )
            """
        )
        cols = {r["name"] for r in c.execute("PRAGMA table_info(orders)").fetchall()}
        if "stars_amount" not in cols:
            c.execute("ALTER TABLE orders ADD COLUMN stars_amount INTEGER NOT NULL DEFAULT 0")
        if "telegram_payment_charge_id" not in cols:
            c.execute(
                "ALTER TABLE orders ADD COLUMN telegram_payment_charge_id TEXT NOT NULL DEFAULT ''"
            )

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
            c.executemany(
                "INSERT INTO products(category, name, price) VALUES(?, ?, ?)",
                seed,
            )


def parse_stars_price(price_text: str) -> Optional[int]:
    m = re.search(r"(\d+)", price_text or "")
    if not m:
        return None
    val = int(m.group(1))
    return val if val > 0 else None


def verify_init_data(init_data: str, bot_token: str) -> Optional[dict]:
    if not init_data:
        return None
    params = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = params.pop("hash", None)
    if not received_hash:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        return None

    if "user" in params:
        try:
            params["user_data"] = json.loads(params["user"])
        except json.JSONDecodeError:
            return None
    return params


class OrderForm(StatesGroup):
    details = State()


pending_details: dict[int, str] = {}


def kb_categories():
    with db() as c:
        cats = [
            r[0]
            for r in c.execute(
                "SELECT DISTINCT category FROM products WHERE active=1 ORDER BY id"
            )
        ]
    rows = [[InlineKeyboardButton(text=x, callback_data="cat:" + x)] for x in cats]
    if WEBAPP_URL:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🛍 Открыть Mini App",
                    web_app=WebAppInfo(url=WEBAPP_URL + "/app"),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_products(category: str):
    with db() as c:
        rows = c.execute(
            "SELECT id, name, price FROM products WHERE category=? AND active=1 ORDER BY id",
            (category,),
        ).fetchall()
    buttons = [
        [
            InlineKeyboardButton(
                text=f"{r['name']} — {r['price']}",
                callback_data=f"prod:{r['id']}",
            )
        ]
        for r in rows
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


async def send_stars_invoice_for_product(
    chat_id: int, product_row, details: str = "Без комментария"
):
    stars = parse_stars_price(product_row["price"])
    if not stars:
        raise ValueError("У товара не указана цена в звёздах")
    payload = json.dumps(
        {
            "product_id": int(product_row["id"]),
            "details": (details or "Без комментария")[:200],
        },
        separators=(",", ":"),
    )
    await bot.send_invoice(
        chat_id=chat_id,
        title=str(product_row["name"])[:32],
        description=f"{product_row['category']} — {product_row['name']}"[:255],
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label=str(product_row["name"])[:64], amount=stars)],
    )


async def notify_admins_order(
    order_id: int,
    user,
    category: str,
    product_name: str,
    price: str,
    details: str,
    paid_stars: int = 0,
    charge_id: str = "",
):
    if not ADMIN_IDS:
        logger.warning(
            "ADMIN_IDS не задан. Заказ №%s сохранён в базе, уведомление не отправлено.",
            order_id,
        )
        return

    who = f"@{user.username}" if user.username else "username не указан"
    if paid_stars > 0:
        pay_line = (
            f"\nОплата: <b>{paid_stars} ⭐ (XTR)</b>\n"
            f"Charge ID: <code>{html.escape(charge_id)}</code>"
        )
    else:
        pay_line = "\nОплата: <b>Заявка без списания</b>"

    msg = (
        f"🛒 <b>Новая заявка №{order_id}</b>\n"
        f"Товар: {html.escape(product_name)}\n"
        f"Категория: {html.escape(category)}\n"
        f"Цена: {html.escape(price)}\n"
        f"Клиент: {html.escape(user.full_name)} ({who})\n"
        f"ID: <code>{user.id}</code>\n"
        f"Комментарий: {html.escape(details[:1500])}"
        f"{pay_line}\n\n"
        f"<a href='tg://user?id={user.id}'>Написать клиенту</a>"
    )
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, msg, parse_mode="HTML")
        except Exception as e:
            logger.warning("Не удалось отправить уведомление админу %s: %s", aid, e)


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Добро пожаловать! Выбери категорию товара.\n\n"
        "После выбора можно оплатить звёздами или отправить заявку менеджеру.",
        reply_markup=kb_categories(),
    )


@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(
        f"Твой Telegram ID: <code>{message.from_user.id}</code>",
        parse_mode="HTML",
    )


@dp.message(Command("admin"))
async def admin_link(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return await message.answer("Нет доступа.")
    url_text = (WEBAPP_URL + "/") if WEBAPP_URL else "URL твоего сервера/хостинга"
    await message.answer(
        f"Админ-панель: <code>{html.escape(url_text)}</code>",
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "home")
async def home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("Выбери категорию:", reply_markup=kb_categories())
    await call.answer()


@dp.callback_query(F.data.startswith("cat:"))
async def category(call: CallbackQuery):
    cat = call.data[4:]
    await call.message.edit_text(
        f"Категория: {html.escape(cat)}\nВыбери позицию:",
        reply_markup=kb_products(cat),
        parse_mode="HTML",
    )
    await call.answer()


@dp.callback_query(F.data.startswith("prod:"))
async def product(call: CallbackQuery, state: FSMContext):
    pid = int(call.data.split(":")[1])
    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (pid,)
        ).fetchone()
    if not p:
        await call.answer("Эта позиция сейчас недоступна.", show_alert=True)
        return
    await state.update_data(product_id=pid)
    await state.set_state(OrderForm.details)
    await call.message.answer(
        f"Вы выбрали: <b>{html.escape(p['name'])}</b>\n"
        f"Цена: <b>{html.escape(p['price'])}</b>\n\n"
        "Напиши одним сообщением, что нужно учесть в заказе. Если дополнительных пожеланий нет, напиши «Без комментария».",
        parse_mode="HTML",
    )
    await call.answer()


@dp.message(OrderForm.details)
async def create_order_choice(message: Message, state: FSMContext):
    data = await state.get_data()
    pid = data.get("product_id")
    details = (message.text or "").strip()[:1500] or "Без комментария"

    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (pid,)
        ).fetchone()
    if not p:
        await state.clear()
        return await message.answer(
            "Позиция уже недоступна. Нажми /start и выбери другую."
        )

    await state.clear()
    pending_details[message.from_user.id] = details
    stars = parse_stars_price(p["price"])
    rows = [
        [
            InlineKeyboardButton(
                text="📩 Отправить заявку (без оплаты)",
                callback_data=f"req:{p['id']}",
            )
        ]
    ]
    if stars:
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    text=f"⭐ Оплатить {stars} звёзд",
                    callback_data=f"paystars:{p['id']}",
                )
            ],
        )

    await message.answer(
        f"Позиция: <b>{html.escape(p['name'])}</b> ({html.escape(p['price'])})\n"
        f"Комментарий: <i>{html.escape(details)}</i>\n\n"
        "Выбери способ оформления:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.callback_query(F.data.startswith("req:"))
async def submit_unpaid_request(call: CallbackQuery):
    pid = int(call.data.split(":")[1])
    u = call.from_user
    details = pending_details.pop(u.id, "Без комментария")
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (pid,)
        ).fetchone()
        if not p:
            await call.answer("Позиция уже недоступна.", show_alert=True)
            return
        cur = c.execute(
            """
            INSERT INTO orders(user_id, username, full_name, category, product, price, details, status, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, 'Новая', ?)
            """,
            (
                u.id,
                u.username or "",
                u.full_name,
                p["category"],
                p["name"],
                p["price"],
                details,
                now_str,
            ),
        )
        order_id = cur.lastrowid

    await call.message.answer(
        f"✅ Заявка №{order_id} создана. Менеджер свяжется с тобой в личке."
    )
    await notify_admins_order(
        order_id=order_id,
        user=u,
        category=p["category"],
        product_name=p["name"],
        price=p["price"],
        details=details,
    )
    await call.answer()


@dp.callback_query(F.data.startswith("paystars:"))
async def start_stars_payment(call: CallbackQuery):
    pid = int(call.data.split(":")[1])
    u = call.from_user
    details = pending_details.get(u.id, "Без комментария")

    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (pid,)
        ).fetchone()
    if not p:
        await call.answer("Позиция недоступна.", show_alert=True)
        return

    try:
        await send_stars_invoice_for_product(call.message.chat.id, p, details)
        await call.answer("Счёт на оплату звёздами отправлен")
    except Exception as exc:
        logger.warning("Ошибка отправки счёта: %s", exc)
        await call.answer("Не удалось выставить счёт в звёздах", show_alert=True)


@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    try:
        payload = json.loads(pre_checkout_query.invoice_payload)
        pid = int(payload.get("product_id", 0))
        with db() as c:
            p = c.execute(
                "SELECT * FROM products WHERE id=? AND active=1", (pid,)
            ).fetchone()
        expected = parse_stars_price(p["price"]) if p else None
        if not p or not expected or int(pre_checkout_query.total_amount) != expected:
            await pre_checkout_query.answer(
                ok=False, error_message="Товар недоступен или цена изменилась."
            )
            return
        await pre_checkout_query.answer(ok=True)
    except Exception as exc:
        logger.exception("Ошибка pre_checkout_query: %s", exc)
        await pre_checkout_query.answer(ok=False, error_message="Ошибка проверки платежа.")


@dp.message(F.successful_payment)
async def on_successful_payment(message: Message):
    sp = message.successful_payment
    u = message.from_user
    if not sp or not u:
        return

    try:
        payload = json.loads(sp.invoice_payload)
        pid = int(payload.get("product_id", 0))
        details = str(payload.get("details", "Без комментария"))
    except Exception:
        pid = 0
        details = "Без комментария"

    pending_details.pop(u.id, None)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with db() as c:
        dup = c.execute(
            "SELECT id FROM orders WHERE telegram_payment_charge_id=?",
            (sp.telegram_payment_charge_id,),
        ).fetchone()
        if dup:
            return

        p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        cat = p["category"] if p else "Каталог"
        prod_name = p["name"] if p else f"Позиция #{pid}"
        price_str = p["price"] if p else f"{sp.total_amount} звёзд"

        cur = c.execute(
            """
            INSERT INTO orders(
                user_id, username, full_name, category, product, price,
                details, stars_amount, telegram_payment_charge_id, status, created_at
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'Оплачена (⭐)', ?)
            """,
            (
                u.id,
                u.username or "",
                u.full_name,
                cat,
                prod_name,
                price_str,
                details,
                int(sp.total_amount),
                sp.telegram_payment_charge_id,
                now_str,
            ),
        )
        order_id = cur.lastrowid

    await message.answer(
        f"✅ Оплата {sp.total_amount} ⭐ прошла! Заявка №{order_id} принята, менеджер свяжется с тобой в личке."
    )
    await notify_admins_order(
        order_id=order_id,
        user=u,
        category=cat,
        product_name=prod_name,
        price=price_str,
        details=details,
        paid_stars=int(sp.total_amount),
        charge_id=sp.telegram_payment_charge_id,
    )


@dp.message()
async def fallback(message: Message):
    await message.answer("Нажми /start, чтобы открыть каталог.")


security = HTTPBasic()


def check_auth(credentials: HTTPBasicCredentials):
    good_user = secrets.compare_digest(credentials.username.encode(), b"admin")
    good_pass = secrets.compare_digest(
        credentials.password.encode(), ADMIN_PASSWORD.encode()
    )
    if not (good_user and good_pass):
        raise HTTPException(
            status_code=401,
            detail="Неверный логин или пароль",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True


def page(body: str) -> str:
    head = 
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Админ-панель</title><style>"
        "*{box-sizing:border-box}body{margin:0;background:#101012;color:#eee;font:15px Arial,sans-serif}"
        "main{max-width:1100px;margin:35px auto;padding:0 16px}h1{font-size:26px}h2{font-size:19px;margin-top:30px}"
        ".card{background:#1b1b1f;border:1px solid #333338;border-radius:14px;padding:16px;margin:12px 0}"
        "input,select{background:#111114;color:#eee;border:1px solid #45454b;border-radius:8px;padding:10px;margin:4px;max-width:100%}"
        "button{background:#eee;color:#111;border:0;border-radius:8px;padding:10px 14px;cursor:pointer;margin:4px}"
        "button.secondary{background:#303036;color:#eee}table{width:100%;border-collapse:collapse}"
        "td,th{text-align:left;padding:9px;border-bottom:1px solid #38383d;vertical-align:top}"
        ".muted{color:#aaa}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}"
        "a{color:#ddd}.danger{background:#4b2222;color:white}"
        "@media(max-width:700pxtd,th{padding:6px}}"
        "</style></head><body><main>"
    )
    return head + body + "</main></body></html>"


async def run_bot():
    while True:
        try:
            await dp.start_polling(bot)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Сбой polling бота, повтор через 5с: %s", exc)
            await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    bot_task = asyncio.create_task(run_bot())
    try:
        yield
    finally:
        bot_task.cancel()
        try:
            await bot_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Shop & Admin", lifespan=lifespan)


class WebAppInvoiceReq(BaseModel):
    init_data: str = Field(..., min_length=1)
    product_id: int = Field(..., gt=0)
    details: str = Field(default="Без комментария", max_length=200)


class WebAppOrderReq(BaseModel):
    init_data: str = Field(..., min_length=1)
    product_id: int = Field(..., gt=0)
    details: str = Field(default="Без комментария", max_length=1500)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/products")
async def api_products():
    with db() as c:
        rows = c.execute(
            "SELECT id, category, name, price FROM products WHERE active=1 ORDER BY id"
        ).fetchall()
    items = []
    for r in rows:
        item = dict(r)
        item["stars"] = parse_stars_price(item["price"])
        items.append(item)
    return {"products": items}


@app.post("/api/webapp/stars-invoice")
async def api_webapp_stars_invoice(body: WebAppInvoiceReq):
    verified = verify_init_data(body.init_data, BOT_TOKEN)
    if not verified or "user_data" not in verified:
        raise HTTPException(401, "Невалидный initData")
    uid = int(verified["user_data"]["id"])
    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (body.product_id,)
        ).fetchone()
    if not p:
        raise HTTPException(404, "Товар не найден")
    try:
        await send_stars_invoice_for_product(uid, p, body.details)
    except Exception as exc:
        logger.exception("Ошибка отправки счёта из WebApp: %s", exc)
        raise HTTPException(400, str(exc))
    return JSONResponse({"ok": True, "message": "Счёт на оплату звёздами отправлен в чат"})


@app.post("/api/webapp/request-order")
async def api_webapp_request_order(body: WebAppOrderReq):
    verified = verify_init_data(body.init_data, BOT_TOKEN)
    if not verified or "user_data" not in verified:
        raise HTTPException(401, "Невалидный initData")
    u_data = verified["user_data"]
    uid = int(u_data["id"])
    username = str(u_data.get("username") or "")
    parts = [x for x in [u_data.get("first_name"), u_data.get("last_name")] if x]
    full_name = str(" ".join(parts) or username or f"User {uid}")
    details = (body.details or "").strip()[:1500] or "Без комментария"
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (body.product_id,)
        ).fetchone()
        if not p:
            raise HTTPException(404, "Товар не найден")
        cur = c.execute(
            """
            INSERT INTO orders(user_id, username, full_name, category, product, price, details, status, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, 'Новая', ?)
            """,
            (
                uid,
                username,
                full_name,
                p["category"],
                p["name"],
                p["price"],
                details,
                now_str,
            ),
        )
        order_id = cur.lastrowid

    class MiniUser:
        def __init__(self, i, un, fn):
            self.id = i
            self.username = un
            self.full_name = fn

    await notify_admins_order(
        order_id=order_id,
        user=MiniUser(uid, username, full_name),
        category=p["category"],
        product_name=p["name"],
        price=p["price"],
        details=details,
    )
    return JSONResponse({"ok": True, "order_id": order_id, "message": f"Заявка №{order_id} создана"})


@app.get("/app", response_class=HTMLResponse)
async def webapp_page(_: Request):
    return (
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Магазин</title>"
        "<script src='https://telegram.org/js/telegram-web-app.js'></script>"
        "<style>"
        "*{box-sizing:border-box}body{margin:0;background:#101012;color:#eee;font:15px Arial,sans-serif;padding:16px}"
        ".top{display:flex;justify-content:space-between;align-items:center;margin-bottom:12px}"
        ".cats{display:flex;gap:8px;overflow-x:auto;padding-bottom:6px;margin-bottom:12px}"
        ".cat{background:#1b1b1f;color:#ccc;border:1px solid #333338;border-radius:20px;padding:7px 14px;cursor:pointer;white-space:nowrap}"
        ".cat.active{background:#eee;color:#111;border-color:#eee;font-weight:700}"
        "input{width:100%;background:#1b1b1f;color:#eee;border:1px solid #333338;border-radius:10px;padding:11px;margin-bottom:12px}"
        ".card{background:#1b1b1f;border:1px solid #333338;border-radius:14px;padding:14px;margin-bottom:10px}"
        ".row{display:flex;justify-content:space-between;gap:10px;align-items:center}"
        ".btns{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}"
        "button{background:#eee;color:#111;border:0;border-radius:9px;padding:9px 13px;cursor:pointer;font-weight:600}"
        "button.sec{background:#303036;color:#eee}.muted{color:#aaa;font-size:13px}"
        "</style></head><body>"
        "<div class='top'><h2 style='margin:0'>Каталог</h2><span class='muted'>⭐ Stars & Заявки</span></div>"
        "<div class='cats' id='cats'></div>"
        "<input id='details' placeholder='Комментарий к заказу (необязательно)' maxlength='1500'>"
        "<div id='list'>Загрузка...</div>"
        "<p class='muted' id='status'></p>"
        "<script>"
        "const tg=window.Telegram.WebApp;tg.ready();tg.expand();"
        "let products=[],activeCat='Все';"
        "const catsEl=document.getElementById('cats'),listEl=document.getElementById('list'),statusEl=document.getElementById('status');"
        "function renderCats(){"
        "const uniq=['Все',...new Set(products.map(p=>p.category))];catsEl.innerHTML='';"
        "for(const c of uniq){const b=document.createElement('button');b.type='button';"
        "b.className='cat'+(c===activeCat?' active':'');b.textContent=c;"
        "b.onclick=()=>{activeCat=c;renderCats();renderList();};catsEl.appendChild(b);}}"
        "async function callApi(url,productId){"
        "if(!tg.initData){statusEl.textContent='Открой внутри Telegram.';return;}"
        "statusEl.textContent='Отправляем...';"
        "const det=document.getElementById('details').value.trim()||'Без комментария';"
        "const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({init_data:tg.initData,product_id:productId,details:det})});"
        "const d=await r.json();statusEl.textContent=d.message||d.detail||'Готово';"
        "if(r.ok)setTimeout(()=>tg.close(),900);}"
        "function renderList(){"
        "const items=activeCat==='Все'?products:products.filter(p=>p.category===activeCat);listEl.innerHTML='';"
        "for(const p of items){const div=document.createElement('div');div.className='card';"
        "div.innerHTML=`<div class='row'><div><strong>${p.name}</strong><div class='muted'>${p.category}</div></div><strong>${p.price}</strong></div><div class='btns'></div>`;"
        "const btns=div.querySelector('.btns');"
        "if(p.stars){const b1=document.createElement('button');b1.type='button';b1.textContent=`⭐ Оплатить ${p.stars} звёзд`;"
        "b1.onclick=()=>callApi('/api/webapp/stars-invoice',p.id);btns.appendChild(b1);}"
        "const b2=document.createElement('button');b2.type='button';b2.className='sec';b2.textContent='📩 Заявка';"
        "b2.onclick=()=>callApi('/api/webapp/request-order',p.id);btns.appendChild(b2);listEl.appendChild(div);}}"
        "(async()=>{try{const r=await fetch('/api/products');const d=await r.json();"
        "products=d.products||[];renderCats();renderList();}catch(_){listEl.textContent='Ошибка загрузки каталога';}})();"
        "</script></body></html>"
    )


def _render_product_row(r) -> str:
    cat_v = html.escape(r["category"], quote=True)
    name_v = html.escape(r["name"], quote=True)
    price_v = html.escape(r["price"], quote=True)
    active_txt = "Вкл." if r["active"] else "Выкл."
    return (
        f"<tr>"
        f"<td>{r['id']}</td>"
        f"<td>{html.escape(r['category'])}</td>"
        f"<td>{html.escape(r['name'])}</td>"
        f"<td>{html.escape(r['price'])}</td>"
        f"<td>{active_txt}</td>"
        f"<td>"
        f"<form class='row' method='post' action='/product/{r['id']}/edit'>"
        f"<input name='category' value='{cat_v}' required>"
        f"<input name='name' value='{name_v}' required>"
        f"<input name='price' value='{price_v}' required>"
        f"<button>Сохранить</button></form>"
        f"<form method='post' action='/product/{r['id']}/toggle'><button class='secondary'>Вкл/выкл</button></form>"
        f"<form method='post' action='/product/{r['id']}/delete'><button class='danger'>Удалить</button></form>"
        f"</td></tr>"
    )


def _render_order_row(r) -> str:
    stars_html = (
        f"<br><span class='muted'>⭐ {r['stars_amount']}</span>"
        if r["stars_amount"]
        else ""
    )
    charge_html = (
        f"<br><span class='muted'>Charge: {html.escape(r['telegram_payment_charge_id'])}</span>"
        if r["telegram_payment_charge_id"]
        else ""
    )
    statuses = ["Новая", "Оплачена (⭐)", "В работе", "Выполнена", "Отменена", "Возвращена"]
    opts = []
    for s in statuses:
        sel = " selected" if s == r["status"] else ""
        opts.append(f"<option{sel}>{html.escape(s)}</option>")
    refund_html = (
        f"<form method='post' action='/order/{r['id']}/refund'><button class='danger'>Вернуть ⭐</button></form>"
        if r["telegram_payment_charge_id"] and r["status"] != "Возвращена"
        else ""
    )
    return (
        f"<tr>"
        f"<td>#{r['id']}<br><span class='muted'>{html.escape(r['created_at'])}</span></td>"
        f"<td>{html.escape(r['product'])}<br>{html.escape(r['price'])}{stars_html}</td>"
        f"<td>{html.escape(r['full_name'] or '')}<br>@{html.escape(r['username'] or '—')}<br>ID: {r['user_id']}</td>"
        f"<td>{html.escape(r['details'] or '')}{charge_html}</td>"
        f"<td><form method='post' action='/order/{r['id']}/status'><select name='status'>{''.join(opts)}</select><button>Обновить</button></form>{refund_html}</td>"
        f"</tr>"
    )


@app.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request, credentials: HTTPBasicCredentials = Depends(security)
):
    check_auth(credentials)
    with db() as c:
        products = c.execute("SELECT * FROM products ORDER BY category, id").fetchall()
        orders = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 100").fetchall()
        total = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        stars_sum = (
            c.execute(
                "SELECT COALESCE(SUM(stars_amount), 0) FROM orders WHERE status != 'Возвращена'"
            ).fetchone()[0]
            or 0
        )

    p_rows = "".join(_render_product_row(r) for r in products)
    o_rows = "".join(_render_order_row(r) for r in orders)

    body = (
        "<h1>Админ-панель магазина</h1>"
        f"<p class='muted'>Всего заявок: {total} · Оплачено звёздами: {stars_sum} ⭐. Новые заявки также приходят в Telegram.</p>"
        "<section class='card'><h2>Добавить товар</h2><form class='row' method='post' action='/product/add'>"
        "<input name='category' placeholder='Категория' required>"
        "<input name='name' placeholder='Название товара' required>"
        "<input name='price' placeholder='Цена, например 50 звёзд' required>"
        "<button>Добавить</button></form></section>"
        "<h2>Каталог и цены</h2><div class='card' style='overflow:auto'><table>"
        "<tr><th>ID</th><th>Категория</th><th>Товар</th><th>Цена</th><th>Статус</th><th>Управление</th></tr>"
        f"{p_rows}</table></div>"
        "<h2>Последние заявки</h2><div class='card' style='overflow:auto'><table>"
        "<tr><th>Заказ</th><th>Позиция</th><th>Клиент</th><th>Комментарий</th><th>Статус</th></tr>"
        f"{o_rows}</table></div>"
    )
    return HTMLResponse(page(body))


@app.post("/product/add")
async def add_product(
    category: str = Form(...),
    name: str = Form(...),
    price: str = Form(...),
    credentials: HTTPBasicCredentials = Depends(security),
):
    check_auth(credentials)
    with db() as c:
        c.execute(
            "INSERT INTO products(category, name, price) VALUES(?, ?, ?)",
            (category.strip(), name.strip(), price.strip()),
        )
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/edit")
async def edit_product(
    pid: int,
    category: str = Form(...),
    name: str = Form(...),
    price: str = Form(...),
    credentials: HTTPBasicCredentials = Depends(security),
):
    check_auth(credentials)
    with db() as c:
        c.execute(
            "UPDATE products SET category=?, name=?, price=? WHERE id=?",
            (category.strip(), name.strip(), price.strip(), pid),
        )
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/toggle")
async def toggle_product(pid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("UPDATE products SET active=1-active WHERE id=?", (pid,))
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/delete")
async def delete_product(pid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("DELETE FROM products WHERE id=?", (pid,))
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/order/{oid}/status")
async def order_status(
    oid: int,
    status: str = Form(...),
    credentials: HTTPBasicCredentials = Depends(security),
):
    check_auth(credentials)
    allowed = {"Новая", "Оплачена (⭐)", "В работе", "Выполнена", "Отменена", "Возвращена"}
    if status not in allowed:
        raise HTTPException(400, "Недопустимый статус")
    with db() as c:
        c.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/order/{oid}/refund")
async def refund_order(oid: int, credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        order = c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
    if not order:
        raise HTTPException(404, "Заказ не найден")
    if not order["telegram_payment_charge_id"]:
        raise HTTPException(400, "Заказ не оплачен через Telegram Stars")

    ok = await bot.refund_star_payment(
        user_id=int(order["user_id"]),
        telegram_payment_charge_id=str(order["telegram_payment_charge_id"]),
    )
    if not ok:
        raise HTTPException(502, "Telegram отклонил возврат звёзд")

    with db() as c:
        c.execute("UPDATE orders SET status='Возвращена' WHERE id=?", (oid,))
    try:
        await bot.send_message(
            chat_id=int(order["user_id"]),
            text=f"Возврат <b>{order['stars_amount']} ⭐</b> по заявке №{oid} выполнен.",
            parse_mode="HTML",
        )
    except Exception:
        pass
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


async def main():
    init_db()
    config = uvicorn.Config(app, host=ADMIN_HOST, port=ADMIN_PORT, log_level="info")
    server = uvicorn.Server(config)
    await asyncio.gather(run_bot(), server.serve())


if __name__ == "__main__":
    asyncio.run(main())
