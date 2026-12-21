import asyncio
import io
import logging
import os
import socket
import tempfile
import types
import unittest
import urllib.request
from unittest.mock import AsyncMock, patch


class SecurityTests(unittest.TestCase):
    def test_instagram_public_reel_retries_with_cookies_only_for_login(self):
        with tempfile.NamedTemporaryFile() as cookie_file:
            with patch.object(self.config, "INSTAGRAM_COOKIES", cookie_file.name), patch.object(self.downloader, "_download_with_format", side_effect=[Exception("You need to log in to access this content"), "video.mp4"]) as download:
                self.assertEqual(self.downloader.download_with_format("https://www.instagram.com/reel/test/", "video.%(ext)s", "instagram", "best"), "video.mp4")
        self.assertEqual(download.call_count, 2)
        self.assertEqual(download.call_args_list[0].kwargs, {"use_cookies": False})
        self.assertEqual(download.call_args_list[1].kwargs, {})

    def test_instagram_public_reel_does_not_retry_with_cookies_for_json_error(self):
        with patch.object(self.downloader, "_download_with_format", side_effect=Exception("Failed to parse JSON")) as download:
            with self.assertRaises(Exception):
                self.downloader.download_with_format("https://www.instagram.com/reel/test/", "video.%(ext)s", "instagram", "best")
        download.assert_called_once_with("https://www.instagram.com/reel/test/", "video.%(ext)s", "instagram", "best", use_cookies=False)

    def test_instagram_stories_keep_authenticated_mode(self):
        with patch.object(self.downloader, "_download_with_format", return_value="story.mp4") as download:
            self.downloader.download_with_format("https://www.instagram.com/stories/test/123/", "video.%(ext)s", "instagram", "best")
        download.assert_called_once_with("https://www.instagram.com/stories/test/123/", "video.%(ext)s", "instagram", "best")

    def test_unknown_diagnostic_redacts_normalized_control_and_percent_variants(self):
        diagnostic = self.downloader.SafeYDLLogger()
        diagnostic.add_secrets({"DUMMYabc123XYZ", "dummy:alpha"})
        for value in ("DUMMYabc\x00123XYZ", "dummy%3aalpha", "dummy%253aalpha"):
            with self.subTest(value=value):
                detail = diagnostic.diagnostic("unexpected " + value)
                self.assertNotIn("DUMMYabc123XYZ", detail)
                self.assertNotIn("dummy:alpha", detail)
                self.assertNotIn("dummy%3Aalpha", detail)
                self.assertIn("[redacted]", detail)
        self.assertNotIn("abc123xyz", diagnostic.diagnostic("Autho\x00rization: abc123xyz"))

    def test_unknown_diagnostic_keeps_explanation_and_redacts_values(self):
        diagnostic = self.downloader.SafeYDLLogger()
        diagnostic.add_secrets({"privatevalue12345", "encoded%3Avalue12345"})
        message = 'Service rejected request: privatevalue12345 encoded:value12345 at https://example.invalid/privatevalue12345?x=value "quotedvalue"'
        detail = diagnostic.diagnostic(message)
        self.assertIn("Service rejected request", detail)
        self.assertNotIn("privatevalue12345", detail)
        self.assertNotIn("encoded:value12345", detail)
        self.assertNotIn("example.invalid", detail)
        self.assertNotIn("quotedvalue", detail)

    def test_unknown_authentication_diagnostic_is_omitted(self):
        detail = self.downloader.SafeYDLLogger().diagnostic("Authorization: abc123xyz")
        self.assertNotIn("abc123xyz", detail)
        self.assertIn("credential-related diagnostic omitted", detail)

    def test_unknown_diagnostic_is_one_bounded_line(self):
        detail = self.downloader.SafeYDLLogger().diagnostic("Unexpected response " + "word " * 200 + "\nSECOND_LINE_SHOULD_NOT_APPEAR")
        self.assertNotIn("SECOND_LINE_SHOULD_NOT_APPEAR", detail)
        self.assertNotIn("\n", detail)
        self.assertLessEqual(len(detail.split(" detail=", 1)[1]), 240)

    def test_safe_diagnostics_identify_causes_without_secret_values(self):
        cases = (
            ("You need to log in to access this content", "login_required"),
            ("HTTP Error 429: Too Many Requests", "rate_limited"),
            ("HTTP Error 403: Forbidden", "http_error"),
            ("The provided Instagram account cookies are no longer valid", "cookies_invalid"),
            ("Instagram sent an empty media response", "empty_media_response"),
            ("Unable to extract shared data", "extraction_failed"),
            ("No video formats found!", "no_video"),
            ("Requested format is not available", "format_unavailable"),
            ("The read operation timed out", "network_timeout"),
            ("unrecognized error", "unknown"),
        )
        for message, category in cases:
            with self.subTest(category=category):
                summary = self.utils.safe_error_summary(Exception(message + " sessionid=SYNTHETIC_SESSION_NOT_REAL"))
                self.assertIn("category=" + category, summary)
                self.assertNotIn("SYNTHETIC_SESSION_NOT_REAL", summary)
                self.assertNotIn("sessionid", summary)
        self.assertIn("http=403", self.utils.safe_error_summary(Exception("HTTP Error 403: Forbidden")))

    def test_safe_diagnostics_find_http_status_in_exception_chain(self):
        import urllib.error
        cause = urllib.error.HTTPError("https://example.invalid/?token=SYNTHETIC_SESSION_NOT_REAL", 401, "unauthorized", {}, None)
        outer = RuntimeError("wrapped extraction failure")
        outer.__cause__ = cause
        summary = self.utils.safe_error_summary(outer)
        self.assertIn("http=401", summary)
        self.assertIn("category=login_required", summary)
        self.assertNotIn("SYNTHETIC_SESSION_NOT_REAL", summary)
        cause.close()

    def test_ydl_logger_and_formatter_keep_safe_diagnostics(self):
        with self.assertLogs(self.bot.logger, level="WARNING") as output:
            self.downloader.SafeYDLLogger().error("HTTP Error 429: Too Many Requests; cookie=SYNTHETIC_SESSION_NOT_REAL")
        self.assertIn("category=rate_limited", " ".join(output.output))
        self.assertIn("http=429", " ".join(output.output))
        self.assertNotIn("SYNTHETIC_SESSION_NOT_REAL", " ".join(output.output))
        error = RuntimeError("HTTP Error 403: cookie=SYNTHETIC_SESSION_NOT_REAL")
        record = logging.LogRecord("review", logging.ERROR, __file__, 1, "Unexpected error", (), (type(error), error, None))
        text = self.utils.SafeLogFormatter().format(record)
        self.assertIn("http=403", text)
        self.assertNotIn("SYNTHETIC_SESSION_NOT_REAL", text)

    @classmethod
    def setUpClass(cls):
        from tests.test_platforms import PlatformParsingTest
        PlatformParsingTest.setUpClass()
        cls.bot = PlatformParsingTest.bot
        cls.config = PlatformParsingTest.config
        cls.downloader = PlatformParsingTest.downloader
        cls.threads = PlatformParsingTest.threads
        cls.utils = PlatformParsingTest.utils

    def test_malformed_cookies_are_rejected_before_loading_without_secret(self):
        secret = "SYNTHETIC_SESSION_NOT_REAL"
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "threads.txt")
            with open(path, "w") as file_obj:
                file_obj.write("# Netscape HTTP Cookie File\n.threads.com TRUE / TRUE 2000000000 sessionid " + secret + "\n")
            with patch.object(self.config, "THREADS_COOKIES", path), \
                    patch.object(self.downloader.yt_dlp, "YoutubeDL") as downloader:
                with self.assertRaises(self.utils.UserFacingError) as error:
                    self.downloader.download_with_format("https://www.threads.com/@test/post/test", "video.%(ext)s", "threads", "best")
                downloader.assert_not_called()
                self.assertNotIn(secret, str(error.exception))
                self.assertIn("строка 2", str(error.exception))

    def test_valid_httponly_cookie_is_accepted(self):
        with tempfile.NamedTemporaryFile(mode="w") as file_obj:
            file_obj.write("# Netscape HTTP Cookie File\n#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t2000000000\tsessionid\tSYNTHETIC\n")
            file_obj.flush()
            self.utils.validate_cookie_file(file_obj.name)

    def test_ydl_diagnostics_and_exception_formatter_do_not_reveal_secret(self):
        secret = "SYNTHETIC_SESSION_NOT_REAL"
        with self.assertLogs(self.bot.logger, level="WARNING") as output:
            diagnostic = self.downloader.SafeYDLLogger()
            diagnostic.warning("bad cookie " + secret)
            diagnostic.error("bad cookie " + secret)
        self.assertNotIn(secret, " ".join(output.output))
        error = RuntimeError(secret)
        record = logging.LogRecord("review", logging.ERROR, __file__, 1, "Unexpected error", (), (type(error), error, None))
        self.assertNotIn(secret, self.utils.SafeLogFormatter().format(record))

    def test_cookie_copy_permissions_and_cleanup(self):
        paths = []
        testcase = self
        class Downloader:
            def __init__(self, options):
                path = options["cookiefile"]
                paths.append(path)
                testcase.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
                testcase.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
            def __enter__(self):
                return self
            def extract_info(self, *args, **kwargs):
                raise RuntimeError("extraction failed")
            def __exit__(self, *args):
                pass
        with tempfile.NamedTemporaryFile(mode="w") as source:
            source.write("# Netscape HTTP Cookie File\n")
            source.flush()
            with patch.object(self.config, "THREADS_COOKIES", source.name), \
                    patch.object(self.downloader.yt_dlp, "YoutubeDL", Downloader):
                with self.assertRaises(RuntimeError):
                    self.downloader.download_with_format("https://www.threads.com/@test/post/test", "video.%(ext)s", "threads", "best")
            self.assertTrue(os.path.exists(source.name))
        self.assertTrue(paths)
        self.assertTrue(all(not os.path.exists(path) for path in paths))

    def test_media_domain_boundaries_and_https(self):
        for url in ("https://fbcdn.net.evil.invalid/v.mp4", "https://evilcdninstagram.com/v.mp4", "http://scontent.fbcdn.net/v.mp4", "https://user:password@scontent.fbcdn.net/v.mp4", "https://scontent.fbcdn.net:8080/v.mp4", "https://static.cdninstagram.com/v.mp4"):
            with self.subTest(url=url):
                self.assertFalse(self.threads.is_threads_media_url(url))
        self.assertTrue(self.threads.is_threads_media_url("https://scontent.fbcdn.net/v.mp4"))

    def test_media_dns_rejects_private_and_mixed_addresses(self):
        for addresses in (["127.0.0.1"], ["10.0.0.1"], ["169.254.169.254"], ["::1"], ["8.8.8.8", "192.168.1.1"]):
            records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses]
            with self.subTest(addresses=addresses), patch.object(self.threads.socket, "getaddrinfo", return_value=records), patch.object(self.threads.socket, "create_connection") as connect:
                with self.assertRaises(self.utils.UserFacingError):
                    self.threads.create_public_connection(("scontent.fbcdn.net", 443))
                connect.assert_not_called()

    def test_media_connects_to_validated_numeric_address(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        with patch.object(self.threads.socket, "getaddrinfo", return_value=records), patch.object(self.threads.socket, "create_connection") as connect:
            self.threads.create_public_connection(("scontent.fbcdn.net", 443), 30)
        connect.assert_called_once_with(("8.8.8.8", 443), 30, None)

    def test_media_redirect_rejects_foreign_host_and_private_ip(self):
        handler = self.threads.SafeMediaRedirectHandler()
        request = urllib.request.Request("https://scontent.fbcdn.net/video.mp4")
        with self.assertRaises(self.utils.UserFacingError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://evil.invalid/video.mp4")
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]
        with patch.object(self.threads.socket, "getaddrinfo", return_value=records):
            with self.assertRaises(self.utils.UserFacingError):
                handler.redirect_request(request, None, 302, "Found", {}, "https://scontent.fbcdn.net/video.mp4")

    def test_allowlist_blocks_unknown_users_and_group_downloads(self):
        for user_id, chat_type in ((2, "private"), (1, "group")):
            message = types.SimpleNamespace(text="https://x.com/test/status/1", reply_text=AsyncMock())
            update = types.SimpleNamespace(message=message, effective_user=types.SimpleNamespace(id=user_id), effective_chat=types.SimpleNamespace(type=chat_type))
            with patch.object(self.config, "ALLOWED_USER_IDS", {1}), patch.object(self.downloader, "download_video") as download:
                asyncio.run(self.bot.handle_message(update, None))
            download.assert_not_called()
            self.assertIn("Доступ ограничен", message.reply_text.call_args.args[0])
