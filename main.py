import asyncio, os, sqlite3, secrets, html
from datetime import datetime
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from fastapi import FastAPI, Request, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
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
    await message.answer("Админ-панель доступна по адресу сайта, на котором запущен бот. Открой URL панели из настроек хостинга.")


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
        text = message.text or ""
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
                text[:1500],
                datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC"),
            )
        )
        order_id = cur.lastrowid
    await state.clear()
    await message.answer(f"✅ Заявка №{order_id} создана. Менеджер свяжется с тобой в личке.")
    if ADMIN_IDS:
        who = f"@{u.username}" if u.username else "username не указан"
        msg = (
            f"🛒 <b>Новая заявка №{order_id}</b>\n"
            f"Товар: {html.escape(p['name'])}\nКатегория: {html.escape(p['category'])}\n"
            f"Цена: {html.escape(p['price'])}\nКлиент: {html.escape(u.full_name)} ({who})\n"
            f"ID: <code>{u.id}</code>\nКомментарий: {html.escape(text[:1500])}\n\n"
            f"<a href='tg://user?id={u.id}'>Написать клиенту</a>"
        )
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, msg, parse_mode="HTML")
            except Exception as e:
                print(f"Не удалось отправить уведомление админу {aid}: {e}")
    else:
        print(f"ВНИМАНИЕ: ADMIN_IDS не настроен. Заказ №{order_id} сохранён в базе, но уведомление не отправлено.")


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


def page(body):
    return """<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Админ-панель</title><style>
    *{box-sizing:border-box}body{margin:0;background:#101012;color:#eee;font:15px Arial,sans-serif}
    main{max-width:1100px;margin:35px auto;padding:0 16px}h1{font-size:26px}h2{font-size:19px;margin-top:30px}
    .card{background:#1b1b1f;border:1px solid #333338;border-radius:14px;padding:16px;margin:12px 0}
    input,select{background:#111114;color:#eee;border:1px solid #45454b;border-radius:8px;padding:10px;margin:4px;max-width:100%}
    button{background:#eee;color:#111;border:0;border-radius:8px;padding:10px 14px;cursor:pointer;margin:4px}
    button.secondary{background:#303036;color:#eee}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:9px;border-bottom:1px solid #38383d;vertical-align:top}
    .muted{color:#aaa}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.tag{padding:4px 8px;border-radius:20px;background:#303036}
    a{color:#ddd}.danger{background:#4b2222;color:white}
    @mediamax-width:700pxtd,th{padding:6px}}
    </style></head><body><main>""" + body + "</main></body></html>"


app = FastAPI(title="Shop Admin")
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


def render_status_select(current_status: str) -> str:
    statuses = ["Новая", "В работе", "Выполнена", "Отменена"]
    options = []
    for s in statuses:
        sel = " selected" if s == current_status else ""
        options.append(f"<option{sel}>{s}</option>")
    return f"<select name='status'>{''.join(options)}</select>"


@app.get("/", response_class=HTMLResponse)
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
    body = f"""<h1>Админ-панель магазина</h1><p class='muted'>Всего заявок: {total}. Новые заявки также приходят в Telegram.</p>
    <section class='card'><h2>Добавить товар</h2><form class='row' method='post' action='/product/add'>
    <input name='category' placeholder='Категория' required><input name='name' placeholder='Название товара' required>
    <input name='price' placeholder='Цена, например 50 звёзд' required><button>Добавить</button></form></section>
    <h2>Каталог и цены</h2><div class='card' style='overflow:auto'><table><tr><th>ID</th><th>Категория</th><th>Товар</th><th>Цена</th><th>Статус</th><th>Управление</th></tr>{p_rows}</table></div>
    <h2>Последние заявки</h2><div class='card' style='overflow:auto'><table><tr><th>Заказ</th><th>Позиция</th><th>Клиент</th><th>Комментарий</th><th>Статус</th></tr>{o_rows}</table></div>"""
    return HTMLResponse(page(body))


@app.post("/product/add")
async def add_product(category: str = Form(...), name: str = Form(...), price: str = Form(...), credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("INSERT INTO products(category,name,price) VALUES(?,?,?)", (category.strip(), name.strip(), price.strip()))
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


@app.post("/product/{pid}/edit")
async def edit_product(pid: int, category: str = Form(...), name: str = Form(...), price: str = Form(...), credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    with db() as c:
        c.execute("UPDATE products SET category=?,name=?,price=? WHERE id=?", (category.strip(), name.strip(), price.strip(), pid))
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
async def order_status(oid: int, status: str = Form(...), credentials: HTTPBasicCredentials = Depends(security)):
    check_auth(credentials)
    if status not in {"Новая", "В работе", "Выполнена", "Отменена"}:
        raise HTTPException(400, "Недопустимый статус")
    with db() as c:
        c.execute("UPDATE orders SET status=? WHERE id=?", (status, oid))
    return RedirectResponse("/", status_code=HTTP_303_SEE_OTHER)


if __name__ == "__main__":
    init_db()
    uvicorn.run(app, host=ADMIN_HOST, port=ADMIN_PORT, log_level="info")
