"""Telegram bot for public TikTok and Instagram videos."""

from contextlib import suppress
from getpass import getpass
import logging
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from dotenv import load_dotenv
from telegram import InputFile, Update
from telegram.error import BadRequest, InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from links import extract_link
from media import MediaError, download

HELP = (
    "Пришли ссылку на публичное видео из TikTok или Instagram. "
    "Я отправлю ролик прямо сюда.\n\n"
    "В приложении выбери «Поделиться» → «Копировать ссылку». "
    "Отправляй по одной ссылке за раз. Лимит — 49 МБ.\n\n"
    "Скачивай только видео, на использование которых у тебя есть разрешение."
)
# Limit peak memory on small servers running the media downloader.
MAX_ACTIVE = 1


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой Telegram ID — {update.effective_user.id}")


async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    user = update.effective_user.id
    allowed = context.bot_data["allowed"]
    if allowed and user not in allowed:
        await message.reply_text("Доступ ограничен владельцем бота. Узнать свой ID — /id.")
        return
    link = extract_link(message.text or message.caption or "")
    if not link:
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

    active.add(user)
    try:
        status = await message.reply_text("Скачиваю видео…")
        try:
            with TemporaryDirectory(prefix="video-bot-") as temp:
                path = await download(link, Path(temp))
                with path.open("rb") as video:
                    try:
                        await message.reply_video(
                            InputFile(video, filename="video.mp4", read_file_handle=False),
                            supports_streaming=True, write_timeout=120, read_timeout=60,
                        )
                    except BadRequest:
                        # Telegram may accept an unusual MP4 codec only as a file.
                        video.seek(0)
                        await message.reply_document(
                            InputFile(video, filename="video.mp4", read_file_handle=False),
                            write_timeout=120, read_timeout=60,
                        )
        except MediaError as error:
            await status.edit_text(str(error))
        except TimeoutError:
            await status.edit_text("Сайт слишком долго отвечает. Попробуй ещё раз позже.")
        except TelegramError:
            await status.edit_text("Не получилось отправить видео в Telegram. Попробуй ещё раз позже.")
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
