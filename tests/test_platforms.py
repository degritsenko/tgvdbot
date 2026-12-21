import importlib
import os
import sys
import tempfile
import types
import unittest
import struct
from unittest.mock import patch


class PlatformParsingTest(unittest.TestCase):
    def test_facebook_uses_accepted_user_agent_without_instagram_cookies(self):
        options = self.downloader.build_ydl_opts("video.%(ext)s", "facebook", "best")
        self.assertEqual(options["user_agent"], "Mozilla/5.0")
        self.assertNotIn("cookiefile", options)

    def test_facebook_unavailable_video_stops_after_first_attempt(self):
        with patch.object(self.downloader, "download_with_format", side_effect=Exception("[facebook] Cannot parse data")) as download:
            with self.assertRaisesRegex(self.utils.UserFacingError, "Не удалось получить видео Facebook"):
                self.downloader.download_video("https://www.facebook.com/reel/123", 1, "facebook")
        download.assert_called_once()

    def test_parses_facebook_reels_and_share_links(self):
        for url in (
            "https://www.facebook.com/share/r/19d6VauoeB/",
            "https://www.facebook.com/reel/28528185410186795",
            "https://m.facebook.com/watch/?v=123",
            "https://fb.watch/example/",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.utils.parse_platform(url), "facebook")
        self.assertIsNone(self.utils.parse_platform("https://www.facebook.com.evil.example/reel/123"))

    def test_facebook_share_redirect_is_downloaded_as_original_reel(self):
        from unittest.mock import MagicMock
        source = "https://www.facebook.com/share/r/19d6VauoeB/"
        reel = "https://www.facebook.com/reel/28528185410186795?s=example"
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = reel
        downloader = MagicMock()
        downloader.__enter__.return_value = downloader
        downloader.extract_info.return_value = {"_filename": "facebook.mp4"}
        with patch.object(self.downloader.urllib.request, "urlopen", return_value=response), \
                patch.object(self.downloader.yt_dlp, "YoutubeDL", return_value=downloader):
            self.assertEqual(self.downloader.download_with_format(source, "video.%(ext)s", "facebook", "best"), "facebook.mp4")
        downloader.extract_info.assert_called_once_with(reel, download=True)

    def test_facebook_login_redirect_returns_friendly_error(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://www.facebook.com/login/?next=reel"
        with patch.object(self.downloader.urllib.request, "urlopen", return_value=response):
            with self.assertRaises(self.utils.UserFacingError):
                self.downloader.resolve_facebook_url("https://www.facebook.com/share/r/example/")

    def test_x_photo_post_returns_explanation_without_retry_or_traceback(self):
        import asyncio
        from unittest.mock import AsyncMock
        status = types.SimpleNamespace(edit_text=AsyncMock())
        message = types.SimpleNamespace(
            text="https://x.com/example/status/2103482956358750692",
            reply_text=AsyncMock(return_value=status),
            reply_video=AsyncMock(),
        )
        update = types.SimpleNamespace(message=message, effective_user=types.SimpleNamespace(id=1))
        error = Exception("ERROR: [twitter] 2103482956358750692: No video could be found in this tweet")
        with patch.object(self.bot, "is_allowed", return_value=(True, None)), \
                patch.object(self.downloader, "download_with_format", side_effect=error) as download, \
                patch.object(self.bot.logger, "exception") as unexpected:
            asyncio.run(self.bot.handle_message(update, None))
        download.assert_called_once()
        message.reply_video.assert_not_awaited()
        unexpected.assert_not_called()
        status.edit_text.assert_awaited_once()
        self.assertIn("не нашёл доступного видео", status.edit_text.call_args.args[0])
        self.assertIn("доступ к видео ограничен", status.edit_text.call_args.args[0])

    def test_x_other_errors_are_not_classified_as_missing_video(self):
        self.assertIsNone(self.downloader.classify_download_error(Exception("HTTP Error 403"), "x"))

    def test_instagram_single_photo_stops_after_one_attempt(self):
        from unittest.mock import MagicMock
        downloader = MagicMock()
        downloader.extract_info.return_value = {"id": "DeleSi1NwWH", "formats": []}
        downloader.__enter__.return_value = downloader
        with patch.object(self.downloader.yt_dlp, "YoutubeDL", return_value=downloader):
            with self.assertRaisesRegex(self.utils.UserFacingError, "нет доступного видео"):
                self.downloader.download_video("https://www.instagram.com/p/DeleSi1NwWH/", 1, "instagram")
        downloader.extract_info.assert_called_once()
        downloader.process_ie_result.assert_not_called()

    def test_instagram_no_formats_extraction_error_stops_after_one_attempt(self):
        with patch.object(self.downloader, "download_with_format", side_effect=Exception("[Instagram] DeleSi1NwWH: No video formats found!")) as download:
            with self.assertRaisesRegex(self.utils.UserFacingError, "нет доступного видео"):
                self.downloader.download_video("https://www.instagram.com/p/DeleSi1NwWH/", 1, "instagram")
        download.assert_called_once()

    def test_instagram_single_video_still_downloads(self):
        from unittest.mock import MagicMock
        video = {"id": "reel", "formats": [{"ext": "mp4", "url": "https://cdn.example/video.mp4"}]}
        downloader = MagicMock()
        downloader.extract_info.return_value = video
        downloader.process_ie_result.return_value = {"_filename": "reel.mp4"}
        downloader.__enter__.return_value = downloader
        with patch.object(self.downloader.yt_dlp, "YoutubeDL", return_value=downloader):
            self.assertEqual(self.downloader.download_with_format("https://www.instagram.com/reel/reel/", "video.%(ext)s", "instagram", "best"), "reel.mp4")
        downloader.process_ie_result.assert_called_once_with(video, download=True)

    def test_instagram_album_download_skips_photo_before_video(self):
        from unittest.mock import MagicMock
        photo = {"id": "DeyS7XYG4IX", "formats": []}
        video = {"id": "DeyS7XWmxYt", "formats": [{"url": "https://cdn.example/video.mp4", "ext": "mp4"}]}
        downloader = MagicMock()
        downloader.extract_info.return_value = {"_type": "playlist", "entries": iter([photo, video])}
        downloader.process_ie_result.return_value = {"_filename": "selected.mp4"}
        downloader.__enter__.return_value = downloader
        with patch.object(self.downloader.yt_dlp, "YoutubeDL", return_value=downloader):
            result = self.downloader.download_with_format("https://www.instagram.com/p/Dey7ryRm7Cp/?img_index=2", "video.%(ext)s", "instagram", "best")
        self.assertEqual(result, "selected.mp4")
        downloader.extract_info.assert_called_once_with("https://www.instagram.com/p/Dey7ryRm7Cp/?img_index=2", download=False, process=False)
        downloader.process_ie_result.assert_called_once_with(video, download=True)

    def test_instagram_photo_only_album_stops_after_one_attempt(self):
        from unittest.mock import MagicMock
        downloader = MagicMock()
        downloader.extract_info.return_value = {"_type": "playlist", "entries": [{"formats": []}]}
        downloader.__enter__.return_value = downloader
        with patch.object(self.downloader.yt_dlp, "YoutubeDL", return_value=downloader):
            with self.assertRaisesRegex(self.utils.UserFacingError, "нет доступного видео"):
                self.downloader.download_video("https://www.instagram.com/p/photos/", 1, "instagram")
        downloader.extract_info.assert_called_once()
        downloader.process_ie_result.assert_not_called()

    def test_instagram_album_selection_rejects_images_and_audio(self):
        image = {"formats": [{"url": "https://cdn.example/image.jpg", "ext": "jpg"}]}
        audio = {"formats": [{"url": "https://cdn.example/audio.m4a", "vcodec": "none"}]}
        video = {"formats": [{"url": "https://cdn.example/video.mp4", "ext": "mp4"}]}
        self.assertIs(self.downloader.select_instagram_video({"_type": "playlist", "entries": [image, audio, video]}), video)

    def test_telegram_network_errors_are_logged_without_traceback(self):
        import asyncio
        error = self.bot.NetworkError("Bad Gateway")
        context = types.SimpleNamespace(error=error)
        with patch.object(self.bot.logger, "warning") as warning, \
                patch.object(self.bot.logger, "error") as unexpected:
            asyncio.run(self.bot.on_telegram_error(None, context))
        warning.assert_called_once()
        self.assertNotIn("exc_info", warning.call_args.kwargs)
        unexpected.assert_not_called()

    def test_bad_request_retains_traceback(self):
        import asyncio
        error = self.bot.BadRequest("Invalid video")
        with patch.object(self.bot.logger, "error") as unexpected, \
                patch.object(self.bot.logger, "warning") as warning:
            asyncio.run(self.bot.on_telegram_error(None, types.SimpleNamespace(error=error)))
        self.assertEqual(unexpected.call_args.kwargs["exc_info"][1], error)
        warning.assert_not_called()

    def test_telegram_retry_after_is_logged_briefly(self):
        error = self.bot.RetryAfter(5)
        with patch.object(self.bot.logger, "warning") as warning:
            self.bot.log_telegram_error(error)
        self.assertEqual(warning.call_args.args[1], 5)
        self.assertNotIn("exc_info", warning.call_args.kwargs)

    def test_instagram_audio_link_returns_guidance_without_download(self):
        import asyncio
        from unittest.mock import AsyncMock
        message = types.SimpleNamespace(
            text="https://www.instagram.com/reels/audio/38621523344161322?vrfl=test",
            reply_text=AsyncMock(),
        )
        update = types.SimpleNamespace(message=message, effective_user=types.SimpleNamespace(id=1))
        with patch.object(self.bot, "is_allowed", return_value=(True, None)), \
                patch.object(self.downloader, "download_video") as download:
            asyncio.run(self.bot.handle_message(update, None))
        download.assert_not_called()
        message.reply_text.assert_awaited_once()
        self.assertIn("аудиодорожку Instagram", message.reply_text.call_args.args[0])
        self.assertIn("конкретный Reel", message.reply_text.call_args.args[0])

    def test_threads_mixed_carousel_selects_video_from_target_post(self):
        import json
        media = {"media_type": 8, "carousel_media": [
            {"media_type": 1, "image_versions2": {"candidates": [{"url": "https://scontent.cdninstagram.com/image.jpg"}]}},
            {"media_type": 2, "video_versions": [{"url": "https://scontent.cdninstagram.com/target.mp4"}]},
        ]}
        for linked in (True, False):
            with self.subTest(linked=linked):
                target = {"code": "DeMGdUOG06Y"}
                if linked:
                    target["text_post_app_info"] = {"linked_inline_media": media}
                else:
                    target.update(media)
                page = '<script type="application/json">' + json.dumps({
                    "recommendation": {"code": "other", "video_versions": [{"url": "https://scontent.cdninstagram.com/wrong.mp4"}]},
                    "target": target,
                }) + '</script>'
                self.assertEqual(self.threads.extract_threads_nested_media(page, "DeMGdUOG06Y"), ("video", "https://scontent.cdninstagram.com/target.mp4"))

    def test_mp4_dimensions_read_video_track_and_rotation(self):
        def box(kind, payload):
            return struct.pack(">I4s", len(payload) + 8, kind) + payload
        for version, rotated in [(0, False), (0, True), (1, False)]:
            with self.subTest(version=version, rotated=rotated):
                header = bytearray(84 if version == 0 else 96)
                header[0] = version
                offset = 40 if version == 0 else 52
                matrix = (0, 65536, 0, -65536, 0, 0, 0, 0, 1073741824) if rotated else (65536, 0, 0, 0, 65536, 0, 0, 0, 1073741824)
                struct.pack_into(">9i", header, offset, *matrix)
                struct.pack_into(">II", header, len(header) - 8, 720 * 65536, 1280 * 65536)
                audio = box(b"trak", box(b"tkhd", bytes(header)) + box(b"mdia", box(b"hdlr", b"\0" * 8 + b"soun")))
                video = box(b"trak", box(b"tkhd", bytes(header)) + box(b"mdia", box(b"hdlr", b"\0" * 8 + b"vide")))
                with tempfile.NamedTemporaryFile() as file_obj:
                    file_obj.write(box(b"mdat", b"not metadata") + box(b"moov", audio + video))
                    file_obj.flush()
                    self.assertEqual(self.utils.read_mp4_dimensions(file_obj.name), (1280, 720) if rotated else (720, 1280))

    def test_mp4_dimensions_ignore_invalid_file(self):
        with tempfile.NamedTemporaryFile() as file_obj:
            file_obj.write(b"invalid file")
            file_obj.flush()
            self.assertIsNone(self.utils.read_mp4_dimensions(file_obj.name))

    def test_nested_instagram_post_uses_instagram_downloader(self):
        import json
        source = "https://www.threads.com/@example/post/DeDrUjZn6j3"
        instagram = "https://www.instagram.com/reel/DbIGHHpRgHh/"
        page = '<script type="application/json">' + json.dumps({
            "code": "DeDrUjZn6j3", "text_post_app_info": {
                "linked_inline_media": {"media_type": 2, "code": "DbIGHHpRgHh", "video_versions": []},
                "link_preview_attachment": {"url": instagram},
            },
        }) + '</script>'
        self.assertEqual(self.threads.extract_threads_nested_media(page, "DeDrUjZn6j3"), ("post", instagram))
        with tempfile.TemporaryDirectory() as directory:
            downloaded = os.path.join(directory, "video.mp4")
            with open(downloaded, "wb") as file_obj:
                file_obj.write(b"video")
            def download(url, outtmpl, platform, selector):
                if url == source:
                    raise Exception("has no downloadable video")
                self.assertEqual(url, instagram)
                self.assertEqual(platform, "instagram")
                return downloaded
            with patch.object(self.downloader, "download_with_format", side_effect=download), \
                    patch.object(self.threads, "resolve_threads_nested_media", return_value=("post", instagram)):
                self.assertEqual(self.downloader.download_video(source, 1, "threads"), downloaded)

    def test_nested_media_retries_login_shell_with_crawler(self):
        with tempfile.NamedTemporaryFile() as cookie_file:
            with patch.object(self.config, "THREADS_COOKIES", cookie_file.name), \
                    patch.object(self.threads, "fetch_threads_page", side_effect=[
                        ("https://www.threads.com/login", "login shell"),
                        ("https://www.threads.com/@example/post/DeDrUjZn6j3", '<script type="application/json">{"code":"DeDrUjZn6j3","text_post_app_info":{"linked_inline_media":{"video_versions":[{"url":"https://scontent.cdninstagram.com/video.mp4"}]}}}</script>'),
                    ]) as fetch:
                self.assertEqual(self.threads.resolve_threads_nested_media("https://www.threads.com/share/example/"), ("video", "https://scontent.cdninstagram.com/video.mp4"))
                self.assertTrue(fetch.call_args.kwargs["crawler"])

    def test_threads_page_request_sends_session_cookie_without_changing_source(self):
        cookie_data = (
            "# Netscape HTTP Cookie File\n"
            ".threads.com\tTRUE\t/\tTRUE\t2000000000\tsessionid\ttest-session\n"
        )
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def geturl(self):
                return "https://www.threads.com/@example/post/example"
            def read(self):
                return b"post HTML"

        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "threads.txt")
            with open(source, "w") as file_obj:
                file_obj.write(cookie_data)
            def create_opener(handler):
                class Opener:
                    def open(inner_self, request, timeout):
                        handler.cookiejar.add_cookie_header(request)
                        self.assertEqual(request.get_header("Cookie"), "sessionid=test-session")
                        self.assertNotIn("Googlebot", request.get_header("User-agent"))
                        return Response()
                return Opener()
            with patch.object(self.config, "THREADS_COOKIES", source), \
                    patch.object(self.threads.urllib.request, "build_opener", side_effect=create_opener):
                self.assertEqual(self.threads.fetch_threads_page("https://www.threads.com/share/example/")[1], "post HTML")
            with open(source) as file_obj:
                self.assertEqual(file_obj.read(), cookie_data)

    def test_html_fallback_rate_limit_reports_server_limit(self):
        with patch.object(self.downloader, "download_with_format", side_effect=Exception("has no downloadable video")), \
                patch.object(self.threads, "resolve_threads_nested_media", return_value=None), \
                patch.object(self.threads, "download_threads_fallback", side_effect=Exception("HTTP Error 429: Too Many Requests")):
            with self.assertRaisesRegex(self.utils.UserFacingError, "Threads временно ограничил"):
                self.downloader.download_video("https://www.threads.com/share/_ok8MnZNB/", 1, "threads")

    def test_nested_lookup_rate_limit_stops_without_fallback(self):
        with patch.object(self.downloader, "download_with_format", side_effect=Exception("has no downloadable video")), \
                patch.object(self.threads, "resolve_threads_nested_media", side_effect=Exception("HTTP Error 429: Too Many Requests")), \
                patch.object(self.threads, "download_threads_fallback") as fallback:
            with self.assertRaisesRegex(self.utils.UserFacingError, "Threads временно ограничил"):
                self.downloader.download_video("https://www.threads.com/share/_ok8MnZNB/", 1, "threads")
            fallback.assert_not_called()

    def test_download_preserves_original_cookies_when_ydl_saves(self):
        original = b"# Netscape HTTP Cookie File\n"
        class SavingDownloader:
            def __init__(self, options):
                self.cookie_path = options["cookiefile"]
            def __enter__(self):
                return self
            def extract_info(self, url, download):
                return {"_filename": "video.mp4"}
            def __exit__(self, *args):
                with open(self.cookie_path, "wb") as file_obj:
                    file_obj.write(b"updated cookies")

        with tempfile.TemporaryDirectory() as directory:
            source = os.path.join(directory, "threads.txt")
            with open(source, "wb") as file_obj:
                file_obj.write(original)
            with patch.object(self.config, "THREADS_COOKIES", source), \
                    patch.object(self.downloader.yt_dlp, "YoutubeDL", SavingDownloader):
                result = self.downloader.download_with_format("https://www.threads.com/share/example/", "video.%(ext)s", "threads", "best")
            with open(source, "rb") as file_obj:
                self.assertEqual(file_obj.read(), original)
            self.assertEqual(result, "video.mp4")

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token")
        os.environ.setdefault("DOWNLOAD_DIR", "/tmp/tgvdbot-tests")
        cls._install_dependency_stubs()
        cls.bot = importlib.import_module("app.bot")
        cls.config = importlib.import_module("app.config")
        cls.downloader = importlib.import_module("app.downloader")
        cls.threads = importlib.import_module("app.threads")
        cls.utils = importlib.import_module("app.utils")

    @staticmethod
    def _install_dependency_stubs():
        yt_dlp = types.ModuleType("yt_dlp")
        yt_dlp.YoutubeDL = object
        sys.modules.setdefault("yt_dlp", yt_dlp)

        telegram = types.ModuleType("telegram")
        telegram.Update = object
        sys.modules.setdefault("telegram", telegram)

        telegram_error = types.ModuleType("telegram.error")
        class NetworkError(Exception):
            pass
        class BadRequest(NetworkError):
            pass
        class RetryAfter(Exception):
            def __init__(self, retry_after):
                super().__init__(retry_after)
                self.retry_after = retry_after
        telegram_error.NetworkError = NetworkError
        telegram_error.BadRequest = BadRequest
        telegram_error.RetryAfter = RetryAfter
        sys.modules.setdefault("telegram.error", telegram_error)

        telegram_ext = types.ModuleType("telegram.ext")
        telegram_ext.ApplicationBuilder = object
        telegram_ext.CommandHandler = object
        telegram_ext.ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=object)
        telegram_ext.MessageHandler = object
        telegram_ext.filters = types.SimpleNamespace(TEXT=object(), COMMAND=object())
        sys.modules.setdefault("telegram.ext", telegram_ext)

    def test_parses_threads_share_urls(self):
        self.assertEqual(
            self.utils.parse_platform("https://www.threads.com/share/BBZwkPWZ5c/"),
            "threads",
        )

    def test_extracts_plain_url_from_markdown_link(self):
        text = (
            "[https://www.threads.com/share/BBZwkPWZ5c/]"
            "(https://www.threads.com/share/BBZwkPWZ5c/)"
        )

        self.assertEqual(
            self.utils.extract_url(text),
            "https://www.threads.com/share/BBZwkPWZ5c/",
        )

    def test_extracts_instagram_url_from_markdown_link(self):
        text = (
            "[https://www.instagram.com/reel/DUtBRu1jUiA/]"
            "(https://www.instagram.com/reel/DUtBRu1jUiA/)"
        )

        url = self.utils.extract_url(text)

        self.assertEqual(url, "https://www.instagram.com/reel/DUtBRu1jUiA/")
        self.assertEqual(self.utils.parse_platform(url), "instagram")

    def test_parses_existing_supported_platforms(self):
        cases = {
            "https://x.com/rainmaker1973/status/2021539093793153320": "x",
            "https://www.instagram.com/reel/DUtBRu1jUiA/": "instagram",
        }

        for url, platform in cases.items():
            with self.subTest(url=url):
                self.assertEqual(self.utils.parse_platform(url), platform)

    def test_classifies_threads_posts_without_downloadable_video_as_user_error(self):
        error = Exception(
            "ERROR: [threads] Post \"DdpQFzxEsAC\" has no downloadable video "
            "(text-only or unsupported)"
        )

        result = self.downloader.classify_download_error(error, "threads")

        self.assertIsInstance(result, self.utils.UserFacingError)
        self.assertEqual(str(result), "В этом Threads-посте нет видео для скачивания.")

    def test_builds_ydl_options_with_threads_cookies(self):
        original_threads_cookies = self.config.THREADS_COOKIES
        with tempfile.NamedTemporaryFile() as cookies_file:
            self.config.THREADS_COOKIES = cookies_file.name
            try:
                options = self.downloader.build_ydl_opts("video.%(ext)s", "threads", "best")
            finally:
                self.config.THREADS_COOKIES = original_threads_cookies

        self.assertEqual(options["cookiefile"], cookies_file.name)

    def test_extracts_single_threads_mp4_candidate_from_escaped_html(self):
        html = (
            '"video_url":"https:\\/\\/scontent-fra5-1.cdninstagram.com\\/video.mp4'
            '?efg=1\\u0026token=abc"'
        )

        self.assertEqual(
            self.threads.extract_threads_video_candidates(html),
            ["https://scontent-fra5-1.cdninstagram.com/video.mp4?efg=1&token=abc"],
        )

    def test_deduplicates_threads_mp4_candidates(self):
        html = (
            '"https:\\/\\/scontent-fra5-1.cdninstagram.com\\/video.mp4?token=abc" '
            '"https://scontent-fra5-1.cdninstagram.com/video.mp4?token=abc"'
        )

        self.assertEqual(
            self.threads.extract_threads_video_candidates(html),
            ["https://scontent-fra5-1.cdninstagram.com/video.mp4?token=abc"],
        )

    def test_ignores_threads_static_asset_mp4_candidates(self):
        html = '{"uri":"https://static.cdninstagram.com/rsrc.php/y_/r/i8Ek3A1myhR.mp4"}'

        self.assertEqual(self.threads.extract_threads_video_candidates(html), [])

    def test_extracts_quoted_permalink_only_from_target_threads_post(self):
        page = """
            <script type="application/json">
            {
                "payload": {
                    "code": "Ddrd3bJFpAI",
                    "text_post_app_info": {
                        "share_info": {
                            "quoted_attachment_post": {
                                "code": "DdpSTL-miG4",
                                "permalink": "https://www.threads.com/@larkingrimm/post/DdpSTL-miG4"
                            }
                        }
                    }
                },
                "recommendation": {
                    "code": "Ddifferent",
                    "text_post_app_info": {
                        "share_info": {
                            "quoted_attachment_post": {
                                "permalink": "https://www.threads.com/@wrong/post/Dwrong"
                            }
                        }
                    }
                }
            }
            </script>
        """

        self.assertEqual(
            self.threads.extract_threads_nested_media(page, "Ddrd3bJFpAI"),
            ("post", "https://www.threads.com/@larkingrimm/post/DdpSTL-miG4"),
        )

    def test_extracts_linked_inline_video_only_from_target_threads_post(self):
        page = """
            <script type="application/json">
            {
                "payload": {
                    "code": "DdpQFzxEsAC",
                    "text_post_app_info": {
                        "linked_inline_media": {
                            "video_versions": [{
                                "url": "https://scontent-fra3-2.cdninstagram.com/target.mp4?token=target"
                            }]
                        }
                    }
                },
                "recommendation": {
                    "code": "Ddifferent",
                    "text_post_app_info": {
                        "linked_inline_media": {
                            "video_versions": [{
                                "url": "https://scontent-fra3-2.cdninstagram.com/wrong.mp4?token=wrong"
                            }]
                        }
                    }
                }
            }
            </script>
        """

        self.assertEqual(
            self.threads.extract_threads_nested_media(page, "DdpQFzxEsAC"),
            ("video", "https://scontent-fra3-2.cdninstagram.com/target.mp4?token=target"),
        )

    def test_download_video_uses_threads_fallback_for_no_video_error(self):
        original_download = self.downloader.download_with_format
        original_fallback = self.threads.download_threads_fallback
        original_resolver = self.threads.resolve_threads_nested_media
        with tempfile.TemporaryDirectory() as tmpdir:
            self.enterContext(patch.object(self.config, "DOWNLOAD_DIR", tmpdir))
            fallback_file = os.path.join(tmpdir, "fallback.mp4")

            def fail_download(*args, **kwargs):
                raise Exception(
                    "ERROR: [threads] Post \"DdpQFzxEsAC\" has no downloadable video "
                    "(text-only or unsupported)"
                )

            def fallback(url, filepath):
                del url, filepath
                with open(fallback_file, "wb") as file_obj:
                    file_obj.write(b"video")
                return fallback_file

            self.downloader.download_with_format = fail_download
            self.threads.download_threads_fallback = fallback
            self.threads.resolve_threads_nested_media = lambda url: None
            try:
                result = self.downloader.download_video("https://www.threads.com/share/BAUfwPpG0q/", 1, "threads")
            finally:
                self.downloader.download_with_format = original_download
                self.threads.download_threads_fallback = original_fallback
                self.threads.resolve_threads_nested_media = original_resolver

        self.assertEqual(result, fallback_file)

    def test_download_video_retries_quoted_threads_post(self):
        original_download = self.downloader.download_with_format
        original_fallback = self.threads.download_threads_fallback
        original_resolver = self.threads.resolve_threads_nested_media
        source_url = "https://www.threads.com/share/BAXFw0Tp7U/"
        quoted_url = "https://www.threads.com/@larkingrimm/post/DdpSTL-miG4"
        calls = []

        with tempfile.TemporaryDirectory() as tmpdir:
            self.enterContext(patch.object(self.config, "DOWNLOAD_DIR", tmpdir))
            downloaded_file = os.path.join(tmpdir, "quoted.mp4")

            def download(url, *args, **kwargs):
                del args, kwargs
                calls.append(url)
                if url == source_url:
                    raise Exception(
                        'ERROR: [threads] Post "Ddrd3bJFpAI" has no downloadable video '
                        "(text-only or unsupported)"
                    )
                with open(downloaded_file, "wb") as file_obj:
                    file_obj.write(b"video")
                return downloaded_file

            def fallback(*args, **kwargs):
                raise AssertionError("direct fallback must not run for a quoted video")

            self.downloader.download_with_format = download
            self.threads.download_threads_fallback = fallback
            self.threads.resolve_threads_nested_media = lambda url: ("post", quoted_url)
            try:
                result = self.downloader.download_video(source_url, 1, "threads")
            finally:
                self.downloader.download_with_format = original_download
                self.threads.download_threads_fallback = original_fallback
                self.threads.resolve_threads_nested_media = original_resolver

        self.assertEqual(result, downloaded_file)
        self.assertEqual(calls, [source_url, quoted_url])

    def test_download_video_uses_linked_inline_threads_video(self):
        original_download = self.downloader.download_with_format
        original_direct_download = self.threads.download_direct_url
        original_fallback = self.threads.download_threads_fallback
        original_resolver = self.threads.resolve_threads_nested_media
        source_url = "https://www.threads.com/share/BCOTfVocy9/"
        video_url = "https://scontent-fra3-2.cdninstagram.com/target.mp4?token=target"

        with tempfile.TemporaryDirectory() as tmpdir:
            self.enterContext(patch.object(self.config, "DOWNLOAD_DIR", tmpdir))

            def fail_download(url, *args, **kwargs):
                del args, kwargs
                self.assertEqual(url, source_url)
                raise Exception(
                    'ERROR: [threads] Post "DdpQFzxEsAC" has no downloadable video '
                    "(text-only or unsupported)"
                )

            def direct_download(url, filepath):
                self.assertEqual(url, video_url)
                with open(filepath, "wb") as file_obj:
                    file_obj.write(b"linked-video")
                return filepath

            def fallback(*args, **kwargs):
                raise AssertionError("generic fallback must not run for linked inline media")

            self.downloader.download_with_format = fail_download
            self.threads.download_direct_url = direct_download
            self.threads.download_threads_fallback = fallback
            self.threads.resolve_threads_nested_media = lambda url: ("video", video_url)
            try:
                result = self.downloader.download_video(source_url, 1, "threads")
                with open(result, "rb") as file_obj:
                    content = file_obj.read()
            finally:
                self.downloader.download_with_format = original_download
                self.threads.download_direct_url = original_direct_download
                self.threads.download_threads_fallback = original_fallback
                self.threads.resolve_threads_nested_media = original_resolver

        self.assertEqual(content, b"linked-video")

    def test_download_video_stops_after_first_threads_rate_limit(self):
        original_download = self.downloader.download_with_format
        attempts = 0

        def fail_download(*args, **kwargs):
            nonlocal attempts
            del args, kwargs
            attempts += 1
            raise Exception(
                "ERROR: [threads] Unable to download webpage: "
                "HTTP Error 429: Too Many Requests"
            )

        self.downloader.download_with_format = fail_download
        try:
            with self.assertRaisesRegex(
                self.utils.UserFacingError,
                "Threads временно ограничил запросы с сервера",
            ):
                self.downloader.download_video(
                    "https://www.threads.com/share/BCOTfVocy9/",
                    1,
                    "threads",
                )
        finally:
            self.downloader.download_with_format = original_download

        self.assertEqual(attempts, 1)


if __name__ == "__main__":
    unittest.main()
