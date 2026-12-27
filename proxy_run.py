"""Start High King Galad with a private local Mihomo HTTP proxy."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx

POLL_STALL_SECONDS = 180

CHECKS = (
    ("Telegram", "https://api.telegram.org/", "200-399"),
    ("Media", "https://www.youtube.com/generate_204", "204"),
)


def settings(url, port):
    providers = {}
    groups = []
    for group, test_url, expected in CHECKS:
        provider = f"{group}-subscription"
        providers[provider] = {
            "type": "http",
            "url": url,
            "path": f"./{group}.conf",
            "proxy": "DIRECT",
            "interval": 3600,
            "size-limit": 2_000_000,
            "health-check": {
                "enable": True, "url": test_url, "expected-status": expected,
                "interval": 60, "timeout": 5000, "lazy": False,
            },
        }
        groups.append({
            "name": group, "type": "url-test", "use": [provider], "url": test_url,
            "expected-status": expected, "interval": 60, "timeout": 5000,
            "tolerance": 0, "lazy": False, "empty-fallback": "REJECT",
        })
    groups.append({
        "name": "YouTube", "type": "select", "proxies": ["Media"],
        "use": ["Media-subscription"], "empty-fallback": "REJECT",
    })
    return {
        "mixed-port": port,
        "bind-address": "127.0.0.1",
        "allow-lan": False,
        "ipv6": False,
        "log-level": "silent",
        "mode": "rule",
        "proxy-providers": providers,
        "proxy-groups": groups,
        "rules": [
            "DOMAIN,api.telegram.org,Telegram",
            "DOMAIN-SUFFIX,youtube.com,YouTube",
            "DOMAIN-SUFFIX,youtu.be,YouTube",
            "DOMAIN-SUFFIX,googlevideo.com,YouTube",
            "DOMAIN,youtubei.googleapis.com,YouTube",
            "MATCH,Media",
        ],
    }


def read_subscription():
    location = os.getenv("GALAD_SUBSCRIPTION_FILE")
    url = (
        Path(location).read_text(encoding="utf-8").strip()
        if location else os.getenv("GALAD_SUBSCRIPTION_URL", "").strip()
    )
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError
    return url


def probe(proxy):
    with httpx.Client(proxy=proxy, timeout=5, trust_env=False) as client:
        status = {}
        for group, test_url, _ in CHECKS:
            try:
                code = client.get(test_url).status_code
                status[group] = (200 <= code < 400) if group == "Telegram" else code == 204
            except httpx.HTTPError:
                status[group] = False
        return status


@contextmanager
def proxy_session(url, binary, port):
    with socket.socket() as guard:
        guard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        guard.bind(("127.0.0.1", port))
    http_proxy = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="galad-mihomo-") as folder:
        # The temporary directory is private; the config and cache contain subscription secrets.
        config = Path(folder, "config.yaml")
        config_data = settings(url, port)
        config_data["external-controller-unix"] = str(Path(folder, "mihomo.sock"))
        config.write_text(json.dumps(config_data), encoding="utf-8")
        config.chmod(0o600)
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
        with subprocess.Popen(
            [binary, "-d", folder, "-f", str(config)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as core:
            try:
                yield http_proxy, core, config_data["external-controller-unix"]
            finally:
                if core.poll() is None:
                    core.terminate()
                    try:
                        core.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        core.kill()


def wait_ready(proxy, core, timeout=55, required=("Telegram", "Media")):
    deadline = time.monotonic() + timeout
    status = {group: False for group, _, _ in CHECKS}
    while time.monotonic() < deadline:
        if core.poll() is not None:
            return status
        status = probe(proxy)
        if all(status[group] for group in required):
            return status
        time.sleep(1)
    return status


def main():
    try:
        url = read_subscription()
        port = int(os.getenv("GALAD_PROXY_PORT", "17890"))
        if not 1024 <= port <= 65535:
            raise ValueError
    except (ValueError, OSError):
        raise SystemExit("Set an HTTPS subscription via GALAD_SUBSCRIPTION_FILE or GALAD_SUBSCRIPTION_URL and a valid port.") from None
    binary = shutil.which(os.getenv("GALAD_MIHOMO", "mihomo"))
    if not binary:
        raise SystemExit("Install Mihomo or set GALAD_MIHOMO to its executable.")
    if not os.getenv("TELEGRAM_BOT_TOKEN"):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN before starting the bot.")
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        with proxy_session(url, binary, port) as (proxy, core, control_socket):
            status = wait_ready(proxy, core, required=("Telegram",))
            if not status["Telegram"]:
                raise SystemExit("Telegram proxy unavailable. Retrying under the service manager.")
            heartbeat = Path(control_socket).with_name("telegram.poll")
            heartbeat.touch()
            env = dict(os.environ, GALAD_HTTP_PROXY=proxy, GALAD_PROXY_SOCKET=control_socket)
            env["GALAD_POLL_HEARTBEAT"] = str(heartbeat)
            env.pop("GALAD_SUBSCRIPTION_URL", None)
            env.pop("GALAD_SUBSCRIPTION_FILE", None)
            script = Path(__file__).resolve().with_name("bot.py")
            with subprocess.Popen([sys.executable, str(script)], env=env) as bot:
                try:
                    while bot.poll() is None:
                        if core.poll() is not None:
                            raise SystemExit("Mihomo exited. The bot has been stopped.")
                        if time.time() - heartbeat.stat().st_mtime > POLL_STALL_SECONDS:
                            raise SystemExit("No successful Telegram polling for 180 seconds. Restarting.")
                        time.sleep(1)
                    return bot.returncode or 1
                finally:
                    if bot.poll() is None:
                        bot.terminate()
                        try:
                            bot.wait(timeout=12)
                        except subprocess.TimeoutExpired:
                            bot.kill()
    except KeyboardInterrupt:
        return 0
    except OSError:
        raise SystemExit("Could not start the local proxy. Check the port and executable.") from None


if __name__ == "__main__":
    raise SystemExit(main())
