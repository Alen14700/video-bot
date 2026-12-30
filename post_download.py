"""Fetch public posts by slide, without exposing their URLs in logs or errors."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
import ssl
from urllib.parse import urljoin, urlsplit

import httpx

from instagram_post import instagram_post
from instagram_story import instagram_story
from media import MAX_BYTES, MAX_INPUT_BYTES, SHARE, MediaError, prepare_video, resolve_share
from photo import prepare_photo
from tiktok_post import tiktok_post

_IG_PAGES = ("www.instagram.com", "instagram.com", "m.instagram.com")
_TT_PAGES = ("www.tiktok.com", "tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com")
_IG_CDN = ("cdninstagram.com", "fbcdn.net")
_TT_CDN = (
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokcdn-in.com",
    "tiktokv.com", "tiktokv.us", "ibytedtos.com", "byteoversea.com", "byteimg.com", "tiktok.com",
)
_TIKTOK_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/133.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.8",
}
_INVALID = "Не удалось получить файл публикации."
_MAX_PHOTO = 25_000_000
_MAX_PAGE = 6_000_000


def is_candidate(link: str, *, probe_video: bool = False) -> bool:
    url = urlsplit(link)
    if url.hostname in _IG_PAGES:
        return url.path.startswith(("/p/", "/share/", "/stories/"))
    return url.hostname in _TT_PAGES and (
        probe_video or not (url.path.startswith("/@") and "/video/" in url.path)
    )


def _allowed(url: str, domains: tuple[str, ...], media: bool) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if (not host or parsed.scheme != "https" or parsed.port not in (None, 443)
                or parsed.username is not None or "\\" in url or not host.isascii()):
            return False
        return host in domains or (media and any(host.endswith("." + d) for d in domains))
    except ValueError:
        return False


@asynccontextmanager
async def _get(client, url, domains, *, media=False, headers=None):
    # Allow only platform pages or the corresponding media CDN on every hop.
    for _ in range(6):
        if not _allowed(url, domains, media):
            raise MediaError(_INVALID)
        async with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
            if response.is_redirect and response.headers.get("location"):
                url = urljoin(url, response.headers["location"])
                continue
            response.raise_for_status()
            yield response
            return
    raise MediaError(_INVALID)


async def _page(client: httpx.AsyncClient, url: str, domains: tuple[str, ...], *, headers=None) -> tuple[str, str]:
    data = bytearray()
    async with asyncio.timeout(16):
        async with _get(client, url, domains, headers=headers) as response:
            async for chunk in response.aiter_bytes(65536):
                if len(data) + len(chunk) > _MAX_PAGE:
                    raise MediaError(_INVALID)
                data.extend(chunk)
            return str(response.url), data.decode("utf-8", errors="replace")


async def _file(client, url, cdn, path: Path, kind: str, referer: str):
    limit = MAX_INPUT_BYTES if kind == "video" else _MAX_PHOTO
    size = 0
    headers = {"Referer": referer, "Accept-Encoding": "identity"}
    async with asyncio.timeout(150):
        async with _get(client, url, cdn, media=True, headers=headers) as response:
            mime = response.headers.get("content-type", "").lower()
            if mime.startswith(("text/", "audio/", "application/json")) or response.status_code == 206:
                raise MediaError(_INVALID)
            length = response.headers.get("content-length", "")
            if length.isdecimal() and int(length) > limit:
                raise MediaError(_INVALID)
            with path.open("wb") as output:
                async for chunk in response.aiter_bytes(128 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise MediaError(_INVALID)
                    output.write(chunk)
    if not size:
        raise MediaError(_INVALID)
    if kind == "video":
        with path.open("rb") as source:
            header = source.read(16)
        if header[4:8] != b"ftyp" or header[8:12] in (b"M4A ", b"avif", b"heic"):
            raise MediaError(_INVALID)


async def _slide(client, folder, index, kind, urls, cdn, referer, encoder):
    path = folder / (f"{index:02d}.mp4" if kind == "video" else f"{index:02d}.image")
    for url in urls[:5]:
        try:
            await _file(client, url, cdn, path, kind, referer)
            if kind == "photo":
                prepared = await prepare_photo(path, encoder=encoder)
                path.unlink(missing_ok=True)
                return prepared
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, MediaError):
            path.unlink(missing_ok=True)
            continue
        if path.stat().st_size > MAX_BYTES:
            async with encoder:
                await prepare_video(path)
        return path
    raise MediaError(
        f"Не удалось получить элемент №{index} публикации. "
        "Попробуй ещё раз позже или проверь, доступен ли он без входа."
    )


async def download_post(
    link: str, folder: Path, encoder: asyncio.Lock,
    progress: Callable[[str], Awaitable[None]], *, carousel_hint: bool = False,
    probe_video: bool = False,
) -> tuple[str, list[tuple[str, Path]]]:
    """Return the actual post link and a complete album, or [] for a normal video."""
    if not is_candidate(link, probe_video=probe_video):
        return link, []
    if link.startswith(SHARE):
        try:
            link = await resolve_share(link)
        except httpx.HTTPError:
            raise MediaError("Не удалось открыть ссылку Instagram. Пришли прямую ссылку на пост.") from None
        if not is_candidate(link):
            return link, []

    instagram = urlsplit(link).hostname in _IG_PAGES
    pages, cdn = (_IG_PAGES, _IG_CDN) if instagram else (_TT_PAGES, _TT_CDN)
    referer = "https://www.instagram.com/" if instagram else "https://www.tiktok.com/"
    # Instagram's public widget includes contextJSON for generic HTTP clients.
    # The browser layout can instead be a JavaScript shell without any slides.
    headers = {} if instagram else _TIKTOK_HEADERS
    async with httpx.AsyncClient(timeout=httpx.Timeout(22, connect=8), headers=headers,
                                 verify=ssl.create_default_context()) as client:
        async def get_page(url, *, headers=None):
            return await _page(client, url, pages, headers=headers)

        if instagram and urlsplit(link).path.startswith("/stories/"):
            await progress("Проверяю доступность сторис…")
            slides = [await instagram_story(link, get_page)]
        elif instagram:
            slides = await instagram_post(link, get_page, carousel_hint=carousel_hint)
        else:
            slides = await tiktok_post(link, get_page, probe_video=probe_video)
        if not slides:
            return link, []
        if len(slides) == 1:
            await progress("Скачиваю фото…" if slides[0][0] == "photo" else "Скачиваю видео…")
        else:
            await progress(f"Скачиваю публикацию. Фото и видео — {len(slides)}.")
        # A post uses a single queue slot and a single in-flight download.
        # Stage the full post before sending any part to avoid missing slides.
        files = []
        for index, (kind, urls) in enumerate(slides, 1):
            path = await _slide(client, folder, index, kind, urls, cdn, referer, encoder)
            files.append((kind, path))
    return link, files
