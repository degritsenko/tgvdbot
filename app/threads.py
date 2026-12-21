import html
import http.client
import http.cookiejar
import ipaddress
import json
import os
import re
import socket
import urllib.request
from typing import Optional
from urllib.parse import urlparse

from . import config
from .utils import (
    UserFacingError,
    check_space,
    logger,
    parse_platform,
    validate_cookie_file,
)


MP4_URL_RE = re.compile(r"https?://[^\s\\\"'<>]+?\.mp4(?:\?[^\s\\\"'<>]*)?")
THREADS_JSON_RE = re.compile(
    r'<script type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.DOTALL,
)
THREADS_POST_CODE_RE = re.compile(r"/post/([\w-]+)")
THREADS_CRAWLER_USER_AGENT = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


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
    if os.path.isfile(config.THREADS_COOKIES):
        validate_cookie_file(config.THREADS_COOKIES)
        cookies.load(config.THREADS_COOKIES, ignore_discard=True, ignore_expires=True)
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
    if os.path.isfile(config.THREADS_COOKIES):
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
        if total > config.MAX_FILE_SIZE:
            raise UserFacingError(f"Видео больше лимита Telegram ({config.SIZE_LIMIT_TEXT})")
        check_space(config.DOWNLOAD_DIR, total)
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            if file_obj.tell() + len(chunk) > config.MAX_FILE_SIZE:
                raise UserFacingError(f"Видео больше лимита Telegram ({config.SIZE_LIMIT_TEXT})")
            check_space(config.DOWNLOAD_DIR, len(chunk))
            file_obj.write(chunk)
    return filepath


def download_threads_fallback(url: str, filepath: str) -> Optional[str]:
    _, page = fetch_threads_page(url)

    candidates = extract_threads_video_candidates(page)
    if len(candidates) != 1:
        logger.info("threads fallback skipped: candidates=%s", len(candidates))
        return None

    return download_direct_url(candidates[0], filepath)
