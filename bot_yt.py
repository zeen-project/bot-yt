import os
import re
import time
import shutil
import subprocess
import threading
import requests
from datetime import datetime, timedelta, timezone
import telebot
from telebot import apihelper
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from dotenv import load_dotenv
import yt_dlp

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
COOKIES_FILE = "cookies.txt"
TOKEN_FILE = "token.json"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

# Pengaturan Zona Waktu untuk Jadwal Tayang (7 = WIB, 8 = WITA, 9 = WIT)
TZ_OFFSET = 7
TZ_LABEL = "WIB"

if not BOT_TOKEN or ADMIN_ID == 0:
    raise ValueError("❌ BOT_TOKEN atau ADMIN_ID belum diisi di dalam file .env!")

apihelper.API_URL = "http://localhost:8081/bot{0}/{1}"
apihelper.FILE_URL = "http://localhost:8081/file/bot{0}/{1}"
apihelper.READ_TIMEOUT = 600
apihelper.CONNECT_TIMEOUT = 60

bot = telebot.TeleBot(BOT_TOKEN)
user_sessions = {}
pending_schedule = {}


def is_admin(message):
    return message.from_user.id == ADMIN_ID


def format_size(bytes_size):
    if not bytes_size:
        return "0 MB"
    mb = bytes_size / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    return f"{mb:.1f} MB"


def format_speed(bytes_per_sec):
    if not bytes_per_sec or bytes_per_sec <= 0:
        return "- MB/s"
    mb = bytes_per_sec / (1024 * 1024)
    if mb >= 1:
        return f"{mb:.2f} MB/s"
    kb = bytes_per_sec / 1024
    return f"{kb:.0f} KB/s"


def format_eta(seconds):
    if seconds is None or seconds < 0:
        return "--:--"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def clean_filename(name):
    return re.sub(r'[\\/*?:"<>|]', "", name)[:60].strip()


def strip_ansi(text):
    return re.sub(r"\x1b\[[0-9;]*m", "", str(text))


def escape_md(text):
    return re.sub(r"([_*`\[])", r"\\\1", str(text))


def make_bar(percent, length=10):
    filled = int(length * min(max(percent, 0), 100) / 100)
    return "▓" * filled + "░" * (length - filled)


def get_ydl_base_opts(use_cookies=False, ck=None):
    o = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "js_runtimes": {"node": {}},
        "remote_components": ["ejs:github"],
    }
    if (ck if ck is not None else use_cookies) and os.path.exists(COOKIES_FILE):
        o["cookiefile"] = COOKIES_FILE
    return o


def get_youtube_service():
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError("File token.json tidak ditemukan di folder bot.")
    creds = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(TOKEN_FILE, "w") as f:
            f.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def sanitize_yt_metadata(info):
    title = (info.get("title") or "Video YouTube").replace("<", "").replace(">", "").strip()
    if len(title) > 100:
        title = title[:97] + "..."

    desc = (info.get("description") or "").replace("<", "").replace(">", "")
    if len(desc) > 5000:
        desc = desc[:4997] + "..."

    raw_tags = info.get("tags") or []
    clean_tags = []
    total_len = 0
    for tag in raw_tags:
        t = str(tag).replace("<", "").replace(">", "").strip()
        if not t:
            continue
        if total_len + len(t) + 3 > 460:
            break
        clean_tags.append(t)
        total_len += len(t) + 3

    return title, desc, clean_tags


def download_thumbnail_16_9(info, fallback_thumb_url, work_dir, output_name="thumb.jpg"):
    """Unduh thumbnail HD dan otomatis crop ke rasio 16:9 (1280x720) jika sumbernya 4:3."""
    try:
        video_id_src = info.get("id")
        need_crop = False
        resp = requests.get(f"https://i.ytimg.com/vi/{video_id_src}/maxresdefault.jpg", timeout=15)

        if resp.status_code != 200:
            need_crop = True
            for fallback_url in [
                f"https://i.ytimg.com/vi/{video_id_src}/sddefault.jpg",
                f"https://i.ytimg.com/vi/{video_id_src}/hqdefault.jpg",
                fallback_thumb_url,
            ]:
                if fallback_url:
                    r = requests.get(fallback_url, timeout=15)
                    if r.status_code == 200:
                        resp = r
                        break

        if resp.status_code != 200:
            return None

        raw_thumb = os.path.join(work_dir, "thumb_raw.jpg")
        final_thumb = os.path.join(work_dir, output_name)
        with open(raw_thumb, "wb") as f:
            f.write(resp.content)

        if need_crop:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", raw_thumb,
                    "-vf", "crop=iw:min(ih\\,iw*9/16),scale=1280:720",
                    "-q:v", "2", final_thumb,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            thumb_path = final_thumb
        else:
            shutil.copy(raw_thumb, final_thumb)
            thumb_path = final_thumb

        if os.path.getsize(thumb_path) >= 2 * 1024 * 1024:
            return None
        return thumb_path
    except Exception:
        return None


def build_main_markup(msg_id):
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("📥 Download", callback_data=f"menu_dl|0|{msg_id}"),
        InlineKeyboardButton("🚀 Upload ke YouTube", callback_data=f"menu_up|0|{msg_id}"),
    )
    return markup


def build_download_markup(session, msg_id):
    markup = InlineKeyboardMarkup()
    res_map = session["res_map"]
    sorted_res = sorted(res_map.keys())
    row_btns = []
    for h in sorted_res:
        est = format_size(res_map[h]) if res_map[h] else "~MB"
        btn = InlineKeyboardButton(f"🎬 {h}p ({est})", callback_data=f"vid|{h}|{msg_id}")
        row_btns.append(btn)
        if len(row_btns) == 2:
            markup.row(*row_btns)
            row_btns = []
    if row_btns:
        markup.row(*row_btns)

    markup.row(
        InlineKeyboardButton("🎵 Audio MP3", callback_data=f"aud|0|{msg_id}"),
        InlineKeyboardButton("🖼️ Thumbnail HD", callback_data=f"thm|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("📄 Salin Judul, Deskripsi & Tag (.txt)", callback_data=f"txt|0|{msg_id}")
    )
    markup.row(
        InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}")
    )
    return markup


def build_upload_markup(msg_id):
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("🌐 Upload Sekarang (Publik)", callback_data=f"up_now|public|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("🔒 Upload Sekarang (Privat)", callback_data=f"up_now|private|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("📅 Jadwalkan Tayang", callback_data=f"up_sched|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}")
    )
    return markup


def edit_bot_message(chat_id, bot_msg_id, is_photo, title, status_text, markup=None):
    safe_t = escape_md(title)
    full_text = f"🎬 *{safe_t}*\n\n{status_text}"
    try:
        if is_photo:
            bot.edit_message_caption(
                full_text,
                chat_id,
                bot_msg_id,
                parse_mode="Markdown",
                reply_markup=markup,
            )
        else:
            bot.edit_message_text(
                full_text,
                chat_id,
                bot_msg_id,
                parse_mode="Markdown",
                reply_markup=markup,
            )
    except Exception:
        pass


def make_progress_hook(update_fn, label="📥 Mengunduh"):
    spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    state = {"last": 0, "idx": 0}

    def hook(d):
        now = time.time()
        if d["status"] == "downloading":
            if now - state["last"] < 2.5:
                return
            state["last"] = now
            spin = spinners[state["idx"] % len(spinners)]
            state["idx"] += 1

            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            pct = (downloaded / total * 100) if total else 0
            speed_str = format_speed(d.get("speed"))
            eta_str = format_eta(d.get("eta"))
            bar = make_bar(pct)

            size_line = f"📦 {format_size(downloaded)} / {format_size(total)}" if total else f"📦 {format_size(downloaded)}"
            update_fn(
                f"{label}... {spin}\n"
                f"`[{bar}] {pct:.1f}%`\n"
                f"{size_line}\n"
                f"⚡ {speed_str} | ⏱ Sisa: {eta_str}"
            )
        elif d["status"] == "finished":
            update_fn("⚙️ Unduhan selesai, memproses & menggabungkan file (FFmpeg)...")

    return hook


def start_telegram_upload_animation(chat_id, update_fn, label, action="upload_video"):
    stop_event = threading.Event()
    frames = ["▓░░░░░", "░▓░░░░", "░░▓░░░", "░░░▓░░", "░░░░▓░", "░░░░░▓"]
    start_time = time.time()

    def worker():
        idx = 0
        while not stop_event.is_set():
            elapsed = format_eta(time.time() - start_time)
            bar = frames[idx % len(frames)]
            idx += 1
            try:
                bot.send_chat_action(chat_id, action)
            except Exception:
                pass
            update_fn(f"{label}\n`[{bar}] Mengirim ke Telegram...`\n⏱ Waktu berjalan: {elapsed}")
            stop_event.wait(3)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    return stop_event, t


def execute_youtube_upload(chat_id, bot_msg_id, is_photo, msg_id, privacy_status="private", publish_at_iso=None, jadwal_label=None):
    session = user_sessions.get(msg_id)
    if not session:
        bot.send_message(chat_id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link.")
        return

    url = session["url"]
    info = session["info"]
    title = session["title"]
    safe_title = clean_filename(title) or "youtube_upload"
    work_dir = f"dl_up_{chat_id}_{msg_id}_{int(time.time())}"
    os.makedirs(work_dir, exist_ok=True)
    markup = build_upload_markup(msg_id)

    def update_status(text):
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, text, markup)

    try:
        # 1. Unduh video kualitas terbaik (MP4)
        update_status("📥 Menyiapkan unduhan video sumber...")
        ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
        ydl_opts.update({
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
            "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [make_progress_hook(update_status, "📥 Mengunduh video sumber")],
        })
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])

        video_files = [f for f in os.listdir(work_dir) if f.endswith((".mp4", ".mkv", ".webm"))]
        if not video_files:
            raise FileNotFoundError("File video hasil unduhan tidak ditemukan.")
        video_path = os.path.join(work_dir, video_files[0])
        total_size = os.path.getsize(video_path)
        size_str = format_size(total_size)

        # 2. Unduh thumbnail HD & pastikan rasio 16:9 penuh tanpa bingkai hitam
        thumb_path = download_thumbnail_16_9(info, session.get("thumb_url"), work_dir, "thumb.jpg")

        # 3. Siapkan metadata & koneksi YouTube API
        update_status(f"🚀 Menghubungkan ke YouTube API ({size_str})...")
        youtube = get_youtube_service()
        yt_title, yt_desc, yt_tags = sanitize_yt_metadata(info)

        status_body = {
            "privacyStatus": "private" if publish_at_iso else privacy_status,
            "selfDeclaredMadeForKids": False,
        }
        if publish_at_iso:
            status_body["publishAt"] = publish_at_iso

        body = {
            "snippet": {
                "title": yt_title,
                "description": yt_desc,
                "tags": yt_tags,
                "categoryId": "22",
            },
            "status": status_body,
        }

        media = MediaFileUpload(video_path, mimetype="video/mp4", chunksize=2 * 1024 * 1024, resumable=True)
        request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

        # 4. Proses upload bertahap dengan persentase, kecepatan & estimasi (ETA)
        spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        response = None
        start_up = time.time()
        last_up = 0
        spin_idx = 0

        update_status(f"📤 Memulai unggahan ke YouTube...\n`[░░░░░░░░░░] 0.0%`\n📦 0 MB / {size_str}")

        while response is None:
            status, response = request.next_chunk()
            if status:
                now = time.time()
                if now - last_up >= 2.5:
                    last_up = now
                    spin = spinners[spin_idx % len(spinners)]
                    spin_idx += 1

                    uploaded = status.resumable_progress
                    pct = status.progress() * 100
                    elapsed = max(now - start_up, 0.1)
                    speed_bps = uploaded / elapsed
                    remaining = max(total_size - uploaded, 0)
                    eta_sec = (remaining / speed_bps) if speed_bps > 0 else None
                    bar = make_bar(pct)

                    update_status(
                        f"📤 Mengunggah ke YouTube... {spin}\n"
                        f"`[{bar}] {pct:.1f}%`\n"
                        f"📦 {format_size(uploaded)} / {size_str}\n"
                        f"⚡ {format_speed(speed_bps)} | ⏱ Sisa: {format_eta(eta_sec)}"
                    )

        new_video_id = response["id"]
        new_video_url = f"https://youtu.be/{new_video_id}"

        # 5. Pasang thumbnail HD 16:9
        thumb_note = ""
        if thumb_path and os.path.exists(thumb_path):
            update_status("🖼️ Memasang Thumbnail HD 16:9 ke video YouTube...")
            try:
                youtube.thumbnails().set(
                    videoId=new_video_id,
                    media_body=MediaFileUpload(thumb_path, mimetype="image/jpeg"),
                ).execute()
                thumb_note = "✅ Thumbnail HD 16:9 terpasang"
            except Exception as te:
                thumb_note = f"⚠️ Thumbnail gagal dipasang (`{str(te)[:80]}`)"
        else:
            thumb_note = "ℹ️ Thumbnail tidak tersedia"

        mode_info = f"📅 Dijadwalkan: `{jadwal_label} {TZ_LABEL}`" if jadwal_label else f"👁️ Status: `{privacy_status.upper()}`"
        hasil_teks = (
            f"✅ *Berhasil Diunggah ke YouTube!*\n"
            f"🔗 Link: {new_video_url}\n"
            f"{mode_info}\n"
            f"{thumb_note}\n"
            f"🧹 File lokal sudah dibersihkan."
        )
        update_status(hasil_teks)
        bot.send_message(chat_id, f"🎉 Video selesai diunggah!\n🔗 {new_video_url}\n{mode_info}", parse_mode="Markdown")

    except Exception as e:
        update_status(f"❌ Gagal upload ke YouTube:\n`{strip_ansi(e)[:300]}`")
    finally:
        if os.path.exists(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    if not is_admin(message):
        return
    status_cookie = "✅ Aktif" if os.path.exists(COOKIES_FILE) else "⚠️ Belum ada (Kirim file cookies.txt)"
    status_yt = "✅ Terhubung (`token.json`)" if os.path.exists(TOKEN_FILE) else "⚠️ Belum login"
    teks = (
        "🤖 *YouTube Downloader & Auto-Uploader Bot*\n\n"
        "• Kirim link YouTube untuk memilih mode *Download* atau *Upload ke YouTube*.\n"
        "• Kirim file `cookies.txt` kapan saja untuk memperbarui sesi unduhan.\n"
        "• Gunakan `/bersihkan` untuk menghapus folder sementara.\n"
        "• Gunakan `/batal` untuk membatalkan input jadwal tayang.\n\n"
        f"🍪 Cookies: {status_cookie}\n"
        f"📺 YouTube API: {status_yt}"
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
    pending_schedule.clear()
    bot.reply_to(message, f"🧹 Pembersihan selesai. {deleted} folder sementara dihapus.")


@bot.message_handler(commands=["batal"])
def cmd_cancel(message):
    if not is_admin(message):
        return
    if message.chat.id in pending_schedule:
        pending_schedule.pop(message.chat.id, None)
        bot.reply_to(message, "❌ Input jadwal tayang dibatalkan.")
    else:
        bot.reply_to(message, "ℹ️ Tidak ada proses penjadwalan yang aktif.")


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
            parse_mode="Markdown",
        )


@bot.message_handler(func=lambda m: m.text and ("youtube.com/" in m.text or "youtu.be/" in m.text))
def handle_youtube_link(message):
    if not is_admin(message):
        return

    chat_id = message.chat.id
    pending_schedule.pop(chat_id, None)
    url = message.text.strip()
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

        user_sessions[msg_id] = {
            "url": url,
            "info": info,
            "title": title,
            "thumb_url": thumb_url,
            "res_map": res_map,
            "use_cookies": used_cookies,
        }

        markup = build_main_markup(msg_id)
        caption_text = f"🎬 *{escape_md(title)}*\n\n👇 Pilih tindakan yang diinginkan:"

        bot.delete_message(chat_id, status_msg.message_id)

        if thumb_url:
            img_data = requests.get(thumb_url, timeout=15).content
            bot.send_photo(
                chat_id,
                img_data,
                caption=caption_text,
                parse_mode="Markdown",
                reply_to_message_id=message.message_id,
                reply_markup=markup,
            )
        else:
            bot.send_message(
                chat_id,
                caption_text,
                parse_mode="Markdown",
                reply_to_message_id=message.message_id,
                reply_markup=markup,
            )

    except Exception as e:
        bot.edit_message_text(
            f"❌ Gagal mengambil data video:\n`{strip_ansi(e)[:300]}`",
            chat_id,
            status_msg.message_id,
            parse_mode="Markdown",
        )


@bot.message_handler(func=lambda m: m.chat.id in pending_schedule and m.text and not m.text.startswith("/"))
def handle_schedule_input(message):
    if not is_admin(message):
        return

    chat_id = message.chat.id
    text = message.text.strip()

    try:
        dt_local = datetime.strptime(text, "%d-%m-%Y %H:%M")
    except ValueError:
        bot.reply_to(
            message,
            "❌ Format waktu salah.\nGunakan format `DD-MM-YYYY HH:MM`\nContoh: `28-11-2026 19:00`\nAtau ketik `/batal`.",
            parse_mode="Markdown",
        )
        return

    tz = timezone(timedelta(hours=TZ_OFFSET))
    dt_aware = dt_local.replace(tzinfo=tz)
    now_utc = datetime.now(timezone.utc)
    dt_utc = dt_aware.astimezone(timezone.utc)

    if dt_utc <= now_utc + timedelta(minutes=2):
        bot.reply_to(
            message,
            f"⚠️ Waktu tayang harus minimal 2 menit dari sekarang ({TZ_LABEL}). Silakan kirim ulang jadwalnya.",
        )
        return

    sched_data = pending_schedule.pop(chat_id)
    publish_at_iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    bot.reply_to(message, f"⏳ Jadwal diterima (`{text} {TZ_LABEL}`). Memulai proses unduh & upload ke YouTube...", parse_mode="Markdown")

    execute_youtube_upload(
        chat_id=chat_id,
        bot_msg_id=sched_data["bot_msg_id"],
        is_photo=sched_data["is_photo"],
        msg_id=sched_data["msg_id"],
        privacy_status="private",
        publish_at_iso=publish_at_iso,
        jadwal_label=text,
    )


@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    if call.from_user.id != ADMIN_ID:
        return

    action, param, msg_id = call.data.split("|")
    session = user_sessions.get(msg_id)
    chat_id = call.message.chat.id
    bot_msg_id = call.message.message_id
    is_photo = call.message.content_type == "photo"

    if not session:
        bot.answer_callback_query(call.id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link.")
        return

    title = session["title"]

    # Navigasi Menu
    if action == "menu_main":
        bot.answer_callback_query(call.id)
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "👇 Pilih tindakan yang diinginkan:", build_main_markup(msg_id))
        return

    if action == "menu_dl":
        bot.answer_callback_query(call.id)
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "📥 Silakan pilih format unduhan di bawah ini:", build_download_markup(session, msg_id))
        return

    if action == "menu_up":
        bot.answer_callback_query(call.id)
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "🚀 Pilih mode upload ke channel YouTube Anda:", build_upload_markup(msg_id))
        return

    # Mode Upload ke YouTube
    if action == "up_now":
        bot.answer_callback_query(call.id, "Memulai proses Auto-Upload...")
        execute_youtube_upload(chat_id, bot_msg_id, is_photo, msg_id, privacy_status=param)
        return

    if action == "up_sched":
        bot.answer_callback_query(call.id, "Silakan ketik tanggal & jam tayang.")
        pending_schedule[chat_id] = {
            "msg_id": msg_id,
            "bot_msg_id": bot_msg_id,
            "is_photo": is_photo,
        }
        bot.send_message(
            chat_id,
            f"📅 *Jadwalkan Tayang YouTube*\n\n"
            f"Ketik tanggal dan jam tayang ({TZ_LABEL}) dengan format:\n"
            f"`DD-MM-YYYY HH:MM`\n\n"
            f"Contoh: `29-11-2026 19:30`\n"
            f"Ketik `/batal` untuk membatalkan.",
            parse_mode="Markdown",
        )
        return

    # Mode Download (dengan Progress Bar & Animasi Upload Telegram)
    url = session["url"]
    info = session["info"]
    safe_title = clean_filename(title) or "youtube_media"
    work_dir = f"dl_{chat_id}_{msg_id}_{int(time.time())}"
    os.makedirs(work_dir, exist_ok=True)
    current_markup = build_download_markup(session, msg_id)

    def update_status(text):
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, text, current_markup)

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
                bot.send_document(chat_id, doc, caption=f"📄 Metadata: *{escape_md(title)}*", parse_mode="Markdown")
            update_status("✅ File `.txt` berhasil dikirim!")

        elif action == "thm":
            update_status("⏳ Mengunduh & merapikan Thumbnail HD (16:9)...")
            thm_path = download_thumbnail_16_9(info, session.get("thumb_url"), work_dir, f"{safe_title}_HD.jpg")
            if not thm_path:
                raise FileNotFoundError("Thumbnail tidak dapat diunduh.")

            with open(thm_path, "rb") as doc:
                bot.send_document(chat_id, doc, caption=f"🖼️ Thumbnail HD (16:9): *{escape_md(title)}*", parse_mode="Markdown")
            update_status("✅ Thumbnail HD (16:9) berhasil dikirim!")

        elif action == "aud":
            update_status("📥 Menyiapkan unduhan Audio MP3...")
            ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
            ydl_opts.update({
                "format": "bestaudio/best",
                "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
                "progress_hooks": [make_progress_hook(update_status, "📥 Mengunduh Audio")],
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
            size_str = format_size(os.path.getsize(file_path))

            stop_ev, anim_t = start_telegram_upload_animation(
                chat_id, update_status, f"📤 Mengunggah MP3 ({size_str})...", action="upload_audio"
            )
            try:
                with open(file_path, "rb") as audio_file:
                    bot.send_audio(chat_id, audio_file, title=title)
            finally:
                stop_ev.set()
                anim_t.join(timeout=1)

            update_status(f"✅ Audio MP3 ({size_str}) terkirim & file lokal dibersihkan!")

        elif action == "vid":
            height = param
            update_status(f"📥 Menyiapkan unduhan Video {height}p...")
            ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
            ydl_opts.update({
                "format": f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={height}]+bestaudio/best[height<={height}]",
                "outtmpl": os.path.join(work_dir, f"{safe_title}_{height}p.%(ext)s"),
                "merge_output_format": "mp4",
                "progress_hooks": [make_progress_hook(update_status, f"📥 Mengunduh {height}p")],
            })
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])

            files = os.listdir(work_dir)
            file_path = os.path.join(work_dir, files[0])
            size_str = format_size(os.path.getsize(file_path))

            stop_ev, anim_t = start_telegram_upload_animation(
                chat_id, update_status, f"📤 Mengunggah Video {height}p ({size_str})...", action="upload_video"
            )
            try:
                with open(file_path, "rb") as video_file:
                    bot.send_video(
                        chat_id,
                        video_file,
                        caption=f"🎬 *{escape_md(title)}*\n⚙️ Kualitas: {height}p ({size_str})",
                        parse_mode="Markdown",
                        supports_streaming=True,
                    )
            finally:
                stop_ev.set()
                anim_t.join(timeout=1)

            update_status(f"✅ Selesai ({height}p - {size_str}) & memori Redfinger dibersihkan!")

    except Exception as e:
        update_status(f"❌ Terjadi kesalahan:\n`{strip_ansi(e)[:250]}`")

    finally:
        if os.path.exists(work_dir):
            shutil.rmtree(work_dir, ignore_errors=True)


print("🚀 Bot YouTube Downloader & Auto-Uploader aktif...")
bot.infinity_polling(timeout=60, long_polling_timeout=60)
