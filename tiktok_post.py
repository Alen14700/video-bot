"""Read an ordered photo post from TikTok's public page, without a login."""

from collections.abc import Awaitable, Callable
from html import unescape
import json
import re
from urllib.parse import urlsplit

import httpx

from links import extract_link
from media import MediaError

_SCRIPT = re.compile(
    r"""<script\b[^>]*\sid\s*=\s*["'](?:__UNIVERSAL_DATA_FOR_REHYDRATION__|SIGI_STATE|"""
    r"""sigi-persisted-data|__NEXT_DATA__)["'][^>]*>(.*?)</script\s*>""",
    re.I | re.S,
)
_POST_ID = re.compile(r"/(?:photo|video)/([0-9]{1,20})/?$")
_TIKTOK = {"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
_INCOMPLETE = (
    "TikTok не отдал все элементы публикации. Проверь, что она открывается без входа, "
    "или попробуй позже."
)


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def _post_id(url: str) -> str | None:
    match = _POST_ID.search(urlsplit(url).path)
    return match[1] if match else None


def _canonical(page: str) -> str | None:
    for tag in re.findall(r"<(?:link|meta)\s+[^>]{1,2048}>", page, re.I):
        attrs = {k.lower(): unescape(v) for k, _, v in
                 re.findall(r"""(\w+)\s*=\s*(["'])(.*?)\2""", tag, re.S)}
        if attrs.get("rel") == "canonical" or attrs.get("property") == "og:url":
            raw = attrs.get("href") or attrs.get("content") or ""
            url = extract_link(raw)
            if url and urlsplit(url).hostname in _TIKTOK and _post_id(url):
                return url
    return None


def _entries(data: dict, post_id: str):
    scope = _obj(data.get("__DEFAULT_SCOPE__"))
    for section in (scope.get("webapp.video-detail"), scope.get("webapp.photo-detail"),
                    _obj(data.get("props")).get("pageProps"), data):
        part = _obj(section)
        if part.get("statusCode") not in (None, 0, "0"):
            continue
        info = _obj(part.get("itemInfo"))
        yield info.get("itemStruct")
        yield part.get("itemStruct")
        yield part.get("aweme_detail")
        yield part
        for key in ("item_list", "itemList", "aweme_details"):
            if isinstance(part.get(key), list):
                yield from part[key]
    module = _obj(_obj(data.get("ItemModule")).get(post_id))
    if module:
        # The legacy module may identify its item only by the dictionary key.
        yield {"id": post_id, **module}


def _items(page: str, post_id: str):
    # Only accept the requested ID, even for mobile pages containing a feed.
    blocks = ([page] if page.lstrip().startswith("{")
              else (match[1] for match in _SCRIPT.finditer(page)))
    for block in blocks:
        try:
            data = _obj(json.loads(block))
        except (ValueError, RecursionError):
            continue
        for candidate in _entries(data, post_id):
            item = _obj(candidate)
            ids = [str(item[k]) for k in ("id", "aweme_id", "itemId", "item_id") if k in item]
            if ids and all(value == post_id for value in ids):
                yield item


def _urls(*addresses) -> list[str]:
    result = {}
    for addr in addresses:
        if isinstance(addr, dict):
            addr = addr.get("urlList") or addr.get("UrlList") or addr.get("url_list") or addr.get("url")
        for value in addr if isinstance(addr, list) else [addr]:
            if isinstance(value, dict):
                value = value.get("src") or value.get("url")
            if isinstance(value, str) and value.startswith("https://"):
                result[value] = None
    return list(result)


def _slide(value) -> tuple[str, list[str]]:
    slide = _obj(value)
    # Only inspect a slide's own video. The top-level video/music fields on a
    # slideshow often describe the soundtrack or a poster, not an extra slide.
    video = _obj(slide.get("video"))
    clips = _urls(video.get("playAddr"), video.get("play_addr"), video.get("downloadAddr"),
                  video.get("download_addr"), slide.get("videoURL"), slide.get("videoUrl"))
    if clips:
        return "video", clips
    photos = _urls(slide.get("imageURL"), slide.get("imageUrl"), slide.get("image_url"),
                   slide.get("displayImage"), slide.get("display_image"),
                   slide.get("originImage"), slide.get("origin_image"),
                   slide.get("image"), slide.get("urlList"), slide.get("url_list"),
                   slide.get("url"), value if isinstance(value, str) else None)
    if not photos:
        raise MediaError(_INCOMPLETE)
    return "photo", photos


def _slides(post) -> list[tuple[str, list[str]]]:
    data = _obj(post)
    images = post if isinstance(post, list) else data.get("images")
    if images is None:
        # Only use an explicitly declared image in an image post. Never pick
        # the video's cover, the author's avatar, or a sharing preview.
        images = [data]
    count = data.get("imageCount", data.get("image_count"))
    if (not isinstance(images, list) or not images
            or (count is not None and str(count) != str(len(images)))):
        raise MediaError(_INCOMPLETE)
    return [_slide(image) for image in images]


async def tiktok_post(
    link: str, get_page: Callable[[str], Awaitable[tuple[str, str]]], *, probe_video: bool = False,
) -> list[tuple[str, list[str]]] | None:
    """Return slides, or None for the existing single-video downloader."""
    url = urlsplit(link)
    if url.hostname not in _TIKTOK:
        return None
    if not probe_video and url.path.startswith("/@") and "/video/" in url.path:
        return None

    known_photo = "/photo/" in url.path
    post_id = _post_id(link)
    target = link
    # A short link can lead to /photo/ with only the TikTok UI. The public
    # /video/ page for the same ID can contain the complete imagePost data.
    visited = set()
    for _ in range(3):
        visited.add(target)
        try:
            final_url, page = await get_page(target)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, MediaError):
            break
        if urlsplit(final_url).hostname not in _TIKTOK:
            break
        canonical = _canonical(page)
        final_id = _post_id(final_url)
        post_id = post_id or final_id or (canonical and _post_id(canonical))
        if not post_id or (final_id and final_id != post_id):
            break
        if canonical and _post_id(canonical) != post_id:
            canonical = None
        known_photo |= any("/photo/" in urlsplit(u).path for u in (final_url, canonical) if u)
        for item in _items(page, post_id):
            for key in ("imagePost", "imagePostInfo", "image_post_info"):
                post = item.get(key)
                if post is None:
                    continue
                known_photo = True
                try:
                    return _slides(post)
                except MediaError:
                    # A second embedded representation may contain every slide.
                    continue
        if not known_photo:
            break
        final = extract_link(final_url)
        if final:
            visited.add(final)
        if canonical and canonical not in visited:
            target = canonical
            continue
        photo_link = next((u for u in (final, canonical, link)
                           if u and "/photo/" in u and _post_id(u) == post_id), None)
        if not photo_link:
            break
        target = photo_link.replace("/photo/", "/video/", 1)
        if target in visited:
            break
    if known_photo:
        raise MediaError(_INCOMPLETE)
    return None
