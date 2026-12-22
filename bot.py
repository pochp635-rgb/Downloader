import asyncio, hashlib, hmac, json, logging, os, re, secrets, tempfile, time
from html import escape
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from aiohttp import web
from telegram import (InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup,
                      MenuButtonWebApp, Update, WebAppInfo)
from telegram.error import TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)
from yt_dlp import YoutubeDL

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

TOKEN = os.environ["BOT_TOKEN"]
DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN")
WEBAPP_URL = f"https://{DOMAIN}" if DOMAIN else None
MAX_BYTES = 49 * 1024 * 1024
ALLOWED = ("youtube.com", "youtu.be", "tiktok.com", "facebook.com", "fb.watch",
           "instagram.com", "twitter.com", "x.com")
MODES = {"720": "🎬 720p", "360": "📱 360p", "mp3": "🎵 MP3"}
slots = asyncio.Semaphore(2)
# YouTube bot-checks datacenter IPs; these clients still get formats without cookies.
YDL_BASE = {"noplaylist": True, "quiet": True,
            "extractor_args": {"youtube": {"player_client": ["default", "web_embedded"]}}}
busy: set[int] = set()
progress: dict[int, int] = {}


def fetch_info(url: str) -> dict:
    with YoutubeDL(YDL_BASE) as ydl:
        i = ydl.extract_info(url, download=False)
    return {"title": i.get("title") or "វីដេអូ", "thumbnail": i.get("thumbnail"),
            "uploader": i.get("uploader") or "", "duration": int(i.get("duration") or 0)}


def clean_url(text: str):
    m = re.search(r"https?://\S+", text or "")
    if not m:
        return None
    host = (urlparse(m.group()).hostname or "").lower()
    return m.group() if any(host == d or host.endswith("." + d) for d in ALLOWED) else None


def download(url: str, folder: str, mode: str, hook) -> Path:
    opts = {**YDL_BASE, "outtmpl": f"{folder}/%(id)s.%(ext)s",
            "max_filesize": MAX_BYTES, "progress_hooks": [hook]}
    if mode == "mp3":
        opts |= {"format": "ba/b",
                 "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}]}
    else:
        opts |= {"format": "bv*+ba/b", "merge_output_format": "mp4",
                 "format_sort": [f"res:{mode}", "vcodec:h264", "acodec:m4a"]}
    with YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)
    files = [f for f in Path(folder).iterdir() if f.suffix not in (".part", ".ytdl")]
    if not files:
        raise ValueError("no file")
    return max(files, key=lambda f: f.stat().st_size)


async def deliver(bot, user_id: int, chat_id: int, url: str, mode: str):
    """Returns None on success, else an error message."""
    if user_id in busy:
        return "សូមរង់ចាំការទាញយកមុនចប់សិន។"
    busy.add(user_id)
    progress[user_id] = 0

    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if total:
            progress[user_id] = min(99, int(d.get("downloaded_bytes", 0) * 100 / total))

    try:
        async with slots:
            with tempfile.TemporaryDirectory() as folder:
                path = await asyncio.to_thread(download, url, folder, mode, hook)
                if path.stat().st_size > MAX_BYTES:
                    return "File ធំជាង 50MB។ សាក 360p ឬ MP3។"
                with path.open("rb") as f:
                    send = bot.send_audio if mode == "mp3" else bot.send_document
                    await send(chat_id, f, write_timeout=120, read_timeout=120)
    except Exception:
        logging.exception("download failed")
        return "ទាញយកមិនបាន។ ពិនិត្យថា link ជាសាធារណៈ ហើយ file តូចជាង 50MB។"
    finally:
        busy.discard(user_id)
        progress.pop(user_id, None)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = Markup([[Btn("✨ បើក Downloader", web_app=WebAppInfo(WEBAPP_URL))]]) if WEBAPP_URL else None
    await update.message.reply_text(
        "<b>Downloader</b>\n\nផ្ញើ link វីដេអូមក រួចរើសគុណភាព។\n"
        "<i>YouTube, TikTok, Facebook, Instagram, X (អតិបរមា 50MB)</i>",
        parse_mode="HTML", reply_markup=kb)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = clean_url(update.message.text)
    if not url:
        await update.message.reply_text("សូមផ្ញើ link ពី YouTube, TikTok, Facebook, Instagram ឬ X។")
        return
    await update.effective_chat.send_action("typing")
    try:
        async with slots:
            info = await asyncio.to_thread(fetch_info, url)
    except Exception:
        logging.exception("info failed")
        info = {"title": "វីដេអូ", "thumbnail": None, "uploader": "", "duration": 0}
    key = secrets.token_hex(4)
    context.user_data[key] = url
    kb = Markup([[Btn(label, callback_data=f"{key}:{mode}") for mode, label in MODES.items()],
                 [Btn("✖️ បោះបង់", callback_data=f"{key}:x")]])
    text = f"<b>{escape(info['title'][:200])}</b>"
    if info["uploader"]:
        text += f"\n👤 {escape(info['uploader'][:80])}"
    if info["duration"]:
        m, sec = divmod(info["duration"], 60)
        text += f"\n⏱ {m}:{sec:02d}"
    if info["thumbnail"]:
        try:
            await update.message.reply_photo(info["thumbnail"], caption=text,
                                             parse_mode="HTML", reply_markup=kb)
            return
        except TelegramError:
            logging.warning("thumbnail failed")
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)


async def show_progress(status, user_id: int):
    last = None
    while True:
        await asyncio.sleep(2)
        p = progress.get(user_id, 0)
        if p and p != last:
            last = p
            bar = "▰" * (p // 10) + "▱" * (10 - p // 10)
            try:
                await status.edit_text(f"{bar} {p}%" if p < 99 else "📤 កំពុងផ្ញើ...")
            except TelegramError:
                pass


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    key, mode = q.data.split(":")
    if mode == "x":
        context.user_data.pop(key, None)
        await q.message.delete()
        return
    url = context.user_data.get(key)
    if not url:
        await q.message.reply_text("ប៊ូតុងនេះហួសសុពលភាព។ សូមផ្ញើ link ម្ដងទៀត។")
        return
    status = await q.message.reply_text(f"⏳ កំពុងទាញយក {MODES[mode]}...")
    ticker = None
    if q.from_user.id not in busy:
        ticker = asyncio.create_task(show_progress(status, q.from_user.id))
    try:
        error = await deliver(context.bot, q.from_user.id, q.message.chat.id, url, mode)
    finally:
        if ticker:
            ticker.cancel()
    if error:
        await status.edit_text(f"❌ {error}")
    else:
        await status.delete()


def verify(init_data: str):
    """Check Telegram's signature on Mini App data; return the user id or None."""
    try:
        data = dict(parse_qsl(init_data, strict_parsing=True))
        given = data.pop("hash")
        check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        good = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, given) or time.time() - int(data["auth_date"]) > 86400:
            return None
        return json.loads(data["user"])["id"]
    except (ValueError, KeyError):
        return None


async def index(request):
    return web.FileResponse(Path(__file__).with_name("index.html"))


async def api_download(request):
    try:
        body = await request.json()
        user_id = verify(body["initData"])
        url, mode = clean_url(body["url"]), body["mode"]
    except (ValueError, KeyError, TypeError):
        return web.json_response({"error": "សំណើមិនត្រឹមត្រូវ។"}, status=400)
    if not user_id:
        return web.json_response({"error": "សូមបើក app នេះពីក្នុង Telegram។"}, status=403)
    if not url or mode not in MODES:
        return web.json_response({"error": "Link នេះមិនគាំទ្រទេ។"}, status=400)
    error = await deliver(request.app["bot"], user_id, user_id, url, mode)
    return web.json_response({"error": error} if error else {"ok": True})


async def read_user(request):
    try:
        body = await request.json()
        return body, verify(body["initData"])
    except (ValueError, KeyError, TypeError):
        return {}, None


async def api_info(request):
    body, user_id = await read_user(request)
    url = clean_url(str(body.get("url", "")))
    if not user_id or not url:
        return web.json_response({"error": "Link ឬការចូលប្រើមិនត្រឹមត្រូវ។"}, status=400)
    try:
        async with slots:
            return web.json_response(await asyncio.to_thread(fetch_info, url))
    except Exception:
        logging.exception("info failed")
        return web.json_response({"error": "មើលព័ត៌មានវីដេអូមិនបាន។"})


async def api_progress(request):
    _, user_id = await read_user(request)
    return web.json_response({"percent": progress.get(user_id, 0)})


async def post_init(app: Application):
    server = web.Application()
    server["bot"] = app.bot
    server.add_routes([web.get("/", index), web.post("/api/download", api_download),
                       web.post("/api/info", api_info), web.post("/api/progress", api_progress)])
    runner = web.AppRunner(server)
    await runner.setup()
    await app.bot.set_my_commands([("start", "ចាប់ផ្ដើម")])
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080"))).start()
    if WEBAPP_URL:
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp("Download", WebAppInfo(WEBAPP_URL)))


def main():
    app = Application.builder().token(TOKEN).concurrent_updates(True).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
