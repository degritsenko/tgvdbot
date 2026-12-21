import asyncio
import logging
import os
import sys
import threading
import time
from collections import defaultdict
from contextlib import nullcontext
from typing import Optional
from urllib.parse import urlparse

from telegram import Update
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

from . import config, downloader
from .utils import (
    SafeLogFormatter,
    UserFacingError,
    clean_downloads,
    extract_url,
    logger,
    monitor_storage,
    parse_platform,
    read_mp4_dimensions,
    video_duration,
)


log_handler = logging.StreamHandler(sys.stdout)
log_handler.setFormatter(SafeLogFormatter("%(asctime)s - %(levelname)s - %(message)s"))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[log_handler],
)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.INFO)
logging.getLogger("telegram.ext").setLevel(logging.INFO)
logging.getLogger("yt_dlp").setLevel(logging.ERROR)


DOWNLOAD_SEMAPHORE = asyncio.Semaphore(config.MAX_PARALLEL_DOWNLOADS)
YOUTUBE_SEMAPHORE = asyncio.Semaphore(1)
ACTIVE_USERS: set[int] = set()
LAST_REQUESTS: dict[int, list[float]] = defaultdict(list)


def is_allowed(user_id: int) -> tuple[bool, Optional[int]]:
    now = time.time()
    LAST_REQUESTS[user_id] = [t for t in LAST_REQUESTS[user_id] if now - t < config.RATE_LIMIT_WINDOW]

    if len(LAST_REQUESTS[user_id]) >= config.RATE_LIMIT_REQUESTS:
        wait = int(config.RATE_LIMIT_WINDOW - (now - LAST_REQUESTS[user_id][0]))
        return False, max(1, wait)

    LAST_REQUESTS[user_id].append(now)
    return True, None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    del context
    if not update.message:
        return

    await update.message.reply_text(
        "Пришли ссылку на YouTube (включая Shorts), X, Instagram, Threads или Facebook.\n"
        f"Видео больше {config.SIZE_LIMIT_TEXT} не поддерживаются."
    )


async def safe_edit_status(status_message, text: str):
    try:
        await status_message.edit_text(text)
    except Exception:
        logger.warning("Failed to edit status message")


def log_telegram_error(error: Exception):
    if isinstance(error, RetryAfter):
        logger.warning("Telegram rate limit; retry after %s seconds", error.retry_after)
    elif isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        cause = error.__cause__
        logger.warning(
            "Temporary Telegram network error: %s (cause=%s)",
            type(error).__name__,
            type(cause).__name__ if cause else "unavailable",
        )
    else:
        logger.error("Unexpected Telegram error", exc_info=(type(error), error, error.__traceback__))


async def on_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log_telegram_error(context.error)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    del context
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    url = extract_url(update.message.text or "")
    if url is None:
        return

    platform = parse_platform(url)
    if platform is None:
        return

    if config.ALLOWED_USER_IDS and (
        user_id not in config.ALLOWED_USER_IDS
        or update.effective_chat is None
        or update.effective_chat.type != "private"
    ):
        await update.message.reply_text("Доступ ограничен. Обратись к владельцу бота в личном чате.")
        return

    if user_id in ACTIVE_USERS:
        await update.message.reply_text("Твой предыдущий запрос ещё не завершён. Дождись ответа.")
        return

    allowed, wait = is_allowed(user_id)
    if not allowed:
        await update.message.reply_text(f"Подожди {wait} сек.")
        return

    if platform == "instagram" and urlparse(url).path.startswith("/reels/audio/"):
        await update.message.reply_text(
            "Это ссылка на аудиодорожку Instagram. Пришли ссылку на конкретный Reel: "
            "открой видео и выбери «Поделиться → Копировать ссылку»."
        )
        return

    ACTIVE_USERS.add(user_id)
    try:
        await process_download(update, url, user_id, platform)
    finally:
        ACTIVE_USERS.discard(user_id)


async def process_download(update, url, user_id, platform):
    status = None
    filepath: Optional[str] = None

    try:
        youtube = platform == "youtube"
        if DOWNLOAD_SEMAPHORE.locked() or (youtube and YOUTUBE_SEMAPHORE.locked()):
            status = await update.message.reply_text("В очереди на скачивание...")
        async with (YOUTUBE_SEMAPHORE if youtube else nullcontext()), DOWNLOAD_SEMAPHORE:
            if status is None:
                status = await update.message.reply_text("Загружаю...")
            else:
                await safe_edit_status(status, "Загружаю...")
            started = time.monotonic()
            filepath = await asyncio.to_thread(downloader.download_video, url, user_id, platform)
            elapsed = time.monotonic() - started

        await safe_edit_status(status, "Отправляю...")
        dimensions = await asyncio.to_thread(read_mp4_dimensions, filepath)
        video_options = {"supports_streaming": True}
        if dimensions:
            video_options.update(width=dimensions[0], height=dimensions[1])
        duration = await asyncio.to_thread(video_duration, filepath)
        logger.info("[user=%s] downloaded size_mib=%.2f resolution=%s duration_s=%s download_s=%.2f",
                    user_id, os.path.getsize(filepath) / 1024**2,
                    "%sx%s" % dimensions if dimensions else "unknown", duration, elapsed)
        send_started = time.monotonic()
        if config.TELEGRAM_API_URL:
            await update.message.reply_video(os.path.abspath(filepath), read_timeout=1800, **video_options)
        else:
            with open(filepath, "rb") as file_obj:
                await update.message.reply_video(file_obj, **video_options)
        logger.info("[user=%s] sent telegram_upload_s=%.2f", user_id, time.monotonic() - send_started)

    except UserFacingError as exc:
        logger.info("[user=%s] user-facing error: %s", user_id, exc)
        await safe_edit_status(status, str(exc))
    except (NetworkError, RetryAfter) as exc:
        log_telegram_error(exc)
        if status is None:
            return
        await safe_edit_status(
            status,
            "Telegram не смог обработать запрос. Попробуй позже."
            if isinstance(exc, BadRequest)
            else "Не удалось связаться с Telegram. Попробуй позже.",
        )
    except Exception:
        logger.exception("[user=%s] unexpected error", user_id)
        await safe_edit_status(status, "Не удалось скачать видео. Попробуй другую ссылку позже.")
    finally:
        if filepath and os.path.exists(filepath):
            os.remove(filepath)


def main():
    clean_downloads()
    logger.info("Bot started")

    builder = ApplicationBuilder().token(config.TELEGRAM_BOT_TOKEN).concurrent_updates(
        max(12, config.MAX_PARALLEL_DOWNLOADS * 2)
    )
    if config.TELEGRAM_API_URL:
        builder.base_url(f"{config.TELEGRAM_API_URL}/bot").base_file_url(
            f"{config.TELEGRAM_API_URL}/file/bot"
        ).local_mode(True)
    app = builder.build()
    app.add_error_handler(on_telegram_error)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    threading.Thread(target=monitor_storage, daemon=True, name="storage").start()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
