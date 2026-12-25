"""Telegram bot for public TikTok and Instagram videos."""

from contextlib import suppress
from getpass import getpass
import logging
import os
import re
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from telegram import InputFile, Update
from telegram.constants import FileSizeLimit
from telegram.error import BadRequest, InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from links import extract_link
from media import INSTAGRAM, MediaError, attach_audio, download

HELP = (
    "Пришли ссылку на публичное видео из TikTok или Instagram. "
    "Я отправлю ролик прямо сюда.\n\n"
    "В приложении выбери «Поделиться» → «Копировать ссылку». "
    "Отправляй по одной ссылке за раз. Принимаю ролики до 200 МБ. "
    "Если видео больше 49 МБ, сожму его и пришлю одним файлом.\n\n"
    "Если ролик из Instagram пришёл без звука, отправь /sound и ссылку "
    "одним сообщением. Проверю потоки плеера и пришлю MP4 со звуком файлом.\n\n"
    "Если у тебя есть своя аудиодорожка той же длины, ответь ею на MP4 в этом чате. "
    "Подойдут MP3, M4A, WAV, OGG и голосовые сообщения. Каждый файл до 20 МБ.\n\n"
    "Скачивай только видео, на использование которых у тебя есть разрешение."
)
SOUND_USAGE = "Отправь /sound и ссылку на публичное видео из Instagram одним сообщением."
SOUND_CAPTION = "В файле есть аудиосигнал. Если в Telegram тихо, открой MP4 в другом плеере."
REPLY_USAGE = "Нажми «Ответить» на MP4 в этом чате и отправь свою аудиодорожку той же длины."
SIZE_ERROR = "Для замены звука через Telegram видео и аудио должны быть до 20 МБ каждое."
# Limit peak memory on small servers running the media downloader.
MAX_ACTIVE = 1


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой Telegram ID — {update.effective_user.id}")


def _audio_upload(message):
    if message.audio or message.voice:
        return message.audio or message.voice
    doc = message.document
    if doc and Path(doc.file_name or "").suffix.lower() in {".mp3", ".m4a", ".wav", ".ogg"}:
        return doc
    return None


async def _attach_reply(message, bot, audio, folder: Path) -> Path:
    reply = message.reply_to_message
    if (not reply or reply.chat_id != message.chat_id or not reply.from_user
            or reply.from_user.id not in {message.from_user.id, bot.id}):
        raise MediaError(REPLY_USAGE)
    video = reply.video or reply.animation or reply.document
    if not video or not (video.mime_type == "video/mp4"
                         or Path(video.file_name or "").suffix.lower() == ".mp4"
                         or (reply.video and not video.mime_type)):
        raise MediaError(REPLY_USAGE)

    limit = FileSizeLimit.FILESIZE_DOWNLOAD
    if any((item.file_size or 0) > limit for item in (video, audio)):
        raise MediaError(SIZE_ERROR)
    # Use Telegram IDs only, and never pass user filenames to the filesystem.
    clip, track = folder / "clip.mp4", folder / "track.m4a"
    for item, dest in ((video, clip), (audio, track)):
        file = await bot.get_file(item.file_id)
        if not (file.file_path or "").startswith(bot.base_file_url + "/"):
            raise MediaError("Telegram не вернул файл. Отправь его заново.")
        if not 0 < (file.file_size or item.file_size or 0) <= limit:
            raise MediaError(SIZE_ERROR)
        await file.download_to_drive(custom_path=dest, read_timeout=60)
        if not 0 < dest.stat().st_size <= limit:
            raise MediaError(SIZE_ERROR)
    return await attach_audio(clip, track)


async def _send_media(message, path: Path, sound: bool, caption: str | None, mark):
    with path.open("rb") as video:
        if not sound:
            try:
                await message.reply_video(
                    InputFile(video, filename="video.mp4", read_file_handle=False),
                    caption=caption, supports_streaming=True, write_timeout=120, read_timeout=60,
                )
                mark("send_video")
                return
            except BadRequest:
                # Telegram may accept an unusual MP4 codec only as a file.
                mark("rejected_video")
                video.seek(0)
        filename = "video-sound.mp4" if sound else "video.mp4"
        await message.reply_document(
            InputFile(video, filename=filename, read_file_handle=False),
            caption=caption,
            disable_content_type_detection=True if sound else None,
            write_timeout=120, read_timeout=60,
        )
        mark("send_document")


async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user = update.effective_user.id
    allowed = context.bot_data["allowed"]
    if allowed and user not in allowed:
        await message.reply_text("Доступ ограничен владельцем бота. Узнать свой ID — /id.")
        return
    text = message.text or message.caption or ""
    command = re.match(r"^/sound(?:@(\w+))?(?:\s|$)", text, re.IGNORECASE)
    if command and command[1] and command[1].lower() != context.bot.username.lower():
        return
    sound = command is not None
    link = extract_link(text)
    instagram = link is not None and link.startswith(INSTAGRAM)
    if sound and not instagram:
        await message.reply_text(SOUND_USAGE)
        return
    audio = _audio_upload(message) if not link else None
    if audio and not message.reply_to_message:
        await message.reply_text(REPLY_USAGE)
        return
    if not link and not audio:
        await message.reply_text(HELP)
        return

    # No await between checking and reserving a slot on the event loop.
    active = context.bot_data["active"]
    if user in active:
        await message.reply_text("Ещё обрабатываю твою предыдущую ссылку.")
        return
    if len(active) >= MAX_ACTIVE:
        await message.reply_text("Сейчас я занят. Пришли ссылку ещё раз чуть позже.")
        return

    # Telegram timestamps are in whole seconds. Use the monotonic clock for
    # local intervals so an OS clock adjustment cannot change the result.
    timings = {"before_handler": max(0.0, time.time() - message.date.timestamp())}
    stage_start = time.monotonic()

    def mark(stage):
        nonlocal stage_start
        now = time.monotonic()
        timings[stage] = now - stage_start
        stage_start = now

    active.add(user)
    try:
        status_text = "Проверяю потоки плеера Instagram…" if sound else "Скачиваю видео…"
        status = await message.reply_text("Добавляю твою аудиодорожку…" if audio else status_text)
        mark("status")

        async def on_compress():
            mark("download")
            with suppress(TelegramError):
                await status.edit_text("Сжимаю видео для Telegram… Это может занять несколько минут.")

        caption = SOUND_CAPTION if sound else None

        async def on_audio_notice(notice: str):
            nonlocal caption
            caption = f"{notice} {SOUND_CAPTION}" if sound else notice

        try:
            with TemporaryDirectory(prefix="video-bot-") as temp:
                if audio:
                    path = await _attach_reply(message, context.bot, audio, Path(temp))
                    caption = "Добавил твою аудиодорожку."
                else:
                    options = {}
                    if sound:
                        options["sound"] = True
                    if instagram:
                        options["on_audio_notice"] = on_audio_notice
                    path = await download(link, Path(temp), on_compress=on_compress, **options)
                if "download" in timings:
                    mark("compression")
                    with suppress(TelegramError):
                        await status.edit_text("Видео сжато. Отправляю в Telegram…")
                else:
                    mark("download")
                await _send_media(message, path, sound or bool(audio), caption, mark)
                # Only report successful deliveries, without URLs or user data.
                durations = " ".join(f"{key}={value:.1f}s" for key, value in timings.items())
                print(f"video_timing {durations} size_mb={path.stat().st_size/1_000_000:.1f}", flush=True)
        except MediaError as error:
            await status.edit_text(str(error))
        except TimeoutError:
            await status.edit_text("Обработка заняла слишком много времени. Попробуй ещё раз позже.")
        except TelegramError:
            await status.edit_text("Не удалось передать файл через Telegram. Попробуй ещё раз позже.")
        except OSError:
            await status.edit_text("Не получилось подготовить файл. Сообщи владельцу бота.")
        else:
            with suppress(TelegramError):
                await status.delete()
    finally:
        active.discard(user)


async def ready(app: Application):
    print(f"Бот запущен. Открой https://t.me/{app.bot.username} и нажми «Старт».", flush=True)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    # Exception strings and updates may contain private links or a bot token.
    print(f"Ошибка обработки ({type(context.error).__name__}).", flush=True)


def build_app(token: str, allowed: set[int]) -> Application:
    app = Application.builder().token(token).concurrent_updates(8).post_init(ready).build()
    app.bot_data.update(active=set(), allowed=allowed)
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
