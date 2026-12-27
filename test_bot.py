import asyncio
import functools
import subprocess
import tempfile
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from media import MediaError, download, public_link, recording_matches, spotify_track


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_youtube_choices_and_delivery(self):
        user_data = {}
        message = SimpleNamespace(
            text="https://youtu.be/example", reply_text=AsyncMock()
        )
        update = SimpleNamespace(
            effective_message=message, effective_chat=SimpleNamespace(type="private"),
            effective_user=SimpleNamespace(id=123),
        )
        context = SimpleNamespace(user_data=user_data, bot_data={"owners": {123}})
        await bot.link_message(update, context)
        buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([button.text for button in buttons], ["ویدئو", "فقط صدا (MP3)"])
        with patch("bot.deliver", new_callable=AsyncMock) as deliver:
            for index, mode in enumerate(("video", "audio")):
                with self.subTest(mode=mode):
                    await bot.link_message(update, context)
                    buttons = message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0]
                    update.callback_query = SimpleNamespace(
                        data=buttons[index].callback_data, answer=AsyncMock(),
                        edit_message_text=AsyncMock(), message=message,
                    )
                    deliver.reset_mock()
                    await bot.select_format(update, context)
                    deliver.assert_awaited_once_with(message, message.text, mode)
                    await bot.select_format(update, context)
                    deliver.assert_awaited_once()
                    self.assertFalse(context.bot_data["busy"])

    async def test_spotify_link_starts_youtube_audio_automatically(self):
        link = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
        message = SimpleNamespace(text=link, reply_text=AsyncMock())
        update = SimpleNamespace(
            effective_message=message, effective_chat=SimpleNamespace(type="private"),
            effective_user=SimpleNamespace(id=123),
        )
        context = SimpleNamespace(user_data={}, bot_data={"owners": {123}})
        with patch("bot.deliver", new_callable=AsyncMock) as deliver:
            await bot.link_message(update, context)
            deliver.assert_awaited_once_with(message, link, "audio", spotify=True)
        self.assertIn("یوتوب", message.reply_text.await_args.args[0])
        self.assertNotIn("reply_markup", message.reply_text.await_args.kwargs)
        self.assertFalse(context.bot_data["busy"])

    async def test_spotify_audio_delivery(self):
        url = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
        video = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        message = SimpleNamespace(reply_audio=AsyncMock())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "song.mp3")
            path.write_bytes(b"sample")
            with (
                patch("bot.spotify_source", return_value=(video, "Song — Artist")),
                patch("bot.download", return_value=([path], False)) as dl,
            ):
                await bot.deliver(message, url, "audio", spotify=True)
                self.assertEqual(dl.await_args.args[:2], (video, "audio"))
                self.assertIn(video, message.reply_audio.await_args.kwargs["caption"])

    async def test_no_spotify_download_when_youtube_match_fails(self):
        message = SimpleNamespace(reply_text=AsyncMock())
        url = "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
        with (
            patch("bot.spotify_source", side_effect=MediaError("همان آهنگ پیدا نشد.")),
            patch("bot.download", new_callable=AsyncMock) as download_media,
        ):
            await bot.deliver(message, url, "audio", spotify=True)
        download_media.assert_not_awaited()
        message.reply_text.assert_awaited_once_with("همان آهنگ پیدا نشد.")



    async def test_large_video_is_sent_as_lossless_numbered_parts(self):
        payload = bytes(range(12))
        message = SimpleNamespace(reply_text=AsyncMock(), reply_document=AsyncMock(),
                                  reply_video=AsyncMock())
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "video.mp4")
            path.write_bytes(payload)
            with patch("bot.UPLOAD_PART_BYTES", 5), patch("bot.download", return_value=([path], False)):
                await bot.deliver(message, "https://video.example/file", "video")
        message.reply_video.assert_not_awaited()
        files = [call.args[0] for call in message.reply_document.await_args_list]
        self.assertEqual([item.filename for item in files],
                         ["video.mp4.part001", "video.mp4.part002", "video.mp4.part003"])
        self.assertEqual(b"".join(item.input_file_content for item in files), payload)


class MediaTests(unittest.TestCase):
    def test_twitter_post_without_video_gets_specific_error(self):
        with tempfile.TemporaryDirectory() as folder, patch(
            "media.run_ytdlp",
            return_value=(1, "", "ERROR: [twitter] No video could be found in this tweet"),
        ) as run:
            with self.assertRaisesRegex(MediaError, "پست توییتر ویدئوی قابل دانلود ندارد"):
                asyncio.run(download("https://x.com/example/status/123", "video", folder))
            run.assert_awaited_once()

    def test_youtube_login_challenge_is_reported_before_quality_retry(self):
        error = "ERROR: [youtube] Sign in to confirm you’re not a bot"
        with tempfile.TemporaryDirectory() as folder, patch(
            "media.run_ytdlp", return_value=(1, "", error)
        ) as run:
            with self.assertRaisesRegex(MediaError, "مسیر فعلی سرور درخواست ورود"):
                asyncio.run(download("https://youtu.be/example", "video", folder))
            run.assert_awaited_once()

    def test_youtube_audio_uses_its_title_and_handles_duplicate_names(self):
        async def fixture(args, attempt, timeout):
            self.assertIn("after_move:%(.{filepath,title})j", args)
            import json
            rows = []
            for number in (1, 2):
                path = attempt / f"{number}.mp3"
                path.write_bytes(b"sample")
                rows.append(json.dumps({"filepath": str(path), "title": " آهنگ تست / Live "}))
            return 0, "\n".join(rows), ""

        with tempfile.TemporaryDirectory() as folder, patch(
            "media.run_ytdlp", side_effect=fixture
        ):
            files, partial = asyncio.run(download("https://youtu.be/example", "audio", folder))
            self.assertFalse(partial)
            self.assertEqual([file.name for file in files],
                             ["آهنگ_تست___Live.mp3", "آهنگ_تست___Live_2.mp3"])

    def test_link_validation(self):
        self.assertEqual(public_link(" https://x.com/example "), "https://x.com/example")
        for url in ("file:///tmp/video", "http://127.0.0.1/video", "https://user@site.com",
                    "https://site.com/video --option"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                public_link(url)

    def test_spotify_track_and_matching(self):
        ident = "4cOdK2wGLETKBW3PvgPWqT"
        self.assertEqual(spotify_track(f"https://open.spotify.com/intl-en/track/{ident}?si=1"), ident)
        self.assertIsNone(spotify_track(f"https://open.spotify.com/album/{ident}"))
        self.assertTrue(recording_matches("Example Song", "The Artist", {
            "title": "Example Song (Official Audio)", "uploader": "The Artist - Topic",
        }))
        self.assertFalse(recording_matches("Example Song", "The Artist", {
            "title": "The Artist - Example Song (Cover)", "uploader": "Someone Else",
        }))

    def test_real_media_pipeline(self):
        class QuietHandler(SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                pass

        with tempfile.TemporaryDirectory() as media_dir:
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x240",
                "-f", "lavfi", "-i", "sine=frequency=880", "-t", "1", "-c:v", "libx264",
                "-c:a", "aac", str(Path(media_dir, "sample.mp4")),
            ], check=True)
            handler = functools.partial(QuietHandler, directory=media_dir)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    link = f"http://127.0.0.1:{server.server_port}/sample.mp4"
                    for mode, suffix in (("audio", ".mp3"), ("video", ".mp4")):
                        with self.subTest(mode=mode), tempfile.TemporaryDirectory() as output:
                            files, partial = asyncio.run(download(link, mode, output))
                            self.assertEqual([path.suffix for path in files], [suffix])
                            self.assertFalse(partial)
                finally:
                    server.shutdown()
                    thread.join()


if __name__ == "__main__":
    unittest.main()
