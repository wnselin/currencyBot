import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from zoneinfo import ZoneInfo, available_timezones

import aiohttp
import aiosqlite
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

# setup
load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

LOG_PATH = os.getenv("LOG_PATH", os.path.join(BASE_DIR, "bot.log"))
LOG_MAX_BYTES = 5_000_000
LOG_BACKUPS = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            LOG_PATH,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUPS,
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set in .env file")

DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "bot.db"))
BACKUP_DIR = os.getenv("BACKUP_DIR", os.path.join(BASE_DIR, "backups"))
BACKUP_KEEP = int(os.getenv("BACKUP_KEEP", "7"))

# rate cache: {"rates": {"USD": float, ...} | None, "date": "DD.MM.YYYY" | None}
rate_cache: dict = {"rates": None, "date": None}

# in memory mirror of the DB for fast broadcast lookups: {user_id: "Europe/Moscow"}
user_timezones: dict[int, str] = {}

# last local date a digest was delivered: {user_id: "YYYY-MM-DD"}
last_sent_dates: dict[int, str] = {}

# single shared DB connection, opened in main()
_db: aiosqlite.Connection | None = None

REFRESH_TZ = ZoneInfo("Europe/Moscow")
REFRESH_HOUR = 5
REFRESH_MINUTE = 0

BACKUP_HOUR = 3
BACKUP_MINUTE = 0

SEND_DELAY = 0.5

CBR_URL = "https://www.cbr-xml-daily.ru/daily_json.js"
CURRENCIES = (
    ("USD", "💵", "Доллар"),
    ("EUR", "💶", "Евро"),
    ("GBP", "💷", "Фунт"),
    ("CHF", "🇨🇭", "Франк"),
    ("CNY", "💴", "Юань"),
)

CHANGE_TZ_BUTTON = "🕒 Изменить часовой пояс"

# preferred representative zone per offset; other offsets are covered
# automatically from the full IANA database
PREFERRED_ZONES = (
    "Pacific/Midway",        # UTC-11
    "Pacific/Honolulu",      # UTC-10
    "America/Anchorage",     # UTC-9
    "America/Los_Angeles",   # UTC-8
    "America/Denver",        # UTC-7
    "America/Chicago",       # UTC-6
    "America/New_York",      # UTC-5
    "America/Halifax",       # UTC-4
    "America/St_Johns",      # UTC-3:30
    "America/Sao_Paulo",     # UTC-3
    "Atlantic/South_Georgia",# UTC-2
    "Atlantic/Azores",       # UTC-1
    "UTC",                   # UTC+0
    "Europe/London",         # UTC+0 / +1 (DST)
    "Europe/Paris",          # UTC+1 / +2 (DST)
    "Europe/Kyiv",           # UTC+2 / +3 (DST)
    "Europe/Moscow",         # UTC+3
    "Asia/Tehran",           # UTC+3:30
    "Asia/Dubai",            # UTC+4
    "Asia/Kabul",            # UTC+4:30
    "Asia/Yekaterinburg",    # UTC+5
    "Asia/Kolkata",          # UTC+5:30
    "Asia/Kathmandu",        # UTC+5:45
    "Asia/Dhaka",            # UTC+6
    "Asia/Yangon",           # UTC+6:30
    "Asia/Bangkok",          # UTC+7
    "Asia/Shanghai",         # UTC+8
    "Asia/Tokyo",            # UTC+9
    "Australia/Darwin",      # UTC+9:30
    "Asia/Vladivostok",      # UTC+10
    "Australia/Adelaide",    # UTC+9:30 / +10:30 (DST)
    "Australia/Sydney",      # UTC+10 / +11 (DST)
    "Asia/Magadan",          # UTC+11
    "Asia/Kamchatka",        # UTC+12
    "Pacific/Auckland",      # UTC+12 / +13 (DST)
    "Pacific/Apia",          # UTC+13
    "Pacific/Kiritimati",    # UTC+14
)

OFFSET_PAGE_SIZE = 8

_broadcast_lock = asyncio.Lock()

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
scheduler = AsyncIOScheduler()

main_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=CHANGE_TZ_BUTTON)],
    ],
    resize_keyboard=True,
)


# db helpers
def db() -> aiosqlite.Connection:
    """Return the active DB connection or raise if not initialized."""
    if _db is None:
        raise RuntimeError("Database is not initialized")
    return _db


# database
async def db_init() -> None:
    """Open the connection and create the users table if missing."""
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    await _db.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id    INTEGER PRIMARY KEY,
            timezone   TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    # migration: track the last date a digest was delivered (per user's local day)
    async with _db.execute("PRAGMA table_info(users)") as cursor:
        columns = {row["name"] for row in await cursor.fetchall()}
    if "last_sent_date" not in columns:
        await _db.execute("ALTER TABLE users ADD COLUMN last_sent_date TEXT")
    await _db.commit()
    logger.info("Database initialized at %s", DB_PATH)


async def db_close() -> None:
    global _db
    if _db is not None:
        await _db.close()
        _db = None
        logger.info("Database connection closed")


async def db_load_users() -> dict[int, str]:
    async with db().execute("SELECT user_id, timezone FROM users") as cursor:
        rows = await cursor.fetchall()
    return {int(row["user_id"]): row["timezone"] for row in rows}


async def db_load_sent_dates() -> dict[int, str]:
    async with db().execute(
        "SELECT user_id, last_sent_date FROM users WHERE last_sent_date IS NOT NULL"
    ) as cursor:
        rows = await cursor.fetchall()
    return {int(row["user_id"]): row["last_sent_date"] for row in rows}


async def db_mark_sent(user_id: int, local_date: str) -> None:
    await db().execute(
        "UPDATE users SET last_sent_date = ? WHERE user_id = ?",
        (local_date, user_id),
    )
    await db().commit()


async def db_upsert_user(user_id: int, tz_name: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    await db().execute(
        """
        INSERT INTO users (user_id, timezone, created_at, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            timezone   = excluded.timezone,
            updated_at = excluded.updated_at
        """,
        (user_id, tz_name, now, now),
    )
    await db().commit()


async def db_delete_user(user_id: int) -> None:
    await db().execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    await db().commit()


async def db_backup() -> None:
    """Create a consistent snapshot of the SQLite database using the backup API."""
    if _db is None:
        logger.warning("Backup skipped: DB not initialized")
        return
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        dst = os.path.join(BACKUP_DIR, f"bot_{stamp}.db.bak")

        # online backup API: consistent snapshot, safe under WAL
        target = await aiosqlite.connect(dst)
        try:
            await _db.backup(target)
        finally:
            await target.close()

        logger.info("Database backed up to %s", dst)
        _prune_backups()
    except Exception:
        logger.exception("Database backup failed")


def _prune_backups() -> None:
    """Keep only the newest BACKUP_KEEP files in BACKUP_DIR."""
    try:
        files = sorted(
            (
                f for f in os.listdir(BACKUP_DIR)
                if f.startswith("bot_") and f.endswith(".db.bak")
            ),
            reverse=True,
        )
        for old in files[BACKUP_KEEP:]:
            try:
                os.remove(os.path.join(BACKUP_DIR, old))
                logger.info("Removed old backup %s", old)
            except OSError:
                logger.warning("Failed to remove old backup %s", old)
    except FileNotFoundError:
        pass


# rate fetching
async def fetch_cbr_rates() -> dict[str, float] | None:
    """Fetch official USD, EUR and CNY rates from the Bank of Russia."""
    timeout = aiohttp.ClientTimeout(total=15)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(CBR_URL, timeout=timeout) as resp:
                if resp.status != 200:
                    logger.warning("CBR feed returned status %s", resp.status)
                    return None
                data = await resp.json(content_type=None)
                valute = data.get("Valute", {})
                rates: dict[str, float] = {}
                for code, _, _ in CURRENCIES:
                    item = valute.get(code)
                    if not item:
                        logger.warning("CBR feed has no %s entry", code)
                        return None
                    rates[code] = float(item["Value"]) / float(item["Nominal"])
                return rates
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError) as e:
        logger.error("Failed to fetch rates: %s", e)
        return None


async def refresh_rate_cache() -> None:
    rates = await fetch_cbr_rates()
    if rates is None:
        logger.warning("Rate cache refresh skipped: no data")
        return
    now_msk = datetime.now(timezone.utc).astimezone(REFRESH_TZ)
    rate_cache["rates"] = rates
    rate_cache["date"] = now_msk.strftime("%d.%m.%Y")
    logger.info(
        "Rate cache refreshed on %s: %s",
        rate_cache["date"],
        ", ".join(f"{code}={value:.2f}" for code, value in rates.items()),
    )


async def build_rate_message() -> str:
    today = datetime.now(timezone.utc).astimezone(REFRESH_TZ).strftime("%d.%m.%Y")
    if rate_cache["rates"] is None or rate_cache["date"] != today:
        await refresh_rate_cache()

    if rate_cache["rates"] is None:
        return "⚠️ Не удалось получить актуальные курсы. Попробуйте позже."

    lines = ["💰 <b>Доброе утро!</b>\n", "<b>Свежие курсы ЦБ</b>:\n"]
    for code, emoji, name in CURRENCIES:
        value = f"{rate_cache['rates'][code]:.2f}".replace(".", ",")
        lines.append(f"{emoji} {name}: <b>{value} ₽</b>")
    return "\n".join(lines)


# timezone keyboard
def format_offset(minutes: int) -> str:
    sign = "+" if minutes >= 0 else "−"
    hours, mins = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{mins:02d}"


def current_offset_options() -> list[tuple[int, str]]:
    """All UTC offsets present in the IANA database right now, ascending.

    Preferred representative zones win; remaining offsets get a fallback
    zone from the full database, so no offset (e.g. UTC+10) can be missing.
    """
    now = datetime.now(timezone.utc)

    def offset_minutes(name: str) -> int | None:
        try:
            off = now.astimezone(ZoneInfo(name)).utcoffset() or timedelta(0)
            return int(off.total_seconds() // 60)
        except Exception:
            return None

    options: dict[int, str] = {}
    for name in PREFERRED_ZONES:
        minutes = offset_minutes(name)
        if minutes is not None:
            options.setdefault(minutes, name)

    for name in sorted(available_timezones()):
        # skip synthetic/deprecated names as representatives
        if name.startswith(("Etc/", "Antarctica/")) or "/" not in name:
            continue
        minutes = offset_minutes(name)
        if minutes is not None:
            options.setdefault(minutes, name)

    return sorted(options.items())


def offset_keyboard(page: int) -> InlineKeyboardMarkup:
    options = current_offset_options()
    total_pages = max(1, (len(options) + OFFSET_PAGE_SIZE - 1) // OFFSET_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = options[page * OFFSET_PAGE_SIZE:(page + 1) * OFFSET_PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for minutes, _zone in chunk:
        row.append(
            InlineKeyboardButton(
                text=format_offset(minutes),
                callback_data=f"tzoff:{minutes}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"tzpage:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="tznoop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"tzpage:{page + 1}"))
    rows.append(nav)
    rows.append([InlineKeyboardButton(text="✖️ Закрыть", callback_data="tzclose")])

    return InlineKeyboardMarkup(inline_keyboard=rows)


TZ_PROMPT = (
    "🕒 Выберите свою разницу от UTC кнопкой ниже.\n\n"
    "Если вы знаете точное название часового пояса, просто напишите его, "
    "например: <code>Asia/Yekaterinburg</code>."
)


async def save_timezone(user_id: int, tz_name: str) -> None:
    """Persist the subscription and (re)schedule the broadcast job."""
    user_timezones[user_id] = tz_name
    await db_upsert_user(user_id, tz_name)

    # one job per timezone: idempotent, safe to call repeatedly
    scheduler.add_job(
        broadcast_to_timezone,
        trigger="cron",
        hour=REFRESH_HOUR,
        minute=REFRESH_MINUTE,
        args=[tz_name],
        id=f"tz_{tz_name}",
        replace_existing=True,
        timezone=ZoneInfo(tz_name),
    )


# sending
async def send_to_user(user_id: int, text: str) -> bool:
    try:
        await bot.send_message(user_id, text, parse_mode="HTML")
        return True
    except TelegramRetryAfter as e:
        logger.warning("Rate limited, waiting %ss for user %s", e.retry_after, user_id)
        await asyncio.sleep(e.retry_after)
        try:
            await bot.send_message(user_id, text, parse_mode="HTML")
            return True
        except Exception as e2:
            logger.error("Retry failed for %s: %s", user_id, e2)
            return False
    except TelegramForbiddenError:
        user_timezones.pop(user_id, None)
        last_sent_dates.pop(user_id, None)
        await db_delete_user(user_id)
        logger.info("User %s blocked the bot, removed", user_id)
        return False
    except Exception as e:
        logger.error("Failed to send to %s: %s", user_id, e)
        return False


async def broadcast_to_timezone(tz_name: str) -> None:
    async with _broadcast_lock:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            logger.warning("Unknown timezone %s, skipping broadcast", tz_name)
            return
        local_date = datetime.now(timezone.utc).astimezone(tz).strftime("%Y-%m-%d")

        # at most one digest per user per local calendar day: switching the
        # timezone during the day must not trigger a second digest
        recipients = [
            uid for uid, t in user_timezones.items()
            if t == tz_name and last_sent_dates.get(uid) != local_date
        ]
        if not recipients:
            logger.info("No recipients in %s (or already sent today), skipping", tz_name)
            return

        text = await build_rate_message()
        logger.info("Broadcasting to %d users in %s", len(recipients), tz_name)

        for i, user_id in enumerate(recipients):
            if await send_to_user(user_id, text):
                last_sent_dates[user_id] = local_date
                await db_mark_sent(user_id, local_date)
            if i < len(recipients) - 1:
                await asyncio.sleep(SEND_DELAY)

        logger.info("Broadcast to %s finished", tz_name)


# handlers
@dp.message(Command("start"))
async def cmd_start(message: types.Message) -> None:
    await message.answer(
        "👋 Я присылаю курсы доллара, евро, фунта стерлингов, швейцарского франка "
        "и юаня к рублю каждый день в 5:00 утра "
        "по вашему времени.\n\n"
        "Нажмите «🕒 Изменить часовой пояс» и выберите свою разницу от UTC, "
        "или напишите название пояса, например: <code>Europe/Moscow</code>.",
        parse_mode="HTML",
        reply_markup=main_keyboard,
    )


@dp.message(F.text == CHANGE_TZ_BUTTON)
async def btn_change_tz(message: types.Message) -> None:
    await message.answer(
        TZ_PROMPT,
        parse_mode="HTML",
        reply_markup=offset_keyboard(0),
    )


@dp.callback_query(F.data.startswith("tzpage:"))
async def cb_tz_page(callback: types.CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    await callback.message.edit_text(
        TZ_PROMPT,
        parse_mode="HTML",
        reply_markup=offset_keyboard(page),
    )
    await callback.answer()


@dp.callback_query(F.data == "tznoop")
async def cb_tz_noop(callback: types.CallbackQuery) -> None:
    await callback.answer()


@dp.callback_query(F.data == "tzclose")
async def cb_tz_close(callback: types.CallbackQuery) -> None:
    await callback.message.delete()
    await callback.answer()


@dp.callback_query(F.data.startswith("tzoff:"))
async def cb_tz_offset(callback: types.CallbackQuery) -> None:
    minutes = int(callback.data.split(":", 1)[1])
    zone = dict(current_offset_options()).get(minutes)
    if zone is None:
        await callback.answer("Смещения изменились, откройте список заново", show_alert=True)
        return

    await save_timezone(callback.from_user.id, zone)
    await callback.message.edit_text(
        f"✅ Часовой пояс сохранён: <code>{zone}</code> ({format_offset(minutes)})\n\n"
        f"Курсы будут приходить каждый день в 5:00 утра по вашему времени.",
        parse_mode="HTML",
    )
    await callback.answer("Сохранено!")


@dp.message(F.text)
async def handle_timezone(message: types.Message) -> None:
    tz_input = (message.text or "").strip()

    if tz_input.startswith("/"):
        await message.answer(
            "Пожалуйста, введите часовой пояс, например: <code>Europe/Moscow</code>, "
            "или нажмите «🕒 Изменить часовой пояс».",
            parse_mode="HTML",
        )
        return

    try:
        tz = ZoneInfo(tz_input)
    except Exception:
        await message.answer(
            "❌ Не удалось распознать часовой пояс. Попробуйте еще раз, например: "
            "<code>Europe/Moscow</code>, или нажмите «🕒 Изменить часовой пояс».",
            parse_mode="HTML",
        )
        return

    await save_timezone(message.from_user.id, tz_input)
    offset = datetime.now(timezone.utc).astimezone(tz).utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds() // 60)
    await message.answer(
        f"✅ Часовой пояс сохранён: <code>{tz_input}</code> ({format_offset(minutes)})",
        parse_mode="HTML",
        reply_markup=main_keyboard,
    )


# main
def restore_jobs_from_db() -> None:
    """Recreate one cron job per distinct timezone found in the DB."""
    tz_names = set(user_timezones.values())
    for tz_name in tz_names:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            logger.warning("Skipping unknown timezone from DB: %s", tz_name)
            continue
        scheduler.add_job(
            broadcast_to_timezone,
            trigger="cron",
            hour=REFRESH_HOUR,
            minute=REFRESH_MINUTE,
            args=[tz_name],
            id=f"tz_{tz_name}",
            replace_existing=True,
            timezone=tz,
        )
        logger.info("Restored job for timezone %s", tz_name)


async def main() -> None:
    global user_timezones, last_sent_dates

    # init DB and load users into memory
    await db_init()
    user_timezones = await db_load_users()
    last_sent_dates = await db_load_sent_dates()
    logger.info("Loaded %d users from DB", len(user_timezones))

    # global daily rate refresh at 05:00 MSK
    scheduler.add_job(
        refresh_rate_cache,
        trigger="cron",
        hour=REFRESH_HOUR,
        minute=REFRESH_MINUTE,
        id="refresh_rate",
        replace_existing=True,
        timezone=REFRESH_TZ,
    )

    # daily DB backup at 03:00 MSK
    scheduler.add_job(
        db_backup,
        trigger="cron",
        hour=BACKUP_HOUR,
        minute=BACKUP_MINUTE,
        id="db_backup",
        replace_existing=True,
        timezone=REFRESH_TZ,
    )

    # restore per timezone broadcasts
    restore_jobs_from_db()

    scheduler.start()

    # fill cache on startup
    await refresh_rate_cache()

    logger.info("Bot is running...")
    try:
        await dp.start_polling(bot)
    finally:
        # stop scheduling new jobs and wait for running ones to finish
        scheduler.shutdown(wait=True)
        await db_close()
        logger.info("Bot stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Stopped by user")
    except Exception:
        logger.exception("Fatal error")
        raise