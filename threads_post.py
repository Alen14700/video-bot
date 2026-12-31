"""Public Threads posts. Keep media attached to the selected post, never its replies."""

import asyncio
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from pathlib import Path
import ssl
from urllib.parse import urljoin, urlsplit

import httpx

from links import THREADS, extract_link
from media import MAX_BYTES, MediaError, prepare_video, verify_public_video
from post_download import _IG_CDN, _Oversize, _allowed, _file, _page

_PAGES = ("www.threads.com", "threads.com", "www.threads.net", "threads.net",
          "m.threads.com", "m.threads.net")
_NO_VIDEO = "В этом посте Threads не нашёл доступного видео. Проверь ссылку на сам пост."
_LOGIN = "Threads запросил вход. Бот может скачать только открытые публикации."
_UNAVAILABLE = "Не удалось открыть этот пост Threads. Проверь, доступен ли он без входа."
_BAD_FILE = "Threads показал ролик, но получить исправный MP4 не удалось. Попробуй позже."


def _code(url: str) -> str | None:
    if not url or "\\" in url:
        return None
    try:
        expanded = urlsplit(urljoin(THREADS, url))
        if expanded.scheme != "https" or expanded.netloc.lower() not in _PAGES:
            return None
        clean = extract_link(THREADS.rstrip("/") + expanded.path)
        if clean and clean.startswith(THREADS):
            return clean.rsplit("/", 1)[-1]
    except ValueError:
        pass
    return None


def _source(url: str) -> bool:
    # Threads source URLs can be extensionless. Inspect the downloaded file
    # before delivery and never pick the generic static animation in page JS.
    if (not url or len(url) > 16384 or not url.isascii() or "#" in url
            or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            or not _allowed(url, _IG_CDN, True)):
        return False
    p = urlsplit(url)
    return (p.hostname != "static.cdninstagram.com" and bool(p.path.strip("/"))
            and not p.path.lower().endswith((".jpg", ".jpeg", ".webp", ".png", ".gif", ".m3u8")))


class _Post(HTMLParser):
    """A Threads embed can include an earlier post, a quote, and the target."""

    def __init__(self):
        super().__init__()
        self.containers: list[tuple[bool, bool]] = [(False, False)]
        self.permalinks: set[str | None] = set()
        self.clips: list[list[str]] = []
        self.current: list[str] | None = None
        self.preview: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        skip, in_link = self.containers[-1]
        if tag == "div":
            classes = (values.get("class") or "").lower().split()
            skip |= any("parent" in item or "quote" in item or "related" in item
                        or "recommend" in item for item in classes)
            self.containers.append((skip, in_link or "linkcontainer" in classes))
        if skip:
            return
        if tag == "a" and in_link:
            self.permalinks.add(_code(values.get("href") or ""))
        elif tag == "meta":
            name = (values.get("property") or values.get("name") or "").lower()
            value = values.get("content") or ""
            if name == "og:url":
                self.permalinks.add(_code(value))
            elif name in ("og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream"):
                if _source(value) and value not in self.preview:
                    self.preview.append(value)
        elif tag == "video":
            self.current = []
            self.clips.append(self.current)
        if tag in ("video", "source") and self.current is not None:
            src = values.get("src") or ""
            mime = (values.get("type") or "").lower().partition(";")[0].strip()
            if mime in {"", "video/mp4"} and _source(src) and src not in self.current:
                self.current.append(src)

    def handle_endtag(self, tag):
        if tag == "div" and len(self.containers) > 1:
            self.containers.pop()
        elif tag == "video":
            self.current = None


def parse_threads(html: str, code: str) -> list[list[str]]:
    page = _Post()
    page.feed(html)
    page.close()
    if page.permalinks and page.permalinks != {code}:
        raise MediaError(_UNAVAILABLE)
    if not page.permalinks:
        return []
    if page.clips:
        if len(page.clips) > 20 or not all(page.clips):
            raise MediaError(_BAD_FILE)
        return page.clips
    return [page.preview] if page.preview else []


async def _sources(client: httpx.AsyncClient, link: str) -> list[list[str]]:
    code = _code(link)
    if not code or not link.startswith(THREADS):
        raise MediaError(_UNAVAILABLE)
    for address in (link + "/embed/", link):
        try:
            final, html = await _page(client, address, _PAGES)
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404 and address != link:
                continue
            raise
        if urlsplit(final).path.startswith(("/login", "/accounts/", "/challenge/")):
            raise MediaError(_LOGIN)
        if _code(final) != code:
            raise MediaError(_UNAVAILABLE)
        clips = parse_threads(html, code)
        if clips:
            return clips
    raise MediaError(_NO_VIDEO)


async def _fetch(client, urls: list[str], path: Path) -> str:
    for url in urls[:2]:
        try:
            await _file(client, url, _IG_CDN, path, "video", THREADS)
            await verify_public_video(path)
            return url
        except _Oversize:
            raise
        except httpx.HTTPStatusError as error:
            if error.response.status_code in (401, 403, 429):
                raise
        except (MediaError, httpx.TransportError, ValueError, TimeoutError):
            pass
        path.unlink(missing_ok=True)
    raise MediaError(_BAD_FILE)


async def download_threads(
    link: str, folder: Path, encoder: asyncio.Lock, *,
    on_compress: Callable[[], Awaitable[None]], on_source: Callable[[str], None],
) -> list[Path]:
    """Download each distinct attachment once and preserve the published order."""
    stage = "page"
    files = []
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(22, connect=8),
                                     verify=ssl.create_default_context()) as client:
            clips = await _sources(client, link)
            stage = "file"
            for index, urls in enumerate(clips, 1):
                path = folder / f"threads-{index:02d}.mp4"
                selected = await _fetch(client, urls, path)
                if len(clips) == 1:
                    if path.stat().st_size <= MAX_BYTES:
                        on_source(selected)
                    await prepare_video(path, on_compress=on_compress)
                elif path.stat().st_size > MAX_BYTES:
                    async with encoder:
                        await prepare_video(path)
                files.append(path)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError) as error:
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
        print(f"media site=Threads step={stage} status={status}", flush=True)
        if status == 429:
            raise MediaError("Threads ограничил частоту запросов. Попробуй позже.") from None
        if status in (401, 403):
            raise MediaError("Threads отказал серверу в доступе. Проверь, открыт ли пост.") from None
        raise MediaError(_UNAVAILABLE if stage == "page" else _BAD_FILE) from None
    print(f"media site=Threads videos={len(files)} status=ok", flush=True)
    return files
