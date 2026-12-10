"""
Telegram-магазин: бот + Mini App (ваш дизайн) + оплата звёздами + админка.

Всё в одном файле. Рядом с main.py должен лежать ваш HTML-файл с дизайном
(лучше назвать его webapp.html). Его содержимое не меняется — main.py лишь
подключает к нему сервер: баланс, каталог, покупки, оплату звёздами.
"""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager, closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlparse

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, MenuButtonWebApp,
    Message, PreCheckoutQuery, WebAppInfo,
)
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
import uvicorn

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("shop")

# ───────────────────────── настройки (переменные окружения) ─────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
HOST = os.getenv("ADMIN_HOST", "0.0.0.0")
PORT = int(os.getenv("PORT") or os.getenv("ADMIN_PORT") or 8080)
MANAGER_ENV = os.getenv("MANAGER_USERNAME", "").strip().lstrip("@")


def _db_path():
    if os.getenv("DB_PATH"):
        return os.getenv("DB_PATH")
    vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    if vol:
        return os.path.join(vol, "shop.sqlite3")
    return "shop.sqlite3"


DB_PATH = _db_path()


def _webapp_url():
    if os.getenv("WEBAPP_URL"):
        return os.getenv("WEBAPP_URL").strip().rstrip("/")
    dom = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    return ("https://" + dom.strip()) if dom else ""


WEBAPP_URL = _webapp_url()

if not BOT_TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в переменных окружения")
if os.getenv("RAILWAY_ENVIRONMENT") and not (os.getenv("DB_PATH") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")):
    log.warning("!!! На Railway не подключён Volume: база (баланс, сток) будет стираться при каждом деплое. "
                "Добавьте Volume и переменную DB_PATH=/data/shop.sqlite3")

BOT_USERNAME = ""  # заполняется при старте

TOPUP_OPTIONS = (100, 250, 500, 1000)           # как в дизайне
LEVELS = [(0, 0), (250, 3), (1000, 5), (3000, 8), (7000, 10)]  # (пополнено ★, скидка %)
SECTIONS = {"nums": "Номер", "mail": "Почта", "msg": "Мессенджер"}
SECTION_LABELS = {"nums": "Номера", "mail": "Почты", "msg": "Сообщения"}
REF_PERCENT = 10


# ───────────────────────── база данных ─────────────────────────
def now_s():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


@contextmanager
def rd():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    try:
        yield con
    finally:
        con.close()


@contextmanager
def tx():
    con = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except BaseException:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        con.close()


SEED = [
    ("nums", "США", "🇺🇸", 60, 90), ("nums", "Великобритания", "🇬🇧", 70, 105),
    ("nums", "Индонезия", "🇮🇩", 35, 50), ("nums", "Казахстан", "🇰🇿", 50, 75),
    ("mail", "Gmail", "", 40, 60), ("mail", "Outlook", "", 30, 45),
    ("mail", "Yandex", "", 35, 50), ("mail", "Proton", "", 45, 70),
    ("msg", "Telegram", "", 20, 30), ("msg", "WhatsApp", "", 25, 40),
    ("msg", "Viber", "", 20, 30), ("msg", "Signal", "", 30, 45),
]


def init_db():
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript("""
    CREATE TABLE IF NOT EXISTS members(
        id INTEGER PRIMARY KEY, username TEXT, full_name TEXT,
        stars INTEGER NOT NULL DEFAULT 0, gram INTEGER NOT NULL DEFAULT 0,
        spent_stars INTEGER NOT NULL DEFAULT 0, spent_gram INTEGER NOT NULL DEFAULT 0,
        topped INTEGER NOT NULL DEFAULT 0, ref_by INTEGER, ref_paid INTEGER NOT NULL DEFAULT 0,
        ref_bonus INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_seen REAL NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS catalog(
        id INTEGER PRIMARY KEY AUTOINCREMENT, section TEXT NOT NULL, name TEXT NOT NULL,
        flag TEXT NOT NULL DEFAULT '', stars INTEGER NOT NULL, gram INTEGER NOT NULL,
        active INTEGER NOT NULL DEFAULT 1, sort INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS stock(
        id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL, data TEXT NOT NULL,
        sold INTEGER NOT NULL DEFAULT 0, sold_to INTEGER, sold_at TEXT, added_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS stock_free ON stock(product_id, sold);
    CREATE TABLE IF NOT EXISTS sales(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, product_id INTEGER,
        title TEXT NOT NULL, currency TEXT NOT NULL, amount INTEGER NOT NULL,
        delivered TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS topups(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, stars INTEGER NOT NULL,
        charge_id TEXT UNIQUE NOT NULL, refunded INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS gram_requests(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, tg_username TEXT NOT NULL,
        price INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'Новая', created_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, title TEXT NOT NULL,
        detail TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS history_user ON history(user_id, id);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    con.execute("""CREATE TABLE IF NOT EXISTS categories(
        id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, subtitle TEXT NOT NULL DEFAULT '',
        icon TEXT NOT NULL DEFAULT 'star', sort INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1)""")
    for tbl, col, ddl in (("catalog", "delivery", "TEXT NOT NULL DEFAULT 'stock'"),
                          ("sales", "status", "TEXT NOT NULL DEFAULT 'Выдано'")):
        if col not in [r[1] for r in con.execute(f"PRAGMA table_info({tbl})")]:
            con.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
    if con.execute("SELECT COUNT(*) FROM catalog").fetchone()[0] == 0:
        con.executemany(
            "INSERT INTO catalog(section,name,flag,stars,gram,sort) VALUES(?,?,?,?,?,?)",
            [(s, n, f, st, g, i) for i, (s, n, f, st, g) in enumerate(SEED)])
    con.commit()
    con.close()


def get_setting(key, default=""):
    with rd() as con:
        r = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key, value):
    with tx() as con:
        con.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, str(value)))


def manager_name():
    return re.sub(r"[^A-Za-z0-9_]", "", get_setting("manager", MANAGER_ENV))


def gram_activation_price():
    try:
        return max(1, int(get_setting("gram_price", "25")))
    except ValueError:
        return 25


# ───────────────────────── цены и уровни (считаем так же, как в дизайне) ─────────────────────────
def discount_pct(topped):
    pct = 0
    for need, p in LEVELS:
        if topped >= need:
            pct = p
    return pct


def js_round(x):
    return int(math.floor(x + 0.5))


def gram_str(g):
    s = repr(g / 100)
    if s.endswith(".0"):
        s = s[:-2]
    return s.replace(".", ",")


def price_stars(base, pct):
    return js_round(base * (1 - pct / 100))


def price_gram(g, pct):
    return js_round(float(gram_str(g).replace(",", ".")) * 100 * (1 - pct / 100))


def fmt_gram(h):
    s = f"{h / 100:.2f}".rstrip("0").rstrip(".")
    return s.replace(".", ",")


def fmt_price(cur, amount):
    return f"{amount} звёзд" if cur == "stars" else f"{fmt_gram(amount)} Gram"


def to_hundredths(s):
    try:
        v = Decimal(str(s).strip().replace(",", "."))
    except InvalidOperation:
        raise ValueError("bad number")
    return int((v * 100).to_integral_value())


def mask_name(username, uid):
    u = re.sub(r"[^A-Za-z0-9_]", "", username or "")
    if len(u) >= 4:
        return "@" + u[:2] + "***" + u[-1]
    return "@id***" + str(uid)[-2:]


ICON_NAMES = {"star": "Звезда", "crown": "Корона", "gift": "Подарок", "bolt": "Молния",
              "globe": "Глобус", "key": "Ключ", "heart": "Сердце", "cart": "Корзина"}
ICONS = tuple(ICON_NAMES)


def section_names(con):
    names = dict(SECTION_LABELS)
    for c in con.execute("SELECT id,title FROM categories ORDER BY sort,id"):
        names[f"c{c['id']}"] = c["title"]
    return names


def section_prefix(con, section):
    return SECTIONS.get(section) or section_names(con).get(section, "Товар")


def valid_section(con, section):
    return section in section_names(con)


# ───────────────────────── пользователи ─────────────────────────
def ensure_member(uid, username, full_name, ref=None):
    with tx() as con:
        row = con.execute("SELECT id FROM members WHERE id=?", (uid,)).fetchone()
        if row is None:
            ref_by = None
            if ref and ref != uid and con.execute("SELECT 1 FROM members WHERE id=?", (ref,)).fetchone():
                ref_by = ref
            con.execute(
                "INSERT INTO members(id,username,full_name,ref_by,created_at,last_seen) VALUES(?,?,?,?,?,?)",
                (uid, username or "", full_name or "", ref_by, now_s(), time.time()))
        else:
            con.execute("UPDATE members SET username=?, full_name=?, last_seen=? WHERE id=?",
                        (username or "", full_name or "", time.time(), uid))


def add_history(con, uid, title, detail):
    con.execute("INSERT INTO history(user_id,title,detail,created_at) VALUES(?,?,?,?)",
                (uid, title, detail, now_s()))


# ───────────────────────── бот ─────────────────────────
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
_tasks = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def notify(uid, text, **kw):
    try:
        await bot.send_message(uid, text, parse_mode="HTML", **kw)
    except Exception as e:
        log.warning("Не удалось отправить сообщение %s: %s", uid, e)


async def notify_admins(text):
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS не задан — уведомление админам не отправлено")
    for a in ADMIN_IDS:
        await notify(a, text)


def open_kb():
    if not WEBAPP_URL.startswith("https://"):
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🛍 Открыть магазин", web_app=WebAppInfo(url=WEBAPP_URL))]])


@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    u = message.from_user
    ref = None
    arg = command.args or ""
    if arg.startswith("ref_") and arg[4:].isdigit():
        ref = int(arg[4:])
    ensure_member(u.id, u.username, u.full_name, ref)
    await message.answer(
        "Добро пожаловать! 👋\n\nВ магазине: виртуальные номера, почты, мессенджеры и активация Gram. "
        "Оплата — звёздами Telegram.\n\nНажмите кнопку ниже, чтобы открыть магазин.",
        reply_markup=open_kb())


@dp.message(Command("balance"))
async def cmd_balance(message: Message):
    u = message.from_user
    ensure_member(u.id, u.username, u.full_name)
    with rd() as con:
        m = con.execute("SELECT * FROM members WHERE id=?", (u.id,)).fetchone()
    await message.answer(f"Ваш баланс: <b>{m['stars']} ★</b> · {fmt_gram(m['gram'])} Gram",
                         parse_mode="HTML", reply_markup=open_kb())


@dp.message(Command("myid"))
async def cmd_myid(message: Message):
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@dp.message(Command("admin"))
async def cmd_admin(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return await message.answer("Нет доступа.")
    url = (WEBAPP_URL + "/admin") if WEBAPP_URL else "адрес вашего сервиса на Railway + /admin"
    await message.answer(f"Админ-панель: {url}\nЛогин: admin, пароль — ADMIN_PASSWORD из настроек Railway.")


@dp.message(Command("paysupport"))
async def cmd_paysupport(message: Message):
    m = manager_name()
    contact = f"@{m}" if m else "менеджеру магазина"
    await message.answer(f"По вопросам оплаты и возвратов напишите {contact}. Укажите, что и когда оплачивали.")


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    ok = q.currency == "XTR" and (q.invoice_payload or "").startswith("topup:")
    await q.answer(ok=ok, error_message=None if ok else "Этот платёж сейчас недоступен.")


def credit_topup(uid, username, full_name, stars, charge_id):
    """Зачисляет оплаченные звёзды на баланс. Возвращает (зачислено?, реферер, бонус)."""
    ensure_member(uid, username, full_name)
    with tx() as con:
        if con.execute("SELECT 1 FROM topups WHERE charge_id=?", (charge_id,)).fetchone():
            return False, None, 0
        m = con.execute("SELECT * FROM members WHERE id=?", (uid,)).fetchone()
        con.execute("INSERT INTO topups(user_id,stars,charge_id,created_at) VALUES(?,?,?,?)",
                    (uid, stars, charge_id, now_s()))
        con.execute("UPDATE members SET stars=stars+?, topped=topped+? WHERE id=?", (stars, stars, uid))
        add_history(con, uid, "Пополнение", f"+{stars} ★")
        ref_id, bonus = None, 0
        if m["ref_by"] and not m["ref_paid"]:
            bonus = max(1, stars * REF_PERCENT // 100)
            if con.execute("SELECT 1 FROM members WHERE id=?", (m["ref_by"],)).fetchone():
                ref_id = m["ref_by"]
                con.execute("UPDATE members SET stars=stars+?, ref_bonus=ref_bonus+? WHERE id=?",
                            (bonus, bonus, ref_id))
                add_history(con, ref_id, "Бонус за друга", f"+{bonus} ★")
            con.execute("UPDATE members SET ref_paid=1 WHERE id=?", (uid,))
    return True, ref_id, bonus


@dp.message(F.successful_payment)
async def on_paid(message: Message):
    sp = message.successful_payment
    if sp.currency != "XTR":
        return
    u = message.from_user
    done, ref_id, bonus = credit_topup(u.id, u.username, u.full_name, sp.total_amount,
                                       sp.telegram_payment_charge_id)
    if not done:
        return
    await message.answer(f"✅ Баланс пополнен на <b>{sp.total_amount} ★</b>. Спасибо!",
                         parse_mode="HTML", reply_markup=open_kb())
    if ref_id:
        spawn(notify(ref_id, f"🎁 Ваш друг пополнил баланс — вам начислено <b>{bonus} ★</b>."))
    who = f"@{u.username}" if u.username else u.full_name
    spawn(notify_admins(f"💫 Пополнение: <b>{sp.total_amount} ★</b> от {html.escape(who)} (<code>{u.id}</code>)"))


@dp.message(F.chat.type == "private")
async def fallback(message: Message):
    await message.answer("Нажмите кнопку, чтобы открыть магазин 👇", reply_markup=open_kb())


# ───────────────────────── Mini App: проверка пользователя ─────────────────────────
class ApiError(Exception):
    def __init__(self, text, status=400):
        self.text, self.status = text, status


def verify_init_data(init_data, max_age=172800):
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        got = pairs.pop("hash", None)
        if not got:
            return None
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, got):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(pairs.get("user", "{}"))
        return user if isinstance(user.get("id"), int) else None
    except Exception:
        return None


async def current_user(request: Request):
    u = verify_init_data(request.headers.get("x-telegram-init-data", ""))
    if not u:
        raise ApiError("Откройте магазин через бота в Telegram.", 401)
    full = (u.get("first_name", "") + " " + u.get("last_name", "")).strip()
    ensure_member(u["id"], u.get("username"), full)
    return {"id": u["id"], "username": u.get("username") or "", "full_name": full}


_rate = {}


def rate_limit(uid, key, per_minute):
    now = time.time()
    k = (uid, key)
    arr = [t for t in _rate.get(k, []) if now - t < 60]
    if len(arr) >= per_minute:
        raise ApiError("Слишком часто. Подождите минуту.", 429)
    arr.append(now)
    _rate[k] = arr


def wallet_of(m):
    return {"stars": m["stars"], "gram": m["gram"], "spentStars": m["spent_stars"],
            "spentGram": m["spent_gram"], "topped": m["topped"]}


def build_me(uid):
    with rd() as con:
        m = con.execute("SELECT * FROM members WHERE id=?", (uid,)).fetchone()
        prods = con.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM stock s WHERE s.product_id=c.id AND s.sold=0) AS free "
            "FROM catalog c WHERE c.active=1 ORDER BY c.sort, c.id").fetchall()
        hist = con.execute("SELECT title,detail FROM history WHERE user_id=? AND hidden=0 ORDER BY id DESC LIMIT 50",
                           (uid,)).fetchall()
        top = con.execute("SELECT id,username,topped FROM members WHERE topped>0 ORDER BY topped DESC, id LIMIT 3").fetchall()
        ref_count = con.execute("SELECT COUNT(*) FROM members WHERE ref_by=?", (uid,)).fetchone()[0]
        cats = con.execute("SELECT * FROM categories WHERE active=1 ORDER BY sort,id").fetchall()
    cat = {"nums": [], "mail": [], "msg": []}
    custom = {f"c{c['id']}": {"key": f"c{c['id']}", "title": html.escape(c["title"]),
                              "subtitle": html.escape(c["subtitle"]),
                              "icon": c["icon"] if c["icon"] in ICONS else "star", "items": []} for c in cats}
    for p in prods:
        item = {"id": p["id"], "name": html.escape(p["name"]), "flag": html.escape(p["flag"]),
                "stars": p["stars"], "gram": gram_str(p["gram"]),
                "stock": None if p["delivery"] == "manual" else p["free"]}
        if p["section"] in cat:
            cat[p["section"]].append(item)
        elif p["section"] in custom:
            custom[p["section"]]["items"].append(item)
    return {
        "wallet": wallet_of(m),
        "catalog": cat, "custom": [c for c in custom.values() if c["items"]],
        "gram_price": gram_activation_price(),
        "history": [{"t": h["title"], "d": h["detail"]} for h in hist],
        "top": [{"name": mask_name(t["username"], t["id"]), "sum": t["topped"], "me": t["id"] == uid} for t in top],
        "ref_link": f"https://t.me/{BOT_USERNAME}?start=ref_{uid}" if BOT_USERNAME else "",
        "ref_count": ref_count, "ref_bonus": m["ref_bonus"],
    }


# ───────────────────────── Mini App: страница (ваш дизайн + подключение сервера) ─────────────────────────
def find_design():
    cands = []
    if os.getenv("WEBAPP_FILE"):
        cands.append(Path(os.getenv("WEBAPP_FILE")))
    here = Path(__file__).resolve().parent
    cands.append(here / "webapp.html")
    cands += sorted(here.glob("*.html"))
    for c in cands:
        if c.is_file():
            return c
    return None


GLASS_CSS = r"""
/* ===== Liquid glass + переливающийся чёрно-белый фон ===== */
html,:root{background:#030304!important}
body{background:transparent!important;color:#f3f3f5;-webkit-font-smoothing:antialiased}
body::before,body::after{content:"";position:fixed;z-index:-1;pointer-events:none;will-change:transform}
body::before{inset:-30%;background:radial-gradient(34vmax 34vmax at 18% 20%,rgba(255,255,255,.36),transparent 62%),radial-gradient(40vmax 40vmax at 82% 30%,rgba(175,180,192,.30),transparent 64%),radial-gradient(44vmax 44vmax at 40% 85%,rgba(255,255,255,.24),transparent 62%),radial-gradient(30vmax 30vmax at 90% 90%,rgba(120,124,135,.36),transparent 60%),#040405;animation:gdrift 26s ease-in-out infinite alternate}
body::after{inset:-50%;background:conic-gradient(from 0deg at 50% 50%,transparent 0deg,rgba(255,255,255,.13) 50deg,transparent 110deg,rgba(210,214,224,.11) 200deg,transparent 260deg,rgba(255,255,255,.15) 320deg,transparent 360deg);mix-blend-mode:screen;animation:gspin 48s linear infinite}
@keyframes gdrift{0%{transform:translate3d(-6%,-4%,0) scale(1)}50%{transform:translate3d(5%,6%,0) scale(1.12)}100%{transform:translate3d(-3%,8%,0) rotate(6deg) scale(1.05)}}
@keyframes gspin{to{transform:rotate(360deg)}}
body .card,body .card.row,body .tile,body .back,body input,body .seg,body .live,body .item,body .rank,body .link,body .bal,body .ghost,body .opts button[aria-pressed]{background:linear-gradient(140deg,rgba(255,255,255,.17) 0%,rgba(255,255,255,.05) 42%,rgba(255,255,255,.10) 100%);border:1px solid rgba(255,255,255,.16);-webkit-backdrop-filter:blur(28px) saturate(190%) brightness(1.06);backdrop-filter:blur(28px) saturate(190%) brightness(1.06);box-shadow:inset 0 1px 0 rgba(255,255,255,.55),inset 0 -1px 0 rgba(255,255,255,.07),inset 0 0 28px rgba(255,255,255,.05),0 14px 36px rgba(0,0,0,.5);color:#f3f3f5}
body .card,body .card.row{position:relative;border-radius:24px}
body .card.row{padding:14px 16px}
body #list{gap:10px!important}
body .bal{background:linear-gradient(140deg,rgba(255,255,255,.26),rgba(255,255,255,.07) 50%,rgba(255,255,255,.14));overflow:hidden}
body .back{border-radius:999px;padding:0 16px;min-height:40px;width:auto}
body .item,body .rank,body .link{border-radius:16px;-webkit-backdrop-filter:none;backdrop-filter:none;box-shadow:inset 0 1px 0 rgba(255,255,255,.18)}
body .card::before,body .tile::before,body .bal::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;background:linear-gradient(150deg,rgba(255,255,255,.8),rgba(255,255,255,0) 32%,rgba(255,255,255,0) 68%,rgba(255,255,255,.42));-webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude;pointer-events:none}
body .bal::after{content:"";position:absolute;inset:0;border-radius:inherit;background:linear-gradient(115deg,transparent 35%,rgba(255,255,255,.2) 50%,transparent 65%);background-size:250% 100%;animation:sheen 6s ease-in-out infinite;pointer-events:none}
@keyframes sheen{0%{background-position:150% 0}60%,100%{background-position:-50% 0}}
body main>button:not([class]),body .card>button:not([class]),body .thx>button:not([class]),body .card.row>button:not([class]){background:linear-gradient(180deg,#fff,#d2d4da);color:#09090b;border:1px solid rgba(255,255,255,.75);box-shadow:inset 0 1px 0 #fff,inset 0 -2px 6px rgba(0,0,0,.12),0 8px 22px rgba(255,255,255,.14),0 2px 6px rgba(0,0,0,.4)}
body button{border-radius:999px}
body .ghost{font-weight:600}
body .seg{border-radius:999px;padding:4px}
body .seg button{background:none;border:0;box-shadow:none;color:#c9c9ce}
body .seg button[aria-pressed="true"],body .opts button[aria-pressed="true"]{background:linear-gradient(180deg,#fff,#d6d8de);color:#09090b;border-color:rgba(255,255,255,.8)}
body input{border-radius:16px;padding:0 16px}
body input:focus{border-color:rgba(255,255,255,.75);box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 0 0 3px rgba(255,255,255,.14)}
body .live{border-radius:999px;height:40px}
body .live b{background:linear-gradient(180deg,#fff,#d2d4da)}
body .grid>.tile.t{aspect-ratio:1;min-height:0;width:auto;grid-column:auto;justify-self:stretch;border-radius:30px;padding:18px;flex-direction:column;align-items:flex-start;justify-content:space-between;color:#f3f3f5}
body .grid>.tile.t.w{grid-column:1/-1;aspect-ratio:auto;min-height:140px}
body .grid>.tile.t.w:last-child{flex-direction:row;align-items:center;justify-content:flex-start;gap:14px;min-height:84px}
body .grid>.tile.t>svg{background:linear-gradient(145deg,rgba(255,255,255,.3),rgba(255,255,255,.06));color:#fff;border:1px solid rgba(255,255,255,.3);border-radius:18px;box-shadow:inset 0 1px 0 rgba(255,255,255,.6)}
body .grid>.tile.t::after{content:"↗";top:16px;right:18px;transform:none;color:rgba(255,255,255,.6)}
body .grid>.tile.t.w:last-child::after{top:50%;transform:translateY(-50%)}
body .grid>.tile.t b{font-size:17px}
@keyframes rise{from{opacity:0;transform:translateY(14px) scale(.985)}to{opacity:1;transform:none}}
main>*:not(canvas):not(.thx):not(.late):not(.grid){animation:rise .55s cubic-bezier(.2,.8,.2,1) both}
main>*:nth-child(2){animation-delay:.05s}main>*:nth-child(3){animation-delay:.1s}main>*:nth-child(4){animation-delay:.15s}main>*:nth-child(5){animation-delay:.2s}main>*:nth-child(n+6){animation-delay:.25s}
.grid>.tile{animation:rise .6s cubic-bezier(.2,.8,.2,1) both}
.grid>.tile:nth-child(2){animation-delay:.06s}.grid>.tile:nth-child(3){animation-delay:.12s}.grid>.tile:nth-child(4){animation-delay:.18s}.grid>.tile:nth-child(n+5){animation-delay:.24s}
@media (prefers-reduced-motion:reduce){body::before,body::after,body .bal::after,main>*,.grid>.tile{animation:none!important}}
"""


PATCH_JS = r"""
(function(){
'use strict';
var tg = window.Telegram && window.Telegram.WebApp;
var INIT = (tg && tg.initData) || '';
try{ if(tg){ tg.ready(); tg.expand(); if(tg.setHeaderColor)tg.setHeaderColor('#060607'); if(tg.setBackgroundColor)tg.setBackgroundColor('#060607'); if(tg.disableVerticalSwipes)tg.disableVerticalSwipes(); } }catch(e){}
var ME=null, busy=false, lastGramUser='', CUSTOM={}, ITEMS={}, CUSTKEYS=[];
var ICONSET={
 star:'<path d="M12 3l2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.9 1-6.1L3.2 9.5l6.1-.9z"/>',
 crown:'<path d="M3 8l4 4 5-7 5 7 4-4-2 11H5z"/>',
 gift:'<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13M5 12v8h14v-8M12 8c-2-4-6-3-5 0 .5 1.5 3 1 5 0zm0 0c2-4 6-3 5 0-.5 1.5-3 1-5 0z"/>',
 bolt:'<path d="M13 2L4 14h7l-1 8 9-12h-7z"/>',
 globe:'<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/>',
 key:'<circle cx="8" cy="15" r="4"/><path d="M11 12l9-9M16 7l3 3"/>',
 heart:'<path d="M12 20s-8-5-8-11a4.5 4.5 0 018-2.5A4.5 4.5 0 0120 9c0 6-8 11-8 11z"/>',
 cart:'<circle cx="9" cy="20" r="1.5"/><circle cx="18" cy="20" r="1.5"/><path d="M3 4h3l2.5 11h10L21 8H7"/>'};

async function api(path, body){
  var r = await fetch(path,{method: body===undefined?'GET':'POST',
    headers:{'Content-Type':'application/json','X-Telegram-Init-Data':INIT},
    body: body===undefined?undefined:JSON.stringify(body), cache:'no-store'});
  var j=null; try{ j=await r.json(); }catch(e){}
  if(!r.ok) throw new Error((j&&j.error)||'Ошибка сервера. Попробуйте ещё раз.');
  return j;
}

function fill(arr, items){
  arr.length=0;
  items.forEach(function(p){ arr.push([p.name, p.stars, p.gram, p.id, p.stock]); });
}
function applyMe(me){
  ME=me;
  Object.assign(wallet, me.wallet);
  history_ = me.history;
  fill(countries, me.catalog.nums); fill(mails, me.catalog.mail); fill(msgs, me.catalog.msg);
  Object.keys(FL).forEach(function(k){ delete FL[k]; });
  me.catalog.nums.forEach(function(p){ if(p.flag) FL[p.name]=p.flag; });
  CUSTKEYS.forEach(function(k){ delete views[k]; });
  CUSTOM={}; ITEMS={}; CUSTKEYS=[];
  (me.custom||[]).forEach(function(c){
    CUSTOM[c.key]=c; CUSTKEYS.push(c.key); icons[c.key]=ICONSET[c.icon]||ICONSET.star;
    var arr=[]; fill(arr,c.items); ITEMS[c.key]=arr;
    views[c.key]=function(){ return shopCustom(c.key); };
  });
  if(/^c\d+$/.test(tab) && !CUSTOM[tab]){ tab='home'; pick=null; }
}
async function refreshQuiet(){ try{ applyMe(await api('/api/me')); }catch(e){} }

// блоки, которые в демо были с выдуманными данными, теперь берут реальные
window.topCard = function(){
  var t=((ME&&ME.top)||[]).map(function(x){ return [x.me?'Вы':x.name, x.sum, x.me?1:0]; });
  var conv=function(n){ return gr(Math.round(n*1.5)); };
  var crown='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8l4 4 5-7 5 7 4-4-2 11H5z"/></svg>';
  var pod=function(i){ var u=t[i]; return u?'<div class="pod p'+(i+1)+(u[2]?' me':'')+'"><span class="pn">'+(i===0?crown:'')+'<span>'+u[0]+'</span></span><div class="pb">'+(i+1)+'</div><span class="pa"><b>'+u[1].toLocaleString('ru-RU')+' ★</b>'+conv(u[1])+' Gram</span></div>':''; };
  return card('<b>Топ-3 по пополнениям</b><div class="podium">'+pod(1)+pod(0)+pod(2)+'</div><span class="muted">Ваши пополнения: '+wallet.topped+' ★ · '+conv(wallet.topped)+' Gram</span><span class="muted">Курс: 1 ★ ≈ 0,015 Gram</span>');
};
window.refCard = function(){
  var link=(ME&&ME.ref_link)||'', cnt=(ME&&ME.ref_count)||0, bon=(ME&&ME.ref_bonus)||0;
  return card('<b>Пригласите друзей</b><span class="muted">Отправьте ссылку друзьям. Когда друг пополнит баланс, вы получите бонус 10% от его первого пополнения.</span><div class="link">'+link+'</div><button data-copy="'+link+'">Скопировать ссылку</button><span class="muted">Приглашено: '+cnt+' · Бонусов: '+bon+' ★</span>');
};
window.done = function(t,d){
  history_.unshift({t:t,d:d}); tab='profile'; pick=null;
  var o=window.__last||{};
  note=o.manual
    ? 'Готово. Заказ №'+(o.order_id||'')+' оплачен.'+(o.manager?' Менеджер @'+o.manager+' выдаст его вручную — напишите ему и укажите номер заказа.':' Менеджер скоро свяжется с вами.')
    : 'Готово. Заказ №'+(o.order_id||'')+' оплачен. Данные отправлены вам в чат с ботом.'+(o.manager?' Коды выдаёт менеджер @'+o.manager+' — напишите ему и укажите номер заказа.':'');
  render(); scrollTo(0,0); refreshQuiet();
};

function curItems(){ return ITEMS[tab]||set(); }

views.home=function(){
  var gp=(ME&&ME.gram_price)||25;
  var T=[['nums','Виртуальные номера','Выбор страны','w'],['mail','Почты и сообщения','Выбор сервиса',''],['gram','Активация Gram',gp+' звёзд','']];
  CUSTKEYS.forEach(function(k){ T.push([k,CUSTOM[k].title,CUSTOM[k].subtitle||'Выбор варианта','']); });
  T.push(['profile','Профиль','Баланс и покупки','w']);
  return '<div class="grid">'+T.map(function(t){ return tile(t[0],t[1],t[2]).replace('class="tile"','class="tile t '+t[3]+'"'); }).join('')+'</div>';
};

function rowCard(c,i){
  var out=c[4]===0;
  return card('<span><b>'+fl(c[0])+c[0]+'</b><br><span class="muted">'+price(c)+(out?' · нет в наличии':'')+'</span></span><button data-pick="'+i+'"'+(out?' class="ghost"':'')+'>Купить</button>','row');
}
window.list=function(q){
  var r=set().map(function(c,i){return [c,i];}).filter(function(x){return x[0][0].toLowerCase().includes(q.trim().toLowerCase());});
  return r.map(function(x){return rowCard(x[0],x[1]);}).join('')||'<span class="muted">Ничего не найдено. Измените запрос.</span>';
};
function shopCustom(k){
  var c=CUSTOM[k], L=ITEMS[k]||[];
  if(pick!==null && L[pick]) return back(k,'Назад')+'<h1>Подтвердите покупку</h1>'+card('<b>'+c.title+': '+L[pick][0]+'</b>'+switcher()+'<span>'+price(L[pick])+'</span><button data-buy>Оплатить</button><button class="ghost" data-go="'+k+'">Отмена</button>');
  return back()+'<h1>'+c.title+'</h1>'+(c.subtitle?'<span class="muted">'+c.subtitle+'</span>':'')+switcher()+'<div id="list" style="display:flex;flex-direction:column;gap:12px">'+L.map(function(x,i){return rowCard(x,i);}).join('')+'</div>';
}

async function doBuy(){
  if(busy) return; busy=true;
  try{
    var c=curItems()[pick];
    var r=await api('/api/buy',{product_id:c[3], cur:cur});
    Object.assign(wallet, r.wallet); window.__last=r;
    pending={t:r.title, d:r.detail}; note=''; tab='buy'; render(); scrollTo(0,0);
  }catch(err){ note=err.message; render(); scrollTo(0,0); }
  busy=false;
}

async function doTopup(){
  if(busy) return; busy=true;
  try{
    if(!tg || !tg.openInvoice) throw new Error('Откройте магазин внутри Telegram.');
    var r=await api('/api/topup',{amount:tsel});
    tg.openInvoice(r.link, async function(status){
      try{
        if(status==='paid'){
          var want=wallet.topped+r.amount, ok=false;
          for(var i=0;i<20;i++){
            try{ var me=await api('/api/me'); if(me.wallet.topped>=want){ applyMe(me); ok=true; break; } }catch(e){}
            await new Promise(function(res){ setTimeout(res,1000); });
          }
          if(ok){ paid=r.amount; tab='thanks'; note=''; }
          else { tab='profile'; note='Платёж получен. Баланс обновится в течение минуты.'; }
          render(); scrollTo(0,0);
        }else if(status==='failed'){
          note='Оплата не прошла. Попробуйте ещё раз.'; render(); scrollTo(0,0);
        }
      }finally{ busy=false; }
    });
  }catch(err){ note=err.message; render(); scrollTo(0,0); busy=false; }
}

async function doGram(){
  var a=document.getElementById('a'), err=document.getElementById('err');
  var v=a.value.trim().replace(/^@/,'');
  if(/\s/.test(v)){ a.value=''; err.textContent='Нужен только юзернейм. Секретную фразу не вводите.'; return; }
  if(!/^[A-Za-z][A-Za-z0-9_]{3,31}$/.test(v)){ err.textContent='Введите юзернейм латиницей, например @username.'; return; }
  if(busy) return; busy=true;
  try{
    await api('/api/gram',{username:v});
    await refreshQuiet();
    tab='wait'; note=''; render(); scrollTo(0,0);
  }catch(e){ err.textContent=e.message; }
  busy=false;
}

// перехватываем нужные кнопки раньше демо-кода; остальные работают как в дизайне
document.addEventListener('click', function(e){
  var b=e.target.closest('button'); if(!b) return;
  var d=b.dataset;
  if('buy' in d){ e.stopImmediatePropagation(); e.preventDefault(); doBuy(); }
  else if('topup' in d){ e.stopImmediatePropagation(); e.preventDefault(); doTopup(); }
  else if('pay' in d){ e.stopImmediatePropagation(); e.preventDefault(); doGram(); }
  else if('clear' in d){
    e.stopImmediatePropagation(); e.preventDefault();
    api('/api/history/clear',{}).then(function(){ history_=[]; note=''; render(); }).catch(function(){});
  }
  else if(d.pick!==undefined){
    var c=curItems()[+d.pick];
    if(c && c[4]===0){ e.stopImmediatePropagation(); e.preventDefault(); note='Сейчас нет в наличии. Загляните позже.'; render(); scrollTo(0,0); }
  }
}, true);

document.addEventListener('visibilitychange', async function(){
  if(document.visibilityState!=='visible' || !ME || busy) return;
  await refreshQuiet();
  if(tab==='home'||tab==='profile'){ if(!pending) render(); }
});

(async function boot(){
  try{
    if(!INIT) throw new Error('no-init');
    applyMe(await api('/api/me'));
    render();
  }catch(e){
    var msg = (e.message==='no-init') ? 'Эта страница работает только внутри бота в Telegram.' : 'Не удалось загрузить магазин. Попробуйте позже.';
    app.innerHTML=card('<b>Откройте магазин через Telegram</b><span class="muted">'+msg+'</span>');
  }
  app.style.visibility='visible';
})();
})();
"""


def design_html():
    f = find_design()
    if not f:
        return ("<!doctype html><meta charset=utf-8><body style='font:16px sans-serif;padding:24px;background:#111;color:#eee'>"
                "<h2>Не найден файл с дизайном</h2><p>Загрузите ваш HTML-файл в репозиторий рядом с main.py "
                "и назовите его <b>webapp.html</b>.</p>")
    h = f.read_text(encoding="utf-8")
    mgr = manager_name()
    h = h.replace("@ник_менеджера", ("@" + mgr) if mgr else "@ник_менеджера")
    h = h.replace("25 звёзд", f"{gram_activation_price()} звёзд")
    h = h.replace("const ONLINE_URL='';", "const ONLINE_URL='/api/online';")
    h = h.replace("Демо: реальные деньги не списываются.", "Оплата звёздами Telegram.")
    h = h.replace(" (демо)", "")
    h = h.replace("Номера и Gram — демо мини-приложения", "Номера и Gram")
    h = re.sub(r'<meta name="claude:search"[^>]*>', "", h)
    head_add = ('<script src="https://telegram.org/js/telegram-web-app.js"></script>'
                '<style>#app{visibility:hidden}</style><style>' + GLASS_CSS + '</style>')
    h = h.replace("</head>", head_add + "</head>", 1)
    i = h.rfind("</body>")
    patch = "<script>" + PATCH_JS + "</script>"
    h = (h[:i] + patch + h[i:]) if i != -1 else (h + patch)
    return h


# ───────────────────────── приложение FastAPI ─────────────────────────
init_db()  # база создаётся при любом способе запуска (python main.py или uvicorn main:app)


async def run_bot():
    while True:
        try:
            await dp.start_polling(bot, handle_signals=False)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("Бот упал: %s — перезапуск через 5 секунд", e)
            await asyncio.sleep(5)


async def bot_main():
    global BOT_USERNAME
    if not find_design():
        log.error("Не найден HTML с дизайном. Положите его рядом с main.py под именем webapp.html")
    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username or ""
        log.info("Бот @%s запущен. Адрес магазина: %s", BOT_USERNAME, WEBAPP_URL or "(не определён)")
        await bot.delete_webhook(drop_pending_updates=False)
        if WEBAPP_URL.startswith("https://"):
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Магазин", web_app=WebAppInfo(url=WEBAPP_URL)))
        else:
            log.warning("WEBAPP_URL не определён: задайте его (https://ваш-домен.up.railway.app) в переменных")
    except Exception as e:
        log.error("Стартовая настройка бота не удалась (проверьте BOT_TOKEN): %s", e)
    await run_bot()


@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(bot_main())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        try:
            await bot.session.close()
        except Exception:
            pass


app = FastAPI(title="Shop", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return JSONResponse({"error": exc.text}, status_code=exc.status)


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(design_html(), headers={"Cache-Control": "no-store"})


@app.get("/health")
async def health():
    return PlainTextResponse("ok")


@app.get("/api/online")
async def api_online():
    with rd() as con:
        n = con.execute("SELECT COUNT(*) FROM members WHERE last_seen>?", (time.time() - 300,)).fetchone()[0]
    return JSONResponse({"online": n}, headers={"Cache-Control": "no-store"})


@app.get("/api/me")
async def api_me(user=Depends(current_user)):
    return JSONResponse(build_me(user["id"]), headers={"Cache-Control": "no-store"})


async def read_json(request: Request):
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@app.post("/api/topup")
async def api_topup(request: Request, user=Depends(current_user)):
    data = await read_json(request)
    amount = data.get("amount")
    if not isinstance(amount, int) or amount not in TOPUP_OPTIONS:
        raise ApiError("Выберите сумму из списка.")
    rate_limit(user["id"], "topup", 10)
    try:
        link = await bot.create_invoice_link(
            title="Пополнение баланса",
            description=f"Пополнение баланса на {amount} ★",
            payload=f"topup:{user['id']}:{amount}:{secrets.token_hex(4)}",
            currency="XTR",
            prices=[LabeledPrice(label=f"{amount} ★", amount=amount)],
        )
    except Exception as e:
        log.error("create_invoice_link: %s", e)
        raise ApiError("Не удалось создать счёт. Попробуйте позже.", 502)
    return {"link": link, "amount": amount}


@app.post("/api/buy")
async def api_buy(request: Request, user=Depends(current_user)):
    data = await read_json(request)
    cur = data.get("cur")
    pid = data.get("product_id")
    if cur not in ("stars", "gram") or not isinstance(pid, int):
        raise ApiError("Некорректный запрос.")
    rate_limit(user["id"], "buy", 20)
    with tx() as con:
        m = con.execute("SELECT * FROM members WHERE id=?", (user["id"],)).fetchone()
        p = con.execute("SELECT * FROM catalog WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            raise ApiError("Эта позиция сейчас недоступна.", 404)
        manual = p["delivery"] == "manual"
        item = None
        if not manual:
            item = con.execute("SELECT id,data FROM stock WHERE product_id=? AND sold=0 ORDER BY id LIMIT 1",
                               (pid,)).fetchone()
            if not item:
                raise ApiError("Сейчас нет в наличии. Загляните позже.", 409)
        pct = discount_pct(m["topped"])
        amount = price_stars(p["stars"], pct) if cur == "stars" else price_gram(p["gram"], pct)
        if (m["stars"] if cur == "stars" else m["gram"]) < amount:
            raise ApiError("Недостаточно средств на балансе.", 402)
        col, spent = ("stars", "spent_stars") if cur == "stars" else ("gram", "spent_gram")
        con.execute(f"UPDATE members SET {col}={col}-?, {spent}={spent}+? WHERE id=?", (amount, amount, user["id"]))
        if item:
            con.execute("UPDATE stock SET sold=1, sold_to=?, sold_at=? WHERE id=?", (user["id"], now_s(), item["id"]))
        title = f"{section_prefix(con, p['section'])}: {p['name']}"
        price_txt = fmt_price(cur, amount)
        delivered = item["data"] if item else "Выдача вручную менеджером"
        oid = con.execute(
            "INSERT INTO sales(user_id,product_id,title,currency,amount,delivered,created_at,status) VALUES(?,?,?,?,?,?,?,?)",
            (user["id"], pid, title, cur, amount, delivered, now_s(), "Новая" if manual else "Выдано")).lastrowid
        detail = (f"{price_txt} · заказ №{oid} · менеджер выдаст вручную" if manual
                  else f"{item['data']} · {price_txt} · заказ №{oid}")
        add_history(con, user["id"], title, detail)
        left = None if manual else con.execute(
            "SELECT COUNT(*) FROM stock WHERE product_id=? AND sold=0", (pid,)).fetchone()[0]
        m2 = con.execute("SELECT * FROM members WHERE id=?", (user["id"],)).fetchone()
    mgr = manager_name()
    if manual:
        mgr_line = (f"Менеджер @{mgr} выдаст заказ вручную — напишите ему и укажите номер заказа №{oid}."
                    if mgr else "Менеджер скоро свяжется с вами.")
        spawn(notify(user["id"], f"✅ <b>Заказ №{oid}: {html.escape(title)}</b> оплачен.\n\n"
                                 f"Списано: {html.escape(price_txt)}.\n{mgr_line}"))
    else:
        mgr_txt = (f"\n\n👤 Коды для входа выдаёт менеджер: @{mgr}\n"
                   f"Напишите ему и укажите номер заказа №{oid}.") if mgr else ""
        spawn(notify(user["id"],
                     f"✅ <b>Заказ №{oid}: {html.escape(title)}</b>\n\n<code>{html.escape(item['data'])}</code>\n\n"
                     f"Списано: {html.escape(price_txt)}. Данные сохранены в «Профиль» → «Мои покупки».{mgr_txt}"))
    who = f"@{user['username']}" if user["username"] else user["full_name"]
    txt = (f"🛒 <b>Заказ №{oid}</b>: {html.escape(title)} — {html.escape(price_txt)}\n"
           + ("⚠️ <b>Ручная выдача — нужно выполнить заказ.</b>\n" if manual
              else f"Выдано: <code>{html.escape(item['data'])}</code>\n")
           + f"Покупатель: {html.escape(who)} (<code>{user['id']}</code>)\n"
           f"<a href='tg://user?id={user['id']}'>Написать покупателю</a>")
    if left == 0:
        txt += f"\n⚠️ Сток по «{html.escape(p['name'])}» закончился — пополните в админке."
    spawn(notify_admins(txt))
    return {"ok": True, "title": title, "detail": detail, "wallet": wallet_of(m2),
            "order_id": oid, "manager": mgr, "manual": manual}


@app.post("/api/gram")
async def api_gram(request: Request, user=Depends(current_user)):
    data = await read_json(request)
    uname = str(data.get("username", "")).strip().lstrip("@")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", uname):
        raise ApiError("Введите юзернейм латиницей, например @username.")
    rate_limit(user["id"], "gram", 5)
    price = gram_activation_price()
    with tx() as con:
        open_req = con.execute("SELECT id FROM gram_requests WHERE user_id=? AND status IN ('Новая','В работе')",
                               (user["id"],)).fetchone()
        if open_req:
            return {"ok": True, "duplicate": True}
        cur = con.execute("INSERT INTO gram_requests(user_id,tg_username,price,created_at) VALUES(?,?,?,?)",
                          (user["id"], uname, price, now_s()))
        rid = cur.lastrowid
        add_history(con, user["id"], "Активация Gram", f"@{uname}, ждёт оплаты, {price} звёзд")
    who = f"@{user['username']}" if user["username"] else user["full_name"]
    spawn(notify_admins(
        f"🔔 <b>Заявка на активацию Gram №{rid}</b>\nЮзернейм для активации: @{html.escape(uname)}\n"
        f"Клиент: {html.escape(who)}\nID: <code>{user['id']}</code>\nЦена: {price} звёзд\n\n"
        f"<a href='tg://user?id={user['id']}'>Написать клиенту</a>"))
    return {"ok": True}


@app.post("/api/history/clear")
async def api_history_clear(user=Depends(current_user)):
    with tx() as con:
        con.execute("UPDATE history SET hidden=1 WHERE user_id=?", (user["id"],))
    return {"ok": True}


# ───────────────────────── админ-панель (/admin) ─────────────────────────
security = HTTPBasic(auto_error=False)
ADMIN_CSS = """
*{box-sizing:border-box}body{margin:0;background:#101012;color:#eee;font:15px Arial,sans-serif}
main{max-width:1150px;margin:30px auto;padding:0 16px}h1{font-size:26px}h2{font-size:19px;margin:28px 0 8px}
.card{background:#1b1b1f;border:1px solid #333338;border-radius:14px;padding:16px;margin:12px 0}
input,select,textarea{background:#111114;color:#eee;border:1px solid #45454b;border-radius:8px;padding:10px;margin:4px;max-width:100%;font:inherit}
textarea{width:100%;min-height:120px}
button{background:#eee;color:#111;border:0;border-radius:8px;padding:10px 14px;cursor:pointer;margin:4px;font:inherit}
button.secondary{background:#303036;color:#eee}button.danger{background:#6b2525;color:#fff}
table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:8px;border-bottom:1px solid #38383d;vertical-align:top}
.muted{color:#aaa}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}form{margin:0}
.flash{background:#23352a;border:1px solid #3d6b4b;border-radius:10px;padding:10px 14px;margin:12px 0}
.warn{background:#3a2f1a;border:1px solid #7a5f25;border-radius:10px;padding:10px 14px;margin:12px 0}
a{color:#ddd}summary{cursor:pointer;color:#bbb}.stats{display:flex;gap:12px;flex-wrap:wrap}
.stat{background:#1b1b1f;border:1px solid #333338;border-radius:12px;padding:12px 16px;min-width:140px}
.stat b{display:block;font-size:22px}pre{white-space:pre-wrap;word-break:break-all;margin:0}
@media(max-width:700px){table{font-size:13px}td,th{padding:6px}}
"""
esc = html.escape


def admin_shell(body):
    return ("<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Админка</title>"
            f"<style>{ADMIN_CSS}</style></head><body><main>{body}</main></body></html>")


def same_origin(request: Request):
    o = request.headers.get("origin") or request.headers.get("referer")
    if not o:
        return True
    return urlparse(o).netloc == request.headers.get("host", "")


async def admin_dep(request: Request, credentials: HTTPBasicCredentials = Depends(security)):
    if not ADMIN_PASSWORD or ADMIN_PASSWORD == "change-this-password" or len(ADMIN_PASSWORD) < 8:
        raise ApiError("Админка выключена: задайте ADMIN_PASSWORD (не короче 8 символов) в переменных Railway.", 503)
    ok = False
    if credentials:
        ok = (secrets.compare_digest(credentials.username.encode(), b"admin")
              and secrets.compare_digest(credentials.password.encode(), ADMIN_PASSWORD.encode()))
    if not ok:
        return PlainTextResponse("Нужен вход", status_code=401, headers={"WWW-Authenticate": "Basic"})
    if request.method == "POST" and not same_origin(request):
        raise ApiError("Запрос с другого сайта отклонён.", 403)
    return None


def back(msg=""):
    url = "/admin" + (("?m=" + quote(msg)) if msg else "")
    return RedirectResponse(url, status_code=303)


def render_admin(msg="", q=""):
    with rd() as con:
        n_users = con.execute("SELECT COUNT(*) FROM members").fetchone()[0]
        topups_sum = con.execute("SELECT COALESCE(SUM(stars),0) FROM topups WHERE refunded=0").fetchone()[0]
        n_sales = con.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
        free_total = con.execute("SELECT COUNT(*) FROM stock WHERE sold=0").fetchone()[0]
        prods = con.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM stock s WHERE s.product_id=c.id AND s.sold=0) AS free,"
            "(SELECT COUNT(*) FROM stock s WHERE s.product_id=c.id AND s.sold=1) AS sold_n, "
            "(SELECT COUNT(*) FROM sales x WHERE x.product_id=c.id AND c.delivery='manual') AS manual_n "
            "FROM catalog c ORDER BY c.section, c.sort, c.id").fetchall()
        sales = con.execute("SELECT s.*, m.username FROM sales s LEFT JOIN members m ON m.id=s.user_id "
                            "ORDER BY s.id DESC LIMIT 50").fetchall()
        grams = con.execute("SELECT g.*, m.username FROM gram_requests g LEFT JOIN members m ON m.id=g.user_id "
                            "ORDER BY g.id DESC LIMIT 50").fetchall()
        tops = con.execute("SELECT t.*, m.username FROM topups t LEFT JOIN members m ON m.id=t.user_id "
                           "ORDER BY t.id DESC LIMIT 30").fetchall()
        cats = con.execute("SELECT * FROM categories ORDER BY sort,id").fetchall()
        names = section_names(con)
        if q:
            like = f"%{q.lstrip('@')}%"
            users = con.execute("SELECT * FROM members WHERE CAST(id AS TEXT) LIKE ? OR username LIKE ? "
                                "ORDER BY last_seen DESC LIMIT 30", (like, like)).fetchall()
        else:
            users = con.execute("SELECT * FROM members ORDER BY last_seen DESC LIMIT 30").fetchall()

    mgr = manager_name()
    warns = ""
    if not mgr:
        warns += "<div class='warn'>Укажите ник менеджера в «Настройках» ниже — он показывается покупателям в приложении.</div>"
    if not ADMIN_IDS:
        warns += "<div class='warn'>ADMIN_IDS не задан: уведомления о продажах и заявках вам в Telegram приходить не будут.</div>"

    def opt(sel):
        return "".join(f"<option value='{k}' {'selected' if k == sel else ''}>{esc(v)}</option>" for k, v in names.items())

    def deliv_opt(sel):
        return "".join(f"<option value='{k}' {'selected' if k == sel else ''}>{v}</option>"
                       for k, v in (("stock", "Из стока (автоматически)"), ("manual", "Вручную менеджером")))

    def icon_opt(sel):
        return "".join(f"<option value='{k}' {'selected' if k == sel else ''}>{v}</option>" for k, v in ICON_NAMES.items())

    def stock_cell(p):
        if p["delivery"] == "manual":
            return f"<b>вручную</b> <span class='muted'><br>продано {p['sold_n'] + p['manual_n']}</span>"
        return f"<b>{p['free']}</b> <span class='muted'>в наличии<br>продано {p['sold_n']}</span>"

    def sale_status(s):
        if s["status"] == "Новая":
            return (f"<b>Ждёт выдачи</b><form method='post' action='/admin/sale/{s['id']}/done'>"
                    "<button>Отметить выполненным</button></form>")
        return ""

    cat_rows = "".join(
        f"<tr><td>c{c['id']}</td><td>{esc(c['title'])}<br><span class='muted'>{esc(c['subtitle'])}</span></td>"
        f"<td>{ICON_NAMES.get(c['icon'], c['icon'])}</td><td>{'Показан' if c['active'] else '<b>Скрыт</b>'}</td><td>"
        f"<details><summary>Изменить</summary><form class='row' method='post' action='/admin/category/{c['id']}/edit'>"
        f"<input name='title' value='{esc(c['title'], quote=True)}' required>"
        f"<input name='subtitle' value='{esc(c['subtitle'], quote=True)}' placeholder='Подпись'>"
        f"<select name='icon'>{icon_opt(c['icon'])}</select><button>Сохранить</button></form></details>"
        f"<div class='row'><form method='post' action='/admin/category/{c['id']}/toggle'><button class='secondary'>Показать/скрыть</button></form>"
        f"<form method='post' action='/admin/category/{c['id']}/delete' onsubmit=\"return confirm('Удалить раздел со всеми его позициями?')\">"
        f"<button class='danger'>Удалить</button></form></div></td></tr>" for c in cats)

    p_rows = ""
    for p in prods:
        flag = esc(p["flag"] or "")
        p_rows += (
            f"<tr><td>{p['id']}</td><td>{esc(names.get(p['section'], '—'))}</td>"
            f"<td>{flag} {esc(p['name'])}</td><td>{p['stars']} ★<br><span class='muted'>{fmt_gram(p['gram'])} Gram</span></td>"
            f"<td>{stock_cell(p)}</td>"
            f"<td>{'Вкл.' if p['active'] else '<b>Выкл.</b>'}</td><td>"
            f"<a href='/admin/stock/{p['id']}'>Сток</a>"
            f"<details><summary>Изменить</summary><form class='row' method='post' action='/admin/product/{p['id']}/edit'>"
            f"<select name='section'>{opt(p['section'])}</select>"
            f"<select name='delivery'>{deliv_opt(p['delivery'])}</select>"
            f"<input name='flag' value='{esc(p['flag'] or '', quote=True)}' placeholder='Флаг' size='3'>"
            f"<input name='name' value='{esc(p['name'], quote=True)}' required>"
            f"<input name='stars' type='number' min='1' value='{p['stars']}' required style='width:90px'>"
            f"<input name='gram' value='{fmt_gram(p['gram'])}' required style='width:90px'>"
            f"<button>Сохранить</button></form></details>"
            f"<div class='row'><form method='post' action='/admin/product/{p['id']}/toggle'><button class='secondary'>Вкл/выкл</button></form>"
            f"<form method='post' action='/admin/product/{p['id']}/delete' onsubmit=\"return confirm('Удалить позицию и весь её сток?')\">"
            f"<button class='danger'>Удалить</button></form></div></td></tr>")

    restock_opts = "".join(
        f"<option value='{p['id']}'>{esc(p['name'])} · {esc(names.get(p['section'], ''))} (в наличии {p['free']})</option>"
        for p in prods if p["delivery"] != "manual")

    s_rows = "".join(
        f"<tr><td>#{s['id']}<br><span class='muted'>{esc(s['created_at'])}</span></td><td>{esc(s['title'])}</td>"
        f"<td>{fmt_price(s['currency'], s['amount'])}</td>"
        f"<td>@{esc(s['username'] or '—')}<br><span class='muted'>{s['user_id']}</span></td>"
        f"<td><pre>{esc(s['delivered'])}</pre>{sale_status(s)}</td></tr>" for s in sales)

    statuses = ["Новая", "В работе", "Выполнена", "Отменена"]
    g_rows = "".join(
        f"<tr><td>#{g['id']}<br><span class='muted'>{esc(g['created_at'])}</span></td>"
        f"<td>@{esc(g['tg_username'])}<br><span class='muted'>{g['price']} звёзд</span></td>"
        f"<td>@{esc(g['username'] or '—')}<br><span class='muted'>{g['user_id']}</span></td>"
        f"<td><form class='row' method='post' action='/admin/gram/{g['id']}/status'><select name='status'>"
        + "".join(f"<option {'selected' if st == g['status'] else ''}>{st}</option>" for st in statuses)
        + "</select><button>Обновить</button></form></td></tr>" for g in grams)

    t_rows = "".join(
        f"<tr><td>#{t['id']}<br><span class='muted'>{esc(t['created_at'])}</span></td><td>{t['stars']} ★</td>"
        f"<td>@{esc(t['username'] or '—')}<br><span class='muted'>{t['user_id']}</span></td><td>"
        + ("Возвращено" if t["refunded"] else
           f"<form method='post' action='/admin/topup/{t['id']}/refund' onsubmit=\"return confirm('Вернуть {t['stars']} ★ пользователю?')\">"
           "<button class='danger'>Вернуть звёзды</button></form>")
        + "</td></tr>" for t in tops)

    u_rows = "".join(
        f"<tr><td>{u['id']}</td><td>@{esc(u['username'] or '—')}<br><span class='muted'>{esc(u['full_name'] or '')}</span></td>"
        f"<td>{u['stars']} ★<br>{fmt_gram(u['gram'])} Gram</td><td>{u['topped']} ★</td></tr>" for u in users)

    body = f"""<h1>Админ-панель</h1>
    {'<div class="flash">' + esc(msg) + '</div>' if msg else ''}{warns}
    <div class="stats"><div class="stat">Пользователей<b>{n_users}</b></div>
    <div class="stat">Пополнено звёзд<b>{topups_sum} ★</b></div>
    <div class="stat">Продаж<b>{n_sales}</b></div>
    <div class="stat">Единиц в наличии<b>{free_total}</b></div></div>

    <h2>Пополнить сток</h2>
    <div class="card"><form method="post" action="/admin/stock/add">
    <select name="product_id" required>{restock_opts}</select>
    <textarea name="items" placeholder="Одна единица товара — одна строка.&#10;Например номер, ссылка или данные доступа — то, что получит покупатель." required></textarea>
    <button>Добавить в сток</button></form></div>

    <h2>Разделы магазина</h2>
    <div class="card"><span class="muted">«Номера» и «Почты и сообщения» — встроенные разделы. Здесь вы создаёте новые плитки на главной, например «Telegram Premium», а потом добавляете в них опции.</span>
    <div style="overflow:auto"><table><tr><th>ID</th><th>Название</th><th>Иконка</th><th>Статус</th><th></th></tr>{cat_rows}</table></div>
    <form class="row" method="post" action="/admin/category/add"><input name="title" placeholder="Название, например Telegram Premium" required style="width:290px">
    <input name="subtitle" placeholder="Подпись под названием"><select name="icon">{icon_opt('crown')}</select><button>Создать раздел</button></form></div>

    <h2>Каталог и цены</h2>
    <div class="card" style="overflow:auto"><table><tr><th>ID</th><th>Раздел</th><th>Название</th><th>Цена</th><th>Сток</th><th>Статус</th><th>Управление</th></tr>{p_rows}</table></div>
    <div class="card"><b>Добавить позицию</b><form class="row" method="post" action="/admin/product/add">
    <select name="section">{opt('nums')}</select><select name="delivery">{deliv_opt('stock')}</select><input name="flag" placeholder="Флаг 🇩🇪" size="4">
    <input name="name" placeholder="Название" required><input name="stars" type="number" min="1" placeholder="Цена, ★" required style="width:110px">
    <input name="gram" placeholder="Цена в Gram (необязательно)" style="width:210px"><button>Добавить</button></form>
    <span class="muted">Флаг показывается только в разделе «Номера». Если цену в Gram не указать, она посчитается по курсу 1 ★ = 0,015 Gram.</span></div>
    <div class="card"><b>Быстро добавить опции в раздел</b><form method="post" action="/admin/options/add">
    <select name="section">{opt('nums')}</select><select name="delivery">{deliv_opt('manual')}</select>
    <textarea name="options" placeholder="По одной опции в строке: Название | цена в ★ | цена в Gram (необязательно)&#10;3 месяца | 1500&#10;12 месяцев | 2500 | 37,5" required></textarea>
    <button>Добавить опции</button></form>
    <span class="muted">«Вручную менеджером» — для товаров без готового кода, например Telegram Premium: покупатель платит, вам приходит уведомление, менеджер выдаёт вручную и отмечает заказ выполненным в «Продажах».</span></div>

    <h2>Продажи</h2>
    <div class="card" style="overflow:auto"><table><tr><th>№</th><th>Товар</th><th>Цена</th><th>Покупатель</th><th>Выдано</th></tr>{s_rows}</table></div>

    <h2>Заявки на активацию Gram</h2>
    <div class="card" style="overflow:auto"><table><tr><th>№</th><th>Юзернейм</th><th>Клиент</th><th>Статус</th></tr>{g_rows}</table></div>

    <h2>Пользователи и баланс</h2>
    <div class="card"><form class="row" method="get" action="/admin"><input name="q" value="{esc(q, quote=True)}" placeholder="Поиск по ID или @нику"><button class="secondary">Найти</button></form>
    <div style="overflow:auto"><table><tr><th>ID</th><th>Пользователь</th><th>Баланс</th><th>Пополнил</th></tr>{u_rows}</table></div></div>
    <div class="card"><b>Начислить или списать баланс</b><form class="row" method="post" action="/admin/user/balance">
    <input name="user_id" type="number" placeholder="ID пользователя" required>
    <input name="stars" type="number" placeholder="Звёзд (± число)" value="0" style="width:150px">
    <input name="gram" placeholder="Gram (± число)" value="0" style="width:150px"><button>Применить</button></form>
    <span class="muted">Gram-баланс пополняется только вручную — здесь.</span></div>

    <h2>Пополнения звёздами</h2>
    <div class="card" style="overflow:auto"><table><tr><th>№</th><th>Сумма</th><th>Пользователь</th><th></th></tr>{t_rows}</table></div>

    <h2>Настройки</h2>
    <div class="card"><form class="row" method="post" action="/admin/settings">
    <input name="manager" value="{esc(mgr, quote=True)}" placeholder="Ник менеджера без @">
    <input name="gram_price" type="number" min="1" value="{gram_activation_price()}" style="width:140px"><span class="muted">цена активации Gram, ★</span>
    <button>Сохранить</button></form></div>"""
    return admin_shell(body)


@app.get("/admin", response_class=HTMLResponse)
async def admin_home(request: Request, m: str = "", q: str = "", auth=Depends(admin_dep)):
    if auth:
        return auth
    return HTMLResponse(render_admin(m[:200], q[:50]))


def parse_gram(gram, stars):
    return to_hundredths(gram) if str(gram).strip() else js_round(stars * 1.5)


@app.post("/admin/product/add")
async def admin_product_add(section: str = Form(...), name: str = Form(...), flag: str = Form(""),
                            stars: int = Form(...), gram: str = Form(""), delivery: str = Form("stock"),
                            auth=Depends(admin_dep)):
    if auth:
        return auth
    if delivery not in ("stock", "manual") or stars < 1 or not name.strip():
        return back("Проверьте поля")
    try:
        g = parse_gram(gram, stars)
    except ValueError:
        return back("Цена в Gram указана неверно")
    with tx() as con:
        if not valid_section(con, section):
            return back("Раздел не найден")
        nxt = con.execute("SELECT COALESCE(MAX(sort),0)+1 FROM catalog").fetchone()[0]
        con.execute("INSERT INTO catalog(section,name,flag,stars,gram,sort,delivery) VALUES(?,?,?,?,?,?,?)",
                    (section, name.strip()[:60], flag.strip()[:8], stars, max(0, g), nxt, delivery))
    return back("Позиция добавлена")


@app.post("/admin/product/{pid}/edit")
async def admin_product_edit(pid: int, section: str = Form(...), name: str = Form(...), flag: str = Form(""),
                             stars: int = Form(...), gram: str = Form(...), delivery: str = Form("stock"),
                             auth=Depends(admin_dep)):
    if auth:
        return auth
    try:
        g = to_hundredths(gram)
    except ValueError:
        return back("Цена в Gram указана неверно")
    if delivery not in ("stock", "manual") or stars < 1 or not name.strip():
        return back("Проверьте поля")
    with tx() as con:
        if not valid_section(con, section):
            return back("Раздел не найден")
        con.execute("UPDATE catalog SET section=?,name=?,flag=?,stars=?,gram=?,delivery=? WHERE id=?",
                    (section, name.strip()[:60], flag.strip()[:8], stars, max(0, g), delivery, pid))
    return back("Сохранено")


@app.post("/admin/options/add")
async def admin_options_add(section: str = Form(...), delivery: str = Form("manual"), options: str = Form(...),
                            auth=Depends(admin_dep)):
    if auth:
        return auth
    if delivery not in ("stock", "manual"):
        return back("Проверьте поля")
    rows, bad = [], 0
    for ln in options.splitlines():
        if not ln.strip():
            continue
        parts = [x.strip() for x in ln.split("|")]
        try:
            stars = int(parts[1])
            g = parse_gram(parts[2] if len(parts) > 2 else "", stars)
            if not parts[0] or stars < 1:
                raise ValueError
            rows.append((parts[0][:60], stars, max(0, g)))
        except (ValueError, IndexError):
            bad += 1
    if not rows:
        return back("Не удалось разобрать строки. Формат: Название | цена в звёздах")
    with tx() as con:
        if not valid_section(con, section):
            return back("Раздел не найден")
        nxt = con.execute("SELECT COALESCE(MAX(sort),0)+1 FROM catalog").fetchone()[0]
        con.executemany("INSERT INTO catalog(section,name,flag,stars,gram,sort,delivery) VALUES(?,?,?,?,?,?,?)",
                        [(section, n, "", st, g, nxt + k, delivery) for k, (n, st, g) in enumerate(rows)])
    return back(f"Добавлено опций: {len(rows)}" + (f", пропущено строк: {bad}" if bad else ""))


@app.post("/admin/category/add")
async def admin_category_add(title: str = Form(...), subtitle: str = Form(""), icon: str = Form("star"),
                             auth=Depends(admin_dep)):
    if auth:
        return auth
    if not title.strip():
        return back("Введите название")
    with tx() as con:
        nxt = con.execute("SELECT COALESCE(MAX(sort),0)+1 FROM categories").fetchone()[0]
        con.execute("INSERT INTO categories(title,subtitle,icon,sort) VALUES(?,?,?,?)",
                    (title.strip()[:40], subtitle.strip()[:60], icon if icon in ICONS else "star", nxt))
    return back("Раздел создан. Добавьте в него опции — раздел появится в магазине, когда в нём будет хотя бы одна.")


@app.post("/admin/category/{cid}/edit")
async def admin_category_edit(cid: int, title: str = Form(...), subtitle: str = Form(""), icon: str = Form("star"),
                              auth=Depends(admin_dep)):
    if auth:
        return auth
    if not title.strip():
        return back("Введите название")
    with tx() as con:
        con.execute("UPDATE categories SET title=?, subtitle=?, icon=? WHERE id=?",
                    (title.strip()[:40], subtitle.strip()[:60], icon if icon in ICONS else "star", cid))
    return back("Сохранено")


@app.post("/admin/category/{cid}/toggle")
async def admin_category_toggle(cid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with tx() as con:
        con.execute("UPDATE categories SET active=1-active WHERE id=?", (cid,))
    return back("Готово")


@app.post("/admin/category/{cid}/delete")
async def admin_category_delete(cid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    key = f"c{cid}"
    with tx() as con:
        con.execute("DELETE FROM stock WHERE product_id IN (SELECT id FROM catalog WHERE section=?)", (key,))
        con.execute("DELETE FROM catalog WHERE section=?", (key,))
        con.execute("DELETE FROM categories WHERE id=?", (cid,))
    return back("Раздел удалён")


@app.post("/admin/sale/{sid}/done")
async def admin_sale_done(sid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with tx() as con:
        r = con.execute("SELECT user_id FROM sales WHERE id=? AND status='Новая'", (sid,)).fetchone()
        con.execute("UPDATE sales SET status='Выдано' WHERE id=?", (sid,))
    if r:
        spawn(notify(r["user_id"], f"✅ Ваш заказ №{sid} выполнен."))
    return back("Заказ отмечен выполненным")


@app.post("/admin/product/{pid}/toggle")
async def admin_product_toggle(pid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with tx() as con:
        con.execute("UPDATE catalog SET active=1-active WHERE id=?", (pid,))
    return back("Готово")


@app.post("/admin/product/{pid}/delete")
async def admin_product_delete(pid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with tx() as con:
        con.execute("DELETE FROM stock WHERE product_id=?", (pid,))
        con.execute("DELETE FROM catalog WHERE id=?", (pid,))
    return back("Позиция удалена")


@app.post("/admin/stock/add")
async def admin_stock_add(product_id: int = Form(...), items: str = Form(...), auth=Depends(admin_dep)):
    if auth:
        return auth
    lines = []
    seen = set()
    for ln in items.splitlines():
        ln = ln.strip()
        if ln and ln not in seen:
            seen.add(ln)
            lines.append(ln[:1000])
    lines = lines[:5000]
    if not lines:
        return back("Нечего добавлять")
    with tx() as con:
        if not con.execute("SELECT 1 FROM catalog WHERE id=?", (product_id,)).fetchone():
            return back("Позиция не найдена")
        con.executemany("INSERT INTO stock(product_id,data,added_at) VALUES(?,?,?)",
                        [(product_id, ln, now_s()) for ln in lines])
    return back(f"Добавлено в сток: {len(lines)} шт.")


@app.get("/admin/stock/{pid}", response_class=HTMLResponse)
async def admin_stock_view(pid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with rd() as con:
        p = con.execute("SELECT * FROM catalog WHERE id=?", (pid,)).fetchone()
        rows = con.execute("SELECT * FROM stock WHERE product_id=? ORDER BY sold, id DESC LIMIT 500", (pid,)).fetchall()
    if not p:
        return back("Позиция не найдена")
    tr = "".join(
        f"<tr><td>{s['id']}</td><td><pre>{esc(s['data'])}</pre></td>"
        f"<td>{'Продано ' + esc(s['sold_at'] or '') + '<br><span class=muted>' + str(s['sold_to']) + '</span>' if s['sold'] else 'В наличии'}</td><td>"
        + ("" if s["sold"] else
           f"<form method='post' action='/admin/stock/{s['id']}/delete'><button class='danger'>Убрать</button></form>")
        + "</td></tr>" for s in rows)
    body = (f"<p><a href='/admin'>← В админку</a></p><h1>Сток: {esc(p['flag'] or '')} {esc(p['name'])}</h1>"
            f"<div class='card' style='overflow:auto'><table><tr><th>ID</th><th>Данные</th><th>Статус</th><th></th></tr>{tr}</table></div>")
    return HTMLResponse(admin_shell(body))


@app.post("/admin/stock/{sid}/delete")
async def admin_stock_delete(sid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with tx() as con:
        r = con.execute("SELECT product_id FROM stock WHERE id=? AND sold=0", (sid,)).fetchone()
        con.execute("DELETE FROM stock WHERE id=? AND sold=0", (sid,))
    return RedirectResponse(f"/admin/stock/{r['product_id']}" if r else "/admin", status_code=303)


@app.post("/admin/user/balance")
async def admin_user_balance(user_id: int = Form(...), stars: int = Form(0), gram: str = Form("0"),
                             auth=Depends(admin_dep)):
    if auth:
        return auth
    try:
        g = to_hundredths(gram or "0")
    except ValueError:
        return back("Gram указан неверно")
    if not stars and not g:
        return back("Укажите сумму")
    with tx() as con:
        if not con.execute("SELECT 1 FROM members WHERE id=?", (user_id,)).fetchone():
            return back("Пользователь не найден — он должен хотя бы раз открыть бота")
        con.execute("UPDATE members SET stars=stars+?, gram=gram+? WHERE id=?", (stars, g, user_id))
        parts = []
        if stars:
            parts.append(f"{stars:+d} ★")
        if g:
            parts.append(f"{'+' if g > 0 else '−'}{fmt_gram(abs(g))} Gram")
        add_history(con, user_id, "Корректировка баланса", ", ".join(parts))
    spawn(notify(user_id, "💰 Ваш баланс изменён: " + ", ".join(parts)))
    return back("Баланс обновлён")


@app.post("/admin/gram/{gid}/status")
async def admin_gram_status(gid: int, status: str = Form(...), auth=Depends(admin_dep)):
    if auth:
        return auth
    if status not in ("Новая", "В работе", "Выполнена", "Отменена"):
        return back("Недопустимый статус")
    with tx() as con:
        con.execute("UPDATE gram_requests SET status=? WHERE id=?", (status, gid))
    return back("Статус обновлён")


@app.post("/admin/topup/{tid}/refund")
async def admin_refund(tid: int, auth=Depends(admin_dep)):
    if auth:
        return auth
    with rd() as con:
        t = con.execute("SELECT * FROM topups WHERE id=? AND refunded=0", (tid,)).fetchone()
    if not t:
        return back("Платёж не найден или уже возвращён")
    try:
        await bot.refund_star_payment(user_id=t["user_id"], telegram_payment_charge_id=t["charge_id"])
    except Exception as e:
        log.error("refund: %s", e)
        return back("Telegram не вернул платёж: " + str(e)[:120])
    with tx() as con:
        con.execute("UPDATE topups SET refunded=1 WHERE id=?", (tid,))
        con.execute("UPDATE members SET stars=stars-?, topped=MAX(0, topped-?) WHERE id=?",
                    (t["stars"], t["stars"], t["user_id"]))
        add_history(con, t["user_id"], "Возврат", f"−{t['stars']} ★ (возвращено на ваш счёт Telegram)")
    spawn(notify(t["user_id"], f"↩️ Вам возвращено {t['stars']} ★."))
    return back("Звёзды возвращены")


@app.post("/admin/settings")
async def admin_settings(manager: str = Form(""), gram_price: int = Form(25), auth=Depends(admin_dep)):
    if auth:
        return auth
    mgr = manager.strip().lstrip("@")
    if mgr and not re.fullmatch(r"[A-Za-z0-9_]{3,32}", mgr):
        return back("Ник менеджера: только латиница, цифры и _")
    if gram_price < 1:
        return back("Цена должна быть больше нуля")
    set_setting("manager", mgr)
    set_setting("gram_price", gram_price)
    return back("Настройки сохранены")


# ───────────────────────── запуск ─────────────────────────
if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="info")
