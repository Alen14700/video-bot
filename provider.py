"""Resolve a public post through OGInstagram and stream a whole MP4 from Meta."""

import re
import ssl
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx


class ProviderError(Exception):
    """Fixed error codes only. Third-party URLs and response bodies are private."""


def resolver_url(link: str) -> str:
    # Accept canonical public post IDs only. Never forward tracking parameters,
    # Instagram share codes, private long links or arbitrary user-supplied hosts.
    post = re.fullmatch(
        r"https://www\.instagram\.com/(p|reels?|tv)/([A-Za-z0-9_-]{1,28})/?", link
    )
    if not post:
        raise ProviderError("unsupported")
    kind = "reel" if post[1] == "reels" else post[1]
    return f"https://d.oginstagram.com/{kind}/{post[2]}/"


def _cdn_url(location: str) -> str:
    if not location or len(location) > 16384 or "\\" in location or not location.isascii():
        raise ProviderError("redirect")
    if any(ord(c) <= 32 or ord(c) == 127 for c in location):
        raise ProviderError("redirect")
    try:
        target = urlsplit(location)
    except ValueError:
        raise ProviderError("redirect") from None
    if (target.scheme != "https" or target.fragment or not target.path
            or not re.fullmatch(r"(?:[A-Za-z0-9-]+\.)+(?:cdninstagram\.com|fbcdn\.net)", target.netloc)):
        raise ProviderError("redirect")
    return location


def _status(code: int) -> None:
    if code == 429:
        raise ProviderError("rate_limit")
    if code in {401, 403, 404, 410, 451}:
        raise ProviderError("unavailable")
    if code != 200:
        raise ProviderError("upstream")


async def _stream(client: httpx.AsyncClient, url: str, path: Path, limit: int) -> None:
    for _ in range(3):
        async with client.stream("GET", _cdn_url(url)) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            _status(response.status_code)
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if mime not in {"video/mp4", "application/octet-stream"}:
                raise ProviderError("not_video")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ProviderError("not_video")
            size = response.headers.get("content-length")
            if size is not None:
                if not re.fullmatch(r"[0-9]{1,16}", size):
                    raise ProviderError("size")
                if int(size) > limit:
                    raise ProviderError("too_large")
            written = 0
            with path.open("xb") as out:
                async for chunk in response.aiter_bytes(64 * 1024):
                    if written + len(chunk) > limit:
                        raise ProviderError("too_large")
                    if not written and chunk[4:8] != b"ftyp":
                        raise ProviderError("not_video")
                    out.write(chunk)
                    written += len(chunk)
            if not written or (size is not None and written != int(size)):
                raise ProviderError("incomplete")
            return
    raise ProviderError("redirect")


async def fetch_mp4(link: str, path: Path, limit: int) -> None:
    """Follow only the documented direct-media redirect and trusted CDN hops."""
    resolver = resolver_url(link)
    partial = path.with_suffix(".part")
    try:
        async with httpx.AsyncClient(
            verify=ssl.create_default_context(), timeout=httpx.Timeout(15, connect=8),
            follow_redirects=False, headers={"Accept-Encoding": "identity", "User-Agent": "VideoBot/1.0"},
        ) as client:
            response = await client.head(resolver)
            if not response.is_redirect:
                _status(response.status_code)
                raise ProviderError("no_media")
            target = _cdn_url(response.headers.get("location", ""))
            client.cookies.clear()
            await _stream(client, target, partial, limit)
        partial.replace(path)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise ProviderError("network") from None
    finally:
        partial.unlink(missing_ok=True)
