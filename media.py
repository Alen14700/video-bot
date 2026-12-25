"""Fetch one public video in a separate process with bounded runtime."""

import asyncio
from collections.abc import Awaitable, Callable
from importlib.metadata import PackageNotFoundError, version
import os
from pathlib import Path
import re
import signal
import sys
from urllib.parse import urljoin, urlsplit

import httpx
from imageio_ffmpeg import get_ffmpeg_exe

import provider
from links import extract_link

MAX_BYTES = 49_000_000
MAX_INPUT_BYTES = 200_000_000
TIMEOUT = 240
ENCODE_TIMEOUT = 600
SHARE = "https://www.instagram.com/share/"
UNAVAILABLE = (
    "Не удалось получить видео. Проверь, что ссылка открывается без входа "
    "и ведёт на видео. Иногда сайт временно ограничивает скачивание."
)
TOO_BIG = "Исходный ролик больше 200 МБ. Пришли ссылку на видео поменьше."
ENCODE_FAILED = "Не удалось сжать видео целиком для Telegram. Попробуй другой ролик."
NO_SOUND = (
    "В доступных копиях нет звука, который я смог бы проверить. "
    "Если есть своя дорожка, ответь ею на уже полученный MP4."
)
PAIR_UNAVAILABLE = (
    "Instagram не предложил серверу пару видео и звука. В готовом MP4 тоже нет пригодного звука. "
    "Если есть своя дорожка, ответь ею на уже полученный MP4."
)
SOUND_FAILED = "Не удалось подготовить и проверить MP4 со звуком. Попробуй /sound со ссылкой позже."
INSTAGRAM = "https://www.instagram.com/"
INPUT_FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,mp3,ogg,wav"


class MediaError(Exception):
    """Only messages safe to show to the user."""


class _AudioError(MediaError):
    """An expected failure of a strict /sound request."""


class _TryBackup(_AudioError):
    """The primary source did not provide a usable public rendition."""


BACKUP_ERRORS = {
    "unsupported": "Для OGInstagram нужна прямая ссылка на публичный ролик.",
    "rate_limit": "Слишком много запросов к OGInstagram. Попробуй позже.",
    "unavailable": "OGInstagram не нашёл доступную копию этой публикации.",
    "too_large": TOO_BIG,
    "no_sound": "В копии OGInstagram не удалось подтвердить звук.",
    "wrong_length": "Длина копии OGInstagram не совпала с исходным роликом.",
    "not_video": "OGInstagram не вернул MP4 с видео.",
    "timeout": "OGInstagram не успел ответить. Попробуй позже.",
}


async def resolve_share(link: str) -> str:
    """Follow Instagram share redirects, checking every target before connecting."""
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        for _ in range(4):
            async with client.stream("GET", link) as response:
                location = response.headers.get("location")
                if not response.is_redirect or not location:
                    break
                try:
                    target = urlsplit(urljoin(link, location))
                except ValueError:
                    break
                if target.scheme != "https" or target.netloc not in {
                    "www.instagram.com", "instagram.com", "m.instagram.com"
                }:
                    break
                canonical = extract_link(target.geturl())
                if not canonical or not canonical.startswith("https://www.instagram.com/"):
                    break
                if not canonical.startswith(SHARE):
                    return canonical
                if canonical == link:
                    break
                link = canonical
    raise MediaError("Открой ролик в браузере и пришли прямую ссылку из адресной строки.")


def download_command(link: str, *, track: bool = False, paired: bool = False) -> list[str]:
    # A progressive MP4 with unknown codecs can match "b" even when it is silent.
    # For /sound choose matching streams together, from a single extraction.
    pair = f"bv[ext=mp4][filesize<=?{MAX_INPUT_BYTES}]+ba[ext=m4a]"
    selector = "ba[ext=m4a]" if track else (
        f"b[ext=mp4][filesize<={MAX_BYTES}]/"
        f"b[ext=mp4][filesize_approx<={MAX_BYTES}][filesize<=?{MAX_BYTES}]/"
        f"b[ext=mp4][filesize<=?{MAX_INPUT_BYTES}]/"
        f"{pair}/bv*[ext=mp4]"
    )
    if paired:
        selector = f"{pair}/b[ext=mp4][filesize<=?{MAX_INPUT_BYTES}]"
    return [
        sys.executable, "-m", "yt_dlp",
        "--ignore-config", "--no-cache-dir", "--no-plugin-dirs",
        "--use-extractors", r"tiktok,vm\.tiktok,instagram",
        "--no-playlist", "--playlist-items", "1",
        "--socket-timeout", "12", "--retries", "1", "--fragment-retries", "1",
        "--max-filesize", str(MAX_INPUT_BYTES),
        "--ffmpeg-location", get_ffmpeg_exe(),
        "-f", selector,
        *(["--no-simulate", "--print", "before_dl:paired=%(requested_formats.1.ext)s"] if paired else []),
        "-S", "vcodec:h264,acodec:aac,res:1080",
        "--merge-output-format", "mp4",
        "--no-progress", "--no-warnings", "--no-color",
        "-o", "track.%(ext)s" if track else "clip.%(ext)s", "--", link,
    ]


async def _fetch(command: list[str], folder: Path, env: dict[str, str]) -> tuple[int, bytes]:
    code, output = await _run(command, folder, env)
    if code and b"certificate_verify_failed" in output.lower():
        # Try the OS trust store. Keep certificate and hostname checks enabled.
        print("media retry=system_ca", flush=True)
        command[3:3] = ["--compat-options", "no-certifi"]
        return await _run(command, folder, env)
    return code, output


async def download(
    link: str, folder: Path, *, on_compress: Callable[[], Awaitable[None]] | None = None,
    sound: bool = False, on_audio_notice: Callable[[str], Awaitable[None]] | None = None,
    backup: bool = False,
) -> Path:
    if (sound or backup) and not link.startswith(INSTAGRAM):
        raise MediaError("Для этой команды нужна ссылка на видео из Instagram.")
    if link.startswith(SHARE):
        try:
            link = await resolve_share(link)
        except httpx.HTTPError:
            raise MediaError(UNAVAILABLE) from None

    env = _media_env()
    if backup:
        return await _backup_media(link, folder, env, on_compress, on_audio_notice)
    try:
        return await _primary(link, folder, env, sound, on_compress, on_audio_notice)
    except _TryBackup as failure:
        # One alternate request per message. Never retry an access or rights denial.
        original = folder / "clip.mp4"
        try:
            return await _backup_media(link, folder, env, on_compress, on_audio_notice,
                                       reference=original if original.is_file() else None)
        except MediaError as second:
            if sound or not original.is_file() or not 0 < original.stat().st_size <= MAX_BYTES:
                raise MediaError(f"{failure} {second}") from None
            if on_audio_notice:
                await on_audio_notice(f"В исходном MP4 звук не подтверждён. {second}")
            return original


async def _backup_media(
    link: str, folder: Path, env: dict[str, str],
    on_compress: Callable[[], Awaitable[None]] | None,
    on_audio_notice: Callable[[str], Awaitable[None]] | None, *, reference: Path | None = None,
) -> Path:
    """Check a separate, complete MP4 before replacing any original file."""
    candidate = folder / "reserve.mp4"
    dest = folder / "clip.mp4"
    print("media backup=oginstagram stage=start", flush=True)
    try:
        async with asyncio.timeout(55):
            await provider.fetch_mp4(link, candidate, MAX_INPUT_BYTES)
        async with asyncio.timeout(90):
            try:
                duration = await _duration(candidate, env)
            except MediaError:
                raise provider.ProviderError("not_video") from None
            if reference and abs(await _duration(reference, env) - duration) > 0.6:
                raise provider.ProviderError("wrong_length")
            state = await _audio_state(candidate, env, expected_duration=duration)
            print(f"media backup=oginstagram audio={state}", flush=True)
            if state not in {"signal", "he_aac"}:
                raise provider.ProviderError("no_sound")
        if candidate.stat().st_size > MAX_BYTES:
            if on_compress:
                await on_compress()
            async with asyncio.timeout(ENCODE_TIMEOUT):
                await _compress(candidate, env)
        async with asyncio.timeout(90):
            # Use the actual output after compression, and check phone playback in mono.
            mono = await _audio_state(candidate, env, mono=True, expected_duration=duration)
            if mono in {"duration_mismatch", "missing", "no_samples", "decode_failed"}:
                raise provider.ProviderError("no_sound")
            if mono != "signal" and not await _replace_audio(candidate, env):
                raise provider.ProviderError("no_sound")
        if not 0 < candidate.stat().st_size <= MAX_BYTES:
            raise MediaError(ENCODE_FAILED)
        candidate.replace(dest)
    except (provider.ProviderError, TimeoutError, OSError) as error:
        reason = error.args[0] if isinstance(error, provider.ProviderError) else (
            "timeout" if isinstance(error, TimeoutError) else "storage")
        print(f"media backup=oginstagram failure={reason}", flush=True)
        raise MediaError(BACKUP_ERRORS.get(reason, "OGInstagram не вернул подходящий файл.")) from None
    finally:
        candidate.unlink(missing_ok=True)
    print("media backup=oginstagram verified=ok", flush=True)
    if on_audio_notice:
        await on_audio_notice("Получил MP4 через OGInstagram. Звук проверен.")
    return dest


async def _primary(
    link: str, folder: Path, env: dict[str, str], sound: bool,
    on_compress: Callable[[], Awaitable[None]] | None,
    on_audio_notice: Callable[[str], Awaitable[None]] | None,
) -> Path:
    command = download_command(link, paired=True) if sound else download_command(link)
    try:
        async with asyncio.timeout(TIMEOUT):
            code, output = await _fetch(command, folder, env)
    except TimeoutError:
        print("media failure=timeout", flush=True)
        raise

    path = folder / "clip.mp4"
    if code or not path.is_file() or not path.stat().st_size:
        service = "Instagram" if "instagram.com/" in link else "TikTok"
        reason, message = _explain(output.lower(), code, service)
        try:
            release = version("yt-dlp")
        except PackageNotFoundError:
            release = "missing"
        # Log only fixed categories. yt-dlp output can contain private links.
        print(f"media site={service} failure={reason} exit={code} yt-dlp={release}", flush=True)
        if link.startswith(INSTAGRAM) and reason in {"format", "extractor", "network"}:
            path.unlink(missing_ok=True)
            raise _TryBackup(message)
        raise MediaError(message)
    if path.stat().st_size > MAX_INPUT_BYTES:
        raise MediaError(TOO_BIG)
    if path.stat().st_size > MAX_BYTES:
        if on_compress:
            await on_compress()
        try:
            async with asyncio.timeout(ENCODE_TIMEOUT):
                await _compress(path, env)
        except TimeoutError:
            raise MediaError("Сервер не успел сжать видео за 10 минут. Попробуй ролик покороче.") from None
    if link.startswith(INSTAGRAM):
        # Check the actual file to be sent, including after compression.
        try:
            async with asyncio.timeout(90):
                if sound and b"paired=m4a" in output.splitlines():
                    print("media mode=paired", flush=True)
                    notice = await _verify_pair(path, env)
                else:
                    if sound:
                        print("media mode=progressive pair=unavailable", flush=True)
                    notice = await _prepare_audio(link, path, env, sound)
        except _AudioError:
            raise
        except (TimeoutError, OSError, MediaError):
            print("media audio=check_failed original_kept", flush=True)
            if sound:
                raise MediaError(SOUND_FAILED) from None
            notice = "Не удалось проверить звук в этом файле. Можно повторить с /sound и ссылкой."
        if notice and on_audio_notice:
            await on_audio_notice(notice)
    return path


def _media_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in ("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "API_TOKEN", "WEBHOOK_SECRET"):
        env.pop(name, None)
    return env


def _ffmpeg_input(path: Path) -> list[str]:
    return [
        get_ffmpeg_exe(), "-hide_banner", "-nostdin", "-nostats", "-y",
        "-threads", "1", "-filter_threads", "1", "-protocol_whitelist", "file",
        "-format_whitelist", INPUT_FORMATS, "-i", path.name,
    ]


async def _duration(path: Path, env: dict[str, str], *, audio_only: bool = False) -> float:
    # imageio-ffmpeg bundles ffmpeg, but not ffprobe. Read only the container header.
    code, output = await _run(
        _ffmpeg_input(path) + [
            "-map", "0:a:0" if audio_only else "0:V:0", "-frames", "0", "-c", "copy", "-f", "null", "-",
        ],
        path.parent, env,
    )
    match = re.search(rb"^\s*Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", output, re.M)
    if code or not match:
        raise MediaError(ENCODE_FAILED)
    seconds = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
    if seconds <= 0:
        raise MediaError(ENCODE_FAILED)
    return seconds


async def _audio_state(
    path: Path, env: dict[str, str], *, mono: bool = False, expected_duration: float | None = None,
) -> str:
    filters = "aformat=channel_layouts=mono,volumedetect" if mono else "volumedetect"
    code, output = await _run(
        _ffmpeg_input(path) + [
            "-map", "0:a:0", "-vn", "-af", filters,
            *(["-progress", "pipe:1"] if expected_duration is not None else []),
            "-f", "null", "-",
        ],
        path.parent, env,
    )
    if code:
        return "missing" if b"matches no streams" in output else "decode_failed"
    peak = re.search(rb"max_volume:\s*(-?\d+(?:\.\d+)?) dB", output)
    if not peak or float(peak[1]) <= -90:
        return "silent" if peak else "no_samples"
    print(f"media peak_db={float(peak[1]):.1f} mono={int(mono)}", flush=True)
    if float(peak[1]) < -60:
        return "very_quiet"
    if expected_duration is not None:
        timestamps = re.findall(rb"^out_time_us=(\d+)", output, re.M)
        if not timestamps or abs(int(timestamps[-1]) / 1_000_000 - expected_duration) > 0.5:
            return "duration_mismatch"
    if b"Audio: aac (HE-AAC" in output:
        return "he_aac"
    return "signal"


async def _verify_pair(path: Path, env: dict[str, str]) -> str:
    """Check both streams of the player rendition. Never accept a video-only result."""
    duration = await _duration(path, env)
    state = await _audio_state(path, env, expected_duration=duration)
    print(f"media paired_audio={state}", flush=True)
    if state == "duration_mismatch":
        raise _TryBackup("Длительность звука не совпала с видео.")
    if state in {"silent", "very_quiet", "no_samples"}:
        raise _TryBackup("Плеер отдал аудиодорожку, но в ней тишина или очень слабый сигнал.")
    if state not in {"signal", "he_aac"}:
        raise _TryBackup(NO_SOUND)
    if state == "he_aac" or await _audio_state(path, env, mono=True) != "signal":
        if not await _replace_audio(path, env):
            raise _AudioError(SOUND_FAILED)
    return "Собрал видео и звук из одной версии плеера Instagram."


async def attach_audio(video: Path, audio: Path) -> Path:
    """Mux a matching user-provided track into the replied-to MP4 locally."""
    if video.parent != audio.parent or video == audio:
        raise MediaError("Не удалось открыть файлы.")
    env = _media_env()
    try:
        async with asyncio.timeout(90):
            duration = await _duration(video, env)
            if abs(await _duration(audio, env, audio_only=True) - duration) > 0.5:
                raise _AudioError(f"Длина видео — {duration:.1f} с. Пришли дорожку той же длины.")
            state = await _audio_state(audio, env, expected_duration=duration)
            if state not in {"signal", "he_aac"}:
                raise _AudioError("В присланном файле нет подходящего звука. Проверь дорожку и её длину.")
            if not await _replace_audio(video, env, track=audio):
                raise _AudioError("Не удалось соединить файлы целиком. Проверь формат и длину дорожки.")
            return video
    except _AudioError:
        raise
    except (MediaError, TimeoutError, OSError):
        raise MediaError("Не удалось прочитать файлы. Нужны MP4 и звуковая дорожка такой же длины.") from None


async def _prepare_audio(link: str, path: Path, env: dict[str, str], sound: bool) -> str | None:
    """Choose a verified track and tell the user which one worked in /sound mode."""
    state = await _audio_state(path, env)
    print(f"media source_audio={state}", flush=True)
    has_signal = state in {"he_aac", "signal"}
    if sound or not has_signal:
        # Never silently fall back to the same unverified file for /sound.
        track = path.with_name("track.m4a")
        try:
            code, details = await _fetch(download_command(link, track=True), path.parent, env)
            if not code and track.is_file() and 0 < track.stat().st_size <= MAX_INPUT_BYTES:
                candidate = await _audio_state(track, env)
                print(f"media alternate_audio={candidate}", flush=True)
                if candidate in {"he_aac", "signal"}:
                    if await _replace_audio(path, env, track=track):
                        return "Использовал отдельную дорожку из этой публикации." if sound else None
                    if sound or not has_signal:
                        raise _TryBackup(SOUND_FAILED)
                elif not has_signal:
                    raise _TryBackup(NO_SOUND)
            else:
                # Distinguish a missing format from a failed page or CDN request.
                # Never expose raw diagnostics, which may contain signed URLs.
                reason, detail = _explain(details.lower(), code, "Instagram")
                print(f"media alternate_audio=unavailable reason={reason} exit={code}", flush=True)
                if not has_signal and reason in {"format", "network", "extractor", "unknown"}:
                    raise _TryBackup(PAIR_UNAVAILABLE if reason == "format" else NO_SOUND)
                if sound and not has_signal:
                    if reason in {"unknown", "too_large", "processing"}:
                        raise _AudioError("Не удалось получить аудиодорожку. Готовый MP4 пришёл без звука.")
                    raise _AudioError("Не удалось получить аудиодорожку. " + detail)
        finally:
            track.unlink(missing_ok=True)
        if not has_signal:
            if sound:
                raise _AudioError(NO_SOUND)
            return ("В этой копии звук не подтверждён. Попробуй /sound со ссылкой "
                    "или ответь на видео своей аудиодорожкой такой же длины.")

    if sound or state == "he_aac":
        # If the post offers only the embedded track, the document route still
        # permits independent playback of a verified AAC-LC copy.
        if not await _replace_audio(path, env):
            if sound:
                raise _AudioError(SOUND_FAILED)
            return "Не удалось преобразовать звук. Отправляю исходный файл."
        if sound:
            return "Отдельная дорожка не подошла. Преобразовал встроенную дорожку MP4."
    return None


async def _replace_audio(path: Path, env: dict[str, str], *, track: Path | None = None) -> bool:
    """Keep original video frames. Replace only after checking the candidate MP4."""
    duration = await _duration(path, env)
    inputs = _ffmpeg_input(path)
    audio_map = "0:a:0"
    if track:
        if abs(await _duration(track, env, audio_only=True) - duration) > 0.5:
            print("media audio=duration_mismatch", flush=True)
            return False
        inputs.extend(["-threads", "1", "-protocol_whitelist", "file",
                       "-format_whitelist", INPUT_FORMATS, "-i", track.name])
        audio_map = "1:a:0"
    # Opposite-polarity stereo can disappear on a phone's mono speaker.
    # Preserve stereo unless we measured signal but it vanishes in mono.
    mono = await _audio_state(track or path, env, mono=True)
    filters = []
    if mono in {"silent", "very_quiet"}:
        print("media audio=mono_cancellation using_left_channel", flush=True)
        filters = ["-af", "pan=mono|c0=c0"]
    dest = path.with_name("audio-compatible.mp4")
    try:
        code, _ = await _run(
            inputs + [
                "-loglevel", "error", "-xerror", "-map", "0:V:0", "-map", audio_map, *filters,
                "-c:v", "copy", "-c:a", "aac", "-profile:a", "aac_low",
                "-ar", "48000", "-ac", "2", "-b:a", "128k",
                "-movflags", "+faststart", dest.name,
            ],
            path.parent, env,
        )
        if code or not dest.is_file() or not 0 < dest.stat().st_size <= MAX_BYTES:
            print("media audio=conversion_skipped original_kept", flush=True)
            return False
        if (await _audio_state(dest, env, mono=True, expected_duration=duration) != "signal" or
                abs(await _duration(dest, env) - duration) > 0.5):
            print("media audio=verification_failed original_kept", flush=True)
            return False
        dest.replace(path)
        origin = "alternate" if track else "embedded"
        print(f"media audio=aac_lc_ok video=copy source={origin}", flush=True)
        return True
    finally:
        dest.unlink(missing_ok=True)


async def _compress(path: Path, env: dict[str, str]) -> None:
    """Encode a complete MP4, reserving room for audio and MP4 overhead."""
    duration = await _duration(path, env)
    dest = path.with_name("compressed.mp4")
    # Target a slightly smaller size than Telegram accepts. Never truncate with -fs.
    for fraction in (0.93, 0.75):
        total_kbps = int(MAX_BYTES * 8 * fraction / (duration * 1000))
        audio_kbps = 96 if total_kbps >= 600 else 64
        video_kbps = min(5500, total_kbps - audio_kbps)
        if video_kbps < 100:
            break
        edge = 1280 if video_kbps >= 1500 else 960 if video_kbps >= 750 else 640
        scale = (
            f"scale=w='min(iw,{edge})':h='min(ih,{edge})':"
            "force_original_aspect_ratio=decrease:force_divisible_by=2:flags=fast_bilinear"
        )
        cmd = _ffmpeg_input(path) + [
            "-loglevel", "error", "-xerror", "-map", "0:V:0", "-map", "0:a:0?",
            "-map_metadata", "-1", "-map_chapters", "-1",
            "-vf", scale, "-fpsmax", "30", "-pix_fmt", "yuv420p",
            "-c:v", "libx264", "-threads:v", "1", "-preset", "ultrafast",
            "-crf", "22", "-maxrate", f"{video_kbps}k", "-bufsize", f"{video_kbps}k",
            "-c:a", "aac", "-ac", "2", "-b:a", f"{audio_kbps}k",
            "-movflags", "+faststart", dest.name,
        ]
        code, _ = await _run(cmd, path.parent, env)
        if code or not dest.is_file() or not dest.stat().st_size:
            print(f"media failure=encode exit={code}", flush=True)
            raise MediaError(ENCODE_FAILED)
        if dest.stat().st_size <= MAX_BYTES:
            if await _duration(dest, env) + 0.5 < duration:
                raise MediaError(ENCODE_FAILED)
            dest.replace(path)
            return
    raise MediaError(ENCODE_FAILED)


async def _run(command: list[str], folder: Path, env: dict[str, str]) -> tuple[int, bytes]:
    process = await asyncio.create_subprocess_exec(
        *command, cwd=folder, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=(os.name == "posix"),
    )
    try:
        output, _ = await process.communicate()
        return process.returncode, output
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise


def _explain(data: bytes, code: int, site: str) -> tuple[str, str]:
    """Map known yt-dlp failures to user-safe explanations."""
    if any(marker in data for marker in (b"copyright", b"private video", b"video is private",
                                        b"private account", b"not available in your country",
                                        b"age-restricted", b"geo-restricted", b"drm protected")):
        return "restricted", f"{site} ограничил доступ к публикации."
    if b"max-filesize" in data or b"larger than" in data:
        return "too_large", TOO_BIG
    if code < 0:
        return "killed", "Сервер остановил загрузку. Попробуй ещё раз позже."
    if b"no module named" in data or b"modulenotfounderror" in data:
        return "dependency", "На сервере не установлен компонент загрузчика. Сообщи владельцу бота."
    if b"certificate_verify_failed" in data or b"certificate verify failed" in data:
        return "tls", f"Сервер не смог проверить сертификат {site}. Сообщи владельцу бота."
    if b"redirected to the login page" in data:
        return "login_redirect", f"{site} показал страницу входа вместо ролика. Возможно, временно ограничен доступ без аккаунта."
    if any(s in data for s in (b"http error 429", b"too many requests", b"rate-limit", b"rate limit")):
        return "rate_limit", f"{site} ограничил частоту запросов. Попробуй позже."
    if b"http error 403" in data or b"403 forbidden" in data:
        return "forbidden", f"{site} отказал серверу в доступе к ролику (403). Попробуй позже."
    if b"http error 404" in data or b"http error 410" in data:
        return "not_found", f"{site} не нашёл ролик. Проверь ссылку и доступность публикации."
    if b"empty media response" in data:
        return "empty_media", f"{site} не вернул данные ролика. Попробуй другую публичную ссылку."
    if any(s in data for s in (b"login page", b"login required", b"log in to", b"registered users", b"restricted video", b"http error 401")):
        return "login", f"{site} запросил вход. Бот может скачать только видео, доступные без авторизации."
    if b"no video in this post" in data:
        return "no_video", "В этой публикации загрузчик не нашёл видео."
    if b"requested format is not available" in data or b"no video formats" in data:
        return "format", "Загрузчик не нашёл подходящий формат видео для Telegram."
    if b"unable to extract" in data or b"unsupported url" in data or b"no suitable extractor" in data:
        return "extractor", f"Загрузчик не смог разобрать страницу {site}. Возможно, его нужно обновить."
    if b"ffmpeg" in data and b"error:" in data:
        return "processing", "Не удалось подготовить MP4 на сервере. Сообщи владельцу бота."
    if any(s in data for s in (b"timed out", b"unable to download webpage", b"network is unreachable", b"connection reset", b"getaddrinfo failed")):
        return "network", f"Сервер не смог получить ответ от {site}. Попробуй позже."
    return "unknown", UNAVAILABLE
