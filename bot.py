#!/usr/bin/env python3
"""
كوره فون — Telegram video downloader bot.

The user pastes any video link (YouTube, TikTok, Instagram, Facebook, X, ...),
the bot downloads it with yt-dlp and sends the video back in the chat.

Features:
- Forced channel join: user must be a member of @koraphone before downloading.
- Free limit: 5 downloads/day per user (SQLite, local file).
- /premium: Telegram Stars payment (XTR) unlocks unlimited downloads + 1080p.
- Quality ladder: 720p (free) / 1080p (premium), stepping down to 480p -> 360p
  -> audio-only when the file would exceed Telegram's 50 MB bot upload limit.

User-facing strings are Arabic; code comments are English.
Run:  python bot.py   (needs BOT_TOKEN in .env)
"""

import asyncio
import logging
import os
import re
import sqlite3
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yt_dlp
from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Update,
)
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration (from environment, see .env.example)
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
CHANNEL = os.getenv("CHANNEL", "@koraphone")          # channel username (with @)
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/koraphone")
STARS_PRICE = int(os.getenv("STARS_PRICE", "50"))     # Telegram Stars / month
FREE_DAILY_LIMIT = int(os.getenv("FREE_DAILY_LIMIT", "5"))
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DB_PATH = DATA_DIR / "bot.db"

# Telegram Bot API upload limit is 50 MB; stay safely under it.
MAX_BYTES = 49 * 1024 * 1024
# yt-dlp ladder: (label, format selector). Audio-only is the last resort.
FREE_FORMATS = [
    ("720p", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best"),
    ("480p", "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480][ext=mp4]/best"),
    ("360p", "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/best[height<=360][ext=mp4]/best"),
    ("audio", "bestaudio[ext=m4a]/bestaudio"),
]
PREMIUM_FORMATS = [
    ("1080p", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best"),
] + FREE_FORMATS

URL_RE = re.compile(r"https?://\S+")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
# httpx logs full request URLs (which embed the bot token) at INFO — silence it.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("kora-downloader")

# ---------------------------------------------------------------------------
# Small SQLite store: daily download counts + premium status
# ---------------------------------------------------------------------------

def db() -> sqlite3.Connection:
    """Open (and initialise) the local database."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS downloads "
        "(user_id INTEGER, day TEXT, count INTEGER, "
        " PRIMARY KEY (user_id, day))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS premium "
        "(user_id INTEGER PRIMARY KEY, until TEXT)"
    )
    conn.commit()
    return conn


def is_premium(user_id: int) -> bool:
    """True when the user has an active (unexpired) premium subscription."""
    with db() as conn:
        row = conn.execute(
            "SELECT until FROM premium WHERE user_id = ?", (user_id,)
        ).fetchone()
    if not row:
        return False
    return datetime.fromisoformat(row[0]) > datetime.now(timezone.utc)


def set_premium(user_id: int, days: int = 30) -> None:
    """Grant/extend premium for `days` from now."""
    until = datetime.now(timezone.utc) + timedelta(days=days)
    with db() as conn:
        conn.execute(
            "INSERT INTO premium (user_id, until) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET until = excluded.until",
            (user_id, until.isoformat()),
        )
        conn.commit()


def downloads_left(user_id: int) -> int:
    """Free downloads remaining for the user today (premium = unlimited)."""
    if is_premium(user_id):
        return 10 ** 9
    today = date.today().isoformat()
    with db() as conn:
        row = conn.execute(
            "SELECT count FROM downloads WHERE user_id = ? AND day = ?",
            (user_id, today),
        ).fetchone()
    used = row[0] if row else 0
    return max(0, FREE_DAILY_LIMIT - used)


def count_download(user_id: int) -> None:
    """Record one download for the user today."""
    today = date.today().isoformat()
    with db() as conn:
        conn.execute(
            "INSERT INTO downloads (user_id, day, count) VALUES (?, ?, 1) "
            "ON CONFLICT(user_id, day) DO UPDATE SET count = count + 1",
            (user_id, today),
        )
        conn.commit()


# ---------------------------------------------------------------------------
# Channel membership gate
# ---------------------------------------------------------------------------

async def is_channel_member(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> bool:
    """Check whether the user is a member of the forced-join channel.

    Note: the bot must be a member (admin) of the channel for this to work.
    If the check itself fails (bot not in channel, bad username, ...),
    fail OPEN with a warning log so the bot does not break for everyone.
    """
    try:
        member = await context.bot.get_chat_member(CHANNEL, user_id)
        return member.status in (
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.OWNER,
        )
    except Exception:
        log.exception("channel membership check failed for %s", user_id)
        return True


def join_keyboard() -> InlineKeyboardMarkup:
    """Button that opens the channel + a 'I joined' check button."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📢 اشترك في قناة كوره فون", url=CHANNEL_URL)],
            [InlineKeyboardButton("✅ اشتركت — كمّل", callback_data="joined")],
        ]
    )


# ---------------------------------------------------------------------------
# yt-dlp download pipeline
# ---------------------------------------------------------------------------

def _download_sync(url: str, formats, workdir: Path, progress_cb) -> tuple[Path, str, str]:
    """Blocking download; runs in a thread. Returns (file, title, quality label).

    Walks the quality ladder: if a quality would exceed MAX_BYTES (or fails),
    try the next lower one. Last step is audio-only.
    Raises ValueError with a short reason when nothing works.
    """
    last_error = ""
    for label, fmt in formats:
        outtmpl = str(workdir / f"video-{label}.%(ext)s")
        opts = {
            "format": fmt,
            "outtmpl": outtmpl,
            "max_filesize": MAX_BYTES,          # abort early if too big
            "merge_output_format": "mp4",       # video+audio -> mp4
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,                 # one video, never a playlist
            "progress_hooks": [progress_cb],
            # YouTube wall fix (2026-12-05): the default web client gets
            # "Sign in to confirm you're not a bot" on datacenter IPs.
            # tv_embedded bypasses that check; default is the fallback.
            # Only affects the youtube extractor; other sites ignore it.
            "extractor_args": {
                "youtube": {"player_client": ["visionos", "android_vr", "default"]}
            },
        }
        # VM-only TLS quirk: this sandbox sits behind an egress proxy whose
        # certificate yt-dlp does not trust. Set YTDLP_NO_CHECK_CERT=1 only
        # for local testing here; on a normal host leave it unset.
        if os.getenv("YTDLP_NO_CHECK_CERT", "").lower() in ("1", "true", "yes"):
            opts["nocheckcertificate"] = True
        if label == "audio":
            opts["postprocessors"] = [
                {"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}
            ]
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = (info or {}).get("title") or "فيديو"
            # Find the file yt-dlp actually wrote.
            files = [p for p in workdir.glob(f"video-{label}.*") if p.is_file()]
            if not files:
                last_error = "لم يتم إنشاء الملف"
                continue
            path = files[0]
            if path.stat().st_size > MAX_BYTES:
                path.unlink(missing_ok=True)
                last_error = "الملف أكبر من 50 ميجا"
                continue
            return path, title, label
        except yt_dlp.utils.DownloadError as exc:
            last_error = str(exc).splitlines()[0][:200]
            log.warning("download failed at %s: %s", label, last_error)
            continue
    raise ValueError(last_error or "تعذّر تحميل الفيديو")


async def download_video(url: str, premium: bool, status_msg, context) -> tuple[Path, str, str]:
    """Download in a worker thread while editing a progress message."""
    loop = asyncio.get_running_loop()
    state = {"last_edit": 0.0, "last_pct": -1}

    def progress_hook(d):
        # Throttle edits: at most one every 3 s or every 10% of progress.
        if d.get("status") != "downloading":
            return
        pct = int(float((d.get("_percent_str") or "0").strip().rstrip("%") or 0))
        now = loop.time()
        if now - state["last_edit"] < 3 and pct - state["last_pct"] < 10:
            return
        state["last_edit"], state["last_pct"] = now, pct
        asyncio.run_coroutine_threadsafe(
            status_msg.edit_text(f"⏬ جارٍ التحميل... {pct}%"),
            loop,
        )

    formats = PREMIUM_FORMATS if premium else FREE_FORMATS
    workdir = Path(tempfile.mkdtemp(prefix="kora-dl-"))
    try:
        path, title, label = await loop.run_in_executor(
            None, _download_sync, url, formats, workdir, progress_hook
        )
        return path, title, label
    except Exception:
        # Clean up the temp dir on failure; caller handles the error text.
        for p in workdir.glob("*"):
            p.unlink(missing_ok=True)
        workdir.rmdir()
        raise


def friendly_error(exc: Exception) -> str:
    """Map yt-dlp / network failures to a short Arabic message."""
    msg = str(exc).lower()
    if "private" in msg or "login required" in msg or "sign in" in msg:
        return "❌ الفيديو خاص أو محتاج تسجيل دخول — جرّب رابط فيديو عام."
    if "unsupported url" in msg or "no video formats" in msg:
        return "❌ الرابط ده مش مدعوم — تأكد إنه رابط فيديو من يوتيوب أو تيك توك أو إنستجرام أو فيسبوك أو إكس."
    if "too large" in msg or "larger than" in msg or "أكبر من" in msg:
        return "❌ الفيديو كبير أوي (أكتر من 50 ميجا) حتى بأقل جودة — جرّب فيديو أقصر."
    if "timed out" in msg or "connection" in msg:
        return "❌ مشكلة في الاتصال بالموقع — جرّب تاني بعد شوية."
    return "❌ مقدرتش أحمّل الفيديو ده — ممكن يكون محمي أو محذوف. جرّب رابط تاني."


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Welcome message + how to use the bot."""
    await update.message.reply_text(
        "أهلاً بيك في بوت كوره فون لتحميل الفيديو ⚽🎬\n\n"
        "ابعت أي رابط فيديو (يوتيوب، تيك توك، إنستجرام، فيسبوك، إكس...)\n"
        "وأنا أحمّله وأبعتهولك هنا على طول.\n\n"
        "📌 لازم تكون مشترك في قناة كوره فون الأول:\n"
        f"{CHANNEL_URL}\n\n"
        "🆓 المجاني: 5 تحميلات في اليوم بجودة حتى 720p\n"
        "⭐ البريميوم: تحميلات غير محدودة بجودة حتى 1080p — /premium\n\n"
        "ابعت الرابط دلوقتي 👇",
        reply_markup=join_keyboard(),
    )


async def cmd_premium(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explain premium and send the Telegram Stars invoice."""
    user = update.effective_user
    if is_premium(user.id):
        await update.message.reply_text("⭐ إنت مشترك بريميوم بالفعل — تحميلات غير محدودة حتى 1080p.")
        return
    await update.message.reply_text(
        "⭐ بريميوم كوره فون\n\n"
        f"• تحميلات غير محدودة (بدل 5 في اليوم)\n"
        "• جودة حتى 1080p (بدل 720p)\n"
        f"• السعر: {STARS_PRICE} نجمة تليجرام في الشهر\n\n"
        "هبعتلك فاتورة الدفع دلوقتي — أكّدها من تليجرام 👇"
    )
    await context.bot.send_invoice(
        chat_id=update.effective_chat.id,
        title="بريميوم كوره فون — شهر",
        description="تحميلات فيديو غير محدودة بجودة حتى 1080p لمدة 30 يوم.",
        payload="kora-premium-30d",
        provider_token="",          # empty = Telegram Stars (XTR)
        currency="XTR",
        prices=[LabeledPrice("بريميوم — 30 يوم", STARS_PRICE)],
    )


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Approve every pre-checkout query (price is fixed, no extra checks)."""
    await update.pre_checkout_query.answer(ok=True)


async def payment_received(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Successful Stars payment -> activate 30 days of premium."""
    user = update.effective_user
    set_premium(user.id, days=30)
    await update.message.reply_text(
        "🎉 مبروك! بريميوم اتفعّل لمدة 30 يوم.\n"
        "دلوقتي تقدر تحمّل براحتك بجودة حتى 1080p — ابعت أي رابط 👇"
    )


async def on_joined_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """User pressed 'I joined' — re-check membership and confirm."""
    query = update.callback_query
    await query.answer()
    if await is_channel_member(context, query.from_user.id):
        await query.edit_message_text("✅ تمام، إنت مشترك في القناة — ابعت رابط الفيديو دلوقتي 👇")
    else:
        await query.edit_message_text(
            "❌ لسه مش مشترك في القناة — دوس على زر الاشتراك الأول:",
            reply_markup=join_keyboard(),
        )


async def on_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Main flow: link -> join gate -> limit gate -> download -> send back."""
    user = update.effective_user
    message = update.effective_message
    if message is None or not message.text:
        return
    text = message.text or ""
    match = URL_RE.search(text)
    if not match:
        await update.message.reply_text("ابعت رابط فيديو صحيح (يبدأ بـ https://) 👇")
        return
    url = match.group(0)

    # 1) Forced channel join.
    if not await is_channel_member(context, user.id):
        await update.message.reply_text(
            "📌 عشان تحمّل لازم تشترك في قناة كوره فون الأول:",
            reply_markup=join_keyboard(),
        )
        return

    # 2) Free daily limit (premium users are unlimited).
    premium = is_premium(user.id)
    left = downloads_left(user.id)
    if left <= 0:
        await update.message.reply_text(
            "❌ خلصت تحميلاتك المجانية النهاردة (5 في اليوم).\n"
            "استنى لبكرة، أو اشترك في البريميوم من /premium ⭐"
        )
        return

    # 3) Download (with progress), then send the file back.
    status = await update.message.reply_text("⏳ جارٍ التحميل... 0%")
    try:
        path, title, label = await download_video(url, premium, status, context)
    except Exception as exc:  # noqa: BLE001 - user-facing error text
        log.exception("download failed for %s", url)
        await status.edit_text(friendly_error(exc))
        return

    count_download(user.id)
    note = "🎵 صوت فقط" if label == "audio" else f"🎬 جودة {label}"
    caption = f"{note} — {title[:150]}"
    try:
        await status.edit_text("📤 جارٍ الإرسال...")
        with open(path, "rb") as f:
            if label == "audio":
                await update.message.reply_audio(audio=f, caption=caption)
            else:
                await update.message.reply_video(video=f, caption=caption)
        left_now = downloads_left(user.id)
        tail = " (بريميوم ⭐)" if premium else f" — فاضلك {left_now} تحميلات مجانية النهاردة"
        await status.edit_text(f"✅ تم التحميل{tail}")
    except Exception:  # noqa: BLE001
        log.exception("sending file failed for %s", url)
        await status.edit_text("❌ الفيديو اتحمّل بس مقدرتش أبعته — ممكن يكون أكبر من 50 ميجا.")
    finally:
        # Always remove the temp file.
        try:
            path.unlink(missing_ok=True)
            path.parent.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _start_health_server() -> None:
    """Tiny HTTP server so Render's free Web Service sees a live port.

    stdlib only, daemon thread. Render sets $PORT; locally it defaults to
    10000 and failures are non-fatal (the bot still runs).
    """
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    port = int(os.environ.get("PORT", "10000"))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, *args):
            pass

    try:
        threading.Thread(
            target=HTTPServer(("0.0.0.0", port), Handler).serve_forever,
            daemon=True,
        ).start()
        log.info("health server listening on %s", port)
    except Exception:
        log.warning("health server could not start on %s", port)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing — copy .env.example to .env and fill it.")
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("premium", cmd_premium))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, payment_received))
    app.add_handler(CallbackQueryHandler(on_joined_button, pattern="^joined$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_link))
    log.info("Bot starting — channel %s, Stars price %s", CHANNEL, STARS_PRICE)
    # Python 3.14 (Bot-Hosting) no longer creates an implicit event loop:
    # run_polling() calls asyncio.get_event_loop() and crashes with
    # "There is no current event loop in thread 'MainThread'".
    # Create + set one explicitly; harmless on 3.13 (FadeHost).
    asyncio.set_event_loop(asyncio.new_event_loop())
    # Short long-poll timeout: the VM egress proxy drops idle connections held
    # open for ~30 s, which breaks the default 10 s+ poll loop with Forbidden
    # errors. A 5 s poll returns fast and keeps updates flowing.
    app.run_polling(allowed_updates=Update.ALL_TYPES, timeout=5, poll_interval=1.0)


if __name__ == "__main__":
    _start_health_server()
    main()
