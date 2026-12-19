import os
import sqlite3
import httpx
import asyncio
from cryptography.fernet import Fernet, InvalidToken
import contextvars
from functools import wraps
from datetime import datetime, date, timedelta
import uuid
import re
from pathlib import Path

from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardButton, InlineKeyboardMarkup
)
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters
)

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
AI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
OWNER_TELEGRAM_ID = os.getenv("OWNER_TELEGRAM_ID", "").strip()
_current_db = contextvars.ContextVar("current_user_db", default=None)
if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN in the hosting panel environment variables.")

# ВАЖНО: путь к базе оставлен таким же, как в предыдущей версии.
DATA_DIR = Path("/app/data")
if not DATA_DIR.exists():
    DATA_DIR = Path("data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "ozonamon.db"  # Старая база владельца — сохраняется без изменений.
USER_DB_DIR = DATA_DIR / "users"
USER_DB_DIR.mkdir(parents=True, exist_ok=True)


def user_database(func):
    """Каждый Telegram-пользователь работает со своей SQLite-базой."""
    @wraps(func)
    async def wrapped(update, context, *args, **kwargs):
        user = update.effective_user
        if user is None:
            return await func(update, context, *args, **kwargs)
        # Если ID владельца задан, ему сохраняем старую базу; остальным — отдельные.
        if OWNER_TELEGRAM_ID and str(user.id) == OWNER_TELEGRAM_ID:
            path = DB_PATH
        else:
            path = USER_DB_DIR / f"{user.id}.db"
        token = _current_db.set(path)
        try:
            init_db()
            return await func(update, context, *args, **kwargs)
        finally:
            _current_db.reset(token)
    return wrapped

MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton("📦 Товары"), KeyboardButton("➕ Добавить товар")],
        [KeyboardButton("💰 Изменить себестоимость"), KeyboardButton("🗑 Удалить товар")],
        [KeyboardButton("🛒 Продажа"), KeyboardButton("↩️ Возврат")],
        [KeyboardButton("💸 Расход"), KeyboardButton("💰 Выплата")],
        [KeyboardButton("📊 Статистика"), KeyboardButton("🛠 Управление операциями")],
        [KeyboardButton("📜 История"), KeyboardButton("🧹 Сбросить продажи")],
        [KeyboardButton("📅 Продажа за день"), KeyboardButton("📦 Отправка FBO")],
        [KeyboardButton("📊 Отчёт за дату")],
        [KeyboardButton("🧮 Юнит-экономика"), KeyboardButton("🔌 Подключить Ozon")],
        [KeyboardButton("📈 Мониторинг цен и СПП")],
        [KeyboardButton("🔎 Поиск товара"), KeyboardButton("🤖 ИИ-помощник")],
        [KeyboardButton("🚀 Продвижение ПФ Ozon")],
        [KeyboardButton("⬅️ Назад"), KeyboardButton("🏠 Главное меню")],
    ],
    resize_keyboard=True
)

INPUT_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton("⬅️ Назад"), KeyboardButton("🏠 Главное меню")],
        [KeyboardButton("❌ Отмена")]
    ],
    resize_keyboard=True
)

NAV_BUTTONS = [
    [InlineKeyboardButton("⬅️ Назад", callback_data="nav_back"),
     InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
]

def connect():
    db_path = _current_db.get() or DB_PATH
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            unit_cost REAL NOT NULL,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            product_name TEXT,
            qty INTEGER NOT NULL DEFAULT 0,
            amount REAL NOT NULL DEFAULT 0,
            note TEXT,
            created_at TEXT NOT NULL,
            order_id TEXT
        )""")
        # Безопасная миграция старой базы: существующие операции не удаляются.
        columns = {row["name"] for row in c.execute("PRAGMA table_info(operations)")}
        if "order_id" not in columns:
            c.execute("ALTER TABLE operations ADD COLUMN order_id TEXT")
        c.execute("""CREATE TABLE IF NOT EXISTS ozon_api (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            client_id TEXT NOT NULL,
            api_key_encrypted TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS ozon_price_snapshots (
            offer_id TEXT PRIMARY KEY, product_id TEXT, sku TEXT,
            seller_price REAL, customer_price REAL, spp_percent REAL,
            checked_at TEXT NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS ozon_monitor_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            enabled INTEGER NOT NULL DEFAULT 1,
            threshold_spp_pp REAL NOT NULL DEFAULT 1,
            threshold_price_pct REAL NOT NULL DEFAULT 1,
            interval_minutes INTEGER NOT NULL DEFAULT 60,
            last_checked TEXT,
            last_error TEXT,
            product_count INTEGER NOT NULL DEFAULT 0
        )""")
        c.execute("INSERT OR IGNORE INTO ozon_monitor_settings(id) VALUES(1)")

def now():
    return datetime.now().isoformat(timespec="seconds")

def money(value):
    return f"{float(value):,.2f}".replace(",", " ").replace(".", ",") + " ₽"

def product_rows():
    with connect() as c:
        return c.execute("SELECT * FROM products ORDER BY name").fetchall()

def get_product(product_id):
    with connect() as c:
        return c.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()

def save_op(kind, product_name=None, qty=0, amount=0, note=None, order_id=None):
    with connect() as c:
        cur = c.execute(
            """INSERT INTO operations
            (kind, product_name, qty, amount, note, created_at, order_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (kind, product_name, int(qty), float(amount), note, now(), order_id)
        )
        return cur.lastrowid

def product_keyboard(action):
    rows = product_rows()
    if not rows:
        return None
    buttons = [
        [InlineKeyboardButton(
            f"{r['name']} · {money(r['unit_cost'])}/шт.",
            callback_data=f"{action}:{r['id']}"
        )]
        for r in rows
    ]
    buttons.extend(NAV_BUTTONS)
    buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="cancel")])
    return InlineKeyboardMarkup(buttons)

def cancel_keyboard():
    return InlineKeyboardMarkup(
        NAV_BUTTONS + [[InlineKeyboardButton("❌ Отмена", callback_data="cancel")]]
    )

# --- Калькулятор юнит-экономики ---
UNIT_STEPS = [
    ("category", "категорию товара"),
    ("scheme", "схему FBO/FBS"),
    ("commission_rate", "комиссию Ozon для категории и схемы"),
    ("cost", "себестоимость товара"),
    ("volume", "габариты или литраж"),
    ("drr", "ДРР"),
    ("spp", "процент СПП"),
    ("tax_system", "систему налогообложения"),
    ("tax_rate", "ставку налога"),
    ("vat", "ставку НДС"),
    ("buyout", "процент выкупа"),
    ("price", "цену продажи на Ozon"),
    ("packing", "стоимость упаковки"),
    ("extra", "дополнительные расходы"),
]


def parse_volume(value):
    value = value.strip().lower().replace(',', '.')
    if 'x' in value or 'х' in value:
        parts = re.split(r'[xх]', value)
        if len(parts) != 3:
            raise ValueError
        a, b, c = [float(x.strip()) for x in parts]
        if min(a, b, c) <= 0:
            raise ValueError
        return a * b * c / 1_000_000  # мм³ -> литры
    value = value.replace('литра', '').replace('литров', '').replace('литр', '').replace('л', '').strip()
    volume = float(value)
    if volume <= 0 or volume > 100000:
        raise ValueError
    return volume


def unit_step_keyboard(field):
    rows = []
    if field == 'scheme':
        rows = [[InlineKeyboardButton('FBO', callback_data='unit_set:scheme:FBO'),
                 InlineKeyboardButton('FBS', callback_data='unit_set:scheme:FBS')]]
    elif field == 'tax_system':
        rows = [[InlineKeyboardButton(x, callback_data=f'unit_set:tax_system:{x}') for x in ('УСН', 'АУСН', 'ОСНО')],
                [InlineKeyboardButton('Ввести % вручную', callback_data='unit_manual_tax')]]
    elif field == 'tax_rate':
        rows = [[InlineKeyboardButton('УСН 6%', callback_data='unit_set:tax_rate:6'),
                 InlineKeyboardButton('УСН 15%', callback_data='unit_set:tax_rate:15')],
                [InlineKeyboardButton('Ввести % вручную', callback_data='unit_manual:tax_rate')]]
    elif field == 'vat':
        rows = [[InlineKeyboardButton(f'{x}%', callback_data=f'unit_set:vat:{x}') for x in (0, 5, 7)],
                [InlineKeyboardButton(f'{x}%', callback_data=f'unit_set:vat:{x}') for x in (20, 22)],
                [InlineKeyboardButton('Ввести % вручную', callback_data='unit_manual:vat')]]
    elif field == 'spp':
        rows = [[InlineKeyboardButton('0%', callback_data='unit_set:spp:0')]]
    rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='unit_back')])
    rows.append([InlineKeyboardButton('🏠 Главное меню', callback_data='unit_menu')])
    return InlineKeyboardMarkup(rows)


async def unit_prompt(message, context):
    step = context.user_data.get('unit_step', 0)
    if step < 0 or step >= len(UNIT_STEPS):
        context.user_data['unit_step'] = 0
        step = 0
    field, _ = UNIT_STEPS[step]
    prompts = {
        'category': 'Шаг 1. Напишите название категории товара, как на Ozon.',
        'scheme': 'Шаг 2. Выберите схему:\nFBO — Ozon хранит и доставляет товар сам.\nFBS — товар хранится у вас, отправка со своего склада.',
        'commission_rate': 'Шаг 3. Введите комиссию Ozon для выбранной категории и схемы в процентах (возьмите актуальную ставку в кабинете Ozon Seller). Например 40.\n\nВажно: ставка зависит от категории, цены и условий продавца.',
        'cost': 'Шаг 4. Введите себестоимость товара в рублях.',
        'volume': 'Шаг 5. Введите габариты ДxШxВ в мм (например 250x140x80) или литраж вручную (например 1.3 л).',
        'drr': 'Шаг 6. Введите ДРР в процентах. Например 6.',
        'spp': 'Шаг 7. Укажите % СПП. Если СПП нет — нажмите 0.',
        'tax_system': 'Шаг 8. Выберите систему налогообложения: УСН / АУСН / ОСНО. Можно ввести ставку вручную.',
        'tax_rate': 'Шаг 9. Выберите ставку налога или введите процент вручную.',
        'vat': 'Шаг 10. Выберите ставку НДС или введите процент вручную.',
        'buyout': 'Шаг 11. Введите процент выкупа. Например 90.',
        'price': 'Шаг 12. Введите цену продажи на Ozon в рублях.',
        'packing': 'Шаг 13. Укажите стоимость упаковки в рублях. Если её нет — 0.',
        'extra': 'Шаг 14. Укажите дополнительные расходы на 1 единицу товара в рублях. Если их нет — 0.',
    }
    if field in ('scheme', 'tax_system', 'tax_rate', 'vat', 'spp'):
        await message.reply_text(prompts[field], reply_markup=unit_step_keyboard(field))
    else:
        await message.reply_text(prompts[field], reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton('⬅️ Назад', callback_data='unit_back')],
            [InlineKeyboardButton('🏠 Главное меню', callback_data='unit_menu')]
        ]))


async def finish_unit_calc(message, context):
    d = context.user_data.get('unit_data', {})
    required = [x[0] for x in UNIT_STEPS]
    if any(k not in d for k in required):
        await message.reply_text('Не все данные заполнены. Начните расчёт заново.', reply_markup=MENU)
        context.user_data.clear()
        return
    # Базовые ставки можно переопределить в настройках хостинга.
    scheme = d['scheme']
    commission_rate = float(d['commission_rate'])
    acquiring_rate = float(os.getenv('OZON_ACQUIRING_RATE', '1.5'))
    logistics_per_liter = float(os.getenv('OZON_LOGISTICS_PER_LITER', '58.92'))
    price = float(d['price'])
    buyer_price = price * (1 - float(d['spp']) / 100)
    commission = price * commission_rate / 100
    acquiring = price * acquiring_rate / 100
    logistics = float(d['volume']) * logistics_per_liter
    drr = price * float(d['drr']) / 100
    tax = buyer_price * float(d['tax_rate']) / 100
    vat = buyer_price * float(d['vat']) / 100
    external = float(d['cost']) + float(d['packing']) + float(d['extra']) + tax + vat
    marketplace = commission + acquiring + logistics + drr
    margin = price - external - marketplace
    margin_pct = (margin / price * 100) if price else 0
    context.user_data['unit_result'] = dict(d)
    lines = [
        f"📦 Юнит-экономика Ozon ({scheme})",
        f"Товар: {d['category']}",
        f"Цена продажи: {money(price)}",
        f"СПП: {d['spp']:.2f}% | Цена покупателя: {money(buyer_price)}",
        f"Себестоимость: {money(d['cost'])}",
        f"Объём: {d['volume']:.3f} л | Выкуп: {d['buyout']:.2f}%",
        f"Комиссия категории: {commission_rate:.2f}% | Налог: {d['tax_system']} {d['tax_rate']:.2f}% | НДС: {d['vat']:.2f}%",
        '', 'Расходы:',
        f"• Комиссия ({commission_rate:.2f}%): {money(commission)}",
        f"• Эквайринг ({acquiring_rate:.2f}%): {money(acquiring)}",
        f"• Логистика: {money(logistics)}",
        f"• ДРР ({d['drr']:.2f}%): {money(drr)}",
        f"• Упаковка: {money(d['packing'])}",
        f"• Доп. расходы: {money(d['extra'])}",
        f"• Налог от цены покупателя: {money(tax)}",
        f"• НДС (расчётно): {money(vat)}",
        '', 'Итоги:',
        f"Внешние расходы: {money(external)}",
        f"Расходы маркетплейса: {money(marketplace)}",
        f"Маржа на 1 ед.: {money(margin)}",
        f"% маржи от цены продажи: {margin_pct:.2f}%",
        '', '⚠️ Предварительный расчёт. Тариф комиссии и логистики зависят от категории, схемы и условий Ozon. Проверьте ставки в настройках и кабинете продавца.'
    ]
    fields = [x[0] for x in UNIT_STEPS]
    buttons = [[InlineKeyboardButton('Изменить: ' + UNIT_STEPS[i][1], callback_data='unit_edit:' + field)]
               for i, field in enumerate(fields)]
    buttons = [[InlineKeyboardButton('🔄 Новый расчёт', callback_data='unit_new')],
               [InlineKeyboardButton('✏️ Изменить значения', callback_data='unit_edit_menu')],
               [InlineKeyboardButton('🏠 В главное меню', callback_data='unit_menu')]]
    context.user_data['flow'] = None
    await message.reply_text('\n'.join(lines), reply_markup=InlineKeyboardMarkup(buttons))

# --- Ozon Seller API: мониторинг цен и расчётной СПП ---
OZON_API_BASE = "https://api-seller.ozon.ru"
OZON_CHECK_INTERVAL = max(15, int(os.getenv("OZON_CHECK_INTERVAL_MINUTES", "60")))

def credential_cipher():
    key = os.getenv("OZON_CREDENTIALS_KEY", "").strip()
    if not key:
        raise RuntimeError("В Bothost не задан OZON_CREDENTIALS_KEY (ключ Fernet).")
    return Fernet(key.encode())

def save_ozon_credentials(client_id, api_key):
    encrypted = credential_cipher().encrypt(api_key.encode()).decode()
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO ozon_api(id, client_id, api_key_encrypted, created_at) VALUES(1,?,?,?)",
                  (client_id, encrypted, now()))
        c.execute("UPDATE ozon_monitor_settings SET enabled=1, last_error=NULL WHERE id=1")

def get_ozon_credentials():
    with connect() as c:
        row = c.execute("SELECT client_id, api_key_encrypted FROM ozon_api WHERE id=1").fetchone()
    if not row:
        return None
    api_key = credential_cipher().decrypt(row["api_key_encrypted"].encode()).decode()
    return row["client_id"], api_key

async def ozon_post(client_id, api_key, path, payload):
    headers = {"Client-Id": str(client_id), "Api-Key": api_key, "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=35) as client:
        response = await client.post(OZON_API_BASE + path, headers=headers, json=payload)
        if response.status_code >= 400:
            # Не включаем заголовки и ключи в текст ошибки.
            raise RuntimeError(f"Ozon API вернул HTTP {response.status_code}: {response.text[:350]}")
        return response.json()

async def fetch_ozon_prices(client_id, api_key):
    cursor = ""
    all_items = []
    for _ in range(30):
        payload = {"filter": {"visibility": "ALL"}, "limit": 1000, "cursor": cursor}
        data = await ozon_post(client_id, api_key, "/v5/product/info/prices", payload)
        result = data.get("result", data)
        items = result.get("items", []) or []
        all_items.extend(items)
        next_cursor = result.get("cursor", "") or ""
        total = result.get("total_items", result.get("total", 0)) or 0
        if not next_cursor or next_cursor == cursor or (total and len(all_items) >= total):
            break
        cursor = next_cursor
    return all_items

def _as_amount(value):
    if isinstance(value, dict):
        # В ответах Seller API денежные значения могут приходить как строкой,
        # так и вложенным объектом.
        for key in ("amount", "value", "price", "customer_price"):
            if value.get(key) not in (None, ""):
                return _as_amount(value[key])
        return None
    try:
        return float(str(value).replace(",", ".")) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None

def _price_object(item):
    value = item.get("price")
    return value if isinstance(value, dict) else {}


def parse_seller_price(item):
    """Цена продавца из актуальных полей Seller API; marketing_price не используем."""
    price_obj = _price_object(item)
    candidates = [
        item.get("marketing_seller_price"),
        price_obj.get("marketing_seller_price"),
        price_obj.get("price"),
        item.get("price") if not isinstance(item.get("price"), dict) else None,
        item.get("base_price"),
    ]
    for value in candidates:
        amount = _as_amount(value)
        if amount is not None and amount > 0:
            return amount
    return None


def parse_old_price(item):
    price_obj = _price_object(item)
    for value in (price_obj.get("old_price"), item.get("old_price")):
        amount = _as_amount(value)
        if amount is not None and amount > 0:
            return amount
    return None


def _norm_report_header(value):
    value = str(value or "").strip().lower().replace("ё", "е")
    return re.sub(r"[\s\.,;:/\\()\-]+", " ", value).strip()


def _parse_ozon_products_report(content):
    """Возвращает {sku: (цена_на_сайте, spp)} из XLSX/CSV отчёта Ozon."""
    rows = []
    # Ozon может отдавать файл в XLSX либо CSV в зависимости от версии отчёта.
    if content[:2] == b"PK":
        try:
            from openpyxl import load_workbook
            from io import BytesIO
            workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
            sheet = workbook.active
            rows = list(sheet.iter_rows(values_only=True))
            workbook.close()
        except Exception as exc:
            raise RuntimeError(f"Не удалось прочитать XLSX-отчёт Ozon: {exc}")
    else:
        import csv
        import io
        decoded = None
        for encoding in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                decoded = content.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            raise RuntimeError("Не удалось определить кодировку отчёта Ozon.")
        sample = decoded[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\\t")
        except csv.Error:
            dialect = csv.excel
        rows = list(csv.reader(io.StringIO(decoded), dialect))

    if not rows:
        return {}

    headers = [_norm_report_header(x) for x in rows[0]]
    def find_col(predicates):
        for idx, header in enumerate(headers):
            if any(predicate(header) for predicate in predicates):
                return idx
        return None

    price_col = find_col([
        lambda h: h == "цена на сайте",
        lambda h: h.startswith("цена на сайте "),
        lambda h: "текущая цена с учетом скидки" in h,
        lambda h: "цена покупателя" in h,
    ])
    if price_col is None:
        raise RuntimeError(
            "В отчёте Ozon не найден столбец «Цена на сайте». "
            "Проверьте состав отчёта в кабинете Seller."
        )

    sku_cols = [
        idx for idx, header in enumerate(headers)
        if "sku" in header and ("ozon" in header or header == "sku")
    ]
    if not sku_cols:
        sku_cols = [idx for idx, header in enumerate(headers) if header.endswith("sku")]
    if not sku_cols:
        raise RuntimeError("В отчёте Ozon не найдены столбцы Ozon SKU.")

    spp_col = find_col([
        lambda h: h == "спп",
        lambda h: h.startswith("спп "),
        lambda h: "скидка постоянного покупателя" in h,
        lambda h: "скидка постоянного клиента" in h,
    ])

    result = {}
    for row in rows[1:]:
        if not row:
            continue
        price = _as_amount(row[price_col] if price_col < len(row) else None)
        if price is None or price <= 0:
            continue
        spp = _as_amount(row[spp_col] if spp_col is not None and spp_col < len(row) else None)
        for sku_col in sku_cols:
            sku = str(row[sku_col]).strip() if sku_col < len(row) and row[sku_col] not in (None, "") else ""
            if sku and sku.lower() not in ("none", "nan", "0"):
                result[sku] = (price, spp)
    return result


async def fetch_customer_prices(client_id, api_key, items):
    """
    Получает покупательскую цену из официального отчёта товаров.
    СПП заполняется только если отдельный столбец СПП действительно присутствует.
    """
    month = datetime.now().strftime("%Y-%m")
    created = await ozon_post(
        client_id, api_key, "/v1/report/products/create",
        {"date": month, "language": "RU"}
    )
    code = (created.get("result") or {}).get("code") or created.get("code")
    if not code:
        raise RuntimeError("Ozon не вернул код отчёта товаров.")

    report_info = {}
    # Отчёты обычно формируются асинхронно. Ждём до 60 секунд.
    for attempt in range(20):
        report_info = await ozon_post(client_id, api_key, "/v1/report/info", {"code": code})
        result = report_info.get("result") or report_info
        status = str(result.get("status") or "").lower()
        if status == "success" and result.get("file"):
            file_url = result["file"]
            break
        if status == "failed":
            raise RuntimeError("Ozon не смог сформировать отчёт товаров: " + str(result.get("error") or "ошибка без описания"))
        if attempt < 19:
            await asyncio.sleep(3)
    else:
        raise RuntimeError("Отчёт товаров Ozon ещё не готов за 60 секунд. Повторите проверку позже.")

    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        response = await client.get(file_url)
        response.raise_for_status()
        report_bytes = response.content

    by_sku = _parse_ozon_products_report(report_bytes)
    result_map = {}
    for item in items:
        sku = str(item.get("sku") or "").strip()
        if sku and sku in by_sku:
            result_map[sku] = by_sku[sku]
    return result_map


def format_current_prices(items):
    rows = []
    for item in items:
        offer = str(item.get("offer_id") or item.get("product_id") or "Без артикула").strip()
        sku = str(item.get("sku") or "")
        seller_price = parse_seller_price(item)
        old_price = parse_old_price(item)
        customer_price = _as_amount(item.get("customer_price"))
        spp = _as_amount(item.get("spp_percent"))
        if seller_price is None:
            continue
        line = f"• {offer}"
        if sku:
            line += f" (SKU {sku})"
        line += f" — {money(seller_price)} ваша цена"
        if customer_price is not None:
            line += f", {money(customer_price)} цена на сайте"
        if spp is not None:
            line += f", СПП {spp:.1f}%"
        if old_price is not None and old_price > seller_price:
            line += f" (до скидки {money(old_price)})"
        rows.append(line)
    return rows


def monitor_settings():
    with connect() as c:
        row = c.execute("SELECT * FROM ozon_monitor_settings WHERE id=1").fetchone()
    return dict(row) if row else {"enabled": 1, "threshold_spp_pp": 1, "threshold_price_pct": 1,
                                  "interval_minutes": 60, "last_checked": None,
                                  "last_error": None, "product_count": 0}

def set_monitor_enabled(enabled):
    with connect() as c:
        c.execute("UPDATE ozon_monitor_settings SET enabled=? WHERE id=1", (1 if enabled else 0,))

def set_monitor_error(db_path, error):
    token = _current_db.set(Path(db_path))
    try:
        init_db()
        with connect() as c:
            c.execute("UPDATE ozon_monitor_settings SET last_checked=?, last_error=? WHERE id=1",
                      (now(), str(error)[:350]))
    finally:
        _current_db.reset(token)

def monitor_panel_text():
    settings = monitor_settings()
    creds = get_ozon_credentials()
    with connect() as c:
        count = c.execute("SELECT COUNT(*) FROM ozon_price_snapshots").fetchone()[0]
        customer_count = c.execute("SELECT COUNT(*) FROM ozon_price_snapshots WHERE customer_price IS NOT NULL").fetchone()[0]
        spp_count = c.execute("SELECT COUNT(*) FROM ozon_price_snapshots WHERE spp_percent IS NOT NULL").fetchone()[0]
    status = "✅ включён" if settings["enabled"] else "⏸ выключен"
    if not creds:
        status = "⚠️ Seller API не подключён"
    last_raw = settings.get("last_checked")
    if last_raw:
        try:
            last = datetime.fromisoformat(last_raw).strftime("%d.%m %H:%M")
        except (TypeError, ValueError):
            last = str(last_raw)
    else:
        last = "ещё не выполнялась"
    lines = [
        "📈 МОНИТОРИНГ ЦЕН И СПП", "",
        f"Кабинет: {creds[0] if creds else 'не подключён'}",
        f"Статус: {status}",
        f"Товары: {count} SKU с сохранённой историей",
        "Отслеживаю: моя цена и цена на сайте для покупателя; СПП — только если Ozon передаёт отдельное значение",
        f"Данные покупателя: {customer_count} SKU; данные СПП: {spp_count} SKU",
        "Сигнал: цена продавца / покупателя от 1%; СПП от 1 п.п. при наличии данных",
        f"Проверка: каждый {settings.get('interval_minutes', 60)} час(а)",
        "Тихие часы: отключены (24/7)",
        f"Последняя проверка: {last}",
    ]
    if settings.get("last_error"):
        lines += ["", "⚠️ Последняя ошибка: " + str(settings["last_error"])[:250]]
    if creds and customer_count == 0:
        lines += ["", "ℹ️ Цена покупателя загружается из официального отчёта товаров Ozon. Если данных пока нет, проверьте последнюю ошибку и доступность отчёта. СПП не рассчитывается по разнице цен."]
    return "\n".join(lines)

async def check_one_ozon_db(db_path):
    token = _current_db.set(Path(db_path))
    try:
        init_db()
        settings = monitor_settings()
        creds = get_ozon_credentials()
        if not creds or not settings.get("enabled", 1):
            return {"changes": [], "items": [], "count": 0, "checked_at": None}
        client_id, api_key = creds
        items = await fetch_ozon_prices(client_id, api_key)
        customer_error = None
        try:
            customer_map = await fetch_customer_prices(client_id, api_key, items)
        except Exception as exc:
            # Сбой отчёта товаров не должен останавливать мониторинг основной цены.
            customer_map = {}
            customer_error = ("Отчёт цены на сайте: " + str(exc))[:350]
        changes = []
        current_rows = []
        checked = now()
        price_threshold = float(settings.get("threshold_price_pct", 1.0))
        spp_threshold = float(settings.get("threshold_spp_pp", 1.0))
        valid_count = 0
        with connect() as c:
            for item in items:
                offer = str(item.get("offer_id") or item.get("product_id") or "").strip()
                if not offer:
                    continue
                seller_price = parse_seller_price(item)
                if seller_price is None:
                    continue
                valid_count += 1
                sku = str(item.get("sku") or "")
                customer_price, spp = customer_map.get(sku, (None, None))
                current_rows.append({
                    "offer_id": offer,
                    "sku": sku,
                    "seller_price": seller_price,
                    "old_price": parse_old_price(item),
                    "customer_price": customer_price,
                    "spp_percent": spp,
                })
                old = c.execute("SELECT * FROM ozon_price_snapshots WHERE offer_id=?", (offer,)).fetchone()
                if old:
                    if old["seller_price"] is not None and float(old["seller_price"]) > 0:
                        old_price = float(old["seller_price"])
                        diff = seller_price - old_price
                        pct = diff / old_price * 100
                        if abs(pct) >= price_threshold:
                            direction = "увеличилась" if diff > 0 else "уменьшилась"
                            changes.append(f"💰 {offer} (SKU {sku}): ваша цена {direction} на {abs(pct):.2f}%. Было {old_price:.2f} ₽ → стало {seller_price:.2f} ₽.")
                    if customer_price is not None and old["customer_price"] is not None and float(old["customer_price"]) > 0:
                        old_customer = float(old["customer_price"])
                        customer_diff_pct = (customer_price - old_customer) / old_customer * 100
                        if abs(customer_diff_pct) >= price_threshold:
                            direction = "увеличилась" if customer_diff_pct > 0 else "уменьшилась"
                            changes.append(f"🛍 {offer} (SKU {sku}): цена покупателя {direction} на {abs(customer_diff_pct):.2f}%. Было {old_customer:.2f} ₽ → стало {customer_price:.2f} ₽.")
                    if spp is not None and old["spp_percent"] is not None:
                        old_spp = float(old["spp_percent"])
                        spp_diff = spp - old_spp
                        if abs(spp_diff) >= spp_threshold:
                            direction = "увеличилась" if spp_diff > 0 else "уменьшилась"
                            changes.append(f"🎯 {offer} (SKU {sku}): СПП {direction} на {abs(spp_diff):.2f} п.п. Было {old_spp:.2f}% → стало {spp:.2f}%.")
                c.execute(
                    """INSERT INTO ozon_price_snapshots
                    (offer_id,product_id,sku,seller_price,customer_price,spp_percent,checked_at)
                    VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(offer_id) DO UPDATE SET
                        product_id=excluded.product_id,
                        sku=excluded.sku,
                        seller_price=excluded.seller_price,
                        customer_price=COALESCE(excluded.customer_price, ozon_price_snapshots.customer_price),
                        spp_percent=COALESCE(excluded.spp_percent, ozon_price_snapshots.spp_percent),
                        checked_at=excluded.checked_at""",
                    (offer, str(item.get("product_id") or ""), sku, seller_price, customer_price, spp, checked)
                )
            c.execute("UPDATE ozon_monitor_settings SET last_checked=?, last_error=?, product_count=? WHERE id=1",
                      (checked, customer_error, valid_count))
        return {"changes": changes, "items": current_rows, "count": valid_count,
                "checked_at": checked, "customer_error": customer_error}
    finally:
        _current_db.reset(token)

def split_telegram_text(text, limit=3800):
    chunks = []
    current = ""
    for paragraph in text.split("\n"):
        candidate = paragraph if not current else current + "\n" + paragraph
        if len(candidate) > limit and current:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks

async def ozon_monitor_loop(app):
    await asyncio.sleep(20)
    while True:
        db_paths = [DB_PATH] + list(USER_DB_DIR.glob("*.db"))
        for path in db_paths:
            try:
                result = await check_one_ozon_db(path)
                changes = result["changes"]
                if changes:
                    user_id = int(OWNER_TELEGRAM_ID) if path == DB_PATH and OWNER_TELEGRAM_ID else (int(path.stem) if path.parent == USER_DB_DIR else None)
                    if user_id:
                        text_msg = "🔔 Ozon изменил цены / СПП\n\n" + "\n\n".join(changes[:30])
                        if len(changes) > 30:
                            text_msg += f"\n\nИ ещё изменений: {len(changes)-30}."
                        for chunk in split_telegram_text(text_msg):
                            await app.bot.send_message(chat_id=user_id, text=chunk)
            except Exception as exc:
                set_monitor_error(path, exc)
                print(f"Ozon monitor error for {path.name}: {str(exc)[:250]}")
        await asyncio.sleep(OZON_CHECK_INTERVAL * 60)

async def post_init(app):
    app.create_task(ozon_monitor_loop(app))


def period_start(period):
    today = date.today()
    if period == "day":
        return today.isoformat()
    if period == "week":
        return (today - timedelta(days=6)).isoformat()
    if period == "month":
        return today.replace(day=1).isoformat()
    return "0001-01-01"

def stats_text(period):
    start = period_start(period)
    label = {
        "day": "сегодня",
        "week": "за последние 7 дней",
        "month": "с начала месяца",
        "all": "за всё время"
    }[period]
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM operations WHERE date(created_at) >= date(?) ORDER BY created_at",
            (start,)
        ).fetchall()

    sold = {}
    returned = {}
    shipped = {}
    sold_qty = returned_qty = shipped_qty = 0
    shipment_ids = set()
    sold_cost = returned_cost = shipped_cost = expenses = payouts = 0.0

    for r in rows:
        kind = r["kind"]
        name = (r["product_name"] or "Без названия").strip()
        qty = int(r["qty"] or 0)
        amount = float(r["amount"] or 0)
        if kind == "sale":
            item = sold.setdefault(name, {"qty": 0, "cost": 0.0})
            item["qty"] += qty
            item["cost"] += amount
            sold_qty += qty
            sold_cost += amount
        elif kind == "return":
            item = returned.setdefault(name, {"qty": 0, "cost": 0.0})
            item["qty"] += qty
            item["cost"] += amount
            returned_qty += qty
            returned_cost += amount
        elif kind == "shipment":
            if r["order_id"]:
                shipment_ids.add(r["order_id"])
            item = shipped.setdefault(name, {"qty": 0, "cost": 0.0})
            item["qty"] += qty
            item["cost"] += amount
            shipped_qty += qty
            shipped_cost += amount
        elif kind == "expense":
            expenses += amount
        elif kind == "payout":
            payouts += amount

    sold_lines = [
        f"• {name} — {item['qty']} шт. · {money(item['cost'])}"
        for name, item in sorted(sold.items(), key=lambda x: x[0].casefold())
    ]
    return_lines = [
        f"• {name} — {item['qty']} шт. · {money(item['cost'])}"
        for name, item in sorted(returned.items(), key=lambda x: x[0].casefold())
    ]
    shipment_lines = [
        f"• {name} — {item['qty']} шт. · {money(item['cost'])}"
        for name, item in sorted(shipped.items(), key=lambda x: x[0].casefold())
    ]

    # Краткий свод по каждому товару: только итоговое количество.
    # Возвраты вычитаются, так как товар возвращается продавцу, а не на FBO.
    all_product_names = set(sold) | set(returned) | set(shipped)
    product_totals = []
    total_net_sold_qty = total_fbo_qty = total_combined_qty = 0
    total_net_sold_cost = total_fbo_cost = total_combined_cost = 0.0

    for name in sorted(all_product_names, key=str.casefold):
        sold_item = sold.get(name, {})
        returned_item = returned.get(name, {})
        shipped_item = shipped.get(name, {})

        sold_for_product = sold_item.get("qty", 0)
        returned_for_product = returned_item.get("qty", 0)
        shipped_for_product = shipped_item.get("qty", 0)

        sold_cost_for_product = sold_item.get("cost", 0)
        returned_cost_for_product = returned_item.get("cost", 0)
        shipped_cost_for_product = shipped_item.get("cost", 0)

        net_sold_for_product = sold_for_product - returned_for_product
        combined_qty = net_sold_for_product + shipped_for_product
        net_sold_cost_for_product = sold_cost_for_product - returned_cost_for_product
        combined_cost = net_sold_cost_for_product + shipped_cost_for_product

        total_net_sold_qty += net_sold_for_product
        total_fbo_qty += shipped_for_product
        total_combined_qty += combined_qty
        total_net_sold_cost += net_sold_cost_for_product
        total_fbo_cost += shipped_cost_for_product
        total_combined_cost += combined_cost

        product_totals.append(f"• {name} — {combined_qty} шт.")

    net_cost = sold_cost - returned_cost + expenses

    return (
        f"📊 Статистика {label}\n\n"
        f"🛒 ПРОДАНО ПО ТОВАРАМ\n"
        + ("\n".join(sold_lines) if sold_lines else "Пока нет продаж.")
        + f"\n\nВсего продано: {sold_qty} шт.\n"
        f"Себестоимость продаж: {money(sold_cost)}\n\n"
        f"↩️ ВОЗВРАЩЕНО ПО ТОВАРАМ\n"
        + ("\n".join(return_lines) if return_lines else "Пока нет возвратов.")
        + f"\n\nВсего возвращено: {returned_qty} шт.\n"
        f"Себестоимость возвратов: −{money(returned_cost)}\n\n"
        f"📦 ОТПРАВКИ FBO\n"
        + ("\n".join(shipment_lines) if shipment_lines else "Пока нет отправок FBO.")
        + f"\n\nПоставок: {len(shipment_ids)}\nВсего отправлено: {shipped_qty} шт.\nСебестоимость отправок: {money(shipped_cost)}\n\n"
        f"📊 СВОД ПО ТОВАРАМ\n"
        + ("\n".join(product_totals) if product_totals else "Пока нет данных по товарам.")
        + f"\n\nИТОГО: {total_combined_qty} шт. · {money(total_combined_cost)}\n\n"
        f"💸 РАСХОДЫ\n"
        f"{money(expenses)}\n\n"
        f"📦 ИТОГОВАЯ СЕБЕСТОИМОСТЬ С РАСХОДАМИ\n"
        f"{money(sold_cost)} − {money(returned_cost)} + {money(expenses)} = {money(net_cost)}\n\n"
        f"💰 ПОЛУЧЕНО ВЫПЛАТ ОТ OZON: {money(payouts)}\n\n"
        "Показатели рассчитаны по сохранённым операциям и себестоимости на момент записи. "
        "Это не выручка и не бухгалтерская чистая прибыль."
    )

def ozon_monitor_keyboard():
    settings = monitor_settings()
    toggle_label = "⏸ Выключить мониторинг" if settings.get("enabled", 1) else "▶️ Включить мониторинг"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Проверить сейчас", callback_data="ozon_monitor_check")],
        [InlineKeyboardButton(toggle_label, callback_data="ozon_monitor_toggle")],
        [InlineKeyboardButton("🔌 Проверить Seller API", callback_data="ozon_status")],
        [InlineKeyboardButton("🔑 Подключить / переподключить", callback_data="ozon_connect")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
    ])

@user_database
async def show_monitor_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(monitor_panel_text(), reply_markup=ozon_monitor_keyboard())

@user_database
async def show_promotion_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Минимальная панель ПФ: только проверка реального подключения Seller API."""
    await update.message.reply_text(
        "🚀 ПРОДВИЖЕНИЕ ПФ OZON\n\n"
        "Нажмите кнопку ниже, чтобы проверить подключение Ozon Seller API.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔌 Проверить подключение Seller API", callback_data="ozon_status")],
            [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
        ])
    )


@user_database
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text(
        "Добро пожаловать в OZONAMON 10!\n\n"
        "Теперь товары для продаж и возвратов выбираются кнопками. "
        "Себестоимость можно менять, а ошибочные операции — удалять.",
        reply_markup=MENU
    )

@user_database
async def show_products(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = product_rows()
    if not rows:
        await update.message.reply_text("Каталог пуст. Нажмите «➕ Добавить товар».", reply_markup=MENU)
        return
    lines = [f"• {r['name']} — {money(r['unit_cost'])}/шт." for r in rows]
    await update.message.reply_text("📦 Товары в каталоге:\n\n" + "\n".join(lines), reply_markup=MENU)

@user_database
async def add_product_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["flow"] = "add_name"
    await update.message.reply_text("Введите название нового товара:", reply_markup=INPUT_MENU)

async def begin_product_action(query, context, action, title):
    keyboard = product_keyboard(action)
    if not keyboard:
        await query.message.reply_text("В каталоге пока нет товаров.", reply_markup=MENU)
        return
    await query.message.reply_text(title, reply_markup=keyboard)

@user_database
async def begin_sale(update, context):
    await update.message.reply_text(
        "🛒 Выберите товар для продажи:",
        reply_markup=product_keyboard("sale") or cancel_keyboard()
    )

@user_database
async def begin_return(update, context):
    await update.message.reply_text(
        "↩️ Выберите товар, который вернули:",
        reply_markup=product_keyboard("return") or cancel_keyboard()
    )

@user_database
async def begin_cost_change(update, context):
    await update.message.reply_text(
        "💰 Выберите товар, у которого нужно изменить себестоимость:",
        reply_markup=product_keyboard("cost") or cancel_keyboard()
    )

@user_database
async def begin_delete_product(update, context):
    await update.message.reply_text(
        "🗑 Выберите товар для удаления:",
        reply_markup=product_keyboard("delete_product") or cancel_keyboard()
    )

@user_database
async def begin_expense(update, context):
    context.user_data["flow"] = "expense_name"
    await update.message.reply_text(
        "Напишите название расхода (например, доставка или упаковка):",
        reply_markup=INPUT_MENU
    )

@user_database
async def begin_search(update, context):
    context.user_data["flow"] = "search"
    await update.message.reply_text("Введите название или часть названия товара:", reply_markup=INPUT_MENU)


@user_database
async def begin_ai_assistant(update, context):
    context.user_data["flow"] = "ai_question"
    await update.message.reply_text(
        "🤖 ИИ-помощник OZONAMON 10\n\n"
        "Напишите вопрос: например, как посчитать себестоимость, "
        "разобрать расходы или улучшить учёт продаж.\n\n"
        "ИИ-помощник требует OPENAI_API_KEY в настройках Bothost.",
        reply_markup=INPUT_MENU
    )


async def ask_ai(question, context):
    if not OPENAI_API_KEY:
        return (
            "ИИ-помощник пока не подключён.\n\n"
            "Добавьте переменную OPENAI_API_KEY в настройках приложения Bothost "
            "и укажите свой API-ключ OpenAI. Не отправляйте ключ в чат и не публикуйте его."
        )
    history = context.user_data.setdefault("ai_history", [])
    history.append({"role": "user", "content": question})
    history = history[-10:]
    payload = {
        "model": AI_MODEL,
        "input": [
            {"role": "system", "content": (
                "Ты — краткий и понятный помощник владельца небольшого магазина. "
                "Помогай с учётом товаров, себестоимостью, продажами, возвратами, "
                "расходами и работой с маркетплейсами. Отвечай по-русски, простыми словами. "
                "Не выдумывай данные магазина: если цифр не дали, попроси их."
            )},
            *history
        ],
        "max_output_tokens": 700
    }
    try:
        async with httpx.AsyncClient(timeout=35) as client:
            response = await client.post(
                "https://api.openai.com/v1/responses",
                headers={
                    "Authorization": f"Bearer {OPENAI_API_KEY}",
                    "Content-Type": "application/json"
                },
                json=payload
            )
            response.raise_for_status()
            data = response.json()
        answer_parts = []
        for item in data.get("output", []):
            for content in item.get("content", []):
                if content.get("type") == "output_text":
                    answer_parts.append(content.get("text", ""))
        answer = "\n".join(part for part in answer_parts if part).strip()
        if not answer:
            answer = "Не получилось получить ответ. Попробуйте задать вопрос иначе."
        history.append({"role": "assistant", "content": answer})
        context.user_data["ai_history"] = history[-10:]
        return answer[:4000]
    except httpx.HTTPStatusError as exc:
        return f"Ошибка ИИ-сервиса ({exc.response.status_code}). Проверьте API-ключ и доступ к модели."
    except Exception:
        return "Не удалось связаться с ИИ-сервисом. Попробуйте позже."


@user_database
async def begin_batch_sale(update, context):
    rows = product_rows()
    if not rows:
        await update.message.reply_text("Сначала добавьте товары в каталог.", reply_markup=MENU)
        return
    context.user_data["batch_sale_items"] = []
    await send_batch_sale_picker(update.message, context)

async def send_batch_sale_picker(message, context):
    rows = product_rows()
    buttons = [
        [InlineKeyboardButton(f"{r['name']} · {money(r['unit_cost'])}/шт.",
                              callback_data=f"batch_sale:{r['id']}")]
        for r in rows
    ]
    buttons.append([InlineKeyboardButton("✅ Завершить и сохранить продажу", callback_data="batch_sale_done")])
    buttons.extend(NAV_BUTTONS)
    buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="cancel")])
    cart = context.user_data.get("batch_sale_items", [])
    summary = "Пока ничего не добавлено."
    if cart:
        summary = "Добавлено в дневную продажу:\n" + "\n".join(
            f"• {item['name']} — {item['qty']} шт. × {money(item['unit_cost'])} = {money(item['qty'] * item['unit_cost'])}"
            for item in cart
        )
    await message.reply_text(
        "📅 Продажа за день\n\nВыбирай товар, вводи количество. "
        "Можно добавить несколько товаров.\n\n" + summary,
        reply_markup=InlineKeyboardMarkup(buttons)
    )

@user_database
async def begin_fbo_shipment(update, context):
    rows = product_rows()
    if not rows:
        await update.message.reply_text("Сначала добавьте товары в каталог.", reply_markup=MENU)
        return
    context.user_data["fbo_items"] = []
    await send_fbo_picker(update.message, context)

async def send_fbo_picker(message, context):
    rows = product_rows()
    buttons = [
        [InlineKeyboardButton(f"{r['name']} · {money(r['unit_cost'])}/шт.", callback_data=f"fbo_item:{r['id']}")]
        for r in rows
    ]
    buttons.append([InlineKeyboardButton("✅ Подтвердить поставку", callback_data="fbo_done")])
    buttons.extend(NAV_BUTTONS)
    buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="cancel")])
    cart = context.user_data.get("fbo_items", [])
    summary = "Пока товары не добавлены."
    if cart:
        summary = "Товары в поставке:\n" + "\n".join(
            f"• {item['name']} — {item['qty']} шт. × {money(item['unit_cost'])} = {money(item['qty'] * item['unit_cost'])}"
            for item in cart
        )
        total_qty = sum(int(x["qty"]) for x in cart)
        total_cost = sum(int(x["qty"]) * float(x["unit_cost"]) for x in cart)
        summary += f"\n\nВсего: {total_qty} шт. · {money(total_cost)}"
    await message.reply_text(
        "📦 Отправка FBO\n\nВыбери товар и введи количество отправленных штук. "
        "Можно добавить несколько товаров. После проверки нажми «Подтвердить поставку».\n\n" + summary,
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def show_operation_manager(message):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("💰 Выплаты", callback_data="op_list:payout"), InlineKeyboardButton("💸 Расходы", callback_data="op_list:expense")],
        [InlineKeyboardButton("↩️ Возвраты", callback_data="op_list:return"), InlineKeyboardButton("📦 Отправки FBO", callback_data="op_list:shipment")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
    ])
    await message.reply_text("🛠 Управление операциями\n\nВыберите тип записей, которые хотите изменить или удалить:", reply_markup=keyboard)


async def show_operation_list(message, kind):
    labels = {"payout": "выплат", "expense": "расходов", "return": "возвратов", "shipment": "отправок FBO"}
    with connect() as c:
        rows = c.execute("SELECT * FROM operations WHERE kind=? ORDER BY id DESC LIMIT 25", (kind,)).fetchall()
    if not rows:
        await message.reply_text(f"Записей {labels[kind]} пока нет.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ К типам операций", callback_data="op_manager")]]))
        return
    buttons=[]
    lines=[f"Последние записи: {labels[kind]} (до 25).\nВыберите запись:"]
    for r in rows:
        if kind == "payout": desc=f"Выплата · {money(r['amount'])}"
        elif kind == "expense": desc=f"{r['note'] or 'Расход'} · {money(r['amount'])}"
        else: desc=f"{r['product_name']} · {r['qty']} шт. · {money(r['amount'])}"
        dt=(r['created_at'] or '').replace('T',' ')
        lines.append(f"\n#{r['id']} · {dt}\n{desc}")
        buttons.append([InlineKeyboardButton(f"✏️ #{r['id']} · {desc[:38]}", callback_data=f"op_edit:{r['id']}")])
    buttons.append([InlineKeyboardButton("⬅️ К типам операций", callback_data="op_manager")])
    await message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))


@user_database
async def show_history(update, context):
    with connect() as c:
        rows = c.execute("SELECT * FROM operations ORDER BY id DESC LIMIT 15").fetchall()
    if not rows:
        await update.message.reply_text("Операций пока нет.", reply_markup=MENU)
        return

    lines = ["📜 Последние операции (нажмите на операцию, чтобы удалить ошибочную):"]
    buttons = []
    for r in rows:
        dt = r["created_at"].replace("T", " ")
        if r["kind"] == "sale":
            desc = f"Продажа · {r['product_name']} · {r['qty']} шт. · {money(r['amount'])}"
        elif r["kind"] == "return":
            desc = f"Возврат · {r['product_name']} · {r['qty']} шт. · {money(r['amount'])}"
        elif r["kind"] == "shipment":
            desc = f"Отправка FBO · {r['product_name']} · {r['qty']} шт. · {money(r['amount'])}"
        elif r["kind"] == "payout":
            desc = f"Выплата Ozon · {money(r['amount'])}"
        else:
            desc = f"Расход · {r['note']} · {money(r['amount'])}"
        lines.append(f"\n#{r['id']} · {dt}\n{desc}")
        short = desc if len(desc) <= 48 else desc[:45] + "..."
        buttons.append([InlineKeyboardButton(f"🗑 #{r['id']} · {short}", callback_data=f"op_delete:{r['id']}")])

    buttons.extend(NAV_BUTTONS)
    buttons.append([InlineKeyboardButton("Закрыть", callback_data="cancel")])
    await update.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))

@user_database
async def show_stats(update, context):
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Сегодня", callback_data="stats:day"),
         InlineKeyboardButton("7 дней", callback_data="stats:week")],
        [InlineKeyboardButton("Этот месяц", callback_data="stats:month"),
         InlineKeyboardButton("Всё время", callback_data="stats:all")],
        *NAV_BUTTONS
    ])
    await update.message.reply_text(stats_text("day"), reply_markup=keyboard)

@user_database
async def begin_reset_sales(update, context):
    with connect() as c:
        count = c.execute("SELECT COUNT(*) FROM operations WHERE kind='sale'").fetchone()[0]
    if not count:
        await update.message.reply_text("Записанных продаж пока нет.", reply_markup=MENU)
        return
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("⚠️ Да, удалить все продажи", callback_data="reset_sales_yes")],
        [InlineKeyboardButton("❌ Отмена", callback_data="cancel")]
    ])
    await update.message.reply_text(
        f"Вы действительно хотите удалить все записи о продажах ({count} шт.)?\n\n"
        "Будут удалены только операции типа «Продажа». Товары, себестоимость, возвраты и расходы останутся.",
        reply_markup=keyboard
    )

@user_database
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "ozon_connect":
        context.user_data["flow"] = "ozon_client_id"
        await query.message.reply_text("Введите Client-Id из кабинета Ozon Seller. Подключайте только кабинет, которым вы или взрослый владелец имеете право управлять.", reply_markup=INPUT_MENU)
        return
    if data == "ozon_monitor_toggle":
        settings = monitor_settings()
        creds = get_ozon_credentials()
        if not creds:
            await query.message.reply_text("Сначала подключите Ozon Seller API.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔌 Подключить Seller API", callback_data="ozon_connect")]]))
            return
        set_monitor_enabled(not bool(settings.get("enabled", 1)))
        await query.message.reply_text(monitor_panel_text(), reply_markup=ozon_monitor_keyboard())
        return
    if data == "ozon_monitor_check":
        try:
            creds = get_ozon_credentials()
            if not creds:
                raise RuntimeError("Сначала подключите Ozon Seller API.")
            set_monitor_enabled(True)
            await query.message.reply_text("⏳ Запросил у Ozon свежие цены. Сейчас загружу список товаров.")
            result = await check_one_ozon_db(_current_db.get() or DB_PATH)
            items = result["items"]
            changes = result["changes"]
            rows = format_current_prices([
                {
                    "offer_id": x["offer_id"],
                    "sku": x["sku"],
                    "price": {"price": x["seller_price"], "old_price": x["old_price"]},
                    "customer_price": x["customer_price"],
                    "spp_percent": x["spp_percent"],
                }
                for x in items
            ])
            header = (
                f"✅ Проверка завершена: {result['count']} SKU.\n"
                f"💰 Цены сейчас ({result['count']} SKU)\n\n"
            )
            report = header + ("\n".join(rows) if rows else "Ozon не вернул распознаваемые цены для товаров.")
            report += (
                "\n\nℹ️ Цена покупателя берётся из столбца «Цена на сайте» официального отчёта товаров Ozon. "
                "СПП показывается только при наличии отдельного столбца в отчёте; разницу цен за СПП не выдаём."
            )
            if result.get("customer_error"):
                report += "\n\n⚠️ Не удалось обновить цену на сайте: " + result["customer_error"][:250]
            if changes:
                report += "\n\n🔔 Изменения выше порогов:\n" + "\n".join(changes[:20])
            else:
                report += "\n\n✅ Изменений выше заданных порогов нет."
            for chunk in split_telegram_text(report):
                await query.message.reply_text(chunk)
            await query.message.reply_text(monitor_panel_text(), reply_markup=ozon_monitor_keyboard())
        except Exception as exc:
            await query.message.reply_text("❌ Не удалось выполнить проверку: " + str(exc)[:300], reply_markup=ozon_monitor_keyboard())
        return
    if data == "ozon_status":
        try:
            creds = get_ozon_credentials()
            if not creds:
                await query.message.reply_text(
                    "⚠️ Seller API не подключён. Сначала подключите Ozon Seller API через раздел «🔌 Подключить Ozon».",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔌 Подключить Seller API", callback_data="ozon_connect")],
                        [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
                    ])
                )
                return
            client_id, api_key = creds
            await ozon_post(client_id, api_key, "/v5/product/info/prices", {
                "filter": {"visibility": "ALL"}, "limit": 1, "cursor": ""
            })
            await query.message.reply_text(
                f"✅ Seller API подключён и отвечает.\nClient-Id: {client_id}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
                ])
            )
        except Exception as exc:
            await query.message.reply_text(
                "❌ Проверка Seller API не пройдена. Проверьте Client-Id, Api-Key и права ключа.\n"
                + str(exc)[:250],
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔌 Переподключить Seller API", callback_data="ozon_connect")],
                    [InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]
                ])
            )
        return

    if data == "unit_back":
        step = context.user_data.get("unit_step")
        if step is None:
            await query.message.reply_text("Расчёт не найден. Начните заново.", reply_markup=MENU)
            return
        if step <= 0:
            context.user_data.pop("flow", None)
            context.user_data.pop("unit_data", None)
            context.user_data.pop("unit_step", None)
            await query.message.reply_text("Возврат в главное меню.", reply_markup=MENU)
            return
        context.user_data["unit_step"] = step - 1
        await unit_prompt(query.message, context)
        return

    if data.startswith("unit_set:"):
        _, field, value = data.split(":", 2)
        d = context.user_data.setdefault("unit_data", {})
        if field == "scheme":
            d[field] = value
        elif field == "tax_system":
            d[field] = value
            if context.user_data.pop("unit_editing", False):
                await finish_unit_calc(query.message, context)
                return
            context.user_data["unit_step"] = 8
            await query.message.reply_text(f"Шаг 8. Налоги ({value}). Выберите ставку:", reply_markup=unit_step_keyboard("tax_rate"))
            return
        elif field in ("tax_rate", "vat", "spp"):
            d[field] = float(value)
        context.user_data["unit_step"] = min(context.user_data.get("unit_step", 0) + 1, 12)
        if context.user_data["unit_step"] >= len(UNIT_STEPS):
            await finish_unit_calc(query.message, context)
        else:
            await unit_prompt(query.message, context)
        return

    if data == "unit_manual_tax":
        context.user_data["flow"] = "unit_manual_tax_system"
        await query.message.reply_text("Введите название системы налогообложения:", reply_markup=INPUT_MENU)
        return
    if data.startswith("unit_manual:"):
        field = data.split(":", 1)[1]
        context.user_data["flow"] = "unit_manual_" + field
        await query.message.reply_text("Введите процент числом, например 6 или 20:", reply_markup=INPUT_MENU)
        return
    if data == 'unit_edit_menu':
        fields = [x[0] for x in UNIT_STEPS]
        buttons = [[InlineKeyboardButton('Изменить: ' + label, callback_data='unit_edit:' + field)] for field, label in UNIT_STEPS]
        buttons += [[InlineKeyboardButton('⬅️ К результату', callback_data='unit_show_result')], [InlineKeyboardButton('🏠 В главное меню', callback_data='unit_menu')]]
        await query.message.reply_text('Какое значение изменить?', reply_markup=InlineKeyboardMarkup(buttons))
        return
    if data == 'unit_show_result':
        saved = context.user_data.get('unit_result')
        if saved:
            context.user_data['unit_data'] = dict(saved)
            await finish_unit_calc(query.message, context)
        return
    if data.startswith("unit_edit:"):
        field = data.split(":", 1)[1]
        fields = [x[0] for x in UNIT_STEPS]
        context.user_data["unit_step"] = fields.index(field)
        context.user_data["flow"] = "unit_calc"
        context.user_data["unit_editing"] = True
        await unit_prompt(query.message, context)
        return
    if data == "unit_new":
        context.user_data["flow"] = "unit_calc"
        context.user_data["unit_data"] = {}
        context.user_data["unit_step"] = 0
        await unit_prompt(query.message, context)
        return
    if data == "unit_menu":
        context.user_data.clear()
        await query.message.reply_text("Главное меню.", reply_markup=MENU)
        return

    if data == "main_menu":
        context.user_data.clear()
        await query.message.reply_text("Главное меню.", reply_markup=MENU)
        return

    if data == "nav_back":
        if context.user_data.get("flow") == "batch_sale_qty":
            context.user_data.pop("batch_sale_selected", None)
            context.user_data.pop("flow", None)
            await send_batch_sale_picker(query.message, context)
        else:
            context.user_data.clear()
            await query.message.reply_text("Вернулись в главное меню.", reply_markup=MENU)
        return

    if data == "cancel":
        context.user_data.clear()
        await query.message.reply_text("Действие отменено.", reply_markup=MENU)
        return

    if data.startswith("stats:"):
        period = data.split(":", 1)[1]
        if period in ("day", "week", "month", "all"):
            await query.message.reply_text(stats_text(period), reply_markup=MENU)
        return


    if data.startswith("fbo_item:"):
        product = get_product(int(data.split(":", 1)[1]))
        if not product:
            await query.message.reply_text("Товар не найден. Выберите снова.", reply_markup=MENU)
            return
        context.user_data["fbo_selected"] = {"id": product["id"], "name": product["name"], "unit_cost": product["unit_cost"]}
        context.user_data["flow"] = "fbo_qty"
        await query.message.reply_text(
            f"Выбран товар: {product['name']}\nСебестоимость: {money(product['unit_cost'])}/шт.\n\nВведите количество отправленных штук:",
            reply_markup=INPUT_MENU
        )
        return

    if data == "fbo_done":
        items = context.user_data.get("fbo_items", [])
        if not items:
            await query.message.reply_text("Сначала добавьте хотя бы один товар.", reply_markup=MENU)
            return
        total_qty = 0
        total_cost = 0.0
        lines = []
        shipment_id = uuid.uuid4().hex
        for item in items:
            qty = int(item["qty"])
            amount = qty * float(item["unit_cost"])
            save_op("shipment", item["name"], qty, amount, "Отправка FBO", order_id=shipment_id)
            total_qty += qty
            total_cost += amount
            lines.append(f"• {item['name']} — {qty} шт. = {money(amount)}")
        context.user_data.clear()
        await query.message.reply_text(
            "✅ Поставка FBO подтверждена и сохранена!\n\n" + "\n".join(lines)
            + f"\n\nВсего отправлено: {total_qty} шт.\nОбщая себестоимость: {money(total_cost)}",
            reply_markup=MENU
        )
        return

    if data.startswith("batch_sale:"):
        product = get_product(int(data.split(":", 1)[1]))
        if not product:
            await query.message.reply_text("Товар не найден. Выберите снова.", reply_markup=MENU)
            return
        context.user_data["batch_sale_selected"] = {
            "id": product["id"], "name": product["name"], "unit_cost": product["unit_cost"]
        }
        context.user_data["flow"] = "batch_sale_qty"
        await query.message.reply_text(
            f"Выбран товар: {product['name']}\n"
            f"Себестоимость: {money(product['unit_cost'])}/шт.\n"
            "Введите количество проданных штук:",
            reply_markup=INPUT_MENU
        )
        return

    if data == "batch_sale_done":
        items = context.user_data.get("batch_sale_items", [])
        if not items:
            await query.message.reply_text("Сначала добавьте хотя бы один товар.", reply_markup=MENU)
            return
        total_qty = 0
        total_cost = 0.0
        lines = []
        order_id = uuid.uuid4().hex
        for item in items:
            qty = int(item["qty"])
            amount = qty * float(item["unit_cost"])
            save_op("sale", item["name"], qty, amount, "Дневная продажа", order_id=order_id)
            total_qty += qty
            total_cost += amount
            lines.append(f"• {item['name']} — {qty} шт. = {money(amount)}")
        context.user_data.clear()
        await query.message.reply_text(
            "✅ Дневная продажа сохранена одной операцией ввода!\n\n"
            + "\n".join(lines)
            + f"\n\nВсего товаров: {total_qty} шт.\nОбщая себестоимость: {money(total_cost)}",
            reply_markup=MENU
        )
        return

    if data.startswith("sale:") or data.startswith("return:"):
        action, raw_id = data.split(":", 1)
        product = get_product(int(raw_id))
        if not product:
            await query.message.reply_text("Товар не найден. Обновите список.", reply_markup=MENU)
            return
        context.user_data["selected_product"] = {
            "id": product["id"],
            "name": product["name"],
            "unit_cost": product["unit_cost"]
        }
        context.user_data["flow"] = "sale_qty" if action == "sale" else "return_qty"
        label = "продано" if action == "sale" else "возвращено"
        await query.message.reply_text(
            f"Выбран товар: {product['name']}\n"
            f"Себестоимость: {money(product['unit_cost'])}/шт.\n\n"
            f"Введите количество, сколько {label}:",
            reply_markup=INPUT_MENU
        )
        return

    if data.startswith("cost:"):
        product = get_product(int(data.split(":", 1)[1]))
        if not product:
            await query.message.reply_text("Товар не найден.", reply_markup=MENU)
            return
        context.user_data["selected_product"] = {
            "id": product["id"], "name": product["name"], "unit_cost": product["unit_cost"]
        }
        context.user_data["flow"] = "new_cost"
        await query.message.reply_text(
            f"Товар: {product['name']}\nТекущая себестоимость: {money(product['unit_cost'])}\n\n"
            "Введите новую себестоимость за одну штуку:",
            reply_markup=INPUT_MENU
        )
        return

    if data.startswith("delete_product:"):
        product = get_product(int(data.split(":", 1)[1]))
        if not product:
            await query.message.reply_text("Товар не найден.", reply_markup=MENU)
            return
        context.user_data["pending_delete_product_id"] = product["id"]
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Да, удалить товар", callback_data="delete_product_yes")],
            [InlineKeyboardButton("❌ Отмена", callback_data="cancel")]
        ])
        await query.message.reply_text(
            f"Удалить товар «{product['name']}» из каталога?\n\n"
            "Старые продажи и возвраты останутся в истории.",
            reply_markup=keyboard
        )
        return

    if data == "delete_product_yes":
        product_id = context.user_data.pop("pending_delete_product_id", None)
        if product_id is None:
            await query.message.reply_text("Не удалось определить товар. Начните заново.", reply_markup=MENU)
            return
        with connect() as c:
            cur = c.execute("DELETE FROM products WHERE id=?", (product_id,))
        await query.message.reply_text(
            "✅ Товар удалён из каталога. История операций сохранена." if cur.rowcount
            else "Товар уже отсутствует в каталоге.",
            reply_markup=MENU
        )
        return

    if data == "op_manager":
        await show_operation_manager(query.message)
        return

    if data.startswith("op_list:"):
        kind = data.split(":", 1)[1]
        if kind in ("payout", "expense", "return", "shipment"):
            await show_operation_list(query.message, kind)
        return

    if data.startswith("op_edit:"):
        try:
            op_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.message.reply_text("Некорректная запись.", reply_markup=MENU)
            return
        with connect() as c:
            op = c.execute("SELECT * FROM operations WHERE id=?", (op_id,)).fetchone()
        if not op or op["kind"] not in ("payout", "expense", "return", "shipment"):
            await query.message.reply_text("Операция не найдена.", reply_markup=MENU)
            return
        context.user_data["editing_operation_id"] = op_id
        kind = op["kind"]
        if kind in ("payout", "expense"):
            context.user_data["flow"] = "op_edit_amount"
            title = "Выплата" if kind == "payout" else f"Расход: {op['note'] or 'без названия'}"
            await query.message.reply_text(f"{title}\nТекущая сумма: {money(op['amount'])}\n\nВведите новую сумму в рублях:", reply_markup=INPUT_MENU)
        else:
            context.user_data["flow"] = "op_edit_qty"
            await query.message.reply_text(f"{('Возврат' if kind == 'return' else 'Отправка FBO')}: {op['product_name']}\nСейчас: {op['qty']} шт. · {money(op['amount'])}\n\nВведите новое количество штук. Сумма пересчитается по прежней себестоимости за штуку:", reply_markup=INPUT_MENU)
        return

    if data.startswith("op_delete:"):
        op_id = int(data.split(":", 1)[1])
        with connect() as c:
            op = c.execute("SELECT * FROM operations WHERE id=?", (op_id,)).fetchone()
        if not op:
            await query.message.reply_text("Операция уже не найдена.", reply_markup=MENU)
            return
        context.user_data["pending_delete_op_id"] = op_id
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Удалить эту операцию", callback_data="op_delete_yes")],
            [InlineKeyboardButton("❌ Не удалять", callback_data="cancel")]
        ])
        await query.message.reply_text(
            f"Удалить операцию #{op_id}?\n"
            f"Тип: {op['kind']}\nТовар: {op['product_name'] or op['note']}\n"
            f"Количество: {op['qty']}\nСумма: {money(op['amount'])}\n\n"
            "После удаления статистика пересчитается автоматически.",
            reply_markup=keyboard
        )
        return

    if data == "op_delete_yes":
        op_id = context.user_data.pop("pending_delete_op_id", None)
        if op_id is None:
            await query.message.reply_text("Операция не выбрана.", reply_markup=MENU)
            return
        with connect() as c:
            cur = c.execute("DELETE FROM operations WHERE id=?", (op_id,))
        await query.message.reply_text(
            f"✅ Операция #{op_id} удалена. Статистика обновлена." if cur.rowcount
            else "Операция уже отсутствует.",
            reply_markup=MENU
        )
        return

    if data == "reset_sales_yes":
        with connect() as c:
            cur = c.execute("DELETE FROM operations WHERE kind='sale'")
            deleted = cur.rowcount
        context.user_data.clear()
        await query.message.reply_text(
            f"✅ Удалено записей о продажах: {deleted}.\n"
            "Товары, себестоимость, возвраты и расходы сохранены.",
            reply_markup=MENU
        )
        return

@user_database
async def process_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    flow = context.user_data.get("flow")

    if text in ("❌ Отмена", "🏠 Главное меню"):
        context.user_data.clear()
        await update.message.reply_text(
            "Главное меню." if text == "🏠 Главное меню" else "Действие отменено.",
            reply_markup=MENU
        )
        return

    if text == "⬅️ Назад":
        if flow == "batch_sale_qty":
            context.user_data.pop("batch_sale_selected", None)
            context.user_data.pop("flow", None)
            await send_batch_sale_picker(update.message, context)
        elif flow == "fbo_qty":
            context.user_data.pop("fbo_selected", None)
            context.user_data.pop("flow", None)
            await send_fbo_picker(update.message, context)
        else:
            context.user_data.clear()
            await update.message.reply_text("Вернулись в главное меню.", reply_markup=MENU)
        return

    # Если пользователь нажал другую кнопку меню посреди ввода — отменяем старый шаг
    menu_actions = {
        "📦 Товары", "➕ Добавить товар", "💰 Изменить себестоимость",
        "🗑 Удалить товар", "🛒 Продажа", "↩️ Возврат", "💸 Расход", "💰 Выплата",
        "📊 Статистика", "🛠 Управление операциями", "📜 История", "🧹 Сбросить продажи", "🔎 Поиск товара", "📅 Продажа за день", "📦 Отправка FBO", "📊 Отчёт за дату", "🧮 Юнит-экономика", "🔌 Подключить Ozon", "📈 Мониторинг цен и СПП", "🤖 ИИ-помощник", "🚀 Продвижение ПФ Ozon"
    }
    if text in menu_actions:
        context.user_data.clear()
        if text == "📦 Товары":
            await show_products(update, context)
        elif text == "➕ Добавить товар":
            await add_product_start(update, context)
        elif text == "💰 Изменить себестоимость":
            await begin_cost_change(update, context)
        elif text == "🗑 Удалить товар":
            await begin_delete_product(update, context)
        elif text == "🛒 Продажа":
            await begin_sale(update, context)
        elif text == "📅 Продажа за день":
            await begin_batch_sale(update, context)
        elif text == "📦 Отправка FBO":
            await begin_fbo_shipment(update, context)
        elif text == "📊 Отчёт за дату":
            await begin_date_report(update, context)
        elif text == "🔌 Подключить Ozon":
            try:
                creds = get_ozon_credentials()
                with connect() as c:
                    count = c.execute("SELECT COUNT(*) FROM ozon_price_snapshots").fetchone()[0]
                status = (f"Кабинет подключён (Client-Id: {creds[0]}).\nТоваров в мониторинге: {count}." if creds else "Кабинет ещё не подключён.")
            except Exception as exc:
                status = f"Настройка шифрования не завершена: {str(exc)[:180]}"
            await update.message.reply_text(status + f"\nПроверка: каждые {OZON_CHECK_INTERVAL} минут.\n\nНажмите подключить, чтобы начать.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔌 Подключить / переподключить", callback_data="ozon_connect")],[InlineKeyboardButton("🏠 Главное меню", callback_data="main_menu")]]))
        elif text == "📈 Мониторинг цен и СПП":
            await show_monitor_panel(update, context)
        elif text == "🧮 Юнит-экономика":
            context.user_data["flow"] = "unit_calc"
            context.user_data["unit_data"] = {}
            context.user_data["unit_step"] = 0
            await unit_prompt(update.message, context)
        elif text == "↩️ Возврат":
            await begin_return(update, context)
        elif text == "💸 Расход":
            await begin_expense(update, context)
        elif text == "💰 Выплата":
            context.user_data["flow"] = "payout_amount"
            await update.message.reply_text(
                "💰 Введите сумму выплаты, поступившей от Ozon, в рублях:",
                reply_markup=INPUT_MENU
            )
        elif text == "📊 Статистика":
            await show_stats(update, context)
        elif text == "🛠 Управление операциями":
            await show_operation_manager(update.message)
        elif text == "📜 История":
            await show_history(update, context)
        elif text == "🧹 Сбросить продажи":
            await begin_reset_sales(update, context)
        elif text == "🔎 Поиск товара":
            await begin_search(update, context)
        elif text == "🤖 ИИ-помощник":
            await begin_ai_assistant(update, context)
        elif text == "🚀 Продвижение ПФ Ozon":
            await show_promotion_panel(update, context)
        return

    if flow == "ozon_client_id":
        if not text.isdigit() or len(text) > 30:
            await update.message.reply_text("Client-Id обычно состоит из цифр. Проверьте и отправьте ещё раз.")
            return
        context.user_data["ozon_client_id"] = text
        context.user_data["flow"] = "ozon_api_key"
        await update.message.reply_text("Теперь отправьте Api-Key. Бот попробует удалить сообщение с ключом после получения и сохранит ключ в зашифрованном виде.", reply_markup=INPUT_MENU)
        return
    if flow == "ozon_api_key":
        api_key = text
        try:
            # Удаляем сообщение с ключом из чата, если Telegram разрешает.
            try:
                await update.message.delete()
            except Exception:
                pass
            client_id = context.user_data.get("ozon_client_id", "")
            # Проверка доступа до сохранения.
            test = await ozon_post(client_id, api_key, "/v3/product/list", {"filter": {"visibility": "ALL"}, "limit": 1})
            save_ozon_credentials(client_id, api_key)
            current_db = _current_db.get() or DB_PATH
            baseline_changes = await check_one_ozon_db(current_db)
            context.user_data.clear()
            await update.effective_chat.send_message("✅ Seller API подключён!\n\nТекущие цены сохранены как начальная база. Мониторинг включён: проверка каждый час, круглосуточно. Откройте «📈 Мониторинг цен и СПП» для статуса и управления.", reply_markup=MENU)
        except Exception as exc:
            context.user_data["flow"] = "ozon_api_key"
            await update.effective_chat.send_message("Не удалось проверить ключ или сохранить подключение. Проверьте Client-Id, права API и настройку шифрования в Bothost. Ошибка: " + str(exc)[:250] + "\nОтправьте Api-Key ещё раз либо нажмите «Отмена».", reply_markup=INPUT_MENU)
        return

    if flow == "report_date":
        try:
            day = datetime.strptime(text, "%Y-%m-%d").date().isoformat()
        except ValueError:
            await update.message.reply_text("Неверный формат. Введите дату как 2026-11-02.")
            return
        context.user_data.clear()
        await update.message.reply_text(daily_report_text(day), reply_markup=MENU)
        return

    if flow == "unit_manual_tax_system":
        if len(text) > 30:
            await update.message.reply_text("Слишком длинное название. Введите коротко, например ОСНО.")
            return
        context.user_data.setdefault("unit_data", {})["tax_system"] = text
        context.user_data["unit_step"] = 8
        context.user_data["flow"] = "unit_calc"
        await update.message.reply_text("Введите ставку налога в процентах:", reply_markup=INPUT_MENU)
        context.user_data["flow"] = "unit_manual_tax_rate"
        return

    if flow and flow.startswith("unit_manual_"):
        field = flow.replace("unit_manual_", "")
        try:
            value = float(text.replace(" ", "").replace(",", ".").replace("%", ""))
            if value < 0 or value > 100:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите процент от 0 до 100, например 6.")
            return
        context.user_data.setdefault("unit_data", {})[field] = value
        context.user_data["flow"] = "unit_calc"
        if context.user_data.pop("unit_editing", False):
            await finish_unit_calc(update.message, context)
        else:
            context.user_data["unit_step"] = 9 if field == "tax_rate" else context.user_data.get("unit_step", 0) + 1
            await unit_prompt(update.message, context)
        return

    if flow == "unit_calc":
        step = context.user_data.get("unit_step", 0)
        field = UNIT_STEPS[step][0]
        d = context.user_data.setdefault("unit_data", {})
        try:
            if field == "category":
                if not text or len(text) > 120: raise ValueError
                d[field] = text
            elif field in ("cost", "commission_rate", "drr", "spp", "buyout", "price", "packing", "extra"):
                value = float(text.replace(" ", "").replace(",", ".").replace("₽", "").replace("%", ""))
                if value < 0 or (field in ("commission_rate", "drr", "spp", "buyout") and value > 100): raise ValueError
                if field == "buyout" and value == 0: raise ValueError
                d[field] = value
            elif field == "volume":
                d[field] = parse_volume(text)
            elif field == "tax_rate":
                value = float(text.replace(",", ".").replace("%", ""))
                if not 0 <= value <= 100: raise ValueError
                d[field] = value
            elif field in ("scheme", "tax_system", "vat"):
                raise ValueError
        except ValueError:
            await update.message.reply_text("Проверьте значение и попробуйте ещё раз.")
            return
        if context.user_data.pop("unit_editing", False):
            await finish_unit_calc(update.message, context)
        else:
            context.user_data["unit_step"] = step + 1
            if context.user_data["unit_step"] >= len(UNIT_STEPS):
                await finish_unit_calc(update.message, context)
            else:
                await unit_prompt(update.message, context)
        return

    if flow == "add_name":
        if not text or len(text) > 100:
            await update.message.reply_text("Введите название до 100 символов.")
            return
        context.user_data["new_product_name"] = text
        context.user_data["flow"] = "add_cost"
        await update.message.reply_text("Введите себестоимость одной штуки в рублях:", reply_markup=INPUT_MENU)
        return

    if flow in ("add_cost", "new_cost", "expense_amount"):
        try:
            value = float(text.replace(" ", "").replace(",", ".").replace("₽", ""))
            if value < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите неотрицательное число, например 1250 или 1250,50.")
            return

        if flow == "add_cost":
            name = context.user_data.get("new_product_name")
            try:
                with connect() as c:
                    c.execute(
                        "INSERT INTO products(name, unit_cost, created_at) VALUES(?,?,?)",
                        (name, value, now())
                    )
            except sqlite3.IntegrityError:
                await update.message.reply_text("Товар с таким названием уже существует.", reply_markup=MENU)
                context.user_data.clear()
                return
            await update.message.reply_text(
                f"✅ Товар добавлен: {name}\nСебестоимость: {money(value)}/шт.",
                reply_markup=MENU
            )
        elif flow == "new_cost":
            p = context.user_data.get("selected_product")
            if not p:
                await update.message.reply_text("Товар не выбран. Начните заново.", reply_markup=MENU)
                context.user_data.clear()
                return
            with connect() as c:
                # Обновляем карточку товара и все прошлые товарные операции.
                # Количество и даты не меняются — пересчитывается только сумма себестоимости.
                c.execute("UPDATE products SET unit_cost=? WHERE id=?", (value, p["id"]))
                c.execute(
                    """UPDATE operations
                       SET amount = qty * ?
                       WHERE kind IN ('sale', 'return', 'shipment')
                         AND product_name = ? COLLATE NOCASE""",
                    (value, p["name"])
                )
            await update.message.reply_text(
                f"✅ Себестоимость товара «{p['name']}» изменена.\n"
                f"Было: {money(p['unit_cost'])}\nСтало: {money(value)} за штуку.\n\n"
                "🔄 Пересчитана себестоимость всех прошлых продаж, возвратов и отправок FBO "
                "по этому товару. Количество и даты операций сохранены. "
                "Статистика за день, неделю, месяц и всё время обновится автоматически.",
                reply_markup=MENU
            )
        else:
            note = context.user_data.get("expense_name", "Расход")
            save_op("expense", None, 0, value, note)
            await update.message.reply_text(f"✅ Расход записан: {note} — {money(value)}", reply_markup=MENU)
        context.user_data.clear()
        return


    if flow == "fbo_qty":
        try:
            qty = int(text)
            if qty <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите целое количество больше нуля.")
            return
        product = context.user_data.get("fbo_selected")
        if not product:
            await update.message.reply_text("Товар не выбран. Начните отправку FBO заново.", reply_markup=MENU)
            context.user_data.clear()
            return
        cart = context.user_data.setdefault("fbo_items", [])
        existing = next((item for item in cart if item["id"] == product["id"]), None)
        if existing:
            existing["qty"] += qty
        else:
            cart.append({**product, "qty": qty})
        context.user_data.pop("fbo_selected", None)
        context.user_data.pop("flow", None)
        await send_fbo_picker(update.message, context)
        return

    if flow == "batch_sale_qty":
        try:
            qty = int(text)
            if qty <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите целое количество больше нуля.")
            return
        product = context.user_data.get("batch_sale_selected")
        if not product:
            await update.message.reply_text("Товар не выбран. Начните дневную продажу заново.", reply_markup=MENU)
            context.user_data.clear()
            return
        cart = context.user_data.setdefault("batch_sale_items", [])
        existing = next((item for item in cart if item["id"] == product["id"]), None)
        if existing:
            existing["qty"] += qty
        else:
            cart.append({**product, "qty": qty})
        context.user_data.pop("batch_sale_selected", None)
        context.user_data.pop("flow", None)
        await send_batch_sale_picker(update.message, context)
        return

    if flow in ("sale_qty", "return_qty"):
        try:
            qty = int(text)
            if qty <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите целое количество больше нуля.")
            return
        p = context.user_data.get("selected_product")
        if not p:
            await update.message.reply_text("Товар не выбран. Начните заново.", reply_markup=MENU)
            context.user_data.clear()
            return
        amount = qty * float(p["unit_cost"])
        kind = "sale" if flow == "sale_qty" else "return"
        save_op(kind, p["name"], qty, amount, order_id=uuid.uuid4().hex if kind == "sale" else None)
        if kind == "sale":
            message = (
                f"✅ Продажа записана\n{p['name']} — {qty} шт.\n"
                f"{money(p['unit_cost'])} × {qty} = {money(amount)}"
            )
        else:
            message = (
                f"↩️ Возврат записан\n{p['name']} — {qty} шт.\n"
                f"Себестоимость возврата: {money(amount)}"
            )
        context.user_data.clear()
        await update.message.reply_text(message, reply_markup=MENU)
        return

    if flow == "op_edit_amount":
        try:
            value = float(text.replace(" ", "").replace(",", ".").replace("₽", ""))
            if value <= 0 or value > 1_000_000_000_000:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите сумму больше нуля, например 12500 или 12500,50.")
            return
        op_id = context.user_data.get("editing_operation_id")
        with connect() as c:
            cur = c.execute("UPDATE operations SET amount=? WHERE id=? AND kind IN ('payout','expense')", (value, op_id))
        context.user_data.clear()
        await update.message.reply_text("✅ Сумма обновлена. Статистика пересчитана." if cur.rowcount else "Запись не найдена.", reply_markup=MENU)
        return

    if flow == "op_edit_qty":
        try:
            qty = int(text)
            if qty <= 0 or qty > 100_000_000:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите целое количество больше нуля.")
            return
        op_id = context.user_data.get("editing_operation_id")
        with connect() as c:
            op = c.execute("SELECT * FROM operations WHERE id=? AND kind IN ('return','shipment')", (op_id,)).fetchone()
            if op:
                unit_cost = float(op["amount"]) / int(op["qty"]) if int(op["qty"] or 0) else 0
                new_amount = unit_cost * qty
                c.execute("UPDATE operations SET qty=?, amount=? WHERE id=?", (qty, new_amount, op_id))
        context.user_data.clear()
        if op:
            await update.message.reply_text(f"✅ Количество обновлено: {qty} шт.\nНовая сумма: {money(new_amount)}\nСтатистика пересчитана.", reply_markup=MENU)
        else:
            await update.message.reply_text("Запись не найдена.", reply_markup=MENU)
        return

    if flow == "payout_amount":
        try:
            value = float(text.replace(" ", "").replace(",", ".").replace("₽", ""))
            if value <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("Введите сумму больше нуля, например 12500 или 12500,50.")
            return
        save_op("payout", None, 0, value, "Выплата Ozon")
        context.user_data.clear()
        await update.message.reply_text(
            f"✅ Выплата записана: {money(value)}\nОна появится в общей сумме выплат в статистике.",
            reply_markup=MENU
        )
        return

    if flow == "expense_name":
        context.user_data["expense_name"] = text[:100]
        context.user_data["flow"] = "expense_amount"
        await update.message.reply_text("Введите сумму расхода в рублях:", reply_markup=INPUT_MENU)
        return

    if flow == "ai_question":
        await update.message.reply_text("🤖 Думаю над ответом…", reply_markup=INPUT_MENU)
        answer = await ask_ai(text, context)
        await update.message.reply_text(answer, reply_markup=INPUT_MENU)
        return

    if flow == "search":
        q = text.casefold()
        rows = [r for r in product_rows() if q in r["name"].casefold()]
        context.user_data.clear()
        if rows:
            answer = "🔎 Найдено:\n\n" + "\n".join(
                f"• {r['name']} — {money(r['unit_cost'])}/шт." for r in rows
            )
        else:
            answer = "Совпадений не найдено."
        await update.message.reply_text(answer, reply_markup=MENU)
        return

    await update.message.reply_text("Выберите действие в меню ниже.", reply_markup=MENU)

@user_database
async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Используйте кнопки меню. «⬅️ Назад» возвращает к предыдущему шагу, «🏠 Главное меню» — в меню.\n"
        "В истории можно удалить отдельную ошибочную операцию. Для ИИ-помощника нужен OPENAI_API_KEY в Bothost.",
        reply_markup=MENU
    )

@user_database
async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"Ваш Telegram ID: {update.effective_user.id}\n"
        "Этот номер можно указать в OWNER_TELEGRAM_ID в Bothost, "
        "чтобы сохранить доступ к прежней базе владельца."
    )


def main():
    init_db()
    app = Application.builder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("myid", my_id))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, process_text))
    app.run_polling()

if __name__ == "__main__":
    main()
