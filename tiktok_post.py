"""Read an ordered photo post from TikTok's public page, without a login."""

from collections.abc import Awaitable, Callable
import json
import re
from urllib.parse import urlsplit

import httpx

from media import MediaError

_SCRIPT = re.compile(
    r"""<script\b[^>]*\sid\s*=\s*["'](?:__UNIVERSAL_DATA_FOR_REHYDRATION__|SIGI_STATE|"""
    r"""sigi-persisted-data|__NEXT_DATA__)["'][^>]*>(.*?)</script\s*>""",
    re.I | re.S,
)
_POST_ID = re.compile(r"/(?:photo|video)/([0-9]{1,20})/?$")
_INCOMPLETE = (
    "TikTok не отдал все элементы публикации. Проверь, что она открывается без входа, "
    "или попробуй позже."
)


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def _items(page: str, post_id: str | None):
    # Restrict lookups to the detail section or the requested item. A page can
    # also include unrelated posts from the recommendation feed.
    for match in _SCRIPT.finditer(page):
        try:
            data = _obj(json.loads(match[1]))
        except (ValueError, RecursionError):
            continue
        scope = _obj(data.get("__DEFAULT_SCOPE__"))
        for entry in (scope.get("webapp.video-detail"), scope.get("webapp.photo-detail"),
                      _obj(data.get("props")).get("pageProps")):
            info = _obj(_obj(entry).get("itemInfo"))
            item = _obj(info.get("itemStruct"))
            if item and (not post_id or str(item.get("id", post_id)) == post_id):
                yield item
        if post_id:
            item = _obj(_obj(data.get("ItemModule")).get(post_id))
            if item and str(item.get("id", post_id)) == post_id:
                yield item


def _urls(*addresses) -> list[str]:
    result = {}
    for addr in addresses:
        if isinstance(addr, dict):
            addr = addr.get("urlList") or addr.get("UrlList") or addr.get("url_list") or addr.get("url")
        for value in addr if isinstance(addr, list) else [addr]:
            if isinstance(value, dict):
                value = value.get("src")
            if isinstance(value, str) and value.startswith("https://"):
                result[value] = None
    return list(result)


def _slide(value) -> tuple[str, list[str]]:
    slide = _obj(value)
    # Only inspect a slide's own video. The top-level video/music fields on a
    # slideshow often describe the soundtrack or a poster, not an extra slide.
    video = _obj(slide.get("video"))
    clips = _urls(video.get("playAddr"), video.get("play_addr"), video.get("downloadAddr"),
                  slide.get("videoURL"), slide.get("videoUrl"))
    if clips:
        return "video", clips
    photos = _urls(slide.get("imageURL"), slide.get("imageUrl"), slide.get("displayImage"),
                   slide.get("display_image"), slide.get("originImage"), slide.get("urlList"))
    if not photos:
        raise MediaError(_INCOMPLETE)
    return "photo", photos


async def tiktok_post(
    link: str, get_page: Callable[[str], Awaitable[tuple[str, str]]],
) -> list[tuple[str, list[str]]] | None:
    """Return slides, or None for the existing single-video downloader."""
    url = urlsplit(link)
    if url.hostname not in {"tiktok.com", "www.tiktok.com", "m.tiktok.com",
                            "vm.tiktok.com", "vt.tiktok.com"}:
        return None
    if url.path.startswith("/@") and "/video/" in url.path:
        return None

    known_photo = "/photo/" in url.path
    try:
        final_url, page = await get_page(link)
    except (httpx.HTTPError, TimeoutError, MediaError):
        if known_photo:
            raise MediaError(_INCOMPLETE) from None
        return None

    path = urlsplit(final_url).path
    known_photo = known_photo or "/photo/" in path
    match = _POST_ID.search(url.path) or _POST_ID.search(path)
    post_id = match[1] if match else None
    for item in _items(page, post_id):
        post = item.get("imagePost") or item.get("image_post_info")
        if post is None:
            continue
        known_photo = True
        images = _obj(post).get("images")
        if not isinstance(images, list) or not images:
            continue
        count = post.get("imageCount") or post.get("image_count")
        if count is not None and str(count) != str(len(images)):
            continue
        try:
            return [_slide(image) for image in images]
        except MediaError:
            # A second embedded representation may contain all the slides.
            continue
    if known_photo:
        raise MediaError(_INCOMPLETE)
    return None
