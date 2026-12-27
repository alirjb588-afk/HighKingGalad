import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from telegram import InputFile, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from telegram.error import NetworkError
from telegram.request import HTTPXRequest

from media import MediaError, SPOTIFY_HOSTS, download, is_youtube_link, public_link, spotify_source

NAME = "High King Galad"
UPLOAD_PART_BYTES = 49_000_000
PRIVATE = filters.ChatType.PRIVATE
LOGGER = logging.getLogger(__name__)


async def start(update, context):
    message = update.effective_message
    if not allowed(update, context):
        await message.reply_text("دسترسی دانلود فعال نیست. برای دیدن شناسهٔ خودت /id را بزن.")
        return
    await message.reply_text(
        f"به {NAME} خوش آمدی. لینک را در یک پیام بفرست و «ویدئو» یا «فقط صدا» را انتخاب کن. "
        "لینک پست عمومی توییتر (X) هم پشتیبانی می‌شود. برای آهنگ اسپاتیفای نسخهٔ صوتی یوتوب را پیدا می‌کنم."
    )


async def show_id(update, context):
    await update.effective_message.reply_text(f"شناسهٔ تلگرام شما: {update.effective_user.id}")


def allowed(update, context):
    return (
        update.effective_chat is not None
        and update.effective_chat.type == "private"
        and update.effective_user is not None
        and update.effective_user.id in context.bot_data["owners"]
    )


async def link_message(update, context):
    message = update.effective_message
    if not allowed(update, context):
        await message.reply_text("دسترسی دانلود فعال نیست. برای دیدن شناسهٔ خودت /id را بزن.")
        return
    try:
        link = public_link(message.text)
    except ValueError:
        await message.reply_text("یک لینک کامل با http یا https را به‌تنهایی بفرست.")
        return
    if urlsplit(link).hostname in SPOTIFY_HOSTS:
        if context.bot_data.get("busy"):
            await message.reply_text("یک دانلود در حال اجراست. بعد از پایان، لینک را دوباره بفرست.")
            return
        context.bot_data["busy"] = True
        context.user_data.pop("pending", None)
        try:
            await message.reply_text("دارم همان آهنگ را در یوتوب پیدا می‌کنم تا MP3 بفرستم…")
            await deliver(message, link, "audio", spotify=True)
        finally:
            context.bot_data["busy"] = False
        return

    request_id = secrets.token_urlsafe(8)
    context.user_data["pending"] = (request_id, link, time.monotonic() + 900)
    audio = InlineKeyboardButton("فقط صدا (MP3)", callback_data=f"get:{request_id}:audio")
    video = InlineKeyboardButton("ویدئو", callback_data=f"get:{request_id}:video")
    await message.reply_text(
        "ویدئو را بفرستم یا فقط صدای روی ویدئو را به‌صورت MP3؟",
        reply_markup=InlineKeyboardMarkup([[video, audio]]),
    )


async def select_format(update, context):
    query = update.callback_query
    if not allowed(update, context):
        await query.answer("دسترسی دانلود فعال نیست.", show_alert=True)
        return
    _, request_id, mode = query.data.split(":")
    pending = context.user_data.get("pending")
    if not pending or pending[0] != request_id or pending[2] < time.monotonic():
        await query.answer("این انتخاب منقضی شده. لینک را دوباره بفرست.", show_alert=True)
        return
    _, link, _ = pending
    if context.bot_data.get("busy"):
        await query.answer("یک دانلود در حال اجراست. بعد از پایان، دوباره بزن.", show_alert=True)
        return
    context.bot_data["busy"] = True
    context.user_data.pop("pending")
    try:
        await query.answer()
        await query.edit_message_text("در حال دانلود…")
        await deliver(query.message, link, mode)
    finally:
        context.bot_data["busy"] = False


async def deliver(message, link, mode, *, spotify=False):
    try:
        with tempfile.TemporaryDirectory(prefix="high-king-galad-") as folder:
            caption = None
            if spotify:
                link, track = await spotify_source(link, folder)
                mode = "audio"
                caption = f"{track}\nمنبع: {link}"
            paths, partial = await download(link, mode, folder)
            for path in paths:
                if path.stat().st_size > UPLOAD_PART_BYTES:
                    await send_in_parts(message, path, caption)
                    continue
                with path.open("rb") as source:
                    if path.suffix == ".mp3":
                        await message.reply_audio(
                            source, filename=path.name, caption=caption,
                            title=path.stem if is_youtube_link(link) else None,
                            write_timeout=120,
                        )
                    elif path.suffix == ".mp4":
                        await message.reply_video(source, caption=caption, write_timeout=120)
                    else:
                        await message.reply_document(source, caption=caption, write_timeout=120)
            if partial:
                await message.reply_text("بعضی فایل‌ها به دلیل خطای منبع یا سقف ۱۰ فایل ارسال نشدند.")
    except MediaError as error:
        await message.reply_text(str(error))
    except TimeoutError:
        await message.reply_text("زمان دانلود تمام شد. دوباره امتحان کن یا لینک کوتاه‌تری بفرست.")
    except Exception as error:
        LOGGER.warning("Delivery failed (%s)", type(error).__name__)
        await message.reply_text("پردازش یا ارسال فایل کامل نشد. دوباره امتحان کن.")


async def send_in_parts(message, path, caption):
    count = (path.stat().st_size + UPLOAD_PART_BYTES - 1) // UPLOAD_PART_BYTES
    width = max(3, len(str(count)))
    await message.reply_text(
        f"«{path.name}» در {count} بخش ارسال می‌شود. "
        "بخش‌ها را دانلود کن و به ترتیب شماره به هم بچسبان تا فایل اصلی دربیاید."
    )
    with path.open("rb") as source:
        for index in range(1, count + 1):
            name = f"{path.name}.part{index:0{width}d}"
            part = InputFile(source.read(UPLOAD_PART_BYTES), filename=name)
            note = f"بخش {index} از {count}"
            if caption and index == 1:
                note += f"\n{caption}"
            await message.reply_document(part, caption=note, write_timeout=120)


class PollingRequest(HTTPXRequest):
    def __init__(self, heartbeat, **kwargs):
        super().__init__(**kwargs)
        self.heartbeat = heartbeat

    async def do_request(self, url, *args, **kwargs):
        response = await super().do_request(url, *args, **kwargs)
        if self.heartbeat and response[0] == 200 and url.endswith("/getUpdates"):
            try:
                Path(self.heartbeat).touch()
            except OSError:
                LOGGER.warning("Unable to record Telegram polling heartbeat")
        return response


async def configure(app):
    try:
        if app.bot.first_name != NAME:
            await app.bot.set_my_name(NAME)
    except NetworkError:
        LOGGER.warning("Telegram display name update failed")


async def report_error(update, context):
    LOGGER.warning("Telegram request failed (%s)", type(context.error).__name__)


def main():
    logging.basicConfig(level=logging.WARNING)
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Set TELEGRAM_BOT_TOKEN to the token from BotFather.")
    ids = os.environ.get("TELEGRAM_OWNER_IDS", "").strip()
    try:
        owners = {int(item.strip()) for item in ids.split(",")} if ids else set()
        if any(owner <= 0 for owner in owners):
            raise ValueError
    except ValueError:
        raise SystemExit("TELEGRAM_OWNER_IDS must contain comma-separated positive user IDs.") from None
    missing = [name for name in ("ffmpeg", "ffprobe", "node") if not shutil.which(name)]
    if missing:
        raise SystemExit(f"Missing programs: {', '.join(missing)}")
    builder = Application.builder().token(token).concurrent_updates(8).post_init(configure)
    if proxy := os.getenv("GALAD_HTTP_PROXY"):
        builder.request(HTTPXRequest(proxy=proxy, httpx_kwargs={"trust_env": False}))
        builder.get_updates_request(PollingRequest(
            os.getenv("GALAD_POLL_HEARTBEAT"), proxy=proxy, connection_pool_size=1,
            read_timeout=10, httpx_kwargs={"trust_env": False},
        ))
    app = builder.build()
    app.bot_data["owners"] = owners
    app.add_handler(CommandHandler("start", start, filters=PRIVATE))
    app.add_handler(CommandHandler("id", show_id, filters=PRIVATE))
    app.add_handler(MessageHandler(PRIVATE & filters.TEXT & ~filters.COMMAND, link_message))
    app.add_handler(CallbackQueryHandler(select_format, pattern=r"^get:[\w-]{11}:(?:video|audio)$"))
    app.add_error_handler(report_error)
    app.run_polling(allowed_updates=["message", "callback_query"], timeout=15, bootstrap_retries=3)


if __name__ == "__main__":
    main()
