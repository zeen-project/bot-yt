import os
import re
import sys
import json
import time
import shutil
import subprocess
import threading
import requests
from datetime import datetime, timedelta, timezone
import telebot
from telebot import apihelper
from telebot.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
)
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
CONFIG_FILE = "bot_config.json"
RESTART_FLAG = ".restart_flag"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

# Zona waktu jadwal tayang (7 = WIB, 8 = WITA, 9 = WIT)
TZ_OFFSET = 7
TZ_LABEL = "WIB"

# Maksimal proses berat (download/upload) yang berjalan bersamaan di Redfinger
MAX_CONCURRENT = 2

CATEGORIES = [
    ("20", "Gaming"),
    ("24", "Hiburan"),
    ("22", "Blog & Orang"),
    ("10", "Musik"),
    ("27", "Edukasi"),
]
CAT_MAP = dict(CATEGORIES)

if not BOT_TOKEN or ADMIN_ID == 0:
    raise ValueError("❌ BOT_TOKEN atau ADMIN_ID belum diisi di dalam file .env!")

apihelper.API_URL = "http://localhost:8081/bot{0}/{1}"
apihelper.FILE_URL = "http://localhost:8081/file/bot{0}/{1}"
apihelper.READ_TIMEOUT = 600
apihelper.CONNECT_TIMEOUT = 60

bot = telebot.TeleBot(BOT_TOKEN)

user_sessions = {}
pending_input = {}
pending_requests = {}

config_lock = threading.Lock()
task_lock = threading.Lock()
task_semaphore = threading.Semaphore(MAX_CONCURRENT)
active_tasks = 0
queued_tasks = 0


def load_config():
    default_cfg = {
        "allowed_users": {},
        "desc_template": "",
        "default_category": "20",
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                default_cfg.update(data)
        except Exception:
            pass
    return default_cfg


def save_config(cfg):
    with config_lock:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)


bot_config = load_config()


def setup_bot_commands():
    """Memisahkan daftar command di tombol Menu (≡) antara User biasa dan Admin."""
    try:
        user_cmds = [
            BotCommand("start", "Mulai bot & lihat panduan"),
        ]
        bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())

        admin_cmds = [
            BotCommand("start", "Mulai bot & lihat panduan"),
            BotCommand("status", "Cek memori Redfinger & antrean"),
            BotCommand("jadwal", "Lihat daftar video terjadwal YouTube"),
            BotCommand("setdeskripsi", "Atur template deskripsi YouTube"),
            BotCommand("listuser", "Lihat daftar teman yang diizinkan"),
            BotCommand("tambahuser", "Tambah akses teman lewat ID"),
            BotCommand("hapususer", "Cabut akses teman"),
            BotCommand("update_bot", "Tarik update GitHub & restart bot"),
            BotCommand("update_ytdlp", "Perbarui yt-dlp dari Telegram"),
            BotCommand("restart", "Mulai ulang bot"),
            BotCommand("bersihkan", "Hapus folder sisa download"),
            BotCommand("batal", "Batalkan input jadwal / edit judul"),
        ]
        bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(ADMIN_ID))
    except Exception as e:
        print(f"⚠️ Gagal mengatur menu command: {e}")


def is_admin_id(user_id):
    return user_id == ADMIN_ID


def is_allowed_id(user_id):
    return user_id == ADMIN_ID or str(user_id) in bot_config["allowed_users"]


def safe_delete(chat_id, message_id):
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass


def trigger_self_restart(reason="Bot berhasil dimulai ulang dan aktif kembali!"):
    """Menandai update terakhir agar tidak looping, lalu me-restart proses Python."""
    try:
        with open(RESTART_FLAG, "w", encoding="utf-8") as f:
            f.write(reason)
        if getattr(bot, "last_update_id", 0):
            bot.get_updates(offset=bot.last_update_id + 1, timeout=1)
    except Exception:
        pass
    time.sleep(1)
    os.execv(sys.executable, [sys.executable] + sys.argv)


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


def sanitize_yt_metadata(info, custom_title=None, use_template_desc=False):
    raw_title = custom_title if custom_title else (info.get("title") or "Video YouTube")
    title = raw_title.replace("<", "").replace(">", "").strip()
    if len(title) > 100:
        title = title[:97] + "..."

    if use_template_desc and bot_config.get("desc_template"):
        raw_desc = bot_config["desc_template"]
    else:
        raw_desc = info.get("description") or ""
    desc = raw_desc.replace("<", "").replace(">", "")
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


def build_download_markup(session, msg_id, show_back=True):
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
    if show_back:
        markup.row(
            InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}")
        )
    return markup


def build_upload_markup(session, msg_id):
    desc_label = "Template" if session.get("use_template_desc") else "Asli"
    cat_id = session.get("category_id", bot_config.get("default_category", "20"))
    cat_name = CAT_MAP.get(cat_id, "Gaming")

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("🌐 Publik", callback_data=f"up_now|public|{msg_id}"),
        InlineKeyboardButton("🔗 Unlisted", callback_data=f"up_now|unlisted|{msg_id}"),
        InlineKeyboardButton("🔒 Privat", callback_data=f"up_now|private|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("📅 Jadwalkan Tayang", callback_data=f"up_sched|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("✏️ Edit Judul", callback_data=f"edit_title|0|{msg_id}"),
        InlineKeyboardButton(f"📝 Deskripsi: {desc_label}", callback_data=f"toggle_desc|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton(f"🏷️ Kategori: {cat_name}", callback_data=f"cycle_cat|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}")
    )
    return markup


def get_upload_menu_text(session):
    active_title = session.get("custom_title") or session["title"]
    desc_mode = "Template Channel" if session.get("use_template_desc") else "Salin dari Video Asli"
    cat_id = session.get("category_id", bot_config.get("default_category", "20"))
    cat_name = CAT_MAP.get(cat_id, "Gaming")
    return (
        f"🚀 *Pengaturan Upload YouTube:*\n"
        f"• Judul: `{escape_md(active_title[:75])}`\n"
        f"• Deskripsi: `{desc_mode}`\n"
        f"• Kategori: `{cat_name}`\n\n"
        f"👇 Pilih visibilitas atau ubah pengaturan di bawah:"
    )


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


def run_in_queue(update_fn, task_fn):
    """Menjalankan tugas berat di thread terpisah dengan antrean maksimal MAX_CONCURRENT."""
    def wrapper():
        global active_tasks, queued_tasks
        with task_lock:
            queued_tasks += 1
            pos = queued_tasks
            curr_active = active_tasks

        if curr_active >= MAX_CONCURRENT:
            update_fn(f"⏳ Server sedang memproses {curr_active} tugas lain.\nAnda di antrean ke-{pos}, harap tunggu...")

        task_semaphore.acquire()
        with task_lock:
            queued_tasks = max(0, queued_tasks - 1)
            active_tasks += 1

        try:
            task_fn()
        finally:
            with task_lock:
                active_tasks = max(0, active_tasks - 1)
            task_semaphore.release()

    threading.Thread(target=wrapper, daemon=True).start()


def execute_youtube_upload(chat_id, bot_msg_id, is_photo, msg_id, privacy_status="private", publish_at_iso=None, jadwal_label=None):
    session = user_sessions.get(msg_id)
    if not session:
        bot.send_message(chat_id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link.")
        return

    url = session["url"]
    info = session["info"]
    title = session["title"]
    safe_title = clean_filename(title) or "youtube_upload"
    retry_markup = build_upload_markup(session, msg_id)

    def update_status(text, show_retry=False):
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, text, retry_markup if show_retry else None)

    def job():
        work_dir = f"dl_up_{chat_id}_{msg_id}_{int(time.time())}"
        os.makedirs(work_dir, exist_ok=True)
        try:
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

            thumb_path = download_thumbnail_16_9(info, session.get("thumb_url"), work_dir, "thumb.jpg")

            update_status(f"🚀 Menghubungkan ke YouTube API ({size_str})...")
            youtube = get_youtube_service()
            yt_title, yt_desc, yt_tags = sanitize_yt_metadata(
                info,
                custom_title=session.get("custom_title"),
                use_template_desc=session.get("use_template_desc", False),
            )
            cat_id = session.get("category_id", bot_config.get("default_category", "20"))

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
                    "categoryId": cat_id,
                },
                "status": status_body,
            }

            media = MediaFileUpload(video_path, mimetype="video/mp4", chunksize=2 * 1024 * 1024, resumable=True)
            request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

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

            thumb_note = ""
            if thumb_path and os.path.exists(thumb_path):
                update_status("🖼️ Memasang Thumbnail HD 16:9 ke video YouTube...")
                try:
                    youtube.thumbnails().set(
                        videoId=new_video_id,
                        media_body=MediaFileUpload(thumb_path, mimetype="image/jpeg"),
                    ).execute()
                    thumb_note = "🖼️ Thumbnail HD 16:9 terpasang"
                except Exception as te:
                    thumb_note = f"⚠️ Thumbnail gagal dipasang (`{str(te)[:80]}`)"
            else:
                thumb_note = "ℹ️ Thumbnail tidak tersedia"

            # Hapus kartu proses lama, kirim 1 laporan akhir bersih + bunyi notifikasi
            mode_info = f"📅 Jadwal: `{jadwal_label} {TZ_LABEL}`" if jadwal_label else f"👁️ Status: `{privacy_status.upper()}`"
            final_caption = (
                f"🎬 *{escape_md(yt_title)}*\n\n"
                f"✅ *Berhasil Diunggah ke YouTube!*\n"
                f"{mode_info}\n"
                f"🏷️ Kategori: `{CAT_MAP.get(cat_id, cat_id)}`\n"
                f"{thumb_note}"
            )
            done_markup = InlineKeyboardMarkup()
            done_markup.row(InlineKeyboardButton("🔗 Buka Video di YouTube", url=new_video_url))

            safe_delete(chat_id, bot_msg_id)
            if thumb_path and os.path.exists(thumb_path):
                with open(thumb_path, "rb") as photo_file:
                    bot.send_photo(
                        chat_id,
                        photo_file,
                        caption=final_caption,
                        parse_mode="Markdown",
                        reply_markup=done_markup,
                    )
            else:
                bot.send_message(
                    chat_id,
                    final_caption,
                    parse_mode="Markdown",
                    reply_markup=done_markup,
                )

        except Exception as e:
            update_status(f"❌ Gagal upload ke YouTube:\n`{strip_ansi(e)[:300]}`", show_retry=True)
        finally:
            if os.path.exists(work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)

    run_in_queue(update_status, job)


# ==================== COMMAND HANDLERS ====================

@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    uid = message.from_user.id
    if is_admin_id(uid):
        status_cookie = "✅ Aktif" if os.path.exists(COOKIES_FILE) else "⚠️ Belum ada"
        status_yt = "✅ Terhubung" if os.path.exists(TOKEN_FILE) else "⚠️ Belum login"
        teks = (
            "🤖 *YouTube Downloader & Auto-Uploader Bot (Admin)*\n\n"
            "• Kirim link YouTube untuk *Download* atau *Upload ke YouTube*.\n"
            "• Kirim file `cookies.txt` kapan saja untuk memperbarui sesi unduhan.\n\n"
            "*Perintah Admin:*\n"
            "• `/status` — Cek penyimpanan, antrean & info bot\n"
            "• `/jadwal` — Lihat daftar video terjadwal di YouTube\n"
            "• `/setdeskripsi` — Atur template deskripsi YouTube\n"
            "• `/listuser` | `/tambahuser <ID>` | `/hapususer <ID>`\n"
            "• `/update_bot` — Tarik kode terbaru GitHub & auto-restart\n"
            "• `/update_ytdlp` — Perbarui yt-dlp dari Telegram\n"
            "• `/restart` — Mulai ulang bot\n"
            "• `/bersihkan` — Hapus folder sementara | `/batal`\n\n"
            f"🍪 Cookies: {status_cookie} | 📺 YouTube API: {status_yt}"
        )
        bot.reply_to(message, teks, parse_mode="Markdown")
        return

    if is_allowed_id(uid):
        teks = (
            "🤖 *YouTube Downloader Bot*\n\n"
            "Kirim link YouTube ke chat ini untuk mengunduh Video (hingga 1080p+), Audio MP3, Thumbnail HD 16:9, atau Metadata teks."
        )
        bot.reply_to(message, teks, parse_mode="Markdown")
        return

    full_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip() or "Tanpa Nama"
    username = f"@{message.from_user.username}" if message.from_user.username else "-"
    pending_requests[str(uid)] = {"name": full_name, "username": username}

    bot.reply_to(
        message,
        "👋 Halo! Bot ini bersifat privat.\nPermintaan akses *Downloader* Anda sudah dikirim ke Admin. Mohon tunggu persetujuan.",
        parse_mode="Markdown",
    )

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("✅ Izinkan (Downloader)", callback_data=f"acc_user|{uid}|0"),
        InlineKeyboardButton("❌ Tolak", callback_data=f"rej_user|{uid}|0"),
    )
    bot.send_message(
        ADMIN_ID,
        f"🔔 *Permintaan Akses Baru*\n\n"
        f"👤 Nama: {escape_md(full_name)}\n"
        f"🔗 Username: {escape_md(username)}\n"
        f"🆔 ID: `{uid}`\n\n"
        f"Izinkan pengguna ini memakai fitur *Downloader*?",
        parse_mode="Markdown",
        reply_markup=markup,
    )


@bot.message_handler(commands=["status"])
def cmd_status(message):
    if not is_admin_id(message.from_user.id):
        return
    usage = shutil.disk_usage(".")
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    used_pct = (usage.used / usage.total) * 100
    tmpl_status = "✅ Terpasang" if bot_config.get("desc_template") else "⚪ Kosong"
    cat_name = CAT_MAP.get(bot_config.get("default_category", "20"), "Gaming")

    teks = (
        "📊 *Status Server Bot (Redfinger)*\n\n"
        f"💾 Penyimpanan: `{free_gb:.2f} GB` tersisa dari `{total_gb:.2f} GB` ({used_pct:.1f}% terpakai)\n"
        f"⚙️ Proses Aktif: `{active_tasks}/{MAX_CONCURRENT}` | ⏳ Antrean: `{queued_tasks}`\n"
        f"👥 Teman Diizinkan: `{len(bot_config['allowed_users'])}` orang\n"
        f"🍪 Cookies: `{'Aktif' if os.path.exists(COOKIES_FILE) else 'Belum ada'}`\n"
        f"📺 YouTube API: `{'Terhubung' if os.path.exists(TOKEN_FILE) else 'Belum login'}`\n"
        f"📝 Template Deskripsi: {tmpl_status}\n"
        f"🏷️ Kategori Bawaan: `{cat_name}`"
    )
    bot.reply_to(message, teks, parse_mode="Markdown")


@bot.message_handler(commands=["jadwal"])
def cmd_jadwal(message):
    if not is_admin_id(message.from_user.id):
        return
    status_msg = bot.reply_to(message, "📅 Mengambil daftar video terjadwal dari YouTube...")

    def fetcher():
        try:
            youtube = get_youtube_service()
            ch_res = youtube.channels().list(part="contentDetails", mine=True).execute()
            items = ch_res.get("items", [])
            if not items:
                bot.edit_message_text("⚠️ Channel YouTube tidak ditemukan.", message.chat.id, status_msg.message_id)
                return

            uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
            pl_res = youtube.playlistItems().list(
                part="contentDetails",
                playlistId=uploads_id,
                maxResults=30,
            ).execute()

            video_ids = [it["contentDetails"]["videoId"] for it in pl_res.get("items", [])]
            if not video_ids:
                bot.edit_message_text("📅 Belum ada video di channel Anda.", message.chat.id, status_msg.message_id)
                return

            vid_res = youtube.videos().list(
                part="snippet,status",
                id=",".join(video_ids),
            ).execute()

            tz = timezone(timedelta(hours=TZ_OFFSET))
            now_utc = datetime.now(timezone.utc)
            scheduled = []

            for v in vid_res.get("items", []):
                pub_at = v.get("status", {}).get("publishAt")
                if not pub_at:
                    continue
                dt_utc = datetime.fromisoformat(pub_at.replace("Z", "+00:00"))
                if dt_utc > now_utc:
                    dt_local = dt_utc.astimezone(tz)
                    scheduled.append((dt_local, v["snippet"]["title"], v["id"]))

            if not scheduled:
                bot.edit_message_text(
                    "📅 Tidak ada video yang sedang terjadwal tayang di channel Anda.",
                    message.chat.id,
                    status_msg.message_id,
                )
                return

            scheduled.sort(key=lambda x: x[0])
            lines = [f"📅 *Daftar Video Terjadwal ({len(scheduled)} video):*\n"]
            for idx, (dt_local, vtitle, vid) in enumerate(scheduled, 1):
                tgl_str = dt_local.strftime("%d-%m-%Y %H:%M")
                lines.append(
                    f"{idx}. *{escape_md(vtitle[:60])}*\n"
                    f"   🕒 `{tgl_str} {TZ_LABEL}` | [Buka](https://youtu.be/{vid})"
                )

            bot.edit_message_text(
                "\n".join(lines),
                message.chat.id,
                status_msg.message_id,
                parse_mode="Markdown",
                disable_web_page_preview=True,
            )
        except Exception as e:
            bot.edit_message_text(
                f"❌ Gagal mengambil jadwal:\n`{escape_md(str(e)[:300])}`",
                message.chat.id,
                status_msg.message_id,
                parse_mode="Markdown",
            )

    threading.Thread(target=fetcher, daemon=True).start()


@bot.message_handler(commands=["update_bot"])
def cmd_update_bot(message):
    if not is_admin_id(message.from_user.id):
        return
    force = "paksa" in message.text.lower()
    if active_tasks > 0 and not force:
        bot.reply_to(
            message,
            f"⚠️ Masih ada `{active_tasks}` proses download/upload aktif.\n"
            f"Tunggu selesai, atau ketik `/update_bot paksa` untuk tetap memperbarui.",
            parse_mode="Markdown",
        )
        return

    status_msg = bot.reply_to(message, "⏳ Menarik kode terbaru dari GitHub...")

    def updater():
        try:
            r1 = subprocess.run(["git", "fetch", "origin"], capture_output=True, text=True, timeout=60)
            if r1.returncode != 0:
                raise RuntimeError(r1.stderr or r1.stdout or "git fetch gagal")

            r2 = subprocess.run(["git", "reset", "--hard", "origin/main"], capture_output=True, text=True, timeout=60)
            if r2.returncode != 0:
                raise RuntimeError(r2.stderr or r2.stdout or "git reset gagal")

            r3 = subprocess.run(["git", "log", "-1", "--pretty=format:%h - %s"], capture_output=True, text=True, timeout=15)
            commit_info = r3.stdout.strip() or "Versi terbaru"

            bot.edit_message_text(
                f"✅ *Kode diperbarui dari GitHub!*\n"
                f"🔖 Commit: `{escape_md(commit_info)}`\n\n"
                f"🔄 Memulai ulang bot sekarang...",
                message.chat.id,
                status_msg.message_id,
                parse_mode="Markdown",
            )
            trigger_self_restart(f"✅ Bot berhasil diperbarui (`{commit_info}`) dan aktif kembali!")
        except Exception as e:
            bot.edit_message_text(
                f"❌ Gagal update dari GitHub:\n`{escape_md(str(e)[:300])}`",
                message.chat.id,
                status_msg.message_id,
                parse_mode="Markdown",
            )

    threading.Thread(target=updater, daemon=True).start()


@bot.message_handler(commands=["restart"])
def cmd_restart(message):
    if not is_admin_id(message.from_user.id):
        return
    force = "paksa" in message.text.lower()
    if active_tasks > 0 and not force:
        bot.reply_to(
            message,
            f"⚠️ Masih ada `{active_tasks}` proses aktif.\n"
            f"Tunggu selesai, atau ketik `/restart paksa` untuk tetap restart.",
            parse_mode="Markdown",
        )
        return

    bot.reply_to(message, "🔄 Memulai ulang bot, mohon tunggu beberapa detik...")
    threading.Thread(
        target=trigger_self_restart,
        args=("✅ Bot berhasil dimulai ulang dan aktif kembali!",),
        daemon=True,
    ).start()


@bot.message_handler(commands=["listuser"])
def cmd_listuser(message):
    if not is_admin_id(message.from_user.id):
        return
    users = bot_config["allowed_users"]
    if not users:
        bot.reply_to(message, "👥 Belum ada teman yang diizinkan.")
        return
    lines = ["👥 *Daftar Teman (Akses Downloader):*\n"]
    for uid, info in users.items():
        name = escape_md(info.get("name", "User"))
        uname = escape_md(info.get("username", "-"))
        lines.append(f"• {name} ({uname}) — `{uid}`")
    lines.append("\nHapus akses dengan `/hapususer <ID>`")
    bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")


@bot.message_handler(commands=["tambahuser"])
def cmd_adduser(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(message, "Gunakan format: `/tambahuser 123456789`", parse_mode="Markdown")
        return
    uid = parts[1]
    bot_config["allowed_users"][uid] = {"name": "Manual", "username": "-"}
    save_config(bot_config)
    bot.reply_to(message, f"✅ ID `{uid}` berhasil ditambahkan ke akses Downloader.", parse_mode="Markdown")


@bot.message_handler(commands=["hapususer"])
def cmd_deluser(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "Gunakan format: `/hapususer 123456789`", parse_mode="Markdown")
        return
    uid = parts[1]
    if uid in bot_config["allowed_users"]:
        bot_config["allowed_users"].pop(uid)
        save_config(bot_config)
        bot.reply_to(message, f"🗑️ Akses ID `{uid}` berhasil dicabut.", parse_mode="Markdown")
    else:
        bot.reply_to(message, f"⚠️ ID `{uid}` tidak ditemukan di daftar.", parse_mode="Markdown")


@bot.message_handler(commands=["setdeskripsi"])
def cmd_setdesc(message):
    if not is_admin_id(message.from_user.id):
        return
    chat_id = message.chat.id
    parts = message.text.split(maxsplit=1)

    if len(parts) == 2 and parts[1].strip().lower() == "hapus":
        bot_config["desc_template"] = ""
        save_config(bot_config)
        bot.reply_to(message, "🗑️ Template deskripsi berhasil dihapus.")
        return

    if len(parts) == 2:
        bot_config["desc_template"] = parts[1].strip()
        save_config(bot_config)
        bot.reply_to(message, "✅ Template deskripsi berhasil disimpan!")
        return

    old_state = pending_input.pop(chat_id, None)
    if old_state:
        safe_delete(chat_id, old_state.get("prompt_msg_id"))

    current = bot_config.get("desc_template")
    preview = f"\n\n*Template saat ini:*\n`{escape_md(current[:300])}`" if current else "\n\n_(Belum ada template tersimpan)_"
    sent = bot.reply_to(
        message,
        f"📝 *Atur Template Deskripsi YouTube*{preview}\n\n"
        f"Kirim teks deskripsi baru di pesan berikutnya.\n"
        f"Ketik `/setdeskripsi hapus` untuk menghapus, atau `/batal` untuk membatalkan.",
        parse_mode="Markdown",
    )
    pending_input[chat_id] = {"type": "set_desc", "prompt_msg_id": sent.message_id}


@bot.message_handler(commands=["update_ytdlp"])
def cmd_update_ytdlp(message):
    if not is_admin_id(message.from_user.id):
        return
    status_msg = bot.reply_to(message, "⏳ Memperbarui `yt-dlp` dan komponen terbaru...", parse_mode="Markdown")

    def updater():
        try:
            res = subprocess.run(
                ["pip", "install", "-U", "yt-dlp", "yt-dlp-ejs"],
                capture_output=True,
                text=True,
                timeout=180,
            )
            out = (res.stdout or res.stderr or "").strip()
            last_lines = "\n".join(out.splitlines()[-6:])
            if res.returncode == 0:
                bot.edit_message_text(
                    f"✅ *Pembaruan yt-dlp selesai!*\n\n`{escape_md(last_lines[:600])}`\n\n"
                    f"💡 Ketik `/restart` agar versi terbaru langsung aktif.",
                    message.chat.id,
                    status_msg.message_id,
                    parse_mode="Markdown",
                )
            else:
                bot.edit_message_text(
                    f"❌ Gagal update yt-dlp:\n`{escape_md(last_lines[:600])}`",
                    message.chat.id,
                    status_msg.message_id,
                    parse_mode="Markdown",
                )
        except Exception as e:
            bot.edit_message_text(
                f"❌ Error saat update:\n`{escape_md(str(e)[:300])}`",
                message.chat.id,
                status_msg.message_id,
                parse_mode="Markdown",
            )

    threading.Thread(target=updater, daemon=True).start()


@bot.message_handler(commands=["bersihkan"])
def cmd_clean(message):
    if not is_admin_id(message.from_user.id):
        return
    deleted = 0
    for item in os.listdir("."):
        if item.startswith("dl_"):
            shutil.rmtree(item, ignore_errors=True)
            deleted += 1
    user_sessions.clear()
    pending_input.clear()
    bot.reply_to(message, f"🧹 Pembersihan selesai. {deleted} folder sementara dihapus.")


@bot.message_handler(commands=["batal"])
def cmd_cancel(message):
    if not is_admin_id(message.from_user.id):
        return
    chat_id = message.chat.id
    if chat_id in pending_input:
        state = pending_input.pop(chat_id, None)
        if state:
            safe_delete(chat_id, state.get("prompt_msg_id"))
        bot.reply_to(message, "❌ Input dibatalkan.")
    else:
        bot.reply_to(message, "ℹ️ Tidak ada proses input yang aktif.")


@bot.message_handler(content_types=["document"])
def handle_cookies_upload(message):
    if not is_admin_id(message.from_user.id):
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


# ==================== LINK & INPUT HANDLERS ====================

@bot.message_handler(func=lambda m: m.text and ("youtube.com/" in m.text or "youtu.be/" in m.text))
def handle_youtube_link(message):
    uid = message.from_user.id
    if not is_allowed_id(uid):
        return

    chat_id = message.chat.id
    old_state = pending_input.pop(chat_id, None)
    if old_state:
        safe_delete(chat_id, old_state.get("prompt_msg_id"))

    url = message.text.strip()
    msg_id = str(message.message_id)
    is_admin = is_admin_id(uid)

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

        session_data = {
            "url": url,
            "info": info,
            "title": title,
            "custom_title": None,
            "use_template_desc": bool(bot_config.get("desc_template")),
            "category_id": bot_config.get("default_category", "20"),
            "thumb_url": thumb_url,
            "res_map": res_map,
            "use_cookies": used_cookies,
            "owner_id": uid,
        }
        user_sessions[msg_id] = session_data

        if is_admin:
            markup = build_main_markup(msg_id)
            caption_text = f"🎬 *{escape_md(title)}*\n\n👇 Pilih tindakan yang diinginkan:"
        else:
            markup = build_download_markup(session_data, msg_id, show_back=False)
            caption_text = f"🎬 *{escape_md(title)}*\n\n📥 Silakan pilih format unduhan di bawah ini:"

        safe_delete(chat_id, status_msg.message_id)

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


@bot.message_handler(func=lambda m: m.chat.id in pending_input and m.text and not m.text.startswith("/"))
def handle_pending_input(message):
    if not is_admin_id(message.from_user.id):
        return

    chat_id = message.chat.id
    state = pending_input.get(chat_id)
    text = message.text.strip()

    if state["type"] == "set_desc":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        bot_config["desc_template"] = text
        save_config(bot_config)
        bot.reply_to(message, "✅ Template deskripsi berhasil disimpan! Otomatis aktif di menu Upload.")
        return

    if state["type"] == "edit_title":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        if not session:
            bot.reply_to(message, "⚠️ Sesi video sudah kedaluwarsa.")
            return
        session["custom_title"] = text[:100]
        edit_bot_message(
            chat_id,
            state["bot_msg_id"],
            state["is_photo"],
            session["title"],
            get_upload_menu_text(session),
            build_upload_markup(session, msg_id),
        )
        return

    if state["type"] == "schedule":
        try:
            dt_local = datetime.strptime(text, "%d-%m-%Y %H:%M")
        except ValueError:
            bot.reply_to(
                message,
                "❌ Format waktu salah.\nGunakan format `DD-MM-YYYY HH:MM`\nContoh: `29-11-2026 19:00`\nAtau ketik `/batal`.",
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

        sched_data = pending_input.pop(chat_id)
        safe_delete(chat_id, sched_data.get("prompt_msg_id"))
        publish_at_iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

        execute_youtube_upload(
            chat_id=chat_id,
            bot_msg_id=sched_data["bot_msg_id"],
            is_photo=sched_data["is_photo"],
            msg_id=sched_data["msg_id"],
            privacy_status="private",
            publish_at_iso=publish_at_iso,
            jadwal_label=text,
        )


# ==================== CALLBACK HANDLER ====================

@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    uid = call.from_user.id
    action, param, msg_id = call.data.split("|")
    chat_id = call.message.chat.id
    bot_msg_id = call.message.message_id
    is_photo = call.message.content_type == "photo"

    if action in ("acc_user", "rej_user"):
        if not is_admin_id(uid):
            return
        target_uid = param
        req_info = pending_requests.pop(target_uid, {"name": "Teman", "username": "-"})
        if action == "acc_user":
            bot_config["allowed_users"][target_uid] = req_info
            save_config(bot_config)
            bot.answer_callback_query(call.id, "✅ Pengguna diizinkan!")
            bot.edit_message_text(
                f"✅ *{escape_md(req_info['name'])}* (`{target_uid}`) telah *DIIZINKAN* mengakses Downloader.",
                chat_id,
                bot_msg_id,
                parse_mode="Markdown",
            )
            try:
                bot.send_message(
                    int(target_uid),
                    "🎉 Akses Anda telah disetujui oleh Admin!\nSilakan kirim link YouTube untuk mulai mengunduh.",
                )
            except Exception:
                pass
        else:
            bot.answer_callback_query(call.id, "❌ Permintaan ditolak.")
            bot.edit_message_text(
                f"❌ Permintaan dari *{escape_md(req_info['name'])}* (`{target_uid}`) telah *DITOLAK*.",
                chat_id,
                bot_msg_id,
                parse_mode="Markdown",
            )
        return

    if not is_allowed_id(uid):
        bot.answer_callback_query(call.id, "⛔ Anda tidak memiliki akses.")
        return

    session = user_sessions.get(msg_id)
    if not session:
        bot.answer_callback_query(call.id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link.")
        return

    title = session["title"]
    is_admin = is_admin_id(uid)

    admin_actions = {"menu_main", "menu_up", "up_now", "up_sched", "edit_title", "toggle_desc", "cycle_cat"}
    if action in admin_actions and not is_admin:
        bot.answer_callback_query(call.id, "⛔ Fitur ini khusus Admin.")
        return

    if action == "menu_main":
        bot.answer_callback_query(call.id, "⬅️ Kembali ke menu utama")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "👇 Pilih tindakan yang diinginkan:", build_main_markup(msg_id))
        return

    if action == "menu_dl":
        bot.answer_callback_query(call.id, "📥 Membuka menu Download")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "📥 Silakan pilih format unduhan di bawah ini:", build_download_markup(session, msg_id, show_back=is_admin))
        return

    if action == "menu_up":
        bot.answer_callback_query(call.id, "🚀 Membuka menu Upload YouTube")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "toggle_desc":
        if not session.get("use_template_desc") and not bot_config.get("desc_template"):
            bot.answer_callback_query(call.id, "⚠️ Template kosong! Atur dulu pakai /setdeskripsi", show_alert=True)
            return
        session["use_template_desc"] = not session.get("use_template_desc", False)
        mode_lbl = "Template" if session["use_template_desc"] else "Asli"
        bot.answer_callback_query(call.id, f"📝 Deskripsi: {mode_lbl}")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "cycle_cat":
        curr = session.get("category_id", "20")
        ids = [c[0] for c in CATEGORIES]
        next_id = ids[(ids.index(curr) + 1) % len(ids)] if curr in ids else "20"
        session["category_id"] = next_id
        bot_config["default_category"] = next_id
        save_config(bot_config)
        bot.answer_callback_query(call.id, f"🏷️ Kategori: {CAT_MAP[next_id]}")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "edit_title":
        bot.answer_callback_query(call.id, "✏️ Ketik judul baru di chat")
        old_state = pending_input.pop(chat_id, None)
        if old_state:
            safe_delete(chat_id, old_state.get("prompt_msg_id"))
        sent = bot.send_message(
            chat_id,
            "✏️ *Edit Judul Upload*\n\nKetik judul baru untuk video ini (maks. 100 karakter).\nKetik `/batal` untuk membatalkan.",
            parse_mode="Markdown",
        )
        pending_input[chat_id] = {
            "type": "edit_title",
            "msg_id": msg_id,
            "bot_msg_id": bot_msg_id,
            "is_photo": is_photo,
            "prompt_msg_id": sent.message_id,
        }
        return

    if action == "up_now":
        bot.answer_callback_query(call.id, "🚀 Memulai proses Auto-Upload...")
        execute_youtube_upload(chat_id, bot_msg_id, is_photo, msg_id, privacy_status=param)
        return

    if action == "up_sched":
        bot.answer_callback_query(call.id, "📅 Ketik tanggal & jam tayang di chat")
        old_state = pending_input.pop(chat_id, None)
        if old_state:
            safe_delete(chat_id, old_state.get("prompt_msg_id"))
        sent = bot.send_message(
            chat_id,
            f"📅 *Jadwalkan Tayang YouTube*\n\n"
            f"Ketik tanggal dan jam tayang ({TZ_LABEL}) dengan format:\n"
            f"`DD-MM-YYYY HH:MM`\n\n"
            f"Contoh: `29-11-2026 19:30`\n"
            f"Ketik `/batal` untuk membatalkan.",
            parse_mode="Markdown",
        )
        pending_input[chat_id] = {
            "type": "schedule",
            "msg_id": msg_id,
            "bot_msg_id": bot_msg_id,
            "is_photo": is_photo,
            "prompt_msg_id": sent.message_id,
        }
        return

    # Mode Download (Admin & Teman)
    url = session["url"]
    info = session["info"]
    safe_title = clean_filename(title) or "youtube_media"
    current_markup = build_download_markup(session, msg_id, show_back=is_admin)

    def update_status(text):
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, text, current_markup)

    bot.answer_callback_query(call.id, "📥 Memproses permintaan...")

    def download_job():
        work_dir = f"dl_{chat_id}_{msg_id}_{int(time.time())}"
        os.makedirs(work_dir, exist_ok=True)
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

    if action in ("txt", "thm"):
        threading.Thread(target=download_job, daemon=True).start()
    else:
        run_in_queue(update_status, download_job)


# ==================== STARTUP ====================

setup_bot_commands()

if os.path.exists(RESTART_FLAG):
    try:
        with open(RESTART_FLAG, "r", encoding="utf-8") as f:
            msg = f.read().strip() or "✅ Bot aktif kembali!"
        os.remove(RESTART_FLAG)
        bot.send_message(ADMIN_ID, msg, parse_mode="Markdown")
    except Exception:
        pass

print("🚀 Bot YouTube Downloader & Auto-Uploader aktif...")
bot.infinity_polling(timeout=60, long_polling_timeout=60)
