import asyncio
import json
import os
import re
import signal
import sys
import unicodedata
from html.parser import HTMLParser
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

MAX_ITEMS = 10
SPOTIFY_HOSTS = {"open.spotify.com", "spotify.link", "spoti.fi"}
VIDEO_FORMATS = (
    "bv[height<=720][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "b[height<=720][ext=mp4]/bv*[height<=720]+ba/b[height<=720]/bv[height<=720]/b/bv",
    "bv[height<=360][ext=mp4][vcodec^=avc1]+ba[ext=m4a]/"
    "b[height<=360][ext=mp4]/bv*[height<=360]+ba/b[height<=360]/bv[height<=360]",
)


class MediaError(Exception):
    pass


def source_error(stderr):
    details = stderr.casefold().replace("’", "'")
    if "no video could be found in this tweet" in details or re.search(r"media #\d+ is not a video", details):
        return MediaError("این پست توییتر ویدئوی قابل دانلود ندارد.")
    if "syndication endpoint returned empty json response" in details:
        return MediaError("توییتر اطلاعات این پست را برنگرداند. لینک یک پست عمومی را امتحان کن.")
    if "confirm you're not a bot" in details:
        return MediaError("یوتوب برای مسیر فعلی سرور درخواست ورود کرد. این خطا به حجم فایل مربوط نیست.")
    if any(reason in details for reason in ("private video", "members-only", "sign in to confirm your age")):
        return MediaError("برای دیدن این ویدئو، یوتوب حساب دارای دسترسی می‌خواهد.")
    if any(reason in details for reason in ("http error 429", "too many requests")):
        return MediaError("سرویس موقتاً تعداد درخواست‌ها را محدود کرده است. کمی بعد دوباره امتحان کن.")
    return None


def public_link(text):
    link = text.strip()
    if len(link) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", link):
        raise ValueError
    parsed = urlsplit(link)
    host = parsed.hostname
    if (
        parsed.scheme not in {"http", "https"} or not host or "." not in host
        or parsed.username is not None or parsed.password is not None
        or parsed.port not in {None, 80, 443}
        or host.rstrip(".").endswith((".localhost", ".local", ".internal"))
    ):
        raise ValueError
    try:
        address = ip_address(host.rstrip("."))
    except ValueError:
        return link
    if not address.is_global:
        raise ValueError
    return link


class SpotifyMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.title = ""
        self.artists = []
        self.description = ""

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        attrs = dict(attrs)
        key = attrs.get("property") or attrs.get("name")
        value = (attrs.get("content") or "").strip()
        if key == "og:title":
            self.title = value
        if key == "music:musician_description" and value:
            self.artists.append(value)
        if key == "og:description":
            self.description = value


def spotify_track(link):
    path = urlsplit(link).path
    match = re.fullmatch(r"/(?:intl-[a-zA-Z-]+/)?(?:embed/)?track/([a-zA-Z0-9]{22})/?", path)
    return match.group(1) if match else None


async def spotify_metadata(link):
    proxy = os.getenv("GALAD_HTTP_PROXY") or None
    async with httpx.AsyncClient(timeout=10, trust_env=False, proxy=proxy) as client:
        try:
            for _ in range(5):
                if urlsplit(link).hostname == "open.spotify.com":
                    break
                response = await client.get(link)
                if not response.is_redirect:
                    raise MediaError("لینک کوتاه اسپاتیفای باز نشد.")
                link = public_link(urljoin(link, response.headers["location"]))
                if urlsplit(link).hostname not in SPOTIFY_HOSTS:
                    raise MediaError("مقصد لینک کوتاه اسپاتیفای معتبر نیست.")
            if urlsplit(link).hostname != "open.spotify.com":
                raise MediaError("لینک کوتاه اسپاتیفای باز نشد.")
            track = spotify_track(link)
            if not track:
                raise MediaError("لینک یک آهنگ اسپاتیفای را بفرست. آلبوم و پلی‌لیست اسپاتیفای پشتیبانی نمی‌شوند.")
            response = await client.get(f"https://open.spotify.com/track/{track}")
            response.raise_for_status()
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise MediaError("اطلاعات آهنگ از اسپاتیفای دریافت نشد.") from exc
    tags = SpotifyMetadata()
    tags.feed(response.text)
    artist = ", ".join(dict.fromkeys(tags.artists)) or tags.description.partition(" · ")[0]
    if not tags.title or not artist:
        raise MediaError("نام آهنگ یا هنرمند از اسپاتیفای پیدا نشد.")
    return tags.title[:160], artist[:160]


def words(value):
    return set(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def recording_matches(title, artist, candidate):
    candidate_title = words(candidate.get("title") or "")
    names = candidate_title | words(candidate.get("uploader") or candidate.get("channel") or "")
    versions = {"cover", "karaoke", "live", "sped", "slowed", "remix", "instrumental", "reaction"}
    unexpected = (candidate_title & versions) - words(title) - words(artist)
    return bool(words(title) and words(artist) and words(title) <= candidate_title
                and words(artist) <= names and not unexpected)


async def run_ytdlp_once(args, directory, timeout):
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    env["HOME"] = str(directory)
    proxy = os.getenv("GALAD_HTTP_PROXY")
    proxy_args = []
    if proxy:
        proxy_args = ["--proxy", proxy]
        env.update(http_proxy=proxy, https_proxy=proxy)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs",
        "--no-cache-dir", "--js-runtimes", "node", "--socket-timeout", "15",
        "--extractor-args", "twitter:api=syndication",
        "--retries", "2", "--fragment-retries", "2", "--no-progress", *proxy_args, *args,
        cwd=directory, env=env, start_new_session=True,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        raise
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


def is_youtube_link(link):
    host = (urlsplit(link).hostname or "").rstrip(".")
    return host in {"youtu.be", "youtube.com"} or host.endswith(".youtube.com")


def audio_title_path(path, title):
    stem = re.sub(r'[\s<>:"/\\|?*\x00-\x1f\x7f]', "_", (title or "").strip())
    stem = stem.encode("utf-8")[:180].decode("utf-8", errors="ignore").strip("._")
    if not stem:
        return path
    target = path.with_name(f"{stem}{path.suffix}")
    number = 2
    while target.exists():
        if target == path:
            return path
        target = path.with_name(f"{stem}_{number}{path.suffix}")
        number += 1
    return path.rename(target)


async def run_ytdlp(args, directory, timeout):
    result = await run_ytdlp_once(args, directory, timeout)
    control = os.getenv("GALAD_PROXY_SOCKET")
    if not (control and result[0] and "not a bot" in result[2].casefold()):
        return result
    target = args[-1]
    if not (target.startswith("ytsearch") or is_youtube_link(target)):
        return result

    # Probe the actual link: reaching the YouTube homepage does not prove playback works.
    transport = httpx.AsyncHTTPTransport(uds=control)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost", trust_env=False, timeout=3) as client:
        try:
            group = (await client.get("/proxies/YouTube")).raise_for_status().json()
            previous = group["now"]
            candidates = [name for name in group["all"] if name not in {previous, "REJECT"}]
            for name in candidates:
                (await client.put("/proxies/YouTube", json={"name": name})).raise_for_status()
                try:
                    code, output, _ = await run_ytdlp_once(
                        ["--simulate", "--playlist-end", "1", "--print", "%(id)s", "--", target],
                        directory, 9,
                    )
                except TimeoutError:
                    continue
                if code == 0 and output.strip():
                    return await run_ytdlp_once(args, directory, timeout)
            (await client.put("/proxies/YouTube", json={"name": previous})).raise_for_status()
        except (httpx.HTTPError, KeyError, ValueError):
            return result
    return result


async def spotify_source(link, directory):
    title, artist = await spotify_metadata(link)
    status, output, stderr = await run_ytdlp(
        ["--flat-playlist", "--dump-json", "--", f"ytsearch5:{artist} {title} official audio"],
        directory, 60,
    )
    if status and not output.strip():
        if error := source_error(stderr):
            raise error
        raise MediaError("جست‌وجوی یوتوب در دسترس نبود. دوباره امتحان کن.")
    for line in output.splitlines():
        candidate = json.loads(line)
        ident = candidate.get("id") or ""
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", ident) and recording_matches(title, artist, candidate):
            return f"https://www.youtube.com/watch?v={ident}", f"{title} — {artist}"
    raise MediaError("نسخه‌ای با نام آهنگ و هنرمند در نتایج یوتوب پیدا نشد.")


async def youtube_chapters(link, directory):
    code, output, stderr = await run_ytdlp(
        ["--no-playlist", "--skip-download", "--match-filters", "!is_live",
         "--print", "%(chapters)j", "--", link], directory, 45,
    )
    if code:
        raise source_error(stderr) or MediaError("خواندن فصل‌های یوتوب ممکن نشد.")
    chapters = json.loads(output.strip() or "null")
    result = []
    for chapter in chapters or []:
        start, end = chapter.get("start_time"), chapter.get("end_time")
        if (type(start) in (int, float) and type(end) in (int, float)
                and 0 <= start < end < float("inf")):
            result.append((chapter.get("title") or "فصل", start, end))
    return result


async def download(link, mode, directory, *, section=None):
    directory = Path(directory)
    title_audio = mode == "audio" and is_youtube_link(link)
    common = [
        "--no-playlist", "--playlist-end", str(MAX_ITEMS + 1),
        "--match-filters", "!is_live",
        "-o", "%(playlist_index|0)s-%(id).60B.%(ext)s",
        "--print", "after_move:%(.{filepath,title})j" if title_audio else "after_move:%(filepath)j",
    ]
    if section is not None:
        start, end = section
        common.extend(["--download-sections", f"*{start:.6f}-{end:.6f}",
                       "--force-keyframes-at-cuts"])
    modes = (
        [["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", "128K"]]
        if mode == "audio" else
        [["-f", fmt, "--merge-output-format", "mp4"] for fmt in VIDEO_FORMATS]
    )
    for index, options in enumerate(modes):
        attempt = directory / str(index)
        attempt.mkdir()
        code, output, stderr = await run_ytdlp([*common, *options, "--", link], attempt, 1800)
        paths = {}
        for line in output.splitlines():
            data = json.loads(line)
            path = Path(data["filepath"] if title_audio else data).resolve()
            if path.parent == attempt.resolve() and path.is_file():
                paths[path] = data.get("title") if title_audio else None
        usable = [
            audio_title_path(path, paths[path]) if title_audio else path
            for path in list(paths)[:MAX_ITEMS] if path.stat().st_size > 0
        ]
        if usable and (section is None or code == 0):
            return usable, code != 0 or len(usable) != len(paths)
        if error := source_error(stderr):
            raise error
    raise MediaError("فایل قابل ارسال پیدا نشد. شاید لینک در دسترس نباشد یا ورود بخواهد.")
