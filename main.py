import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
import uvicorn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("yumup_shop")

# --- Конфигурация ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()
DB_PATH = os.getenv("DB_PATH", "data/shop.db").strip()
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)


def is_admin(user_id: Optional[int]) -> bool:
    return bool(user_id and user_id in ADMIN_IDS)


# --- База данных ---
@contextmanager
def get_db():
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15.0)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA foreign_keys=ON;")
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db() -> None:
    with get_db() as c:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'Активация Gram',
                name TEXT NOT NULL,
                stars_price INTEGER NOT NULL CHECK(stars_price > 0),
                description TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                full_name TEXT NOT NULL DEFAULT '',
                product_id INTEGER NOT NULL,
                product_name TEXT NOT NULL,
                stars_amount INTEGER NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                telegram_payment_charge_id TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'PAID',
                created_at TEXT NOT NULL
            )
            """
        )
        count = c.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()["cnt"]
        if count == 0:
            c.executemany(
                """
                INSERT INTO products (category, name, stars_price, description, active)
                VALUES (?, ?, ?, ?, 1)
                """,
                [
                    ("Активация Gram", "Активация Gram", 25, "Быстрая активация после оплаты"),
                    ("Digital", "VIP Pass", 50, "Доступ к закрытым материалам"),
                    ("Digital", "Pro Pack", 100, "Расширенный набор функций"),
                ],
            )


def get_active_product(product_id: int) -> Optional[dict]:
    with get_db() as c:
        row = c.execute(
            "SELECT * FROM products WHERE id = ? AND active = 1", (product_id,)
        ).fetchone()
        return dict(row) if row else None


def get_product_any(product_id: int) -> Optional[dict]:
    with get_db() as c:
        row = c.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
        return dict(row) if row else None


def record_paid_order(
    user_id: int,
    username: str,
    full_name: str,
    product_id: int,
    product_name: str,
    stars_amount: int,
    details: str,
    charge_id: str,
) -> tuple[int, bool]:
    now = datetime.now(timezone.utc).isoformat()
    with get_db() as c:
        existing = c.execute(
            "SELECT id FROM orders WHERE telegram_payment_charge_id = ?",
            (charge_id,),
        ).fetchone()
        if existing:
            return int(existing["id"]), False

        cur = c.execute(
            """
            INSERT INTO orders (
                user_id, username, full_name, product_id, product_name,
                stars_amount, details, telegram_payment_charge_id, status, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PAID', ?)
            """,
            (
                user_id,
                username,
                full_name,
                product_id,
                product_name,
                stars_amount,
                details,
                charge_id,
                now,
            ),
        )
        return int(cur.lastrowid), True


def set_order_status(order_id: int, status: str) -> Optional[dict]:
    with get_db() as c:
        cur = c.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        if cur.rowcount == 0:
            return None
        row = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None


def get_order_by_id(order_id: int) -> Optional[dict]:
    with get_db() as c:
        row = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        return dict(row) if row else None


async def notify_admins(text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception as exc:
            logger.warning("Не удалось уведомить админа %s: %s", admin_id, exc)


# --- Проверка initData ---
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


def authorize_admin_request(
    x_admin_key: Optional[str], x_init_data: Optional[str], query_key: Optional[str]
) -> None:
    provided_key = (x_admin_key or query_key or "").strip()
    if ADMIN_API_KEY and provided_key and hmac.compare_digest(provided_key, ADMIN_API_KEY):
        return

    if x_init_data:
        verified = verify_init_data(x_init_data, BOT_TOKEN)
        if verified and "user_data" in verified:
            uid = int(verified["user_data"].get("id", 0))
            if is_admin(uid):
                return

    raise HTTPException(status_code=403, detail="Доступ запрещён")


# --- Оплата Stars ---
async def send_stars_invoice(chat_id: int, product_id: int, details: str = "") -> None:
    product = get_active_product(product_id)
    if not product:
        raise ValueError("Товар не найден или выключен")

    clean_details = details.strip() or "Без комментария"
    payload = json.dumps(
        {"product_id": product["id"], "details": clean_details[:200]},
        separators=(",", ":"),
    )
    prices = [LabeledPrice(label=product["name"][:64], amount=int(product["stars_price"]))]

    await bot.send_invoice(
        chat_id=chat_id,
        title=product["name"][:32],
        description=(product["description"] or product["name"])[:255],
        payload=payload,
        currency="XTR",
        prices=prices,
    )


def categories_keyboard() -> InlineKeyboardMarkup:
    with get_db() as c:
        cats = [
            r["category"]
            for r in c.execute(
                "SELECT DISTINCT category FROM products WHERE active = 1 ORDER BY id"
            ).fetchall()
        ]
    rows = [
        [InlineKeyboardButton(text=cat, callback_data=f"cat:{cat}")] for cat in cats
    ]
    if WEBAPP_URL:
        rows.append(
            [
                InlineKeyboardButton(
                    text="Открыть Mini App", web_app=WebAppInfo(url=WEBAPP_URL)
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    kb = categories_keyboard()
    await message.answer("Выбери категорию:", reply_markup=kb)


@router.callback_query(F.data == "back:cats")
async def cb_back_cats(callback: CallbackQuery) -> None:
    if not callback.message:
        return
    await callback.message.edit_text("Выбери категорию:", reply_markup=categories_keyboard())
    await callback.answer()


@router.callback_query(F.data.startswith("cat:"))
async def cb_select_category(callback: CallbackQuery) -> None:
    if not callback.message:
        return
    cat = callback.data.split(":", 1)[1]
    with get_db() as c:
        items = c.execute(
            "SELECT id, name, stars_price FROM products WHERE active = 1 AND category = ? ORDER BY id",
            (cat,),
        ).fetchall()

    rows = [
        [
            InlineKeyboardButton(
                text=f"{item['name']} — {item['stars_price']} звёзд",
                callback_data=f"buy:{item['id']}",
            )
        ]
        for item in items
    ]
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="back:cats")])
    await callback.message.edit_text(
        f"Категория: <b>{html.escape(cat)}</b>\nВыбери позицию:",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("buy:"))
async def cb_buy_product(callback: CallbackQuery) -> None:
    if not callback.message:
        return
    try:
        product_id = int(callback.data.split(":", 1)[1])
        product = get_active_product(product_id)
        if not product:
            await callback.answer("Товар недоступен", show_alert=True)
            return

        await send_stars_invoice(
            chat_id=callback.message.chat.id,
            product_id=product_id,
            details="Без комментария",
        )
        await callback.message.answer(
            f"Вы выбрали: <b>{html.escape(product['name'])}</b>\n"
            f"Цена: <b>{product['stars_price']} звёзд</b>\n\n"
            f"Счёт на оплату отправлен выше. Если нужно указать пожелания — открой Mini App и напиши комментарий перед покупкой.",
            parse_mode="HTML",
        )
        await callback.answer()
    except Exception as exc:
        logger.warning("Ошибка покупки: %s", exc)
        await callback.answer("Не удалось выставить счёт", show_alert=True)


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        await message.answer("Нет доступа.")
        return

    with get_db() as c:
        stats = c.execute(
            """
            SELECT
                COUNT(*) AS orders_count,
                COALESCE(SUM(CASE WHEN status != 'REFUNDED' THEN stars_amount ELSE 0 END), 0) AS net_stars
            FROM orders
            """
        ).fetchone()
        orders = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 10").fetchall()

    lines = [
        "<b>Админ-панель YumUp</b>",
        f"Заказов: <b>{stats['orders_count']}</b> | Чистые звёзды: <b>{stats['net_stars']} ⭐</b>",
        "",
        "<b>Последние заказы:</b>",
    ]
    for o in orders:
        lines.append(
            f"#{o['id']} | <code>{o['status']}</code> | <b>{o['stars_amount']} ⭐</b> | "
            f"{html.escape(o['product_name'])} | ID <code>{o['user_id']}</code>"
        )

    kb = None
    if WEBAPP_URL:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Открыть веб-админку",
                        web_app=WebAppInfo(url=f"{WEBAPP_URL}/admin-ui"),
                    )
                ]
            ]
        )
    await message.answer("\n".join(lines), parse_mode="HTML", reply_markup=kb)


@router.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery) -> None:
    try:
        payload = json.loads(pre_checkout_query.invoice_payload)
        product_id = int(payload["product_id"])
        product = get_active_product(product_id)

        if (
            not product
            or pre_checkout_query.currency != "XTR"
            or int(pre_checkout_query.total_amount) != int(product["stars_price"])
        ):
            await pre_checkout_query.answer(
                ok=False, error_message="Товар недоступен или цена изменилась."
            )
            return

        await pre_checkout_query.answer(ok=True)
    except Exception as exc:
        logger.exception("Ошибка pre_checkout_query: %s", exc)
        await pre_checkout_query.answer(ok=False, error_message="Ошибка проверки счёта.")


@router.message(F.successful_payment)
async def on_successful_payment(message: Message) -> None:
    sp = message.successful_payment
    if not sp or not message.from_user:
        return

    try:
        payload = json.loads(sp.invoice_payload)
        product_id = int(payload.get("product_id", 0))
        details = str(payload.get("details", "Без комментария"))
    except Exception:
        product_id = 0
        details = "Без комментария"

    product = get_product_any(product_id)
    product_name = product["name"] if product else f"Item #{product_id}"

    order_id, is_new = record_paid_order(
        user_id=message.from_user.id,
        username=message.from_user.username or "",
        full_name=message.from_user.full_name or "",
        product_id=product_id,
        product_name=product_name,
        stars_amount=int(sp.total_amount),
        details=details,
        charge_id=sp.telegram_payment_charge_id,
    )

    if not is_new:
        return

    await message.answer(
        f"Оплата прошла! Заказ <b>#{order_id}</b> (<b>{html.escape(product_name)}</b> — <b>{sp.total_amount} ⭐</b>) принят в работу.",
        parse_mode="HTML",
    )

    safe_name = html.escape(message.from_user.full_name or "User")
    safe_user = html.escape(
        f"@{message.from_user.username}" if message.from_user.username else "no_username"
    )
    safe_prod = html.escape(product_name)
    safe_details = html.escape(details or "Без комментария")

    await notify_admins(
        f"<b>Новый заказ #{order_id}</b>\n"
        f"Покупатель: {safe_name} ({safe_user}, ID: <code>{message.from_user.id}</code>)\n"
        f"Позиция: {safe_prod} — <b>{sp.total_amount} ⭐</b>\n"
        f"Комментарий: {safe_details}\n"
        f"Charge ID: <code>{html.escape(sp.telegram_payment_charge_id)}</code>"
    )


# --- Запуск ---
async def run_bot() -> None:
    while True:
        try:
            logger.info("Polling бота запущен")
            await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.exception("Сбой polling бота, рестарт через 5с: %s", exc)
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


app = FastAPI(title="YumUp Stars Shop", lifespan=lifespan)


class InvoiceRequest(BaseModel):
    init_data: str = Field(..., min_length=1)
    product_id: int = Field(..., gt=0)
    details: str = Field(default="", max_length=200)


class ProductCreateRequest(BaseModel):
    category: str = Field(default="Активация Gram", min_length=1, max_length=50)
    name: str = Field(..., min_length=1, max_length=100)
    stars_price: int = Field(..., gt=0, le=100000)
    description: str = Field(default="", max_length=255)


class ProductToggleRequest(BaseModel):
    active: bool


class OrderStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(PAID|DONE|CANCELLED|REFUNDED)$")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/api/products")
async def api_products() -> dict:
    with get_db() as c:
        rows = c.execute(
            "SELECT id, category, name, stars_price, description FROM products WHERE active = 1 ORDER BY id"
        ).fetchall()
    return {"products": [dict(r) for r in rows]}


@app.post("/api/create-stars-invoice")
async def api_create_stars_invoice(body: InvoiceRequest) -> JSONResponse:
    verified = verify_init_data(body.init_data, BOT_TOKEN)
    if not verified or "user_data" not in verified:
        raise HTTPException(status_code=401, detail="Невалидный initData")

    user_id = int(verified["user_data"]["id"])
    product = get_active_product(body.product_id)
    if not product:
        raise HTTPException(status_code=404, detail="Товар недоступен")

    try:
        await send_stars_invoice(
            chat_id=user_id, product_id=body.product_id, details=body.details
        )
    except Exception as exc:
        logger.exception("Ошибка отправки счёта: %s", exc)
        raise HTTPException(status_code=500, detail="Не удалось выставить счёт")

    return JSONResponse({"ok": True, "message": "Счёт отправлен в чат"})


@app.get("/api/admin/overview")
async def api_admin_overview(
    x_admin_key: Optional[str] = Header(default=None),
    x_init_data: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> dict:
    authorize_admin_request(x_admin_key, x_init_data, key)
    with get_db() as c:
        stats = c.execute(
            """
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN status = 'PAID' THEN 1 ELSE 0 END) AS paid_orders,
                SUM(CASE WHEN status = 'DONE' THEN 1 ELSE 0 END) AS done_orders,
                COALESCE(SUM(CASE WHEN status != 'REFUNDED' THEN stars_amount ELSE 0 END), 0) AS net_stars
            FROM orders
            """
        ).fetchone()
        products = [
            dict(r) for r in c.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
        ]
        orders = [
            dict(r) for r in c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 100").fetchall()
        ]
    return {"stats": dict(stats), "products": products, "orders": orders}


@app.post("/api/admin/products")
async def api_admin_add_product(
    body: ProductCreateRequest,
    x_admin_key: Optional[str] = Header(default=None),
    x_init_data: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> dict:
    authorize_admin_request(x_admin_key, x_init_data, key)
    with get_db() as c:
        cur = c.execute(
            """
            INSERT INTO products (category, name, stars_price, description, active)
            VALUES (?, ?, ?, ?, 1)
            """,
            (body.category.strip(), body.name.strip(), body.stars_price, body.description.strip()),
        )
        row = c.execute("SELECT * FROM products WHERE id = ?", (cur.lastrowid,)).fetchone()
    return {"ok": True, "product": dict(row)}


@app.patch("/api/admin/products/{product_id}")
async def api_admin_toggle_product(
    product_id: int,
    body: ProductToggleRequest,
    x_admin_key: Optional[str] = Header(default=None),
    x_init_data: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> dict:
    authorize_admin_request(x_admin_key, x_init_data, key)
    with get_db() as c:
        cur = c.execute(
            "UPDATE products SET active = ? WHERE id = ?",
            (1 if body.active else 0, product_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Товар не найден")
        row = c.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    return {"ok": True, "product": dict(row)}


@app.patch("/api/admin/orders/{order_id}/status")
async def api_admin_order_status(
    order_id: int,
    body: OrderStatusRequest,
    x_admin_key: Optional[str] = Header(default=None),
    x_init_data: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> dict:
    authorize_admin_request(x_admin_key, x_init_data, key)
    updated = set_order_status(order_id, body.status)
    if not updated:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    return {"ok": True, "order": updated}


@app.post("/api/admin/orders/{order_id}/refund")
async def api_admin_refund_order(
    order_id: int,
    x_admin_key: Optional[str] = Header(default=None),
    x_init_data: Optional[str] = Header(default=None),
    key: Optional[str] = Query(default=None),
) -> dict:
    authorize_admin_request(x_admin_key, x_init_data, key)
    order = get_order_by_id(order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order["status"] == "REFUNDED":
        return {"ok": True, "order": order, "message": "Уже возвращён"}
    if not order["telegram_payment_charge_id"]:
        raise HTTPException(status_code=400, detail="Нет charge_id для возврата")

    ok = await bot.refund_star_payment(
        user_id=int(order["user_id"]),
        telegram_payment_charge_id=str(order["telegram_payment_charge_id"]),
    )
    if not ok:
        raise HTTPException(status_code=502, detail="Telegram отклонил возврат звёзд")

    updated = set_order_status(order_id, "REFUNDED")
    try:
        await bot.send_message(
            chat_id=int(order["user_id"]),
            text=f"Возврат <b>{order['stars_amount']} ⭐</b> по заказу <b>#{order_id}</b> выполнен.",
            parse_mode="HTML",
        )
    except Exception:
        pass
    return {"ok": True, "order": updated, "message": "Звёзды возвращены"}


@app.get("/", response_class=HTMLResponse)
async def storefront_page(_: Request) -> str:
    return """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>YumUp — Магазин</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg: #0e1015;
      --card: #171a22;
      --card-2: #1e232e;
      --border: #2a303f;
      --text: #f5f7fb;
      --muted: #9aa3b2;
      --accent: #3b82f6;
      --gold: #fbbf24;
    }
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      margin: 0;
      padding: 16px;
      background: var(--bg);
      color: var(--text);
    }
    .header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 14px;
    }
    .title { font-size: 20px; font-weight: 700; margin: 0; }
    .badge {
      background: rgba(251, 191, 36, 0.14);
      color: var(--gold);
      border: 1px solid rgba(251, 191, 36, 0.35);
      padding: 5px 10px;
      border-radius: 999px;
      font-size: 13px;
      font-weight: 600;
    }
    .cats {
      display: flex;
      gap: 8px;
      overflow-x: auto;
      padding-bottom: 6px;
      margin-bottom: 12px;
    }
    .cat-btn {
      background: var(--card);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 7px 14px;
      font-size: 13px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
    }
    .cat-btn.active {
      background: var(--accent);
      color: #fff;
      border-color: var(--accent);
    }
    .input {
      width: 100%;
      padding: 12px 14px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text);
      font-size: 14px;
      margin-bottom: 14px;
      outline: none;
    }
    .input:focus { border-color: var(--accent); }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 14px;
      margin-bottom: 12px;
    }
    .top {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
    }
    .name { font-size: 16px; font-weight: 700; }
    .desc { color: var(--muted); font-size: 13px; margin-top: 4px; }
    .price {
      background: var(--card-2);
      color: var(--gold);
      padding: 6px 10px;
      border-radius: 10px;
      font-weight: 700;
      font-size: 14px;
      white-space: nowrap;
    }
    .buy-btn {
      margin-top: 12px;
      width: 100%;
      padding: 11px 14px;
      border: 0;
      border-radius: 12px;
      background: var(--accent);
      color: #fff;
      font-size: 14px;
      font-weight: 700;
      cursor: pointer;
    }
    .buy-btn:disabled { opacity: 0.55; cursor: not-allowed; }
    .status {
      color: var(--muted);
      font-size: 13px;
      margin-top: 8px;
      min-height: 18px;
    }
  </style>
</head>
<body>
  <div class="header">
    <h1 class="title">Каталог</h1>
    <div class="badge">Оплата в ⭐</div>
  </div>

  <div class="cats" id="cats"></div>

  <input
    id="details"
    class="input"
    type="text"
    maxlength="200"
    placeholder="Напиши пожелания к заказу или «Без комментария»"
  />

  <div id="list">Загрузка...</div>
  <div id="status" class="status"></div>

  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();
    tg.expand();

    let allProducts = [];
    let activeCategory = "Все";

    const catsEl = document.getElementById("cats");
    const listEl = document.getElementById("list");
    const statusEl = document.getElementById("status");
    const detailsEl = document.getElementById("details");

    function renderCats() {
      const unique = ["Все", ...new Set(allProducts.map(p => p.category || "Другое"))];
      catsEl.innerHTML = "";
      for (const cat of unique) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "cat-btn" + (cat === activeCategory ? " active" : "");
        btn.textContent = cat;
        btn.addEventListener("click", () => {
          activeCategory = cat;
          renderCats();
          renderProducts();
        });
        catsEl.appendChild(btn);
      }
    }

    async function buy(productId, btn) {
      if (!tg.initData) {
        statusEl.textContent = "Открой магазин внутри Telegram.";
        return;
      }
      btn.disabled = true;
      statusEl.textContent = "Отправляем счёт в чат...";
      const comment = detailsEl.value.trim() || "Без комментария";
      try {
        const res = await fetch("/api/create-stars-invoice", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            init_data: tg.initData,
            product_id: productId,
            details: comment
          })
        });
        const data = await res.json();
        if (!res.ok) {
          statusEl.textContent = data.detail || "Ошибка создания счёта";
          btn.disabled = false;
          return;
        }
        statusEl.textContent = data.message;
        tg.close();
      } catch (_) {
        statusEl.textContent = "Ошибка сети";
        btn.disabled = false;
      }
    }

    function renderProducts() {
      const filtered = activeCategory === "Все"
        ? allProducts
        : allProducts.filter(p => (p.category || "Другое") === activeCategory);

      listEl.innerHTML = "";
      if (!filtered.length) {
        listEl.innerHTML = '<div class="card desc">В этой категории пока нет позиций.</div>';
        return;
      }

      for (const p of filtered) {
        const card = document.createElement("div");
        card.className = "card";
        card.innerHTML = `
          <div class="top">
            <div>
              <div class="name">${p.name}</div>
              <div class="desc">${p.description || "Категория: " + p.category}</div>
            </div>
            <div class="price">${p.stars_price} ⭐</div>
          </div>
          <button type="button" class="buy-btn">Купить за ${p.stars_price} ⭐</button>
        `;
        card.querySelector("button").addEventListener("click", (e) => buy(p.id, e.currentTarget));
        listEl.appendChild(card);
      }
    }

    async function load() {
      try {
        const res = await fetch("/api/products");
        const data = await res.json();
        if (!res.ok) {
          listEl.textContent = data.detail || "Ошибка загрузки";
          return;
        }
        allProducts = data.products || [];
        renderCats();
        renderProducts();
      } catch (_) {
        listEl.textContent = "Не удалось загрузить каталог";
      }
    }

    load();
  </script>
</body>
</html>
"""


@app.get("/admin-ui", response_class=HTMLResponse)
async def admin_ui_page(_: Request) -> str:
    return """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Админка — YumUp</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    body { font-family: system-ui, sans-serif; margin: 16px; background: #0e1015; color: #f5f7fb; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-bottom: 16px; }
    .stat { background: #171a22; border: 1px solid #2a303f; border-radius: 12px; padding: 12px; }
    .stat .v { font-size: 20px; font-weight: 700; color: #fbbf24; }
    .card { background: #171a22; border: 1px solid #2a303f; border-radius: 14px; padding: 14px; margin-bottom: 14px; }
    input, select, button { padding: 9px 11px; border-radius: 10px; border: 1px solid #2a303f; background: #10131a; color: #fff; }
    button { background: #3b82f6; border: 0; font-weight: 600; cursor: pointer; }
    button.warn { background: #b45309; }
    button.gray { background: #374151; }
    .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; }
    .item { border-top: 1px solid #2a303f; padding: 10px 0; display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
    .muted { color: #9aa3b2; font-size: 13px; }
  </style>
</head>
<body>
  <h2>Админка YumUp</h2>

  <div class="card">
    <div class="row">
      <input id="apiKey" type="password" placeholder="ADMIN_API_KEY (если открыто не из Mini App админа)" style="flex:1; min-width:220px;" />
      <button id="refreshBtn" type="button">Обновить</button>
    </div>
    <div id="msg" class="muted"></div>
  </div>

  <div class="grid" id="stats"></div>

  <div class="card">
    <h3>Добавить позицию</h3>
    <div class="row">
      <input id="pCat" type="text" value="Активация Gram" placeholder="Категория" style="width:160px;" />
      <input id="pName" type="text" placeholder="Название" style="flex:1; min-width:150px;" />
      <input id="pPrice" type="number" min="1" placeholder="Звёзд" style="width:100px;" />
      <input id="pDesc" type="text" placeholder="Описание" style="flex:1; min-width:160px;" />
      <button id="addProdBtn" type="button">Добавить</button>
    </div>
  </div>

  <div class="card">
    <h3>Позиции</h3>
    <div id="products"></div>
  </div>

  <div class="card">
    <h3>Заказы</h3>
    <div id="orders"></div>
  </div>

  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();

    const apiKeyInput = document.getElementById("apiKey");
    const msgEl = document.getElementById("msg");

    function headers() {
      const h = { "Content-Type": "application/json" };
      if (tg.initData) h["x-init-data"] = tg.initData;
      if (apiKeyInput.value.trim()) h["x-admin-key"] = apiKeyInput.value.trim();
      return h;
    }

    async function loadAll() {
      msgEl.textContent = "Загрузка...";
      const res = await fetch("/api/admin/overview", { headers: headers() });
      const data = await res.json();
      if (!res.ok) {
        msgEl.textContent = data.detail || "Ошибка доступа";
        return;
      }
      msgEl.textContent = "Данные актуальны";

      const s = data.stats;
      document.getElementById("stats").innerHTML = `
        <div class="stat"><div class="muted">Всего заказов</div><div class="v">${s.total_orders || 0}</div></div>
        <div class="stat"><div class="muted">Оплачено (PAID)</div><div class="v">${s.paid_orders || 0}</div></div>
        <div class="stat"><div class="muted">Выполнено (DONE)</div><div class="v">${s.done_orders || 0}</div></div>
        <div class="stat"><div class="muted">Чистые звёзды</div><div class="v">${s.net_stars || 0} ⭐</div></div>
      `;

      const prodEl = document.getElementById("products");
      prodEl.innerHTML = "";
      for (const p of data.products) {
        const div = document.createElement("div");
        div.className = "item";
        div.innerHTML = `
          <div>
            <strong>#${p.id} ${p.name}</strong> — <b>${p.stars_price} ⭐</b>
            <span class="muted">[${p.category}] ${p.active ? "активен" : "выключен"}</span>
            <div class="muted">${p.description || ""}</div>
          </div>
          <div>
            <button type="button" class="gray">${p.active ? "Выключить" : "Включить"}</button>
          </div>
        `;
        div.querySelector("button").addEventListener("click", async () => {
          await fetch(`/api/admin/products/${p.id}`, {
            method: "PATCH",
            headers: headers(),
            body: JSON.stringify({ active: !p.active })
          });
          loadAll();
        });
        prodEl.appendChild(div);
      }

      const ordEl = document.getElementById("orders");
      ordEl.innerHTML = "";
      for (const o of data.orders) {
        const div = document.createElement("div");
        div.className = "item";
        div.innerHTML = `
          <div>
            <div><strong>#${o.id}</strong> • <b>${o.stars_amount} ⭐</b> • <code>${o.status}</code> • ${o.product_name}</div>
            <div class="muted">User ID: ${o.user_id} (@${o.username || "-"}) • ${o.details || "-"}</div>
            <div class="muted">Charge: ${o.telegram_payment_charge_id}</div>
          </div>
          <div class="row">
            <select>
              <option value="PAID" ${o.status === "PAID" ? "selected" : ""}>PAID</option>
              <option value="DONE" ${o.status === "DONE" ? "selected" : ""}>DONE</option>
              <option value="CANCELLED" ${o.status === "CANCELLED" ? "selected" : ""}>CANCELLED</option>
              <option value="REFUNDED" ${o.status === "REFUNDED" ? "selected" : ""}>REFUNDED</option>
            </select>
            <button type="button" class="gray">Статус</button>
            ${o.status !== "REFUNDED" ? `<button type="button" class="warn">Возврат ⭐</button>` : ""}
          </div>
        `;
        const sel = div.querySelector("select");
        const btns = div.querySelectorAll("button");
        btns[0].addEventListener("click", async () => {
          await fetch(`/api/admin/orders/${o.id}/status`, {
            method: "PATCH",
            headers: headers(),
            body: JSON.stringify({ status: sel.value })
          });
          loadAll();
        });
        if (btns[1]) {
          btns[1].addEventListener("click", async () => {
            const r = await fetch(`/api/admin/orders/${o.id}/refund`, {
              method: "POST",
              headers: headers()
            });
            const d = await r.json();
            msgEl.textContent = d.message || d.detail || "Готово";
            loadAll();
          });
        }
        ordEl.appendChild(div);
      }
    }

    document.getElementById("refreshBtn").addEventListener("click", loadAll);
    document.getElementById("addProdBtn").addEventListener("click", async () => {
      const name = document.getElementById("pName").value.trim();
      const starsPrice = Number(document.getElementById("pPrice").value);
      if (!name || !starsPrice) return;
      await fetch("/api/admin/products", {
        method: "POST",
        headers: headers(),
        body: JSON.stringify({
          category: document.getElementById("pCat").value.trim() || "Активация Gram",
          name,
          stars_price: starsPrice,
          description: document.getElementById("pDesc").value.trim()
        })
      });
      document.getElementById("pName").value = "";
      document.getElementById("pPrice").value = "";
      document.getElementById("pDesc").value = "";
      loadAll();
    });

    loadAll();
  </script>
</body>
</html>
"""


async def main() -> None:
    init_db()
    config = uvicorn.Config(app, host=HOST, port=PORT, log_level="info")
    server = uvicorn.Server(config)
    await asyncio.gather(run_bot(), server.serve())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановка")
