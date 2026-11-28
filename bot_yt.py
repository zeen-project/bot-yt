import os
import re
import sys
import json
import time
import uuid
import shutil
import subprocess
import threading
import requests
from urllib.parse import urlparse, parse_qs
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
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

load_dotenv()

# ==============================================================================
# KONFIGURASI UTAMA (MEMBACA .env & LOCAL BOT API 2 GB)
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIES_FILE = os.path.join(BASE_DIR, "cookies.txt")
CLIENT_SECRET_FILE = os.path.join(BASE_DIR, "client_secret.json")
LEGACY_TOKEN_FILE = os.path.join(BASE_DIR, "token.json")
CONFIG_FILE = os.path.join(BASE_DIR, "bot_config.json")
CHANNELS_DB = os.path.join(BASE_DIR, "channels.json")
PENDING_COMMENTS_FILE = os.path.join(BASE_DIR, "pending_comments.json")
TOKENS_DIR = os.path.join(BASE_DIR, "tokens")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")

for _d in (TOKENS_DIR, ASSETS_DIR):
    os.makedirs(_d, exist_ok=True)

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

# Zona waktu jadwal tayang (7 = WIB, 8 = WITA, 9 = WIT)
TZ_OFFSET = 8
TZ_LABEL = "WITA"
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET))

# Maksimal proses berat berjalan bersamaan di Redfinger
MAX_CONCURRENT = 2

CATEGORIES = [
    ("20", "Gaming"),
    ("24", "Hiburan"),
    ("22", "Blog & Orang"),
    ("10", "Musik"),
    ("27", "Edukasi"),
]
CAT_MAP = dict(CATEGORIES)

EDIT_MODES = [
    ("raw", "⚡ Polos (Tanpa Edit)"),
    ("full", "🎬 Full Edit (Intro+Overlay+Outro)"),
    ("overlay", "🖼 Overlay Saja"),
]
EDIT_MODE_MAP = dict(EDIT_MODES)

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
preview_jobs = {}
local_queue = {}

config_lock = threading.Lock()
channels_lock = threading.Lock()
comments_lock = threading.Lock()
task_lock = threading.Lock()
task_semaphore = threading.Semaphore(MAX_CONCURRENT)
active_tasks = 0
queued_tasks = 0


# ==============================================================================
# KONFIGURASI, DATABASE CHANNEL, ANTREAN KOMENTAR & MULTI-CHANNEL OAUTH
# ==============================================================================
def load_config():
    default_cfg = {
        "allowed_users": {},
        "desc_template": "",
        "comment_template": "",
        "default_category": "20",
        "default_channel": "",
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


def load_channels():
    if not os.path.exists(CHANNELS_DB):
        return {}
    try:
        with open(CHANNELS_DB, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_channels(data):
    with channels_lock:
        with open(CHANNELS_DB, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)


def load_pending_comments():
    with comments_lock:
        if not os.path.exists(PENDING_COMMENTS_FILE):
            return []
        try:
            with open(PENDING_COMMENTS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except Exception:
            return []


def save_pending_comments(items):
    with comments_lock:
        with open(PENDING_COMMENTS_FILE, "w", encoding="utf-8") as f:
            json.dump(items, f, indent=2, ensure_ascii=False)


def add_pending_comment(channel_id, video_id, comment_text, publish_at_iso, chat_id, title=""):
    dt_pub = datetime.fromisoformat(publish_at_iso.replace("Z", "+00:00"))
    # Tambah jeda 60 detik agar status YouTube sudah benar-benar berubah ke Publik
    next_try = (dt_pub + timedelta(seconds=60)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = load_pending_comments()
    items.append({
        "id": uuid.uuid4().hex[:8],
        "channel_id": channel_id,
        "video_id": video_id,
        "comment_text": comment_text,
        "publish_at_iso": publish_at_iso,
        "next_try_iso": next_try,
        "chat_id": chat_id,
        "title": title or video_id,
        "retries": 0,
    })
    save_pending_comments(items)


def get_channel_assets_dir(channel_id):
    path = os.path.join(ASSETS_DIR, channel_id)
    os.makedirs(path, exist_ok=True)
    return path


def format_channel_label(ch):
    handle = ch.get("handle", "")
    if handle:
        if not handle.startswith("@"):
            handle = f"@{handle}"
        return f"{ch['title']} ({handle})"
    return ch.get("title", "Channel")


def fetch_channel_metadata_from_creds(creds):
    yt = build("youtube", "v3", credentials=creds)
    resp = yt.channels().list(part="snippet,contentDetails", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        raise ValueError("Akun Google ini tidak memiliki channel YouTube aktif.")
    item = items[0]
    snippet = item.get("snippet", {})
    uploads_pl = (
        item.get("contentDetails", {})
        .get("relatedPlaylists", {})
        .get("uploads", "")
    )
    return {
        "id": item["id"],
        "title": snippet.get("title", "Tanpa Nama"),
        "handle": snippet.get("customUrl", ""),
        "uploads_playlist": uploads_pl,
    }


def get_youtube_service(channel_id=None):
    channels = load_channels()
    if not channel_id:
        channel_id = bot_config.get("default_channel") or (next(iter(channels.keys()), None))
    if not channel_id:
        raise FileNotFoundError("Belum ada channel terhubung. Gunakan /addchannel.")

    token_path = os.path.join(TOKENS_DIR, f"{channel_id}.json")
    if not os.path.exists(token_path):
        raise FileNotFoundError(f"Token channel {channel_id} tidak ditemukan.")

    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def migrate_legacy_token():
    """Otomatis memindahkan token.json lama ke sistem multi-channel."""
    if not os.path.exists(LEGACY_TOKEN_FILE):
        return
    try:
        creds = Credentials.from_authorized_user_file(LEGACY_TOKEN_FILE, SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        meta = fetch_channel_metadata_from_creds(creds)
        cid = meta["id"]
        with open(os.path.join(TOKENS_DIR, f"{cid}.json"), "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        channels = load_channels()
        channels[cid] = meta
        save_channels(channels)
        get_channel_assets_dir(cid)
        if not bot_config.get("default_channel"):
            bot_config["default_channel"] = cid
            save_config(bot_config)
        shutil.move(LEGACY_TOKEN_FILE, LEGACY_TOKEN_FILE + ".bak")
        print(f"✅ Migrasi token lama berhasil: {format_channel_label(meta)}")
    except Exception as e:
        print(f"⚠️ Gagal migrasi token.json lama: {e}")


bot_config = load_config()
migrate_legacy_token()


# ==============================================================================
# UTILITAS UMUM & LOCAL BOT API FILE HELPER
# ==============================================================================
def setup_bot_commands():
    try:
        user_cmds = [
            BotCommand("start", "Mulai bot & lihat panduan"),
            BotCommand("help", "Bantuan penggunaan"),
        ]
        admin_cmds = [
            BotCommand("start", "Mulai bot & lihat panduan"),
            BotCommand("channel", "Kelola multi-channel YouTube"),
            BotCommand("addchannel", "Tambah channel via Browser HP"),
            BotCommand("aset", "Kelola Intro, Outro & Overlay PNG"),
            BotCommand("podcast", "Kelola & buat Podcast YouTube"),
            BotCommand("jadwal", "Cek jadwal tayang, antrean & komen tertahan"),
            BotCommand("komen", "Kirim komentar ke video YouTube"),
            BotCommand("setkomen", "Atur template komentar otomatis"),
            BotCommand("status", "Cek memori Redfinger & antrean"),
            BotCommand("setdeskripsi", "Atur template deskripsi YouTube"),
            BotCommand("listuser", "Daftar teman yang diizinkan"),
            BotCommand("tambahuser", "Tambah akses teman lewat ID"),
            BotCommand("hapususer", "Cabut akses teman"),
            BotCommand("update_bot", "Tarik kode terbaru dari GitHub & restart"),
            BotCommand("update_ytdlp", "Perbarui yt-dlp dari Telegram"),
            BotCommand("restart", "Mulai ulang bot"),
            BotCommand("reset", "Reset sesi & bersihkan file sementara"),
            BotCommand("bersihkan", "Hapus folder sisa download"),
            BotCommand("batal", "Batalkan proses input aktif"),
        ]
        bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
        bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(ADMIN_ID))
    except Exception:
        pass


def restart_bot_process():
    def _do_restart():
        time.sleep(0.8)
        try:
            bot.stop_polling()
        except Exception:
            pass
        time.sleep(1.2)
        try:
            last_id = getattr(bot, "last_update_id", 0)
            if last_id:
                bot.get_updates(offset=last_id + 1, timeout=1)
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])

    threading.Thread(target=_do_restart, daemon=True).start()


def download_tg_file(file_id, dest_path):
    """Mendukung copy lokal instan hingga 2 GB via Local Bot API Server."""
    file_info = bot.get_file(file_id)
    if file_info.file_path and os.path.exists(file_info.file_path):
        shutil.copy(file_info.file_path, dest_path)
    else:
        downloaded = bot.download_file(file_info.file_path)
        with open(dest_path, "wb") as f:
            f.write(downloaded)
    return dest_path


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
    return f"{bytes_per_sec / 1024:.0f} KB/s"


def format_eta(seconds):
    if seconds is None or seconds < 0:
        return "--:--"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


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


# ==============================================================================
# PARSER SEO.TXT & SANITASI METADATA
# ==============================================================================
def parse_seo_text(raw_text, extra_tags=None):
    text = raw_text.replace("\r\n", "\n").strip()
    lines = [ln for ln in text.split("\n") if not re.match(r"^\s*={5,}\s*$", ln)]
    cleaned = "\n".join(lines)

    title, desc, tags_raw = "", "", ""
    m_title = re.search(
        r"JUDUL\s*:\s*(.*?)(?=\n\s*DESKRIPSI\s*:|\n\s*TAG|\Z)",
        cleaned, flags=re.IGNORECASE | re.DOTALL,
    )
    m_desc = re.search(
        r"DESKRIPSI\s*:\s*(.*?)(?=\n\s*TAG(?:\s*/\s*KEYWORDS|\s*S)?\s*:|\Z)",
        cleaned, flags=re.IGNORECASE | re.DOTALL,
    )
    m_tags = re.search(
        r"TAG(?:\s*/\s*KEYWORDS|\s*S)?\s*:\s*(.*)\Z",
        cleaned, flags=re.IGNORECASE | re.DOTALL,
    )

    if m_title:
        title = " ".join(m_title.group(1).strip().splitlines()).strip()
    if m_desc:
        desc = m_desc.group(1).strip()
    if m_tags:
        tags_raw = m_tags.group(1).strip()

    title = title.replace("<", "").replace(">", "").strip()
    if len(title) > 100:
        title = title[:97].rstrip() + "..."
    desc = desc.replace("<", "").replace(">", "")
    if len(desc) > 5000:
        desc = desc[:4995].rstrip()

    raw_tag_list = [t.strip() for t in re.split(r"[,\n]+", tags_raw) if t.strip()]
    if extra_tags:
        for et in extra_tags:
            if et.lower() not in [t.lower() for t in raw_tag_list]:
                raw_tag_list.append(et)

    final_tags = []
    total_len = 0
    for tag in raw_tag_list:
        tc = tag.replace("<", "").replace(">", "").strip()
        if not tc:
            continue
        add_len = len(tc) + (2 if " " in tc else 0) + 1
        if total_len + add_len <= 470:
            final_tags.append(tc)
            total_len += add_len
        else:
            break

    return {
        "title": title or "Video Tanpa Judul",
        "description": desc,
        "tags": final_tags,
    }


def sanitize_yt_metadata(session):
    extra_tags = ["Higgs Games Island", "Higgs Domino"] if session.get("game_preset") == "hgi" else []

    if session.get("seo_data"):
        seo = session["seo_data"]
        title = session.get("custom_title") or seo["title"]
        desc = seo["description"]
        tags = list(seo["tags"])
        for et in extra_tags:
            if et.lower() not in [t.lower() for t in tags]:
                tags.append(et)
        return title[:100], desc[:5000], tags

    info = session.get("info") or {}
    raw_title = session.get("custom_title") or session.get("title") or info.get("title") or "Video YouTube"
    title = raw_title.replace("<", "").replace(">", "").strip()
    if len(title) > 100:
        title = title[:97] + "..."

    if session.get("use_template_desc") and bot_config.get("desc_template"):
        raw_desc = bot_config["desc_template"]
    else:
        raw_desc = info.get("description") or ""
    desc = raw_desc.replace("<", "").replace(">", "")
    if len(desc) > 5000:
        desc = desc[:4997] + "..."

    raw_tags = list(info.get("tags") or []) + extra_tags
    clean_tags = []
    seen = set()
    total_len = 0
    for tag in raw_tags:
        t = str(tag).replace("<", "").replace(">", "").strip()
        if not t or t.lower() in seen:
            continue
        seen.add(t.lower())
        if total_len + len(t) + 3 > 460:
            break
        clean_tags.append(t)
        total_len += len(t) + 3

    return title, desc, clean_tags


# ==============================================================================
# ENGINE FFMPEG (AUTO-EDIT 16:9 ULTRAFAST, PREVIEW 1 FRAME, CROP 1:1 & 16:9)
# ==============================================================================
def run_cmd(cmd):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr[-600:] or "FFmpeg error")
    return proc.stdout


def get_media_info(file_path):
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration:stream=codec_type",
        "-of", "json", file_path,
    ])
    info = json.loads(out)
    dur = float(info.get("format", {}).get("duration", 0.0))
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    return dur, has_audio


def process_video_ffmpeg(main_path, out_path, mode, assets_dir):
    """
    Menggabungkan Intro -> Video Utama (+ Overlay PNG) -> Outro (1280x720 30fps Stereo 44.1kHz).
    Audio intro/outro dibatasi 70% + fade-in/out. Preset ultrafast untuk Redfinger.
    Return: timestamp detik tengah video utama untuk 1 frame preview.
    """
    main_dur, main_has_audio = get_media_info(main_path)

    if mode == "raw":
        shutil.copy2(main_path, out_path)
        return max(1.0, main_dur / 2.0)

    intro_path = os.path.join(assets_dir, "intro.mp4")
    outro_path = os.path.join(assets_dir, "outro.mp4")
    overlay_path = os.path.join(assets_dir, "overlay.png")

    use_intro = mode == "full" and os.path.exists(intro_path)
    use_outro = mode == "full" and os.path.exists(outro_path)
    use_overlay = os.path.exists(overlay_path)

    if not use_intro and not use_outro and not use_overlay:
        shutil.copy2(main_path, out_path)
        return max(1.0, main_dur / 2.0)

    inputs = []
    filter_parts = []
    concat_labels = []
    idx = 0
    intro_dur = 0.0

    # 1. Intro
    if use_intro:
        intro_dur, intro_has_audio = get_media_info(intro_path)
        inputs += ["-i", intro_path]
        in_i = idx
        idx += 1
        filter_parts.append(
            f"[{in_i}:v]scale=1280:720:force_original_aspect_ratio=decrease,"
            f"pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v_intro]"
        )
        if intro_has_audio:
            fade_out = max(0.0, intro_dur - 0.5)
            filter_parts.append(
                f"[{in_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"volume=0.7,afade=t=in:st=0:d=0.5,afade=t=out:st={fade_out:.2f}:d=0.5[a_intro]"
            )
        else:
            filter_parts.append(
                f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{intro_dur:.2f}[a_intro]"
            )
        concat_labels.append("[v_intro][a_intro]")

    # 2. Video Utama (+ Overlay PNG transparan)
    inputs += ["-i", main_path]
    main_i = idx
    idx += 1
    filter_parts.append(
        f"[{main_i}:v]scale=1280:720:force_original_aspect_ratio=decrease,"
        f"pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v_main_base]"
    )
    if use_overlay:
        inputs += ["-i", overlay_path]
        ov_i = idx
        idx += 1
        filter_parts.append(f"[{ov_i}:v]scale=1280:720,format=rgba[ov_scaled]")
        filter_parts.append("[v_main_base][ov_scaled]overlay=0:0:shortest=0,format=yuv420p[v_main]")
    else:
        filter_parts.append("[v_main_base]copy[v_main]")

    if main_has_audio:
        m_fade = max(0.0, main_dur - 0.5)
        filter_parts.append(
            f"[{main_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"afade=t=in:st=0:d=0.3,afade=t=out:st={m_fade:.2f}:d=0.5[a_main]"
        )
    else:
        filter_parts.append(
            f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{main_dur:.2f}[a_main]"
        )
    concat_labels.append("[v_main][a_main]")

    # 3. Outro
    if use_outro:
        outro_dur, outro_has_audio = get_media_info(outro_path)
        inputs += ["-i", outro_path]
        out_i = idx
        idx += 1
        filter_parts.append(
            f"[{out_i}:v]scale=1280:720:force_original_aspect_ratio=decrease,"
            f"pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p[v_outro]"
        )
        if outro_has_audio:
            o_fade = max(0.0, outro_dur - 0.5)
            filter_parts.append(
                f"[{out_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"volume=0.7,afade=t=in:st=0:d=0.5,afade=t=out:st={o_fade:.2f}:d=0.5[a_outro]"
            )
        else:
            filter_parts.append(
                f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{outro_dur:.2f}[a_outro]"
            )
        concat_labels.append("[v_outro][a_outro]")

    n_seg = len(concat_labels)
    if n_seg > 1:
        filter_parts.append(f"{''.join(concat_labels)}concat=n={n_seg}:v=1:a=1[v_out][a_out]")
        v_map, a_map = "[v_out]", "[a_out]"
    else:
        v_map, a_map = "[v_main]", "[a_main]"

    run_cmd([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filter_parts),
        "-map", v_map, "-map", a_map,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", out_path,
    ])
    return intro_dur + (main_dur / 2.0)


def extract_preview_frame(video_path, timestamp, out_jpg):
    run_cmd([
        "ffmpeg", "-y", "-ss", f"{timestamp:.2f}",
        "-i", video_path, "-frames:v", "1", "-q:v", "2", out_jpg,
    ])


def crop_square_image(src_path, dst_path):
    run_cmd([
        "ffmpeg", "-y", "-i", src_path,
        "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=1000:1000",
        "-q:v", "2", dst_path,
    ])


def download_thumbnail_16_9(info, fallback_thumb_url, work_dir, output_name="thumb.jpg"):
    try:
        video_id_src = info.get("id")
        if not video_id_src:
            return None
        need_crop = False
        resp = requests.get(f"https://i.ytimg.com/vi/{video_id_src}/maxresdefault.jpg", timeout=15)
        if resp.status_code != 200:
            need_crop = True
            for fb in [
                f"https://i.ytimg.com/vi/{video_id_src}/sddefault.jpg",
                f"https://i.ytimg.com/vi/{video_id_src}/hqdefault.jpg",
                fallback_thumb_url,
            ]:
                if fb:
                    r = requests.get(fb, timeout=15)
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
            run_cmd([
                "ffmpeg", "-y", "-i", raw_thumb,
                "-vf", "crop=iw:min(ih\\,iw*9/16),scale=1280:720",
                "-q:v", "2", final_thumb,
            ])
        else:
            shutil.copy(raw_thumb, final_thumb)

        if os.path.getsize(final_thumb) >= 2 * 1024 * 1024:
            return None
        return final_thumb
    except Exception:
        return None


# ==============================================================================
# OPERASI YOUTUBE API (PODCAST, PLAYLIST, JADWAL, KOMENTAR & AUTO-SCHEDULER)
# ==============================================================================
def list_channel_playlists(channel_id):
    yt = get_youtube_service(channel_id)
    resp = yt.playlists().list(part="snippet,status", mine=True, maxResults=25).execute()
    out = []
    for item in resp.get("items", []):
        out.append({
            "id": item["id"],
            "title": item["snippet"]["title"],
            "is_podcast": item.get("status", {}).get("podcastStatus") == "enabled",
        })
    return out


def create_youtube_podcast(channel_id, title, description, thumb_jpg):
    yt = get_youtube_service(channel_id)
    pl = yt.playlists().insert(
        part="snippet,status",
        body={
            "snippet": {"title": title[:150], "description": description[:5000]},
            "status": {"privacyStatus": "public"},
        },
    ).execute()
    pl_id = pl["id"]

    img_note = "✅ Cover 1:1 terpasang"
    try:
        yt.playlistImages().insert(
            part="snippet",
            body={"snippet": {"playlistId": pl_id, "type": "hero"}},
            media_body=MediaFileUpload(thumb_jpg, mimetype="image/jpeg"),
        ).execute()
    except Exception as e:
        img_note = f"⚠️ Cover gagal ({str(e)[:80]})"

    pod_note = "✅ Status Podcast aktif"
    try:
        yt.playlists().update(
            part="status",
            body={"id": pl_id, "status": {"privacyStatus": "public", "podcastStatus": "enabled"}},
        ).execute()
    except Exception as e:
        pod_note = f"⚠️ Aktivasi Podcast perlu cek Studio ({str(e)[:80]})"

    return {"id": pl_id, "img_note": img_note, "pod_note": pod_note}


def fetch_scheduled_videos(channel_id, ch_info):
    yt = get_youtube_service(channel_id)
    uploads_pl = ch_info.get("uploads_playlist")
    if not uploads_pl:
        resp = yt.channels().list(part="contentDetails", mine=True).execute()
        uploads_pl = resp["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

    pl_resp = yt.playlistItems().list(
        part="contentDetails", playlistId=uploads_pl, maxResults=25
    ).execute()
    vid_ids = [it["contentDetails"]["videoId"] for it in pl_resp.get("items", [])]
    if not vid_ids:
        return []

    v_resp = yt.videos().list(part="snippet,status", id=",".join(vid_ids)).execute()
    now_local = datetime.now(LOCAL_TZ)
    scheduled = []
    for v in v_resp.get("items", []):
        pub_at = v.get("status", {}).get("publishAt")
        if pub_at:
            dt_utc = datetime.fromisoformat(pub_at.replace("Z", "+00:00"))
            dt_local = dt_utc.astimezone(LOCAL_TZ)
            if dt_local > now_local:
                scheduled.append({
                    "id": v["id"],
                    "title": v["snippet"]["title"],
                    "publish_local": dt_local,
                    "channel": format_channel_label(ch_info),
                })
    scheduled.sort(key=lambda x: x["publish_local"])
    return scheduled


def extract_video_id(url_or_id):
    text = url_or_id.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", text):
        return text
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", text)
    return m.group(1) if m else None


def get_video_schedule_info(channel_id, video_id):
    """Cek status visibilitas & publishAt video sebelum mengirim komentar (biaya 1 unit)."""
    try:
        yt = get_youtube_service(channel_id)
        resp = yt.videos().list(part="snippet,status", id=video_id).execute()
        items = resp.get("items", [])
        if not items:
            return None, None, video_id
        st = items[0].get("status", {})
        sn = items[0].get("snippet", {})
        return st.get("privacyStatus"), st.get("publishAt"), sn.get("title", video_id)
    except Exception:
        return None, None, video_id


def post_youtube_comment(channel_id, video_id, comment_text):
    yt = get_youtube_service(channel_id)
    yt.commentThreads().insert(
        part="snippet",
        body={
            "snippet": {
                "videoId": video_id,
                "topLevelComment": {
                    "snippet": {"textOriginal": comment_text}
                },
            }
        },
    ).execute()


def comment_scheduler_loop():
    """Worker latar belakang: otomatis memposting komentar tertahan saat video terjadwal tayang."""
    while True:
        try:
            items = load_pending_comments()
            if items:
                now_utc = datetime.now(timezone.utc)
                remaining = []
                changed = False

                for it in items:
                    next_iso = it.get("next_try_iso") or it.get("publish_at_iso")
                    try:
                        run_at = datetime.fromisoformat(next_iso.replace("Z", "+00:00"))
                    except Exception:
                        run_at = now_utc

                    if now_utc < run_at:
                        remaining.append(it)
                        continue

                    changed = True
                    try:
                        post_youtube_comment(it["channel_id"], it["video_id"], it["comment_text"])
                        studio_url = f"https://studio.youtube.com/video/{it['video_id']}/comments"
                        mk = InlineKeyboardMarkup()
                        mk.row(InlineKeyboardButton("📌 Buka Komentar di Studio", url=studio_url))
                        try:
                            bot.send_message(
                                it.get("chat_id", ADMIN_ID),
                                f"✅ *Komentar Terjadwal Berhasil Diposting!*\n\n"
                                f"🎬 *{escape_md(it.get('title', it['video_id']))}*\n"
                                f"💬 `{escape_md(it['comment_text'][:120])}`\n\n"
                                f"_Tap tombol di bawah untuk menyematkan (Pin) komentar._",
                                parse_mode="Markdown",
                                reply_markup=mk,
                            )
                        except Exception:
                            pass
                    except Exception as e:
                        it["retries"] = it.get("retries", 0) + 1
                        if it["retries"] < 5:
                            # Coba lagi 2 menit kemudian (antisipasi delay publikasi YouTube)
                            it["next_try_iso"] = (now_utc + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
                            remaining.append(it)
                        else:
                            try:
                                bot.send_message(
                                    it.get("chat_id", ADMIN_ID),
                                    f"❌ *Komentar Terjadwal Gagal (5x percobaan)*\n\n"
                                    f"🎬 Video: `{it['video_id']}`\n"
                                    f"Error: `{escape_md(str(e)[:220])}`",
                                    parse_mode="Markdown",
                                )
                            except Exception:
                                pass

                if changed:
                    save_pending_comments(remaining)
        except Exception:
            pass
        time.sleep(45)


# ==============================================================================
# BUILDER KEYBOARD & MENU
# ==============================================================================
def build_main_markup(msg_id):
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("📥 Download", callback_data=f"menu_dl|0|{msg_id}"),
        InlineKeyboardButton("🚀 Upload ke YouTube", callback_data=f"menu_up|0|{msg_id}"),
    )
    return markup


def build_download_markup(session, msg_id, show_back=True):
    markup = InlineKeyboardMarkup()
    res_map = session.get("res_map") or {}
    row_btns = []
    for h in sorted(res_map.keys()):
        est = format_size(res_map[h]) if res_map[h] else "~MB"
        row_btns.append(InlineKeyboardButton(f"🎬 {h}p ({est})", callback_data=f"vid|{h}|{msg_id}"))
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
        markup.row(InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}"))
    return markup


def build_upload_markup(session, msg_id):
    channels = load_channels()
    ch_id = session.get("channel_id") or bot_config.get("default_channel") or next(iter(channels.keys()), "")
    session["channel_id"] = ch_id
    ch_title = channels[ch_id]["title"] if ch_id in channels else "Belum ada"

    edit_mode = session.get("edit_mode", "raw")
    cat_id = session.get("category_id", bot_config.get("default_category", "20"))
    cat_name = CAT_MAP.get(cat_id, "Gaming")
    if cat_id == "20" and session.get("game_preset") == "hgi":
        cat_name = "Gaming (HGI)"

    seo_lbl = "✅ SEO.txt" if session.get("seo_data") else ("Template" if session.get("use_template_desc") else "Asli")
    pl_lbl = session.get("playlist_title") or "Tidak ada"

    cmt_val = session.get("comment_text")
    if cmt_val is None:
        cmt_val = bot_config.get("comment_template", "")
    cmt_lbl = "✅ Terisi" if cmt_val else "Kosong"

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton(f"📺 Channel: {ch_title[:18]}", callback_data=f"cycle_ch|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton(f"🛠 Mode: {EDIT_MODE_MAP.get(edit_mode, 'Polos')}", callback_data=f"cycle_mode|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton(f"🏷️ {cat_name}", callback_data=f"cycle_cat|0|{msg_id}"),
        InlineKeyboardButton(f"🎙 {pl_lbl[:16]}", callback_data=f"pick_pl|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("✏️ Edit Judul", callback_data=f"edit_title|0|{msg_id}"),
        InlineKeyboardButton(f"📄 SEO/Desk: {seo_lbl}", callback_data=f"seo_menu|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton(f"💬 Auto-Komen: {cmt_lbl}", callback_data=f"edit_comment|0|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton("🌐 Publik", callback_data=f"up_now|public|{msg_id}"),
        InlineKeyboardButton("🔗 Unlisted", callback_data=f"up_now|unlisted|{msg_id}"),
        InlineKeyboardButton("🔒 Privat", callback_data=f"up_now|private|{msg_id}"),
    )
    markup.row(
        InlineKeyboardButton(f"📅 Jadwalkan Tayang ({TZ_LABEL})", callback_data=f"up_sched|0|{msg_id}"),
    )
    if session.get("source_type") == "link":
        markup.row(InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}"))
    return markup


def get_upload_menu_text(session):
    channels = load_channels()
    ch_id = session.get("channel_id")
    ch_label = format_channel_label(channels[ch_id]) if ch_id in channels else "⚠️ Belum ada channel (/addchannel)"
    active_title = session.get("custom_title") or (session.get("seo_data") or {}).get("title") or session.get("title", "Video")
    edit_mode = EDIT_MODE_MAP.get(session.get("edit_mode", "raw"), "Polos")
    cat_id = session.get("category_id", "20")
    cat_name = CAT_MAP.get(cat_id, "Gaming")
    if cat_id == "20" and session.get("game_preset") == "hgi":
        cat_name += " • Higgs Games Island"
    pl_lbl = session.get("playlist_title") or "Tidak dimasukkan"
    seo_info = "File SEO.txt terpasang" if session.get("seo_data") else (
        "Template Channel" if session.get("use_template_desc") else "Metadata Asli"
    )
    cmt_active = session.get("comment_text")
    if cmt_active is None:
        cmt_active = bot_config.get("comment_template", "")
    cmt_preview = f"`{escape_md(cmt_active[:45])}`" if cmt_active else "`Kosong`"

    return (
        f"🚀 *Pengaturan Upload YouTube:*\n"
        f"• Channel: `{escape_md(ch_label)}`\n"
        f"• Mode Edit: `{edit_mode}`\n"
        f"• Judul: `{escape_md(active_title[:75])}`\n"
        f"• SEO / Deskripsi: `{seo_info}`\n"
        f"• Kategori: `{cat_name}`\n"
        f"• Podcast/Playlist: `{escape_md(pl_lbl)}`\n"
        f"• Auto-Komen: {cmt_preview}\n\n"
        f"👇 Atur opsi lalu pilih status tayang:"
    )


def edit_bot_message(chat_id, bot_msg_id, is_photo, title, status_text, markup=None):
    safe_t = escape_md(title)
    full_text = f"🎬 *{safe_t}*\n\n{status_text}"
    try:
        if is_photo:
            bot.edit_message_caption(full_text, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=markup)
        else:
            bot.edit_message_text(full_text, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=markup)
    except Exception:
        pass


# ==============================================================================
# PROGRESS BAR, ANIMASI & ANTREAN (MAX_CONCURRENT)
# ==============================================================================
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
            bar = make_bar(pct)
            size_line = f"📦 {format_size(downloaded)} / {format_size(total)}" if total else f"📦 {format_size(downloaded)}"
            update_fn(
                f"{label}... {spin}\n`[{bar}] {pct:.1f}%`\n{size_line}\n"
                f"⚡ {format_speed(d.get('speed'))} | ⏱ Sisa: {format_eta(d.get('eta'))}"
            )
        elif d["status"] == "finished":
            update_fn("⚙️ Unduhan selesai, menggabungkan file...")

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


def run_in_queue(update_fn, task_fn, queue_label="Proses"):
    def wrapper():
        global active_tasks, queued_tasks
        qid = uuid.uuid4().hex[:6]
        with task_lock:
            queued_tasks += 1
            pos = queued_tasks
            curr_active = active_tasks
            local_queue[qid] = {"label": queue_label, "status": "Menunggu antrean"}

        if curr_active >= MAX_CONCURRENT:
            update_fn(f"⏳ Server sedang memproses {curr_active} tugas lain.\nAnda di antrean ke-{pos}, harap tunggu...")

        task_semaphore.acquire()
        with task_lock:
            queued_tasks = max(0, queued_tasks - 1)
            active_tasks += 1
            local_queue[qid]["status"] = "Sedang berjalan"

        try:
            task_fn(qid)
        finally:
            with task_lock:
                active_tasks = max(0, active_tasks - 1)
                local_queue.pop(qid, None)
            task_semaphore.release()

    threading.Thread(target=wrapper, daemon=True).start()


# ==============================================================================
# PIPELINE RENDER + PREVIEW 1 FRAME -> KONFIRMASI -> UPLOAD YOUTUBE
# ==============================================================================
def start_prepare_and_preview(chat_id, bot_msg_id, is_photo, msg_id, privacy_status="private", publish_at_iso=None, jadwal_label=None):
    session = user_sessions.get(msg_id)
    if not session:
        bot.send_message(chat_id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link/video.")
        return

    channels = load_channels()
    ch_id = session.get("channel_id")
    if not ch_id or ch_id not in channels:
        bot.send_message(chat_id, "❌ Belum ada channel YouTube terdaftar. Gunakan `/addchannel`.", parse_mode="Markdown")
        return

    title = session["title"]
    safe_title = clean_filename(title) or "youtube_upload"
    retry_markup = build_upload_markup(session, msg_id)

    def update_status(text, show_retry=False):
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, text, retry_markup if show_retry else None)

    def job(qid):
        work_dir = os.path.join(BASE_DIR, f"dl_up_{chat_id}_{msg_id}_{int(time.time())}")
        os.makedirs(work_dir, exist_ok=True)
        try:
            if session.get("source_type") == "link":
                local_queue[qid]["status"] = "Mengunduh sumber"
                update_status("📥 Menyiapkan unduhan video sumber...")
                ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
                ydl_opts.update({
                    "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
                    "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
                    "merge_output_format": "mp4",
                    "progress_hooks": [make_progress_hook(update_status, "📥 Mengunduh video sumber")],
                })
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([session["url"]])
                vfiles = [f for f in os.listdir(work_dir) if f.endswith((".mp4", ".mkv", ".webm"))]
                if not vfiles:
                    raise FileNotFoundError("File video hasil unduhan tidak ditemukan.")
                src_video = os.path.join(work_dir, vfiles[0])
                thumb_path = download_thumbnail_16_9(session["info"], session.get("thumb_url"), work_dir, "thumb.jpg")
            else:
                src_video = session["local_video_path"]
                thumb_path = None

            edit_mode = session.get("edit_mode", "raw")
            final_video = os.path.join(work_dir, "final_output.mp4")
            adir = get_channel_assets_dir(ch_id)
            local_queue[qid]["status"] = f"Rendering FFmpeg ({edit_mode})"
            update_status(f"🎬 Memproses video (`{EDIT_MODE_MAP.get(edit_mode)}`)...")
            preview_ts = process_video_ffmpeg(src_video, final_video, edit_mode, adir)

            preview_jpg = os.path.join(work_dir, "preview.jpg")
            extract_preview_frame(final_video, preview_ts, preview_jpg)

            yt_title, yt_desc, yt_tags = sanitize_yt_metadata(session)
            cmt_text = session.get("comment_text")
            if cmt_text is None:
                cmt_text = bot_config.get("comment_template", "")

            job_id = uuid.uuid4().hex[:8]
            preview_jobs[job_id] = {
                "work_dir": work_dir,
                "final_video": final_video,
                "thumb_path": thumb_path,
                "channel_id": ch_id,
                "title": yt_title,
                "description": yt_desc,
                "tags": yt_tags,
                "category_id": session.get("category_id", "20"),
                "game_preset": session.get("game_preset", ""),
                "playlist_id": session.get("playlist_id"),
                "playlist_title": session.get("playlist_title"),
                "comment_text": cmt_text,
                "privacy_status": privacy_status,
                "publish_at_iso": publish_at_iso,
                "jadwal_label": jadwal_label,
                "orig_bot_msg_id": bot_msg_id,
                "source_dir_to_clean": session.get("source_dir"),
            }

            ch_label = format_channel_label(channels[ch_id])
            mode_info = f"📅 Jadwal: `{jadwal_label} {TZ_LABEL}`" if jadwal_label else f"👁️ Status: `{privacy_status.upper()}`"
            size_str = format_size(os.path.getsize(final_video))
            caption = (
                f"🖼 *Preview 1 Frame (Tengah Video Utama)*\n\n"
                f"📺 *Channel:* `{escape_md(ch_label)}`\n"
                f"🎬 *Mode:* `{EDIT_MODE_MAP.get(edit_mode)}` ({size_str})\n"
                f"📌 *Judul:* `{escape_md(yt_title)}`\n"
                f"{mode_info}\n\n"
                f"Periksa posisi overlay, lalu klik *✅ Lanjut Upload*."
            )
            mk = InlineKeyboardMarkup()
            mk.row(
                InlineKeyboardButton("✅ Lanjut Upload", callback_data=f"conf_up|{job_id}|0"),
                InlineKeyboardButton("❌ Batal", callback_data=f"canc_up|{job_id}|0"),
            )
            safe_delete(chat_id, bot_msg_id)
            with open(preview_jpg, "rb") as pf:
                bot.send_photo(chat_id, pf, caption=caption, parse_mode="Markdown", reply_markup=mk)

        except Exception as e:
            shutil.rmtree(work_dir, ignore_errors=True)
            update_status(f"❌ Gagal memproses video:\n`{strip_ansi(e)[:300]}`", show_retry=True)

    run_in_queue(update_status, job, queue_label=f"Render {title[:22]}")


def execute_final_youtube_upload(chat_id, preview_msg_id, job_id):
    job_data = preview_jobs.pop(job_id, None)
    if not job_data:
        bot.send_message(chat_id, "⚠️ Job preview sudah kedaluwarsa.")
        return

    def update_caption(text):
        try:
            bot.edit_message_caption(text, chat_id, preview_msg_id, parse_mode="Markdown")
        except Exception:
            pass

    def upload_job(qid):
        work_dir = job_data["work_dir"]
        try:
            video_path = job_data["final_video"]
            total_size = os.path.getsize(video_path)
            size_str = format_size(total_size)
            local_queue[qid]["status"] = "Upload YouTube"

            update_caption(f"🚀 Menghubungkan ke YouTube API ({size_str})...")
            youtube = get_youtube_service(job_data["channel_id"])

            status_body = {
                "privacyStatus": "private" if job_data["publish_at_iso"] else job_data["privacy_status"],
                "selfDeclaredMadeForKids": False,
            }
            if job_data["publish_at_iso"]:
                status_body["publishAt"] = job_data["publish_at_iso"]

            body = {
                "snippet": {
                    "title": job_data["title"],
                    "description": job_data["description"],
                    "tags": job_data["tags"],
                    "categoryId": job_data["category_id"],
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

            update_caption(f"📤 Memulai unggahan ke YouTube...\n`[░░░░░░░░░░] 0.0%`\n📦 0 MB / {size_str}")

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
                        eta_sec = (max(total_size - uploaded, 0) / speed_bps) if speed_bps > 0 else None
                        update_caption(
                            f"📤 Mengunggah ke YouTube... {spin}\n"
                            f"`[{make_bar(pct)}] {pct:.1f}%`\n"
                            f"📦 {format_size(uploaded)} / {size_str}\n"
                            f"⚡ {format_speed(speed_bps)} | ⏱ Sisa: {format_eta(eta_sec)}"
                        )

            new_video_id = response["id"]
            new_video_url = f"https://youtu.be/{new_video_id}"
            studio_url = f"https://studio.youtube.com/video/{new_video_id}/edit"

            # Pasang thumbnail 16:9 jika tersedia
            thumb_note = ""
            thumb_path = job_data.get("thumb_path")
            if thumb_path and os.path.exists(thumb_path):
                update_caption("🖼️ Memasang Thumbnail HD 16:9...")
                try:
                    youtube.thumbnails().set(
                        videoId=new_video_id,
                        media_body=MediaFileUpload(thumb_path, mimetype="image/jpeg"),
                    ).execute()
                    thumb_note = "\n🖼️ Thumbnail HD 16:9 terpasang"
                except Exception as te:
                    thumb_note = f"\n⚠️ Thumbnail gagal (`{str(te)[:60]}`)"

            # Masukkan ke Podcast / Playlist jika dipilih
            pl_note = ""
            if job_data.get("playlist_id"):
                try:
                    youtube.playlistItems().insert(
                        part="snippet",
                        body={
                            "snippet": {
                                "playlistId": job_data["playlist_id"],
                                "resourceId": {"kind": "youtube#video", "videoId": new_video_id},
                            }
                        },
                    ).execute()
                    pl_note = f"\n🎙 Masuk ke: `{escape_md(job_data.get('playlist_title') or 'Playlist')}`"
                except Exception as pe:
                    pl_note = f"\n⚠️ Gagal masuk Playlist (`{str(pe)[:60]}`)"

            # Kirim Auto-Komen (langsung untuk Publik/Unlisted, tahan & jadwalkan untuk Terjadwal)
            cmt_note = ""
            cmt_text = (job_data.get("comment_text") or "").strip()
            if cmt_text:
                if job_data["publish_at_iso"]:
                    add_pending_comment(
                        job_data["channel_id"],
                        new_video_id,
                        cmt_text,
                        job_data["publish_at_iso"],
                        chat_id,
                        job_data["title"],
                    )
                    cmt_note = f"\n💬 Komentar ditahan & otomatis diposting saat tayang (`{job_data['jadwal_label']} {TZ_LABEL}`)"
                elif job_data["privacy_status"] == "private":
                    cmt_note = "\n💬 _Auto-komen dilewati (video Privat tanpa jadwal)._"
                else:
                    try:
                        post_youtube_comment(job_data["channel_id"], new_video_id, cmt_text)
                        cmt_note = "\n💬 Komentar otomatis terkirim _(tinggal Pin di Studio)_"
                    except Exception as ce:
                        cmt_note = f"\n⚠️ Gagal kirim komentar (`{str(ce)[:60]}`)"

            game_hint = (
                "\n🎮 _Tap tombol YouTube Studio untuk menautkan kartu game Higgs Games Island._"
                if job_data.get("game_preset") == "hgi" else ""
            )
            mode_info = (
                f"📅 Jadwal: `{job_data['jadwal_label']} {TZ_LABEL}`"
                if job_data["jadwal_label"] else f"👁️ Status: `{job_data['privacy_status'].upper()}`"
            )
            final_caption = (
                f"🎬 *{escape_md(job_data['title'])}*\n\n"
                f"✅ *Berhasil Diunggah ke YouTube!*\n"
                f"{mode_info}{thumb_note}{pl_note}{cmt_note}{game_hint}"
            )
            done_markup = InlineKeyboardMarkup()
            done_markup.row(
                InlineKeyboardButton("▶️ Buka Video", url=new_video_url),
                InlineKeyboardButton("🛠 YouTube Studio", url=studio_url),
            )
            done_markup.row(
                InlineKeyboardButton("💬 Tulis Komentar", callback_data=f"quick_cmt|{new_video_id}|{job_data['channel_id']}"),
            )
            bot.edit_message_caption(final_caption, chat_id, preview_msg_id, parse_mode="Markdown", reply_markup=done_markup)

        except Exception as e:
            update_caption(f"❌ Gagal upload ke YouTube:\n`{strip_ansi(e)[:300]}`")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            if job_data.get("source_dir_to_clean"):
                shutil.rmtree(job_data["source_dir_to_clean"], ignore_errors=True)

    run_in_queue(update_caption, upload_job, queue_label=f"Upload {job_data['title'][:22]}")


# ==============================================================================
# HELPER TAMPILAN MENU: CHANNEL, ASET, PODCAST, JADWAL
# ==============================================================================
def render_channel_menu():
    channels = load_channels()
    lines = ["📺 *Kelola Channel YouTube*\n"]
    mk = InlineKeyboardMarkup()
    if not channels:
        lines.append("_(Belum ada channel terhubung)_")
    else:
        for cid, ch in channels.items():
            star = "⭐ " if cid == bot_config.get("default_channel") else "• "
            lines.append(f"{star}{escape_md(format_channel_label(ch))}")
            mk.row(
                InlineKeyboardButton(f"⭐ Default: {ch['title'][:14]}", callback_data=f"ch_def|{cid}|0"),
                InlineKeyboardButton("🗑 Hapus", callback_data=f"ch_del|{cid}|0"),
            )
    mk.row(
        InlineKeyboardButton("➕ Tambah Channel (OAuth)", callback_data="ch_add|0|0"),
        InlineKeyboardButton("🔄 Refresh Nama", callback_data="ch_ref|0|0"),
    )
    return "\n".join(lines), mk


def render_aset_channel_picker():
    channels = load_channels()
    mk = InlineKeyboardMarkup()
    if not channels:
        return "❌ Belum ada channel terdaftar. Gunakan `/addchannel`.", mk
    for cid, ch in channels.items():
        mk.row(InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"as_ch|{cid}|0"))
    return "⚙️ *Kelola Aset* — Pilih channel:", mk


def render_aset_status(cid):
    channels = load_channels()
    ch = channels.get(cid)
    if not ch:
        return "❌ Channel tidak ditemukan.", InlineKeyboardMarkup()
    adir = get_channel_assets_dir(cid)
    has_in = os.path.exists(os.path.join(adir, "intro.mp4"))
    has_out = os.path.exists(os.path.join(adir, "outro.mp4"))
    has_ov = os.path.exists(os.path.join(adir, "overlay.png"))
    text = (
        f"⚙️ *Aset — {escape_md(format_channel_label(ch))}*\n\n"
        f"🎬 Intro (`intro.mp4`): {'✅ Tersedia' if has_in else '❌ Belum ada'}\n"
        f"🎞 Outro (`outro.mp4`): {'✅ Tersedia' if has_out else '❌ Belum ada'}\n"
        f"🖼 Overlay (`overlay.png`): {'✅ Tersedia' if has_ov else '❌ Belum ada'}\n\n"
        f"_Kirim Overlay PNG sebagai File/Document agar transparansi tetap utuh._"
    )
    mk = InlineKeyboardMarkup()
    mk.row(
        InlineKeyboardButton("⬆️ Set Intro", callback_data=f"as_set|intro|{cid}"),
        InlineKeyboardButton("⬆️ Set Outro", callback_data=f"as_set|outro|{cid}"),
    )
    mk.row(
        InlineKeyboardButton("⬆️ Set Overlay PNG", callback_data=f"as_set|overlay|{cid}"),
        InlineKeyboardButton("🗑 Hapus Aset", callback_data=f"as_clr|{cid}|0"),
    )
    mk.row(InlineKeyboardButton("⬅️ Pilih Channel Lain", callback_data="as_back|0|0"))
    return text, mk


def render_podcast_list(cid):
    channels = load_channels()
    ch = channels.get(cid)
    pls = list_channel_playlists(cid)
    lines = [f"🎙 *Podcast & Playlist — {escape_md(format_channel_label(ch))}*\n"]
    if not pls:
        lines.append("_(Belum ada playlist/podcast di channel ini)_")
    else:
        for p in pls:
            badge = "🎙 [Podcast]" if p["is_podcast"] else "📂 [Playlist]"
            lines.append(f"• {badge} {escape_md(p['title'])}")
    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("➕ Buat Podcast Baru", callback_data=f"pod_new|{cid}|0"))
    mk.row(InlineKeyboardButton("⬅️ Pilih Channel Lain", callback_data="pod_back|0|0"))
    return "\n".join(lines), mk


def render_jadwal_text(filter_ch="all"):
    channels = load_channels()
    targets = channels if filter_ch == "all" else {k: v for k, v in channels.items() if k == filter_ch}
    all_sched, errs = [], []
    for cid, ch in targets.items():
        try:
            all_sched.extend(fetch_scheduled_videos(cid, ch))
        except Exception as e:
            errs.append(f"{ch['title']}: {str(e)[:60]}")

    all_sched.sort(key=lambda x: x["publish_local"])
    now_local = datetime.now(LOCAL_TZ)
    lines = [f"📅 *Jadwal Tayang YouTube ({TZ_LABEL})*\n"]
    if not all_sched:
        lines.append("_(Tidak ada video menunggu tayang)_")
    else:
        for it in all_sched[:15]:
            diff = it["publish_local"] - now_local
            hrs = int(diff.total_seconds() // 3600)
            mins = int((diff.total_seconds() % 3600) // 60)
            t_str = it["publish_local"].strftime(f"%d %b %Y, %H:%M {TZ_LABEL}")
            lines.append(
                f"• *{escape_md(it['title'][:55])}*\n"
                f"  📺 {escape_md(it['channel'])} | 🕒 `{t_str}` ({hrs}j {mins}m lagi)"
            )

    pend_cmts = load_pending_comments()
    if filter_ch != "all":
        pend_cmts = [c for c in pend_cmts if c.get("channel_id") == filter_ch]
    if pend_cmts:
        lines.append("\n💬 *Komentar Tertahan (Otomatis saat Tayang)*")
        for c in pend_cmts[:10]:
            try:
                dt_l = datetime.fromisoformat(c["publish_at_iso"].replace("Z", "+00:00")).astimezone(LOCAL_TZ)
                t_c = dt_l.strftime(f"%d %b, %H:%M {TZ_LABEL}")
            except Exception:
                t_c = "-"
            lines.append(f"• `{c['video_id']}` ({t_c}) — _{escape_md(c['comment_text'][:40])}_")

    lines.append("\n⚙️ *Antrean Lokal (Redfinger)*")
    if not local_queue:
        lines.append("_(Tidak ada proses aktif)_")
    else:
        for qid, q in local_queue.items():
            lines.append(f"• `{qid}` | {escape_md(q['label'])} — _{q['status']}_")

    if errs:
        lines.append("\n⚠️ _Error: " + escape_md("; ".join(errs)) + "_")

    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("📋 Semua Channel", callback_data="jdw|all|0"))
    row = []
    for cid, ch in channels.items():
        row.append(InlineKeyboardButton(ch["title"][:16], callback_data=f"jdw|{cid}|0"))
        if len(row) == 2:
            mk.row(*row)
            row = []
    if row:
        mk.row(*row)
    mk.row(InlineKeyboardButton("🔄 Refresh", callback_data=f"jdw|{filter_ch}|0"))
    return "\n".join(lines), mk


# ==============================================================================
# COMMAND HANDLERS
# ==============================================================================
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    uid = message.from_user.id
    if is_admin_id(uid):
        channels = load_channels()
        status_cookie = "✅ Aktif" if os.path.exists(COOKIES_FILE) else "⚠️ Belum ada"
        teks = (
            "🤖 *YouTube Downloader & Auto-Uploader Bot (Admin)*\n\n"
            "• Kirim **Link YouTube** untuk *Download* atau *Auto-Edit & Upload*.\n"
            "• Kirim langsung **Video Mentahan (hingga 2 GB)** untuk Auto-Edit & Upload.\n"
            "• Kirim `cookies.txt` kapan saja untuk memperbarui sesi unduhan.\n\n"
            "*Menu Utama:*\n"
            "• `/channel` | `/addchannel` — Multi-Channel OAuth (Browser HP)\n"
            "• `/aset` — Kelola Intro, Outro & Overlay PNG per channel\n"
            "• `/podcast` — Kelola & buat Podcast YouTube (auto-crop 1:1)\n"
            "• `/jadwal` — Cek jadwal tayang, antrean & komentar tertahan\n"
            "• `/komen` | `/setkomen` — Kirim komentar & template auto-komen\n"
            "• `/status` | `/setdeskripsi` | `/listuser` | `/update_bot` | `/restart`\n\n"
            f"🍪 Cookies: {status_cookie} | 📺 Channel: `{len(channels)}` terdaftar"
        )
        bot.reply_to(message, teks, parse_mode="Markdown")
        return

    if is_allowed_id(uid):
        bot.reply_to(
            message,
            "🤖 *YouTube Downloader Bot*\n\nKirim link YouTube ke chat ini untuk mengunduh Video, Audio MP3, Thumbnail HD 16:9, atau Metadata teks.",
            parse_mode="Markdown",
        )
        return

    full_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip() or "Tanpa Nama"
    username = f"@{message.from_user.username}" if message.from_user.username else "-"
    pending_requests[str(uid)] = {"name": full_name, "username": username}

    bot.reply_to(
        message,
        "👋 Halo! Bot ini bersifat privat.\nPermintaan akses *Downloader* Anda sudah dikirim ke Admin.",
        parse_mode="Markdown",
    )
    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton("✅ Izinkan (Downloader)", callback_data=f"acc_user|{uid}|0"),
        InlineKeyboardButton("❌ Tolak", callback_data=f"rej_user|{uid}|0"),
    )
    bot.send_message(
        ADMIN_ID,
        f"🔔 *Permintaan Akses Baru*\n\n👤 Nama: {escape_md(full_name)}\n🔗 Username: {escape_md(username)}\n🆔 ID: `{uid}`",
        parse_mode="Markdown",
        reply_markup=markup,
    )


@bot.message_handler(commands=["channel"])
def cmd_channel(message):
    if not is_admin_id(message.from_user.id):
        return
    txt, mk = render_channel_menu()
    bot.reply_to(message, txt, parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=["addchannel"])
def cmd_addchannel(message):
    if not is_admin_id(message.from_user.id):
        return
    start_oauth_flow(message.chat.id)


def start_oauth_flow(chat_id):
    if not os.path.exists(CLIENT_SECRET_FILE):
        bot.send_message(chat_id, "❌ File client_secret.json tidak ditemukan di folder bot.")
        return
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRET_FILE, scopes=SCOPES, redirect_uri="http://localhost"
    )
    auth_url, _ = flow.authorization_url(
        prompt="consent", access_type="offline", include_granted_scopes="true"
    )
    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("🔗 Buka Login Google", url=auth_url))
    sent = bot.send_message(
        chat_id,
        "🔐 Tambah Channel Baru\n\n"
        "1️⃣ Tap tombol '🔗 Buka Login Google' di bawah (atau salin link ini ke Chrome/Safari):\n\n"
        f"{auth_url}\n\n"
        "2️⃣ Login Google → pilih Channel/Brand Account → centang SEMUA izin → klik Izinkan.\n"
        "3️⃣ Browser akan membuka halaman localhost error (itu normal).\n"
        "4️⃣ Salin seluruh URL dari address bar browser lalu kirim ke chat ini.\n"
        "Ketik /batal untuk membatalkan.",
        reply_markup=mk,
    )
    pending_input[chat_id] = {"type": "oauth_url", "flow": flow, "prompt_msg_id": sent.message_id}


@bot.message_handler(commands=["aset"])
def cmd_aset(message):
    if not is_admin_id(message.from_user.id):
        return
    txt, mk = render_aset_channel_picker()
    bot.reply_to(message, txt, parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=["podcast"])
def cmd_podcast(message):
    if not is_admin_id(message.from_user.id):
        return
    channels = load_channels()
    if not channels:
        bot.reply_to(message, "❌ Belum ada channel terdaftar. Gunakan `/addchannel`.", parse_mode="Markdown")
        return
    mk = InlineKeyboardMarkup()
    for cid, ch in channels.items():
        mk.row(InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"pod_ch|{cid}|0"))
    bot.reply_to(message, "🎙 *Kelola Podcast* — Pilih channel:", parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=["jadwal"])
def cmd_jadwal(message):
    if not is_admin_id(message.from_user.id):
        return
    msg = bot.reply_to(message, "⏳ Mengambil jadwal tayang dari YouTube...")

    def worker():
        txt, mk = render_jadwal_text("all")
        bot.edit_message_text(txt, message.chat.id, msg.message_id, parse_mode="Markdown", reply_markup=mk)

    threading.Thread(target=worker, daemon=True).start()


@bot.message_handler(commands=["setkomen"])
def cmd_setkomen(message):
    if not is_admin_id(message.from_user.id):
        return
    chat_id = message.chat.id
    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().lower() == "hapus":
        bot_config["comment_template"] = ""
        save_config(bot_config)
        bot.reply_to(message, "🗑️ Template komentar otomatis dihapus.")
        return
    if len(parts) == 2:
        bot_config["comment_template"] = parts[1].strip()
        save_config(bot_config)
        bot.reply_to(message, "✅ Template komentar otomatis disimpan!")
        return
    curr = bot_config.get("comment_template")
    prev = f"\n\n*Template saat ini:*\n`{escape_md(curr[:300])}`" if curr else ""
    sent = bot.reply_to(
        message,
        f"💬 *Atur Template Komentar Otomatis*{prev}\n\n"
        f"Kirim teks komentar bawaan (otomatis diposting saat video Publik/Unlisted, atau ditahan hingga jam tayang untuk video Terjadwal).\n"
        f"Ketik `/setkomen hapus` untuk menghapus, atau `/batal`.",
        parse_mode="Markdown",
    )
    pending_input[chat_id] = {"type": "set_comment_tmpl", "prompt_msg_id": sent.message_id}


@bot.message_handler(commands=["komen"])
def cmd_komen(message):
    if not is_admin_id(message.from_user.id):
        return
    channels = load_channels()
    if not channels:
        bot.reply_to(message, "❌ Belum ada channel terdaftar. Gunakan `/addchannel`.", parse_mode="Markdown")
        return
    mk = InlineKeyboardMarkup()
    for cid, ch in channels.items():
        mk.row(InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"cmt_ch|{cid}|0"))
    bot.reply_to(message, "💬 *Kirim Komentar YouTube* — Pilih channel pengirim:", parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=["status"])
def cmd_status(message):
    if not is_admin_id(message.from_user.id):
        return
    usage = shutil.disk_usage(".")
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    used_pct = (usage.used / usage.total) * 100
    channels = load_channels()
    pend_cmt_cnt = len(load_pending_comments())
    teks = (
        "📊 *Status Server Bot (Redfinger)*\n\n"
        f"💾 Penyimpanan: `{free_gb:.2f} GB` tersisa dari `{total_gb:.2f} GB` ({used_pct:.1f}%)\n"
        f"⚙️ Proses Aktif: `{active_tasks}/{MAX_CONCURRENT}` | ⏳ Antrean: `{queued_tasks}`\n"
        f"💬 Komentar Tertahan: `{pend_cmt_cnt}` antrean\n"
        f"📺 Channel Terhubung: `{len(channels)}` channel\n"
        f"👥 Teman Diizinkan: `{len(bot_config['allowed_users'])}` orang\n"
        f"🍪 Cookies: `{'Aktif' if os.path.exists(COOKIES_FILE) else 'Belum ada'}`\n"
        f"🌐 Local Bot API: `localhost:8081` (Limit 2 GB)"
    )
    bot.reply_to(message, teks, parse_mode="Markdown")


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
        lines.append(f"• {escape_md(info.get('name', 'User'))} ({escape_md(info.get('username', '-'))}) — `{uid}`")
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
    bot_config["allowed_users"][parts[1]] = {"name": "Manual", "username": "-"}
    save_config(bot_config)
    bot.reply_to(message, f"✅ ID `{parts[1]}` ditambahkan.", parse_mode="Markdown")


@bot.message_handler(commands=["hapususer"])
def cmd_deluser(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "Gunakan format: `/hapususer 123456789`", parse_mode="Markdown")
        return
    if parts[1] in bot_config["allowed_users"]:
        bot_config["allowed_users"].pop(parts[1])
        save_config(bot_config)
        bot.reply_to(message, f"🗑️ Akses ID `{parts[1]}` dicabut.", parse_mode="Markdown")
    else:
        bot.reply_to(message, f"⚠️ ID `{parts[1]}` tidak ditemukan.", parse_mode="Markdown")


@bot.message_handler(commands=["setdeskripsi"])
def cmd_setdesc(message):
    if not is_admin_id(message.from_user.id):
        return
    chat_id = message.chat.id
    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().lower() == "hapus":
        bot_config["desc_template"] = ""
        save_config(bot_config)
        bot.reply_to(message, "🗑️ Template deskripsi dihapus.")
        return
    if len(parts) == 2:
        bot_config["desc_template"] = parts[1].strip()
        save_config(bot_config)
        bot.reply_to(message, "✅ Template deskripsi disimpan!")
        return
    sent = bot.reply_to(message, "📝 Kirim teks template deskripsi baru (atau `/batal`).", parse_mode="Markdown")
    pending_input[chat_id] = {"type": "set_desc", "prompt_msg_id": sent.message_id}


@bot.message_handler(commands=["update_ytdlp"])
def cmd_update_ytdlp(message):
    if not is_admin_id(message.from_user.id):
        return
    status_msg = bot.reply_to(message, "⏳ Memperbarui `yt-dlp`...", parse_mode="Markdown")

    def updater():
        try:
            res = subprocess.run(["pip", "install", "-U", "yt-dlp", "yt-dlp-ejs"], capture_output=True, text=True, timeout=180)
            last = "\n".join((res.stdout or res.stderr or "").strip().splitlines()[-6:])
            icon = "✅ *Selesai!*" if res.returncode == 0 else "❌ *Gagal:*"
            bot.edit_message_text(f"{icon}\n\n`{escape_md(last[:600])}`", message.chat.id, status_msg.message_id, parse_mode="Markdown")
        except Exception as e:
            bot.edit_message_text(f"❌ Error: `{escape_md(str(e)[:300])}`", message.chat.id, status_msg.message_id, parse_mode="Markdown")

    threading.Thread(target=updater, daemon=True).start()


@bot.message_handler(commands=["update_bot"])
def cmd_update_bot(message):
    if not is_admin_id(message.from_user.id):
        return
    status_msg = bot.reply_to(message, "⏳ Mengambil pembaruan terbaru dari GitHub...")

    def git_pull():
        try:
            subprocess.run(["git", "fetch", "origin"], cwd=BASE_DIR, check=True, capture_output=True, text=True, timeout=60)
            subprocess.run(["git", "reset", "--hard", "origin/main"], cwd=BASE_DIR, check=True, capture_output=True, text=True, timeout=60)
            log = subprocess.run(["git", "log", "-1", "--pretty=%h - %s"], cwd=BASE_DIR, capture_output=True, text=True, timeout=15)
            bot.edit_message_text(
                f"✅ *Kode diperbarui!*\n📌 `{escape_md((log.stdout or '').strip())}`\n\n🔄 Memulai ulang bot...",
                message.chat.id, status_msg.message_id, parse_mode="Markdown",
            )
            restart_bot_process()
        except Exception as e:
            bot.edit_message_text(f"❌ Gagal update:\n`{escape_md(str(e)[:400])}`", message.chat.id, status_msg.message_id, parse_mode="Markdown")

    threading.Thread(target=git_pull, daemon=True).start()


@bot.message_handler(commands=["restart"])
def cmd_restart(message):
    if not is_admin_id(message.from_user.id):
        return
    bot.reply_to(message, "🔄 Memulai ulang bot... Tunggu sekitar 3 detik.")
    restart_bot_process()


@bot.message_handler(commands=["reset", "bersihkan"])
def cmd_reset(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split()
    reset_all = len(parts) > 1 and parts[1].lower() == "all"
    deleted = 0
    for item in os.listdir(BASE_DIR):
        if item.startswith(("dl_", "raw_", "pod_")):
            shutil.rmtree(os.path.join(BASE_DIR, item), ignore_errors=True)
            deleted += 1
    user_sessions.clear()
    pending_input.clear()
    preview_jobs.clear()
    extra = ""
    if reset_all:
        bot_config["desc_template"] = ""
        bot_config["comment_template"] = ""
        bot_config["default_category"] = "20"
        save_config(bot_config)
        save_pending_comments([])
        extra = "\n⚙️ Template deskripsi, komentar & antrean komentar tertahan juga dibersihkan."
    bot.reply_to(message, f"🧹 *Reset Selesai* ({deleted} folder sementara dihapus).{extra}", parse_mode="Markdown")


@bot.message_handler(commands=["batal"])
def cmd_cancel(message):
    if not is_admin_id(message.from_user.id):
        return
    state = pending_input.pop(message.chat.id, None)
    if state:
        safe_delete(message.chat.id, state.get("prompt_msg_id"))
        bot.reply_to(message, "❌ Input dibatalkan.")
    else:
        bot.reply_to(message, "ℹ️ Tidak ada input aktif.")


# ==============================================================================
# MEDIA HANDLER (COOKIES, ASET, COVER PODCAST, SEO.TXT, VIDEO MENTAHAN <=2GB)
# ==============================================================================
@bot.message_handler(content_types=["document", "video", "photo"])
def handle_media(message):
    if not is_admin_id(message.from_user.id):
        return
    chat_id = message.chat.id
    state = pending_input.get(chat_id)

    # 1. Update cookies.txt kapan saja
    if message.document and message.document.file_name == "cookies.txt":
        download_tg_file(message.document.file_id, COOKIES_FILE)
        bot.reply_to(message, "✅ File `cookies.txt` berhasil diperbarui!", parse_mode="Markdown")
        return

    # 2. Upload Aset Channel (Intro / Outro / Overlay PNG)
    if state and state["type"] == "await_asset":
        atype = state["asset_type"]
        cid = state["channel_id"]
        adir = get_channel_assets_dir(cid)

        if atype == "overlay":
            if message.photo and not message.document:
                bot.reply_to(message, "⚠️ Wajib kirim `overlay.png` sebagai **File/Document** agar tetap transparan!", parse_mode="Markdown")
                return
            if not message.document:
                bot.reply_to(message, "❌ Kirim file PNG sebagai Document.")
                return
            fid = message.document.file_id
            dest = os.path.join(adir, "overlay.png")
        else:
            media_obj = message.video or message.document
            if not media_obj:
                bot.reply_to(message, "❌ Kirim file video `.mp4` untuk Intro/Outro.")
                return
            fid = media_obj.file_id
            dest = os.path.join(adir, f"{atype}.mp4")

        wait = bot.reply_to(message, f"⏳ Menyimpan aset `{atype}`...", parse_mode="Markdown")
        download_tg_file(fid, dest)
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        txt, mk = render_aset_status(cid)
        bot.edit_message_text(f"✅ Aset *{atype}* tersimpan!\n\n{txt}", chat_id, wait.message_id, parse_mode="Markdown", reply_markup=mk)
        return

    # 3. Upload Cover Podcast Baru (Auto-Crop 1:1)
    if state and state["type"] == "pod_thumb":
        fid = message.document.file_id if message.document else (message.photo[-1].file_id if message.photo else None)
        if not fid:
            bot.reply_to(message, "❌ Kirim gambar JPG/PNG untuk cover Podcast.")
            return
        pending_input.pop(chat_id, None)
        wait = bot.reply_to(message, "⏳ Memproses cover 1:1 & membuat Podcast di YouTube...")

        def worker():
            pdir = os.path.join(BASE_DIR, f"pod_{uuid.uuid4().hex[:6]}")
            os.makedirs(pdir, exist_ok=True)
            try:
                raw_img = download_tg_file(fid, os.path.join(pdir, "raw"))
                sq_img = os.path.join(pdir, "cover_1x1.jpg")
                crop_square_image(raw_img, sq_img)
                res = create_youtube_podcast(state["channel_id"], state["title"], state["desc"], sq_img)
                bot.edit_message_text(
                    f"✅ *Podcast Berhasil Dibuat!*\n\n"
                    f"🎙 *{escape_md(state['title'])}*\n"
                    f"🆔 `{res['id']}`\n• {res['img_note']}\n• {res['pod_note']}",
                    chat_id, wait.message_id, parse_mode="Markdown",
                )
            except Exception as e:
                bot.edit_message_text(f"❌ Gagal membuat Podcast:\n`{escape_md(str(e)[:300])}`", chat_id, wait.message_id, parse_mode="Markdown")
            finally:
                shutil.rmtree(pdir, ignore_errors=True)

        threading.Thread(target=worker, daemon=True).start()
        return

    # 4. Upload File SEO.txt untuk sesi upload aktif
    if state and state["type"] == "await_seo" and message.document:
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        if not session:
            bot.reply_to(message, "⚠️ Sesi upload kedaluwarsa.")
            return
        tmp_txt = os.path.join(BASE_DIR, f"seo_{uuid.uuid4().hex[:6]}.txt")
        try:
            download_tg_file(message.document.file_id, tmp_txt)
            with open(tmp_txt, "r", encoding="utf-8", errors="ignore") as f:
                raw = f.read()
            session["seo_data"] = parse_seo_text(raw)
            session["custom_title"] = None
            bot.reply_to(
                message,
                f"✅ `SEO.txt` terpasang!\n📌 *Judul:* `{escape_md(session['seo_data']['title'])}`\n🏷 *Tag:* `{len(session['seo_data']['tags'])}` tag",
                parse_mode="Markdown",
            )
            edit_bot_message(
                chat_id, state["bot_msg_id"], state["is_photo"],
                session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id),
            )
        finally:
            if os.path.exists(tmp_txt):
                os.remove(tmp_txt)
        return

    # 5. Kirim Video Mentahan Langsung (Hingga 2 GB via Local Bot API Server)
    vid_obj = message.video or (
        message.document if message.document and (message.document.mime_type or "").startswith("video/") else None
    )
    if vid_obj:
        wait = bot.reply_to(message, "⏳ Menerima video mentahan dari Telegram...")
        src_dir = os.path.join(BASE_DIR, f"raw_{uuid.uuid4().hex[:6]}")
        os.makedirs(src_dir, exist_ok=True)
        local_vid = os.path.join(src_dir, "source.mp4")
        try:
            download_tg_file(vid_obj.file_id, local_vid)
            msg_id = str(message.message_id)
            fname = getattr(vid_obj, "file_name", None) or "Video Mentahan"
            title_guess = os.path.splitext(fname)[0]
            channels = load_channels()
            def_ch = bot_config.get("default_channel") or next(iter(channels.keys()), "")

            session_data = {
                "source_type": "telegram_video",
                "source_dir": src_dir,
                "local_video_path": local_vid,
                "title": title_guess,
                "custom_title": None,
                "use_template_desc": bool(bot_config.get("desc_template")),
                "category_id": bot_config.get("default_category", "20"),
                "game_preset": "hgi" if bot_config.get("default_category", "20") == "20" else "",
                "channel_id": def_ch,
                "edit_mode": "full",
                "owner_id": message.from_user.id,
            }
            user_sessions[msg_id] = session_data
            bot.edit_message_text(
                f"🎬 *{escape_md(title_guess)}*\n\n{get_upload_menu_text(session_data)}",
                chat_id, wait.message_id, parse_mode="Markdown",
                reply_markup=build_upload_markup(session_data, msg_id),
            )
        except Exception as e:
            shutil.rmtree(src_dir, ignore_errors=True)
            bot.edit_message_text(f"❌ Gagal menerima video: `{escape_md(str(e)[:250])}`", chat_id, wait.message_id, parse_mode="Markdown")


# ==============================================================================
# LINK YOUTUBE & PENDING TEXT INPUT HANDLERS
# ==============================================================================
@bot.message_handler(func=lambda m: m.text and ("youtube.com/" in m.text or "youtu.be/" in m.text) and m.chat.id not in pending_input)
def handle_youtube_link(message):
    uid = message.from_user.id
    if not is_allowed_id(uid):
        return

    chat_id = message.chat.id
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

        best_audio = max(
            ((f.get("filesize") or f.get("filesize_approx") or 0) for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"),
            default=0,
        )
        res_map = {}
        for f in formats:
            h = f.get("height")
            if h and f.get("vcodec", "none") != "none" and h >= 240:
                sz = f.get("filesize") or f.get("filesize_approx") or 0
                tot = sz + best_audio if sz else 0
                if h not in res_map or tot > res_map[h]:
                    res_map[h] = tot

        channels = load_channels()
        def_ch = bot_config.get("default_channel") or next(iter(channels.keys()), "")
        session_data = {
            "source_type": "link",
            "url": url,
            "info": info,
            "title": title,
            "custom_title": None,
            "use_template_desc": bool(bot_config.get("desc_template")),
            "category_id": bot_config.get("default_category", "20"),
            "game_preset": "hgi" if bot_config.get("default_category", "20") == "20" else "",
            "channel_id": def_ch,
            "edit_mode": "raw",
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
            bot.send_photo(chat_id, img_data, caption=caption_text, parse_mode="Markdown", reply_to_message_id=message.message_id, reply_markup=markup)
        else:
            bot.send_message(chat_id, caption_text, parse_mode="Markdown", reply_to_message_id=message.message_id, reply_markup=markup)

    except Exception as e:
        bot.edit_message_text(f"❌ Gagal mengambil data video:\n`{strip_ansi(e)[:300]}`", chat_id, status_msg.message_id, parse_mode="Markdown")


@bot.message_handler(func=lambda m: m.chat.id in pending_input and m.text and not m.text.startswith("/"))
def handle_pending_text(message):
    if not is_admin_id(message.from_user.id):
        return
    chat_id = message.chat.id
    state = pending_input.get(chat_id)
    text = message.text.strip()

    # 1. URL OAuth dari Browser HP
    if state["type"] == "oauth_url":
        try:
            code = parse_qs(urlparse(text).query).get("code", [None])[0]
            if not code:
                bot.reply_to(message, "❌ Parameter `code=` tidak ditemukan. Pastikan salin seluruh URL dari address bar browser.", parse_mode="Markdown")
                return
            flow = state["flow"]
            flow.fetch_token(code=code)
            creds = flow.credentials
            meta = fetch_channel_metadata_from_creds(creds)
            cid = meta["id"]
            with open(os.path.join(TOKENS_DIR, f"{cid}.json"), "w", encoding="utf-8") as f:
                f.write(creds.to_json())
            channels = load_channels()
            channels[cid] = meta
            save_channels(channels)
            get_channel_assets_dir(cid)
            if not bot_config.get("default_channel"):
                bot_config["default_channel"] = cid
                save_config(bot_config)
            pending_input.pop(chat_id, None)
            safe_delete(chat_id, state.get("prompt_msg_id"))
            bot.reply_to(message, f"✅ Channel berhasil ditambahkan!\n📺 *{escape_md(format_channel_label(meta))}*", parse_mode="Markdown")
        except Exception as e:
            bot.reply_to(message, f"❌ Gagal verifikasi OAuth: `{escape_md(str(e)[:250])}`", parse_mode="Markdown")
        return

    # 2. Buat Podcast Baru (Judul -> Deskripsi -> Cover)
    if state["type"] == "pod_title":
        state["title"] = text
        state["type"] = "pod_desc"
        bot.reply_to(message, "📝 Sekarang ketik **Deskripsi Podcast**:", parse_mode="Markdown")
        return

    if state["type"] == "pod_desc":
        state["desc"] = text
        state["type"] = "pod_thumb"
        bot.reply_to(message, "🖼 Kirim **Gambar Cover Podcast** (otomatis di-crop 1:1 oleh bot).", parse_mode="Markdown")
        return

    # 3. Template Deskripsi
    if state["type"] == "set_desc":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        bot_config["desc_template"] = text
        save_config(bot_config)
        bot.reply_to(message, "✅ Template deskripsi berhasil disimpan!")
        return

    # 4. Template Komentar Otomatis
    if state["type"] == "set_comment_tmpl":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        bot_config["comment_template"] = text
        save_config(bot_config)
        bot.reply_to(message, "✅ Template komentar otomatis disimpan!")
        return

    # 5. Paste Teks SEO langsung
    if state["type"] == "await_seo":
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        if session:
            session["seo_data"] = parse_seo_text(text)
            session["custom_title"] = None
            edit_bot_message(chat_id, state["bot_msg_id"], state["is_photo"], session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    # 6. Edit Judul
    if state["type"] == "edit_title":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        if session:
            session["custom_title"] = text[:100]
            edit_bot_message(chat_id, state["bot_msg_id"], state["is_photo"], session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    # 7. Edit Komentar Per Video di Menu Upload
    if state["type"] == "edit_comment":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        if session:
            session["comment_text"] = "" if text.lower() in ("hapus", "-") else text
            edit_bot_message(
                chat_id, state["bot_msg_id"], state["is_photo"],
                session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id),
            )
        return

    # 8. Input Link Video untuk /komen Manual
    if state["type"] == "manual_cmt_url":
        vid_id = extract_video_id(text)
        if not vid_id:
            bot.reply_to(message, "❌ Link YouTube tidak valid. Kirim ulang link video atau `/batal`.", parse_mode="Markdown")
            return
        state["type"] = "quick_cmt_text"
        state["video_id"] = vid_id
        bot.reply_to(message, f"💬 Video terdeteksi (`{vid_id}`).\nSekarang ketik isi komentarnya (atau `/batal`):", parse_mode="Markdown")
        return

    # 9. Kirim Komentar (deteksi otomatis jika video terjadwal -> tahan hingga tayang)
    if state["type"] == "quick_cmt_text":
        pending_input.pop(chat_id, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        wait = bot.reply_to(message, "⏳ Mengecek status video & menyiapkan komentar...")

        def _process_cmt():
            try:
                privacy, pub_iso, vtitle = get_video_schedule_info(state["channel_id"], state["video_id"])
                if pub_iso:
                    dt_pub = datetime.fromisoformat(pub_iso.replace("Z", "+00:00"))
                    if dt_pub > datetime.now(timezone.utc):
                        add_pending_comment(
                            state["channel_id"], state["video_id"], text, pub_iso, chat_id, vtitle
                        )
                        dt_local = dt_pub.astimezone(LOCAL_TZ).strftime(f"%d %b %Y, %H:%M {TZ_LABEL}")
                        bot.edit_message_text(
                            f"⏳ *Video Masih Terjadwal Tayang!*\n\n"
                            f"🎬 *{escape_md(vtitle)}*\n"
                            f"📅 Jadwal: `{dt_local}`\n\n"
                            f"💬 Komentar ditahan dan akan **otomatis diposting** ±1 menit setelah video tayang.\n"
                            f"Cek daftar antrean di `/jadwal`.",
                            chat_id, wait.message_id, parse_mode="Markdown",
                        )
                        return

                if privacy == "private":
                    bot.edit_message_text(
                        "⚠️ Video ini berstatus *Privat* (tanpa jadwal tayang).\nYouTube API tidak mengizinkan komentar pada video Privat.",
                        chat_id, wait.message_id, parse_mode="Markdown",
                    )
                    return

                post_youtube_comment(state["channel_id"], state["video_id"], text)
                studio_url = f"https://studio.youtube.com/video/{state['video_id']}/comments"
                mk = InlineKeyboardMarkup()
                mk.row(InlineKeyboardButton("📌 Buka Komentar di Studio", url=studio_url))
                bot.edit_message_text(
                    "✅ *Komentar berhasil diposting!*\n_Tap tombol di bawah jika ingin menyematkan (Pin) komentar._",
                    chat_id, wait.message_id, parse_mode="Markdown", reply_markup=mk,
                )
            except Exception as e:
                bot.edit_message_text(
                    f"❌ Gagal mengirim komentar:\n`{escape_md(str(e)[:250])}`",
                    chat_id, wait.message_id, parse_mode="Markdown",
                )

        threading.Thread(target=_process_cmt, daemon=True).start()
        return

    # 10. Jadwal Tayang
    if state["type"] == "schedule":
        try:
            dt_local = datetime.strptime(text, "%d-%m-%Y %H:%M").replace(tzinfo=LOCAL_TZ)
        except ValueError:
            bot.reply_to(message, f"❌ Format salah. Gunakan `DD-MM-YYYY HH:MM` ({TZ_LABEL}), contoh: `29-11-2026 19:00`.", parse_mode="Markdown")
            return
        dt_utc = dt_local.astimezone(timezone.utc)
        if dt_utc <= datetime.now(timezone.utc) + timedelta(minutes=2):
            bot.reply_to(message, f"⚠️ Waktu tayang minimal 2 menit dari sekarang ({TZ_LABEL}).")
            return
        sched = pending_input.pop(chat_id)
        safe_delete(chat_id, sched.get("prompt_msg_id"))
        start_prepare_and_preview(
            chat_id, sched["bot_msg_id"], sched["is_photo"], sched["msg_id"],
            privacy_status="private", publish_at_iso=dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), jadwal_label=text,
        )


# ==============================================================================
# CALLBACK HANDLER (ADMIN, TEMAN, CHANNEL, ASET, PODCAST, JADWAL, KOMEN, PREVIEW)
# ==============================================================================
@bot.callback_query_handler(func=lambda call: True)
def handle_callback(call):
    uid = call.from_user.id
    parts = call.data.split("|")
    action, param, msg_id = parts[0], parts[1], parts[2]
    chat_id = call.message.chat.id
    bot_msg_id = call.message.message_id
    is_photo = call.message.content_type == "photo"

    # --- PERSETUJUAN AKSES TEMAN ---
    if action in ("acc_user", "rej_user"):
        if not is_admin_id(uid):
            return
        req = pending_requests.pop(param, {"name": "Teman", "username": "-"})
        if action == "acc_user":
            bot_config["allowed_users"][param] = req
            save_config(bot_config)
            bot.answer_callback_query(call.id, "✅ Diizinkan!")
            bot.edit_message_text(f"✅ *{escape_md(req['name'])}* (`{param}`) *DIIZINKAN*.", chat_id, bot_msg_id, parse_mode="Markdown")
            try:
                bot.send_message(int(param), "🎉 Akses Downloader Anda telah disetujui! Silakan kirim link YouTube.")
            except Exception:
                pass
        else:
            bot.answer_callback_query(call.id, "❌ Ditolak.")
            bot.edit_message_text(f"❌ Permintaan *{escape_md(req['name'])}* (`{param}`) *DITOLAK*.", chat_id, bot_msg_id, parse_mode="Markdown")
        return

    # --- MENU KELOLA CHANNEL, ASET, PODCAST, JADWAL, KOMENTAR & PREVIEW (ADMIN) ---
    if action in ("ch_def", "ch_del", "ch_add", "ch_ref", "as_ch", "as_set", "as_clr", "as_back", "pod_ch", "pod_new", "pod_back", "jdw", "cmt_ch", "quick_cmt", "conf_up", "canc_up"):
        if not is_admin_id(uid):
            bot.answer_callback_query(call.id, "⛔ Khusus Admin.")
            return

        if action == "ch_add":
            bot.answer_callback_query(call.id, "Membuat link OAuth...")
            start_oauth_flow(chat_id)
            return
        if action == "ch_def":
            bot_config["default_channel"] = param
            save_config(bot_config)
            bot.answer_callback_query(call.id, "⭐ Channel default diperbarui!")
            txt, mk = render_channel_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "ch_del":
            channels = load_channels()
            channels.pop(param, None)
            save_channels(channels)
            tp = os.path.join(TOKENS_DIR, f"{param}.json")
            if os.path.exists(tp):
                os.remove(tp)
            bot.answer_callback_query(call.id, "🗑 Channel dihapus.")
            txt, mk = render_channel_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "ch_ref":
            bot.answer_callback_query(call.id, "🔄 Menyegarkan nama channel...")
            channels = load_channels()
            for cid in list(channels.keys()):
                try:
                    creds = Credentials.from_authorized_user_file(os.path.join(TOKENS_DIR, f"{cid}.json"), SCOPES)
                    channels[cid] = fetch_channel_metadata_from_creds(creds)
                except Exception:
                    pass
            save_channels(channels)
            txt, mk = render_channel_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return

        if action == "as_back":
            bot.answer_callback_query(call.id, "Pilih channel")
            txt, mk = render_aset_channel_picker()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "as_ch":
            bot.answer_callback_query(call.id, "Cek status aset")
            txt, mk = render_aset_status(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "as_set":
            atype, cid = param, msg_id
            bot.answer_callback_query(call.id, f"Kirim file {atype}")
            note = "\n⚠️ Wajib kirim sebagai **File/Document** (bukan Foto)!" if atype == "overlay" else ""
            sent = bot.send_message(chat_id, f"📤 Silakan kirim file **{atype.upper()}** sekarang.{note}\nKetik `/batal` untuk membatalkan.", parse_mode="Markdown")
            pending_input[chat_id] = {"type": "await_asset", "asset_type": atype, "channel_id": cid, "prompt_msg_id": sent.message_id}
            return
        if action == "as_clr":
            adir = get_channel_assets_dir(param)
            for fn in ("intro.mp4", "outro.mp4", "overlay.png"):
                fp = os.path.join(adir, fn)
                if os.path.exists(fp):
                    os.remove(fp)
            bot.answer_callback_query(call.id, "🗑 Semua aset dihapus!")
            txt, mk = render_aset_status(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return

        if action == "pod_back":
            bot.answer_callback_query(call.id, "Pilih channel")
            mk = InlineKeyboardMarkup()
            for cid, ch in load_channels().items():
                mk.row(InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"pod_ch|{cid}|0"))
            bot.edit_message_text("🎙 *Kelola Podcast* — Pilih channel:", chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "pod_ch":
            bot.answer_callback_query(call.id, "Memuat daftar podcast...")
            try:
                txt, mk = render_podcast_list(param)
                bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            except Exception as e:
                bot.edit_message_text(f"❌ Gagal memuat: `{escape_md(str(e)[:200])}`", chat_id, bot_msg_id, parse_mode="Markdown")
            return
        if action == "pod_new":
            bot.answer_callback_query(call.id, "Buat Podcast Baru")
            sent = bot.send_message(chat_id, "🎙 *Buat Podcast Baru*\n\nKetik **Judul Podcast** (atau `/batal`):", parse_mode="Markdown")
            pending_input[chat_id] = {"type": "pod_title", "channel_id": param, "prompt_msg_id": sent.message_id}
            return

        if action == "jdw":
            bot.answer_callback_query(call.id, "🔄 Memperbarui jadwal...")
            def _ref_jdw():
                txt, mk = render_jadwal_text(param)
                try:
                    bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
                except Exception:
                    pass
            threading.Thread(target=_ref_jdw, daemon=True).start()
            return

        if action == "cmt_ch":
            bot.answer_callback_query(call.id, "Kirim link video YouTube")
            sent = bot.send_message(chat_id, "🔗 Kirim **Link Video YouTube** yang ingin dikomentari (atau `/batal`):", parse_mode="Markdown")
            pending_input[chat_id] = {"type": "manual_cmt_url", "channel_id": param, "prompt_msg_id": sent.message_id}
            return

        if action == "quick_cmt":
            bot.answer_callback_query(call.id, "Ketik isi komentar")
            sent = bot.send_message(chat_id, f"💬 Ketik isi komentar untuk video `{param}` (atau `/batal`):", parse_mode="Markdown")
            pending_input[chat_id] = {"type": "quick_cmt_text", "video_id": param, "channel_id": msg_id, "prompt_msg_id": sent.message_id}
            return

        if action == "conf_up":
            bot.answer_callback_query(call.id, "🚀 Memulai upload ke YouTube!")
            execute_final_youtube_upload(chat_id, bot_msg_id, param)
            return
        if action == "canc_up":
            j = preview_jobs.pop(param, None)
            if j:
                shutil.rmtree(j["work_dir"], ignore_errors=True)
                if j.get("source_dir_to_clean"):
                    shutil.rmtree(j["source_dir_to_clean"], ignore_errors=True)
            bot.answer_callback_query(call.id, "❌ Dibatalkan")
            bot.edit_message_caption("❌ Upload dibatalkan dan file sementara telah dibersihkan.", chat_id, bot_msg_id)
            return

    # --- SESI VIDEO (DOWNLOAD & UPLOAD) ---
    if not is_allowed_id(uid):
        bot.answer_callback_query(call.id, "⛔ Tidak ada akses.")
        return

    session = user_sessions.get(msg_id)
    if not session:
        bot.answer_callback_query(call.id, "⚠️ Sesi kedaluwarsa, kirim ulang link/video.")
        return

    title = session["title"]
    is_admin = is_admin_id(uid)

    admin_only = {"menu_main", "menu_up", "cycle_ch", "cycle_mode", "cycle_cat", "pick_pl", "set_pl", "seo_menu", "edit_title", "edit_comment", "up_now", "up_sched"}
    if action in admin_only and not is_admin:
        bot.answer_callback_query(call.id, "⛔ Khusus Admin.")
        return

    if action == "menu_main":
        bot.answer_callback_query(call.id, "⬅️ Menu Utama")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "👇 Pilih tindakan yang diinginkan:", build_main_markup(msg_id))
        return

    if action == "menu_dl":
        bot.answer_callback_query(call.id, "📥 Menu Download")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "📥 Pilih format unduhan:", build_download_markup(session, msg_id, show_back=is_admin))
        return

    if action == "menu_up":
        bot.answer_callback_query(call.id, "🚀 Menu Upload")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "cycle_ch":
        cids = list(load_channels().keys())
        if len(cids) > 1:
            curr = session.get("channel_id")
            nxt = cids[(cids.index(curr) + 1) % len(cids)] if curr in cids else cids[0]
            session["channel_id"] = nxt
            session["playlist_id"] = None
            session["playlist_title"] = None
            bot.answer_callback_query(call.id, f"📺 {load_channels()[nxt]['title']}")
        else:
            bot.answer_callback_query(call.id, "Tambah channel lagi dengan /addchannel")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "cycle_mode":
        keys = [m[0] for m in EDIT_MODES]
        curr = session.get("edit_mode", "raw")
        nxt = keys[(keys.index(curr) + 1) % len(keys)]
        session["edit_mode"] = nxt
        bot.answer_callback_query(call.id, EDIT_MODE_MAP[nxt])
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "cycle_cat":
        curr_cat = session.get("category_id", "20")
        curr_preset = session.get("game_preset", "")
        if curr_cat == "20" and curr_preset != "hgi":
            session["game_preset"] = "hgi"
            lbl = "Gaming (Higgs Games Island)"
        else:
            ids = [c[0] for c in CATEGORIES]
            nxt = ids[(ids.index(curr_cat) + 1) % len(ids)] if curr_cat in ids else "20"
            session["category_id"] = nxt
            session["game_preset"] = ""
            bot_config["default_category"] = nxt
            save_config(bot_config)
            lbl = CAT_MAP[nxt]
        bot.answer_callback_query(call.id, f"🏷️ {lbl}")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "pick_pl":
        bot.answer_callback_query(call.id, "Memuat Podcast/Playlist...")
        try:
            pls = list_channel_playlists(session["channel_id"])
            session["cached_pls"] = pls
            mk = InlineKeyboardMarkup()
            for idx, p in enumerate(pls[:10]):
                icon = "🎙" if p["is_podcast"] else "📂"
                mk.row(InlineKeyboardButton(f"{icon} {p['title'][:30]}", callback_data=f"set_pl|{idx}|{msg_id}"))
            mk.row(InlineKeyboardButton("⏭ Tanpa Podcast/Playlist", callback_data=f"set_pl|none|{msg_id}"))
            edit_bot_message(chat_id, bot_msg_id, is_photo, title, "🎙 *Pilih Podcast / Playlist:*", mk)
        except Exception as e:
            bot.answer_callback_query(call.id, f"Gagal: {str(e)[:80]}", show_alert=True)
        return

    if action == "set_pl":
        if param == "none":
            session["playlist_id"] = None
            session["playlist_title"] = None
            bot.answer_callback_query(call.id, "Tanpa Podcast/Playlist")
        else:
            pl = (session.get("cached_pls") or [])[int(param)]
            session["playlist_id"] = pl["id"]
            session["playlist_title"] = pl["title"]
            bot.answer_callback_query(call.id, f"🎙 {pl['title'][:25]}")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "seo_menu":
        bot.answer_callback_query(call.id, "Kirim file SEO.txt atau paste teksnya")
        sent = bot.send_message(
            chat_id,
            "📄 *Upload `SEO.txt`*\n\nKirim file `.txt` (format `JUDUL: / DESKRIPSI: / TAG / KEYWORDS:`) atau paste langsung teksnya ke chat ini.\nKetik `/batal` untuk membatalkan.",
            parse_mode="Markdown",
        )
        pending_input[chat_id] = {
            "type": "await_seo", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    if action == "edit_title":
        bot.answer_callback_query(call.id, "✏️ Ketik judul baru")
        sent = bot.send_message(chat_id, "✏️ Ketik judul baru (maks. 100 karakter) atau `/batal`.", parse_mode="Markdown")
        pending_input[chat_id] = {
            "type": "edit_title", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    if action == "edit_comment":
        bot.answer_callback_query(call.id, "💬 Ketik komentar untuk video ini")
        sent = bot.send_message(
            chat_id,
            "💬 *Atur Auto-Komen Video Ini*\n\nKetik teks komentar (misalnya link download).\nKetik `-` atau `hapus` untuk menonaktifkan, atau `/batal`.",
            parse_mode="Markdown",
        )
        pending_input[chat_id] = {
            "type": "edit_comment", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    if action == "up_now":
        bot.answer_callback_query(call.id, "🎬 Menyiapkan render & preview...")
        start_prepare_and_preview(chat_id, bot_msg_id, is_photo, msg_id, privacy_status=param)
        return

    if action == "up_sched":
        bot.answer_callback_query(call.id, f"📅 Ketik jadwal ({TZ_LABEL})")
        sent = bot.send_message(
            chat_id,
            f"📅 *Jadwalkan Tayang ({TZ_LABEL})*\nFormat: `DD-MM-YYYY HH:MM`\nContoh: `29-11-2026 19:00`\nKetik `/batal` untuk batal.",
            parse_mode="Markdown",
        )
        pending_input[chat_id] = {
            "type": "schedule", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    # --- MODE DOWNLOAD (ADMIN & TEMAN) ---
    url = session["url"]
    info = session["info"]
    safe_title = clean_filename(title) or "youtube_media"
    current_markup = build_download_markup(session, msg_id, show_back=is_admin)

    def update_status(text, keep_markup=True):
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, text, current_markup if keep_markup else None)

    bot.answer_callback_query(call.id, "📥 Memproses permintaan...")

    def download_job(qid=None):
        work_dir = os.path.join(BASE_DIR, f"dl_{chat_id}_{msg_id}_{int(time.time())}")
        os.makedirs(work_dir, exist_ok=True)
        try:
            if action == "txt":
                update_status("⏳ Membuat file teks metadata...")
                txt_path = os.path.join(work_dir, f"{safe_title}_info.txt")
                with open(txt_path, "w", encoding="utf-8") as f:
                    f.write(f"JUDUL:\n{title}\n\n" + "=" * 40 + "\n")
                    f.write(f"DESKRIPSI:\n{info.get('description', '')}\n\n" + "=" * 40 + "\n")
                    f.write(f"TAG / KEYWORDS:\n{', '.join(info.get('tags') or [])}\n")
                with open(txt_path, "rb") as doc:
                    bot.send_document(chat_id, doc, caption=f"📄 Metadata: *{escape_md(title)}*", parse_mode="Markdown")
                update_status("✅ File `.txt` berhasil dikirim!")

            elif action == "thm":
                update_status("⏳ Mengunduh Thumbnail HD (16:9)...")
                thm_path = download_thumbnail_16_9(info, session.get("thumb_url"), work_dir, f"{safe_title}_HD.jpg")
                if not thm_path:
                    raise FileNotFoundError("Thumbnail tidak tersedia.")
                with open(thm_path, "rb") as doc:
                    bot.send_document(chat_id, doc, caption=f"🖼️ Thumbnail HD (16:9): *{escape_md(title)}*", parse_mode="Markdown")
                update_status("✅ Thumbnail HD (16:9) berhasil dikirim!")

            elif action == "aud":
                update_status("📥 Mengunduh Audio MP3...", keep_markup=False)
                ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
                ydl_opts.update({
                    "format": "bestaudio/best",
                    "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
                    "progress_hooks": [make_progress_hook(lambda t: update_status(t, False), "📥 Mengunduh Audio")],
                    "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
                })
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])
                file_path = os.path.join(work_dir, os.listdir(work_dir)[0])
                stop_ev, anim_t = start_telegram_upload_animation(chat_id, lambda t: update_status(t, False), f"📤 Mengunggah MP3 ({format_size(os.path.getsize(file_path))})...", "upload_audio")
                try:
                    with open(file_path, "rb") as af:
                        bot.send_audio(chat_id, af, title=title)
                finally:
                    stop_ev.set()
                    anim_t.join(timeout=1)
                safe_delete(chat_id, bot_msg_id)

            elif action == "vid":
                height = param
                update_status(f"📥 Mengunduh Video {height}p...", keep_markup=False)
                ydl_opts = get_ydl_base_opts(use_cookies=session.get("use_cookies", False))
                ydl_opts.update({
                    "format": f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={height}]+bestaudio/best[height<={height}]",
                    "outtmpl": os.path.join(work_dir, f"{safe_title}_{height}p.%(ext)s"),
                    "merge_output_format": "mp4",
                    "progress_hooks": [make_progress_hook(lambda t: update_status(t, False), f"📥 Mengunduh {height}p")],
                })
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    ydl.download([url])
                file_path = os.path.join(work_dir, os.listdir(work_dir)[0])
                sz = format_size(os.path.getsize(file_path))
                stop_ev, anim_t = start_telegram_upload_animation(chat_id, lambda t: update_status(t, False), f"📤 Mengunggah Video {height}p ({sz})...", "upload_video")
                try:
                    with open(file_path, "rb") as vf:
                        bot.send_video(chat_id, vf, caption=f"🎬 *{escape_md(title)}*\n⚙️ Kualitas: {height}p ({sz})", parse_mode="Markdown", supports_streaming=True)
                finally:
                    stop_ev.set()
                    anim_t.join(timeout=1)
                safe_delete(chat_id, bot_msg_id)

        except Exception as e:
            update_status(f"❌ Terjadi kesalahan:\n`{strip_ansi(e)[:250]}`", keep_markup=True)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    if action in ("txt", "thm"):
        threading.Thread(target=download_job, daemon=True).start()
    else:
        run_in_queue(lambda t: update_status(t, False), download_job, queue_label=f"DL {title[:20]}")


setup_bot_commands()
threading.Thread(target=comment_scheduler_loop, daemon=True).start()
print("🚀 Bot YouTube Downloader & Auto-Uploader (Auto-Edit + Auto-Komen Terjadwal) aktif...")
bot.infinity_polling(timeout=60, long_polling_timeout=60)
