"""Environment settings and platform hosts."""

import os
from urllib.parse import urlparse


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
