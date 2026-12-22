import asyncio, hashlib, hmac, json, logging, os, re, secrets, tempfile, time
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

from aiohttp import web
from telegram import (InlineKeyboardButton as Btn, InlineKeyboardMarkup as Markup,
                      MenuButtonWebApp, Update, WebAppInfo)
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
busy: set[int] = set()


def clean_url(text: str):
    m = re.search(r"https?://\S+", text or "")
    if not m:
        return None
    host = (urlparse(m.group()).hostname or "").lower()
    return m.group() if any(host == d or host.endswith("." + d) for d in ALLOWED) else None


def download(url: str, folder: str, mode: str) -> Path:
    opts = {"outtmpl": f"{folder}/%(id)s.%(ext)s", "noplaylist": True,
            "quiet": True, "max_filesize": MAX_BYTES}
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
    try:
        async with slots:
            with tempfile.TemporaryDirectory() as folder:
                path = await asyncio.to_thread(download, url, folder, mode)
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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kb = Markup([[Btn("✨ បើក Downloader", web_app=WebAppInfo(WEBAPP_URL))]]) if WEBAPP_URL else None
    await update.message.reply_text("👋 ផ្ញើ link វីដេអូមក ឬបើក app ខាងក្រោម។", reply_markup=kb)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    url = clean_url(update.message.text)
    if not url:
        await update.message.reply_text("សូមផ្ញើ link ពី YouTube, TikTok, Facebook, Instagram ឬ X។")
        return
    key = secrets.token_hex(4)
    context.user_data[key] = url
    kb = Markup([[Btn(label, callback_data=f"{key}:{mode}") for mode, label in MODES.items()]])
    await update.message.reply_text("រើសគុណភាព៖", reply_markup=kb)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    key, mode = q.data.split(":")
    url = context.user_data.get(key)
    if not url:
        await q.edit_message_text("ប៊ូតុងនេះហួសសុពលភាព។ សូមផ្ញើ link ម្ដងទៀត។")
        return
    await q.edit_message_text(f"⏳ កំពុងទាញយក {MODES[mode]}...")
    error = await deliver(context.bot, q.from_user.id, q.message.chat.id, url, mode)
    await q.edit_message_text(f"❌ {error}" if error else "✅ រួចរាល់")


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


async def post_init(app: Application):
    server = web.Application()
    server["bot"] = app.bot
    server.add_routes([web.get("/", index), web.post("/api/download", api_download)])
    runner = web.AppRunner(server)
    await runner.setup()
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
