import asyncio
import html
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)


DB_PATH = os.getenv("DB_PATH", "db.sqlite3")
MINIAPP_DIR = Path(__file__).parent / "miniapp"
CAPTION_PREFIX = "🎁 <b>Розыгрыш</b>"
UPDATE_INTERVAL = int(os.getenv("UPDATE_INTERVAL", "1"))
DEFAULT_MAX_WARNINGS = 3
DEFAULT_RESTRICT_SECONDS = 30 * 60
PORT = int(os.getenv("PORT", "8080"))
PUBLIC_URL = os.getenv("PUBLIC_URL") or os.getenv("MINI_APP_URL")
CONTROL_KEY = os.getenv("CONTROL_KEY", "")

LINK_RE = re.compile(
    r"(?i)(https?://|www\.|t\.me/|telegram\.me/|@\w{4,}|(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?)"
)
BAD_WORDS = {
    "бля",
    "блять",
    "сука",
    "хуй",
    "хуе",
    "хуё",
    "пизд",
    "еба",
    "ёба",
    "ебл",
    "мудак",
    "долбоеб",
    "долбоёб",
    "шлюха",
    "пидор",
    "пидр",
    "fck",
    "fuck",
    "shit",
}
DEFAULT_FORBIDDEN_PHRASES = {
    "казино",
    "ставки",
    "букмекер",
    "быстрый заработок",
    "заработок без вложений",
    "инвестиции без риска",
    "крипта сигнал",
    "скам",
    "наркотики",
    "соль",
    "меф",
    "спам",
    "18+",
    "порно",
    "эротика",
    "продам аккаунт",
    "накрутка",
    "купить подписчиков",
}
QUOTE_MODE_ENABLED = os.getenv("QUOTE_MODE", "1") != "0"
GIVEAWAY_QUOTES = [
    "Удача любит активных.",
    "Побеждает тот, кто не проходит мимо шанса.",
    "Сегодня чей-то день. Возможно, твой.",
    "Один клик может стать приятной новостью.",
    "Честное участие, честная победа.",
    "Главное - участвовать вовремя.",
    "Пусть победит внимательный и удачливый.",
    "Каждый участник делает розыгрыш живее.",
    "Шанс уже здесь - осталось нажать кнопку.",
    "Самые приятные победы приходят неожиданно.",
    "Пусть этот таймер отсчитает чей-то удачный момент.",
]
STYLE_EMOJIS = ["✨", "🔥", "💎", "🚀", "🎯", "⭐", "🍀", "🏆", "🎉", "🎁", "⚡", "🌟"]
last_rendered_messages: dict[int, str] = {}


def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Не задана обязательная переменная окружения {name}")
    return value


def parse_ids(value: str | None) -> list[int]:
    ids: list[int] = []
    for item in (value or "").replace(";", ",").split(","):
        item = item.strip()
        if item and item.lstrip("-").isdigit():
            ids.append(int(item))
    return ids


STARTUP_ISSUES: list[str] = []
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ENV_CHANNEL_IDS = parse_ids(os.getenv("CHANNEL_IDS") or os.getenv("CHANNEL_ID"))

if not TOKEN:
    STARTUP_ISSUES.append("BOT_TOKEN is missing")
if not ADMIN_ID_RAW or not ADMIN_ID_RAW.isdigit():
    STARTUP_ISSUES.append("ADMIN_ID is missing or invalid")
if not ENV_CHANNEL_IDS:
    STARTUP_ISSUES.append("CHANNEL_ID or CHANNEL_IDS is missing")

ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0
MAIN_CHANNEL_ID = ENV_CHANNEL_IDS[0] if ENV_CHANNEL_IDS else 0


logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) if TOKEN else None
dp = Dispatcher()
pending: dict[int, dict] = {}


def default_contest_draft() -> dict:
    return {
        "mode": "contest_panel",
        "title": "Название",
        "description": "Описание",
        "duration": 30 * 60,
        "winners_count": 1,
        "participants_limit": 0,
        "button_text": "🎉 Участвовать",
    }


def bot_is_ready() -> bool:
    return bot is not None and not STARTUP_ISSUES and MAIN_CHANNEL_ID != 0 and ADMIN_ID != 0


def ensure_bot_ready() -> None:
    if not bot_is_ready():
        issues = ", ".join(STARTUP_ISSUES) if STARTUP_ISSUES else "bot is not configured"
        raise RuntimeError(f"Bot is not ready: {issues}")


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS giveaways (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL,
                end_time INTEGER NOT NULL,
                winners_count INTEGER NOT NULL,
                text TEXT NOT NULL,
                photo_file_id TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'photo',
                participants_limit INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS participants (
                giveaway_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT NOT NULL,
                joined_at INTEGER NOT NULL,
                PRIMARY KEY (giveaway_id, user_id),
                FOREIGN KEY (giveaway_id) REFERENCES giveaways(id) ON DELETE CASCADE
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS moderation_settings (
                chat_id INTEGER PRIMARY KEY,
                allow_links INTEGER NOT NULL DEFAULT 0,
                allow_photo INTEGER NOT NULL DEFAULT 1,
                allow_video INTEGER NOT NULL DEFAULT 1,
                allow_documents INTEGER NOT NULL DEFAULT 1,
                bad_words_enabled INTEGER NOT NULL DEFAULT 1,
                action TEXT NOT NULL DEFAULT 'restrict',
                max_warnings INTEGER NOT NULL DEFAULT 3,
                restrict_seconds INTEGER NOT NULL DEFAULT 1800
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS user_warnings (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                warnings INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS required_channels (
                channel_id INTEGER PRIMARY KEY,
                title TEXT,
                source TEXT NOT NULL DEFAULT 'manual',
                created_at INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_contexts (
                admin_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS forbidden_phrases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phrase TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL
            )
            """
        )
        await ensure_column(db, "giveaways", "media_type", "TEXT NOT NULL DEFAULT 'photo'")
        await ensure_column(db, "giveaways", "participants_limit", "INTEGER NOT NULL DEFAULT 0")
        await ensure_column(db, "moderation_settings", "restrict_seconds", "INTEGER NOT NULL DEFAULT 1800")
        for phrase in DEFAULT_FORBIDDEN_PHRASES:
            await db.execute(
                "INSERT OR IGNORE INTO forbidden_phrases (phrase, created_at) VALUES (?, ?)",
                (phrase, int(time.time())),
            )
        for channel_id in ENV_CHANNEL_IDS:
            await db.execute(
                """
                INSERT OR IGNORE INTO required_channels (channel_id, title, source, created_at)
                VALUES (?, ?, 'env', ?)
                """,
                (channel_id, str(channel_id), int(time.time())),
            )
        await db.commit()


async def ensure_column(db: aiosqlite.Connection, table: str, column: str, definition: str) -> None:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    columns = [row[1] for row in await cursor.fetchall()]
    if column not in columns:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def is_admin_user(user_id: int | None) -> bool:
    return bool(user_id and user_id == ADMIN_ID)


def is_admin(message: Message) -> bool:
    return bool(message.from_user and is_admin_user(message.from_user.id))


async def remember_admin_chat(message: Message) -> None:
    if not is_admin(message):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO admin_contexts (admin_id, chat_id, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(admin_id) DO UPDATE SET chat_id = excluded.chat_id, updated_at = excluded.updated_at
            """,
            (message.from_user.id, message.chat.id, int(time.time())),
        )
        await db.commit()


async def get_admin_chat(admin_id: int) -> int | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT chat_id FROM admin_contexts WHERE admin_id = ?", (admin_id,))
        row = await cursor.fetchone()
    return row[0] if row else None


async def is_chat_admin(message: Message) -> bool:
    if is_admin(message):
        return True
    if not message.from_user:
        return False
    try:
        member = await bot.get_chat_member(message.chat.id, message.from_user.id)
    except Exception:
        return False
    return member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}


def miniapp_url(chat_id: int | None = None) -> str | None:
    if not PUBLIC_URL:
        return None
    base = PUBLIC_URL.rstrip("/")
    if base.endswith(".html"):
        url = base
    else:
        url = f"{base}/miniapp/"
    params = {}
    if chat_id:
        params["chat_id"] = chat_id
    if CONTROL_KEY:
        params["key"] = CONTROL_KEY
    if params:
        separator = "&" if "?" in url else "?"
        url = f"{url}{separator}{urlencode(params)}"
    return url


def moderation_keyboard(settings: dict, chat_id: int) -> InlineKeyboardMarkup:
    def toggle_text(label: str, value: int) -> str:
        return f"{'✅' if value else '⛔'} {label}"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=toggle_text("Ссылки", settings["allow_links"]), callback_data=f"mod:toggle:{chat_id}:allow_links"),
                InlineKeyboardButton(text=toggle_text("Фото", settings["allow_photo"]), callback_data=f"mod:toggle:{chat_id}:allow_photo"),
            ],
            [
                InlineKeyboardButton(text=toggle_text("Видео", settings["allow_video"]), callback_data=f"mod:toggle:{chat_id}:allow_video"),
                InlineKeyboardButton(text=toggle_text("Файлы", settings["allow_documents"]), callback_data=f"mod:toggle:{chat_id}:allow_documents"),
            ],
            [
                InlineKeyboardButton(text=toggle_text("Мат", settings["bad_words_enabled"]), callback_data=f"mod:toggle:{chat_id}:bad_words_enabled"),
            ],
            [
                InlineKeyboardButton(text="Warn", callback_data=f"mod:action:{chat_id}:warn"),
                InlineKeyboardButton(text="Restrict", callback_data=f"mod:action:{chat_id}:restrict"),
                InlineKeyboardButton(text="Kick", callback_data=f"mod:action:{chat_id}:kick"),
                InlineKeyboardButton(text="Ban", callback_data=f"mod:action:{chat_id}:ban"),
            ],
            [
                InlineKeyboardButton(text="10 мин", callback_data=f"mod:time:{chat_id}:600"),
                InlineKeyboardButton(text="30 мин", callback_data=f"mod:time:{chat_id}:1800"),
                InlineKeyboardButton(text="1 час", callback_data=f"mod:time:{chat_id}:3600"),
                InlineKeyboardButton(text="1 день", callback_data=f"mod:time:{chat_id}:86400"),
            ],
        ]
    )


def join_keyboard(giveaway_id: int, participants_count: int | None = None) -> InlineKeyboardMarkup:
    count_text = "👥 Участники" if participants_count is None else f"👥 Участников: {participants_count}"
    rows = [
        [InlineKeyboardButton(text="🎉 Участвовать", callback_data=f"join:{giveaway_id}")],
        [
            InlineKeyboardButton(text=count_text, callback_data="noop"),
            InlineKeyboardButton(text="⏳ Таймер в посте", callback_data="noop"),
        ],
    ]
    app_url = miniapp_url()
    if app_url:
        rows.append([InlineKeyboardButton(text="⚙️ Открыть панель", web_app=WebAppInfo(url=app_url))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_menu_keyboard(chat_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="🎁 Конструктор", callback_data="menu:contest"),
            InlineKeyboardButton(text="📊 Статус", callback_data="menu:status"),
        ],
        [
            InlineKeyboardButton(text="🛡 Модерация", callback_data=f"menu:moderation:{chat_id or 0}"),
            InlineKeyboardButton(text="📣 Каналы", callback_data="menu:channels"),
        ],
        [
            InlineKeyboardButton(text="🏁 Итоги", callback_data="menu:results"),
            InlineKeyboardButton(text="⚙️ Помощь", callback_data="menu:help"),
        ],
    ]
    app_url = miniapp_url(chat_id)
    if app_url:
        rows.append([InlineKeyboardButton(text="✨ Mini App управление", web_app=WebAppInfo(url=app_url))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def get_or_create_contest_draft(admin_id: int) -> dict:
    draft = pending.get(admin_id)
    if not draft or draft.get("mode") != "contest_panel":
        draft = default_contest_draft()
        pending[admin_id] = draft
    return draft


def contest_text(draft: dict) -> str:
    title = html.escape(draft.get("title") or "Название")
    description = html.escape(draft.get("description") or "Описание")
    duration = int(draft.get("duration") or 1800)
    winners_count = int(draft.get("winners_count") or 1)
    participants_limit = int(draft.get("participants_limit") or 0)
    finish_clock = time.strftime("%H:%M %d-%m-%Y", time.localtime(int(time.time()) + duration))
    limit_text = "без лимита" if participants_limit <= 0 else str(participants_limit)
    photo_text = "добавлено" if draft.get("photo_file_id") else "нет"
    return (
        "🍀 <b>Конструктор розыгрыша</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🏷 <b>{title}</b>\n"
        f"📝 {description}\n\n"
        f"🏆 <b>Подведение итогов:</b> <code>{finish_clock}</code>\n"
        f"⏳ <b>Длительность:</b> {duration_label(duration)}\n"
        f"🎁 <b>Призовых мест:</b> {winners_count}\n"
        f"👥 <b>Лимит участников:</b> {limit_text}\n"
        f"🖼 <b>Фото:</b> {photo_text}\n\n"
        "Настрой розыгрыш кнопками ниже, затем нажми <b>Запустить розыгрыш</b>."
    )


def contest_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Запустить розыгрыш", callback_data="contest:start")],
            [
                InlineKeyboardButton(text="📣 Каналы/чаты", callback_data="contest:channels"),
                InlineKeyboardButton(text="🏁 Итоги", callback_data="contest:results"),
            ],
            [
                InlineKeyboardButton(text="👥 Рефералы", callback_data="contest:soon:refs"),
                InlineKeyboardButton(text="➕ Доп. кнопки", callback_data="contest:soon:buttons"),
            ],
            [
                InlineKeyboardButton(text="🏷 Название", callback_data="contest:edit:title"),
                InlineKeyboardButton(text="📝 Описание", callback_data="contest:edit:description"),
            ],
            [
                InlineKeyboardButton(text="🏆 Победители", callback_data="contest:winners"),
                InlineKeyboardButton(text="👥 Лимит участников", callback_data="contest:limit"),
            ],
            [
                InlineKeyboardButton(text="⏱ Время", callback_data="contest:duration"),
                InlineKeyboardButton(text="🖼 Фото", callback_data="contest:edit:photo"),
            ],
            [InlineKeyboardButton(text="⚙️ Дополнительно", callback_data="contest:extra")],
            [
                InlineKeyboardButton(text="🗑 Удалить конкурс", callback_data="contest:delete"),
                InlineKeyboardButton(text="↩️ Назад", callback_data="contest:back"),
            ],
        ]
    )


def duration_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="10 минут", callback_data="contest:set_duration:600"),
                InlineKeyboardButton(text="30 минут", callback_data="contest:set_duration:1800"),
            ],
            [
                InlineKeyboardButton(text="1 час", callback_data="contest:set_duration:3600"),
                InlineKeyboardButton(text="1 день", callback_data="contest:set_duration:86400"),
            ],
            [InlineKeyboardButton(text="✍️ Ввести своё время", callback_data="contest:edit:duration")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="contest:show")],
        ]
    )


def winners_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="1 место", callback_data="contest:set_winners:1"),
                InlineKeyboardButton(text="2 места", callback_data="contest:set_winners:2"),
                InlineKeyboardButton(text="3 места", callback_data="contest:set_winners:3"),
            ],
            [
                InlineKeyboardButton(text="5 мест", callback_data="contest:set_winners:5"),
                InlineKeyboardButton(text="10 мест", callback_data="contest:set_winners:10"),
            ],
            [InlineKeyboardButton(text="✍️ Ввести своё число", callback_data="contest:edit:winners_count")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="contest:show")],
        ]
    )


def limit_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Без лимита", callback_data="contest:set_limit:0"),
                InlineKeyboardButton(text="50", callback_data="contest:set_limit:50"),
                InlineKeyboardButton(text="100", callback_data="contest:set_limit:100"),
            ],
            [
                InlineKeyboardButton(text="250", callback_data="contest:set_limit:250"),
                InlineKeyboardButton(text="500", callback_data="contest:set_limit:500"),
            ],
            [InlineKeyboardButton(text="✍️ Ввести свой лимит", callback_data="contest:edit:participants_limit")],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="contest:show")],
        ]
    )


def channels_manage_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ Добавить канал", callback_data="contest:edit:add_channel"),
                InlineKeyboardButton(text="➕ Добавить группу", callback_data="contest:edit:add_group"),
            ],
            [
                InlineKeyboardButton(text="🗑 Удалить канал/чат", callback_data="contest:edit:del_channel"),
            ],
            [InlineKeyboardButton(text="↩️ Назад", callback_data="contest:show")],
        ]
    )


def admin_keyboard(chat_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="📊 Статус", callback_data="panel:status"),
            InlineKeyboardButton(text="🛡 Модерация", callback_data=f"panel:moderation:{chat_id or 0}"),
        ]
    ]
    app_url = miniapp_url(chat_id)
    if app_url:
        rows.append([InlineKeyboardButton(text="⚙️ Открыть управление", web_app=WebAppInfo(url=app_url))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_time_left(seconds: int) -> str:
    seconds = max(0, int(seconds))
    days, day_remainder = divmod(seconds, 86400)
    hours, remainder = divmod(day_remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}д {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_duration(value: str) -> int | None:
    value = value.strip().lower()
    if value.isdigit():
        return int(value) * 60
    match = re.fullmatch(r"(\d+)\s*([smhdмчд])", value)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    multipliers = {"s": 1, "m": 60, "м": 60, "h": 3600, "ч": 3600, "d": 86400, "д": 86400}
    return amount * multipliers[unit]


def duration_label(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400} дн."
    if seconds % 3600 == 0:
        return f"{seconds // 3600} ч."
    if seconds % 60 == 0:
        return f"{seconds // 60} мин."
    return f"{seconds} сек."


def urgency_line(seconds_left: int) -> str:
    if seconds_left <= 0:
        return "🏁 <b>Время вышло. Подводим итоги...</b>"
    if seconds_left <= 60:
        return "🚨 <b>Финальная минута! Последний шанс войти в список.</b>"
    if seconds_left <= 300:
        return "⚡ <b>Финиш близко. Не откладывай участие.</b>"
    if seconds_left <= 1800:
        return "🔥 <b>Розыгрыш активно идёт. Самое время участвовать.</b>"
    return "🌟 <b>Розыгрыш открыт. Присоединяйся спокойно и вовремя.</b>"


def clean_description(text: str, limit: int = 620) -> str:
    compact = " ".join(text.strip().split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def build_caption(text: str, winners_count: int, participants_count: int, seconds_left: int) -> str:
    safe_text = html.escape(clean_description(text))
    style_index = sum(ord(char) for char in text) % len(STYLE_EMOJIS)
    quote_index = sum(ord(char) for char in text) % len(GIVEAWAY_QUOTES)
    quote = (
        f"\n\n💬 <i>{html.escape(GIVEAWAY_QUOTES[quote_index])}</i>"
        if QUOTE_MODE_ENABLED
        else ""
    )
    timer = format_time_left(seconds_left)
    return (
        f"{STYLE_EMOJIS[style_index]} {CAPTION_PREFIX} {STYLE_EMOJIS[style_index]}\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"📝 <b>Описание приза</b>\n"
        f"{safe_text}\n\n"
        f"{urgency_line(seconds_left)}\n\n"
        f"⏳ <b>Живой таймер</b>: <code>{timer}</code>\n"
        f"👥 <b>Участников</b>: {participants_count}\n"
        f"🏆 <b>Победителей</b>: {winners_count}\n"
        f"📣 <b>Условие</b>: подпишись на обязательные каналы\n\n"
        "👇 <b>Нажми кнопку участия ниже</b>\n"
        "🎲 Победители будут выбраны автоматически и честно."
        f"{quote}"
    )


async def get_settings(chat_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT allow_links, allow_photo, allow_video, allow_documents,
                   bad_words_enabled, action, max_warnings, restrict_seconds
            FROM moderation_settings
            WHERE chat_id = ?
            """,
            (chat_id,),
        )
        row = await cursor.fetchone()
        if not row:
            await db.execute("INSERT INTO moderation_settings (chat_id) VALUES (?)", (chat_id,))
            await db.commit()
            row = (0, 1, 1, 1, 1, "restrict", DEFAULT_MAX_WARNINGS, DEFAULT_RESTRICT_SECONDS)
    keys = (
        "allow_links",
        "allow_photo",
        "allow_video",
        "allow_documents",
        "bad_words_enabled",
        "action",
        "max_warnings",
        "restrict_seconds",
    )
    return dict(zip(keys, row))


async def set_setting(chat_id: int, field: str, value: int | str) -> None:
    allowed = {
        "allow_links",
        "allow_photo",
        "allow_video",
        "allow_documents",
        "bad_words_enabled",
        "action",
        "max_warnings",
        "restrict_seconds",
    }
    if field not in allowed:
        raise ValueError("unknown setting")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO moderation_settings (chat_id) VALUES (?)", (chat_id,))
        await db.execute(f"UPDATE moderation_settings SET {field} = ? WHERE chat_id = ?", (value, chat_id))
        await db.commit()


async def get_required_channels() -> list[tuple[int, str | None]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT channel_id, title FROM required_channels ORDER BY created_at ASC")
        return await cursor.fetchall()


async def add_required_channel(channel_id: int, title: str | None = None, source: str = "manual") -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO required_channels (channel_id, title, source, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET title = excluded.title
            """,
            (channel_id, title or str(channel_id), source, int(time.time())),
        )
        await db.commit()


async def remove_required_channel(channel_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM required_channels WHERE channel_id = ?", (channel_id,))
        await db.commit()


async def get_forbidden_phrases() -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT phrase FROM forbidden_phrases ORDER BY phrase ASC")
        rows = await cursor.fetchall()
    return [row[0] for row in rows]


async def add_forbidden_phrase(phrase: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO forbidden_phrases (phrase, created_at) VALUES (?, ?)",
            (phrase.strip().lower(), int(time.time())),
        )
        await db.commit()


async def remove_forbidden_phrase(phrase: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM forbidden_phrases WHERE phrase = ?", (phrase.strip().lower(),))
        await db.commit()


def message_text(message: Message) -> str:
    return " ".join(part for part in (message.text, message.caption) if part)


def contains_link(message: Message) -> bool:
    entities = list(message.entities or []) + list(message.caption_entities or [])
    if any(entity.type in {"url", "text_link"} for entity in entities):
        return True
    return bool(LINK_RE.search(message_text(message)))


def contains_bad_words(text: str) -> bool:
    normalized = text.lower().replace("*", "").replace("_", "").replace("ё", "е")
    return any(word.replace("ё", "е") in normalized for word in BAD_WORDS)


async def contains_forbidden_phrase(text: str) -> str | None:
    normalized = text.lower().replace("ё", "е")
    for phrase in await get_forbidden_phrases():
        if phrase.replace("ё", "е") in normalized:
            return phrase
    return None


async def warn_user(chat_id: int, user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO user_warnings (chat_id, user_id, warnings, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                warnings = warnings + 1,
                updated_at = excluded.updated_at
            """,
            (chat_id, user_id, int(time.time())),
        )
        cursor = await db.execute(
            "SELECT warnings FROM user_warnings WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cursor.fetchone()
        await db.commit()
    return row[0] if row else 1


async def reset_warnings(chat_id: int, user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM user_warnings WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
        await db.commit()


async def restrict_user(chat_id: int, user_id: int, seconds: int) -> None:
    ensure_bot_ready()
    await bot.restrict_chat_member(
        chat_id,
        user_id,
        permissions=ChatPermissions(can_send_messages=False),
        until_date=int(time.time()) + max(60, seconds),
    )


async def punish_user(message: Message, reason: str, settings: dict) -> None:
    if not message.from_user:
        return

    warnings = await warn_user(message.chat.id, message.from_user.id)
    action = settings["action"]
    max_warnings = int(settings["max_warnings"])
    restrict_seconds = int(settings["restrict_seconds"])
    note = f"Удалил сообщение: {reason}. Предупреждение {warnings}/{max_warnings}."

    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        note = f"Нужно право на удаление сообщений. Причина: {reason}."

    if action == "ban" and warnings >= max_warnings:
        await bot.ban_chat_member(message.chat.id, message.from_user.id)
        await reset_warnings(message.chat.id, message.from_user.id)
        note = f"Пользователь забанен: {reason}."
    elif action == "kick" and warnings >= max_warnings:
        await bot.ban_chat_member(message.chat.id, message.from_user.id)
        await bot.unban_chat_member(message.chat.id, message.from_user.id, only_if_banned=True)
        await reset_warnings(message.chat.id, message.from_user.id)
        note = f"Пользователь выгнан из группы: {reason}."
    elif action == "restrict" and warnings >= max_warnings:
        await restrict_user(message.chat.id, message.from_user.id, restrict_seconds)
        await reset_warnings(message.chat.id, message.from_user.id)
        note = f"Пользователь ограничен на {duration_label(restrict_seconds)}: {reason}."

    await message.answer(f"🛡 {html.escape(note)}")


def mention_target(message: Message) -> int | None:
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    parts = message.text.split() if message.text else []
    if len(parts) >= 2 and parts[1].lstrip("-").isdigit():
        return int(parts[1])
    return None


async def get_active_giveaway() -> tuple | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT id, message_id, end_time, winners_count, text, photo_file_id, media_type, participants_limit
            FROM giveaways
            WHERE is_active = 1
            ORDER BY id DESC
            LIMIT 1
            """
        )
        return await cursor.fetchone()


async def get_active_giveaway_state() -> dict:
    giveaway = await get_active_giveaway()
    if not giveaway:
        return {"active": False}
    giveaway_id, _message_id, end_time, winners_count, text, _photo_file_id, _media_type, participants_limit = giveaway
    return {
        "active": True,
        "id": giveaway_id,
        "end_time": end_time,
        "seconds_left": max(0, end_time - int(time.time())),
        "winners_count": winners_count,
        "participants_count": await get_participants_count(giveaway_id),
        "participants_limit": participants_limit,
        "text": text,
    }


async def get_participants_count(giveaway_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM participants WHERE giveaway_id = ?", (giveaway_id,))
        row = await cursor.fetchone()
    return row[0] if row else 0


async def finish_giveaway(giveaway_id: int, winners_count: int) -> None:
    ensure_bot_ready()
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT user_id, username, full_name
            FROM participants
            WHERE giveaway_id = ?
            ORDER BY joined_at ASC
            """,
            (giveaway_id,),
        )
        participants = await cursor.fetchall()
        await db.execute("UPDATE giveaways SET is_active = 0 WHERE id = ?", (giveaway_id,))
        await db.commit()

    if participants:
        winners = random.sample(participants, min(len(participants), winners_count))
        winner_lines = []
        for index, (user_id, username, full_name) in enumerate(winners, start=1):
            mention = f"@{html.escape(username)}" if username else f'<a href="tg://user?id={user_id}">{html.escape(full_name)}</a>'
            winner_lines.append(f"{index}. {mention}")
        result_text = "🏆 <b>Победители розыгрыша</b>\n\n" + "\n".join(winner_lines)
    else:
        result_text = "❌ <b>Розыгрыш завершён</b>\n\nУчастников не было."

    await bot.send_message(MAIN_CHANNEL_ID, result_text)


async def refresh_giveaway_message(giveaway: tuple) -> None:
    ensure_bot_ready()
    giveaway_id, message_id, end_time, winners_count, text, _photo_file_id, media_type, _participants_limit = giveaway
    participants_count = await get_participants_count(giveaway_id)
    caption = build_caption(text, winners_count, participants_count, end_time - int(time.time()))

    try:
        if last_rendered_messages.get(message_id) == caption:
            return
        if media_type == "text":
            await bot.edit_message_text(
                chat_id=MAIN_CHANNEL_ID,
                message_id=message_id,
                text=caption,
                reply_markup=join_keyboard(giveaway_id, participants_count),
            )
        else:
            await bot.edit_message_caption(
                chat_id=MAIN_CHANNEL_ID,
                message_id=message_id,
                caption=caption,
            reply_markup=join_keyboard(giveaway_id, participants_count),
            )
        last_rendered_messages[message_id] = caption
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise
    except TelegramRetryAfter as error:
        logging.warning("Telegram просит подождать %s сек. перед следующим обновлением таймера", error.retry_after)
        await asyncio.sleep(error.retry_after)


async def create_giveaway(admin_id: int) -> None:
    ensure_bot_ready()
    data = pending[admin_id]
    duration = data["duration"]
    winners_count = data["winners_count"]
    text = data["text"]
    photo_file_id = data["photo_file_id"]
    end_time = int(time.time()) + duration

    if await get_active_giveaway():
        raise RuntimeError("Сначала заверши текущий активный розыгрыш.")

    message = await bot.send_photo(
        chat_id=MAIN_CHANNEL_ID,
        photo=photo_file_id,
        caption=build_caption(text, winners_count, 0, duration),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🎉 Готовим кнопку...", callback_data="noop")]]
        ),
    )

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO giveaways (message_id, end_time, winners_count, text, photo_file_id, media_type, participants_limit, is_active)
            VALUES (?, ?, ?, ?, ?, 'photo', ?, 1)
            """,
            (message.message_id, end_time, winners_count, text, photo_file_id, int(data.get("participants_limit", 0))),
        )
        giveaway_id = cursor.lastrowid
        await db.commit()

    await bot.edit_message_reply_markup(
        chat_id=MAIN_CHANNEL_ID,
        message_id=message.message_id,
        reply_markup=join_keyboard(giveaway_id, 0),
    )
    pending.pop(admin_id, None)


async def create_text_giveaway(text: str, duration: int, winners_count: int, participants_limit: int = 0) -> int:
    ensure_bot_ready()
    if await get_active_giveaway():
        raise RuntimeError("Сейчас уже идёт активный розыгрыш.")

    end_time = int(time.time()) + duration
    message = await bot.send_message(
        chat_id=MAIN_CHANNEL_ID,
        text=build_caption(text, winners_count, 0, duration),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🎉 Готовим кнопку...", callback_data="noop")]]
        ),
    )

    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO giveaways (message_id, end_time, winners_count, text, photo_file_id, media_type, participants_limit, is_active)
            VALUES (?, ?, ?, ?, '', 'text', ?, 1)
            """,
            (message.message_id, end_time, winners_count, text, participants_limit),
        )
        giveaway_id = cursor.lastrowid
        await db.commit()

    await bot.edit_message_reply_markup(
        chat_id=MAIN_CHANNEL_ID,
        message_id=message.message_id,
        reply_markup=join_keyboard(giveaway_id, 0),
    )
    return int(giveaway_id)


async def is_subscribed(user_id: int) -> bool:
    ensure_bot_ready()
    for channel_id, _title in await get_required_channels():
        try:
            member = await bot.get_chat_member(channel_id, user_id)
        except Exception:
            return False
        if member.status not in {"member", "administrator", "creator"}:
            return False
    return True


@dp.message(lambda message: message.chat.type in {"group", "supergroup"} and not (message.text or "").startswith("/"))
async def moderation_handler(message: Message) -> None:
    if await is_chat_admin(message):
        return

    settings = await get_settings(message.chat.id)
    reason = None

    if not settings["allow_links"] and contains_link(message):
        reason = "ссылки запрещены"
    elif not settings["allow_photo"] and message.photo:
        reason = "фото запрещены"
    elif not settings["allow_video"] and (message.video or message.animation or message.video_note):
        reason = "видео запрещены"
    elif not settings["allow_documents"] and (message.document or message.audio or message.voice):
        reason = "файлы и голосовые запрещены"
    elif settings["bad_words_enabled"] and contains_bad_words(message_text(message)):
        reason = "мат и неприемлемая речь запрещены"
    else:
        phrase = await contains_forbidden_phrase(message_text(message))
        if phrase:
            reason = f"запрещённая фраза: {phrase}"

    if reason:
        await punish_user(message, reason, settings)


@dp.message(Command("start"))
async def start_handler(message: Message) -> None:
    await remember_admin_chat(message)
    await message.answer(
        "🎁 <b>Giveaway Bot</b>\n\n"
        "Розыгрыши с живым таймером, проверкой подписки на несколько каналов и модерацией группы.\n\n"
        "Открой /menu для красивого управления кнопками.",
        reply_markup=main_menu_keyboard(message.chat.id) if is_admin(message) else None,
    )


@dp.message(Command("menu"))
async def menu_handler(message: Message) -> None:
    if not is_admin(message):
        return
    await remember_admin_chat(message)
    await message.answer(
        "✨ <b>Главное меню</b>\n\n"
        "Выбирай раздел кнопками ниже. Тут можно создать розыгрыш, проверить статус, настроить модерацию и каналы.",
        reply_markup=main_menu_keyboard(message.chat.id),
    )


@dp.message(Command("panel"))
async def panel_handler(message: Message) -> None:
    if not is_admin(message):
        return
    await remember_admin_chat(message)

    await message.answer(
        "🛠 <b>Панель управления</b>\n\n"
        "<b>Розыгрыши</b>\n"
        "/contest - красивый конструктор розыгрыша\n"
        "/start_giveaway &lt;секунды&gt; &lt;победители&gt; - начать розыгрыш\n"
        "/cancel_giveaway - удалить черновик\n"
        "/status - состояние бота\n\n"
        "<b>Стиль постов</b>\n"
        "/quote_on или /quote_off - режим цитат в розыгрыше\n\n"
        "<b>Каналы подписки</b>\n"
        "/channels - список каналов\n"
        "/add_channel &lt;id&gt; - добавить обязательный канал\n"
        "/del_channel &lt;id&gt; - удалить канал\n\n"
        "<b>Модерация</b>\n"
        "/moderation - текущие настройки\n"
        "/links_on или /links_off - ссылки\n"
        "/photo_on или /photo_off - фото\n"
        "/video_on или /video_off - видео/GIF\n"
        "/docs_on или /docs_off - файлы/голосовые\n"
        "/badwords_on или /badwords_off - мат\n"
        "/action warn|restrict|ban - наказание\n"
        "/warns 3 - лимит предупреждений\n"
        "/restrict_time 30m - время ограничения\n"
        "/restrict 30m - ограничить пользователя по ответу\n"
        "/ban, /kick, /unrestrict, /unwarn - ручные действия\n"
        "/filters - список запрещённых фраз\n"
        "/filter_add текст - добавить фразу в фильтр\n"
        "/filter_del текст - удалить фразу из фильтра",
        reply_markup=admin_keyboard(message.chat.id),
    )


@dp.message(Command("contest", "giveaway"))
async def contest_handler(message: Message) -> None:
    if not is_admin(message):
        return
    await remember_admin_chat(message)
    draft = get_or_create_contest_draft(message.from_user.id)
    await message.answer(contest_text(draft), reply_markup=contest_keyboard())


@dp.message(Command("moderation"))
async def moderation_status_handler(message: Message) -> None:
    if not is_admin(message):
        return
    await remember_admin_chat(message)
    settings = await get_settings(message.chat.id)
    await message.answer(
        "🛡 <b>Настройки модерации</b>\n\n"
        f"Ссылки: {'разрешены' if settings['allow_links'] else 'запрещены'}\n"
        f"Фото: {'разрешены' if settings['allow_photo'] else 'запрещены'}\n"
        f"Видео/GIF: {'разрешены' if settings['allow_video'] else 'запрещены'}\n"
        f"Файлы/голосовые: {'разрешены' if settings['allow_documents'] else 'запрещены'}\n"
        f"Мат: {'фильтруется' if settings['bad_words_enabled'] else 'не фильтруется'}\n"
        f"Действие: {settings['action']}\n"
        f"Предупреждений до наказания: {settings['max_warnings']}\n"
        f"Время ограничения: {duration_label(settings['restrict_seconds'])}",
        reply_markup=moderation_keyboard(settings, message.chat.id),
    )


@dp.message(Command("status"))
async def status_handler(message: Message) -> None:
    if not is_admin(message):
        return
    await remember_admin_chat(message)
    active = await get_active_giveaway_state()
    channels = await get_required_channels()
    draft_exists = bool(message.from_user and message.from_user.id in pending)
    giveaway_text = "нет" if not active["active"] else f"{format_time_left(active['seconds_left'])}, участников: {active['participants_count']}"

    await message.answer(
        "📊 <b>Статус бота</b>\n\n"
        "🟢 Бот в сети\n"
        f"🎁 Розыгрыш: {giveaway_text}\n"
        f"📝 Черновик: {'есть' if draft_exists else 'нет'}\n"
        f"📣 Каналов подписки: {len(channels)}\n"
        f"⏱ Обновление таймера: {UPDATE_INTERVAL} сек.\n"
        f"💬 Цитаты: {'включены' if QUOTE_MODE_ENABLED else 'выключены'}\n"
        "💾 Хранилище: SQLite\n"
        f"🌐 Mini App: {'включён' if PUBLIC_URL else 'нужен PUBLIC_URL'}"
    )


@dp.message(Command("channels"))
async def channels_handler(message: Message) -> None:
    if not is_admin(message):
        return
    channels = await get_required_channels()
    if not channels:
        await message.answer("Каналы подписки не добавлены.")
        return
    lines = [f"{index}. <code>{channel_id}</code> - {html.escape(title or '')}" for index, (channel_id, title) in enumerate(channels, start=1)]
    await message.answer("📣 <b>Обязательные каналы</b>\n\n" + "\n".join(lines))


@dp.message(Command("add_channel", "del_channel"))
async def channel_edit_handler(message: Message) -> None:
    if not is_admin(message):
        return
    parts = message.text.split() if message.text else []
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await message.answer("Формат: /add_channel -1001234567890 или /del_channel -1001234567890")
        return
    channel_id = int(parts[1])
    command = parts[0].removeprefix("/")
    if command == "add_channel":
        await add_required_channel(channel_id)
        await message.answer("✅ Канал добавлен. Бот должен быть админом этого канала для проверки подписки.")
    else:
        await remove_required_channel(channel_id)
        await message.answer("✅ Канал удалён из обязательных.")


@dp.message(Command("cancel_giveaway"))
async def cancel_giveaway_handler(message: Message) -> None:
    if not is_admin(message):
        return
    if message.from_user and pending.pop(message.from_user.id, None):
        await message.answer("Черновик розыгрыша удалён.")
    else:
        await message.answer("Активного черновика нет.")


@dp.message(Command("start_giveaway"))
async def start_giveaway_handler(message: Message) -> None:
    if not is_admin(message):
        return

    if await get_active_giveaway():
        await message.answer("Сейчас уже идёт активный розыгрыш. Дождись его завершения.")
        return

    parts = message.text.split() if message.text else []
    if len(parts) != 3:
        await message.answer("Формат: /start_giveaway 3600 3")
        return

    try:
        duration = int(parts[1])
        winners_count = int(parts[2])
    except ValueError:
        await message.answer("Длительность и количество победителей должны быть числами.")
        return

    if duration < 30:
        await message.answer("Минимальная длительность розыгрыша: 30 секунд.")
        return
    if winners_count < 1:
        await message.answer("Количество победителей должно быть не меньше 1.")
        return

    pending[message.from_user.id] = {"duration": duration, "winners_count": winners_count}
    await message.answer("📸 Отправь фото для поста розыгрыша.")


@dp.message(Command("quote_on", "quote_off"))
async def quote_mode_handler(message: Message) -> None:
    global QUOTE_MODE_ENABLED
    if not is_admin(message):
        return
    command = (message.text or "").split()[0].removeprefix("/")
    QUOTE_MODE_ENABLED = command == "quote_on"
    await message.answer(
        "✅ Режим цитат включён. Новые обновления розыгрыша будут с красивой цитатой."
        if QUOTE_MODE_ENABLED
        else "✅ Режим цитат выключен."
    )


@dp.message(Command("links_on", "links_off", "photo_on", "photo_off", "video_on", "video_off", "docs_on", "docs_off", "badwords_on", "badwords_off"))
async def toggle_handler(message: Message) -> None:
    if not is_admin(message):
        return
    await remember_admin_chat(message)
    command = (message.text or "").split()[0].removeprefix("/")
    field_map = {
        "links": "allow_links",
        "photo": "allow_photo",
        "video": "allow_video",
        "docs": "allow_documents",
        "badwords": "bad_words_enabled",
    }
    key, state = command.rsplit("_", 1)
    await set_setting(message.chat.id, field_map[key], 1 if state == "on" else 0)
    await message.answer("✅ Настройка сохранена. /moderation покажет текущий режим.")


@dp.message(Command("action"))
async def action_handler(message: Message) -> None:
    if not is_admin(message):
        return
    parts = message.text.split() if message.text else []
    if len(parts) != 2 or parts[1] not in {"warn", "restrict", "kick", "ban"}:
        await message.answer("Формат: /action warn, /action restrict, /action kick или /action ban")
        return
    await set_setting(message.chat.id, "action", parts[1])
    await message.answer(f"✅ Действие модерации: {parts[1]}")


@dp.message(Command("warns"))
async def warns_handler(message: Message) -> None:
    if not is_admin(message):
        return
    parts = message.text.split() if message.text else []
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /warns 3")
        return
    value = max(1, min(10, int(parts[1])))
    await set_setting(message.chat.id, "max_warnings", value)
    await message.answer(f"✅ Предупреждений до наказания: {value}")


@dp.message(Command("restrict_time"))
async def restrict_time_handler(message: Message) -> None:
    if not is_admin(message):
        return
    parts = message.text.split() if message.text else []
    if len(parts) != 2:
        await message.answer("Формат: /restrict_time 30m, /restrict_time 2h или /restrict_time 1d")
        return
    seconds = parse_duration(parts[1])
    if not seconds:
        await message.answer("Не понял время. Примеры: 30m, 2h, 1d.")
        return
    await set_setting(message.chat.id, "restrict_seconds", max(60, seconds))
    await message.answer(f"✅ Время ограничения: {duration_label(max(60, seconds))}")


@dp.message(Command("filters"))
async def filters_handler(message: Message) -> None:
    if not is_admin(message):
        return
    phrases = await get_forbidden_phrases()
    if not phrases:
        await message.answer("Список запрещённых фраз пуст.")
        return
    lines = [f"{index}. {html.escape(phrase)}" for index, phrase in enumerate(phrases, start=1)]
    await message.answer("🚫 <b>Запрещённые фразы</b>\n\n" + "\n".join(lines))


@dp.message(Command("filter_add", "filter_del"))
async def filter_edit_handler(message: Message) -> None:
    if not is_admin(message):
        return
    command, _, phrase = (message.text or "").partition(" ")
    phrase = phrase.strip().lower()
    if len(phrase) < 2:
        await message.answer("Формат: /filter_add плохая фраза или /filter_del плохая фраза")
        return
    if command.removeprefix("/") == "filter_add":
        await add_forbidden_phrase(phrase)
        await message.answer("✅ Фраза добавлена в фильтр.")
    else:
        await remove_forbidden_phrase(phrase)
        await message.answer("✅ Фраза удалена из фильтра.")


@dp.message(Command("ban", "kick", "restrict", "unrestrict", "unwarn"))
async def manual_punishment_handler(message: Message) -> None:
    if not is_admin(message):
        return

    user_id = mention_target(message)
    if not user_id:
        await message.answer("Ответь командой на сообщение пользователя или укажи user_id.")
        return

    command = (message.text or "").split()[0].removeprefix("/")
    parts = message.text.split() if message.text else []
    if command == "ban":
        await bot.ban_chat_member(message.chat.id, user_id)
        await message.answer("✅ Пользователь забанен.")
    elif command == "kick":
        await bot.ban_chat_member(message.chat.id, user_id)
        await bot.unban_chat_member(message.chat.id, user_id, only_if_banned=True)
        await message.answer("✅ Пользователь выгнан из группы.")
    elif command == "restrict":
        settings = await get_settings(message.chat.id)
        seconds = parse_duration(parts[1]) if len(parts) >= 2 and not parts[1].lstrip("-").isdigit() else None
        await restrict_user(message.chat.id, user_id, seconds or int(settings["restrict_seconds"]))
        await message.answer(f"✅ Пользователь ограничен на {duration_label(seconds or int(settings['restrict_seconds']))}.")
    elif command == "unrestrict":
        await bot.restrict_chat_member(
            message.chat.id,
            user_id,
            permissions=ChatPermissions(
                can_send_messages=True,
                can_send_audios=True,
                can_send_documents=True,
                can_send_photos=True,
                can_send_videos=True,
                can_send_video_notes=True,
                can_send_voice_notes=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
            ),
        )
        await message.answer("✅ Ограничение снято.")
    else:
        await reset_warnings(message.chat.id, user_id)
        await message.answer("✅ Предупреждения сброшены.")


@dp.message(Command("miniapp"))
async def miniapp_handler(message: Message) -> None:
    if not PUBLIC_URL:
        await message.answer("Для Mini App задай PUBLIC_URL на Railway или MINI_APP_URL с HTTPS-ссылкой.")
        return
    await remember_admin_chat(message)
    await message.answer(
        "Открыть управление:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="⚙️ Открыть", web_app=WebAppInfo(url=miniapp_url(message.chat.id)))]]
        ),
    )


@dp.message(F.web_app_data)
async def webapp_data_handler(message: Message) -> None:
    if not is_admin(message):
        return
    try:
        data = json.loads(message.web_app_data.data)
    except json.JSONDecodeError:
        await message.answer("Не понял данные из мини-приложения.")
        return
    data["chat_id"] = int(data.get("chat_id") or await get_admin_chat(message.from_user.id) or message.chat.id)
    if data.get("action") == "status":
        await status_handler(message)
        return
    try:
        result = await apply_control_action(data)
    except Exception as error:
        await message.answer(f"❌ {html.escape(str(error))}")
        return
    await message.answer("✅ " + html.escape(result.get("message", "готово")))


@dp.callback_query(F.data.startswith("mod:"))
async def moderation_callback(call: CallbackQuery) -> None:
    if not is_admin_user(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    parts = call.data.split(":")
    if len(parts) < 4:
        await call.answer()
        return
    kind = parts[1]
    chat_id = int(parts[2])

    if kind == "toggle" and len(parts) == 4:
        field = parts[3]
        settings = await get_settings(chat_id)
        await set_setting(chat_id, field, 0 if settings[field] else 1)
        await call.answer("Сохранено")
    elif kind == "action" and len(parts) == 4:
        action = parts[3]
        if action in {"warn", "restrict", "kick", "ban"}:
            await set_setting(chat_id, "action", action)
            await call.answer("Режим сохранён")
    elif kind == "time" and len(parts) == 4:
        await set_setting(chat_id, "restrict_seconds", int(parts[3]))
        await call.answer("Время сохранено")
    else:
        await call.answer()
        return

    settings = await get_settings(chat_id)
    if call.message:
        try:
            await call.message.edit_reply_markup(reply_markup=moderation_keyboard(settings, chat_id))
        except TelegramBadRequest:
            pass


@dp.callback_query(F.data.startswith("contest:"))
async def contest_callback(call: CallbackQuery) -> None:
    if not is_admin_user(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    draft = get_or_create_contest_draft(call.from_user.id)
    parts = call.data.split(":")
    action = parts[1]

    if action in {"show", "back"}:
        await call.message.edit_text(contest_text(draft), reply_markup=contest_keyboard())
        await call.answer()
        return

    if action == "delete":
        pending.pop(call.from_user.id, None)
        await call.message.edit_text("🗑 Черновик конкурса удалён. Создать новый: /contest")
        await call.answer("Удалено")
        return

    if action == "edit":
        field = parts[2]
        if field == "photo":
            draft["awaiting"] = "photo"
            await call.message.answer("🖼 <b>Отправь фото для розыгрыша</b>\n\nПришли картинку одним сообщением. Я добавлю её в карточку конкурса.")
        elif field == "duration":
            draft["awaiting"] = "duration"
            await call.message.answer("⏱ <b>Введи время розыгрыша</b>\n\nПримеры: <code>30m</code>, <code>2h</code>, <code>1d</code> или просто число минут: <code>45</code>.")
        elif field == "winners_count":
            draft["awaiting"] = "winners_count"
            await call.message.answer("🏆 <b>Сколько победителей?</b>\n\nОтправь число, например: <code>3</code>.")
        elif field == "participants_limit":
            draft["awaiting"] = "participants_limit"
            await call.message.answer("👥 <b>Лимит участников</b>\n\nОтправь число, например <code>100</code>. Если лимит не нужен, отправь <code>0</code>.")
        elif field in {"add_channel", "add_group", "del_channel"}:
            draft["awaiting"] = field
            if field == "add_channel":
                await call.message.answer(
                    "📣 <b>Добавить канал</b>\n\n"
                    "1. Добавь бота админом в канал.\n"
                    "2. Отправь ID канала, например: <code>-1001234567890</code>.\n\n"
                    "Этот канал станет обязательным для подписки."
                )
            elif field == "add_group":
                await call.message.answer(
                    "👥 <b>Добавить группу/чат</b>\n\n"
                    "1. Добавь бота админом в группу.\n"
                    "2. Отправь ID группы, например: <code>-1001234567890</code>.\n\n"
                    "Чат появится в списке подключённых."
                )
            else:
                await call.message.answer("🗑 <b>Удалить канал/чат</b>\n\nОтправь ID, который нужно убрать из проверки подписки.")
        else:
            draft["awaiting"] = field
            label = "название" if field == "title" else "описание"
            await call.message.answer(f"✍️ <b>Отправь новое {label}</b>\n\nОдним сообщением, без команд.")
        await call.answer()
        return

    if action == "duration":
        await call.message.edit_text("⏱ <b>Выбери длительность розыгрыша</b>", reply_markup=duration_keyboard())
        await call.answer()
        return

    if action == "winners":
        await call.message.edit_text("🏆 <b>Сколько будет призовых мест?</b>", reply_markup=winners_keyboard())
        await call.answer()
        return

    if action == "limit":
        await call.message.edit_text("👥 <b>Выбери лимит участников</b>", reply_markup=limit_keyboard())
        await call.answer()
        return

    if action == "set_duration":
        draft["duration"] = int(parts[2])
        await call.message.edit_text(contest_text(draft), reply_markup=contest_keyboard())
        await call.answer("Время обновлено")
        return

    if action == "set_winners":
        draft["winners_count"] = int(parts[2])
        await call.message.edit_text(contest_text(draft), reply_markup=contest_keyboard())
        await call.answer("Победители обновлены")
        return

    if action == "set_limit":
        draft["participants_limit"] = int(parts[2])
        await call.message.edit_text(contest_text(draft), reply_markup=contest_keyboard())
        await call.answer("Лимит обновлён")
        return

    if action == "channels":
        channels = await get_required_channels()
        if channels:
            lines = [f"{index}. <code>{channel_id}</code> - {html.escape(title or '')}" for index, (channel_id, title) in enumerate(channels, start=1)]
            text = "📣 <b>Каналы для проверки подписки</b>\n\n" + "\n".join(lines)
        else:
            text = "📣 <b>Каналы ещё не добавлены</b>\n\nНажми кнопку ниже, чтобы бот попросил ID канала или группы."
        await call.message.answer(text, reply_markup=channels_manage_keyboard())
        await call.answer()
        return

    if action == "results":
        active = await get_active_giveaway_state()
        if active["active"]:
            text = (
                "🏁 <b>Текущий розыгрыш</b>\n\n"
                f"⏳ Осталось: {format_time_left(active['seconds_left'])}\n"
                f"👥 Участников: {active['participants_count']}\n"
                f"🏆 Победителей: {active['winners_count']}"
            )
        else:
            text = "🏁 Активного розыгрыша сейчас нет."
        await call.message.answer(text)
        await call.answer()
        return

    if action == "extra":
        await call.message.answer(
            "⚙️ <b>Дополнительно</b>\n\n"
            "/quote_on или /quote_off - цитаты в постах\n"
            "/moderation - кнопки модерации\n"
            "/filters - запрещённые фразы\n"
            "/channels - обязательные каналы"
        )
        await call.answer()
        return

    if action == "soon":
        code = parts[2] if len(parts) > 2 else ""
        name = {"refs": "Рефералы", "buttons": "Дополнительные кнопки"}.get(code, "Функция")
        await call.answer(f"{name}: можно добавить следующим шагом.", show_alert=True)
        return

    if action == "start":
        if await get_active_giveaway():
            await call.answer("Уже есть активный розыгрыш.", show_alert=True)
            return
        text = f"{draft.get('title', 'Розыгрыш')}\n\n{draft.get('description', '')}".strip()
        draft["text"] = text
        try:
            if draft.get("photo_file_id"):
                await create_giveaway(call.from_user.id)
            else:
                await create_text_giveaway(
                    text,
                    int(draft["duration"]),
                    int(draft["winners_count"]),
                    int(draft.get("participants_limit", 0)),
                )
                pending.pop(call.from_user.id, None)
        except RuntimeError as error:
            await call.answer(str(error), show_alert=True)
            return
        await call.message.edit_text("✅ Розыгрыш запущен и опубликован в канале.")
        await call.answer("Запущено")
        return

    await call.answer()


@dp.callback_query(F.data.startswith("menu:"))
async def menu_callback(call: CallbackQuery) -> None:
    if not is_admin_user(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return

    parts = call.data.split(":")
    section = parts[1]

    if section == "contest":
        draft = get_or_create_contest_draft(call.from_user.id)
        await call.message.answer(contest_text(draft), reply_markup=contest_keyboard())
        await call.answer()
        return

    if section == "status":
        active = await get_active_giveaway_state()
        channels = await get_required_channels()
        giveaway_text = "нет" if not active["active"] else f"{format_time_left(active['seconds_left'])}, участников: {active['participants_count']}"
        await call.message.answer(
            "📊 <b>Статус</b>\n\n"
            f"🎁 Розыгрыш: {giveaway_text}\n"
            f"📣 Каналов подписки: {len(channels)}\n"
            f"⏱ Таймер: {UPDATE_INTERVAL} сек.\n"
            f"💬 Цитаты: {'включены' if QUOTE_MODE_ENABLED else 'выключены'}"
        )
        await call.answer()
        return

    if section == "moderation":
        chat_id = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 0
        if not chat_id:
            await call.answer("Открой меню в группе.", show_alert=True)
            return
        settings = await get_settings(chat_id)
        await call.message.answer(
            "🛡 <b>Модерация</b>\n\n"
            "Нажимай кнопки, чтобы включать и выключать фильтры.",
            reply_markup=moderation_keyboard(settings, chat_id),
        )
        await call.answer()
        return

    if section == "channels":
        channels = await get_required_channels()
        if channels:
            lines = [f"{index}. <code>{channel_id}</code> - {html.escape(title or '')}" for index, (channel_id, title) in enumerate(channels, start=1)]
            text = "📣 <b>Каналы/чаты</b>\n\n" + "\n".join(lines)
        else:
            text = "📣 Каналы ещё не добавлены."
        await call.message.answer(text, reply_markup=channels_manage_keyboard())
        await call.answer()
        return

    if section == "results":
        active = await get_active_giveaway_state()
        if active["active"]:
            text = (
                "🏁 <b>Итоги пока не готовы</b>\n\n"
                f"⏳ Осталось: {format_time_left(active['seconds_left'])}\n"
                f"👥 Участников: {active['participants_count']}\n"
                f"🏆 Победителей будет: {active['winners_count']}"
            )
        else:
            text = "🏁 Активного розыгрыша сейчас нет."
        await call.message.answer(text)
        await call.answer()
        return

    if section == "help":
        await call.message.answer(
            "⚙️ <b>Быстрая помощь</b>\n\n"
            "/menu - красивое меню\n"
            "/contest - конструктор розыгрыша\n"
            "/moderation - кнопки модерации\n"
            "/channels - список каналов\n"
            "/miniapp - открыть Mini App"
        )
        await call.answer()
        return

    await call.answer()


@dp.message(F.photo)
async def photo_handler(message: Message) -> None:
    if not is_admin(message):
        return
    draft = pending.get(message.from_user.id)
    if not draft:
        return
    draft["photo_file_id"] = message.photo[-1].file_id
    if draft.get("mode") == "contest_panel":
        draft.pop("awaiting", None)
        await message.answer("✅ Фото добавлено в черновик конкурса.", reply_markup=contest_keyboard())
        await message.answer(contest_text(draft), reply_markup=contest_keyboard())
        return
    await message.answer("📝 Теперь отправь текст розыгрыша одним сообщением.")


@dp.message(F.text)
async def text_handler(message: Message) -> None:
    if not is_admin(message):
        return
    draft = pending.get(message.from_user.id)
    if draft and draft.get("mode") == "contest_panel":
        awaiting = draft.get("awaiting")
        if awaiting == "title":
            draft["title"] = message.text.strip()[:120]
            draft.pop("awaiting", None)
            await message.answer("✅ Название обновлено.", reply_markup=contest_keyboard())
            await message.answer(contest_text(draft), reply_markup=contest_keyboard())
            return
        if awaiting == "description":
            draft["description"] = message.text.strip()[:1200]
            draft.pop("awaiting", None)
            await message.answer("✅ Описание обновлено.", reply_markup=contest_keyboard())
            await message.answer(contest_text(draft), reply_markup=contest_keyboard())
            return
        if awaiting == "duration":
            seconds = parse_duration(message.text.strip())
            if not seconds or seconds < 30:
                await message.answer("⏱ Не понял время. Отправь, например: 30m, 2h, 1d или 45.")
                return
            draft["duration"] = seconds
            draft.pop("awaiting", None)
            await message.answer("✅ Время обновлено.", reply_markup=contest_keyboard())
            await message.answer(contest_text(draft), reply_markup=contest_keyboard())
            return
        if awaiting == "winners_count":
            if not message.text.strip().isdigit() or int(message.text.strip()) < 1:
                await message.answer("🏆 Отправь число победителей, например: 3.")
                return
            draft["winners_count"] = min(100, int(message.text.strip()))
            draft.pop("awaiting", None)
            await message.answer("✅ Количество победителей обновлено.", reply_markup=contest_keyboard())
            await message.answer(contest_text(draft), reply_markup=contest_keyboard())
            return
        if awaiting == "participants_limit":
            if not message.text.strip().isdigit():
                await message.answer("👥 Отправь число. Например 100 или 0, если лимит не нужен.")
                return
            draft["participants_limit"] = max(0, int(message.text.strip()))
            draft.pop("awaiting", None)
            await message.answer("✅ Лимит участников обновлён.", reply_markup=contest_keyboard())
            await message.answer(contest_text(draft), reply_markup=contest_keyboard())
            return
        if awaiting in {"add_channel", "add_group", "del_channel"}:
            value = message.text.strip()
            if not value.lstrip("-").isdigit():
                await message.answer("Отправь числовой ID, например: -1001234567890.")
                return
            chat_id = int(value)
            if awaiting in {"add_channel", "add_group"}:
                await add_required_channel(chat_id, "подключено через меню")
                await message.answer("✅ Канал/чат добавлен. Бот должен быть там админом.", reply_markup=contest_keyboard())
            else:
                await remove_required_channel(chat_id)
                await message.answer("✅ Канал/чат удалён из проверки.", reply_markup=contest_keyboard())
            draft.pop("awaiting", None)
            await message.answer(contest_text(draft), reply_markup=contest_keyboard())
            return
        return
    if not draft or "photo_file_id" not in draft:
        return
    draft["text"] = message.text.strip()
    if not draft["text"]:
        await message.answer("Текст не должен быть пустым.")
        return
    try:
        await create_giveaway(message.from_user.id)
    except RuntimeError as error:
        await message.answer(str(error))
        return
    await message.answer("✅ Розыгрыш опубликован в канале.")


@dp.callback_query(F.data.startswith("join:"))
async def join_handler(call: CallbackQuery) -> None:
    giveaway = await get_active_giveaway()
    if not giveaway:
        await call.answer("Розыгрыш уже завершён.", show_alert=True)
        return
    giveaway_id = int(call.data.split(":", 1)[1])
    if giveaway_id != giveaway[0]:
        await call.answer("Этот розыгрыш уже неактуален.", show_alert=True)
        return
    participants_limit = int(giveaway[7] or 0)
    if participants_limit and await get_participants_count(giveaway_id) >= participants_limit:
        await call.answer("Лимит участников уже заполнен.", show_alert=True)
        return
    if not await is_subscribed(call.from_user.id):
        await call.answer("Сначала подпишись на все обязательные каналы.", show_alert=True)
        return

    full_name = call.from_user.full_name or "Участник"
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT OR IGNORE INTO participants (giveaway_id, user_id, username, full_name, joined_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (giveaway_id, call.from_user.id, call.from_user.username, full_name, int(time.time())),
        )
        await db.commit()
        inserted = cursor.rowcount

    await call.answer("Ты участвуешь. Удачи!" if inserted else "Ты уже в списке участников.")
    await refresh_giveaway_message(giveaway)


@dp.callback_query(F.data == "noop")
async def noop_handler(call: CallbackQuery) -> None:
    await call.answer()


@dp.callback_query(F.data == "panel:status")
async def panel_status_callback(call: CallbackQuery) -> None:
    if not is_admin_user(call.from_user.id):
        await call.answer()
        return
    active = await get_active_giveaway_state()
    text = "нет" if not active["active"] else format_time_left(active["seconds_left"])
    await call.message.answer(f"📊 Активный розыгрыш: {text}")
    await call.answer()


@dp.callback_query(F.data.startswith("panel:moderation:"))
async def panel_moderation_callback(call: CallbackQuery) -> None:
    if not is_admin_user(call.from_user.id):
        await call.answer()
        return
    chat_id = int(call.data.rsplit(":", 1)[1])
    if not chat_id:
        await call.answer("Открой панель в группе, чтобы увидеть настройки.", show_alert=True)
        return
    settings = await get_settings(chat_id)
    await call.message.answer(
        f"🛡 Ссылки: {'разрешены' if settings['allow_links'] else 'запрещены'}\n"
        f"Мат: {'фильтруется' if settings['bad_words_enabled'] else 'не фильтруется'}\n"
        f"Действие: {settings['action']}\n"
        f"Ограничение: {duration_label(settings['restrict_seconds'])}"
    )
    await call.answer()


async def giveaway_loop() -> None:
    while True:
        try:
            giveaway = await get_active_giveaway()
            if giveaway:
                giveaway_id, _message_id, end_time, winners_count, _text, _photo_file_id, _media_type, _participants_limit = giveaway
                seconds_left = end_time - int(time.time())
                await refresh_giveaway_message(giveaway)
                if seconds_left <= 0:
                    await finish_giveaway(giveaway_id, winners_count)
            await asyncio.sleep(UPDATE_INTERVAL)
        except Exception:
            logging.exception("Ошибка в цикле обновления розыгрыша")
            await asyncio.sleep(UPDATE_INTERVAL)


async def miniapp_handler_http(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(MINIAPP_DIR / "index.html")


async def api_state_handler(request: web.Request) -> web.Response:
    chat_id_raw = request.query.get("chat_id")
    chat_id = int(chat_id_raw) if chat_id_raw and chat_id_raw.lstrip("-").isdigit() else None
    settings = await get_settings(chat_id) if chat_id else None
    channels = await get_required_channels()
    return web.json_response(
        {
            "ok": True,
            "bot_ready": bot_is_ready(),
            "startup_issues": STARTUP_ISSUES,
            "giveaway": await get_active_giveaway_state(),
            "settings": settings,
            "channels": [{"id": channel_id, "title": title} for channel_id, title in channels],
            "filters": await get_forbidden_phrases(),
            "chat_id": chat_id,
        }
    )


async def health_handler(_request: web.Request) -> web.Response:
    return web.json_response(
        {
            "ok": True,
            "bot_ready": bot_is_ready(),
            "startup_issues": STARTUP_ISSUES,
            "public_url": PUBLIC_URL,
            "port": PORT,
        }
    )


def check_control_key(request: web.Request) -> bool:
    if not CONTROL_KEY:
        return True
    return request.query.get("key") == CONTROL_KEY or request.headers.get("X-Control-Key") == CONTROL_KEY


async def apply_control_action(data: dict) -> dict:
    chat_id = int(data.get("chat_id") or 0)
    action = data.get("action")

    if action == "set":
        field = str(data.get("field"))
        value = data.get("value")
        if not chat_id:
            raise ValueError("chat_id is required")
        if field == "action":
            if value not in {"warn", "restrict", "kick", "ban"}:
                raise ValueError("bad action")
            await set_setting(chat_id, field, value)
        elif field in {"allow_links", "allow_photo", "allow_video", "allow_documents", "bad_words_enabled"}:
            await set_setting(chat_id, field, 1 if value else 0)
        elif field in {"max_warnings", "restrict_seconds"}:
            await set_setting(chat_id, field, int(value))
        else:
            raise ValueError("unknown field")
        return {"ok": True, "message": "setting saved"}

    if action == "create_giveaway":
        text = str(data.get("text") or "").strip()
        duration = int(data.get("duration") or 0)
        winners_count = int(data.get("winners_count") or 0)
        if len(text) < 3 or duration < 30 or winners_count < 1:
            raise ValueError("bad giveaway data")
        giveaway_id = await create_text_giveaway(text, duration, winners_count, int(data.get("participants_limit") or 0))
        return {"ok": True, "message": "giveaway created", "giveaway_id": giveaway_id}

    raise ValueError("unknown action")


async def api_action_handler(request: web.Request) -> web.Response:
    if not check_control_key(request):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)
    if not bot_is_ready():
        return web.json_response({"ok": False, "error": f"bot is not ready: {', '.join(STARTUP_ISSUES)}"}, status=503)
    try:
        data = await request.json()
        result = await apply_control_action(data)
    except Exception as error:
        return web.json_response({"ok": False, "error": str(error)}, status=400)
    return web.json_response(result)


async def start_web_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/", miniapp_handler_http)
    app.router.add_get("/miniapp/", miniapp_handler_http)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/api/health", health_handler)
    app.router.add_get("/api/state", api_state_handler)
    app.router.add_post("/api/action", api_action_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info("Mini App server started on port %s", PORT)
    return runner


async def main() -> None:
    await init_db()
    await start_web_server()
    if not bot_is_ready():
        logging.error("Bot startup blocked: %s", ", ".join(STARTUP_ISSUES))
        await asyncio.Event().wait()
        return
    asyncio.create_task(giveaway_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
