"""Resolve exactly one current Instagram story from its public URL."""

import json
import re
import time
from urllib.parse import urlsplit

import httpx

from instagram_post import _slide
from media import MediaError

_UNAVAILABLE = (
    "Instagram не показал эту сторис без входа. Возможно, она уже исчезла "
    "или доступна только зрителям с аккаунтом. Проверь ссылку на конкретную сторис."
)
_PRIVATE = "Эта сторис доступна ограниченному кругу зрителей. Бот работает только с открытыми историями."
_EXPIRED = "Срок действия этой сторис истёк."
_LIMITED = "Instagram временно ограничил запросы к сторис. Попробуй ещё раз позже."
_DECODER = json.JSONDecoder()
_OBJECT = re.compile(r'"(user|reels_media|reels|reel|story|story_item|xdt_api__v1__feed__reels_media)"\s*:\s*(?=[\[{])')


def _objects(page):
    for match in _OBJECT.finditer(page):
        try:
            yield match[1], _DECODER.raw_decode(page, match.end())[0]
        except (ValueError, RecursionError):
            continue


def _id(obj):
    return str(obj.get("pk") or obj.get("id") or obj.get("media_id") or "").split("_")[0]


def _public(node):
    if (node.get("is_private") or node.get("is_close_friends")
            or node.get("audience") in ("besties", "close_friends")
            or node.get("copyright_blocked")):
        raise MediaError(_PRIVATE)


def _matches(owner, username, uid):
    if not isinstance(owner, dict):
        return False
    name = str(owner.get("username") or "").lower()
    if (name and name != username) or (uid and _id(owner) and uid != _id(owner)):
        return False
    return bool(name or (uid and uid == _id(owner)))


def _extract(payload, username, uid, requested):
    if isinstance(payload, dict):
        if "reels" in payload or "reels_media" in payload:
            for field in ("reels", "reels_media"):
                result = _extract(payload.get(field), username, uid, requested)
                if result:
                    return result
            return None
        if uid and uid in payload:
            payload = payload[uid]
    for reel in payload if isinstance(payload, list) else [payload]:
        if not isinstance(reel, dict):
            continue
        owner = reel.get("user") or reel.get("owner") or {}
        if owner and not _matches(owner, username, uid):
            continue
        if not owner and "items" in reel and _id(reel) and uid and _id(reel) != uid:
            continue
        items = reel.get("items", [reel])
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or _id(item) != requested:
                continue
            user = item.get("user") or item.get("owner") or owner
            if not _matches(user, username, uid):
                if user or not uid or _id(reel) != uid:
                    continue
            for obj in (reel, owner, item, user):
                _public(obj)
            expiry = item.get("expiring_at") or item.get("expires_at")
            if expiry and str(expiry).isdigit() and int(expiry) <= time.time():
                raise MediaError(_EXPIRED)
            if item.get("media_type") in (2, "2") or item.get("is_video"):
                if not (item.get("video_url") or item.get("video_versions")):
                    raise MediaError("Instagram не отдал видео этой сторис. Попробуй позже.")
            if item.get("image_versions2") or item.get("display_url") or item.get("video_versions") or item.get("video_url"):
                return _slide(item)
    return None


async def instagram_story(link, get_page):
    _, name, requested = urlsplit(link).path.strip("/").split("/")
    name = name.lower()
    try:
        final, html = await get_page(link)
        if urlsplit(final).path.rstrip("/") != urlsplit(link).path.rstrip("/"):
            raise MediaError(_UNAVAILABLE)
        uid = None
        data = list(_objects(html))
        for key, user in data:
            if key != "user" or not _matches(user, name, None):
                continue
            _public(user)
            if re.fullmatch(r"[1-9][0-9]{0,19}", _id(user)):
                uid = _id(user)
                break
        # og:image on a story page is generally the author's avatar.
        for key, payload in data:
            if key != "user":
                result = _extract(payload, name, uid, requested)
                if result:
                    return result
        if uid:
            endpoint = f"https://www.instagram.com/api/v1/feed/reels_media/?reel_ids={uid}"
            target, body = await get_page(endpoint, headers={
                "X-IG-App-ID": "936619743392459", "Referer": link, "Accept": "application/json",
            })
            if "/accounts/login" in target:
                raise MediaError(_UNAVAILABLE)
            feed = json.loads(body)
            result = _extract(feed, name, uid, requested)
            if result:
                return result
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 429:
            raise MediaError(_LIMITED) from None
        raise MediaError(_UNAVAILABLE) from None
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RecursionError):
        raise MediaError(_UNAVAILABLE) from None
    raise MediaError(_UNAVAILABLE)
