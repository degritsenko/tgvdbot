import asyncio
import hashlib
import html
import http.client
import http.cookiejar
import ipaddress
import json
import logging
import os
import re
import struct
import subprocess
import sys
import shutil
import socket
import tempfile
import threading
import time
import traceback
import urllib.request
from collections import defaultdict
from contextlib import nullcontext
from typing import Optional
from urllib.parse import parse_qs, quote, unquote, urlparse
from uuid import uuid4

import yt_dlp
from telegram import Update
from telegram.error import BadRequest, NetworkError, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)


# =======================
# CONFIG
# =======================


def get_env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} должен быть числом") from exc


TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TELEGRAM_BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN не задан")

DOWNLOAD_DIR = os.getenv("DOWNLOAD_DIR", "downloads")
TELEGRAM_API_URL = os.getenv("TELEGRAM_API_URL", "").strip().rstrip("/")
if TELEGRAM_API_URL:
    endpoint = urlparse(TELEGRAM_API_URL)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname
            or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
            or endpoint.hostname == "api.telegram.org"):
        raise RuntimeError("Некорректный адрес локального TELEGRAM_API_URL")
API_LIMIT = (2000 if TELEGRAM_API_URL else 50) * 1024 * 1024
MAX_FILE_SIZE = min(get_env_int("MAX_FILE_SIZE", API_LIMIT), API_LIMIT)
if MAX_FILE_SIZE <= 0:
    raise RuntimeError("MAX_FILE_SIZE должен быть положительным")
SIZE_LIMIT_TEXT = f"{MAX_FILE_SIZE / 1024 / 1024:g} МБ"
MAX_PARALLEL_DOWNLOADS = get_env_int("MAX_PARALLEL_DOWNLOADS", 3)
if MAX_PARALLEL_DOWNLOADS < 1:
    raise RuntimeError("MAX_PARALLEL_DOWNLOADS должен быть положительным")
RATE_LIMIT_REQUESTS = get_env_int("RATE_LIMIT_REQUESTS", 5)
RATE_LIMIT_WINDOW = get_env_int("RATE_LIMIT_WINDOW", 60)
INSTAGRAM_COOKIES = os.getenv("INSTAGRAM_COOKIES", "/app/cookies/instagram.txt")
THREADS_COOKIES = os.getenv("THREADS_COOKIES", "/app/cookies/threads.txt")
YOUTUBE_COOKIES = os.getenv("YOUTUBE_COOKIES", "/app/cookies/youtube.txt")
try:
    ALLOWED_USER_IDS = {int(value.strip()) for value in os.getenv("ALLOWED_USER_IDS", "").split(",") if value.strip()}
    if any(value <= 0 for value in ALLOWED_USER_IDS):
        raise ValueError
except ValueError:
    raise RuntimeError("ALLOWED_USER_IDS должен содержать положительные числовые ID через запятую") from None

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

X_HOSTS = {"twitter.com", "www.twitter.com", "x.com", "www.x.com", "t.co"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
THREADS_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
FACEBOOK_HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "web.facebook.com", "mbasic.facebook.com", "fb.watch", "www.fb.watch"}

# =======================
# LOGGING
# =======================

def safe_error_summary(error) -> str:
    pending = [error]
    seen = set()
    messages = []
    statuses = []
    while pending and len(seen) < 8:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        messages.append(str(current).lower())
        if isinstance(current, BaseException):
            for attribute in ("status", "status_code", "code"):
                status = getattr(current, attribute, None)
                if isinstance(status, int) and 100 <= status <= 599:
                    statuses.append(status)
            for attribute in ("__cause__", "__context__", "cause"):
                cause = getattr(current, attribute, None)
                if isinstance(cause, BaseException):
                    pending.append(cause)
            exc_info = getattr(current, "exc_info", None)
            if isinstance(exc_info, tuple) and len(exc_info) > 1 and isinstance(exc_info[1], BaseException):
                pending.append(exc_info[1])
    text = " ".join(messages)
    statuses.extend(int(match) for match in re.findall(
        r"\bhttp(?:\s+error|\s+status(?:\s+code)?)?[\s:]+([1-5]\d{2})\b", text,
    ))
    http_status = statuses[0] if statuses else None
    rules = (
        ("rate_limited", 429 in statuses or "too many requests" in text),
        ("cookies_invalid", "cookies are no longer valid" in text or "invalid cookies" in text),
        ("checkpoint_required", "checkpoint" in text or "challenge_required" in text),
        ("access_restricted", any(term in text for term in (
            "rate-limit reached or login required", "can't be seen by certain audiences",
            "cannot be seen by certain audiences", "this content isn't available",
        ))),
        ("login_required", 401 in statuses or any(term in text for term in (
            "you need to log in", "login required", "login_required", "login page", "log in to access",
        ))),
        ("empty_media_response", "empty media response" in text),
        ("format_unavailable", "requested format is not available" in text),
        ("no_video", any(term in text for term in ("no video formats found", "no video could be found", "has no downloadable video", "there is no video"))),
        ("content_unavailable", any(term in text for term in ("not available", "not found", "deleted", "private video"))),
        ("network_timeout", "timed out" in text or "timeout" in text),
        ("http_error", bool(statuses)),
        ("extraction_failed", "unable to extract" in text or "extraction failed" in text or "cannot parse data" in text),
    )
    category = next((name for name, matches in rules if matches), "unknown")
    error_type = type(error).__name__ if isinstance(error, BaseException) else "diagnostic"
    # Only fixed categories, HTTP codes and exception types leave this function.
    return f"category={category} http={http_status or 'none'} error={error_type}"


class SafeLogFormatter(logging.Formatter):
    def formatException(self, exc_info):
        return "".join(traceback.format_tb(exc_info[2])) + safe_error_summary(exc_info[1])


log_handler = logging.StreamHandler(sys.stdout)
log_handler.setFormatter(SafeLogFormatter("%(asctime)s - %(levelname)s - %(message)s"))
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[log_handler],
)
logger = logging.getLogger(__name__)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.INFO)
logging.getLogger("telegram.ext").setLevel(logging.INFO)
logging.getLogger("yt_dlp").setLevel(logging.ERROR)

# =======================
# GLOBALS
# =======================

DOWNLOAD_SEMAPHORE = asyncio.Semaphore(MAX_PARALLEL_DOWNLOADS)
YOUTUBE_SEMAPHORE = asyncio.Semaphore(1)
ACTIVE_USERS: set[int] = set()
LAST_REQUESTS: dict[int, list[float]] = defaultdict(list)


class SizeExceeded(Exception):
    pass


def check_space(directory, required=0):
    if shutil.disk_usage(directory).free < required + 512 * 1024**2:
        raise UserFacingError("Недостаточно свободного места на сервере.")


def check_progress(progress):
    if progress.get("status") != "downloading":
        return
    done = progress.get("downloaded_bytes") or 0
    total = progress.get("total_bytes") or 0
    if max(done, total) > MAX_FILE_SIZE:
        raise SizeExceeded()
    check_space(DOWNLOAD_DIR, max(0, total - done))


def clean_downloads(prefix=None, keep=None):
    cutoff = time.time() - 86400
    with os.scandir(DOWNLOAD_DIR) as entries:
        for entry in entries:
            if not re.fullmatch(r"video_\d+_[0-9a-f]{32}_(?:a\d+|linked|fallback)\..+", entry.name):
                continue
            if prefix and not entry.name.startswith(prefix):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                if keep and os.path.abspath(entry.path) == os.path.abspath(keep):
                    continue
                if prefix or entry.stat().st_mtime < cutoff:
                    os.remove(entry.path)
            except OSError as exc:
                logger.warning("Download cleanup failed: %s", type(exc).__name__)


class UserFacingError(Exception):
    pass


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
        self.add_secrets((TELEGRAM_BOT_TOKEN,))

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


def validate_cookie_file(path: str):
    secret_values = set()
    try:
        with open(path, encoding="utf-8") as file_obj:
            for line_number, line in enumerate(file_obj, start=1):
                line = line.rstrip("\r\n")
                if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                    continue
                fields = line.removeprefix("#HttpOnly_").split("\t")
                valid = len(fields) == 7
                if valid:
                    domain, include_subdomains, cookie_path, secure, expires, name, value = fields
                    valid = (
                        bool(domain) and not any(char.isspace() for char in domain)
                        and include_subdomains in {"TRUE", "FALSE"}
                        and domain.startswith(".") == (include_subdomains == "TRUE")
                        and cookie_path.startswith("/") and secure in {"TRUE", "FALSE"}
                        and (not expires or (expires.isascii() and expires.isdecimal() and len(expires) <= 20))
                        and bool(name)
                    )
                if not valid:
                    raise UserFacingError(f"Некорректный формат {os.path.basename(path)}, строка {line_number}. Нужен экспорт cookies в формате Netscape с табуляциями.")
                if value:
                    secret_values.add(value)
    except (OSError, UnicodeError):
        raise UserFacingError(f"Не удалось прочитать cookie-файл {os.path.basename(path)}.") from None
    return secret_values


# =======================
# HELPERS
# =======================


URL_RE = re.compile(r"https?://[^\s)\]]+")
MP4_URL_RE = re.compile(r"https?://[^\s\\\"'<>]+?\.mp4(?:\?[^\s\\\"'<>]*)?")
THREADS_JSON_RE = re.compile(
    r'<script type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.DOTALL,
)
THREADS_POST_CODE_RE = re.compile(r"/post/([\w-]+)")
THREADS_CRAWLER_USER_AGENT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


def extract_url(text: str) -> Optional[str]:
    match = URL_RE.search(text.strip())
    if not match:
        return None
    return match.group(0)


def parse_platform(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url)
    except ValueError:
        return None

    if parsed.scheme not in {"http", "https"}:
        return None

    host = (parsed.hostname or "").lower()
    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}:
        return "youtube"
    if host in INSTAGRAM_HOSTS:
        return "instagram"
    if host in THREADS_HOSTS:
        return "threads"
    if host in X_HOSTS:
        return "x"
    if host in FACEBOOK_HOSTS:
        return "facebook"
    return None


def is_allowed(user_id: int) -> tuple[bool, Optional[int]]:
    now = time.time()
    LAST_REQUESTS[user_id] = [t for t in LAST_REQUESTS[user_id] if now - t < RATE_LIMIT_WINDOW]

    if len(LAST_REQUESTS[user_id]) >= RATE_LIMIT_REQUESTS:
        wait = int(RATE_LIMIT_WINDOW - (now - LAST_REQUESTS[user_id][0]))
        return False, max(1, wait)

    LAST_REQUESTS[user_id].append(now)
    return True, None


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


def is_threads_no_video_error(exc: Exception) -> bool:
    return "has no downloadable video" in str(exc)


def is_threads_media_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in {None, 443}:
            return False
    except ValueError:
        return False
    return host != "static.cdninstagram.com" and any(
        host == domain or host.endswith("." + domain) for domain in ("cdninstagram.com", "fbcdn.net")
    )


def validate_media_destination(url: str):
    if not is_threads_media_url(url):
        raise UserFacingError("Небезопасный адрес видео отклонён.")
    addresses = socket.getaddrinfo(urlparse(url).hostname, 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise UserFacingError("Небезопасный адрес видео отклонён.")


class SafeMediaRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_media_destination(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def create_public_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    addresses = socket.getaddrinfo(address[0], address[1], type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise UserFacingError("Небезопасный адрес видео отклонён.")
    last_error = None
    for item in addresses:
        try:
            # Connect to the validated numeric address; keep TLS validation on the original hostname.
            return socket.create_connection((item[4][0], address[1]), timeout, source_address)
        except OSError as exc:
            last_error = exc
    raise last_error


class SafeMediaHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = create_public_connection


class SafeMediaHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(SafeMediaHTTPSConnection, req, context=self._context)


def extract_threads_video_candidates(page: str) -> list[str]:
    normalized = html.unescape(page)
    normalized = normalized.replace(r"\/", "/").replace(r"\u0026", "&").replace(r"\&", "&")

    candidates: list[str] = []
    seen: set[str] = set()
    for match in MP4_URL_RE.finditer(normalized):
        url = match.group(0)
        if url not in seen and is_threads_media_url(url):
            seen.add(url)
            candidates.append(url)
    return candidates


def extract_threads_nested_media(page: str, target_code: str) -> Optional[tuple[str, str]]:
    def find_video(media) -> Optional[str]:
        if not isinstance(media, dict):
            return None
        for version in media.get("video_versions") or []:
            video_url = version.get("url")
            if isinstance(video_url, str) and is_threads_media_url(video_url):
                return video_url
        for item in media.get("carousel_media") or []:
            video_url = find_video(item)
            if video_url:
                return video_url
        return None

    def find_nested_media(value) -> Optional[tuple[str, str]]:
        if isinstance(value, dict):
            if value.get("code") == target_code:
                video_url = find_video(value)
                if video_url:
                    return "video", video_url
                text_info = value.get("text_post_app_info") or {}
                share_info = text_info.get("share_info") or {}
                quoted_post = share_info.get("quoted_attachment_post") or {}
                permalink = quoted_post.get("permalink")
                if isinstance(permalink, str) and parse_platform(permalink) == "threads":
                    return "post", permalink

                linked_media = text_info.get("linked_inline_media") or {}
                video_url = find_video(linked_media)
                if video_url:
                    return "video", video_url

                if linked_media.get("media_type") == 2:
                    preview = text_info.get("link_preview_attachment") or {}
                    instagram_url = preview.get("url")
                    if isinstance(instagram_url, str) and parse_platform(instagram_url) == "instagram":
                        return "post", instagram_url
                    code = linked_media.get("code")
                    if isinstance(code, str) and re.fullmatch(r"[\w-]+", code):
                        return "post", f"https://www.instagram.com/reel/{code}/"

            for nested in value.values():
                result = find_nested_media(nested)
                if result:
                    return result
        elif isinstance(value, list):
            for nested in value:
                result = find_nested_media(nested)
                if result:
                    return result
        return None

    for block in THREADS_JSON_RE.findall(page):
        try:
            data = json.loads(block)
        except (TypeError, ValueError):
            continue
        result = find_nested_media(data)
        if result:
            return result
    return None


def fetch_threads_page(url: str, crawler: bool = False) -> tuple[str, str]:
    cookies = http.cookiejar.MozillaCookieJar()
    if os.path.isfile(THREADS_COOKIES):
        validate_cookie_file(THREADS_COOKIES)
        cookies.load(THREADS_COOKIES, ignore_discard=True, ignore_expires=True)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        if cookies and not crawler else THREADS_CRAWLER_USER_AGENT
    )
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    with opener.open(request, timeout=30) as response:
        final_url = response.geturl()
        page = response.read().decode("utf-8", errors="ignore")
    return final_url, page


def resolve_threads_nested_media(url: str) -> Optional[tuple[str, str]]:
    final_url, page = fetch_threads_page(url)
    match = THREADS_POST_CODE_RE.search(final_url)
    result = extract_threads_nested_media(page, match.group(1)) if match else None
    if result is not None:
        return result
    # The browser page can be a login shell even for a public post.
    if os.path.isfile(THREADS_COOKIES):
        final_url, page = fetch_threads_page(url, crawler=True)
        match = THREADS_POST_CODE_RE.search(final_url)
        if match:
            return extract_threads_nested_media(page, match.group(1))
    return None


def download_direct_url(url: str, filepath: str) -> str:
    validate_media_destination(url)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), SafeMediaRedirectHandler(), SafeMediaHTTPSHandler(),
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        },
    )
    with opener.open(request, timeout=30) as response, open(filepath, "wb") as file_obj:
        length = response.headers.get("Content-Length", "")
        total = int(length) if length.isdigit() else 0
        if total > MAX_FILE_SIZE:
            raise UserFacingError(f"Видео больше лимита Telegram ({SIZE_LIMIT_TEXT})")
        check_space(DOWNLOAD_DIR, total)
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            if file_obj.tell() + len(chunk) > MAX_FILE_SIZE:
                raise UserFacingError(f"Видео больше лимита Telegram ({SIZE_LIMIT_TEXT})")
            check_space(DOWNLOAD_DIR, len(chunk))
            file_obj.write(chunk)
    return filepath


def download_threads_fallback(url: str, filepath: str) -> Optional[str]:
    _, page = fetch_threads_page(url)

    candidates = extract_threads_video_candidates(page)
    if len(candidates) != 1:
        logger.info("threads fallback skipped: candidates=%s", len(candidates))
        return None

    return download_direct_url(candidates[0], filepath)


# =======================
# DOWNLOAD
# =======================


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
            if size > MAX_FILE_SIZE:
                oversized = True
                continue
            check_space(DOWNLOAD_DIR, size * len(tracks))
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
        raise UserFacingError(f"Видео больше лимита Telegram ({SIZE_LIMIT_TEXT})")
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
            if size > MAX_FILE_SIZE:
                oversized = True
                continue
            if skip:
                skip -= 1
                break
            check_space(DOWNLOAD_DIR, size * len(tracks))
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
        raise UserFacingError(f"Видео больше лимита Telegram ({SIZE_LIMIT_TEXT})")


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
                        cachedir=os.path.abspath(os.path.join(DOWNLOAD_DIR, ".cache", "yt-dlp")),
                        format=lambda ctx: youtube_formats(ctx, int(format_selector)))
    elif format_selector.startswith("social:"):
        skip = int(format_selector.split(":")[1])
        ydl_opts["format"] = lambda ctx: social_formats(ctx, skip)
    cookies_path = {
        "youtube": YOUTUBE_COOKIES,
        "instagram": INSTAGRAM_COOKIES,
        "threads": THREADS_COOKIES,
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
        if not needs_auth or not os.path.isfile(INSTAGRAM_COOKIES):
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


def video_duration(path):
    try:
        output = subprocess.check_output(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-show_entries", "format=duration", "-of", "csv=p=0", os.path.abspath(path)],
            stderr=subprocess.DEVNULL, timeout=5,
        )
        return f"{float(output):.1f}"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"


def download_video(url: str, user_id: int, platform: str) -> str:
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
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
        outtmpl = f"{DOWNLOAD_DIR}/video_{user_id}_{unique_id}_a{attempt_index}.%(ext)s"
        filepath: Optional[str] = None
        attempt_url = nested_post_url or url
        check_space(DOWNLOAD_DIR)

        try:
            attempt_platform = parse_platform(attempt_url) or platform
            filepath = download_with_format(attempt_url, outtmpl, attempt_platform, format_selector)
            size = os.path.getsize(filepath)

            if size <= MAX_FILE_SIZE:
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
                and is_threads_no_video_error(exc)
                and not nested_media_checked
            ):
                nested_media_checked = True
                nested_media: Optional[tuple[str, str]] = None
                try:
                    nested_media = resolve_threads_nested_media(url)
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
                        if size <= MAX_FILE_SIZE:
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
                    linked_path = f"{DOWNLOAD_DIR}/video_{user_id}_{unique_id}_linked.mp4"
                    logger.info("[user=%s] threads linked inline video found", user_id)
                    try:
                        filepath = download_direct_url(nested_media[1], linked_path)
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

            if platform == "threads" and is_threads_no_video_error(exc):
                fallback_path = f"{DOWNLOAD_DIR}/video_{user_id}_{unique_id}_fallback.mp4"
                try:
                    filepath = download_threads_fallback(url, fallback_path)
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
        raise UserFacingError(f"Видео больше лимита Telegram ({SIZE_LIMIT_TEXT})")

    if last_error is not None:
        logger.info("[user=%s] all attempts failed: %s", user_id, safe_error_summary(last_error))
        raise last_error

    raise UserFacingError("Не удалось скачать видео.")


# =======================
# HANDLERS
# =======================


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    del context
    if not update.message:
        return

    await update.message.reply_text(
        "Пришли ссылку на YouTube (включая Shorts), X, Instagram, Threads или Facebook.\n"
        f"Видео больше {SIZE_LIMIT_TEXT} не поддерживаются."
    )


async def safe_edit_status(status_message, text: str):
    try:
        await status_message.edit_text(text)
    except Exception:
        logger.warning("Failed to edit status message")


def log_telegram_error(error: Exception):
    if isinstance(error, RetryAfter):
        logger.warning("Telegram rate limit; retry after %s seconds", error.retry_after)
    elif isinstance(error, NetworkError) and not isinstance(error, BadRequest):
        cause = error.__cause__
        logger.warning(
            "Temporary Telegram network error: %s (cause=%s)",
            type(error).__name__,
            type(cause).__name__ if cause else "unavailable",
        )
    else:
        logger.error("Unexpected Telegram error", exc_info=(type(error), error, error.__traceback__))


async def on_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log_telegram_error(context.error)


def read_mp4_dimensions(filepath: str) -> Optional[tuple[int, int]]:
    def boxes(file_obj, start, end):
        position = start
        while position + 8 <= end:
            file_obj.seek(position)
            header = file_obj.read(8)
            if len(header) != 8:
                return
            size, kind = struct.unpack(">I4s", header)
            header_size = 8
            if size == 1:
                extended = file_obj.read(8)
                if len(extended) != 8:
                    return
                size = struct.unpack(">Q", extended)[0]
                header_size = 16
            elif size == 0:
                size = end - position
            if size < header_size or position + size > end:
                return
            yield kind, position + header_size, position + size
            position += size

    try:
        with open(filepath, "rb") as file_obj:
            for kind, start, end in boxes(file_obj, 0, os.fstat(file_obj.fileno()).st_size):
                if kind != b"moov":
                    continue
                for kind, start, end in boxes(file_obj, start, end):
                    if kind != b"trak":
                        continue
                    track_header = None
                    is_video = False
                    for kind, start, end in boxes(file_obj, start, end):
                        if kind == b"tkhd" and end - start in (84, 96):
                            file_obj.seek(start)
                            track_header = file_obj.read(end - start)
                        elif kind == b"mdia":
                            for child, child_start, child_end in boxes(file_obj, start, end):
                                if child == b"hdlr" and child_end - child_start >= 12:
                                    file_obj.seek(child_start + 8)
                                    is_video = file_obj.read(4) == b"vide"
                    if not is_video or track_header is None:
                        continue
                    version = track_header[0]
                    if version not in (0, 1):
                        continue
                    width, height = (round(value / 65536) for value in struct.unpack(">II", track_header[-8:]))
                    # Track display dimensions include pixel aspect ratio; the matrix carries rotation.
                    offset = 40 if version == 0 else 52
                    a, b, _, c, d, *_ = struct.unpack(">9i", track_header[offset:offset + 36])
                    if a == d == 0 and b != 0 and c != 0:
                        width, height = height, width
                    if 0 < width <= 65535 and 0 < height <= 65535:
                        return width, height
    except (OSError, ValueError, struct.error):
        logger.warning("Could not read MP4 dimensions")
    return None


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    del context
    if not update.message or not update.effective_user:
        return

    user_id = update.effective_user.id
    url = extract_url(update.message.text or "")
    if url is None:
        return

    platform = parse_platform(url)
    if platform is None:
        return

    if ALLOWED_USER_IDS and (
        user_id not in ALLOWED_USER_IDS
        or update.effective_chat is None
        or update.effective_chat.type != "private"
    ):
        await update.message.reply_text("Доступ ограничен. Обратись к владельцу бота в личном чате.")
        return

    if user_id in ACTIVE_USERS:
        await update.message.reply_text("Твой предыдущий запрос ещё не завершён. Дождись ответа.")
        return

    allowed, wait = is_allowed(user_id)
    if not allowed:
        await update.message.reply_text(f"Подожди {wait} сек.")
        return

    if platform == "instagram" and urlparse(url).path.startswith("/reels/audio/"):
        await update.message.reply_text(
            "Это ссылка на аудиодорожку Instagram. Пришли ссылку на конкретный Reel: "
            "открой видео и выбери «Поделиться → Копировать ссылку»."
        )
        return

    ACTIVE_USERS.add(user_id)
    try:
        await process_download(update, url, user_id, platform)
    finally:
        ACTIVE_USERS.discard(user_id)


async def process_download(update, url, user_id, platform):
    status = None
    filepath: Optional[str] = None

    try:
        youtube = platform == "youtube"
        if DOWNLOAD_SEMAPHORE.locked() or (youtube and YOUTUBE_SEMAPHORE.locked()):
            status = await update.message.reply_text("В очереди на скачивание...")
        async with (YOUTUBE_SEMAPHORE if youtube else nullcontext()), DOWNLOAD_SEMAPHORE:
            if status is None:
                status = await update.message.reply_text("Загружаю...")
            else:
                await safe_edit_status(status, "Загружаю...")
            started = time.monotonic()
            filepath = await asyncio.to_thread(download_video, url, user_id, platform)
            elapsed = time.monotonic() - started

        await safe_edit_status(status, "Отправляю...")
        dimensions = await asyncio.to_thread(read_mp4_dimensions, filepath)
        video_options = {"supports_streaming": True}
        if dimensions:
            video_options.update(width=dimensions[0], height=dimensions[1])
        duration = await asyncio.to_thread(video_duration, filepath)
        logger.info("[user=%s] downloaded size_mib=%.2f resolution=%s duration_s=%s download_s=%.2f",
                    user_id, os.path.getsize(filepath) / 1024**2,
                    "%sx%s" % dimensions if dimensions else "unknown", duration, elapsed)
        send_started = time.monotonic()
        if TELEGRAM_API_URL:
            await update.message.reply_video(os.path.abspath(filepath), read_timeout=1800, **video_options)
        else:
            with open(filepath, "rb") as file_obj:
                await update.message.reply_video(file_obj, **video_options)
        logger.info("[user=%s] sent telegram_upload_s=%.2f", user_id, time.monotonic() - send_started)

    except UserFacingError as exc:
        logger.info("[user=%s] user-facing error: %s", user_id, exc)
        await safe_edit_status(status, str(exc))
    except (NetworkError, RetryAfter) as exc:
        log_telegram_error(exc)
        if status is None:
            return
        await safe_edit_status(
            status,
            "Telegram не смог обработать запрос. Попробуй позже."
            if isinstance(exc, BadRequest)
            else "Не удалось связаться с Telegram. Попробуй позже.",
        )
    except Exception:
        logger.exception("[user=%s] unexpected error", user_id)
        await safe_edit_status(status, "Не удалось скачать видео. Попробуй другую ссылку позже.")
    finally:
        if filepath and os.path.exists(filepath):
            os.remove(filepath)


# =======================
# MAIN
# =======================


def log_storage():
    free = shutil.disk_usage(DOWNLOAD_DIR).free // 1024**2
    used = 0
    with os.scandir(DOWNLOAD_DIR) as entries:
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    used += entry.stat(follow_symlinks=False).st_size
            except FileNotFoundError:
                continue
    level = logging.WARNING if free < 2048 or used >= 10 * 1024**3 else logging.INFO
    logger.log(level, "storage downloads used_mib=%d free_mib=%d", used // 1024**2, free)


def monitor_storage():
    while True:
        try:
            log_storage()
        except OSError as exc:
            logger.warning("storage check failed: %s", type(exc).__name__)
        time.sleep(900)


def main():
    clean_downloads()
    logger.info("Bot started")

    builder = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).concurrent_updates(
        max(12, MAX_PARALLEL_DOWNLOADS * 2)
    )
    if TELEGRAM_API_URL:
        builder.base_url(f"{TELEGRAM_API_URL}/bot").base_file_url(
            f"{TELEGRAM_API_URL}/file/bot"
        ).local_mode(True)
    app = builder.build()
    app.add_error_handler(on_telegram_error)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    threading.Thread(target=monitor_storage, daemon=True, name="storage").start()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
