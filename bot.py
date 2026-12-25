"""Telegram bot for public TikTok and Instagram videos."""

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from getpass import getpass
import logging
import os
import re
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from telegram import InputFile, Message, ReplyParameters, Update
from telegram.error import BadRequest, InvalidToken, RetryAfter, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from links import extract_link
from media import MediaError, download

# Count the active job too. Only the first item uses disk, yt-dlp and FFmpeg.
QUEUE_LIMIT = 10

HELP = (
    "Пришли ссылку на публичное видео из TikTok или Instagram. "
    "Я отправлю ролик прямо сюда.\n\n"
    "В приложении выбери «Поделиться» → «Копировать ссылку». "
    "Присылай по одной ссылке в сообщении. Ждать между сообщениями не нужно. "
    f"В общей очереди до {QUEUE_LIMIT} роликов вместе с текущим. "
    "Посмотреть свои позиции — /queue.\n\n"
    "Принимаю ролики до 200 МБ. "
    "Если видео больше 49 МБ, сожму его и пришлю одним файлом.\n\n"
    "Скачивай только видео, на использование которых у тебя есть разрешение."
)


@dataclass
class Job:
    message: Message
    link: str
    position: int
    accepted: float = field(default_factory=time.monotonic)
    notified: asyncio.Event = field(default_factory=asyncio.Event)
    status: Message | None = None

    @property
    def reply_to(self) -> ReplyParameters:
        return ReplyParameters(self.message.message_id, allow_sending_without_reply=True)

    async def progress(self, text: str) -> None:
        if self.status:
            with suppress(TelegramError):
                await self.status.edit_text(text)

    async def fail(self, text: str) -> None:
        if self.status:
            try:
                await self.status.edit_text(text)
                return
            except TelegramError:
                pass
        with suppress(TelegramError):
            await self.message.reply_text(text, reply_parameters=self.reply_to)


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой Telegram ID — {update.effective_user.id}")


def queue_status(jobs: deque[Job], chat_id: int) -> str:
    if not jobs:
        return "Очередь пуста. Пришли ссылку на видео."
    positions = [str(i) for i, job in enumerate(jobs, 1) if job.message.chat_id == chat_id]
    summary = f"В работе и в очереди — {len(jobs)} из {QUEUE_LIMIT}."
    if not positions:
        return summary + " Твоих роликов в очереди нет."
    return summary + "\nТвои позиции — " + ", ".join(positions) + ". Первый ролик уже в работе."


async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message or not update.effective_user:
        return
    allowed = context.bot_data["allowed"]
    if allowed and update.effective_user.id not in allowed:
        await message.reply_text("Доступ ограничен владельцем бота. Узнать свой ID — /id.")
        return
    jobs = context.bot_data["jobs"]
    text = message.text or message.caption or ""
    cmd = text.strip().lower()
    if cmd == "/queue" or (cmd.startswith("/queue@") and cmd == f"/queue@{context.bot.username.lower()}"):
        await message.reply_text(queue_status(jobs, message.chat_id))
        return
    link = extract_link(text)
    if not link:
        await message.reply_text(HELP)
        return

    # Reserve the position before any I/O. A redelivered webhook must not
    # duplicate a queued message. Two separate messages may use the same URL.
    if any(j.message.chat_id == message.chat_id and j.message.message_id == message.message_id
           for j in jobs):
        return
    job = Job(message, link, len(jobs) + 1)
    if job.position > QUEUE_LIMIT:
        await message.reply_text(
            f"Очередь заполнена. Уже принято {QUEUE_LIMIT} роликов. "
            "Эта ссылка не добавлена. Пришли её после отправки одного из видео.",
            reply_parameters=job.reply_to,
        )
        return

    jobs.append(job)
    if job.position == 1:
        # Start on demand. The Render webhook replaces post_init.
        context.application.create_task(drain(jobs), name="video-queue")
    try:
        notice = ("Скачиваю видео…" if job.position == 1 else
                  f"Добавил в очередь. Позиция — {job.position} из {QUEUE_LIMIT}.")
        with suppress(TelegramError):
            job.status = await message.reply_text(notice, reply_parameters=job.reply_to)
    finally:
        # The download must not race or depend on a successful status message.
        job.notified.set()


async def drain(jobs: deque[Job]) -> None:
    # All admissions and removals run on one event loop. There is no await
    # between removing the last item and exiting, so at most one worker runs.
    while jobs:
        job = jobs[0]
        try:
            await job.notified.wait()
            await run_job(job)
        except Exception as error:
            # Even an error reporting the result must not strand later jobs.
            print(f"video_job failure={type(error).__name__}", flush=True)
            with suppress(Exception):
                await job.fail("Не удалось обработать этот ролик. Попробуй ещё раз позже.")
        finally:
            jobs.popleft()


async def run_job(job: Job) -> None:
    try:
        await process_video(job)
    except MediaError as error:
        await job.fail(str(error))
    except TimeoutError:
        await job.fail("Сайт слишком долго отвечает. Попробуй ещё раз позже.")
    except TelegramError:
        await job.fail("Не получилось отправить видео в Telegram. Попробуй ещё раз позже.")
    except OSError:
        await job.fail("Не получилось подготовить файл. Сообщи владельцу бота.")
    else:
        if job.status:
            with suppress(TelegramError):
                await job.status.delete()


async def upload(job: Job, path: Path, *, document: bool = False) -> None:
    # Retry a short explicit rate limit once. Never replay an ambiguous
    # network timeout, since Telegram may already have delivered the file.
    send = job.message.reply_document if document else job.message.reply_video
    options = {} if document else {"supports_streaming": True}
    for attempt in range(2):
        try:
            with path.open("rb") as video:
                await send(
                    InputFile(video, filename="video.mp4", read_file_handle=False),
                    reply_parameters=job.reply_to, write_timeout=120, read_timeout=60, **options,
                )
            return
        except RetryAfter as error:
            delay = error.retry_after
            if isinstance(delay, timedelta):
                delay = delay.total_seconds()
            if attempt or delay > 60:
                raise
            await asyncio.sleep(delay + 0.2)


async def process_video(job: Job) -> None:
    message, link = job.message, job.link
    # Telegram timestamps are in whole seconds. Use the monotonic clock for
    # local intervals so an OS clock adjustment cannot change the result.
    stage_start = time.monotonic()
    waited = stage_start - job.accepted
    timings = {
        "before_handler": max(0.0, time.time() - message.date.timestamp() - waited),
        "queue": waited,
    }

    def mark(stage):
        nonlocal stage_start
        now = time.monotonic()
        timings[stage] = now - stage_start
        stage_start = now

    if job.position > 1:
        await job.progress("Скачиваю видео…")
    mark("status")

    async def on_compress():
        mark("download")
        await job.progress("Сжимаю видео для Telegram… Это может занять несколько минут.")

    with TemporaryDirectory(prefix="video-bot-") as temp:
        path = await download(link, Path(temp), on_compress=on_compress)
        if "download" in timings:
            mark("compression")
            await job.progress("Видео сжато. Отправляю в Telegram…")
        else:
            mark("download")
        try:
            await upload(job, path)
            mark("send_video")
        except BadRequest:
            mark("rejected_video")
            # Telegram may accept an unusual MP4 codec only as a file.
            await upload(job, path, document=True)
            mark("send_document")
        # Only report successful deliveries, without URLs or user data.
        durations = " ".join(f"{key}={value:.1f}s" for key, value in timings.items())
        print(f"video_timing {durations} size_mb={path.stat().st_size/1_000_000:.1f}", flush=True)


async def ready(app: Application):
    print(f"Бот запущен. Открой https://t.me/{app.bot.username} и нажми «Старт».", flush=True)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    # Exception strings and updates may contain private links or a bot token.
    print(f"Ошибка обработки ({type(context.error).__name__}).", flush=True)


def build_app(token: str, allowed: set[int]) -> Application:
    app = Application.builder().token(token).concurrent_updates(8).post_init(ready).build()
    app.bot_data.update(jobs=deque(), allowed=allowed)
    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler("id", show_id, filters=private))
    app.add_handler(MessageHandler(private, handle))
    app.add_error_handler(on_error)
    return app


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token and not sys.stdin.isatty():
        raise SystemExit("Задай BOT_TOKEN в настройках хостинга.")
    if not token:
        token = getpass("Вставь токен от @BotFather и нажми Enter (ввод скрыт): ").strip()
    if not token:
        raise SystemExit("Токен не указан.")
    if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]+", token):
        raise SystemExit("Вставь только токен от @BotFather, без текста сообщения.")
    raw_ids = os.getenv("ALLOWED_USER_IDS", "").strip()
    try:
        allowed = {int(s) for s in raw_ids.split(",")} if raw_ids else set()
    except ValueError:
        raise SystemExit("Укажи числовые Telegram ID через запятую в ALLOWED_USER_IDS.") from None
    if not allowed:
        print("Доступ открыт всем в личных сообщениях. Ограничить его можно в .env.", flush=True)
    # Avoid logging Bot API request URLs containing the token.
    logging.disable(logging.CRITICAL)
    try:
        app = build_app(token, allowed)
        app.run_polling(allowed_updates=["message"], bootstrap_retries=0)
    except InvalidToken:
        raise SystemExit("Telegram отклонил токен. Проверь его в @BotFather.") from None
    except TelegramError:
        raise SystemExit("Не удалось подключиться к Telegram. Проверь интернет и перезапусти бота.") from None


if __name__ == "__main__":
    main()
