"""Send an ordered post in the fewest Telegram media groups possible."""

import asyncio
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path

from telegram import InputFile, InputMediaPhoto, InputMediaVideo, Message, ReplyParameters
from telegram.error import RetryAfter, TelegramError

from media import MediaError

Slide = tuple[str, Path]


def _groups(files: list[Slide]) -> list[list[Slide]]:
    # A Telegram group holds 2–10 items. Split the last eleven as 9 + 2.
    groups = []
    start = 0
    while start < len(files):
        count = 9 if len(files) - start == 11 else 10
        groups.append(files[start:start + count])
        start += count
    return groups


async def _send_group(message: Message, caption: str, group: list[Slide]) -> None:
    options = {
        "reply_parameters": ReplyParameters(message.message_id, allow_sending_without_reply=True),
        "write_timeout": 180, "read_timeout": 90,
    }
    with ExitStack() as stack:
        media = []
        for kind, path in group:
            stream = stack.enter_context(path.open("rb"))
            # InputMedia requires a multipart attachment URI, even for an
            # already constructed InputFile. Stream the files without buffering.
            data = InputFile(stream, filename=path.name, attach=len(group) > 1,
                             read_file_handle=False)
            if len(group) == 1:
                if kind == "photo":
                    await message.reply_photo(data, caption=caption, **options)
                else:
                    await message.reply_video(data, caption=caption, supports_streaming=True, **options)
                return
            if kind == "photo":
                media.append(InputMediaPhoto(data))
            else:
                media.append(InputMediaVideo(data, supports_streaming=True))
        sent = await message.reply_media_group(media, caption=caption, **options)
        if len(sent) != len(group):
            raise TelegramError("Incomplete media group")


async def send_album(message: Message, link: str, files: list[Slide]) -> None:
    """Reply to the original link, with a single shared caption per album."""
    if not files or any(kind not in {"photo", "video"} for kind, _ in files):
        raise MediaError("Не удалось собрать все фото и видео из публикации.")

    groups = _groups(files)
    for part, group in enumerate(groups, 1):
        caption = link if len(groups) == 1 else f"Часть {part}/{len(groups)}\n{link}"
        try:
            try:
                await _send_group(message, caption, group)
            except RetryAfter as error:
                # An explicit rate limit is safe to retry. Reopen only this
                # group's streams, never repeat an earlier album or a timeout.
                delay = error.retry_after
                if isinstance(delay, timedelta):
                    delay = delay.total_seconds()
                if delay > 60:
                    raise
                await asyncio.sleep(delay + 0.2)
                await _send_group(message, caption, group)
        except (TelegramError, OSError) as error:
            print(f"album_upload part={part}/{len(groups)} failure={type(error).__name__}", flush=True)
            detail = (f"Не удалось подтвердить отправку части {part} из {len(groups)}."
                      if len(groups) > 1 else "Не удалось подтвердить отправку публикации.")
            raise MediaError(detail + " Проверь чат перед повторной попыткой.") from None
