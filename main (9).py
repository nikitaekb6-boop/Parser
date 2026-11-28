# =========================
# IMPORTS
# =========================
import asyncio
import logging
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
)


# =========================
# CONFIGURATION
# =========================
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID = int(os.getenv("API_ID", "0") or 0)
API_HASH = os.getenv("API_HASH", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
SCAN_INTERVAL = max(30, int(os.getenv("SCAN_INTERVAL", "90") or 90))

BASE_DIR = Path(__file__).resolve().parent
SESSION_DIR = BASE_DIR / "sessions"
DATA_DIR = BASE_DIR / "data"
SESSION_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)
SESSION_PATH = str(SESSION_DIR / "market_user")
DB_PATH = str(DATA_DIR / "gifts.db")

def validate_config():
    missing = []
    for key, value in (
        ("BOT_TOKEN", BOT_TOKEN),
        ("API_ID", API_ID),
        ("API_HASH", API_HASH),
        ("ADMIN_ID", ADMIN_ID),
    ):
        if not value:
            missing.append(key)
    if missing:
        raise RuntimeError("Заполни переменные окружения: " + ", ".join(missing))


# =========================
# DATABASE
# =========================
import aiosqlite

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS listings (
                slug TEXT PRIMARY KEY,
                gift_id INTEGER,
                title TEXT,
                gift_number INTEGER,
                price_stars REAL,
                owner_id INTEGER,
                username TEXT,
                first_seen INTEGER DEFAULT (strftime('%s','now')),
                last_seen INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        for key, value in {
            "enabled": "0",
            "min_price": "0",
            "max_price": "0",
            "gift_title": "",
        }.items():
            await db.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)",
                (key, value),
            )
        await db.commit()

async def get_settings():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT key, value FROM settings")
        return dict(await cur.fetchall())

async def set_setting(key, value):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        await db.commit()

async def save_listing(item):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM listings WHERE slug = ?", (item["slug"],))
        exists = await cur.fetchone()
        await db.execute("""
            INSERT INTO listings
            (slug, gift_id, title, gift_number, price_stars, owner_id, username)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                price_stars=excluded.price_stars,
                owner_id=excluded.owner_id,
                username=COALESCE(excluded.username, listings.username),
                last_seen=strftime('%s','now')
        """, (
            item["slug"], item["gift_id"], item["title"], item["number"],
            item["price"], item["owner_id"], item["username"]
        ))
        await db.commit()
        return exists is None

async def stats():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*), COUNT(DISTINCT owner_id) FROM listings")
        total, sellers = await cur.fetchone()
        cur = await db.execute(
            "SELECT COUNT(*) FROM listings WHERE first_seen >= strftime('%s','now') - 86400"
        )
        today = (await cur.fetchone())[0]
        return total, sellers, today


# =========================
# TELEGRAM GIFT MARKET PARSER
# =========================
import logging
from telethon import functions, types
from telethon.errors import FloodWaitError

log = logging.getLogger(__name__)

def stars_price(gift):
    amounts = getattr(gift, "resell_amount", None) or []
    for amount in amounts:
        if hasattr(amount, "amount"):
            return float(amount.amount) + float(getattr(amount, "nanos", 0)) / 1_000_000_000
    return None

def owner_user_id(gift):
    peer = getattr(gift, "owner_id", None)
    if isinstance(peer, types.PeerUser):
        return int(peer.user_id)
    return None

async def resolve_username(client, user_id, response_users):
    if not user_id:
        return None
    for user in response_users or []:
        if getattr(user, "id", None) == user_id:
            return getattr(user, "username", None)
    try:
        entity = await client.get_entity(types.PeerUser(user_id))
        return getattr(entity, "username", None)
    except Exception as exc:
        log.debug("Не удалось разрешить username для %s: %s", user_id, exc)
        return None

async def scan_once(client, notify):
    settings = await get_settings()
    min_price = float(settings.get("min_price", "0") or 0)
    max_price = float(settings.get("max_price", "0") or 0)
    title_filter = (settings.get("gift_title", "") or "").casefold().strip()

    catalog = await client(functions.payments.GetStarGiftsRequest(hash=0))
    gift_types = [
        gift for gift in getattr(catalog, "gifts", [])
        if getattr(gift, "id", None) is not None
    ]

    scanned = 0
    new_count = 0

    for base_gift in gift_types:
        offset = ""
        while True:
            try:
                page = await client(functions.payments.GetResaleStarGiftsRequest(
                    gift_id=base_gift.id,
                    offset=offset,
                    limit=100,
                    sort_by_price=True,
                    stars_only=True,
                    attributes_hash=0,
                ))
            except FloodWaitError as exc:
                log.warning("Telegram просит подождать %s сек.", exc.seconds)
                await asyncio.sleep(exc.seconds + 2)
                continue
            except Exception as exc:
                log.warning("Ошибка получения подарков %s: %s", base_gift.id, exc)
                break

            users = getattr(page, "users", []) or []
            gifts = getattr(page, "gifts", []) or []

            for gift in gifts:
                scanned += 1
                price = stars_price(gift)
                title = (
                    getattr(gift, "title", None)
                    or getattr(base_gift, "title", None)
                    or "Gift"
                )
                if title_filter and title_filter not in title.casefold():
                    continue
                if price is None or (min_price and price < min_price) or (max_price and price > max_price):
                    continue

                user_id = owner_user_id(gift)
                username = await resolve_username(client, user_id, users)
                slug = getattr(gift, "slug", "")
                if not slug:
                    continue

                item = {
                    "slug": slug,
                    "gift_id": int(getattr(gift, "gift_id", base_gift.id)),
                    "title": title,
                    "number": int(getattr(gift, "num", 0) or 0),
                    "price": price,
                    "owner_id": user_id,
                    "username": username,
                }
                if await save_listing(item):
                    new_count += 1
                    await notify(item)

            offset = getattr(page, "next_offset", None) or ""
            if not offset:
                break

    return scanned, new_count

async def scanner_loop(client, notify, stop_event):
    while not stop_event.is_set():
        settings = await get_settings()
        if settings.get("enabled") == "1":
            try:
                scanned, fresh = await scan_once(client, notify)
                log.info("Проверено %s объявлений, новых: %s", scanned, fresh)
            except Exception:
                log.exception("Ошибка цикла парсера")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SCAN_INTERVAL)
        except asyncio.TimeoutError:
            pass

# =========================
# BOT + IN-BOT ACCOUNT LOGIN
# =========================
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🔗 Подключить аккаунт"), KeyboardButton(text="📡 Статус подключения")],
        [KeyboardButton(text="▶️ Запустить"), KeyboardButton(text="⏸ Остановить")],
        [KeyboardButton(text="⚙️ Фильтры"), KeyboardButton(text="📊 Статистика")],
        [KeyboardButton(text="🔎 Проверить сейчас"), KeyboardButton(text="🔌 Отключить аккаунт")],
    ],
    resize_keyboard=True,
)

class Login(StatesGroup):
    phone = State()
    code = State()
    password = State()

def is_admin(message: Message):
    return bool(message.from_user and message.from_user.id == ADMIN_ID)

async def safe_delete(message: Message):
    try:
        await message.delete()
    except Exception:
        pass

async def main():
    validate_config()
    await init_db()

    bot = Bot(BOT_TOKEN)
    dp = Dispatcher()
    user_client = TelegramClient(SESSION_PATH, API_ID, API_HASH)
    await user_client.connect()

    stop_event = asyncio.Event()
    scanner_task = None

    async def notify(item):
        username = f"@{item['username']}" if item["username"] else "username недоступен"
        profile = f"https://t.me/{item['username']}" if item["username"] else "Профиль не определён"
        link = f"https://t.me/nft/{item['slug']}"
        await bot.send_message(
            ADMIN_ID,
            f"🎁 Новое объявление\n"
            f"Подарок: {item['title']} #{item['number']}\n"
            f"Цена: {item['price']:g} ⭐\n"
            f"Продавец: {username}\n{profile}\nПодарок: {link}"
        )

    def connected():
        return user_client.is_connected() and user_client.loop is not None

    async def ensure_scanner():
        nonlocal scanner_task
        if scanner_task is None or scanner_task.done():
            scanner_task = asyncio.create_task(scanner_loop(user_client, notify, stop_event))

    @dp.message(CommandStart())
    async def start(message: Message, state: FSMContext):
        if not is_admin(message):
            return
        await state.clear()
        await message.answer(
            "🎁 Gift Market Parser\n\n"
            "Подключи аккаунт кнопкой «Подключить аккаунт». "
            "Авторизация проходит в этом приватном чате.",
            reply_markup=MENU,
        )

    @dp.message(Command("connect"))
    @dp.message(F.text == "🔗 Подключить аккаунт")
    async def begin_login(message: Message, state: FSMContext):
        if not is_admin(message):
            return
        if await user_client.is_user_authorized():
            await message.answer("Аккаунт уже подключён. Сначала отключи его, если хочешь сменить аккаунт.")
            return
        await state.clear()
        await state.set_state(Login.phone)
        await message.answer(
            "Отправь номер телефона Telegram в международном формате, например +79991234567.\n\n"
            "Используй только личный приватный чат с собственным ботом. "
            "Не пересылай коды и пароль другим людям.",
            reply_markup=ReplyKeyboardRemove(),
        )

    @dp.message(Login.phone)
    async def receive_phone(message: Message, state: FSMContext):
        if not is_admin(message):
            return
        phone = (message.text or "").strip()
        if not phone.startswith("+") or not phone[1:].isdigit() or len(phone) < 8:
            await message.answer("Неверный формат. Введи номер с плюсом и кодом страны, например +79991234567.")
            await safe_delete(message)
            return
        await safe_delete(message)
        try:
            sent = await user_client.send_code_request(phone)
            await state.update_data(phone=phone, phone_code_hash=sent.phone_code_hash)
            await state.set_state(Login.code)
            await message.answer(
                "Код отправлен Telegram. Введи код сюда.\n"
                "Если включена двухэтапная проверка, позже бот отдельно запросит пароль."
            )
        except Exception as exc:
            log.exception("Не удалось отправить код авторизации")
            await state.clear()
            await message.answer(f"Не удалось отправить код: {type(exc).__name__}. Попробуй позже.", reply_markup=MENU)

    @dp.message(Login.code)
    async def receive_code(message: Message, state: FSMContext):
        if not is_admin(message):
            return
        code = (message.text or "").replace(" ", "").strip()
        await safe_delete(message)
        data = await state.get_data()
        try:
            await user_client.sign_in(
                phone=data["phone"],
                code=code,
                phone_code_hash=data["phone_code_hash"],
            )
            await state.clear()
            me = await user_client.get_me()
            await message.answer(
                f"✅ Аккаунт подключён: {('@' + me.username) if me.username else me.first_name}\n"
                f"ID: {me.id}",
                reply_markup=MENU,
            )
        except SessionPasswordNeededError:
            await state.set_state(Login.password)
            await message.answer("Введи пароль двухэтапной проверки Telegram.")
        except (PhoneCodeInvalidError, PhoneCodeExpiredError):
            await message.answer("Код неверный или устарел. Отправь новый код командой /connect.")
            await state.clear()
            await message.answer("Нажми «Подключить аккаунт», чтобы начать заново.", reply_markup=MENU)
        except Exception as exc:
            log.exception("Ошибка входа по коду")
            await state.clear()
            await message.answer(f"Ошибка авторизации: {type(exc).__name__}. Начни заново через /connect.", reply_markup=MENU)

    @dp.message(Login.password)
    async def receive_password(message: Message, state: FSMContext):
        if not is_admin(message):
            return
        password = message.text or ""
        await safe_delete(message)
        try:
            await user_client.sign_in(password=password)
            await state.clear()
            me = await user_client.get_me()
            await message.answer(
                f"✅ Аккаунт подключён: {('@' + me.username) if me.username else me.first_name}\n"
                f"ID: {me.id}",
                reply_markup=MENU,
            )
        except PasswordHashInvalidError:
            await message.answer("Пароль неверный. Попробуй ещё раз.")
        except Exception as exc:
            log.exception("Ошибка 2FA")
            await state.clear()
            await message.answer(f"Не удалось завершить вход: {type(exc).__name__}. Попробуй /connect.", reply_markup=MENU)

    @dp.message(F.text == "📡 Статус подключения")
    async def connection_status(message: Message):
        if not is_admin(message):
            return
        if await user_client.is_user_authorized():
            me = await user_client.get_me()
            await message.answer(f"🟢 Подключён: {('@' + me.username) if me.username else me.first_name}\nID: {me.id}", reply_markup=MENU)
        else:
            await message.answer("🔴 Аккаунт не подключён. Нажми «Подключить аккаунт».", reply_markup=MENU)

    @dp.message(F.text == "🔌 Отключить аккаунт")
    async def disconnect_account(message: Message, state: FSMContext):
        if not is_admin(message):
            return
        await state.clear()
        await set_setting("enabled", "0")
        try:
            await user_client.log_out()
        except Exception as exc:
            log.warning("Logout error: %s", exc)
        await message.answer("Аккаунт отключён, Telegram-сессия завершена.", reply_markup=MENU)

    @dp.message(F.text == "▶️ Запустить")
    async def start_parser(message: Message):
        if not is_admin(message):
            return
        if not await user_client.is_user_authorized():
            await message.answer("Сначала подключи Telegram-аккаунт.")
            return
        await set_setting("enabled", "1")
        await ensure_scanner()
        await message.answer("✅ Парсер включён.")

    @dp.message(F.text == "⏸ Остановить")
    async def stop_parser(message: Message):
        if not is_admin(message):
            return
        await set_setting("enabled", "0")
        await message.answer("⏸ Парсер остановлен.")

    @dp.message(F.text == "📊 Статистика")
    async def show_stats(message: Message):
        if not is_admin(message):
            return
        total, sellers, today = await stats()
        await message.answer(
            f"📊 Статистика\nОбъявлений в базе: {total}\n"
            f"Уникальных ID владельцев: {sellers}\nНайдено за сутки: {today}"
        )

    @dp.message(F.text == "⚙️ Фильтры")
    async def show_filters(message: Message):
        if not is_admin(message):
            return
        s = await get_settings()
        await message.answer(
            "Текущие фильтры:\n"
            f"Цена от: {s.get('min_price')} ⭐\n"
            f"Цена до: {s.get('max_price')} ⭐ (0 = без ограничения)\n"
            f"Название содержит: {s.get('gift_title') or 'любое'}\n\n"
            "Изменить: /min 100, /max 500, /title Plush\n"
            "Сбросить название: /title -"
        )

    @dp.message(F.text == "🔎 Проверить сейчас")
    async def check_now(message: Message):
        if not is_admin(message):
            return
        if not await user_client.is_user_authorized():
            await message.answer("Сначала подключи Telegram-аккаунт.")
            return
        await message.answer("🔍 Проверка запущена. Результат придёт отдельными уведомлениями.")
        try:
            scanned, fresh = await scan_once(user_client, notify)
            await message.answer(f"Готово. Проверено: {scanned}; новых: {fresh}.")
        except Exception as exc:
            log.exception("Ручная проверка завершилась ошибкой")
            await message.answer(f"Ошибка проверки: {type(exc).__name__}: {exc}")

    @dp.message(F.text.startswith("/min "))
    async def set_min(message: Message):
        if not is_admin(message):
            return
        try:
            value = float(message.text.split(maxsplit=1)[1])
            if value < 0: raise ValueError()
            await set_setting("min_price", value)
            await message.answer(f"Минимальная цена: {value:g} ⭐")
        except ValueError:
            await message.answer("Формат: /min 100")

    @dp.message(F.text.startswith("/max "))
    async def set_max(message: Message):
        if not is_admin(message):
            return
        try:
            value = float(message.text.split(maxsplit=1)[1])
            if value < 0: raise ValueError()
            await set_setting("max_price", value)
            await message.answer(f"Максимальная цена: {value:g} ⭐ (0 = без ограничения)")
        except ValueError:
            await message.answer("Формат: /max 500")

    @dp.message(F.text.startswith("/title "))
    async def set_title(message: Message):
        if not is_admin(message):
            return
        value = message.text.split(maxsplit=1)[1].strip()
        await set_setting("gift_title", "" if value == "-" else value)
        await message.answer("Фильтр названия обновлён.")

    try:
        await dp.start_polling(bot)
    finally:
        stop_event.set()
        if scanner_task:
            await scanner_task
        await user_client.disconnect()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
