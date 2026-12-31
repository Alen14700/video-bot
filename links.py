"""Pick a single public post URL from a message copied from a sharing dialog."""

import re


_PIN_HOST = (
    r"(?:(?:www|m|[a-z]{2})\.)?pinterest\.(?:com|fr|de|ch|jp|cl|ca|it|co\.uk|nz|ru|com\.au"
    r"|at|pt|co\.kr|es|com\.mx|dk|ph|th|com\.uy|co|nl|info|kr|ie|vn|com\.vn|ec|mx|in"
    r"|pe|co\.at|hu|co\.in|co\.nz|id|com\.ec|com\.py|tw|be|uk|com\.bo|com\.pe|com\.br)"
)
_LINK = re.compile(
    r"(?<![\w./:@=+%-])(?:https://)?"
    r"((?:(?:www|m|vm|vt)\.)?(?:tiktok|instagram)\.com"
    r"|(?:(?:www|m)\.)?youtube\.com|(?:www\.)?youtu\.be"
    rf"|pin\.it|{_PIN_HOST}|(?:www\.|m\.)?threads\.(?:com|net))"
    r"""(/[^\s<>"«»]+)""",
    re.IGNORECASE,
)
_TIKTOK = re.compile(r"/(?:@[\w.-]{1,64}|share)/(?:video|photo)/[0-9]{1,20}", re.ASCII)
_INSTAGRAM = re.compile(
    r"/(?:(?!share/)\w[\w.]{0,29}/)?(p|reels?|tv)/([\w-]{1,64})", re.ASCII
)
_SHARE = re.compile(r"/share/(?:(?:reel|p)/)?[\w-]{1,64}", re.ASCII)
SHORTS = "https://www.youtube.com/shorts/"
PIN = "https://www.pinterest.com/pin/"
PIN_SHORT = "https://pin.it/"
THREADS = "https://www.threads.com/"
_THREAD_POST = re.compile(r"/(@[\w.]{1,30}/post|t)/([\w-]{1,28})(?:/embed)?", re.ASCII)


def extract_link(text: str) -> str | None:
    """Return the first supported public link, without tracking parameters."""
    for match in _LINK.finditer(text):
        host, raw_path = match.groups()
        host = host.lower()
        path = re.split(r"[?#]", raw_path, maxsplit=1)[0]
        if ".." in path:
            continue
        path = path.rstrip(".,!;:)]}…'”").removesuffix("/")

        if host.endswith(("threads.com", "threads.net")):
            thread = _THREAD_POST.fullmatch(path)
            if thread:
                return f"{THREADS}{thread[1]}/{thread[2]}"
        elif host == "pin.it":
            if re.fullmatch(r"/[a-zA-Z0-9_-]{1,64}", path):
                return PIN_SHORT + path[1:]
        elif re.fullmatch(_PIN_HOST, host, re.ASCII):
            pin = re.fullmatch(r"/pin/(?:[^/\\]{1,512}--)?([0-9]{1,24})(?:/sent)?", path)
            if pin:
                return PIN + pin[1] + "/"
        elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}:
            prefix = "/" if host.endswith("youtu.be") else "/shorts/"
            short = re.fullmatch(prefix + r"([A-Za-z0-9_-]{11})", path)
            if short:
                return SHORTS + short[1]
        elif host in {"tiktok.com", "www.tiktok.com", "m.tiktok.com"}:
            if _TIKTOK.fullmatch(path):
                return f"https://www.tiktok.com{path}"
            if re.fullmatch(r"/t/\w{1,64}", path, re.ASCII):
                return f"https://www.tiktok.com{path}/"
        elif host in {"vm.tiktok.com", "vt.tiktok.com"}:
            if re.fullmatch(r"/\w{1,64}", path, re.ASCII):
                return f"https://{host}{path}/"
        elif host in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
            if _SHARE.fullmatch(path):
                # These codes are redirects, not post identifiers.
                return f"https://www.instagram.com{path}/"
            post = _INSTAGRAM.fullmatch(path)
            if post:
                kind, code = post.groups()
                return f"https://www.instagram.com/{kind}/{code}/"
    return None
