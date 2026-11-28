import os
import re
import json
import time
import uuid
import shutil
import asyncio
import logging
import subprocess
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timezone, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

# ==============================================================================
# KONFIGURASI UTAMA
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "ISI_TOKEN_BOT_TELEGRAM_DISINI")
# Masukkan Telegram User ID Anda (pisahkan koma jika lebih dari satu)
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip()]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRET_FILE = os.path.join(BASE_DIR, "client_secret.json")
LEGACY_TOKEN_FILE = os.path.join(BASE_DIR, "token.json")
TOKENS_DIR = os.path.join(BASE_DIR, "tokens")
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
CHANNELS_DB = os.path.join(BASE_DIR, "channels.json")

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

WITA = timezone(timedelta(hours=8))

for d in (TOKENS_DIR, ASSETS_DIR, TEMP_DIR):
    os.makedirs(d, exist_ok=True)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("ZeenYTBot")

# Penyimpanan state per user & antrean lokal
USER_STATE = {}     # {user_id: {"step": ..., "data": ...}}
LOCAL_QUEUE = {}    # {job_id: {"channel_name": ..., "title": ..., "status": ..., "created": ...}}


# ==============================================================================
# UTILITAS KEAMANAN, DATABASE CHANNEL & YOUTUBE API
# ==============================================================================
def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def load_channels() -> dict:
    if not os.path.exists(CHANNELS_DB):
        return {}
    try:
        with open(CHANNELS_DB, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_channels(data: dict):
    with open(CHANNELS_DB, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def get_channel_assets_dir(channel_id: str) -> str:
    path = os.path.join(ASSETS_DIR, channel_id)
    os.makedirs(path, exist_ok=True)
    return path


def get_youtube_service(channel_id: str):
    token_path = os.path.join(TOKENS_DIR, f"{channel_id}.json")
    if not os.path.exists(token_path):
        raise FileNotFoundError(f"Token tidak ditemukan untuk channel {channel_id}")

    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())

    return build("youtube", "v3", credentials=creds)


def fetch_channel_metadata_from_creds(creds: Credentials) -> dict:
    yt = build("youtube", "v3", credentials=creds)
    resp = yt.channels().list(part="snippet,contentDetails", mine=True).execute()
    items = resp.get("items", [])
    if not items:
        raise ValueError("Akun ini tidak memiliki channel YouTube aktif.")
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


def format_channel_label(ch: dict) -> str:
    handle = ch.get("handle", "")
    if handle:
        if not handle.startswith("@"):
            handle = f"@{handle}"
        return f"{ch['title']} ({handle})"
    return ch["title"]


def migrate_legacy_token():
    """Otomatis memindahkan token.json lama ke sistem multi-channel."""
    if not os.path.exists(LEGACY_TOKEN_FILE):
        return
    try:
        creds = Credentials.from_authorized_user_file(LEGACY_TOKEN_FILE, SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        meta = fetch_channel_metadata_from_creds(creds)
        ch_id = meta["id"]
        new_token_path = os.path.join(TOKENS_DIR, f"{ch_id}.json")
        with open(new_token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
        channels = load_channels()
        channels[ch_id] = meta
        save_channels(channels)
        get_channel_assets_dir(ch_id)
        shutil.move(LEGACY_TOKEN_FILE, LEGACY_TOKEN_FILE + ".bak")
        logger.info(f"Migrasi token lama berhasil: {format_channel_label(meta)}")
    except Exception as e:
        logger.warning(f"Gagal migrasi token.json lama: {e}")


# ==============================================================================
# PARSER SEO.TXT (JUDUL, DESKRIPSI, TAG / KEYWORDS)
# ==============================================================================
def parse_seo_text(raw_text: str, extra_tags: list = None) -> dict:
    """Memecah format SEO.txt dengan blok JUDUL:, DESKRIPSI:, TAG / KEYWORDS:."""
    text = raw_text.replace("\r\n", "\n").strip()

    # Hapus garis pemisah =====
    lines = [ln for ln in text.split("\n") if not re.match(r"^\s*={5,}\s*$", ln)]
    cleaned = "\n".join(lines)

    title = ""
    desc = ""
    tags_raw = ""

    m_title = re.search(
        r"JUDUL\s*:\s*(.*?)(?=\n\s*DESKRIPSI\s*:|\n\s*TAG|\Z)",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    m_desc = re.search(
        r"DESKRIPSI\s*:\s*(.*?)(?=\n\s*TAG(?:\s*/\s*KEYWORDS|\s*S)?\s*:|\Z)",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )
    m_tags = re.search(
        r"TAG(?:\s*/\s*KEYWORDS|\s*S)?\s*:\s*(.*)\Z",
        cleaned,
        flags=re.IGNORECASE | re.DOTALL,
    )

    if m_title:
        title = " ".join(m_title.group(1).strip().splitlines()).strip()
    if m_desc:
        desc = m_desc.group(1).strip()
    if m_tags:
        tags_raw = m_tags.group(1).strip()

    # Pengaman batas karakter YouTube API
    if len(title) > 100:
        title = title[:97].rstrip() + "..."
    if len(desc) > 5000:
        desc = desc[:4995].rstrip()

    raw_tag_list = [t.strip() for t in re.split(r"[,\n]+", tags_raw) if t.strip()]
    if extra_tags:
        for et in extra_tags:
            if et.lower() not in [t.lower() for t in raw_tag_list]:
                raw_tag_list.append(et)

    # Batas total karakter tag YouTube <= 500
    final_tags = []
    total_len = 0
    for tag in raw_tag_list:
        tag_clean = tag.replace("<", "").replace(">", "")
        add_len = len(tag_clean) + (2 if " " in tag_clean else 0) + 1
        if total_len + add_len <= 480:
            final_tags.append(tag_clean)
            total_len += add_len
        else:
            break

    return {
        "title": title or "Video Tanpa Judul",
        "description": desc,
        "tags": final_tags,
    }


# ==============================================================================
# ENGINE FFMPEG & YT-DLP
# ==============================================================================
def run_cmd(cmd: list):
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"Command gagal:\n{proc.stderr[-800:]}")
    return proc.stdout


def get_media_info(file_path: str) -> tuple:
    """Mengembalikan (duration_float, has_audio_bool)."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration:stream=codec_type",
        "-of", "json",
        file_path,
    ]
    out = run_cmd(cmd)
    info = json.loads(out)
    dur = float(info.get("format", {}).get("duration", 0.0))
    streams = info.get("streams", [])
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    return dur, has_audio


def download_yt_video(url: str, out_dir: str) -> tuple:
    """Download video landscape 16:9 via yt-dlp. Return (video_path, metadata_dict)."""
    info_cmd = ["yt-dlp", "--dump-single-json", "--no-playlist", url]
    raw_info = json.loads(run_cmd(info_cmd))

    out_tmpl = os.path.join(out_dir, "source.%(ext)s")
    dl_cmd = [
        "yt-dlp",
        "--no-playlist",
        "-f", "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "--merge-output-format", "mp4",
        "-o", out_tmpl,
        url,
    ]
    run_cmd(dl_cmd)

    video_path = os.path.join(out_dir, "source.mp4")
    if not os.path.exists(video_path):
        # Cari file mp4 hasil unduhan
        for fname in os.listdir(out_dir):
            if fname.startswith("source."):
                video_path = os.path.join(out_dir, fname)
                break

    meta = {
        "title": (raw_info.get("title") or "Video Baru")[:100],
        "description": (raw_info.get("description") or "")[:5000],
        "tags": raw_info.get("tags") or [],
    }
    return video_path, meta


def process_video_ffmpeg(
    main_path: str,
    out_path: str,
    mode: str,
    assets_dir: str,
) -> float:
    """
    mode:
      - 'full'    : Intro + Main (Overlay PNG) + Outro
      - 'overlay' : Main (Overlay PNG) saja
      - 'raw'     : Copy langsung tanpa render
    Return: timestamp (detik) untuk mengambil 1 frame preview di tengah video utama.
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

    inputs = []
    filter_parts = []
    concat_labels = []
    idx = 0

    intro_dur = 0.0

    # --- 1. INTRO ---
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
            fade_out_st = max(0.0, intro_dur - 0.5)
            filter_parts.append(
                f"[{in_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"volume=0.7,afade=t=in:st=0:d=0.5,afade=t=out:st={fade_out_st:.2f}:d=0.5[a_intro]"
            )
        else:
            filter_parts.append(
                f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{intro_dur:.2f}[a_intro]"
            )
        concat_labels.append("[v_intro][a_intro]")

    # --- 2. VIDEO UTAMA (+ OVERLAY PNG) ---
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
        filter_parts.append(
            f"[{ov_i}:v]scale=1280:720,format=rgba[ov_scaled]"
        )
        filter_parts.append(
            f"[v_main_base][ov_scaled]overlay=0:0:shortest=0,format=yuv420p[v_main]"
        )
    else:
        filter_parts.append("[v_main_base]copy[v_main]")

    if main_has_audio:
        m_fade_out = max(0.0, main_dur - 0.5)
        filter_parts.append(
            f"[{main_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"afade=t=in:st=0:d=0.3,afade=t=out:st={m_fade_out:.2f}:d=0.5[a_main]"
        )
    else:
        filter_parts.append(
            f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{main_dur:.2f}[a_main]"
        )
    concat_labels.append("[v_main][a_main]")

    # --- 3. OUTRO ---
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
            o_fade_out = max(0.0, outro_dur - 0.5)
            filter_parts.append(
                f"[{out_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"volume=0.7,afade=t=in:st=0:d=0.5,afade=t=out:st={o_fade_out:.2f}:d=0.5[a_outro]"
            )
        else:
            filter_parts.append(
                f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{outro_dur:.2f}[a_outro]"
            )
        concat_labels.append("[v_outro][a_outro]")

    # --- GABUNG SEMUA SEGMEN ---
    n_seg = len(concat_labels)
    if n_seg > 1:
        filter_parts.append(f"{''.join(concat_labels)}concat=n={n_seg}:v=1:a=1[v_out][a_out]")
        v_map, a_map = "[v_out]", "[a_out]"
    else:
        v_map, a_map = "[v_main]", "[a_main]"

    filter_complex = ";".join(filter_parts)

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", v_map,
        "-map", a_map,
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]
    run_cmd(cmd)

    # Titik preview: tengah-tengah video utama
    preview_ts = intro_dur + (main_dur / 2.0)
    return preview_ts


def extract_preview_frame(video_path: str, timestamp: float, out_jpg: str):
    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{timestamp:.2f}",
        "-i", video_path,
        "-frames:v", "1",
        "-q:v", "2",
        out_jpg,
    ]
    run_cmd(cmd)


def crop_square_image(src_path: str, dst_path: str):
    """Auto-crop gambar menjadi 1:1 (1000x1000 JPG) untuk cover Podcast YouTube."""
    cmd = [
        "ffmpeg", "-y",
        "-i", src_path,
        "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=1000:1000",
        "-q:v", "2",
        dst_path,
    ]
    run_cmd(cmd)


# ==============================================================================
# OPERASI YOUTUBE API (UPLOAD, PODCAST, JADWAL)
# ==============================================================================
def upload_to_youtube(
    channel_id: str,
    video_path: str,
    title: str,
    description: str,
    tags: list,
    category_id: str = "20",
    privacy_status: str = "public",
    publish_at_iso: str = None,
    playlist_id: str = None,
) -> str:
    yt = get_youtube_service(channel_id)

    status_body = {"privacyStatus": privacy_status}
    if publish_at_iso:
        status_body["privacyStatus"] = "private"
        status_body["publishAt"] = publish_at_iso

    body = {
        "snippet": {
            "title": title[:100],
            "description": description[:5000],
            "tags": tags,
            "categoryId": category_id,
        },
        "status": status_body,
    }

    media = MediaFileUpload(video_path, chunksize=4 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    while response is None:
        _, response = req.next_chunk()

    video_id = response["id"]

    # Masukkan ke Podcast / Playlist jika dipilih
    if playlist_id:
        try:
            yt.playlistItems().insert(
                part="snippet",
                body={
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {
                            "kind": "youtube#video",
                            "videoId": video_id,
                        },
                    }
                },
            ).execute()
        except Exception as e:
            logger.error(f"Gagal memasukkan video ke playlist {playlist_id}: {e}")

    return video_id


def list_channel_playlists(channel_id: str) -> list:
    yt = get_youtube_service(channel_id)
    resp = yt.playlists().list(
        part="snippet,status",
        mine=True,
        maxResults=25,
    ).execute()
    result = []
    for item in resp.get("items", []):
        is_podcast = item.get("status", {}).get("podcastStatus") == "enabled"
        result.append({
            "id": item["id"],
            "title": item["snippet"]["title"],
            "is_podcast": is_podcast,
        })
    return result


def create_youtube_podcast(channel_id: str, title: str, description: str, thumb_jpg: str) -> dict:
    yt = get_youtube_service(channel_id)
    # 1. Buat Playlist
    pl = yt.playlists().insert(
        part="snippet,status",
        body={
            "snippet": {"title": title[:150], "description": description[:5000]},
            "status": {"privacyStatus": "public"},
        },
    ).execute()
    pl_id = pl["id"]

    # 2. Unggah Cover 1:1
    img_note = "Cover 1:1 terpasang."
    try:
        media = MediaFileUpload(thumb_jpg, mimetype="image/jpeg")
        yt.playlistImages().insert(
            part="snippet",
            body={"snippet": {"playlistId": pl_id, "type": "hero"}},
            media_body=media,
        ).execute()
    except Exception as e:
        img_note = f"Cover gagal otomatis ({e})"

    # 3. Aktifkan Status Podcast
    pod_note = "Status Podcast aktif."
    try:
        yt.playlists().update(
            part="status",
            body={
                "id": pl_id,
                "status": {
                    "privacyStatus": "public",
                    "podcastStatus": "enabled",
                },
            },
        ).execute()
    except Exception as e:
        pod_note = f"Playlist dibuat, tapi aktivasi Podcast butuh cek Studio ({e})"

    return {"id": pl_id, "img_note": img_note, "pod_note": pod_note}


def fetch_scheduled_videos(channel_id: str, ch_info: dict) -> list:
    """Ambil video berstatus scheduled (publishAt) dengan biaya ~2 unit kuota."""
    yt = get_youtube_service(channel_id)
    uploads_pl = ch_info.get("uploads_playlist")
    if not uploads_pl:
        resp = yt.channels().list(part="contentDetails", mine=True).execute()
        uploads_pl = resp["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

    pl_resp = yt.playlistItems().list(
        part="contentDetails",
        playlistId=uploads_pl,
        maxResults=25,
    ).execute()
    vid_ids = [it["contentDetails"]["videoId"] for it in pl_resp.get("items", [])]
    if not vid_ids:
        return []

    v_resp = yt.videos().list(
        part="snippet,status",
        id=",".join(vid_ids),
    ).execute()

    scheduled = []
    for v in v_resp.get("items", []):
        pub_at = v.get("status", {}).get("publishAt")
        if pub_at:
            dt_utc = datetime.fromisoformat(pub_at.replace("Z", "+00:00"))
            dt_wita = dt_utc.astimezone(WITA)
            if dt_wita > datetime.now(WITA):
                scheduled.append({
                    "id": v["id"],
                    "title": v["snippet"]["title"],
                    "publish_wita": dt_wita,
                    "channel": format_channel_label(ch_info),
                })
    scheduled.sort(key=lambda x: x["publish_wita"])
    return scheduled


# ==============================================================================
# KEYBOARD MENU UTAMA
# ==============================================================================
def main_menu_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📺 Kelola Channel", callback_data="menu:channel"),
            InlineKeyboardButton("⚙️ Kelola Aset", callback_data="menu:aset"),
        ],
        [
            InlineKeyboardButton("🎙 Kelola Podcast", callback_data="menu:podcast"),
            InlineKeyboardButton("📅 Jadwal & Antrean", callback_data="menu:jadwal:all"),
        ],
    ])


# ==============================================================================
# HANDLER COMMAND
# ==============================================================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    USER_STATE.pop(update.effective_user.id, None)
    channels = load_channels()
    text = (
        "🚀 **ZEEN YT Bot — Multi-Channel & Auto-Edit**\n\n"
        f"📺 Channel terdaftar: **{len(channels)}**\n\n"
        "• Kirim **Link YouTube** untuk Download / Auto-Edit & Upload.\n"
        "• Atau kirim langsung **Video Mentahan (≤20MB)** ke chat ini.\n"
        "• Gunakan tombol di bawah untuk pengaturan."
    )
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard())


async def cmd_addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await start_add_channel_flow(update.effective_user.id, update.message.reply_text)


async def cmd_aset(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await show_asset_channel_selector(update.message.reply_text)


async def cmd_podcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    await show_podcast_channel_selector(update.message.reply_text)


async def cmd_jadwal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    msg = await update.message.reply_text("⏳ Mengambil data jadwal tayang...")
    await render_jadwal_message(msg.edit_text, filter_ch="all")


# ==============================================================================
# FLOW: KELOLA CHANNEL & OAUTH VIA IPHONE
# ==============================================================================
async def show_channel_menu(edit_or_reply):
    channels = load_channels()
    lines = ["📺 **Daftar Channel Terdaftar:**\n"]
    buttons = []
    if not channels:
        lines.append("_Belum ada channel terhubung._")
    else:
        for cid, ch in channels.items():
            lines.append(f"• {format_channel_label(ch)}")
            buttons.append([
                InlineKeyboardButton(f"🗑 Hapus {ch['title']}", callback_data=f"ch:del:{cid}")
            ])
    buttons.append([
        InlineKeyboardButton("➕ Tambah Channel (OAuth)", callback_data="ch:add"),
        InlineKeyboardButton("🔄 Refresh Nama", callback_data="ch:refresh"),
    ])
    buttons.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="menu:home")])
    await edit_or_reply("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))


async def start_add_channel_flow(user_id: int, send_fn):
    if not os.path.exists(CLIENT_SECRET_FILE):
        await send_fn("❌ File `client_secret.json` tidak ditemukan di folder bot.", parse_mode="Markdown")
        return

    flow = Flow.from_client_secrets_file(
        CLIENT_SECRET_FILE,
        scopes=SCOPES,
        redirect_uri="http://localhost",
    )
    auth_url, _ = flow.authorization_url(
        prompt="consent",
        access_type="offline",
        include_granted_scopes="true",
    )
    USER_STATE[user_id] = {"step": "await_oauth_url", "flow": flow}
    text = (
        "🔐 **Tambah Channel YouTube Baru (via Safari iPhone / Browser)**\n\n"
        f"1️⃣ Buka link ini:\n{auth_url}\n\n"
        "2️⃣ Login akun Google Anda lalu **pilih Channel/Brand Account** yang diinginkan → klik **Izinkan (Allow)**.\n"
        "3️⃣ Browser akan membuka halaman `localhost` yang error (*itu normal*).\n"
        "4️⃣ **Salin seluruh URL** dari address bar browser tersebut, lalu kirim ke chat ini."
    )
    await send_fn(
        text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="cancel_state")]]),
    )


# ==============================================================================
# FLOW: KELOLA ASET
# ==============================================================================
async def show_asset_channel_selector(send_fn):
    channels = load_channels()
    if not channels:
        await send_fn("❌ Belum ada channel. Tambahkan dulu lewat /addchannel.")
        return
    kb = [
        [InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"aset:ch:{cid}")]
        for cid, ch in channels.items()
    ]
    kb.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="menu:home")])
    await send_fn("⚙️ **Kelola Aset** — Pilih channel:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))


async def show_asset_status(send_fn, channel_id: str):
    channels = load_channels()
    ch = channels.get(channel_id)
    if not ch:
        await send_fn("❌ Channel tidak ditemukan.")
        return
    adir = get_channel_assets_dir(channel_id)
    has_intro = os.path.exists(os.path.join(adir, "intro.mp4"))
    has_outro = os.path.exists(os.path.join(adir, "outro.mp4"))
    has_ov = os.path.exists(os.path.join(adir, "overlay.png"))

    text = (
        f"⚙️ **Aset — {format_channel_label(ch)}**\n\n"
        f"🎬 Intro (`intro.mp4`): {'✅ Tersedia' if has_intro else '❌ Belum ada'}\n"
        f"🎞 Outro (`outro.mp4`): {'✅ Tersedia' if has_outro else '❌ Belum ada'}\n"
        f"🖼 Overlay (`overlay.png`): {'✅ Tersedia' if has_ov else '❌ Belum ada'}\n\n"
        "_Tips: Kirim Overlay PNG sebagai **File/Document** agar transparansi tidak hilang._"
    )
    kb = [
        [
            InlineKeyboardButton("⬆️ Set Intro", callback_data=f"aset:set:{channel_id}:intro"),
            InlineKeyboardButton("⬆️ Set Outro", callback_data=f"aset:set:{channel_id}:outro"),
        ],
        [
            InlineKeyboardButton("⬆️ Set Overlay PNG", callback_data=f"aset:set:{channel_id}:overlay"),
            InlineKeyboardButton("🗑 Hapus Semua Aset", callback_data=f"aset:clear:{channel_id}"),
        ],
        [InlineKeyboardButton("⬅️ Pilih Channel Lain", callback_data="menu:aset")],
    ]
    await send_fn(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))


# ==============================================================================
# FLOW: KELOLA PODCAST
# ==============================================================================
async def show_podcast_channel_selector(send_fn):
    channels = load_channels()
    if not channels:
        await send_fn("❌ Belum ada channel terdaftar.")
        return
    kb = [
        [InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"pod:ch:{cid}")]
        for cid, ch in channels.items()
    ]
    kb.append([InlineKeyboardButton("⬅️ Menu Utama", callback_data="menu:home")])
    await send_fn("🎙 **Kelola Podcast** — Pilih channel:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))


async def show_podcast_list(send_fn, channel_id: str):
    channels = load_channels()
    ch = channels.get(channel_id)
    try:
        playlists = await asyncio.to_thread(list_channel_playlists, channel_id)
    except Exception as e:
        await send_fn(f"❌ Gagal memuat playlist/podcast: {e}")
        return

    lines = [f"🎙 **Podcast & Playlist — {format_channel_label(ch)}**\n"]
    if not playlists:
        lines.append("_Belum ada playlist/podcast di channel ini._")
    else:
        for p in playlists:
            badge = "🎙 [Podcast]" if p["is_podcast"] else "📂 [Playlist]"
            lines.append(f"• {badge} {p['title']}")

    kb = [
        [InlineKeyboardButton("➕ Buat Podcast Baru", callback_data=f"pod:new:{channel_id}")],
        [InlineKeyboardButton("⬅️ Pilih Channel Lain", callback_data="menu:podcast")],
    ]
    await send_fn("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))


# ==============================================================================
# FLOW: JADWAL & ANTREAN (/jadwal)
# ==============================================================================
async def render_jadwal_message(edit_fn, filter_ch: str = "all"):
    channels = load_channels()
    target_channels = channels if filter_ch == "all" else {k: v for k, v in channels.items() if k == filter_ch}

    all_scheduled = []
    errors = []
    for cid, ch in target_channels.items():
        try:
            items = await asyncio.to_thread(fetch_scheduled_videos, cid, ch)
            all_scheduled.extend(items)
        except Exception as e:
            errors.append(f"{ch['title']}: {e}")

    all_scheduled.sort(key=lambda x: x["publish_wita"])
    now_wita = datetime.now(WITA)

    lines = ["📅 **Jadwal Tayang YouTube (WITA)**\n"]
    if not all_scheduled:
        lines.append("_Tidak ada video yang dijadwalkan tayang._")
    else:
        for item in all_scheduled[:15]:
            diff = item["publish_wita"] - now_wita
            hours = int(diff.total_seconds() // 3600)
            mins = int((diff.total_seconds() % 3600) // 60)
            t_str = item["publish_wita"].strftime("%d %b %Y, %H:%M WITA")
            lines.append(
                f"• **{item['title'][:55]}**\n"
                f"  📺 {item['channel']} | 🕒 `{t_str}` ({hours}j {mins}m lagi)"
            )

    lines.append("\n⚙️ **Antrean Lokal (Redfinger)**")
    if not LOCAL_QUEUE:
        lines.append("_Tidak ada proses aktif._")
    else:
        for jid, job in LOCAL_QUEUE.items():
            lines.append(f"• `{jid[:6]}` | {job['channel_name']} — {job['status']}")

    if errors:
        lines.append("\n⚠️ _Catatan error: " + "; ".join(errors) + "_")

    kb = [[InlineKeyboardButton("📋 Semua", callback_data="menu:jadwal:all")]]
    ch_row = []
    for cid, ch in channels.items():
        ch_row.append(InlineKeyboardButton(ch["title"][:15], callback_data=f"menu:jadwal:{cid}"))
        if len(ch_row) == 2:
            kb.append(ch_row)
            ch_row = []
    if ch_row:
        kb.append(ch_row)

    kb.append([
        InlineKeyboardButton("🔄 Refresh", callback_data=f"menu:jadwal:{filter_ch}"),
        InlineKeyboardButton("⬅️ Menu Utama", callback_data="menu:home"),
    ])

    await edit_fn("\n".join(lines), parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))


# ==============================================================================
# HANDLER PESAN TEKS, LINK, VIDEO & DOKUMEN
# ==============================================================================
async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    uid = update.effective_user.id
    text = update.message.text.strip()
    state = USER_STATE.get(uid)

    # 1. Menunggu URL OAuth dari Safari iPhone
    if state and state.get("step") == "await_oauth_url":
        try:
            parsed = urlparse(text)
            code = parse_qs(parsed.query).get("code", [None])[0]
            if not code:
                await update.message.reply_text("❌ Parameter `code=` tidak ditemukan di URL. Pastikan salin seluruh URL dari address bar.", parse_mode="Markdown")
                return
            flow: Flow = state["flow"]
            await asyncio.to_thread(flow.fetch_token, code=code)
            creds = flow.credentials
            meta = await asyncio.to_thread(fetch_channel_metadata_from_creds, creds)
            ch_id = meta["id"]
            with open(os.path.join(TOKENS_DIR, f"{ch_id}.json"), "w", encoding="utf-8") as f:
                f.write(creds.to_json())
            channels = load_channels()
            channels[ch_id] = meta
            save_channels(channels)
            get_channel_assets_dir(ch_id)
            USER_STATE.pop(uid, None)
            await update.message.reply_text(
                f"✅ Channel berhasil ditambahkan!\n📺 **{format_channel_label(meta)}**",
                parse_mode="Markdown",
                reply_markup=main_menu_keyboard(),
            )
        except Exception as e:
            await update.message.reply_text(f"❌ Gagal verifikasi OAuth: {e}")
        return

    # 2. Menunggu Judul / Deskripsi Podcast Baru
    if state and state.get("step") == "pod_new_title":
        state["title"] = text
        state["step"] = "pod_new_desc"
        await update.message.reply_text("📝 Sekarang ketik **Deskripsi Podcast**:", parse_mode="Markdown")
        return

    if state and state.get("step") == "pod_new_desc":
        state["desc"] = text
        state["step"] = "pod_new_thumb"
        await update.message.reply_text(
            "🖼 Kirim **Gambar Cover Podcast** (akan otomatis di-crop 1:1 persegi oleh bot).",
            parse_mode="Markdown",
        )
        return

    # 3. Menunggu Jadwal Tayang (WITA)
    if state and state.get("step") == "await_schedule_time":
        try:
            dt = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=WITA)
            if dt <= datetime.now(WITA) + timedelta(minutes=2):
                await update.message.reply_text("❌ Waktu tayang harus minimal 2 menit dari sekarang.")
                return
            state["publish_at_iso"] = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            state["publish_label"] = dt.strftime("%d %b %Y, %H:%M WITA")
            state["step"] = "processing"
            await start_render_and_preview(update.message.reply_text, context, uid)
        except ValueError:
            await update.message.reply_text(
                "❌ Format salah. Gunakan format `YYYY-MM-DD HH:MM` (WITA), contoh: `2026-11-29 19:00`",
                parse_mode="Markdown",
            )
        return

    # 4. Menunggu Teks SEO (bisa paste langsung selain kirim file .txt)
    if state and state.get("step") == "await_seo":
        extra = ["Higgs Games Island", "Higgs Domino"] if state.get("game_preset") == "hgi" else []
        state["seo"] = parse_seo_text(text, extra_tags=extra)
        await ask_schedule_options(update.message.reply_text, uid)
        return

    # 5. Deteksi Link YouTube
    yt_match = re.search(r"(https?://(?:www\.)?(?:youtube\.com|youtu\.be)/\S+)", text)
    if yt_match:
        url = yt_match.group(1)
        USER_STATE[uid] = {
            "step": "link_action",
            "source_type": "link",
            "url": url,
        }
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⬇️ Download", callback_data="link:download"),
                InlineKeyboardButton("⬆️ Upload ke YouTube", callback_data="link:upload"),
            ],
            [InlineKeyboardButton("❌ Batal", callback_data="cancel_state")],
        ])
        await update.message.reply_text(
            f"🔗 **Link YouTube terdeteksi:**\n`{url}`\n\nPilih aksi:",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return

    await update.message.reply_text(
        "Kirim **Link YouTube**, **Video Mentahan (≤20MB)**, atau gunakan menu di bawah:",
        parse_mode="Markdown",
        reply_markup=main_menu_keyboard(),
    )


async def handle_media_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    uid = update.effective_user.id
    msg = update.message
    state = USER_STATE.get(uid)

    # A. Upload Aset Channel (Intro / Outro / Overlay PNG)
    if state and state.get("step") == "await_asset_file":
        ch_id = state["channel_id"]
        asset_type = state["asset_type"]
        adir = get_channel_assets_dir(ch_id)

        tg_file = None
        if asset_type in ("intro", "outro"):
            tg_file = msg.video or msg.document
            dest = os.path.join(adir, f"{asset_type}.mp4")
        else:
            if msg.photo and not msg.document:
                await msg.reply_text("⚠️ Kirim `overlay.png` sebagai **File/Document** (bukan Foto) agar latar transparannya tidak hilang!", parse_mode="Markdown")
                return
            tg_file = msg.document
            dest = os.path.join(adir, "overlay.png")

        if not tg_file:
            await msg.reply_text("❌ Format file tidak sesuai.")
            return

        status_msg = await msg.reply_text("⏳ Menyimpan aset...")
        f_obj = await tg_file.get_file()
        await f_obj.download_to_drive(dest)
        USER_STATE.pop(uid, None)
        await status_msg.edit_text(f"✅ Aset **{asset_type}** berhasil disimpan!", parse_mode="Markdown")
        await show_asset_status(msg.reply_text, ch_id)
        return

    # B. Upload Cover Podcast Baru
    if state and state.get("step") == "pod_new_thumb":
        tg_file = msg.document or (msg.photo[-1] if msg.photo else None)
        if not tg_file:
            await msg.reply_text("❌ Kirim gambar JPG/PNG untuk cover podcast.")
            return
        status_msg = await msg.reply_text("⏳ Memproses cover 1:1 & membuat Podcast di YouTube...")
        job_dir = os.path.join(TEMP_DIR, f"pod_{uuid.uuid4().hex[:6]}")
        os.makedirs(job_dir, exist_ok=True)
        raw_img = os.path.join(job_dir, "raw_img")
        sq_img = os.path.join(job_dir, "cover_1x1.jpg")
        try:
            f_obj = await tg_file.get_file()
            await f_obj.download_to_drive(raw_img)
            await asyncio.to_thread(crop_square_image, raw_img, sq_img)
            res = await asyncio.to_thread(
                create_youtube_podcast,
                state["channel_id"],
                state["title"],
                state["desc"],
                sq_img,
            )
            USER_STATE.pop(uid, None)
            await status_msg.edit_text(
                f"✅ **Podcast Berhasil Dibuat!**\n\n"
                f"🎙 Judul: **{state['title']}**\n"
                f"🆔 ID: `{res['id']}`\n"
                f"• {res['img_note']}\n"
                f"• {res['pod_note']}",
                parse_mode="Markdown",
                reply_markup=main_menu_keyboard(),
            )
        except Exception as e:
            await status_msg.edit_text(f"❌ Gagal membuat Podcast: {e}")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
        return

    # C. Upload File SEO.txt
    if state and state.get("step") == "await_seo" and msg.document:
        f_obj = await msg.document.get_file()
        data = await f_obj.download_as_bytearray()
        raw_txt = data.decode("utf-8", errors="ignore")
        extra = ["Higgs Games Island", "Higgs Domino"] if state.get("game_preset") == "hgi" else []
        state["seo"] = parse_seo_text(raw_txt, extra_tags=extra)
        await msg.reply_text(
            f"✅ `SEO.txt` terbaca!\n"
            f"📌 **Judul:** {state['seo']['title']}\n"
            f"🏷 **Jumlah Tag:** {len(state['seo']['tags'])}",
            parse_mode="Markdown",
        )
        await ask_schedule_options(msg.reply_text, uid)
        return

    # D. Kirim Video Mentahan Langsung dari Telegram (<=20MB)
    video_obj = msg.video or (msg.document if msg.document and (msg.document.mime_type or "").startswith("video/") else None)
    if video_obj:
        if video_obj.file_size and video_obj.file_size > 20 * 1024 * 1024:
            await msg.reply_text("⚠️ Ukuran video melebihi batas 20MB Telegram Bot API. Gunakan link YouTube untuk video besar.")
            return
        job_dir = os.path.join(TEMP_DIR, f"raw_{uuid.uuid4().hex[:6]}")
        os.makedirs(job_dir, exist_ok=True)
        local_vid = os.path.join(job_dir, "source.mp4")
        wait_msg = await msg.reply_text("⏳ Mengunduh video mentahan dari Telegram...")
        f_obj = await video_obj.get_file()
        await f_obj.download_to_drive(local_vid)

        USER_STATE[uid] = {
            "step": "choose_channel",
            "source_type": "telegram_video",
            "job_dir": job_dir,
            "source_path": local_vid,
        }
        await wait_msg.edit_text("✅ Video mentahan diterima!")
        await ask_upload_channel(msg.reply_text)
        return


# ==============================================================================
# FLOW STEP-BY-STEP UPLOAD & AUTO-EDIT
# ==============================================================================
async def ask_upload_channel(send_fn):
    channels = load_channels()
    if not channels:
        await send_fn("❌ Belum ada channel terdaftar. Gunakan /addchannel dulu.")
        return
    kb = [
        [InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"up:ch:{cid}")]
        for cid, ch in channels.items()
    ]
    kb.append([InlineKeyboardButton("❌ Batal", callback_data="cancel_state")])
    await send_fn("📺 **Pilih Channel Tujuan Upload:**", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))


async def ask_schedule_options(send_fn, uid: int):
    USER_STATE[uid]["step"] = "choose_schedule"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🚀 Publik Sekarang", callback_data="up:sched:public"),
            InlineKeyboardButton("🔒 Private", callback_data="up:sched:private"),
        ],
        [InlineKeyboardButton("📅 Jadwalkan (WITA)", callback_data="up:sched:schedule")],
        [InlineKeyboardButton("❌ Batal", callback_data="cancel_state")],
    ])
    await send_fn("🕒 **Pilih Waktu Tayang:**", parse_mode="Markdown", reply_markup=kb)


async def start_render_and_preview(send_fn, context: ContextTypes.DEFAULT_TYPE, uid: int):
    state = USER_STATE.get(uid)
    if not state:
        return

    channels = load_channels()
    ch = channels[state["channel_id"]]
    ch_label = format_channel_label(ch)
    job_id = uuid.uuid4().hex[:8]
    state["job_id"] = job_id

    job_dir = state.get("job_dir") or os.path.join(TEMP_DIR, f"job_{job_id}")
    os.makedirs(job_dir, exist_ok=True)
    state["job_dir"] = job_dir

    LOCAL_QUEUE[job_id] = {
        "channel_name": ch["title"],
        "title": state.get("seo", {}).get("title", "Memproses..."),
        "status": "Menyiapkan video...",
    }

    status_msg = await send_fn(f"⏳ **[{ch_label}]** Menyiapkan bahan video...", parse_mode="Markdown")

    try:
        # 1. Jika dari link, download dulu
        if state["source_type"] == "link":
            LOCAL_QUEUE[job_id]["status"] = "Mengunduh dari YouTube..."
            await status_msg.edit_text(f"⬇️ **[{ch_label}]** Mengunduh video dari link...", parse_mode="Markdown")
            src_path, yt_meta = await asyncio.to_thread(download_yt_video, state["url"], job_dir)
            state["source_path"] = src_path
            if state.get("use_link_meta"):
                extra = ["Higgs Games Island", "Higgs Domino"] if state.get("game_preset") == "hgi" else []
                yt_meta["tags"] = list(dict.fromkeys(yt_meta["tags"] + extra))
                state["seo"] = yt_meta
        else:
            src_path = state["source_path"]

        # 2. Render FFmpeg
        mode = state["edit_mode"]
        out_path = os.path.join(job_dir, "final_output.mp4")
        state["final_path"] = out_path
        adir = get_channel_assets_dir(state["channel_id"])

        mode_label = {"full": "Full Edit (Intro+Overlay+Outro)", "overlay": "Overlay Saja", "raw": "Polos"}[mode]
        LOCAL_QUEUE[job_id]["status"] = f"Rendering ({mode_label})..."
        await status_msg.edit_text(f"🎬 **[{ch_label}]** Memproses video ({mode_label})...", parse_mode="Markdown")

        preview_ts = await asyncio.to_thread(process_video_ffmpeg, src_path, out_path, mode, adir)

        # 3. Ambil 1 Frame Preview dari tengah video utama
        preview_jpg = os.path.join(job_dir, "preview.jpg")
        await asyncio.to_thread(extract_preview_frame, out_path, preview_ts, preview_jpg)

        LOCAL_QUEUE[job_id]["status"] = "Menunggu konfirmasi preview"
        state["step"] = "await_preview_confirm"

        seo = state["seo"]
        sched_info = state.get("publish_label") or state.get("privacy_status", "public").upper()
        caption = (
            f"🖼 **Preview Hasil Edit (Tengah Video Utama)**\n\n"
            f"📺 **Channel:** {ch_label}\n"
            f"🎬 **Mode:** {mode_label}\n"
            f"📌 **Judul:** {seo['title']}\n"
            f"🕒 **Tayang:** {sched_info}\n\n"
            "Jika posisi overlay sudah sesuai, klik **✅ Lanjut Upload**."
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Lanjut Upload", callback_data=f"confirm_up:{job_id}"),
                InlineKeyboardButton("❌ Batal", callback_data=f"cancel_up:{job_id}"),
            ]
        ])
        await status_msg.delete()
        with open(preview_jpg, "rb") as photo:
            await context.bot.send_photo(
                chat_id=uid,
                photo=photo,
                caption=caption,
                parse_mode="Markdown",
                reply_markup=kb,
            )

    except Exception as e:
        LOCAL_QUEUE.pop(job_id, None)
        shutil.rmtree(job_dir, ignore_errors=True)
        USER_STATE.pop(uid, None)
        await status_msg.edit_text(f"❌ Terjadi error saat proses video:\n`{e}`", parse_mode="Markdown")


# ==============================================================================
# HANDLER INLINE KEYBOARD (CALLBACK QUERY + TOAST)
# ==============================================================================
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = query.from_user.id
    if not is_admin(uid):
        await query.answer("Akses ditolak.", show_alert=True)
        return

    data = query.data
    state = USER_STATE.get(uid)

    # --- NAVIGASI MENU UTAMA ---
    if data == "menu:home":
        await query.answer("Menu Utama")
        USER_STATE.pop(uid, None)
        channels = load_channels()
        await query.edit_message_text(
            f"🚀 **ZEEN YT Bot**\n📺 Channel terdaftar: **{len(channels)}**",
            parse_mode="Markdown",
            reply_markup=main_menu_keyboard(),
        )
        return

    if data == "cancel_state":
        await query.answer("Dibatalkan")
        if state and state.get("job_dir"):
            shutil.rmtree(state["job_dir"], ignore_errors=True)
        USER_STATE.pop(uid, None)
        await query.edit_message_text("❌ Proses dibatalkan.", reply_markup=main_menu_keyboard())
        return

    if data == "menu:channel":
        await query.answer("Kelola Channel")
        await show_channel_menu(query.edit_message_text)
        return

    if data == "menu:aset":
        await query.answer("Kelola Aset")
        await show_asset_channel_selector(query.edit_message_text)
        return

    if data == "menu:podcast":
        await query.answer("Kelola Podcast")
        await show_podcast_channel_selector(query.edit_message_text)
        return

    if data.startswith("menu:jadwal:"):
        f_ch = data.split(":")[2]
        await query.answer("Memperbarui jadwal...")
        await render_jadwal_message(query.edit_message_text, filter_ch=f_ch)
        return

    # --- KELOLA CHANNEL ---
    if data == "ch:add":
        await query.answer("Membuat link OAuth...")
        await start_add_channel_flow(uid, query.edit_message_text)
        return

    if data == "ch:refresh":
        await query.answer("Menyegarkan nama channel...")
        channels = load_channels()
        for cid in list(channels.keys()):
            try:
                token_path = os.path.join(TOKENS_DIR, f"{cid}.json")
                creds = Credentials.from_authorized_user_file(token_path, SCOPES)
                meta = await asyncio.to_thread(fetch_channel_metadata_from_creds, creds)
                channels[cid] = meta
            except Exception as e:
                logger.warning(f"Refresh gagal {cid}: {e}")
        save_channels(channels)
        await show_channel_menu(query.edit_message_text)
        return

    if data.startswith("ch:del:"):
        cid = data.split(":")[2]
        channels = load_channels()
        ch_name = channels.pop(cid, {}).get("title", cid)
        save_channels(channels)
        tp = os.path.join(TOKENS_DIR, f"{cid}.json")
        if os.path.exists(tp):
            os.remove(tp)
        await query.answer(f"Channel {ch_name} dihapus.")
        await show_channel_menu(query.edit_message_text)
        return

    # --- KELOLA ASET ---
    if data.startswith("aset:ch:"):
        cid = data.split(":")[2]
        await query.answer("Cek status aset")
        await show_asset_status(query.edit_message_text, cid)
        return

    if data.startswith("aset:set:"):
        _, _, cid, atype = data.split(":")
        USER_STATE[uid] = {"step": "await_asset_file", "channel_id": cid, "asset_type": atype}
        await query.answer(f"Kirim file {atype}")
        extra = "\n⚠️ **Wajib kirim sebagai File/Document** (bukan Foto) agar tetap transparan!" if atype == "overlay" else ""
        await query.edit_message_text(
            f"📤 Silakan kirim file **{atype.upper()}** sekarang.{extra}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="cancel_state")]]),
        )
        return

    if data.startswith("aset:clear:"):
        cid = data.split(":")[2]
        adir = get_channel_assets_dir(cid)
        for fn in ("intro.mp4", "outro.mp4", "overlay.png"):
            fp = os.path.join(adir, fn)
            if os.path.exists(fp):
                os.remove(fp)
        await query.answer("Semua aset channel dihapus!")
        await show_asset_status(query.edit_message_text, cid)
        return

    # --- KELOLA PODCAST ---
    if data.startswith("pod:ch:"):
        cid = data.split(":")[2]
        await query.answer("Memuat daftar podcast...")
        await show_podcast_list(query.edit_message_text, cid)
        return

    if data.startswith("pod:new:"):
        cid = data.split(":")[2]
        USER_STATE[uid] = {"step": "pod_new_title", "channel_id": cid}
        await query.answer("Buat Podcast Baru")
        await query.edit_message_text(
            "🎙 **Buat Podcast Baru**\n\nKetik **Judul Podcast**:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="cancel_state")]]),
        )
        return

    # --- ALUR LINK YOUTUBE ---
    if data == "link:download" and state:
        await query.answer("Mengunduh video...")
        await query.edit_message_text("⬇️ Sedang mengunduh video via `yt-dlp`...", parse_mode="Markdown")
        job_dir = os.path.join(TEMP_DIR, f"dl_{uuid.uuid4().hex[:6]}")
        os.makedirs(job_dir, exist_ok=True)
        try:
            vid_path, meta = await asyncio.to_thread(download_yt_video, state["url"], job_dir)
            size_mb = os.path.getsize(vid_path) / (1024 * 1024)
            if size_mb > 49.5:
                await query.edit_message_text(f"⚠️ Video berukuran {size_mb:.1f} MB (melebihi batas kirim bot 50 MB).")
            else:
                await query.edit_message_text(f"📤 Mengirim video ({size_mb:.1f} MB)...")
                with open(vid_path, "rb") as vf:
                    await context.bot.send_video(chat_id=uid, video=vf, caption=f"🎬 {meta['title']}")
                await query.delete_message()
        except Exception as e:
            await query.edit_message_text(f"❌ Gagal download: {e}")
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
            USER_STATE.pop(uid, None)
        return

    if data == "link:upload" and state:
        await query.answer("Pilih channel tujuan")
        await ask_upload_channel(query.edit_message_text)
        return

    # --- ALUR UPLOAD: CHANNEL -> MODE EDIT -> KATEGORI -> PODCAST -> SEO -> JADWAL ---
    if data.startswith("up:ch:") and state:
        cid = data.split(":")[2]
        state["channel_id"] = cid
        await query.answer("Channel dipilih")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎬 Full Edit (Intro + Overlay + Outro)", callback_data="up:mode:full")],
            [InlineKeyboardButton("🖼 Overlay Saja", callback_data="up:mode:overlay")],
            [InlineKeyboardButton("⚡ Langsung Upload (Polos)", callback_data="up:mode:raw")],
            [InlineKeyboardButton("❌ Batal", callback_data="cancel_state")],
        ])
        await query.edit_message_text("🛠 **Pilih Mode Edit:**", parse_mode="Markdown", reply_markup=kb)
        return

    if data.startswith("up:mode:") and state:
        state["edit_mode"] = data.split(":")[2]
        await query.answer("Mode edit dipilih")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎮 Game (Higgs Games Island)", callback_data="up:cat:20:hgi")],
            [InlineKeyboardButton("🎮 Game Lainnya", callback_data="up:cat:20:other")],
            [
                InlineKeyboardButton("🎬 Hiburan", callback_data="up:cat:24:none"),
                InlineKeyboardButton("👤 Blog & Orang", callback_data="up:cat:22:none"),
            ],
            [InlineKeyboardButton("❌ Batal", callback_data="cancel_state")],
        ])
        await query.edit_message_text("📂 **Pilih Kategori Video:**", parse_mode="Markdown", reply_markup=kb)
        return

    if data.startswith("up:cat:") and state:
        _, _, cat_id, preset = data.split(":")
        state["category_id"] = cat_id
        state["game_preset"] = preset
        await query.answer("Memuat daftar Podcast/Playlist...")
        try:
            pls = await asyncio.to_thread(list_channel_playlists, state["channel_id"])
        except Exception:
            pls = []
        kb = []
        for p in pls[:10]:
            icon = "🎙" if p["is_podcast"] else "📂"
            kb.append([InlineKeyboardButton(f"{icon} {p['title'][:30]}", callback_data=f"up:pl:{p['id']}")])
        kb.append([InlineKeyboardButton("⏭ Lewati (Tanpa Podcast/Playlist)", callback_data="up:pl:none")])
        await query.edit_message_text("🎙 **Masukkan ke Podcast / Playlist?**", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
        return

    if data.startswith("up:pl:") and state:
        pl_id = data.split(":")[2]
        state["playlist_id"] = None if pl_id == "none" else pl_id
        state["step"] = "await_seo"
        await query.answer("Kirim SEO.txt")

        kb = []
        if state["source_type"] == "link":
            kb.append([InlineKeyboardButton("🤖 Pakai Judul & Deskripsi Asli Link", callback_data="up:seo:auto")])
        kb.append([InlineKeyboardButton("❌ Batal", callback_data="cancel_state")])

        await query.edit_message_text(
            "📄 **Kirim File `SEO.txt`** (atau tempel langsung teks format `JUDUL: / DESKRIPSI: / TAG:` di chat).",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return

    if data == "up:seo:auto" and state:
        state["use_link_meta"] = True
        await query.answer("Pakai metadata asli link")
        await ask_schedule_options(query.edit_message_text, uid)
        return

    if data.startswith("up:sched:") and state:
        sched = data.split(":")[2]
        if sched == "schedule":
            state["step"] = "await_schedule_time"
            await query.answer("Masukkan waktu tayang WITA")
            await query.edit_message_text(
                "📅 Ketik jadwal tayang dalam **WITA** dengan format:\n`YYYY-MM-DD HH:MM`\n\nContoh: `2026-11-29 19:00`",
                parse_mode="Markdown",
            )
            return
        state["privacy_status"] = sched
        state["publish_at_iso"] = None
        await query.answer("Memulai render & preview...")
        await start_render_and_preview(query.edit_message_text, context, uid)
        return

    # --- KONFIRMASI PREVIEW -> UPLOAD KE YOUTUBE ---
    if data.startswith("confirm_up:") and state:
        job_id = data.split(":")[1]
        await query.answer("Mulai upload ke YouTube!")
        LOCAL_QUEUE[job_id]["status"] = "Mengunggah ke YouTube..."
        await query.edit_message_caption(caption="⬆️ **Sedang mengunggah video ke YouTube...**", parse_mode="Markdown")
        try:
            seo = state["seo"]
            video_id = await asyncio.to_thread(
                upload_to_youtube,
                state["channel_id"],
                state["final_path"],
                seo["title"],
                seo["description"],
                seo["tags"],
                state.get("category_id", "20"),
                state.get("privacy_status", "public"),
                state.get("publish_at_iso"),
                state.get("playlist_id"),
            )
            yt_url = f"https://youtu.be/{video_id}"
            studio_url = f"https://studio.youtube.com/video/{video_id}/edit"
            game_hint = "\n🎮 _Klik tombol YouTube Studio di bawah untuk menautkan kartu game Higgs Games Island._" if state.get("game_preset") == "hgi" else ""

            kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("▶️ Buka Video", url=yt_url),
                    InlineKeyboardButton("🛠 YouTube Studio", url=studio_url),
                ],
                [InlineKeyboardButton("🏠 Menu Utama", callback_data="menu:home")],
            ])
            await query.edit_message_caption(
                caption=f"✅ **Upload Berhasil!**\n\n📌 **{seo['title']}**\n🔗 {yt_url}{game_hint}",
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except HttpError as e:
            await query.edit_message_caption(caption=f"❌ YouTube API Error:\n`{e}`", parse_mode="Markdown")
        except Exception as e:
            await query.edit_message_caption(caption=f"❌ Gagal upload:\n`{e}`", parse_mode="Markdown")
        finally:
            LOCAL_QUEUE.pop(job_id, None)
            if state.get("job_dir"):
                shutil.rmtree(state["job_dir"], ignore_errors=True)
            USER_STATE.pop(uid, None)
        return

    if data.startswith("cancel_up:"):
        job_id = data.split(":")[1]
        await query.answer("Upload dibatalkan")
        LOCAL_QUEUE.pop(job_id, None)
        if state and state.get("job_dir"):
            shutil.rmtree(state["job_dir"], ignore_errors=True)
        USER_STATE.pop(uid, None)
        await query.edit_message_caption(caption="❌ Upload dibatalkan dan file sementara telah dibersihkan.")
        return


# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================
def main():
    migrate_legacy_token()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("addchannel", cmd_addchannel))
    app.add_handler(CommandHandler("aset", cmd_aset))
    app.add_handler(CommandHandler("podcast", cmd_podcast))
    app.add_handler(CommandHandler("jadwal", cmd_jadwal))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL | filters.PHOTO, handle_media_message))

    logger.info("ZEEN YT Bot aktif...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
