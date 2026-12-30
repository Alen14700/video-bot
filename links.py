"""Pick a single public post URL from a message copied from a sharing dialog."""

import re


_LINK = re.compile(
    r"(?<![\w./:@=+%-])(?:https://)?"
    r"((?:(?:www|m|vm|vt)\.)?(?:tiktok|instagram)\.com)"
    r"""(/[^\s<>"«»]+)""",
    re.IGNORECASE,
)
_TIKTOK = re.compile(r"/(?:@[\w.-]{1,64}|share)/(?:video|photo)/[0-9]{1,20}", re.ASCII)
_INSTAGRAM = re.compile(
    r"/(?:(?!share/)\w[\w.]{0,29}/)?(p|reels?|tv)/([\w-]{1,64})", re.ASCII
)
_SHARE = re.compile(r"/share/(?:(?:reel|p|story)/)?[\w-]{1,64}", re.ASCII)
_STORY = re.compile(r"/stories/([a-zA-Z0-9_][a-zA-Z0-9_.]{0,29})/([1-9][0-9]{0,19})")


def extract_link(text: str) -> str | None:
    """Return the first supported public link, without tracking parameters."""
    for match in _LINK.finditer(text):
        host, raw_path = match.groups()
        host = host.lower()
        path = re.split(r"[?#]", raw_path, maxsplit=1)[0]
        if ".." in path:
            continue
        path = path.rstrip(".,!;:)]}…'”").removesuffix("/")

        if host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
            if _TIKTOK.fullmatch(path):
                return f"https://www.tiktok.com{path}"
            if re.fullmatch(r"/t/\w{1,64}", path, re.ASCII):
                return f"https://www.tiktok.com{path}/"
        elif host in {"vm.tiktok.com", "vt.tiktok.com"}:
            if re.fullmatch(r"/\w{1,64}", path, re.ASCII):
                return f"https://{host}{path}/"
        elif host in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
            match_story = _STORY.fullmatch(path)
            if match_story:
                name, story_id = match_story.groups()
                if not name.endswith(".") and name.lower() != "highlights":
                    return f"https://www.instagram.com/stories/{name}/{story_id}/"
                continue
            if _SHARE.fullmatch(path):
                # These codes are redirects, not post identifiers.
                return f"https://www.instagram.com{path}/"
            post = _INSTAGRAM.fullmatch(path)
            if post:
                kind, code = post.groups()
                return f"https://www.instagram.com/{kind}/{code}/"
    return None
