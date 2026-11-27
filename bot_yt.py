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

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
COOKIES_FILE = "cookies.txt"

if not BOT_TOKEN or ADMIN_ID == 0:
    raise ValueError("❌ BOT_TOKEN atau ADMIN_ID belum diisi di dalam file .env!")

apihelper.API_URL = "http://localhost:8081/bot{0}/{1}"
apihelper.FILE_URL = "http://localhost:8081/file/bot{0}/{1}"
apihelper.READ_TIMEOUT = 600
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

def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", str(text))

def get_ydl_base_opts(use_cookies=False, ck=None):
    o={"quiet":True,"no_warnings":True,"noplaylist":True,"nocheckcertificate":True,"js_runtimes":{"node":{}},"remote_components":["ejs:github"]}
    if (ck if ck is not None else use_cookies) and os.path.exists(COOKIES_FILE): o["cookiefile"]=COOKIES_FILE
    return o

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

@bot.message_handler(content_types=["document"])
def handle_cookies_upload(message):
    if not is_admin(message):
        return
    if message.document.file_name == "cookies.txt":
        file_info = bot.get_file(message.document.file_id)
        if os.path.exists(file_info.file_path):
            shutil.copy(file_info.file_path, COOKIES_FILE)
        else:
            downloaded = bot.download_file(file_info.file_path)
            with open(COOKIES_FILE, "wb") as f:
                f.write(downloaded)
        bot.reply_to(
            message,
            "✅ File `cookies.txt` berhasil diperbarui! Video dengan pembatasan siap diunduh.",
            parse_mode="Markdown"
        )

@bot.message_handler(func=lambda m: m.text and ("youtube.com/" in m.text or "youtu.be/" in m.text))
def handle_youtube_link(message):
    if not is_admin(message):
        return

    url = message.text.strip()
    chat_id = message.chat.id
    msg_id = str(message.message_id)

    status_msg = bot.reply_to(message, "🔍 Memindai informasi video & thumbnail...")

    try:
        used_cookies = False
        try:
            with yt_dlp.YoutubeDL(get_ydl_base_opts(use_cookies=False)) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception:
            if os.path.exists(COOKIES_FILE):
                used_cookies = True
                with yt_dlp.YoutubeDL(get_ydl_base_opts(use_cookies=True)) as ydl:
                    info = ydl.extract_info(url, download=False)
            else:
                raise

        title = info.get("title", "Video YouTube")
        thumb_url = info.get("thumbnail", "")
        formats = info.get("formats", [])

        best_audio_size = 0
        for f in formats:
            if f.get("vcodec") == "none" and f.get("acodec") != "none":
                sz = f.get("filesize") or f.get("filesize_approx") or 0
                if sz > best_audio_size:
                    best_audio_size = sz

        res_map = {}
        for f in formats:
            h = f.get("height")
            vcodec = f.get("vcodec", "none")
            if h and vcodec != "none" and h >= 240:
                sz = f.get("filesize") or f.get("filesize_approx") or 0
                total_sz = sz + best_audio_size if sz else 0
                if h not in res_map or total_sz > res_map[h]:
                    res_map[h] = total_sz

        sorted_res = sorted(res_map.keys())

        user_sessions[msg_id] = {
            "url": url,
            "info": info,
            "title": title,
            "thumb_url": thumb_url,"ck":False,
            "use_cookies": used_cookies
        }

        markup = InlineKeyboardMarkup()
        row_btns = []
        for h in sorted_res:
            est = format_size(res_map[h])
            btn = InlineKeyboardButton(f"🎬 {h}p ({est})", callback_data=f"vid|{h}|{msg_id}")
            row_btns.append(btn)
            if len(row_btns) == 2:
                markup.row(*row_btns)
                row_btns = []
        if row_btns:
            markup.row(*row_btns)

        markup.row(
            InlineKeyboardButton("🎵 Audio MP3", callback_data=f"aud|0|{msg_id}"),
            InlineKeyboardButton("🖼️ Thumbnail HD", callback_data=f"thm|0|{msg_id}")
        )
        markup.row(
            InlineKeyboardButton("📄 Salin Judul, Deskripsi & Tag (.txt)", callback_data=f"txt|0|{msg_id}")
        )

        caption_text = f"🎬 *{title}*\n\n👇 Silakan pilih format unduhan di bawah ini:"

        bot.delete_message(chat_id, status_msg.message_id)

        if thumb_url:
            img_data = requests.get(thumb_url, timeout=15).content
            bot.send_photo(
                chat_id,
                img_data,
                caption=caption_text,
                parse_mode="Markdown",
                reply_to_message_id=message.message_id,
                reply_markup=markup
            )
        else:
            bot.send_message(
                chat_id,
                caption_text,
                parse_mode="Markdown",
                reply_to_message_id=message.message_id,
                reply_markup=markup
            )

    except Exception as e:
        bot.edit_message_text(
            f"❌ Gagal mengambil data video:\n`{strip_ansi(e)[:300]}`",
            chat_id,
            status_msg.message_id,
            parse_mode="Markdown"
        )

@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    if call.from_user.id != ADMIN_ID:
        return

    action, param, msg_id = call.data.split("|")
    session = user_sessions.get(msg_id)
    chat_id = call.message.chat.id
    bot_msg_id = call.message.message_id

    if not session:
        bot.answer_callback_query(call.id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link.")
        return

    url = session["url"]
    info = session["info"]
    title = session["title"]
    safe_title = clean_filename(title) or "youtube_media"
    work_dir = f"dl_{chat_id}_{msg_id}_{int(time.time())}"
    os.makedirs(work_dir, exist_ok=True)

    def update_status(text):
        try:
            if call.message.content_type == "photo":
                bot.edit_message_caption(
                    f"🎬 *{title}*\n\n{text}",
                    chat_id,
                    bot_msg_id,
                    parse_mode="Markdown",
                    reply_markup=call.message.reply_markup
                )
            else:
                bot.edit_message_text(
                    f"🎬 *{title}*\n\n{text}",
                    chat_id,
                    bot_msg_id,
                    parse_mode="Markdown",
                    reply_markup=call.message.reply_markup
                )
        except Exception:
            pass

    bot.answer_callback_query(call.id, "Memproses permintaan...")

    try:
        if action == "txt":
            update_status("⏳ Membuat file teks metadata...")
            desc = info.get("description", "Tidak ada deskripsi.")
            tags = info.get("tags", [])
            tags_str = ", ".join(tags) if tags else "Tidak ada tag"

            txt_path = os.path.join(work_dir, f"{safe_title}_info.txt")
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(f"JUDUL:\n{title}\n\n")
                f.write("=" * 40 + "\n")
                f.write(f"DESKRIPSI:\n{desc}\n\n")
                f.write("=" * 40 + "\n")
                f.write(f"TAG / KEYWORDS:\n{tags_str}\n")

            with open(txt_path, "rb") as doc:
                bot.send_document(chat_id, doc, caption=f"📄 Metadata: *{title}*", parse_mode="Markdown")
            update_status("✅ File `.txt` berhasil dikirim!")

        elif action == "thm":
            update_status("⏳ Mengunduh Thumbnail resolusi tertinggi...")
            video_id = info.get("id")
            maxres_url = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
            resp = requests.get(maxres_url, timeout=15)
            if resp.status_code != 200:
                resp = requests.get(session["thumb_url"], timeout=15)

            thm_path = os.path.join(work_dir, f"{safe_title}_HD.jpg")
            with open(thm_path, "wb") as f:
                f.write(resp.content)

            with open(thm_path, "rb") as doc:
                bot.send_document(chat_id, doc, caption=f"🖼️ Thumbnail HD: *{title}*", parse_mode="Markdown")
            update_status("✅ Thumbnail HD berhasil dikirim!")

        elif action == "aud":
            update_status("📥 Mengunduh & mengonversi ke MP3...")
            ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
            ydl_opts.update({
                "format": "bestaudio/best",
                "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
            })
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            files = os.listdir(work_dir)
            file_path = os.path.join(work_dir, files[0])
            update_status("📤 Mengunggah MP3 ke Telegram...")
            with open(file_path, "rb") as audio_file:
                bot.send_audio(chat_id, audio_file, title=title)
            update_status("✅ Audio MP3 terkirim & file lokal dibersihkan!")

        elif action == "vid":
            height = param
            update_status(f"📥 Mengunduh Video {height}p (Harap tunggu untuk file besar)...")
            ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
            ydl_opts.update({
                "format": f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={height}]+bestaudio/best[height<={height}]",
                "outtmpl": os.path.join(work_dir, f"{safe_title}_{height}p.%(ext)s"),
                "merge_output_format": "mp4",
            })
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            files = os.listdir(work_dir)
            file_path = os.path.join(work_dir, files[0])
            size_str = format_size(os.path.getsize(file_path))

            update_status(f"📤 Mengunggah Video {height}p ({size_str}) ke Telegram...")
            with open(file_path, "rb") as video_file:
                bot.send_video(
                    chat_id,
                    video_file,
                    caption=f"🎬 *{title}*\n⚙️ Kualitas: {height}p ({size_str})",
                    parse_mode="Markdown",
                    supports_streaming=True
                )
            update_status(f"✅ Selesai ({height}p - {size_str}) & memori Redfinger dibersihkan!")

    except Exception as e:
        update_status(f"❌ Terjadi kesalahan:\n`{strip_ansi(e)[:250]}`")

    finally:
        if os.path.exists(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)

print("🚀 Bot YouTube Downloader (Local API 2GB) aktif...")
bot.infinity_polling(timeout=60, long_polling_timeout=60)
