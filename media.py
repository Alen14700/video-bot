"""Fetch one public video in a separate process with bounded runtime."""

import asyncio
from importlib.metadata import PackageNotFoundError, version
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
    command = download_command(link)
    try:
        async with asyncio.timeout(TIMEOUT):
            code, output = await _run(command, folder, env)
            if code and b"certificate_verify_failed" in output.lower():
                # Try the OS trust store if the bundled CA list did not work.
                # Keep certificate and hostname verification enabled.
                print("media retry=system_ca", flush=True)
                command[3:3] = ["--compat-options", "no-certifi"]
                code, output = await _run(command, folder, env)
    except TimeoutError:
        print("media failure=timeout", flush=True)
        raise

    path = folder / "clip.mp4"
    if code or not path.is_file() or not path.stat().st_size:
        service = "Instagram" if "instagram.com/" in link else "TikTok"
        reason, message = _explain(output.lower(), code, service)
        try:
            release = version("yt-dlp")
        except PackageNotFoundError:
            release = "missing"
        # Log only fixed categories. yt-dlp output can contain private links.
        print(f"media site={service} failure={reason} exit={code} yt-dlp={release}", flush=True)
        raise MediaError(message)
    if path.stat().st_size > MAX_BYTES:
        raise MediaError(TOO_BIG)
    return path


async def _run(command: list[str], folder: Path, env: dict[str, str]) -> tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(
        *command, cwd=folder, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=(os.name == "posix"),
    )
    try:
        output, _ = await process.communicate()
        return process.returncode, output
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


def _explain(data: bytes, code: int, site: str) -> tuple[str, str]:
    """Map known yt-dlp failures to user-safe explanations."""
    if b"max-filesize" in data or b"larger than" in data:
        return "too_large", TOO_BIG
    if code < 0:
        return "killed", "Сервер остановил загрузку. Попробуй ещё раз позже."
    if b"no module named" in data or b"modulenotfounderror" in data:
        return "dependency", "На сервере не установлен компонент загрузчика. Сообщи владельцу бота."
    if b"certificate_verify_failed" in data or b"certificate verify failed" in data:
        return "tls", f"Сервер не смог проверить сертификат {site}. Сообщи владельцу бота."
    if b"redirected to the login page" in data:
        return "login_redirect", f"{site} показал страницу входа вместо ролика. Возможно, временно ограничен доступ без аккаунта."
    if any(s in data for s in (b"http error 429", b"too many requests", b"rate-limit", b"rate limit")):
        return "rate_limit", f"{site} ограничил частоту запросов. Попробуй позже."
    if b"http error 403" in data or b"403 forbidden" in data:
        return "forbidden", f"{site} отказал серверу в доступе к ролику (403). Попробуй позже."
    if b"http error 404" in data or b"http error 410" in data:
        return "not_found", f"{site} не нашёл ролик. Проверь ссылку и доступность публикации."
    if b"empty media response" in data:
        return "empty_media", f"{site} не вернул данные ролика. Попробуй другую публичную ссылку."
    if any(s in data for s in (b"login page", b"login required", b"log in to", b"registered users", b"restricted video", b"http error 401")):
        return "login", f"{site} запросил вход. Бот может скачать только видео, доступные без авторизации."
    if b"no video in this post" in data:
        return "no_video", "В этой публикации загрузчик не нашёл видео."
    if b"requested format is not available" in data or b"no video formats" in data:
        return "format", "Загрузчик не нашёл подходящий формат видео для Telegram."
    if b"unable to extract" in data or b"unsupported url" in data or b"no suitable extractor" in data:
        return "extractor", f"Загрузчик не смог разобрать страницу {site}. Возможно, его нужно обновить."
    if b"ffmpeg" in data and b"error:" in data:
        return "processing", "Не удалось подготовить MP4 на сервере. Сообщи владельцу бота."
    if any(s in data for s in (b"timed out", b"unable to download webpage", b"network is unreachable", b"connection reset", b"getaddrinfo failed")):
        return "network", f"Сервер не смог получить ответ от {site}. Попробуй позже."
    return "unknown", UNAVAILABLE
