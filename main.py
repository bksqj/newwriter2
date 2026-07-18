import asyncio
import datetime
import logging
import re
import time

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from google.genai.errors import ClientError
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.functions.channels import JoinChannelRequest, LeaveChannelRequest

import channels_db as db
from card import generate_card
from config import ADMIN_ID, API_HASH, API_ID, ALBUM_COLLECT_DELAY, BOT_TOKEN, TARGET_CHANNEL_ID
from rewriter import rewrite_text

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("news-rewriter-bot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Юзербот-клиент: только он умеет читать сообщения из чужих каналов,
# в которые обычного бота не добавляли админом.
tclient = TelegramClient("userbot", API_ID, API_HASH)

# Буфер для сборки альбомов (Telethon присылает каждое фото альбома
# отдельным событием NewMessage с одинаковым grouped_id).
_album_buffers: dict[tuple[str, int], list] = {}

# Лимиты Telegram: подпись к фото — 1024 символа, обычное сообщение — 4096.
TELEGRAM_CAPTION_LIMIT = 1024
TELEGRAM_MESSAGE_LIMIT = 4096

CHANNEL_FOOTER = f"\n\nПодписывайтесь: {TARGET_CHANNEL_ID}"
TARGET_CHANNEL_USERNAME = (
    TARGET_CHANNEL_ID.lstrip("@") if TARGET_CHANNEL_ID.startswith("@") else None
)

# Дедупликация: если несколько каналов пишут об одном и том же событии почти
# одновременно, публикуем только первый пост. Сравниваем по пересечению слов
# (Jaccard) в скользящем окне последних постов — простая эвристика без ML,
# но лучше держит похожие по смыслу, но по-разному сформулированные тексты,
# чем посимвольное сравнение.
DEDUP_WINDOW_SECONDS = 3 * 60 * 60  # 3 часа
DEDUP_SIMILARITY_THRESHOLD = 0.35
_recent_texts: list[tuple[float, set[str]]] = []


def _word_set(text: str) -> set[str]:
    words = re.findall(r"[а-яa-zё0-9]+", text.lower())
    return set(words)


def _is_duplicate(text: str) -> bool:
    now = time.time()
    _recent_texts[:] = [
        (ts, words) for ts, words in _recent_texts if now - ts < DEDUP_WINDOW_SECONDS
    ]
    current = _word_set(text)
    for _, prev in _recent_texts:
        if not current or not prev:
            continue
        similarity = len(current & prev) / len(current | prev)
        if similarity >= DEDUP_SIMILARITY_THRESHOLD:
            return True
    _recent_texts.append((now, current))
    return False


# Фильтр рекламы: по закону в РФ рекламные посты обязаны маркироваться
# (erid, "реклама" и т.п.), плюс у рекламных постов почти всегда есть
# кнопка-ссылка под сообщением — обычные новости так не оформляют.
_AD_PATTERNS = [
    re.compile(r"\berid\b", re.IGNORECASE),
    re.compile(r"\bреклама\b", re.IGNORECASE),
    re.compile(r"на правах рекламы", re.IGNORECASE),
    re.compile(r"партн[её]рский материал", re.IGNORECASE),
    re.compile(r"\bпромокод\b", re.IGNORECASE),
]


def _looks_like_ad(messages: list, text: str) -> bool:
    if any(getattr(m, "buttons", None) for m in messages):
        return True
    return any(pattern.search(text) for pattern in _AD_PATTERNS)


async def _with_retry(func, *args, retries=3, retryable=(TelegramNetworkError, TelegramServerError), **kwargs):
    for attempt in range(1, retries + 1):
        try:
            return await func(*args, **kwargs)
        except TelegramRetryAfter as e:
            wait = e.retry_after + 1
            log.warning("Flood control от Telegram, жду %s сек (попытка %s/%s)", wait, attempt, retries)
            await asyncio.sleep(wait)
        except FloodWaitError as e:
            wait = e.seconds + 1
            log.warning("Flood wait от Telegram (Telethon), жду %s сек (попытка %s/%s)", wait, attempt, retries)
            await asyncio.sleep(wait)
        except retryable as e:
            if attempt == retries:
                raise
            wait = 2**attempt
            log.warning("Временная ошибка (%s), повтор через %s сек (попытка %s/%s)", e, wait, attempt, retries)
            await asyncio.sleep(wait)
    return await func(*args, **kwargs)


def _split_text(text: str, limit: int) -> list[str]:
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = text.rfind(" ", 0, limit)
        if cut == -1:
            cut = limit
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


def _normalize_username(raw: str) -> str:
    raw = raw.strip()
    raw = re.sub(r"^(https?://)?t\.me/", "", raw, flags=re.IGNORECASE)
    return raw.lstrip("@").lower()


# ---------- Админ-команды бота ----------


def _is_admin(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id == ADMIN_ID


class AdminStates(StatesGroup):
    waiting_channel = State()


_HELP_TEXT = (
    "Бот парсит новости из отслеживаемых каналов, переписывает их через Gemini "
    "и публикует в целевой канал вместе с фото.\n\n"
    "/admin — админ-панель со всеми функциями\n\n"
    "Команды по отдельности:\n"
    "/add_channel @username — добавить канал-источник\n"
    "/remove_channel @username — убрать канал-источник\n"
    "/list_channels — список отслеживаемых каналов\n"
    "/stats — статистика по опубликованным постам\n"
    "/pause, /resume — приостановить/возобновить публикацию\n"
    "/help — эта справка"
)


@dp.message(Command("start", "help"))
async def cmd_start(message: Message):
    if not _is_admin(message):
        return
    await message.answer(_HELP_TEXT)


# ---- Общие хелперы (используются и обычными командами, и /admin) ----


async def _add_channel(username: str) -> str:
    try:
        entity = await tclient.get_entity(username)
        await _with_retry(tclient, JoinChannelRequest(entity))
    except Exception as e:
        return f"Не удалось найти/вступить в канал @{username}: {e}"

    added = await db.add_channel(username)
    if added:
        return f"Канал @{username} добавлен в отслеживание."
    return f"Канал @{username} уже отслеживается."


async def _remove_channel_and_leave(username: str) -> bool:
    removed = await db.remove_channel(username)
    if not removed:
        return False
    try:
        entity = await tclient.get_entity(username)
        await _with_retry(tclient, LeaveChannelRequest(entity))
    except Exception:
        log.exception("Не удалось выйти из канала @%s", username)
    return True


def _channels_keyboard(channels: list[str]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=f"❌ @{c}", callback_data=f"remove_channel:{c}")]
        for c in channels
    ]
    buttons.append([InlineKeyboardButton(text="➕ Добавить канал", callback_data="admin:add_channel")])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:menu")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _stats_text() -> str:
    rows = await db.count_by_channel()
    if not rows:
        return "Пока ничего не опубликовано."
    total = sum(count for _, count in rows)
    lines = [f"@{channel}: {count}" for channel, count in rows]
    return f"Всего опубликовано постов: {total}\n\n" + "\n".join(lines)


async def _quota_text() -> str:
    today = datetime.date.today().isoformat()
    usage = await db.get_gemini_usage(today)
    paused = await db.is_paused()
    text = f"Запросов к Gemini сегодня: {usage}"
    text += "\nТочный дневной лимит зависит от модели и меняется без предупреждения — надёжнее ориентироваться на реальные 429-ошибки, чем на цифру заранее."
    if paused:
        text += "\n\n⏸️ Сейчас на паузе (возможно, из-за исчерпанной квоты)."
    return text


_BACK_KEYBOARD = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:menu")]]
)


# ---- Отдельные команды (для тех, кто предпочитает текстом) ----


@dp.message(Command("pause"))
async def cmd_pause(message: Message):
    if not _is_admin(message):
        return
    await db.set_paused(True)
    await message.answer("Публикация приостановлена. Новые посты будут пропускаться. /resume — включить обратно.")


@dp.message(Command("resume"))
async def cmd_resume(message: Message):
    if not _is_admin(message):
        return
    await db.set_paused(False)
    await message.answer("Публикация возобновлена.")


@dp.message(Command("add_channel"))
async def cmd_add_channel(message: Message):
    if not _is_admin(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /add_channel @username")
        return
    username = _normalize_username(parts[1])
    await message.answer(await _add_channel(username))


@dp.message(Command("remove_channel"))
async def cmd_remove_channel(message: Message):
    if not _is_admin(message):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.answer("Использование: /remove_channel @username")
        return
    username = _normalize_username(parts[1])
    removed = await _remove_channel_and_leave(username)
    if removed:
        await message.answer(f"Канал @{username} убран из отслеживания.")
    else:
        await message.answer(f"Канал @{username} не найден в списке.")


@dp.message(Command("list_channels"))
async def cmd_list_channels(message: Message):
    if not _is_admin(message):
        return
    channels = await db.list_channels()
    if not channels:
        await message.answer("Список пуст. Добавь канал через /add_channel @username")
        return
    await message.answer("Отслеживаемые каналы (нажми, чтобы убрать):", reply_markup=_channels_keyboard(channels))


@dp.callback_query(F.data.startswith("remove_channel:"))
async def on_remove_channel_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    username = callback.data.split(":", 1)[1]
    removed = await _remove_channel_and_leave(username)

    channels = await db.list_channels()
    if channels:
        await callback.message.edit_text(
            "Отслеживаемые каналы (нажми, чтобы убрать):", reply_markup=_channels_keyboard(channels)
        )
    else:
        await callback.message.edit_text("Список пуст. Добавь канал через /add_channel @username", reply_markup=_BACK_KEYBOARD)

    await callback.answer(f"Канал @{username} удалён" if removed else "Уже удалён")


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not _is_admin(message):
        return
    await message.answer(await _stats_text())


# ---- Единая админ-панель /admin ----


async def _admin_main_menu() -> tuple[str, InlineKeyboardMarkup]:
    paused = await db.is_paused()
    channels = await db.list_channels()
    pause_button = (
        InlineKeyboardButton(text="▶️ Возобновить публикацию", callback_data="admin:resume")
        if paused
        else InlineKeyboardButton(text="⏸️ Приостановить публикацию", callback_data="admin:pause")
    )
    text = (
        "🛠 Админ-панель\n\n"
        f"Статус: {'⏸️ на паузе' if paused else '▶️ работает'}\n"
        f"Каналов в отслеживании: {len(channels)}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Каналы", callback_data="admin:channels")],
            [InlineKeyboardButton(text="➕ Добавить канал", callback_data="admin:add_channel")],
            [InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats")],
            [InlineKeyboardButton(text="📈 Квота Gemini", callback_data="admin:quota")],
            [pause_button],
        ]
    )
    return text, kb


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext):
    if not _is_admin(message):
        return
    await state.clear()
    text, kb = await _admin_main_menu()
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data == "admin:menu")
async def admin_menu_callback(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    await state.clear()
    text, kb = await _admin_main_menu()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data == "admin:pause")
async def admin_pause_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    await db.set_paused(True)
    text, kb = await _admin_main_menu()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Публикация приостановлена")


@dp.callback_query(F.data == "admin:resume")
async def admin_resume_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    await db.set_paused(False)
    text, kb = await _admin_main_menu()
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer("Публикация возобновлена")


@dp.callback_query(F.data == "admin:channels")
async def admin_channels_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    channels = await db.list_channels()
    if not channels:
        await callback.message.edit_text(
            "Список пуст. Нажми «➕ Добавить канал».",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Добавить канал", callback_data="admin:add_channel")],
                    [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin:menu")],
                ]
            ),
        )
        await callback.answer()
        return
    await callback.message.edit_text(
        "Отслеживаемые каналы (нажми, чтобы убрать):", reply_markup=_channels_keyboard(channels)
    )
    await callback.answer()


@dp.callback_query(F.data == "admin:stats")
async def admin_stats_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    await callback.message.edit_text(await _stats_text(), reply_markup=_BACK_KEYBOARD)
    await callback.answer()


@dp.callback_query(F.data == "admin:quota")
async def admin_quota_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    await callback.message.edit_text(await _quota_text(), reply_markup=_BACK_KEYBOARD)
    await callback.answer()


@dp.callback_query(F.data == "admin:add_channel")
async def admin_add_channel_callback(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недоступно", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_channel)
    await callback.message.edit_text(
        "Пришли @username канала, который нужно добавить.", reply_markup=_BACK_KEYBOARD
    )
    await callback.answer()


@dp.message(AdminStates.waiting_channel)
async def admin_add_channel_input(message: Message, state: FSMContext):
    if not _is_admin(message):
        return
    username = _normalize_username(message.text)
    await state.clear()
    result = await _add_channel(username)
    text, kb = await _admin_main_menu()
    await message.answer(result)
    await message.answer(text, reply_markup=kb)


# ---------- Обработка новых постов из отслеживаемых каналов ----------


async def _notify_admin(text: str) -> None:
    try:
        await bot.send_message(ADMIN_ID, text)
    except Exception:
        log.exception("Не удалось отправить уведомление админу")


async def _publish(text: str, media: list[tuple[str, bytes]]) -> int:
    if not media:
        sent_id = None
        for chunk in _split_text(text, TELEGRAM_MESSAGE_LIMIT):
            msg = await _with_retry(bot.send_message, TARGET_CHANNEL_ID, chunk)
            sent_id = sent_id or msg.message_id
        return sent_id

    # Если текст не влезает в подпись, публикуем медиа без подписи,
    # а весь текст отправляем следующим сообщением — чтобы ничего не терять.
    caption = text if len(text) <= TELEGRAM_CAPTION_LIMIT else None

    if len(media) == 1:
        kind, data = media[0]
        if kind == "video":
            msg = await _with_retry(
                bot.send_video,
                TARGET_CHANNEL_ID,
                video=BufferedInputFile(data, filename="video.mp4"),
                caption=caption,
            )
        else:
            msg = await _with_retry(
                bot.send_photo,
                TARGET_CHANNEL_ID,
                photo=BufferedInputFile(data, filename="photo.jpg"),
                caption=caption,
            )
        sent_id = msg.message_id
    else:
        group = []
        for i, (kind, data) in enumerate(media):
            item_caption = caption if i == 0 else None
            if kind == "video":
                group.append(
                    InputMediaVideo(
                        media=BufferedInputFile(data, filename=f"video_{i}.mp4"),
                        caption=item_caption,
                    )
                )
            else:
                group.append(
                    InputMediaPhoto(
                        media=BufferedInputFile(data, filename=f"photo_{i}.jpg"),
                        caption=item_caption,
                    )
                )
        sent_messages = await _with_retry(bot.send_media_group, TARGET_CHANNEL_ID, media=group)
        sent_id = sent_messages[0].message_id

    if caption is None:
        for chunk in _split_text(text, TELEGRAM_MESSAGE_LIMIT):
            await _with_retry(bot.send_message, TARGET_CHANNEL_ID, chunk)

    return sent_id


async def _process_messages(channel_username: str, post_key: str, messages: list) -> None:
    if await db.is_processed(channel_username, post_key):
        return

    if await db.is_paused():
        await db.mark_processed(channel_username, post_key)
        return

    text = next((m.text for m in messages if m.text), "") or ""
    media: list[tuple[str, bytes]] = []
    for m in messages:
        if m.photo:
            data = await tclient.download_media(m, file=bytes)
            if data:
                media.append(("photo", data))
        elif m.video:
            data = await tclient.download_media(m, file=bytes)
            if data:
                media.append(("video", data))

    if not text and not media:
        return

    if _looks_like_ad(messages, text):
        await db.mark_processed(channel_username, post_key)
        log.info("Пропущен рекламный пост %s/%s", channel_username, post_key)
        return

    if text and _is_duplicate(text):
        await db.mark_processed(channel_username, post_key)
        log.info("Пропущен дубликат поста %s/%s (похоже на недавний)", channel_username, post_key)
        return

    try:
        if text:
            rewritten, tag = await _with_retry(rewrite_text, text, retries=2, retryable=(Exception,))
            await db.increment_gemini_usage(datetime.date.today().isoformat())
        else:
            rewritten, tag = "(новость без текста)", None
    except ClientError as e:
        if e.code == 429:
            log.warning("Квота Gemini исчерпана на посте %s/%s: %s", channel_username, post_key, e)
            was_already_paused = await db.is_paused()
            await db.set_paused(True)
            if not was_already_paused:
                await _notify_admin(
                    "⛔ Квота Gemini исчерпана (429 RESOURCE_EXHAUSTED) — публикация "
                    "автоматически приостановлена, чтобы не спамить ошибками.\n"
                    "Квота обычно сбрасывается раз в сутки. Возобнови через /admin → "
                    "«▶️ Возобновить публикацию», когда она восстановится, "
                    "либо смени модель/ключ в .env."
                )
        else:
            log.exception("Ошибка рерайта поста %s/%s", channel_username, post_key)
            await _notify_admin(f"Ошибка рерайта поста {channel_username}/{post_key}: {e}")
        return
    except Exception as e:
        log.exception("Ошибка рерайта поста %s/%s", channel_username, post_key)
        await _notify_admin(f"Ошибка рерайта поста {channel_username}/{post_key}: {e}")
        return

    if not media and text:
        try:
            footer_tag = f"@{TARGET_CHANNEL_USERNAME}" if TARGET_CHANNEL_USERNAME else ""
            card_bytes = generate_card(rewritten, footer=footer_tag)
            media.append(("photo", card_bytes))
        except Exception:
            log.exception("Не удалось сгенерировать карточку для %s/%s", channel_username, post_key)

    if tag:
        rewritten += f"\n\n#{tag}"

    rewritten += CHANNEL_FOOTER

    try:
        published_id = await _publish(rewritten, media)
    except Exception as e:
        log.exception("Ошибка публикации поста %s/%s", channel_username, post_key)
        await _notify_admin(f"Ошибка публикации поста {channel_username}/{post_key}: {e}")
        return

    await db.mark_processed(channel_username, post_key)
    log.info("Опубликован пост %s/%s", channel_username, post_key)

    source_link = f"https://t.me/{channel_username}/{messages[0].id}"
    lines = [f"Опубликован пост из @{channel_username}", f"Оригинал: {source_link}"]
    if TARGET_CHANNEL_USERNAME and published_id:
        lines.append(f"Публикация: https://t.me/{TARGET_CHANNEL_USERNAME}/{published_id}")
    await _notify_admin("\n".join(lines))


async def _flush_album(key: tuple[str, int], delay: float) -> None:
    await asyncio.sleep(delay)
    messages = _album_buffers.pop(key, [])
    if not messages:
        return
    channel_username, grouped_id = key
    await _process_messages(channel_username, str(grouped_id), messages)


@tclient.on(events.NewMessage())
async def on_new_message(event: events.NewMessage.Event) -> None:
    chat = await event.get_chat()
    username = getattr(chat, "username", None)
    if not username:
        return
    username = username.lower()

    tracked = await db.list_channels()
    if username not in tracked:
        return

    message = event.message

    if message.grouped_id:
        key = (username, message.grouped_id)
        is_new = key not in _album_buffers
        _album_buffers.setdefault(key, []).append(message)
        if is_new:
            asyncio.create_task(_flush_album(key, ALBUM_COLLECT_DELAY))
    else:
        asyncio.create_task(_process_messages(username, str(message.id), [message]))


# ---------- Точка входа ----------


async def main() -> None:
    await db.init_db()

    async with tclient:
        log.info("Telethon-клиент подключён")
        polling_task = asyncio.create_task(dp.start_polling(bot))
        telethon_task = asyncio.create_task(tclient.run_until_disconnected())

        # Если один из двух циклов завершился (например, aiogram поймал
        # SIGTERM и остановил polling) — второй нужно отменить вручную,
        # иначе процесс будет висеть, ожидая его завершения.
        done, pending = await asyncio.wait(
            {polling_task, telethon_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
