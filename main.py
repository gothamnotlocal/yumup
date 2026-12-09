import asyncio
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
)
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.status import HTTP_303_SEE_OTHER
import uvicorn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
logger = logging.getLogger("shop")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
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
    raise RuntimeError("Укажи BOT_TOKEN в .env")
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
                "INSERT INTO products(category, name, price) VALUES(?, ?, ?)", seed
            )


def parse_stars_price(price_text: str) -> Optional[int]:
    m = re.search(r"(\d+)", price_text or "")
    if not m:
        return None
    val = int(m.group(1))
    return val if val > 0 else None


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
                text=f"{r['name']} — {r['price']}", callback_data=f"prod:{r['id']}"
            )
        ]
        for r in rows
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())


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
            "ADMIN_IDS не настроен. Заказ №%s сохранён в базе, уведомление не отправлено.",
            order_id,
        )
        return

    who = f"@{user.username}" if user.username else "username не указан"
    pay_line = (
        f"\nОплата: <b>{paid_stars} ⭐ (XTR)</b>\nCharge ID: <code>{html.escape(charge_id)}</code>"
        if paid_stars > 0
        else "\nОплата: <b>Заявка без списания</b>"
    )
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
        "После выбора оформишь заявку или оплатишь звёздами, а менеджер свяжется с тобой в личных сообщениях.",
        reply_markup=kb_categories(),
    )


@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(
        f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML"
    )


@dp.message(Command("admin"))
async def admin_link(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return await message.answer("Нет доступа.")
    await message.answer(
        "Админ-панель доступна по адресу сайта, на котором запущен бот. Открой URL панели из настроек хостинга."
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
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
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
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        await state.clear()
        return await message.answer(
            "Позиция уже недоступна. Нажми /start и выбери другую."
        )

    await state.clear()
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

    pending_details[message.from_user.id] = details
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
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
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
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
    if not p:
        await call.answer("Позиция недоступна.", show_alert=True)
        return

    stars = parse_stars_price(p["price"])
    if not stars:
        await call.answer("Для этой позиции не указана цена в звёздах.", show_alert=True)
        return

    payload = json.dumps(
        {"product_id": p["id"], "details": details[:200]}, separators=(",", ":")
    )
    await bot.send_invoice(
        chat_id=call.message.chat.id,
        title=p["name"][:32],
        description=f"{p['category']} — {p['name']}"[:255],
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label=p["name"][:64], amount=stars)],
    )
    await call.answer("Счёт на оплату звёздами отправлен")


@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    try:
        payload = json.loads(pre_checkout_query.invoice_payload)
        pid = int(payload.get("product_id", 0))
        with db() as c:
            p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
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
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Админ-панель</title><style>"
        "*{box-sizing:border-box}body{margin:0;background:#101012;color:#eee;font:15px Arial,sans-serif}"
        "main{max-width:1100px;margin:35px auto;padding:0 16px}h1{font-size:26px}h2{font-size:19px;margin-top:30px}"
        ".card{background:#1b1b1f;border:1px solid #333338;border-radius:14px;padding:16px;margin:12px 0}"
        "input,select{background:#111114;color:#eee;border:1px solid #45454b;border-radius:8px;padding:10px;margin:4px;max-width:100%}"
        "button{background:#eee;color:#111;border:0;border-radius:8px;padding:10px 14px;cursor:pointer;margin:4px}"
        "button.secondary{background:#303036;color:#eee}table{width:100%;border-collapse:collapse}"
        "td,th{text-align:left;padding:9px;border-bottom:1px solid #38383d;vertical-align:top}"
        ".muted{color:#aaa}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}"
        ".tag{padding:4px 8px;border-radius:20px;background:#303036}a{color:#ddd}.danger{background:#4b2222;color:white}"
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


app = FastAPI(title="Shop Admin", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request, credentials: HTTPBasicCredentials = Depends(security)
):
    check_auth(credentials)
    with db() as c:
        products = c.execute(
            "SELECT * FROM products ORDER BY category, id"
        ).fetchall()
        orders = c.execute(
            "SELECT * FROM orders ORDER BY id DESC LIMIT 100"
        ).fetchall()
        total = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        stars_sum = (
            c.execute(
                "SELECT COALESCE(SUM(stars_amount), 0) FROM orders WHERE status != 'Возвращена'"
            ).fetchone()[0]
            or 0
        )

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

    statuses = ["Новая", "Оплачена (⭐)", "В работе", "Выполнена", "Отменена", "Возвращена"]
    o_rows = "".join(
        f"<tr><td>#{r['id']}<br><span class='muted'>{html.escape(r['created_at'])}</span></td>"
        f"<td>{html.escape(r['product'])}<br>{html.escape(r['price'])}"
        f"{f'<br><span class=\"muted\">⭐ {r[\"stars_amount\"]}</span>' if r['stars_amount'] else ''}</td>"
        f"<td>{html.escape(r['full_name'] or '')}<br>@{html.escape(r['username'] or '—')}<br>ID: {r['user_id']}</td>"
        f"<td>{html.escape(r['details'] or '')}"
        f"{f'<br><span class=\"muted\">Charge: {html.escape(r[\"telegram_payment_charge_id\"])}</span>' if r['telegram_payment_charge_id'] else ''}</td>"
        f"<td><form method='post' action='/order/{r['id']}/status'>"
        f"<select name='status'>{''.join(f'<option {\"selected\" if s==r[\"status\"] else \"\"}>{s}</option>' for s in statuses)}</select>"
        f"<button>Обновить</button></form>"
        f"{f'<form method=\"post\" action=\"/order/{r[\"id\"]}/refund\"><button class=\"danger\">Вернуть ⭐</button></form>' if r['telegram_payment_charge_id'] and r['status'] != 'Возвращена' else ''}</td></tr>"
        for r in orders
    )

    body = (
        f"<h1>Админ-панель магазина</h1>"
        f"<p class='muted'>Всего заявок: {total} · Оплачено звёздами: {stars_sum} ⭐. Новые заявки также приходят в Telegram.</p>"
        f"<section class='card'><h2>Добавить товар</h2><form class='row' method='post' action='/product/add'>"
        f"<input name='category' placeholder='Категория' required><input name='name' placeholder='Название товара' required>"
        f"<input name='price' placeholder='Цена, например 50 звёзд' required><button>Добавить</button></form></section>"
        f"<h2>Каталог и цены</h2><div class='card' style='overflow:auto'><table><tr><th>ID</th><th>Категория</th><th>Товар</th><th>Цена</th><th>Статус</th><th>Управление</th></tr>{p_rows}</table></div>"
        f"<h2>Последние заявки</h2><div class='card' style='overflow:auto'><table><tr><th>Заказ</th><th>Позиция</th><th>Клиент</th><th>Комментарий</th><th>Статус</th></tr>{o_rows}</table></div>"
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
async def toggle_product(
    pid: int, credentials: HTTPBasicCredentials = Depends(security)
):
    check_auth(credentials)
    with db() as c:
        c.execute("UPDATE products SET active=1-active WHERE id=?", (pid,))
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/delete")
async def delete_product(
    pid: int, credentials: HTTPBasicCredentials = Depends(security)
):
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
async def refund_order(
    oid: int, credentials: HTTPBasicCredentials = Depends(security)
):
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
