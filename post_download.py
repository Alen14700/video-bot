"""Fetch public posts by slide, without exposing their URLs in logs or errors."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import ssl
from urllib.parse import urljoin, urlsplit

import httpx

from instagram_post import MissingVideoUrl, instagram_post, parse_instagram
from links import extract_link
from media import (
    MAX_BYTES, MAX_INPUT_BYTES, SAVE_HINT, SHARE, TOO_BIG, MediaError, prepare_video,
    resolve_share, verify_public_video,
)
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
_PUBLIC_UNAVAILABLE = (
    "Instagram не отдал ролик серверу даже через публичный плеер. "
    "Проверь, открывается ли ссылка без входа, или попробуй позже."
)


class _Oversize(MediaError):
    """Separate a size limit from an invalid or unavailable file."""


def is_candidate(link: str, *, probe_video: bool = False) -> bool:
    url = urlsplit(link)
    if url.hostname in _IG_PAGES:
        return url.path.startswith(("/p/", "/share/"))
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


def direct_video_url(link: str, url: str) -> bool:
    """Allow Telegram to fetch unmodified MP4s only from known platform CDNs."""
    if not url or len(url) > 4096 or not url.isascii() or "#" in url or any(
            ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        return False
    host = urlsplit(link).hostname
    if host in _IG_PAGES or host == "www.threads.com":
        domains = _IG_CDN
    elif host == "www.pinterest.com":
        domains = ("pinimg.com",)
    elif host in _TT_PAGES:
        domains = tuple(d for d in _TT_CDN if d != "tiktok.com")
    else:
        return False
    if not _allowed(url, domains, True):
        return False
    parsed = urlsplit(url)
    return bool(re.fullmatch(r"[A-Za-z0-9.-]+", parsed.netloc)
                and parsed.path.lower().endswith(".mp4"))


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


async def _page(client: httpx.AsyncClient, url: str, domains: tuple[str, ...]) -> tuple[str, str]:
    data = bytearray()
    async with asyncio.timeout(16):
        async with _get(client, url, domains) as response:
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
            identity = response.headers.get("content-encoding", "identity").lower() == "identity"
            if length.isdecimal() and int(length) > limit:
                raise _Oversize(TOO_BIG if kind == "video" else _INVALID)
            with path.open("wb") as output:
                async for chunk in response.aiter_bytes(128 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise _Oversize(TOO_BIG if kind == "video" else _INVALID)
                    output.write(chunk)
    if not size or (identity and length.isdecimal() and int(length) != size):
        raise MediaError(_INVALID)
    if kind == "video":
        with path.open("rb") as source:
            header = source.read(16)
        if header[4:8] != b"ftyp" or header[8:12] in (b"M4A ", b"avif", b"heic"):
            raise MediaError(_INVALID)


class BackupAvailable(MediaError):
    """Only a public Reel may be submitted to an external service, on request."""


def _backup_code(link: str) -> str | None:
    # Never pass a share token, a private long URL, or tracking parameters.
    match = re.fullmatch(r"https://www\.instagram\.com/reels?/([A-Za-z0-9_-]{1,28})/", link)
    return match[1] if match else None


async def _widget_urls(client: httpx.AsyncClient, code: str) -> list[str]:
    widget = f"https://www.instagram.com/p/{code}/embed/"
    for layout, suffix in (("embed", ""), ("captioned", "captioned/")):
        final, html = await _page(client, widget + suffix, _IG_PAGES)
        log = f"media site=Instagram source={layout} step=metadata"
        if urlsplit(final).path.startswith(("/accounts/", "/challenge/", "/checkpoint/")):
            print(f"{log} status=login", flush=True)
            raise MediaError(_PUBLIC_UNAVAILABLE)
        try:
            items = parse_instagram(html, code, include_single_video=True)
        except MissingVideoUrl:
            print(f"{log} status=poster_only", flush=True)
            continue
        except MediaError:
            print(f"{log} status=restricted_or_mismatch", flush=True)
            raise MediaError(_PUBLIC_UNAVAILABLE) from None
        if items is None:
            if (re.search(r'(?i)<form\b[^>]*\baction=["\'][^"\']*/accounts/login/', html)
                    or re.fullmatch(r"(?is)(?:\s*<[^>]+>)*\s*log in\s*(?:<[^>]+>\s*)*", html)):
                print(f"{log} status=login", flush=True)
                raise MediaError(_PUBLIC_UNAVAILABLE)
            if "GraphSidecar" in html or '"isSidecar":true' in html:
                print(f"{log} status=album", flush=True)
                raise MediaError(_PUBLIC_UNAVAILABLE)
            print(f"{log} status=no_data", flush=True)
            continue
        if len(items) != 1 or items[0][0] != "video":
            print(f"{log} status=not_single_video", flush=True)
            raise MediaError(_PUBLIC_UNAVAILABLE)
        urls = [u for u in items[0][1] if _allowed(u, _IG_CDN, True)]
        if not urls:
            print(f"{log} status=invalid_host", flush=True)
            raise MediaError(_PUBLIC_UNAVAILABLE)
        print(f"{log} status=ok", flush=True)
        return urls[:2]
    return []


_FX_ROOT = "https://ig.mynameistito.com"
_FX_AGENT = "VideoBot/3.0 (Open Graph metadata)"
_FX_FIELDS = ("og:video:secure_url", "og:video", "og:video:url", "twitter:player:stream")


class _FxError(MediaError):
    """Fixed user-safe reason and a log label without external URLs."""

    def __init__(self, reason: str):
        self.reason = reason
        messages = {
            "poster_only": (
                "FxInstagram получил только обложку. Само видео недоступно боту. " + SAVE_HINT
            ),
            "mismatch": "FxInstagram вернул данные другой публикации. Я остановил загрузку.",
            "unsafe_url": "FxInstagram вернул неподходящий адрес файла. Я остановил загрузку.",
            "missing_video": "FxInstagram не нашёл видео в этой публикации. " + SAVE_HINT,
            "bad_page": "FxInstagram не вернул данные публикации в ожидаемом формате.",
        }
        super().__init__(messages[reason])


def _fx_media_url(url: str) -> bool:
    # The file will still undergo MP4 and FFmpeg checks. Telegram's URL
    # delivery restrictions apply later, separately from local downloading.
    if (not url or len(url) > 16384 or not url.isascii() or "#" in url
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url)
            or not _allowed(url, _IG_CDN, True)):
        return False
    parsed = urlsplit(url)
    return bool(parsed.path.strip("/") and re.fullmatch(r"[a-zA-Z0-9.-]+", parsed.netloc))


class _FxPage(HTMLParser):
    """Read public metadata without executing scripts or following page links."""

    def __init__(self):
        super().__init__()
        self.tags: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            values = dict(attrs)
            prop = (values.get("property") or values.get("name") or "").lower()
            if prop in (*_FX_FIELDS, "og:url", "og:video:type", "og:image",
                        "twitter:player:stream:content_type") and values.get("content"):
                self.tags.setdefault(prop, values["content"].strip())


async def _fx_direct(client: httpx.AsyncClient, code: str, poster: bool) -> str:
    """Resolve only the documented direct route for this exact public Reel."""
    video = f"{_FX_ROOT}/videos/{code}/0"
    image = f"{_FX_ROOT}/images/{code}/0"
    target = f"{_FX_ROOT}/reel/{code}/?direct=1"
    async with asyncio.timeout(16):
        for method in ("GET", "HEAD"):
            async with client.stream(method, target, headers={"User-Agent": _FX_AGENT},
                                     follow_redirects=False) as response:
                if not response.is_redirect:
                    response.raise_for_status()
                    raise _FxError("poster_only" if poster else "missing_video")
                location = response.headers.get("location", "")
                if not location or "\\" in location:
                    raise _FxError("unsafe_url")
                destination = urljoin(target, location)
            client.cookies.clear()
            if destination == image:
                raise _FxError("poster_only")
            if method == "GET" and destination == video:
                target = video
                continue
            if not _fx_media_url(destination):
                raise _FxError("unsafe_url")
            print("media site=Instagram source=fxinstagram step=direct status=ok", flush=True)
            return destination
    raise _FxError("missing_video")


async def _backup_url(client: httpx.AsyncClient, code: str) -> str:
    # Only the public shortcode is sent once the user taps the backup command.
    headers = {"User-Agent": _FX_AGENT, "Accept": "text/html"}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,28}", code):
        raise _FxError("mismatch")
    page = _FxPage()
    async with asyncio.timeout(18):
        async with client.stream("GET", f"{_FX_ROOT}/reel/{code}/",
                                 headers=headers, follow_redirects=False) as response:
            response.raise_for_status()
            if not response.headers.get("content-type", "").lower().startswith("text/html"):
                raise _FxError("bad_page")
            raw = bytearray()
            async for chunk in response.aiter_bytes(32768):
                if len(raw) + len(chunk) > 512_000:
                    raise _FxError("bad_page")
                raw.extend(chunk)
    client.cookies.clear()
    page.feed(raw.decode("utf-8", errors="replace"))
    page.close()
    original = re.split(r"[?#]", page.tags.get("og:url", ""), maxsplit=1)[0]
    match = re.fullmatch(
        r"https://(?:www\.)?instagram\.com/(?:[\w.]{1,30}/)?(?:reels?|p)/([\w-]{1,28})/?",
        original, re.ASCII,
    )
    if not match or match[1] != code:
        raise _FxError("mismatch" if original else "bad_page")
    invalid = False
    for field in _FX_FIELDS:
        url = page.tags.get(field, "")
        if not url:
            continue
        type_field = "twitter:player:stream:content_type" if field.startswith("twitter:") else "og:video:type"
        mime = page.tags.get(type_field, "").partition(";")[0].strip().lower()
        if _fx_media_url(url) and mime in ("", "video/mp4", "application/octet-stream"):
            return url
        invalid = True
    if invalid:
        raise _FxError("unsafe_url")
    return await _fx_direct(client, code, bool(page.tags.get("og:image")))


async def download_public_video(
    link: str, folder: Path, *, on_compress: Callable[[], Awaitable[None]] | None = None,
    use_backup: bool = False,
    on_source: Callable[[str], None] | None = None,
) -> Path:
    """Fetch a verified public MP4. Third-party resolution is always opt-in."""
    match = re.fullmatch(r"https://www\.instagram\.com/(?:reels?|p|tv)/([A-Za-z0-9_-]{1,64})/", link)
    backup_code = _backup_code(link)
    if not match or (use_backup and not backup_code):
        raise MediaError(_PUBLIC_UNAVAILABLE)
    path = folder / "player.mp4"
    source = "fxinstagram" if use_backup else "embed"
    log = f"media site=Instagram source={source}"
    step = "page"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(22, connect=8),
                                     verify=ssl.create_default_context()) as client:
            if use_backup:
                urls = [await _backup_url(client, backup_code)]
            else:
                urls = await _widget_urls(client, match[1])
            if not urls:
                if backup_code:
                    raise BackupAvailable(_PUBLIC_UNAVAILABLE)
                raise MediaError(_PUBLIC_UNAVAILABLE)
            for index, url in enumerate(urls):
                try:
                    step = "file"
                    await _file(client, url, _IG_CDN, path, "video", "https://www.instagram.com/")
                    step = "verify"
                    await verify_public_video(path)
                    break
                except _Oversize:
                    raise
                except (MediaError, httpx.TransportError, TimeoutError, httpx.HTTPStatusError) as err:
                    path.unlink(missing_ok=True)
                    if isinstance(err, httpx.HTTPStatusError) and err.response.status_code < 500:
                        raise
                    if index + 1 == len(urls):
                        raise
                    print(f"{log} step={step} status=try_variant", flush=True)
    except (_Oversize, BackupAvailable):
        path.unlink(missing_ok=True)
        raise
    except _FxError as error:
        print(f"{log} step={step} status={error.reason}", flush=True)
        raise
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, MediaError) as error:
        path.unlink(missing_ok=True)
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else type(error).__name__
        print(f"{log} step={step} status={status}", flush=True)
        if status == 429:
            raise MediaError("Сервис ограничил частоту запросов. Попробуй позже.") from None
        if use_backup:
            if isinstance(error, httpx.NetworkError):
                reason = "FxInstagram" if step == "page" else "сервером Instagram"
                raise MediaError(f"Не удалось установить соединение с {reason}. Попробуй позже.") from None
            reason = {
                "page": "FxInstagram не вернул ссылку на этот ролик.",
                "file": "FxInstagram нашёл ролик, но сервер Instagram не отдал файл.",
                "verify": "Файл получен, но в нём не удалось прочитать видео.",
            }[step]
            if isinstance(status, int):
                reason += f" Ответ сервера — {status}."
            elif isinstance(error, (TimeoutError, httpx.TimeoutException)):
                reason += " Время ожидания истекло."
            raise MediaError(reason) from None
        if step in {"file", "verify"}:
            raise MediaError(
                "Публичный плеер Instagram показал ролик, но получить исправный MP4 не удалось. "
                "Попробуй позже."
            ) from None
        raise MediaError(_PUBLIC_UNAVAILABLE) from None
    print(f"{log} status=ok", flush=True)
    if on_source and path.stat().st_size <= MAX_BYTES:
        on_source(url)
    return await prepare_video(path, on_compress=on_compress)


def _pin_urls(html: str, link: str) -> list[str]:
    """Read a pin's own structured video data, never recommended pins or covers."""
    for script in re.finditer(
        r"""<script\b[^>]*\btype\s*=\s*["']application/ld\+json["'][^>]*>(.*?)</script\s*>""",
        html, re.I | re.S,
    ):
        try:
            obj = json.loads(script[1])
        except (ValueError, RecursionError):
            continue
        for item in obj if isinstance(obj, list) else [obj]:
            if not isinstance(item, dict) or item.get("@type") != "VideoObject":
                continue
            original, url = item.get("@id"), item.get("contentUrl")
            if not (isinstance(original, str) and original.startswith("https://")
                    and extract_link(original) == link and isinstance(url, str)):
                continue
            if direct_video_url(link, url):
                return [url]
            # A pin can list an HLS playlist in its JSON-LD and a progressive
            # MP4 in the page data. Only accept a published URL for the same
            # media identifier, never a thumbnail or a recommended pin.
            if not _allowed(url, ("pinimg.com",), True):
                continue
            video = re.search(r"/([0-9a-f]{32})\.m3u8$", urlsplit(url).path)
            if video:
                for field in re.finditer(r'"url"\s*:\s*("https://[^"]{1,4096}\.mp4(?:\?[^"]{0,2048})?")', html):
                    try:
                        candidate = json.loads(field[1])
                    except ValueError:
                        continue
                    if (direct_video_url(link, candidate)
                            and re.search(r"/" + video[1] + r"(?:_\d{2,4}w)?\.mp4$", urlsplit(candidate).path)):
                        return [candidate]
    return []


async def download_pin(link: str, folder: Path, *, on_compress, on_source) -> Path:
    """Fallback when a native Pinterest extractor reports no usable format."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(22, connect=8),
                                     verify=ssl.create_default_context()) as client:
            _, html = await _page(client, link, ("www.pinterest.com", "pinterest.com"))
            urls = _pin_urls(html, link)
            if not urls:
                raise MediaError("В этом пине не нашлось доступного видео. Пришли ссылку на видеопин.")
            path = folder / "pin.mp4"
            await _file(client, urls[0], ("pinimg.com",), path, "video", "https://www.pinterest.com/")
            await verify_public_video(path)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TimeoutError):
        raise MediaError("Не удалось получить видео с Pinterest. Проверь, доступен ли пин без входа.") from None
    if path.stat().st_size <= MAX_BYTES:
        on_source(urls[0])
    return await prepare_video(path, on_compress=on_compress)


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
        async def get_page(url):
            return await _page(client, url, pages)

        if instagram:
            slides = await instagram_post(link, get_page, carousel_hint=carousel_hint)
        else:
            slides = await tiktok_post(link, get_page, probe_video=probe_video)
        if not slides:
            return link, []
        await progress("Скачиваю фото…" if len(slides) == 1 and slides[0][0] == "photo"
                       else f"Скачиваю публикацию. Фото и видео — {len(slides)}.")
        # A post uses a single queue slot and a single in-flight download.
        # Stage the full post before sending any part to avoid missing slides.
        files = []
        for index, (kind, urls) in enumerate(slides, 1):
            path = await _slide(client, folder, index, kind, urls, cdn, referer, encoder)
            files.append((kind, path))
    return link, files
