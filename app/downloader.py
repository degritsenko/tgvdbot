import hashlib
import os
import re
import shutil
import tempfile
import urllib.request
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlparse
from uuid import uuid4

import yt_dlp

from . import config, threads
from .utils import (
    SizeExceeded,
    UserFacingError,
    check_progress,
    check_space,
    clean_downloads,
    logger,
    parse_platform,
    safe_error_summary,
    validate_cookie_file,
)


def normalize_diagnostic_text(text):
    text = str(text)
    for _ in range(8):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    else:
        text = re.sub(r"\S*%[0-9A-Fa-f]{2}\S*", "[encoded value omitted]", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = "".join(char for char in text if char.isprintable() or char in "\r\n")
    return re.sub(r"%[0-9A-Fa-f]{2}", lambda match: match.group(0).upper(), text)


class SafeYDLLogger:
    def __init__(self):
        self.secret_values = set()
        self.add_secrets((config.TELEGRAM_BOT_TOKEN,))

    def add_secrets(self, values):
        for value in values:
            if value:
                self.secret_values.update(
                    normalized for variant in (value, unquote(value), quote(value, safe=""))
                    if (normalized := normalize_diagnostic_text(variant))
                )

    def diagnostic(self, message):
        summary = safe_error_summary(message)
        if "category=unknown " not in summary:
            return summary
        text = normalize_diagnostic_text(message)
        if re.search(r"cookie|session|csrf|authorization|bearer|password|token|secret|credential", text, re.IGNORECASE):
            return summary + " detail=[credential-related diagnostic omitted]"
        for value in sorted(self.secret_values, key=len, reverse=True):
            text = text.replace(value, "[redacted]")
        text = re.sub(r"https?://[^\s<>\"']+", "[URL]", text)
        text = re.sub(r"(['\"])(.*?)\1", "[quoted value]", text)
        text = re.sub(r"[A-Za-z0-9_%+=./-]{24,}", "[redacted value]", text)
        first_line = text.splitlines()[0] if text.splitlines() else ""
        return summary + " detail=" + first_line[:240]

    def debug(self, message):
        pass

    def warning(self, message):
        logger.warning("yt-dlp warning: %s", self.diagnostic(message))

    def error(self, message):
        logger.warning("yt-dlp extraction failed: %s", self.diagnostic(message))


def classify_download_error(exc: Exception, platform: str) -> Optional[UserFacingError]:
    message = str(exc)
    if platform == "youtube":
        if "sign in" in message.lower() or "login required" in message.lower():
            return UserFacingError("YouTube требует входа. Проверьте cookies YouTube.")
        return UserFacingError("Не удалось скачать видео YouTube. Проверьте доступность ролика.")
    if platform == "instagram":
        summary = safe_error_summary(exc)
        if any("category=" + category + " " in summary for category in (
            "login_required", "cookies_invalid", "checkpoint_required",
        )):
            return UserFacingError(
                "Instagram отклонил авторизацию. Проверь вход и подтверждения в браузере "
                "и обнови cookies на сервере. Доступ к этому ролику может быть ограничен."
            )
        if "category=access_restricted " in summary:
            return UserFacingError(
                "Instagram ограничил доступ к ролику. Проверь, открывается ли он "
                "в аккаунте, из которого экспортированы cookies."
            )
        if "category=rate_limited " in summary:
            return UserFacingError("Instagram временно ограничил запросы. Попробуй позже.")
    if platform == "facebook" and (
        "Cannot parse data" in message
        or "No video formats found" in message
        or "login required" in message.lower()
        or "Cannot retrieve video" in message
    ):
        return UserFacingError(
            "Не удалось получить видео Facebook. Возможно, ролик закрыт или требует входа в аккаунт."
        )
    if platform == "x" and "No video could be found in this tweet" in message:
        return UserFacingError(
            "Загрузчик не нашёл доступного видео в этом посте X. "
            "Возможно, там только картинки или доступ к видео ограничен."
        )
    if platform == "instagram" and (
        "No video formats found" in message or "There is no video in this post" in message
    ):
        return UserFacingError("В этом Instagram-посте нет доступного видео для скачивания.")
    if platform == "threads" and (
        "HTTP Error 429" in message or "Too Many Requests" in message
    ):
        return UserFacingError(
            "Threads временно ограничил запросы с сервера. Попробуй позже."
        )
    if platform == "threads" and "has no downloadable video" in message:
        return UserFacingError("В этом Threads-посте нет видео для скачивания.")
    return None


def youtube_url(url):
    parsed = urlparse(url)
    if parsed.hostname in {"youtu.be", "www.youtu.be"}:
        code = parsed.path[1:].rstrip("/")
    elif parsed.path == "/watch":
        code = parse_qs(parsed.query).get("v", [""])[0]
    elif parsed.path.startswith(("/shorts/", "/live/")):
        code = parsed.path.split("/", 2)[2].rstrip("/")
    else:
        code = ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", code):
        raise UserFacingError("Пришли ссылку на одно видео YouTube, Shorts или запись эфира.")
    return f"https://www.youtube.com/watch?v={code}"


def youtube_formats(context, limit):
    formats = list(reversed(context["formats"]))
    audio = next((item for item in formats if item.get("ext") == "m4a"
                  and item.get("vcodec") == "none" and str(item.get("acodec")).startswith("mp4a")), None)
    oversized = False
    for level, lower in ((720, 480), (480, 360), (360, 0)):
        if level > limit:
            continue
        for video in formats:
            width, height = video.get("width") or 0, video.get("height") or 0
            if not (lower < min(width, height) <= level and max(width, height) <= 1280):
                continue
            if video.get("ext") != "mp4" or not str(video.get("vcodec")).startswith("avc1"):
                continue
            if video.get("acodec") == "none" and audio:
                tracks = [video, audio]
            elif str(video.get("acodec")).startswith("mp4a"):
                tracks = [video]
            else:
                continue
            size = sum(track.get("filesize") or track.get("filesize_approx") or 0 for track in tracks)
            if size > config.MAX_FILE_SIZE:
                oversized = True
                continue
            check_space(config.DOWNLOAD_DIR, size * len(tracks))
            if len(tracks) == 1:
                yield video
            else:
                yield {
                    "format_id": video["format_id"] + "+" + audio["format_id"],
                    "ext": "mp4", "requested_formats": tracks,
                    "protocol": video["protocol"] + "+" + audio["protocol"],
                }
            return
    if oversized:
        raise UserFacingError(f"Видео больше лимита Telegram ({config.SIZE_LIMIT_TEXT})")
    raise UserFacingError("YouTube не предоставил совместимое видео со звуком до 720p.")


def social_formats(context, skip):
    formats = list(reversed(context["formats"]))
    audio = [track for track in formats if track.get("vcodec") == "none"
             and track.get("ext") in {"m4a", "mp4"} and track.get("acodec") != "none"
             and not track.get("has_drm")]
    if not audio:
        formats.sort(key=lambda track: track.get("acodec") == "none")
    oversized = False
    for video in formats:
        if video.get("ext") != "mp4" or video.get("vcodec") == "none" or video.get("has_drm"):
            continue
        separate = video.get("acodec") == "none"
        for sound in (audio if separate and audio else [None]):
            tracks = [video, sound] if sound else [video]
            size = sum(track.get("filesize") or track.get("filesize_approx") or 0 for track in tracks)
            if size > config.MAX_FILE_SIZE:
                oversized = True
                continue
            if skip:
                skip -= 1
                break
            check_space(config.DOWNLOAD_DIR, size * len(tracks))
            if sound:
                yield {
                    "format_id": video["format_id"] + "+" + sound["format_id"],
                    "ext": "mp4", "requested_formats": tracks,
                    "protocol": video["protocol"] + "+" + sound["protocol"],
                }
            else:
                yield video
            return
    if oversized:
        raise UserFacingError(f"Видео больше лимита Telegram ({config.SIZE_LIMIT_TEXT})")


def build_ydl_opts(outtmpl: str, platform: str, format_selector: str) -> dict:
    ydl_opts: dict = {
        "outtmpl": outtmpl,
        "progress_hooks": [check_progress],
        "format": format_selector,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "logger": SafeYDLLogger(),
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }

    if platform == "youtube":
        ydl_opts.pop("user_agent")
        ydl_opts.update(js_runtimes={"deno": {}},
                        cachedir=os.path.abspath(os.path.join(config.DOWNLOAD_DIR, ".cache", "yt-dlp")),
                        format=lambda ctx: youtube_formats(ctx, int(format_selector)))
    elif format_selector.startswith("social:"):
        skip = int(format_selector.split(":")[1])
        ydl_opts["format"] = lambda ctx: social_formats(ctx, skip)
    cookies_path = {
        "youtube": config.YOUTUBE_COOKIES,
        "instagram": config.INSTAGRAM_COOKIES,
        "threads": config.THREADS_COOKIES,
    }.get(platform)
    if cookies_path and os.path.exists(cookies_path):
        ydl_opts["cookiefile"] = cookies_path
    if platform == "facebook":
        ydl_opts["user_agent"] = "Mozilla/5.0"

    return ydl_opts


def select_instagram_video(info: dict) -> Optional[dict]:
    if info.get("_type") in {"playlist", "multi_video"}:
        for entry in info.get("entries") or []:
            if isinstance(entry, dict):
                video = select_instagram_video(entry)
                if video is not None:
                    return video
        return None
    image_extensions = {"jpg", "jpeg", "png", "webp", "avif", "gif"}
    if any(
        fmt.get("vcodec") != "none" and fmt.get("ext") not in image_extensions
        for fmt in info.get("formats") or []
    ):
        return info
    return None


def resolve_facebook_url(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.path.startswith("/share/") and parsed.hostname not in {"fb.watch", "www.fb.watch"}:
        return url
    request = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        final_url = response.geturl()
    final = urlparse(final_url)
    if parse_platform(final_url) != "facebook" or final.path.startswith(("/share/", "/login", "/checkpoint")):
        raise UserFacingError("Не удалось открыть ссылку Facebook. Пришли прямую ссылку на публичный Reel.")
    return final_url


def download_with_format(url: str, outtmpl: str, platform: str, format_selector: str) -> str:
    public_instagram = platform == "instagram" and not urlparse(url).path.startswith("/stories/")
    if not public_instagram:
        return _download_with_format(url, outtmpl, platform, format_selector)
    try:
        return _download_with_format(url, outtmpl, platform, format_selector, use_cookies=False)
    except UserFacingError:
        raise
    except Exception as exc:
        summary = safe_error_summary(exc)
        needs_auth = any("category=" + category + " " in summary for category in (
            "login_required", "access_restricted", "empty_media_response",
        )) or "only available for registered users" in str(exc).lower()
        if not needs_auth or not os.path.isfile(config.INSTAGRAM_COOKIES):
            raise
    # Keep the anonymous failure out of the authenticated exception's context.
    logger.info("Instagram requires authentication; retrying with configured cookies")
    return _download_with_format(url, outtmpl, platform, format_selector)


def youtube_session(cookie_copy):
    directory = os.path.expanduser("~/.local/state/tgvdbot")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    path = os.path.join(directory, "youtube.txt")
    with open(cookie_copy, "rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    marker = f"# tgvdbot-source {digest}\n".encode()
    if os.path.isfile(path):
        with open(path, "rb") as saved:
            if saved.read(len(marker)) == marker:
                try:
                    if validate_cookie_file(path):
                        with open(cookie_copy, "wb") as target:
                            shutil.copyfileobj(saved, target)
                        logger.info("YouTube cookies: using saved session")
                        return path, marker
                except UserFacingError:
                    logger.warning("Invalid saved YouTube session; using original export")
    logger.info("YouTube cookies: using original export")
    return path, marker


def save_youtube_session(cookie_copy, path, marker):
    try:
        if not validate_cookie_file(cookie_copy):
            return
        with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as staging:
            pending = os.path.join(staging, "youtube.txt")
            with open(cookie_copy, "rb") as source, open(pending, "wb") as target:
                os.fchmod(target.fileno(), 0o600)
                target.write(marker)
                shutil.copyfileobj(source, target)
            os.replace(pending, path)
    except (OSError, UserFacingError):
        logger.warning("Could not save YouTube session; previous copy retained")


def _download_with_format(url: str, outtmpl: str, platform: str, format_selector: str, use_cookies: bool = True) -> str:
    if platform == "facebook":
        url = resolve_facebook_url(url)
    ydl_opts = build_ydl_opts(outtmpl, platform, format_selector)
    if not use_cookies:
        ydl_opts.pop("cookiefile", None)
    # yt-dlp saves cookies on close, including after failed extraction.
    with tempfile.TemporaryDirectory(prefix="tgvdbot-cookies-") as temp_dir:
        session = None
        if "cookiefile" in ydl_opts:
            cookie_copy = os.path.join(temp_dir, "cookies.txt")
            shutil.copyfile(ydl_opts["cookiefile"], cookie_copy)
            os.chmod(cookie_copy, 0o600)
            if platform == "youtube":
                session = youtube_session(cookie_copy)
            secret_values = validate_cookie_file(cookie_copy)
            ydl_opts["logger"].add_secrets(secret_values)
            ydl_opts["cookiefile"] = cookie_copy
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            if platform == "youtube":
                info = ydl.extract_info(url, download=False, process=False)
                if info.get("live_status") == "post_live":
                    raise UserFacingError("YouTube ещё обрабатывает запись эфира. Попробуй позже.")
                if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming"}:
                    raise UserFacingError("Прямые трансляции YouTube не поддерживаются.")
                if info.get("_type", "video") != "video" or info.get("id") != url.split("v=")[-1]:
                    raise UserFacingError("Нужна ссылка на одно видео YouTube.")
                info = ydl.process_ie_result(info, download=True)
            elif platform == "instagram":
                info = ydl.extract_info(url, download=False, process=False)
                info = select_instagram_video(info)
                if info is None:
                    raise UserFacingError("В этом Instagram-посте нет доступного видео для скачивания.")
                info = ydl.process_ie_result(info, download=True)
            else:
                info = ydl.extract_info(url, download=True)
            filename = info.get("_filename") or ydl.prepare_filename(info)
        if session and os.path.isfile(filename):
            save_youtube_session(cookie_copy, *session)
        return filename


def download_video(url: str, user_id: int, platform: str) -> str:
    os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
    unique_id = uuid4().hex
    result = None
    try:
        result = download_attempts(url, user_id, platform, unique_id)
        return result
    finally:
        clean_downloads(f"video_{user_id}_{unique_id}_", result)


def log_video_url(url):
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.hostname}{parsed.path}"


def download_attempts(url: str, user_id: int, platform: str, unique_id: str) -> str:
    if platform == "youtube":
        url = youtube_url(url)
        video_url = "https://youtu.be/" + url.split("v=")[-1]
    else:
        video_url = log_video_url(url)
    logger.info("[user=%s] download start platform=%s url=%s", user_id, platform, video_url)

    format_attempts = [f"social:{index}" for index in range(4)]

    if platform == "youtube":
        format_attempts = ["720", "480", "360"]
    last_error: Optional[Exception] = None
    oversize_detected = False
    nested_post_url: Optional[str] = None
    nested_media_checked = False
    for attempt_index, format_selector in enumerate(format_attempts, start=1):
        outtmpl = f"{config.DOWNLOAD_DIR}/video_{user_id}_{unique_id}_a{attempt_index}.%(ext)s"
        filepath: Optional[str] = None
        attempt_url = nested_post_url or url
        check_space(config.DOWNLOAD_DIR)

        try:
            attempt_platform = parse_platform(attempt_url) or platform
            filepath = download_with_format(attempt_url, outtmpl, attempt_platform, format_selector)
            size = os.path.getsize(filepath)

            if size <= config.MAX_FILE_SIZE:
                return filepath

            oversize_detected = True
            os.remove(filepath)
        except SizeExceeded:
            oversize_detected = True
            clean_downloads(f"video_{user_id}_{unique_id}_a{attempt_index}.")
            continue
        except UserFacingError:
            raise
        except Exception as exc:
            if (
                platform == "threads"
                and attempt_url == url
                and threads.is_threads_no_video_error(exc)
                and not nested_media_checked
            ):
                nested_media_checked = True
                nested_media: Optional[tuple[str, str]] = None
                try:
                    nested_media = threads.resolve_threads_nested_media(url)
                except Exception as resolve_exc:
                    user_error = classify_download_error(resolve_exc, platform)
                    if user_error is not None:
                        raise user_error from resolve_exc
                    logger.info("[user=%s] threads nested media lookup failed: %s", user_id, safe_error_summary(resolve_exc))

                if nested_media and nested_media[0] == "post":
                    nested_post_url = nested_media[1]
                    logger.info("[user=%s] threads nested post found: %s", user_id, log_video_url(nested_post_url))
                    try:
                        filepath = download_with_format(
                            nested_post_url,
                            outtmpl,
                            parse_platform(nested_post_url) or platform,
                            format_selector,
                        )
                        size = os.path.getsize(filepath)
                        logger.info(
                            "[user=%s] attempt=%s quoted post downloaded %.1f MB",
                            user_id,
                            attempt_index,
                            size / 1024 / 1024,
                        )
                        if size <= config.MAX_FILE_SIZE:
                            return filepath

                        oversize_detected = True
                        os.remove(filepath)
                        continue
                    except SizeExceeded:
                        oversize_detected = True
                        clean_downloads(f"video_{user_id}_{unique_id}_a{attempt_index}.")
                        continue
                    except UserFacingError:
                        raise
                    except Exception as quoted_exc:
                        exc = quoted_exc
                elif nested_media and nested_media[0] == "video":
                    linked_path = f"{config.DOWNLOAD_DIR}/video_{user_id}_{unique_id}_linked.mp4"
                    logger.info("[user=%s] threads linked inline video found", user_id)
                    try:
                        filepath = threads.download_direct_url(nested_media[1], linked_path)
                        size = os.path.getsize(filepath)
                        logger.info(
                            "[user=%s] linked inline video downloaded %.1f MB",
                            user_id,
                            size / 1024 / 1024,
                        )
                        return filepath
                    except UserFacingError:
                        if os.path.exists(linked_path):
                            os.remove(linked_path)
                        raise
                    except Exception as linked_exc:
                        exc = linked_exc
                        if os.path.exists(linked_path):
                            os.remove(linked_path)

            if platform == "threads" and threads.is_threads_no_video_error(exc):
                fallback_path = f"{config.DOWNLOAD_DIR}/video_{user_id}_{unique_id}_fallback.mp4"
                try:
                    filepath = threads.download_threads_fallback(url, fallback_path)
                    if filepath:
                        size = os.path.getsize(filepath)
                        logger.info("[user=%s] threads fallback downloaded %.1f MB", user_id, size / 1024 / 1024)
                        return filepath
                except UserFacingError:
                    if os.path.exists(fallback_path):
                        os.remove(fallback_path)
                    raise
                except Exception as fallback_exc:
                    user_error = classify_download_error(fallback_exc, platform)
                    if user_error is not None:
                        raise user_error from fallback_exc
                    logger.info("[user=%s] threads fallback failed: %s", user_id, safe_error_summary(fallback_exc))
                    if os.path.exists(fallback_path):
                        os.remove(fallback_path)

            user_error = classify_download_error(exc, platform)
            if filepath and os.path.exists(filepath):
                os.remove(filepath)
            if user_error is not None:
                logger.info("[user=%s] attempt=%s stopped: %s", user_id, attempt_index, user_error)
                raise user_error

            last_error = exc
            logger.info("[user=%s] attempt=%s failed: %s", user_id, attempt_index, safe_error_summary(exc))
            if platform != "youtube":
                break

    if oversize_detected:
        raise UserFacingError(f"Видео больше лимита Telegram ({config.SIZE_LIMIT_TEXT})")

    if last_error is not None:
        logger.info("[user=%s] all attempts failed: %s", user_id, safe_error_summary(last_error))
        raise last_error

    raise UserFacingError("Не удалось скачать видео.")
