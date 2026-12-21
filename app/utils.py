import logging
import os
import re
import shutil
import struct
import subprocess
import time
import traceback
from typing import Optional
from urllib.parse import urlparse

from . import config


logger = logging.getLogger("bot")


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
    if max(done, total) > config.MAX_FILE_SIZE:
        raise SizeExceeded()
    check_space(config.DOWNLOAD_DIR, max(0, total - done))


def clean_downloads(prefix=None, keep=None):
    cutoff = time.time() - 86400
    with os.scandir(config.DOWNLOAD_DIR) as entries:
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


URL_RE = re.compile(r"https?://[^\s)\]]+")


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
    if host in config.INSTAGRAM_HOSTS:
        return "instagram"
    if host in config.THREADS_HOSTS:
        return "threads"
    if host in config.X_HOSTS:
        return "x"
    if host in config.FACEBOOK_HOSTS:
        return "facebook"
    return None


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


def log_storage():
    free = shutil.disk_usage(config.DOWNLOAD_DIR).free // 1024**2
    used = 0
    with os.scandir(config.DOWNLOAD_DIR) as entries:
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
