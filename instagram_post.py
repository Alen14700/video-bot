"""Read the public Instagram post, keeping every slide in the published order."""

from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit

import httpx

from links import extract_link
from media import MediaError

INCOMPLETE = (
    "Instagram не показал все элементы этой публикации. "
    "Проверь, открывается ли она без входа, или попробуй позже."
)
# A public embed stores a JSON string inside a JS call. Decode just the
# embedded data objects, never execute JavaScript or parse the visible caption.
_DATA = re.compile(r'"(contextJSON|shortcode_media|xdt_shortcode_media|if_not_gated_logged_out)"\s*:\s*')
_DECODER = json.JSONDecoder()


class MissingVideoUrl(MediaError):
    """A matching video was identified, but the widget supplied only a poster."""


class _PhotoEmbed(HTMLParser):
    """A single-photo embed can have contextJSON:null and no structured media."""

    def __init__(self, code: str):
        super().__init__()
        self.target = f"https://www.instagram.com/p/{code}/"
        self.depth = 0
        self.urls: list[str] = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "div":
            if "data-media-type" in attrs:
                # Sidecars and video embeds have the very same image tag as
                # a photo post. Their image is just a preview and must be ignored.
                self.depth = 0
                if (attrs["data-media-type"] == "GraphImage"
                        and extract_link(attrs.get("data-permalink") or "") == self.target):
                    self.depth = 1
            elif self.depth:
                self.depth += 1
        if not self.depth or tag != "img" or self.urls:
            return
        if "EmbeddedMediaImage" not in (attrs.get("class") or "").split():
            return
        # HTMLParser decodes &amp; exactly once, preserving signed CDN queries.
        widths = re.findall(r"(https://[^\s]+)\s+(\d{1,6})w(?:\s*,|\s*$)",
                            attrs.get("srcset") or "")
        urls = [url for url, _ in sorted(widths, key=lambda pair: int(pair[1]), reverse=True)]
        src = attrs.get("src") or ""
        if src.startswith("https://"):
            urls.insert(1, src)
        self.urls = list(dict.fromkeys(urls))

    def handle_endtag(self, tag):
        if tag == "div" and self.depth:
            self.depth -= 1


def _payloads(html: str):
    for match in _DATA.finditer(html):
        try:
            obj, _ = _DECODER.raw_decode(html, match.end())
            if match[1] == "contextJSON":
                if isinstance(obj, str):
                    obj = json.loads(obj)
                context = obj.get("context") or {}
                if context.get("copyright_blocked") or context.get("is_private"):
                    raise MediaError(INCOMPLETE)
                data = obj["gql_data"]
                obj = data.get("shortcode_media") or data.get("xdt_shortcode_media")
                if (isinstance(obj, dict) and not obj.get("shortcode") and not obj.get("code")
                        and context.get("shortcode")):
                    obj = {**obj, "shortcode": context["shortcode"]}
            if isinstance(obj, dict):
                yield obj
        except (KeyError, AttributeError, ValueError, TypeError, RecursionError):
            continue


def _variants(items, key: str) -> list[str]:
    if not isinstance(items, list):
        return []
    def width(v):
        size = v.get("config_width") or v.get("width")
        return size if isinstance(size, int) else 0
    # Prefer the largest version. Keep mirrors as alternatives for expiring URLs.
    ordered = sorted((item for item in items if isinstance(item, dict)), key=width, reverse=True)
    return [entry.get(key) for entry in ordered]


def _slide(node: dict) -> tuple[str, list[str]]:
    if not isinstance(node, dict) or node.get("copyright_blocked") or node.get("is_private"):
        raise MediaError(INCOMPLETE)
    video = (node.get("is_video") or node.get("media_type") in (2, "2")
             or node.get("video_versions") or node.get("video_url")
             or "Video" in str(node.get("__typename", "")))
    if video:
        # A video's display_url is only its poster. Never send it as a slide.
        urls = [node.get("video_url"), *_variants(node.get("video_versions"), "url")]
    else:
        images = node.get("image_versions2")
        versions = images.get("candidates") if isinstance(images, dict) else None
        urls = [node.get("display_url"), *_variants(versions, "url"),
                *_variants(node.get("display_resources"), "src")]
    choices = list(dict.fromkeys(u for u in urls if isinstance(u, str) and u.startswith("https://")))
    if not choices:
        if video:
            raise MissingVideoUrl(INCOMPLETE)
        raise MediaError(INCOMPLETE)
    return ("video" if video else "photo", choices)


def parse_instagram(
    html: str, code: str, *, include_single_video: bool = False,
) -> list[tuple[str, list[str]]] | None:
    """By default leave standalone videos to the primary downloader."""
    other_post = False
    for post in _payloads(html):
        if (post.get("shortcode") or post.get("code")) != code:
            other_post |= bool(post.get("shortcode") or post.get("code"))
            continue
        if post.get("copyright_blocked") or post.get("is_private"):
            raise MediaError(INCOMPLETE)
        for account in (post.get("owner"), post.get("user")):
            if isinstance(account, dict) and account.get("is_private"):
                raise MediaError(INCOMPLETE)
        sidecar = post.get("edge_sidecar_to_children")
        if isinstance(sidecar, dict):
            edges = sidecar.get("edges")
            if not isinstance(edges, list):
                raise MediaError(INCOMPLETE)
            nodes = [edge.get("node") if isinstance(edge, dict) else None for edge in edges]
            count = sidecar.get("count")
        elif (post.get("carousel_media") is not None or post.get("media_type") in (8, "8")
              or "Sidecar" in str(post.get("__typename"))):
            nodes = post.get("carousel_media")
            count = post.get("carousel_media_count")
        else:
            if not include_single_video and (
                post.get("is_video") or post.get("media_type") in (2, "2") or post.get("video_url")
            ):
                return []
            return [_slide(post)]
        if (not isinstance(nodes, list) or len(nodes) < 2
                or (count is not None and str(count) != str(len(nodes)))):
            raise MediaError(INCOMPLETE)
        return [_slide(node) for node in nodes]
    if include_single_video and other_post:
        raise MediaError(INCOMPLETE)
    if "GraphImage" in html and "EmbeddedMediaImage" in html:
        photo = _PhotoEmbed(code)
        photo.feed(html)
        photo.close()
        if photo.urls:
            return [("photo", photo.urls)]
    return None


async def instagram_post(
    link: str, get_page: Callable[[str], Awaitable[tuple[str, str]]], *, carousel_hint: bool = False,
) -> list[tuple[str, list[str]]] | None:
    code = urlsplit(link).path.strip("/").split("/")[-1]
    # The widget often contains the full sidecar where the post HTML only
    # contains its cover. A second representation can recover incomplete data.
    known_album = carousel_hint
    for url in (link + "embed/", link + "embed/captioned/", link):
        try:
            _, html = await get_page(url)
        except (httpx.HTTPError, TimeoutError, MediaError):
            continue
        known_album |= "GraphSidecar" in html or '"isSidecar":true' in html
        try:
            result = parse_instagram(html, code)
        except MediaError:
            known_album = True
            continue
        if result is not None:
            if known_album and len(result) < 2:
                continue
            return result or None
    if known_album:
        raise MediaError(INCOMPLETE)
    return None
