import asyncio
import logging
import os
import re
import shutil
import tempfile
import threading
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs contain the token
log = logging.getLogger("bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
COOKIES_FILE = os.environ.get("COOKIES_FILE", "")
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_USER_IDS", "").split(",") if x.strip()}
MAX_MINUTES = int(os.environ.get("MAX_DURATION_MIN", "30"))
LIMIT = 50_000_000           # Telegram bot upload limit
SOURCE_LIMIT = 250_000_000   # per downloaded stream
JOB_LOCK = asyncio.Semaphore(1)  # one conversion at a time on 512 MB RAM

# key: (button label, extension, approx. output kbit/s used for the size pre-check)
MODES = {
    "mp3_128": ("MP3 128k (keypad)", "mp3", 128),
    "mp3_96": ("MP3 96k (smaller)", "mp3", 96),
    "3gp": ("3GP 176x144 (keypad)", "3gp", 195),
    "mp4": ("MP4 480p", "mp4", 0),
}
ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


class UserError(Exception):
    """An error whose message is safe to show to the user."""


def video_id(text: str) -> str | None:
    for word in text.split():
        if "://" not in word:
            word = "https://" + word
        try:
            u = urlparse(word)
            host = (u.hostname or "").lower()
        except ValueError:
            continue
        if u.scheme not in ("http", "https"):
            continue
        parts = u.path.strip("/").split("/")
        vid = ""
        if host == "youtu.be":
            vid = parts[0]
        elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
            if parts[0] == "watch":
                vid = parse_qs(u.query).get("v", [""])[0]
            elif len(parts) > 1 and parts[0] in ("shorts", "live", "embed"):
                vid = parts[1]
        if ID_RE.fullmatch(vid):
            return vid
    return None


def safe_name(title: str, vid: str, ext: str) -> str:
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^A-Za-z0-9]+", "_", ascii_title).strip("_")[:20].rstrip("_")
    return f"{stem or vid}.{ext}"


def download(vid: str, mode: str, tmp: Path) -> tuple[Path, str, float]:
    opts = {
        "outtmpl": str(tmp / "src.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "max_filesize": SOURCE_LIMIT,
        "socket_timeout": 30,
        "retries": 3,
    }
    if mode.startswith("mp3"):
        opts["format"] = "ba/b"
    else:
        opts["format"] = "bv*+ba/b"
        res = 480 if mode == "mp4" else 240
        opts["format_sort"] = [f"res:{res}", "vcodec:h264", "acodec:aac"]
        opts["merge_output_format"] = "mkv"
    if COOKIES_FILE:
        if not os.path.isfile(COOKIES_FILE):
            raise UserError("COOKIES_FILE is set but the file does not exist.")
        # yt-dlp writes cookies back, and Render secret files are read-only.
        opts["cookiefile"] = shutil.copy(COOKIES_FILE, tmp / "cookies.txt")

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        duration = info.get("duration") or 0
        if info.get("is_live") or not duration:
            raise UserError("Live streams and videos of unknown length are not supported.")
        if duration > MAX_MINUTES * 60:
            raise UserError(f"Video is too long. The limit is {MAX_MINUTES} minutes.")
        if duration * MODES[mode][2] * 125 > LIMIT:
            raise UserError("The result would exceed 50 MB. Try MP3 96k or a shorter video.")
        ydl.process_ie_result(info, download=True)

    files = [p for p in tmp.glob("src.*") if p.suffix not in (".part", ".ytdl")]
    if len(files) != 1:
        raise UserError("Download failed, or the source file is too large.")
    return files[0], info.get("title") or vid, duration


async def run(*cmd: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=2400)
    except asyncio.TimeoutError:
        raise UserError("Conversion timed out. Try a shorter video.")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        log.error("%s failed: %s", cmd[0], err.decode(errors="replace")[-2000:])
        raise UserError("Conversion failed. See the server logs for details.")
    return out.decode()


async def convert(src: Path, out: Path, mode: str, duration: float) -> None:
    base = ("ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", str(src),
            "-map_metadata", "-1", "-map_chapters", "-1", "-threads", "1")
    if mode.startswith("mp3"):
        args = ("-map", "0:a:0", "-vn", "-c:a", "libmp3lame",
                "-b:a", f"{MODES[mode][2]}k", "-ar", "44100", "-ac", "2",
                "-id3v2_version", "3", "-write_xing", "0")
    elif mode == "3gp":
        vf = ("scale=176:144:force_original_aspect_ratio=decrease:force_divisible_by=2,"
              "pad=176:144:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=15,format=yuv420p")
        args = ("-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
                "-c:v", "h263", "-b:v", "150k", "-maxrate", "180k", "-bufsize", "300k",
                "-c:a", "aac", "-b:a", "32k", "-ar", "22050", "-ac", "1", "-f", "3gp")
    else:
        probe = await run("ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_name,width,height,pix_fmt", "-of", "compact", str(src))
        sizes = re.findall(r"width=(\d+)\|height=(\d+)", probe)
        copy_ok = (src.stat().st_size < LIMIT * 0.95 and "codec_name=h264" in probe
                   and "codec_name=aac" in probe and "pix_fmt=yuv420p" in probe
                   and sizes and min(map(int, sizes[0])) <= 480)
        maps = ("-map", "0:v:0", "-map", "0:a:0?")
        if copy_ok:  # remux only: far faster on a tiny CPU
            args = (*maps, "-c", "copy", "-movflags", "+faststart")
        else:
            video_k = min(900, int(LIMIT * 0.9 * 8 / duration / 1000) - 96)
            if video_k < 150:
                raise UserError("Video is too long to fit under 50 MB as MP4.")
            vf = ("scale=w='if(gt(iw,ih),-2,trunc(min(480,iw)/2)*2)':"
                  "h='if(gt(iw,ih),trunc(min(480,ih)/2)*2,-2)'")
            args = (*maps, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
                    "-pix_fmt", "yuv420p", "-crf", "26", "-maxrate", f"{video_k}k",
                    "-bufsize", f"{video_k * 2}k", "-c:a", "aac", "-b:a", "96k",
                    "-ac", "2", "-movflags", "+faststart")
    await run(*base, *args, str(out))


def permitted(update: Update) -> bool:
    return not ALLOWED or update.effective_user.id in ALLOWED


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"Send me a YouTube link (up to {MAX_MINUTES} minutes).\n"
        f"Your user ID: {update.effective_user.id}")


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not permitted(update):
        await update.message.reply_text("This is a private bot.")
        return
    vid = video_id(update.message.text)
    if not vid:
        await update.message.reply_text("Please send a valid YouTube video link.")
        return
    buttons = [[InlineKeyboardButton(label, callback_data=f"{key}:{vid}")]
               for key, (label, _, _) in MODES.items()]
    await update.message.reply_text("Choose a format:",
                                    reply_markup=InlineKeyboardMarkup(buttons))


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    mode, _, vid = (query.data or "").partition(":")
    if not permitted(update) or mode not in MODES or not ID_RE.fullmatch(vid):
        return
    if context.user_data.get("busy"):
        await query.message.reply_text("Please wait for your current job to finish.")
        return
    context.user_data["busy"] = True
    status = None
    tmp = None
    try:
        status = await query.message.reply_text("Queued...")
        async with JOB_LOCK:
            tmp = Path(tempfile.mkdtemp(prefix="yt_"))
            await status.edit_text("Downloading...")
            src, title, duration = await asyncio.to_thread(download, vid, mode, tmp)
            await status.edit_text("Converting... this can be slow on the free server.")
            out = tmp / safe_name(title, vid, MODES[mode][1])
            await convert(src, out, mode, duration)
            size = out.stat().st_size
            if size > LIMIT:
                raise UserError(f"Result is {size / 1e6:.1f} MB, over the 50 MB limit.")
            await status.edit_text("Uploading...")
            timeouts = {"read_timeout": 180, "write_timeout": 600, "connect_timeout": 30}
            with out.open("rb") as f:
                if mode == "mp4":
                    await query.message.reply_video(
                        f, filename=out.name, supports_streaming=True, **timeouts)
                else:
                    await query.message.reply_document(f, filename=out.name, **timeouts)
        await status.delete()
    except Exception as e:
        log.exception("Job failed: %s %s", mode, vid)
        if isinstance(e, UserError):
            text = str(e)
        elif isinstance(e, yt_dlp.utils.DownloadError):
            reason = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
            text = "YouTube download failed: " + reason[:300]
        else:
            text = f"Something went wrong ({type(e).__name__}). Please try again."
        if status:
            await status.edit_text(text)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
        context.user_data["busy"] = False


class Health(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN environment variable is missing.")
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.add_handler(CallbackQueryHandler(on_button))
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
