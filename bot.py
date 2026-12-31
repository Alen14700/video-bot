"""Telegram bot for public TikTok and Instagram posts."""

import asyncio
from contextlib import AsyncExitStack, suppress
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

from album_send import send_album
from links import PIN, PIN_SHORT, THREADS, extract_link
from media import InstagramPageUnavailable, MediaError, NoVideoFormat, _ffmpeg_input, _run, download, resolve_pin
from post_download import (
    BackupAvailable, direct_video_url, download_pin, download_post, download_public_video, is_candidate,
)
from threads_post import download_threads

# The total includes active jobs. Only encoding needs exclusive access.
PARALLEL_LIMIT = 5
QUEUE_LIMIT = 100
BACKUP_TTL = 15 * 60
FILE_ID_TTL = 60 * 60
MAX_FILE_IDS = 500
MAX_URL_BYTES = 20_000_000
VideoCache = dict[tuple[int, str], tuple[float, str, str | None]]


def release() -> str:
    commit = os.getenv("RENDER_GIT_COMMIT", "").strip()
    revision = " · " + commit[:7] if re.fullmatch("[a-fA-F0-9]{7,64}", commit) else ""
    return "VideoBot 4.2 · Threads" + revision


HELP = (
    "Пришли ссылку на YouTube Shorts, видеопин Pinterest или пост с видео из Threads. "
    "Из TikTok и Instagram скачиваю открытые фото, видео и карусели. "
    "Фото и видео из поста пришлю вместе и в исходном порядке. "
    "Если их больше 10, разобью на несколько альбомов.\n\n"
    "В приложении выбери «Поделиться» → «Копировать ссылку». "
    "Присылай по одной ссылке в сообщении. Ждать между сообщениями не нужно. "
    f"Обрабатываю до {PARALLEL_LIMIT} ссылок одновременно и отправляю по готовности. "
    f"Всего принимаю до {QUEUE_LIMIT} ссылок, включая те, что уже в работе. "
    "Карусель занимает одно место. "
    "Проверить свои загрузки — /queue.\n\n"
    "Принимаю ролики до 200 МБ. "
    "Если видео больше 49 МБ, сожму его и пришлю одним файлом.\n\n"
    "Версия бота — /version.\n"
    "Скачивай только материалы, на использование которых у тебя есть разрешение."
)


@dataclass(eq=False)
class Job:
    message: Message
    link: str
    initial_queue_position: int  # Zero means the job received a slot immediately.
    backups: dict[tuple[int, int], tuple[float, str]] = field(default_factory=dict)
    use_backup: bool = False
    videos: VideoCache = field(default_factory=dict)
    album_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    accepted: float = field(default_factory=time.monotonic)
    notified: asyncio.Event = field(default_factory=asyncio.Event)
    status: Message | None = None

    @property
    def reply_to(self) -> ReplyParameters:
        return ReplyParameters(self.message.message_id, allow_sending_without_reply=True)

    @property
    def start_notice(self) -> str:
        if self.use_backup:
            return "Проверяю ссылку через FxInstagram…"
        return "Проверяю публикацию…" if is_candidate(self.link) else "Скачиваю видео…"

    def offer_backup(self) -> str:
        # The webhook accepts message updates only. Telegram makes the command
        # tappable without a callback webhook or new Render settings.
        key = (self.message.chat_id, self.message.message_id)
        if len(self.backups) >= 500:
            self.backups.pop(next(iter(self.backups)))
        self.backups[key] = (time.monotonic() + BACKUP_TTL, self.link)
        return (
            "Публичный плеер Instagram не дал ссылку на видео.\n\n"
            "Если ролик доступен без входа, его можно запросить через FxInstagram. "
            "Сервис получит только код ролика.\n\n"
            f"Нажми /backup_{key[1]} в течение 15 минут."
        )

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


def queue_status(jobs: list[Job], chat_id: int) -> str:
    if not jobs:
        return (
            "Очередь пуста.\n"
            f"Одновременно могу обрабатывать до {PARALLEL_LIMIT} ссылок. "
            f"Общий лимит — {QUEUE_LIMIT} ссылок."
        )
    active, waiting = jobs[:PARALLEL_LIMIT], jobs[PARALLEL_LIMIT:]
    mine = sum(job.message.chat_id == chat_id for job in active)
    positions = [str(i) for i, job in enumerate(waiting, 1) if job.message.chat_id == chat_id]
    summary = (
        f"В работе — {len(active)} из {PARALLEL_LIMIT}. В очереди — {len(waiting)}.\n"
        f"Всего занято мест — {len(jobs)} из {QUEUE_LIMIT}.\n"
        f"Твоих ссылок в работе — {mine}."
    )
    if positions:
        summary += "\nТвои места в очереди — " + ", ".join(positions) + "."
    return summary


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
    if cmd == "/version" or (cmd.startswith("/version@") and cmd == f"/version@{context.bot.username.lower()}"):
        await message.reply_text(release())
        return
    if cmd == "/queue" or (cmd.startswith("/queue@") and cmd == f"/queue@{context.bot.username.lower()}"):
        await message.reply_text(queue_status(jobs, message.chat_id))
        return
    backups = context.bot_data["backups"]
    now = time.monotonic()
    for key, (expires, _) in tuple(backups.items()):
        if expires <= now:
            del backups[key]
    request = re.fullmatch(r"/backup_([0-9]{1,12})(?:@([a-z0-9_]+))?", cmd)
    if request:
        if not message.text or message.forward_origin:
            await message.reply_text("Нажми на команду в ответе бота в этом чате.")
            return
        if request[2] and request[2] != context.bot.username.lower():
            return
        key = (message.chat_id, int(request[1]))
        if key not in backups:
            await message.reply_text("Эта команда уже не действует. Отправь ссылку на Reels ещё раз.")
            return
        link = backups[key][1]
    else:
        link = extract_link(text)
    if not link:
        await message.reply_text(HELP)
        return

    # Reserve the position before any I/O. A redelivered webhook must not
    # duplicate a queued message. Two separate messages may use the same URL.
    if any(j.message.chat_id == message.chat_id and j.message.message_id == message.message_id
           for j in jobs):
        return
    job = Job(message, link, max(0, len(jobs) + 1 - PARALLEL_LIMIT),
              backups=backups, use_backup=bool(request), videos=context.bot_data["videos"])
    if len(jobs) >= QUEUE_LIMIT:
        await message.reply_text(
            f"Очередь заполнена. Уже принято {QUEUE_LIMIT} ссылок. "
            "Пришли эту ссылку повторно, когда освободится место.",
            reply_parameters=job.reply_to,
        )
        return

    if request:
        del backups[key]
    # Parts of two long albums must not alternate in the same chat.
    for previous in jobs:
        if previous.message.chat_id == message.chat_id:
            job.album_lock = previous.album_lock
            break
    jobs.append(job)
    if not job.initial_queue_position:
        # Start on demand. The Render webhook replaces post_init.
        context.application.create_task(
            worker(job, jobs, context.bot_data["encoder"]), name="video-worker"
        )
    try:
        notice = job.start_notice
        if job.initial_queue_position:
            notice = (f"Уже обрабатываю {PARALLEL_LIMIT} ссылок. "
                      f"Добавил в очередь. Твоё место — {job.initial_queue_position}.")
        with suppress(TelegramError):
            job.status = await message.reply_text(notice, reply_parameters=job.reply_to)
    finally:
        # The download must not race or depend on a successful status message.
        job.notified.set()


async def worker(job: Job, jobs: list[Job], encoder: asyncio.Lock) -> None:
    # Each of the first PARALLEL_LIMIT items owns one worker until upload finishes.
    while True:
        try:
            await job.notified.wait()
            await run_job(job, encoder)
        except Exception as error:
            # Even an error reporting the result must not strand later jobs.
            print(f"video_job failure={type(error).__name__}", flush=True)
            with suppress(Exception):
                await job.fail("Не удалось обработать эту ссылку. Попробуй ещё раз позже.")
        finally:
            jobs.remove(job)
        # Any worker can finish first. Without yielding, claim the oldest
        # waiter that just moved into the active prefix, or retire this worker.
        if len(jobs) < PARALLEL_LIMIT:
            return
        job = jobs[PARALLEL_LIMIT - 1]


async def run_job(job: Job, encoder: asyncio.Lock) -> None:
    try:
        await process_video(job, encoder)
    except BackupAvailable:
        await job.fail(job.offer_backup())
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


NO_SOUND = "🔇 В видео нет звука"


async def without_sound(path: Path) -> bool:
    """Inspect the final file. An inconclusive probe must never prevent delivery."""
    try:
        if path.stat().st_size < 128:
            return False
        # Skip leading silence and stop at the first audible frame. Decode
        # only audio, so even a long video normally needs very little CPU.
        command = _ffmpeg_input(path) + [
            "-loglevel", "error", "-xerror", "-map", "0:a:0",
            "-af", "silenceremove=start_periods=1:start_threshold=-80dB:detection=peak:window=0",
            "-frames:a", "1", "-f", "framecrc", "-",
        ]
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP") if key in os.environ}
        async with asyncio.timeout(8):
            code, output = await _run(command, path.parent, env)
        if code:
            return b"matches no streams" in output
        return b"#media_type 0: audio" in output and not re.search(rb"^0,", output, re.M)
    except (OSError, RuntimeError, TimeoutError, ValueError):
        return False


async def upload(job: Job, media: Path | str, *, document: bool = False,
                 caption: str | None = None) -> Message:
    # Retry a short explicit rate limit once. Never replay an ambiguous
    # network timeout, since Telegram may already have delivered the file.
    send = job.message.reply_document if document else job.message.reply_video
    options = {} if document else {"supports_streaming": True}
    if caption:
        options["caption"] = caption
    options.update(reply_parameters=job.reply_to, write_timeout=120, read_timeout=60)
    for attempt in range(2):
        try:
            if isinstance(media, str):
                return await send(media, **options)
            with media.open("rb") as video:
                return await send(
                    InputFile(video, filename="video.mp4", read_file_handle=False), **options,
                )
        except RetryAfter as error:
            delay = error.retry_after
            if isinstance(delay, timedelta):
                delay = delay.total_seconds()
            if attempt or delay > 60:
                raise
            await asyncio.sleep(delay + 0.2)
    raise RuntimeError("Missing Telegram response")


async def reuse_video(job: Job) -> bool:
    """A Telegram file_id is scoped to this bot, chat and exact canonical link."""
    now = time.monotonic()
    cache = job.videos
    while cache and next(iter(cache.values()))[0] <= now:
        cache.pop(next(iter(cache)))
    key = (job.message.chat_id, job.link)
    entry = cache.get(key)
    if not entry:
        return False
    _, file_id, caption = entry
    try:
        await upload(job, file_id, caption=caption)
    except BadRequest:
        if cache.get(key) == entry:
            cache.pop(key, None)
        print("media delivery=file_id status=rejected", flush=True)
        return False
    return True


def remember_video(job: Job, sent: Message, caption: str | None) -> None:
    # Skip short redirects and ambiguous posts that can resolve to slides.
    if not sent.video or not re.fullmatch(
        r"https://www\.(?:instagram\.com/(?:reels?|tv)/[\w-]{1,28}/"
        r"|youtube\.com/shorts/[A-Za-z0-9_-]{11}"
        r"|pinterest\.com/pin/[0-9]{1,24}/"
        r"|threads\.com/(?:@[\w.]{1,30}/post|t)/[\w-]{1,28}"
        r"|tiktok\.com/@[\w.-]{1,64}/video/\d{1,20})", job.link, re.ASCII
    ):
        return
    cache = job.videos
    key = (job.message.chat_id, job.link)
    cache.pop(key, None)
    if len(cache) >= MAX_FILE_IDS:
        cache.pop(next(iter(cache)))
    cache[key] = (time.monotonic() + FILE_ID_TTL, sent.video.file_id, caption)


async def process_video(job: Job, encoder: asyncio.Lock) -> None:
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

    async def send_post(source, files):
        mark("download")
        silent = [str(i) for i, (kind, path) in enumerate(files, 1)
                  if kind == "video" and await without_sound(path)]
        if silent:
            note = NO_SOUND if len(files) == 1 else "🔇 Без звука в публикации — № " + ", ".join(silent)
            source += "\n" + note
        async with job.album_lock:
            await send_album(message, source, files)
        mark("send_album")
        print(f"album items={len(files)} download={timings['download']:.1f}s "
              f"send={timings['send_album']:.1f}s", flush=True)

    if job.initial_queue_position:
        await job.progress(job.start_notice)
    mark("status")

    if link.startswith(PIN_SHORT):
        link = job.link = await resolve_pin(link)
        mark("pin_redirect")
    if await reuse_video(job):
        mark("send_video")
        print(f"video_timing delivery=file_id send_video={timings['send_video']:.1f}s "
              f"queue={waited:.1f}s", flush=True)
        return

    with TemporaryDirectory(prefix="video-bot-") as temp:
        folder = Path(temp)
        checked_post = is_candidate(link)
        if checked_post:
            original = message.text or message.caption or ""
            link, files = await download_post(
                link, folder, encoder, job.progress,
                carousel_hint=bool(re.search(r"[?&]img_index=(?:[2-9]|[1-9]\d+)(?!\d)", original)),
            )
            if files:
                await send_post(link, files)
                return

        # media.download calls on_compress only for large clips, immediately
        # before encoding. Release the lock on failure or before uploading.
        async with AsyncExitStack() as stack:
            direct = None

            def on_source(url: str) -> None:
                nonlocal direct
                if direct_video_url(link, url):
                    direct = url

            async def on_compress():
                mark("download")
                if encoder.locked():
                    await job.progress("Видео скачано. Жду окончания сжатия другого ролика…")
                await stack.enter_async_context(encoder)
                mark("encoder_wait")
                await job.progress("Сжимаю видео для Telegram… Это может занять несколько минут.")

            try:
                if link.startswith(THREADS):
                    clips = await download_threads(link, folder, encoder, on_compress=on_compress,
                                                   on_source=on_source)
                    if len(clips) > 1:
                        await send_post(link, [("video", clip) for clip in clips])
                        return
                    path = clips[0]
                elif job.use_backup:
                    path = await download_public_video(
                        link, folder, on_compress=on_compress, use_backup=True, on_source=on_source,
                    )
                else:
                    path = await download(link, folder, on_compress=on_compress, on_source=on_source)
            except InstagramPageUnavailable:
                await job.progress("Проверяю публичный плеер Instagram…")
                job.link = link  # keep the resolved Reel, never the original share code
                path = await download_public_video(
                    link, folder, on_compress=on_compress, on_source=on_source,
                )
            except NoVideoFormat:
                if link.startswith(PIN):
                    path = await download_pin(link, folder, on_compress=on_compress, on_source=on_source)
                else:
                    # Some TikTok photo posts are shared as /@author/video/id.
                    if checked_post or not is_candidate(link, probe_video=True):
                        raise
                    source, files = await download_post(
                        link, folder, encoder, job.progress, probe_video=True,
                    )
                    if not files:
                        raise
                    await send_post(source, files)
                    return
        if "download" in timings:
            mark("compression")
            await job.progress("Видео сжато. Отправляю в Telegram…")
        else:
            mark("download")
        caption = NO_SOUND if await without_sound(path) else None
        mark("audio_check")
        sent = None
        delivery = "upload"
        # Bot API URL delivery has a smaller limit than multipart uploads.
        # If Telegram expressly rejects a CDN URL, send our verified local file.
        if direct and "compression" not in timings and path.stat().st_size <= MAX_URL_BYTES:
            try:
                sent = await upload(job, direct, caption=caption)
                delivery = "url"
                mark("send_video")
            except BadRequest:
                mark("rejected_url")
        if sent is None:
            try:
                sent = await upload(job, path, caption=caption)
                mark("send_video")
            except BadRequest:
                mark("rejected_video")
                delivery = "document"
                sent = await upload(job, path, document=True, caption=caption)
                mark("send_document")
        remember_video(job, sent, caption)
        # Only report successful deliveries, without URLs or user data.
        durations = " ".join(f"{key}={value:.1f}s" for key, value in timings.items())
        print(f"video_timing delivery={delivery} {durations} "
              f"size_mb={path.stat().st_size/1_000_000:.1f}", flush=True)


async def ready(app: Application):
    print(f"Бот запущен. Открой https://t.me/{app.bot.username} и нажми «Старт».", flush=True)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    # Exception strings and updates may contain private links or a bot token.
    print(f"Ошибка обработки ({type(context.error).__name__}).", flush=True)


def build_app(token: str, allowed: set[int]) -> Application:
    app = Application.builder().token(token).concurrent_updates(8).post_init(ready).build()
    app.bot_data.update(jobs=[], encoder=asyncio.Lock(), allowed=allowed, backups={}, videos={})
    print(f"video_bot release={release()}", flush=True)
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
