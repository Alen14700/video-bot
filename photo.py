"""Prepare a still image for a Telegram photo album, preserving normal JPEGs."""

import asyncio
from contextlib import nullcontext
import os
from pathlib import Path

from imageio_ffmpeg import get_ffmpeg_exe

from media import MediaError, _run

_INVALID = "Не удалось подготовить фото из публикации для Telegram."


def _image_format(path: Path) -> str:
    # Pin the demuxer, regardless of the filename or the CDN's Content-Type.
    with path.open("rb") as stream:
        header = stream.read(32)
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg_pipe"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png_pipe"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "webp_pipe"
    if header[4:8] == b"ftyp" and header[8:12] in {
        b"avif", b"avis", b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1",
    }:
        return "mov"
    raise MediaError(_INVALID)


def _fits_telegram(path: Path) -> bool:
    """Read the JPEG frame size without loading image data into Python."""
    if not 4 <= path.stat().st_size <= 10_000_000:
        return False
    with path.open("rb") as stream:
        if stream.read(2) != b"\xff\xd8":
            return False
        stream.seek(-2, 2)
        if stream.read(2) != b"\xff\xd9":
            return False
        stream.seek(2)
        for _ in range(256):
            segment = stream.read(4)
            if len(segment) != 4 or segment[0] != 255 or segment[1] in (0xD9, 0xDA):
                return False
            size = int.from_bytes(segment[2:], "big")
            if size < 2:
                return False
            if segment[1] in (0xC0, 0xC1, 0xC2):  # Baseline or progressive JPEG
                frame = stream.read(6)
                if len(frame) != 6 or frame[0] != 8 or frame[5] not in (1, 3):
                    return False
                h = int.from_bytes(frame[1:3], "big")
                w = int.from_bytes(frame[3:5], "big")
                return 0 < w and 0 < h and w + h <= 10000 and max(w, h) <= 20 * min(w, h)
            stream.seek(size - 2, 1)
    return False


async def prepare_photo(source: Path, *, encoder: asyncio.Lock | None = None) -> Path:
    fmt = _image_format(source)
    output = source.with_suffix(".jpg")
    if fmt == "jpeg_pipe" and _fits_telegram(source):
        if source != output:
            source.replace(output)
        return output

    # Letterbox extreme panoramas instead of cropping them. Keep the source
    # intact until FFmpeg has completed and we've checked the resulting JPEG.
    temp = source.with_name(source.stem + ".converted.jpg")
    cmd = [
        get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-max_alloc", "128000000", "-threads", "1", "-filter_threads", "1",
        "-max_pixels", "25000000", "-protocol_whitelist", "file", "-f", fmt,
        "-i", source.name, "-map", "0:v:0", "-frames:v", "1", "-map_metadata", "-1",
        "-vf", "scale=w='min(iw,2560)':h='min(ih,2560)':force_original_aspect_ratio=decrease,"
               "pad=w='max(iw,ceil(ih/19))':h='max(ih,ceil(iw/19))':x=-1:y=-1,setsar=1",
        "-c:v", "mjpeg", "-threads:v", "1", "-q:v", "2", "-pix_fmt", "yuvj420p",
        "-f", "image2", "-update", "1", temp.name,
    ]
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if key in os.environ}
    try:
        async with encoder if encoder is not None else nullcontext():
            async with asyncio.timeout(30):
                code, _ = await _run(cmd, source.parent, env)
        if code or not temp.is_file() or not _fits_telegram(temp):
            raise MediaError(_INVALID)
        return temp.replace(output)
    except TimeoutError:
        raise MediaError(_INVALID) from None
    finally:
        temp.unlink(missing_ok=True)
