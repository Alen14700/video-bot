"""Fetch one public video in a separate process with bounded runtime."""

import asyncio
import os
from pathlib import Path
import signal
import sys
from urllib.parse import urljoin, urlsplit

import httpx
from imageio_ffmpeg import get_ffmpeg_exe

from links import extract_link

MAX_BYTES = 49_000_000
TIMEOUT = 120
SHARE = "https://www.instagram.com/share/"
UNAVAILABLE = (
    "Не удалось получить видео. Проверь, что ссылка открывается без входа "
    "и ведёт на видео. Иногда сайт временно ограничивает скачивание."
)
TOO_BIG = "Видео больше 49 МБ. Попробуй отправить ссылку на ролик поменьше."


class MediaError(Exception):
    """Only messages safe to show to the user."""


async def resolve_share(link: str) -> str:
    """Follow Instagram share redirects, checking every target before connecting."""
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        for _ in range(4):
            async with client.stream("GET", link) as response:
                location = response.headers.get("location")
                if not response.is_redirect or not location:
                    break
                try:
                    target = urlsplit(urljoin(link, location))
                except ValueError:
                    break
                if target.scheme != "https" or target.netloc not in {
                    "www.instagram.com", "instagram.com", "m.instagram.com"
                }:
                    break
                canonical = extract_link(target.geturl())
                if not canonical or not canonical.startswith("https://www.instagram.com/"):
                    break
                if not canonical.startswith(SHARE):
                    return canonical
                if canonical == link:
                    break
                link = canonical
    raise MediaError("Открой ролик в браузере и пришли прямую ссылку из адресной строки.")


def download_command(link: str) -> list[str]:
    return [
        sys.executable, "-m", "yt_dlp",
        "--ignore-config", "--no-cache-dir", "--no-plugin-dirs",
        "--use-extractors", r"tiktok,vm\.tiktok,instagram",
        "--no-playlist", "--playlist-items", "1",
        "--socket-timeout", "12", "--retries", "1", "--fragment-retries", "1",
        "--max-filesize", str(MAX_BYTES),
        "--ffmpeg-location", get_ffmpeg_exe(),
        "-f", f"b[ext=mp4][filesize<=?{MAX_BYTES}]/bv[ext=mp4]+ba[ext=m4a]/bv*[ext=mp4]",
        "-S", "vcodec:h264,acodec:aac,res:1080",
        "--merge-output-format", "mp4",
        "--no-progress", "--no-warnings", "--no-color",
        "-o", "clip.%(ext)s", "--", link,
    ]


async def download(link: str, folder: Path) -> Path:
    if link.startswith(SHARE):
        try:
            link = await resolve_share(link)
        except httpx.HTTPError:
            raise MediaError(UNAVAILABLE) from None

    env = os.environ.copy()
    for name in ("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "API_TOKEN"):
        env.pop(name, None)
    process = await asyncio.create_subprocess_exec(
        *download_command(link), cwd=folder, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=(os.name == "posix"),
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), TIMEOUT)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise

    path = folder / "clip.mp4"
    if b"max-filesize" in output or b"larger than" in output:
        raise MediaError(TOO_BIG)
    if process.returncode or not path.is_file() or path.stat().st_size == 0:
        raise MediaError(UNAVAILABLE)
    if path.stat().st_size > MAX_BYTES:
        raise MediaError(TOO_BIG)
    return path
