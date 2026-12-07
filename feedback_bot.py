import asyncio
import html
import io
import json
import logging
import math
import os
import re
import sqlite3
import time
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# =====================================================================
# НАСТРОЙКИ БОТА ДЛЯ ЛОРНОГО СЕРВЕРА (РЕЖИМ «ЛС ЧЕРЕЗ БОТА»)
# На Render задайте BOT_TOKEN и ADMIN_ID в разделе Environment Variables.
# =====================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВАШ_ТОКЕН_ОТ_BOTFATHER")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))  # Ваш цифровой Telegram ID

# Приветствие для игроков по команде /start (можно поменять под лор сервера)
WELCOME_TEXT = (
    "✉️ <b>Вы на связи.</b>\n\n"
    "Напишите сюда сообщение (текст, фото, видео, голосовое или файл) — "
    "оно будет доставлено напрямую, и ответ придёт в этот же чат."
)

# Если True — игроку после каждого сообщения будет приходить короткое подтверждение.
# По умолчанию False, чтобы переписка ощущалась как обычное ЛС.
NOTIFY_USER_ON_SEND = os.getenv("NOTIFY_USER_ON_SEND", "false").lower() == "true"

DB_PATH = os.getenv("DB_PATH", "bot_messages.db")
USERS_PER_PAGE = 8

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


# =====================================================================
# БАЗА ДАННЫХ (SQLite)
# =====================================================================
def init_db() -> None:
    """Создает таблицы SQLite для контактов, связи сообщений, отправок и активного диалога."""
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS message_links (
                admin_message_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sent_messages (
                admin_message_id INTEGER PRIMARY KEY,
                control_message_id INTEGER,
                user_id INTEGER NOT NULL,
                user_message_id INTEGER NOT NULL,
                is_deleted INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL,
                username TEXT,
                note TEXT,
                last_seen INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # Миграция для существующей БД без колонок note / last_seen
        existing_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }
        if "note" not in existing_cols:
            conn.execute("ALTER TABLE users ADD COLUMN note TEXT")
        if "last_seen" not in existing_cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_seen INTEGER NOT NULL DEFAULT 0")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.commit()


def save_user(
    user_id: int,
    full_name: str,
    username: str | None,
    last_seen: int | None = None,
) -> None:
    ts = last_seen if last_seen is not None else int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, last_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name = excluded.full_name,
                username = excluded.username,
                last_seen = MAX(users.last_seen, excluded.last_seen)
            """,
            (user_id, full_name, username, ts),
        )
        conn.commit()


def set_user_note(user_id: int, note: str | None) -> bool:
    """Устанавливает или очищает лорный ник / заметку для игрока."""
    clean_note = note.strip() if note and note.strip() else None
    with sqlite3.connect(DB_PATH) as conn:
        exists = conn.execute(
            "SELECT 1 FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        if exists:
            conn.execute(
                "UPDATE users SET note = ? WHERE user_id = ?",
                (clean_note, user_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO users (user_id, full_name, username, note, last_seen)
                VALUES (?, ?, NULL, ?, ?)
                """,
                (user_id, f"Игрок {user_id}", clean_note, int(time.time())),
            )
        conn.commit()
    return True


def get_all_users() -> list[dict]:
    """Возвращает всех пользователей, отсортированных по последнему обращению."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            """
            SELECT user_id, full_name, username, note, last_seen
            FROM users
            ORDER BY last_seen DESC, user_id DESC
            """
        ).fetchall()
    return [
        {
            "user_id": r[0],
            "full_name": r[1] or "Без имени",
            "username": r[2],
            "note": r[3],
            "last_seen": r[4] or 0,
        }
        for r in rows
    ]


def search_users(query: str) -> list[dict]:
    """Ищет игроков по ID, @username, имени или лорному нику (с учетом кириллицы)."""
    q = query.strip().lstrip("@").lower()
    if not q:
        return []

    matches: list[dict] = []
    for u in get_all_users():
        haystack = " ".join(
            part
            for part in (
                str(u["user_id"]),
                u["full_name"] or "",
                u["username"] or "",
                u["note"] or "",
            )
            if part
        ).lower()
        if q in haystack:
            matches.append(u)
    return matches


def find_user_by_username_exact(username: str) -> dict | None:
    target = username.strip().lstrip("@").lower()
    if not target:
        return None
    for u in get_all_users():
        if u["username"] and u["username"].lower() == target:
            return u
    return None


def get_user_label(user_id: int) -> str:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT full_name, username, note FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return f"Игрок <code>{user_id}</code>"
    full_name, username, note = row
    safe_name = html.escape(full_name or "Без имени")
    user_link = f'<a href="tg://user?id={user_id}">{safe_name}</a>'
    username_part = f" (@{html.escape(username)})" if username else ""
    note_part = f" — <i>{html.escape(note)}</i>" if note else ""
    return f"{user_link}{username_part}{note_part}"


def format_user_button_title(u: dict) -> str:
    """Короткая подпись кнопки контакта для списка /users и /find."""
    parts = [u["note"]] if u.get("note") else []
    name = u.get("full_name") or "Без имени"
    if not parts:
        parts.append(name)
    elif name.lower() != parts[0].lower():
        parts.append(f"({name})")
    if u.get("username"):
        parts.append(f"@{u['username']}")
    label = "💬 " + " ".join(parts)
    return label[:58] + "…" if len(label) > 60 else label


def export_users_json() -> bytes:
    """Экспортирует всех контактов в JSON-байты для резервной копии."""
    payload = {
        "version": 1,
        "exported_at": int(time.time()),
        "users": get_all_users(),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def import_users_json(raw_bytes: bytes) -> int:
    """Восстанавливает контакты из JSON-бэкапа. Возвращает количество загруженных игроков."""
    data = json.loads(raw_bytes.decode("utf-8"))
    users_list = data.get("users") if isinstance(data, dict) else data
    if not isinstance(users_list, list):
        raise ValueError("Некорректный формат файла резервной копии.")

    count = 0
    with sqlite3.connect(DB_PATH) as conn:
        for item in users_list:
            if not isinstance(item, dict) or "user_id" not in item:
                continue
            uid = int(item["user_id"])
            full_name = str(item.get("full_name") or "Без имени")
            username = item.get("username")
            note = item.get("note")
            last_seen = int(item.get("last_seen") or 0)
            conn.execute(
                """
                INSERT INTO users (user_id, full_name, username, note, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    full_name = excluded.full_name,
                    username = COALESCE(excluded.username, users.username),
                    note = COALESCE(excluded.note, users.note),
                    last_seen = MAX(users.last_seen, excluded.last_seen)
                """,
                (uid, full_name, username, note, last_seen),
            )
            count += 1
        conn.commit()
    return count


def save_message_link(admin_message_id: int, user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO message_links (admin_message_id, user_id) VALUES (?, ?)",
            (admin_message_id, user_id),
        )
        conn.commit()


def get_user_id_by_admin_msg(admin_message_id: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id FROM message_links WHERE admin_message_id = ?",
            (admin_message_id,),
        ).fetchone()
        return row[0] if row else None


def save_sent_message(
    admin_message_id: int,
    control_message_id: int | None,
    user_id: int,
    user_message_id: int,
) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO sent_messages
                (admin_message_id, control_message_id, user_id, user_message_id, is_deleted)
            VALUES (?, ?, ?, ?, 0)
            """,
            (admin_message_id, control_message_id, user_id, user_message_id),
        )
        conn.commit()


def find_sent_message_by_any_admin_id(
    msg_id: int,
) -> tuple[int, int, int | None, int] | None:
    """Возвращает (user_id, user_message_id, control_message_id, is_deleted) по ID сообщения админа или карточки."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT user_id, user_message_id, control_message_id, is_deleted
            FROM sent_messages
            WHERE admin_message_id = ? OR control_message_id = ?
            """,
            (msg_id, msg_id),
        ).fetchone()
        return row if row else None


def mark_sent_message_deleted(user_id: int, user_message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE sent_messages SET is_deleted = 1 WHERE user_id = ? AND user_message_id = ?",
            (user_id, user_message_id),
        )
        conn.commit()


def set_active_chat(user_id: int | None) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        if user_id is None:
            conn.execute("DELETE FROM admin_state WHERE key = 'active_chat_user_id'")
        else:
            conn.execute(
                "INSERT OR REPLACE INTO admin_state (key, value) VALUES ('active_chat_user_id', ?)",
                (str(user_id),),
            )
        conn.commit()


def get_active_chat() -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT value FROM admin_state WHERE key = 'active_chat_user_id'"
        ).fetchone()
        if row and row[0] and row[0].isdigit():
            return int(row[0])
        return None


# =====================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ И КЛАВИАТУРЫ
# =====================================================================
def extract_user_id_from_text(text: str | None) -> int | None:
    """Извлекает ID игрока из метки #id123456789 (работает даже после перезапуска сервера)."""
    if not text:
        return None
    match = re.search(r"#id(\d+)", text)
    return int(match.group(1)) if match else None


def format_sender_header(message: Message) -> str:
    """Формирует шапку входящего сообщения с информацией об отправителе."""
    user = message.from_user
    if not user:
        return "👤 <b>От кого:</b> Неизвестный пользователь"

    full_name = html.escape(user.full_name or "Без имени")
    user_link = f'<a href="tg://user?id={user.id}">{full_name}</a>'
    username_part = (
        f" (@{html.escape(user.username)})" if user.username else " (без @username)"
    )

    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT note FROM users WHERE user_id = ?", (user.id,)
        ).fetchone()
    note_line = f"\n🏷 <b>Лорный ник:</b> {html.escape(row[0])}" if row and row[0] else ""

    return (
        f"👤 <b>От:</b> {user_link}{username_part}{note_line}\n"
        f"🆔 <code>{user.id}</code> (#id{user.id})"
    )


def get_incoming_keyboard(user_id: int) -> InlineKeyboardMarkup:
    """Кнопка быстрого переключения в режим диалога с игроком."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💬 Писать этому игроку",
                    callback_data=f"chat:{user_id}",
                )
            ]
        ]
    )


def get_sent_control_keyboard(
    user_id: int, user_message_id: int
) -> InlineKeyboardMarkup:
    """Кнопка удаления отправленного сообщения у получателя."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🗑 Удалить у получателя",
                    callback_data=f"del:{user_id}:{user_message_id}",
                )
            ]
        ]
    )


def get_active_chat_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✖️ Выйти из диалога",
                    callback_data="stopchat",
                )
            ]
        ]
    )


def build_users_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Собирает текст и клавиатуру для постраничного списка всех игроков."""
    users = get_all_users()
    total = len(users)
    if total == 0:
        return (
            "📒 <b>Список игроков пока пуст.</b>\n"
            "Как только кто-то запустит бота (/start) или напишет сообщение, он появится здесь.",
            InlineKeyboardMarkup(inline_keyboard=[]),
        )

    total_pages = max(1, math.ceil(total / USERS_PER_PAGE))
    page = max(1, min(page, total_pages))
    start_idx = (page - 1) * USERS_PER_PAGE
    slice_users = users[start_idx : start_idx + USERS_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=format_user_button_title(u),
                callback_data=f"chat:{u['user_id']}",
            )
        ]
        for u in slice_users
    ]

    nav_row: list[InlineKeyboardButton] = []
    if page > 1:
        nav_row.append(
            InlineKeyboardButton(text="⬅️ Назад", callback_data=f"users_page:{page - 1}")
        )
    if page < total_pages:
        nav_row.append(
            InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"users_page:{page + 1}")
        )
    if nav_row:
        rows.append(nav_row)

    text = (
        f"📒 <b>Все игроки (всего: {total}) — стр. {page}/{total_pages}</b>\n"
        "Нажмите на любого игрока, чтобы открыть с ним ЛС.\n"
        "Для быстрого поиска используйте <code>/find имя_или_ник</code>."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# =====================================================================
# ОБРАБОТЧИКИ
# =====================================================================
dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    """Приветствие для игроков (с сохранением в базу контактов) и справка для админа."""
    if message.from_user and message.from_user.id == ADMIN_ID:
        active_id = get_active_chat()
        active_line = (
            f"\n\n🟢 <b>Сейчас открыт диалог:</b> {get_user_label(active_id)} (#id{active_id})"
            if active_id
            else ""
        )
        await message.answer(
            "👋 <b>Режим ЛС через бота активен!</b>\n\n"
            "• <b>Написать любому игроку в любой момент:</b>\n"
            "  — <code>/users</code> — список всех игроков с кнопками\n"
            "  — <code>/find текст</code> — поиск по имени, @username, лорному нику или ID\n"
            "  — <code>/chat ID/@username/ник</code> — открыть прямой диалог\n"
            "  — <code>/reply ID/@username текст</code> — быстрый ответ одной строкой\n"
            "  — или просто <b>Reply</b> на любое старое сообщение игрока\n"
            "• <b>Лорные ники (заметки):</b> <code>/nick ID ник</code> (или Reply + <code>/nick ник</code>)\n"
            "• <b>Удалить отправленное сообщение:</b> кнопка <b>«🗑 Удалить у получателя»</b> "
            "или Reply + <code>/del</code>\n"
            "• <b>Сохранить контакты навсегда:</b> <code>/backup</code> (пришлёт файл; "
            "чтобы восстановить после переезда/перезапуска — просто отправьте этот файл обратно боту)"
            f"{active_line}"
        )
    else:
        if message.from_user:
            save_user(
                message.from_user.id,
                message.from_user.full_name or "Без имени",
                message.from_user.username,
            )
        await message.answer(WELCOME_TEXT)


@dp.message(Command("id"))
async def cmd_id(message: Message) -> None:
    """Показывает цифровой Telegram ID пользователя."""
    if message.from_user:
        await message.answer(
            f"🆔 Ваш цифровой Telegram ID: <code>{message.from_user.id}</code>"
        )


@dp.message(Command("users", "contacts", "list"))
async def cmd_users(message: Message) -> None:
    """Показывает постраничный список всех игроков, которые когда-либо писали боту."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    text, kb = build_users_page(1)
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("users_page:"))
async def cb_users_page(callback: CallbackQuery) -> None:
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    page_str = (callback.data or "").split(":", maxsplit=1)[1]
    page = int(page_str) if page_str.isdigit() else 1
    text, kb = build_users_page(page)
    if callback.message:
        try:
            await callback.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
    await callback.answer()


@dp.message(Command("find", "search"))
async def cmd_find(message: Message) -> None:
    """Ищет игрока по имени, @username, лорному нику или ID."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer(
            "🔎 Введите запрос после команды, например:\n"
            "<code>/find Артур</code> или <code>/find @username</code>"
        )
        return

    query = parts[1].strip()
    matches = search_users(query)
    if not matches:
        await message.answer(
            f"Никого не найдено по запросу <b>{html.escape(query)}</b>.\n"
            "Попробуйте <code>/users</code> или найдите старое сообщение через поиск Telegram и нажмите «💬 Писать этому игроку»."
        )
        return

    shown = matches[:15]
    rows = [
        [
            InlineKeyboardButton(
                text=format_user_button_title(u),
                callback_data=f"chat:{u['user_id']}",
            )
        ]
        for u in shown
    ]
    extra = f" (показаны первые 15 из {len(matches)})" if len(matches) > 15 else ""
    await message.answer(
        f"🔎 <b>Результаты поиска по «{html.escape(query)}»{extra}:</b>\n"
        "Нажмите на нужного игрока, чтобы начать диалог.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@dp.message(Command("nick", "note"))
async def cmd_nick(message: Message) -> None:
    """Задает лорный ник / заметку игроку: /nick ID Ник или Reply + /nick Ник."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    raw_arg = (message.text or "").split(maxsplit=1)
    arg_text = raw_arg[1].strip() if len(raw_arg) > 1 else ""

    target_user_id: int | None = None
    note_text: str | None = None

    if message.reply_to_message:
        replied = message.reply_to_message
        target_user_id = (
            extract_user_id_from_text(replied.text)
            or extract_user_id_from_text(replied.caption)
            or get_user_id_by_admin_msg(replied.message_id)
        )
        note_text = arg_text
    else:
        parts = arg_text.split(maxsplit=1)
        if not parts:
            await message.answer(
                "🏷 Формат:\n"
                "• <code>/nick ID_или_@username Лорный ник</code>\n"
                "• Или ответьте (Reply) на сообщение игрока: <code>/nick Лорный ник</code>"
            )
            return
        ident = parts[0]
        note_text = parts[1] if len(parts) > 1 else ""
        if ident.isdigit():
            target_user_id = int(ident)
        else:
            found = find_user_by_username_exact(ident)
            if found:
                target_user_id = found["user_id"]

    if not target_user_id:
        await message.answer(
            "⚠️ Не удалось найти игрока. Укажите цифровой ID, известный @username или сделайте Reply на его сообщение."
        )
        return

    set_user_note(target_user_id, note_text)
    if note_text and note_text.strip():
        await message.answer(
            f"🏷 Заметка сохранена: {get_user_label(target_user_id)} (#id{target_user_id})"
        )
    else:
        await message.answer(
            f"🏷 Заметка удалена у игрока {get_user_label(target_user_id)} (#id{target_user_id})"
        )


@dp.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    """Отправляет админу JSON-файл со всей базой игроков (на случай переезда или перезапуска хостинга)."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    users = get_all_users()
    data = export_users_json()
    doc = BufferedInputFile(data, filename="contacts_backup.json")
    await message.answer_document(
        document=doc,
        caption=(
            f"💾 <b>Резервная копия контактов</b> (игроков: {len(users)}).\n"
            "Сохраните это сообщение. Если база когда-нибудь сбросится на бесплатном хостинге, "
            "просто перешлите этот файл обратно боту — все контакты и лорные ники восстановятся."
        ),
    )


@dp.message(Command("chat"))
async def cmd_chat(message: Message) -> None:
    """Открывает прямой диалог с игроком по ID, @username, имени или лорному нику."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        active_id = get_active_chat()
        if active_id:
            await message.answer(
                f"🟢 Активный диалог: {get_user_label(active_id)} (#id{active_id})\n"
                "Чтобы выйти, нажмите кнопку ниже или введите /stopchat.",
                reply_markup=get_active_chat_keyboard(),
            )
        else:
            await message.answer(
                "⚠️ Используйте: <code>/chat ID</code>, <code>/chat @username</code> или <code>/chat имя</code>.\n"
                "Также можно открыть список всех игроков командой <code>/users</code>."
            )
        return

    query = parts[1].strip()
    target_user_id: int | None = None

    if query.isdigit():
        target_user_id = int(query)
    else:
        exact = find_user_by_username_exact(query)
        if exact:
            target_user_id = exact["user_id"]
        else:
            matches = search_users(query)
            if len(matches) == 1:
                target_user_id = matches[0]["user_id"]
            elif len(matches) > 1:
                rows = [
                    [
                        InlineKeyboardButton(
                            text=format_user_button_title(u),
                            callback_data=f"chat:{u['user_id']}",
                        )
                    ]
                    for u in matches[:15]
                ]
                await message.answer(
                    f"🔎 Найдено несколько игроков по запросу «{html.escape(query)}». Выберите нужного:",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
                )
                return

    if not target_user_id:
        await message.answer(
            f"⚠️ Игрок «{html.escape(query)}» не найден в базе.\n"
            "Если знаете его цифровой ID, введите <code>/chat 123456789</code> "
            "или откройте <code>/users</code>."
        )
        return

    set_active_chat(target_user_id)
    await message.answer(
        f"💬 <b>Открыт диалог с игроком:</b> {get_user_label(target_user_id)} (#id{target_user_id})\n"
        "Теперь все ваши сообщения (текст, фото, голосовые, стикеры) будут уходить ему напрямую.\n"
        "Чтобы переключиться, ответьте (Reply) на сообщение другого игрока или нажмите кнопку ниже.",
        reply_markup=get_active_chat_keyboard(),
    )


@dp.message(Command("stopchat"))
async def cmd_stopchat(message: Message) -> None:
    """Выходит из режима активного диалога."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    set_active_chat(None)
    await message.answer(
        "✖️ Активный диалог закрыт. Чтобы выбрать игрока, используйте /users, /find или Reply."
    )


@dp.callback_query(F.data.startswith("chat:"))
async def cb_select_chat(callback: CallbackQuery) -> None:
    """Выбирает игрока для прямого диалога по нажатию кнопки."""
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    user_id_str = (callback.data or "").split(":", maxsplit=1)[1]
    if not user_id_str.isdigit():
        await callback.answer("Некорректный ID.", show_alert=True)
        return

    target_user_id = int(user_id_str)
    set_active_chat(target_user_id)

    if callback.message:
        await callback.message.answer(
            f"💬 <b>Открыт диалог с:</b> {get_user_label(target_user_id)} (#id{target_user_id})\n"
            "Пишите сюда как в обычное ЛС — все сообщения пойдут этому игроку.",
            reply_markup=get_active_chat_keyboard(),
        )
    await callback.answer("Диалог выбран!")


@dp.callback_query(F.data == "stopchat")
async def cb_stop_chat(callback: CallbackQuery) -> None:
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    set_active_chat(None)
    if callback.message and callback.message.text:
        try:
            await callback.message.edit_text(
                "✖️ <b>Диалог закрыт.</b>",
                reply_markup=None,
            )
        except TelegramBadRequest:
            pass
    await callback.answer("Вы вышли из диалога.")


@dp.callback_query(F.data.startswith("del:"))
async def cb_delete_sent_message(callback: CallbackQuery, bot: Bot) -> None:
    """Удаляет ранее отправленное сообщение в чате у получателя."""
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await callback.answer("Не удалось распознать сообщение.", show_alert=True)
        return

    target_user_id = int(parts[1])
    user_message_id = int(parts[2])

    try:
        await bot.delete_message(chat_id=target_user_id, message_id=user_message_id)
        mark_sent_message_deleted(target_user_id, user_message_id)
        if callback.message:
            await callback.message.edit_text(
                f"🗑 <b>Сообщение удалено у получателя</b> → {get_user_label(target_user_id)} (#id{target_user_id})",
                reply_markup=None,
            )
        await callback.answer("Удалено у получателя!")
    except TelegramBadRequest as e:
        err_text = str(e).lower()
        if "message to delete not found" in err_text:
            mark_sent_message_deleted(target_user_id, user_message_id)
            if callback.message:
                await callback.message.edit_text(
                    f"🗑 <b>Сообщение уже удалено</b> → {get_user_label(target_user_id)} (#id{target_user_id})",
                    reply_markup=None,
                )
            await callback.answer("Сообщение уже было удалено.")
        else:
            await callback.answer(
                "Telegram не позволил удалить сообщение (обычно лимит — 48 часов).",
                show_alert=True,
            )
    except Exception as e:
        logger.error("Ошибка при удалении сообщения %s у %s: %s", user_message_id, target_user_id, e)
        await callback.answer("Не удалось удалить сообщение.", show_alert=True)


@dp.message(Command("del"))
async def cmd_delete_by_reply(message: Message, bot: Bot) -> None:
    """Удаляет отправленное игроку сообщение по Reply командой /del."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    if not message.reply_to_message:
        await message.answer(
            "ℹ️ Сделайте <b>Reply</b> на ваше отправленное сообщение (или на карточку «✅ Отправлено») и введите <code>/del</code>."
        )
        return

    record = find_sent_message_by_any_admin_id(message.reply_to_message.message_id)
    if not record:
        await message.answer(
            "⚠️ Не найдено в базе (возможно, сервер перезапускался). Используйте кнопку «🗑 Удалить у получателя» под сообщением."
        )
        return

    target_user_id, user_message_id, control_msg_id, is_deleted = record
    if is_deleted:
        await message.answer("🗑 Это сообщение уже удалено.")
        return

    try:
        await bot.delete_message(chat_id=target_user_id, message_id=user_message_id)
        mark_sent_message_deleted(target_user_id, user_message_id)
        if control_msg_id:
            try:
                await bot.edit_message_text(
                    chat_id=ADMIN_ID,
                    message_id=control_msg_id,
                    text=f"🗑 <b>Сообщение удалено у получателя</b> → {get_user_label(target_user_id)} (#id{target_user_id})",
                    reply_markup=None,
                )
            except TelegramBadRequest:
                pass
        await message.answer("🗑 Сообщение удалено у получателя.")
    except TelegramBadRequest:
        await message.answer(
            "⚠️ Не удалось удалить (возможно, прошло более 48 часов или сообщение уже удалено)."
        )


@dp.message(Command("reply"))
async def cmd_reply(message: Message, bot: Bot) -> None:
    """Отправляет текстовое сообщение игроку по ID или @username: /reply 123456789 Текст."""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await message.answer(
            "⚠️ Используйте формат:\n<code>/reply ID_или_@username Текст сообщения</code>"
        )
        return

    ident = parts[1].strip()
    reply_text = parts[2]
    target_user_id: int | None = None

    if ident.isdigit():
        target_user_id = int(ident)
    else:
        found = find_user_by_username_exact(ident)
        if found:
            target_user_id = found["user_id"]

    if not target_user_id:
        await message.answer(
            f"⚠️ Игрок «{html.escape(ident)}» не найден. Укажите цифровой ID или найдите его через /find."
        )
        return

    try:
        sent = await bot.send_message(
            chat_id=target_user_id,
            text=html.escape(reply_text),
        )
        control_msg = await message.answer(
            f"✅ Отправлено → {get_user_label(target_user_id)} (#id{target_user_id})",
            reply_markup=get_sent_control_keyboard(target_user_id, sent.message_id),
        )
        save_message_link(control_msg.message_id, target_user_id)
        save_sent_message(
            admin_message_id=message.message_id,
            control_message_id=control_msg.message_id,
            user_id=target_user_id,
            user_message_id=sent.message_id,
        )
    except TelegramForbiddenError:
        await message.answer(
            f"❌ Игрок {get_user_label(target_user_id)} заблокировал бота."
        )
    except Exception as e:
        logger.error("Ошибка при отправке ответа игроку %s: %s", target_user_id, e)
        await message.answer(
            f"❌ Не удалось отправить сообщение игроку <code>{target_user_id}</code>."
        )


@dp.message(F.from_user.id == ADMIN_ID, F.document)
async def handle_admin_document(message: Message, bot: Bot) -> None:
    """Автоматически восстанавливает базу контактов, если админ прислал contacts_backup.json, иначе пересылает документ игроку."""
    doc = message.document
    fname = (doc.file_name or "").lower() if doc else ""
    caption = (message.caption or "").strip().lower()

    if doc and (fname == "contacts_backup.json" or (fname.endswith(".json") and caption.startswith("/restore"))):
        try:
            buf = io.BytesIO()
            await bot.download(doc, destination=buf)
            restored = import_users_json(buf.getvalue())
            await message.answer(
                f"✅ <b>База контактов восстановлена!</b> Загружено игроков: <b>{restored}</b>.\n"
                "Откройте <code>/users</code> или <code>/find</code>."
            )
        except Exception as e:
            logger.error("Ошибка при восстановлении бэкапа: %s", e)
            await message.answer(
                f"❌ Не удалось прочитать файл бэкапа: <code>{html.escape(str(e))}</code>"
            )
        return

    # Обычный документ — отправляем игроку через общий обработчик
    await handle_admin_message(message, bot)


@dp.message(F.from_user.id == ADMIN_ID)
async def handle_admin_message(message: Message, bot: Bot) -> None:
    """Пересылает ответ администратора игроку (через Reply или активный диалог) как обычное ЛС."""
    target_user_id: int | None = None

    if message.reply_to_message:
        replied = message.reply_to_message
        target_user_id = (
            extract_user_id_from_text(replied.text)
            or extract_user_id_from_text(replied.caption)
            or get_user_id_by_admin_msg(replied.message_id)
        )
        if not target_user_id:
            await message.answer(
                "⚠️ Не удалось определить получателя по этому сообщению. "
                "Отвечайте (Reply) на карточку игрока или выберите его через /users или /find."
            )
            return
    else:
        target_user_id = get_active_chat()
        if not target_user_id:
            await message.answer(
                "ℹ️ Чтобы написать игроку, откройте <code>/users</code>, найдите его через "
                "<code>/find</code>, нажмите <b>«💬 Писать этому игроку»</b> или сделайте <b>Reply</b>."
            )
            return

    try:
        # copy_message отправляет текст и любые медиа с сохранением форматирования,
        # без плашки «Переслано от» и без служебных заголовков — как обычное ЛС.
        sent = await bot.copy_message(
            chat_id=target_user_id,
            from_chat_id=message.chat.id,
            message_id=message.message_id,
        )
        control_msg = await message.answer(
            f"✅ Отправлено → {get_user_label(target_user_id)} (#id{target_user_id})",
            reply_markup=get_sent_control_keyboard(target_user_id, sent.message_id),
        )
        save_message_link(control_msg.message_id, target_user_id)
        save_sent_message(
            admin_message_id=message.message_id,
            control_message_id=control_msg.message_id,
            user_id=target_user_id,
            user_message_id=sent.message_id,
        )
    except TelegramForbiddenError:
        await message.answer(
            f"❌ Не удалось доставить: игрок {get_user_label(target_user_id)} заблокировал бота."
        )
    except Exception as e:
        logger.error("Ошибка при доставке ответа игроку %s: %s", target_user_id, e)
        await message.answer(
            f"❌ Ошибка при отправке: <code>{html.escape(str(e))}</code>"
        )


@dp.message()
async def handle_user_message(message: Message, bot: Bot) -> None:
    """Принимает любое сообщение от игрока и доставляет администратору в ЛС."""
    if not message.from_user:
        return

    if ADMIN_ID == 0:
        await message.answer(
            "⚙️ Бот ещё не настроен. Если вы администратор, укажите "
            f"<code>ADMIN_ID={message.from_user.id}</code> в переменных окружения."
        )
        return

    user = message.from_user
    save_user(user.id, user.full_name or "Без имени", user.username)

    header = format_sender_header(message)
    keyboard = get_incoming_keyboard(user.id)

    try:
        if message.text:
            card_text = f"{header}\n\n{html.escape(message.text)}"
            sent_msg = await bot.send_message(
                chat_id=ADMIN_ID,
                text=card_text,
                reply_markup=keyboard,
            )
            save_message_link(sent_msg.message_id, user.id)
        else:
            caption_content = (
                f"\n\n{html.escape(message.caption)}" if message.caption else ""
            )
            info_msg = await bot.send_message(
                chat_id=ADMIN_ID,
                text=f"{header}{caption_content}",
                reply_markup=keyboard,
            )
            save_message_link(info_msg.message_id, user.id)

            copied_msg = await bot.copy_message(
                chat_id=ADMIN_ID,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            save_message_link(copied_msg.message_id, user.id)

        if NOTIFY_USER_ON_SEND:
            await message.answer("✓ Доставлено.")
    except Exception as e:
        logger.error("Ошибка при пересылке сообщения администратору: %s", e)
        await message.answer("⚠️ Не удалось отправить сообщение. Попробуйте позже.")


# =====================================================================
# HTTP HEALTH-CHECK ДЛЯ БЕСПЛАТНОГО ХОСТИНГА 24/7 (RENDER + ПИНГЕР)
# =====================================================================
async def health_check(request: web.Request) -> web.Response:
    """Веб-эндпоинт для Render и UptimeRobot/cron-job.org."""
    return web.Response(text="Lore DM Bot is running 24/7!")


async def start_health_server() -> web.AppRunner | None:
    """Запускает фоновый HTTP-сервер, если задана переменная окружения PORT."""
    port_str = os.getenv("PORT")
    if not port_str:
        return None

    app = web.Application()
    # В aiohttp add_get автоматически поддерживает и GET, и HEAD (для UptimeRobot/cron-job.org)
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=int(port_str))
    await site.start()
    logger.info("HTTP health-check сервер запущен на порту %s", port_str)
    return runner


async def main() -> None:
    init_db()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    runner = await start_health_server()
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        logger.info("Лорный ЛС-бот запущен в режиме long-polling...")
        await dp.start_polling(bot)
    finally:
        if runner:
            await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())