import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from bot import PollingRequest
from media import run_ytdlp
from proxy_run import read_subscription, settings, wait_ready


class ProxySettingsTests(unittest.TestCase):
    def test_each_route_uses_its_own_target_and_has_no_direct_fallback(self):
        url = "https://subscriptions.example/nodes"
        config = settings(url, 17890)
        self.assertFalse(config["allow-lan"])
        self.assertEqual(config["bind-address"], "127.0.0.1")
        self.assertEqual(config["rules"][0], "DOMAIN,api.telegram.org,Telegram")
        self.assertIn("DOMAIN-SUFFIX,youtube.com,YouTube", config["rules"])
        self.assertIn("DOMAIN-SUFFIX,googlevideo.com,YouTube", config["rules"])
        self.assertEqual(config["rules"][-1], "MATCH,Media")
        for group in config["proxy-groups"][:2]:
            provider = config["proxy-providers"][group["use"][0]]
            self.assertEqual(provider["url"], url)
            self.assertEqual(provider["health-check"]["url"], group["url"])
            self.assertEqual(group["type"], "url-test")
            self.assertEqual(provider["interval"], 3600)
            self.assertEqual(group["tolerance"], 0)
            self.assertEqual(group["empty-fallback"], "REJECT")

    def test_subscription_file_takes_precedence(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "subscription")
            path.write_text("https://subscriptions.example/private\n")
            with patch.dict(os.environ, {
                "GALAD_SUBSCRIPTION_FILE": str(path),
                "GALAD_SUBSCRIPTION_URL": "https://unused.example",
            }):
                self.assertEqual(read_subscription(), "https://subscriptions.example/private")


class ProxyForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_downloader_and_child_process_get_the_proxy_without_credentials(self):
        proxy = "http://127.0.0.1:17890"
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {
            "GALAD_HTTP_PROXY": proxy,
            "GALAD_SUBSCRIPTION_URL": "https://subscriptions.example/private",
            "TELEGRAM_BOT_TOKEN": "123:example",
        }), patch("media.asyncio.create_subprocess_exec", new_callable=AsyncMock) as spawn:
            child = spawn.return_value
            child.communicate = AsyncMock(return_value=(b"", b""))
            child.returncode = 0
            await run_ytdlp(["--", "https://video.example/file"], folder, 5)
        args, kwargs = spawn.await_args
        self.assertEqual(args[args.index("--proxy") + 1], proxy)
        self.assertEqual(kwargs["env"]["https_proxy"], proxy)
        self.assertNotIn("GALAD_SUBSCRIPTION_URL", kwargs["env"])
        self.assertNotIn("TELEGRAM_BOT_TOKEN", kwargs["env"])

    async def test_youtube_challenge_picks_a_route_that_accepts_the_same_link(self):
        selected = []
        async def handler(request):
            if request.method == "GET":
                return httpx.Response(200, json={"now": "Media", "all": ["Media", "bad", "good"]})
            selected.append(json.loads(request.content)["name"])
            return httpx.Response(204)

        target = "https://youtu.be/test"
        args = ["-x", "--", target]
        with patch.dict(os.environ, {"GALAD_PROXY_SOCKET": "/test/socket"}), patch(
            "media.httpx.AsyncHTTPTransport", return_value=httpx.MockTransport(handler)
        ), patch("media.run_ytdlp_once", side_effect=[
            (1, "", "confirm you’re not a bot"), TimeoutError(),
            (0, "test", ""), (0, "finished", ""),
        ]) as run:
            result = await run_ytdlp(args, "/tmp", 60)
        self.assertEqual(selected, ["bad", "good"])
        self.assertEqual(result, (0, "finished", ""))
        self.assertTrue(all(call.args[0][-1] == target for call in run.await_args_list))
        self.assertEqual(run.await_args_list[-1].args[0], args)


    async def test_only_successful_telegram_polls_refresh_heartbeat(self):
        with tempfile.TemporaryDirectory() as folder:
            heartbeat = Path(folder, "poll")
            request = PollingRequest(heartbeat)
            try:
                with patch("telegram.request.HTTPXRequest.do_request", side_effect=[
                    (409, b""), (200, b""), (200, b""),
                ]):
                    await request.do_request("https://api.telegram.org/bot-example/getUpdates")
                    await request.do_request("https://api.telegram.org/bot-example/getMe")
                    self.assertFalse(heartbeat.exists())
                    await request.do_request("https://api.telegram.org/bot-example/getUpdates")
                    self.assertTrue(heartbeat.exists())
            finally:
                await request.shutdown()


class ReadinessTests(unittest.TestCase):
    def test_media_failure_does_not_prevent_telegram_startup(self):
        core = Mock()
        core.poll.return_value = None
        with patch("proxy_run.probe", return_value={"Telegram": True, "Media": False}) as probe:
            status = wait_ready("http://127.0.0.1:17890", core, required=("Telegram",))
        self.assertTrue(status["Telegram"])
        probe.assert_called_once()
