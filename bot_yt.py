import os
import re
import time
import shutil
import requests
import telebot
from telebot import apihelper
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from dotenv import load_dotenv
import yt_dlp

# Muat konfigurasi dari file .env
load_dotenv()

# ================= KONFIGURASI =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
COOKIES_FILE = "cookies.txt"
# ===============================================

if not BOT_TOKEN or ADMIN_ID == 0:
    raise ValueError("❌ BOT_TOKEN atau ADMIN_ID belum diisi di dalam file .env!")

# Hubungkan ke Local Bot API Server (Mendukung upload hingga 2 GB)
apihelper.API_URL = "http://localhost:8081/bot{0}/{1}"
apihelper.FILE_URL = "http://localhost:8081/file/bot{0}/{1}"
apihelper.READ_TIMEOUT = 600     # Timeout 10 menit untuk upload file besar
apihelper.CONNECT_TIMEOUT = 60

bot = telebot.TeleBot(BOT_TOKEN)
user_sessions = {}

def is_admin(message):
    return message.from_user.id == ADMIN_ID

def format_size(bytes_size):
    if not bytes_size:
        return "~MB"
    mb = bytes_size / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.1f} MB"

def clean_filename(name):
    return re.sub(r'[\\/*?:"<>|]', "", name)[:60].strip()

def get_ydl_base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    return opts

# Perintah Start & Cek Status
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    if not is_admin(message):
        return
    status_cookie = "✅ Aktif" if os.path.exists(COOKIES_FILE) else "⚠️ Belum ada (Kirim file cookies.txt ke sini)"
    teks = (
        "🤖 *YouTube Downloader Bot (Local Server 2GB)*\n\n"
        "• Kirim link YouTube untuk memunculkan thumbnail, pilihan resolusi, MP3, & Info Teks.\n"
        "• Kirim file `cookies.txt` kapan saja ke chat ini untuk memperbarui sesi login.\n"
        "• Gunakan `/bersihkan` untuk menghapus folder sisa jika terjadi gangguan.\n\n"
        f"🍪 Status Cookies: {status_cookie}"
    )
    bot.reply_to(message, teks, parse_mode="Markdown")

# Perintah Bersihkan Folder Sampah Manual
@bot.message_handler(commands=["bersihkan"])
def cmd_clean(message):
    if not is_admin(message):
        return
    deleted = 0
    for item in os.listdir("."):
        if item.startswith("dl_"):
            shutil.rmtree(item, ignore_errors=True)
            deleted += 1
    user_sessions.clear()
    bot.reply_to(message, f"🧹 Pembersihan selesai. {deleted} folder sementara dihapus.")

# Terima Update File cookies.txt Langsung dari Chat
@bot.message_handler(content_types=["document"])
def handle_cookies_upload(message):
    if not is_admin(message):
        return
    if message.document.file_name == "cookies.txt":
        file_info = bot.get_file(message.document.file_id)
        downloaded = bot.download_file(file_info.file_path)
        with open(COOKIES_FILE, "wb") as f:
            f.write(downloaded)
        bot.reply_to(
            message,
            "✅ File `cookies.txt` berhasil diperbarui! Video dengan pembatasan siap diunduh.",
            parse_mode="Markdown"
        )

# Deteksi Link YouTube
@bot.message_handler(func=lambda m: m.text and ("youtube.com/" in m.text or "youtu.be/" in m.text))
def handle_youtube_link(message):
    if not is_admin(message):
        return

    url = message.text.strip()
    chat_id = message.chat.id
    msg_id = str(message.message_id)

    status_msg = bot.reply_to(message, "🔍 Memindai informasi video & thumbnail...")

    try:
        ydl_opts = get_ydl_base_opts()
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        title = info.get("title", "Video YouTube")
     thumb_url = info.get("thumbnail", "")
     formats = info.get("formats", [])
