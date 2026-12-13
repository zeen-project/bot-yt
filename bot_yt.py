import os
import re
import sys
import json
import time
import uuid
import shutil
import zipfile
import tempfile
import subprocess
import threading
from contextlib import contextmanager
import requests
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta, timezone

import telebot
from telebot import apihelper
from telebot.handler_backends import BaseMiddleware, CancelUpdate
from telebot.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeChat,
)
from dotenv import load_dotenv
import yt_dlp
from bot_restore import (
    RestoreArchiveError,
    apply_restore_plan,
    discard_restore_plan,
    prepare_restore_archive,
)

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
import httplib2
import google_auth_httplib2
try:
    import socks
except ImportError:
    socks = None

load_dotenv()

# ==============================================================================
# KONFIGURASI UTAMA (MEMBACA .env & LOCAL BOT API 2 GB)
# ==============================================================================
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ALLOWED_GROUP_ID = int(os.getenv("ALLOWED_GROUP_ID", "0"))
ALLOWED_TOPIC_ID = int(os.getenv("ALLOWED_TOPIC_ID", "0"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIENT_SECRET_FILE = os.path.join(BASE_DIR, "client_secret.json")
LEGACY_TOKEN_FILE = os.path.join(BASE_DIR, "token.json")
CONFIG_FILE = os.path.join(BASE_DIR, "bot_config.json")
CHANNELS_DB = os.path.join(BASE_DIR, "channels.json")
PENDING_COMMENTS_FILE = os.path.join(BASE_DIR, "pending_comments.json")
QUOTA_FILE = os.path.join(BASE_DIR, "quota_usage.json")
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
TZ_OFFSET = 7
TZ_LABEL = "WIB"
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET))
PT_TZ = timezone(timedelta(hours=-8))
SESSION_TTL_SEC = 24 * 3600

# Maksimal proses berat berjalan bersamaan di VPS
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

USE_LOCAL_BOT_API = os.getenv("USE_LOCAL_BOT_API", "1").strip().lower() not in ("0", "false", "no")
LOCAL_BOT_API_URL = os.getenv("LOCAL_BOT_API_URL", "http://localhost:8081").rstrip("/")
if USE_LOCAL_BOT_API:
    apihelper.API_URL = f"{LOCAL_BOT_API_URL}/bot{{0}}/{{1}}"
    apihelper.FILE_URL = f"{LOCAL_BOT_API_URL}/file/bot{{0}}/{{1}}"
apihelper.READ_TIMEOUT = 600
apihelper.CONNECT_TIMEOUT = 60

bot = telebot.TeleBot(BOT_TOKEN, use_class_middlewares=True)


def get_admin_notify_chat_id():
    ch = bot_config.get("admin_notify_chat")
    if ch in (ADMIN_ID, ALLOWED_GROUP_ID) and ch != 0:
        return ch
    return ADMIN_ID


def set_admin_notify_chat(chat_id):
    if chat_id not in (ADMIN_ID, ALLOWED_GROUP_ID) or chat_id == 0:
        return
    if bot_config.get("admin_notify_chat") != chat_id:
        bot_config["admin_notify_chat"] = chat_id
        save_config(bot_config)


def is_allowed_chat_context(chat, thread_id=None, user_id=None):
    """Izinkan private chat (untuk admin & teman) atau topik khusus di grup target (khusus admin)."""
    if chat is None:
        return False
    if chat.type == "private":
        return True
    if user_id != ADMIN_ID:
        return False
    if ALLOWED_GROUP_ID == 0 or chat.id != ALLOWED_GROUP_ID:
        return False
    if ALLOWED_TOPIC_ID != 0 and (thread_id or 0) != ALLOWED_TOPIC_ID:
        return False
    return True


def _wrap_thread_send(method):
    def wrapped(chat_id, *args, **kwargs):
        if ALLOWED_GROUP_ID != 0 and ALLOWED_TOPIC_ID != 0 and chat_id == ALLOWED_GROUP_ID:
            kwargs.setdefault("message_thread_id", ALLOWED_TOPIC_ID)
        return method(chat_id, *args, **kwargs)
    return wrapped


for _send_method in ("send_message", "send_photo", "send_video", "send_document", "send_audio", "send_chat_action"):
    setattr(bot, _send_method, _wrap_thread_send(getattr(bot, _send_method)))


class TopicFilterMiddleware(BaseMiddleware):
    def __init__(self):
        super().__init__()
        self.update_sensitive = True
        self.update_types = ["message", "callback_query"]

    def pre_process_message(self, message, data):
        uid = message.from_user.id if message.from_user else None
        if not is_allowed_chat_context(message.chat, getattr(message, "message_thread_id", None), uid):
            return CancelUpdate()
        if uid == ADMIN_ID:
            set_admin_notify_chat(message.chat.id)

    def post_process_message(self, message, data, exception):
        pass

    def pre_process_callback_query(self, call, data):
        msg = call.message
        uid = call.from_user.id if call.from_user else None
        if not msg or not is_allowed_chat_context(msg.chat, getattr(msg, "message_thread_id", None), uid):
            return CancelUpdate()
        if uid == ADMIN_ID:
            set_admin_notify_chat(msg.chat.id)

    def post_process_callback_query(self, call, data, exception):
        pass


bot.setup_middleware(TopicFilterMiddleware())

user_sessions = {}
pending_input = {}
pending_requests = {}
pending_channels = {}
preview_jobs = {}
local_queue = {}

config_lock = threading.Lock()
channels_lock = threading.Lock()
comments_lock = threading.Lock()
quota_lock = threading.Lock()
task_lock = threading.Lock()
state_lock = threading.RLock()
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
        "channel_templates": {},
        "channel_proxies": {},
        "oauth_proxies": {},
        "oauth_clients": {},
        "default_category": "20",
        "default_channel": "",
        "auto_backup_enabled": True,
        "last_auto_backup_ts": 0,
        "schedule_slots": ["12:00", "19:00"],
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                default_cfg.update(data)
        except Exception:
            pass
    if not isinstance(default_cfg.get("channel_templates"), dict):
        default_cfg["channel_templates"] = {}
    if not isinstance(default_cfg.get("channel_proxies"), dict):
        default_cfg["channel_proxies"] = {}
    if not isinstance(default_cfg.get("oauth_proxies"), dict):
        default_cfg["oauth_proxies"] = {}
    if not isinstance(default_cfg.get("oauth_clients"), dict):
        default_cfg["oauth_clients"] = {}
    return default_cfg


def get_channel_template(channel_id, kind):
    """Ambil template per channel (desc/comment) dengan fallback ke template global."""
    ct = bot_config.get("channel_templates", {}).get(channel_id or "", {})
    val = ct.get(kind, "")
    if val:
        return val
    return bot_config.get("desc_template" if kind == "desc" else "comment_template", "")


def set_channel_template(channel_id, kind, value):
    if not channel_id or channel_id == "global":
        bot_config["desc_template" if kind == "desc" else "comment_template"] = value
    else:
        ct = bot_config.setdefault("channel_templates", {})
        entry = ct.setdefault(channel_id, {})
        entry[kind] = value
    save_config(bot_config)

def normalize_proxy_url(raw):
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Proxy tidak boleh kosong.")
    if "://" not in text:
        parts = text.split(":")
        if len(parts) == 2:
            host, port_s = parts
            text = f"http://{host.strip()}:{port_s.strip()}"
        elif len(parts) == 4:
            host, port_s, user_s, pass_s = parts
            text = f"http://{user_s.strip()}:{pass_s.strip()}@{host.strip()}:{port_s.strip()}"
        else:
            raise ValueError("Format proxy tidak dikenali. Gunakan http://user:pass@ip:port, socks5://user:pass@ip:port, atau ip:port:user:pass.")
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https", "socks5", "socks5h", "socks4"):
        raise ValueError("Protokol proxy harus http, https, socks5, socks5h, atau socks4.")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("Host/IP proxy tidak valid.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Port proxy harus angka 1-65535.") from exc
    if not port or port < 1 or port > 65535:
        raise ValueError("Port proxy harus antara 1 dan 65535.")
    auth = ""
    if parsed.username is not None:
        auth = parsed.username
        if parsed.password is not None:
            auth += f":{parsed.password}"
        auth += "@"
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{scheme}://{auth}{host_fmt}:{port}"


def mask_proxy_url(proxy_url):
    if not proxy_url:
        return "Langsung (IP VPS)"
    try:
        parsed = urlparse(proxy_url)
        host = parsed.hostname or ""
        host_fmt = f"[{host}]" if ":" in host else host
        port = parsed.port
        auth = ""
        if parsed.username is not None:
            auth = f"{parsed.username}:***@" if parsed.password is not None else f"{parsed.username}@"
        return f"{parsed.scheme}://{auth}{host_fmt}:{port}"
    except Exception:
        return "***"


def get_oauth_proxy(oauth_key):
    if not oauth_key:
        return ""
    op = bot_config.get("oauth_proxies", {})
    if not isinstance(op, dict):
        return ""
    return str(op.get(oauth_key, "") or "").strip()


def set_oauth_proxy(oauth_key, proxy_url):
    if not oauth_key:
        return
    op = bot_config.setdefault("oauth_proxies", {})
    if proxy_url:
        op[oauth_key] = normalize_proxy_url(proxy_url)
    else:
        op.pop(oauth_key, None)
    save_config(bot_config)


def get_channel_oauth_key(channel_id):
    if not channel_id:
        return ""
    clients = bot_config.get("oauth_clients", {})
    loader = globals().get("load_channels")
    if callable(loader):
        try:
            ch = loader().get(channel_id, {})
        except Exception:
            ch = {}
        ok = str(ch.get("oauth_key") or "").strip() if isinstance(ch, dict) else ""
        if ok:
            return ok
    tokens_dir = globals().get("TOKENS_DIR")
    if tokens_dir and os.path.exists(os.path.join(tokens_dir, f"{channel_id}.json")):
        key_fn = globals().get("get_channel_client_key")
        proj_fn = globals().get("_client_id_to_proj_key")
        if callable(key_fn):
            pk = key_fn(channel_id)
            if pk in clients:
                return pk
            if callable(proj_fn):
                for ok, entry in clients.items():
                    if proj_fn(entry.get("client_id", "")) == pk:
                        return ok
    return ""


def get_channel_proxy_info(channel_id):
    if not channel_id:
        return "", "direct"
    cp = bot_config.get("channel_proxies", {})
    if isinstance(cp, dict):
        ch_px = str(cp.get(channel_id, "") or "").strip()
        if ch_px:
            return ch_px, "channel"
    ok = get_channel_oauth_key(channel_id)
    if ok:
        oa_px = get_oauth_proxy(ok)
        if oa_px:
            return oa_px, f"oauth:{ok}"
    return "", "direct"


def get_channel_proxy(channel_id):
    proxy_url, _src = get_channel_proxy_info(channel_id)
    return proxy_url


def set_channel_proxy(channel_id, proxy_url):
    if not channel_id:
        return
    cp = bot_config.setdefault("channel_proxies", {})
    if proxy_url:
        cp[channel_id] = normalize_proxy_url(proxy_url)
    else:
        cp.pop(channel_id, None)
    save_config(bot_config)


def build_proxy_requests_session(proxy_url):
    sess = requests.Session()
    if proxy_url:
        req_url = proxy_url
        if req_url.startswith("socks5://"):
            req_url = "socks5h://" + req_url[len("socks5://"):]
        sess.proxies.update({"http": req_url, "https": req_url})
    return sess


def build_httplib2_http(proxy_url):
    if not proxy_url:
        http = httplib2.Http()
    else:
        if socks is None:
            raise RuntimeError("PySocks belum terpasang di environment bot.")
        parsed = urlparse(proxy_url)
        scheme = (parsed.scheme or "http").lower()
        if scheme in ("http", "https"):
            ptype = socks.PROXY_TYPE_HTTP
        elif scheme in ("socks5", "socks5h"):
            ptype = socks.PROXY_TYPE_SOCKS5
        elif scheme == "socks4":
            ptype = socks.PROXY_TYPE_SOCKS4
        else:
            raise ValueError(f"Skema proxy tidak didukung: {scheme}")
        pinfo = httplib2.ProxyInfo(
            proxy_type=ptype,
            proxy_host=parsed.hostname,
            proxy_port=parsed.port,
            proxy_rdns=True,
            proxy_user=parsed.username,
            proxy_pass=parsed.password,
        )
        http = httplib2.Http(proxy_info=pinfo)
    # Google resumable upload returns HTTP 308 without a Location header
    http.redirect_codes = set(http.redirect_codes) - {308}
    return http


def refresh_creds_for_channel(creds, channel_id=None):
    proxy_url = get_channel_proxy(channel_id)
    if proxy_url:
        sess = build_proxy_requests_session(proxy_url)
        try:
            creds.refresh(Request(session=sess))
        finally:
            sess.close()
    else:
        creds.refresh(Request())


def build_youtube_client(creds, channel_id=None):
    proxy_url = get_channel_proxy(channel_id)
    if proxy_url:
        http = build_httplib2_http(proxy_url)
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=http)
        return build("youtube", "v3", http=authed_http, cache_discovery=False)
    return build("youtube", "v3", credentials=creds)


def test_channel_proxy(proxy_url):
    sess = build_proxy_requests_session(proxy_url)
    try:
        try:
            r = sess.get("https://ipinfo.io/json", timeout=12)
            if r.status_code == 200:
                info = r.json()
                ip_addr = info.get("ip", "?")
                country = info.get("country", "")
                org = info.get("org", "")
                extra = " · ".join(x for x in (country, org) if x)
                return True, f"{ip_addr}" + (f" ({extra})" if extra else "")
        except Exception:
            pass
        r2 = sess.get("https://api.ipify.org?format=json", timeout=12)
        if r2.status_code == 200:
            return True, str(r2.json().get("ip", "?"))
        return False, f"HTTP {r2.status_code}"
    except Exception as exc:
        return False, str(exc)[:120]
    finally:
        sess.close()



def render_template_vars(text, title="", channel_id=""):
    if not text:
        return ""
    channels = load_channels()
    ch_title = channels.get(channel_id, {}).get("title", "") if channel_id else ""
    today_str = datetime.now(LOCAL_TZ).strftime("%d-%m-%Y")
    return (
        text.replace("{JUDUL}", title or "")
        .replace("{CHANNEL}", ch_title)
        .replace("{TANGGAL}", today_str)
    )


def _client_id_to_proj_key(client_id):
    if not client_id:
        return "default"
    return client_id.split("-")[0][:12] or client_id[:12]


def _parse_oauth_secret_data(data):
    if not isinstance(data, dict):
        raise ValueError("Format JSON OAuth tidak valid (harus berupa object).")
    for sec in ("installed", "web"):
        block = data.get(sec)
        if isinstance(block, dict):
            cid = str(block.get("client_id") or "").strip()
            csec = str(block.get("client_secret") or "").strip()
            if cid and csec:
                return {
                    "section": sec,
                    "client_id": cid,
                    "client_secret": csec,
                    "project_id": str(block.get("project_id") or "").strip(),
                }
    raise ValueError("File JSON bukan kredensial OAuth Google yang valid (installed/web client_id & client_secret tidak ditemukan).")


def _list_client_secret_files():
    if not os.path.isdir(BASE_DIR):
        return []
    files = [
        fn for fn in os.listdir(BASE_DIR)
        if fn.startswith("client_secret") and fn.endswith(".json")
        and os.path.isfile(os.path.join(BASE_DIR, fn))
    ]
    files.sort(key=lambda fn: (0 if fn == "client_secret.json" else 1, fn))
    return files


def get_channel_client_key(channel_id):
    """Identifikasi project Google Console dari client_id di token channel."""
    client_id = ""
    token_path = os.path.join(TOKENS_DIR, f"{channel_id}.json") if channel_id else ""
    candidates = [token_path, CLIENT_SECRET_FILE] + [
        os.path.join(BASE_DIR, fn) for fn in _list_client_secret_files() if fn != "client_secret.json"
    ]
    for fp in candidates:
        if fp and os.path.exists(fp):
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if "client_id" in data:
                    client_id = data["client_id"]
                    break
                for sec in ("installed", "web"):
                    if sec in data and "client_id" in data[sec]:
                        client_id = data[sec]["client_id"]
                        break
                if client_id:
                    break
            except Exception:
                pass
    return _client_id_to_proj_key(client_id)


def sync_oauth_clients(save_if_changed=True):
    """Sinkronkan file client_secret*.json di BASE_DIR dengan bot_config['oauth_clients']."""
    clients = bot_config.setdefault("oauth_clients", {})
    changed = False

    # Normalisasi entri yang sudah ada
    for ok, entry in list(clients.items()):
        if not isinstance(entry, dict):
            clients.pop(ok, None)
            changed = True
            continue
        if "enabled" not in entry:
            entry["enabled"] = True
            changed = True
        try:
            max_ch = max(0, int(entry.get("max_channels", 0) or 0))
        except (TypeError, ValueError):
            max_ch = 0
        if entry.get("max_channels") != max_ch:
            entry["max_channels"] = max_ch
            changed = True

    for fn in _list_client_secret_files():
        fp = os.path.join(BASE_DIR, fn)
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            info = _parse_oauth_secret_data(data)
        except Exception:
            continue

        cid = info["client_id"]
        pid = info["project_id"]

        matched_key = None
        for ok, entry in clients.items():
            if entry.get("client_id") == cid or entry.get("file") == fn:
                matched_key = ok
                break

        if matched_key is not None:
            entry = clients[matched_key]
            if not entry.get("file") or not os.path.exists(os.path.join(BASE_DIR, entry.get("file", ""))):
                entry["file"] = fn
                changed = True
            if entry.get("client_id") != cid:
                entry["client_id"] = cid
                changed = True
            if pid and not entry.get("project_id"):
                entry["project_id"] = pid
                changed = True
            if not entry.get("label"):
                entry["label"] = pid or ("OAuth Utama" if fn == "client_secret.json" else f"OAuth {matched_key}")
                changed = True
        else:
            base_key = re.sub(r"[^A-Za-z0-9_-]", "", _client_id_to_proj_key(cid)) or "oauth"
            new_key = base_key
            idx = 2
            while new_key in clients:
                new_key = f"{base_key}_{idx}"
                idx += 1
            default_label = pid or ("OAuth Utama" if fn == "client_secret.json" and not clients else f"OAuth {len(clients) + 1}")
            clients[new_key] = {
                "label": default_label,
                "file": fn,
                "client_id": cid,
                "project_id": pid,
                "max_channels": 0,
                "enabled": True,
            }
            changed = True

    if changed and save_if_changed:
        save_config(bot_config)
    return clients


def register_oauth_client_from_json_bytes(raw_bytes):
    """Validasi dan simpan file client_secret*.json baru/pembaruan ke konfigurasi OAuth."""
    try:
        data = json.loads(raw_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("File bukan JSON yang valid.") from exc

    info = _parse_oauth_secret_data(data)
    cid = info["client_id"]
    pid = info["project_id"]
    clients = sync_oauth_clients(save_if_changed=False)

    for ok, entry in clients.items():
        if entry.get("client_id") == cid:
            fname = entry.get("file") or f"client_secret_{ok}.json"
            dest = os.path.join(BASE_DIR, fname)
            with open(dest, "wb") as f:
                f.write(raw_bytes)
            os.chmod(dest, 0o600)
            entry["file"] = fname
            if pid:
                entry["project_id"] = pid
            save_config(bot_config)
            return ok, entry, False

    base_key = re.sub(r"[^A-Za-z0-9_-]", "", _client_id_to_proj_key(cid)) or "oauth"
    new_key = base_key
    idx = 2
    while new_key in clients:
        new_key = f"{base_key}_{idx}"
        idx += 1

    fname = "client_secret.json" if not os.path.exists(CLIENT_SECRET_FILE) else f"client_secret_{new_key}.json"
    dest = os.path.join(BASE_DIR, fname)
    with open(dest, "wb") as f:
        f.write(raw_bytes)
    os.chmod(dest, 0o600)

    clients[new_key] = {
        "label": pid or f"OAuth {len(clients) + 1}",
        "file": fname,
        "client_id": cid,
        "project_id": pid,
        "max_channels": 0,
        "enabled": True,
    }
    save_config(bot_config)
    return new_key, clients[new_key], True


def get_oauth_secret_path(oauth_key):
    clients = bot_config.get("oauth_clients", {})
    entry = clients.get(oauth_key)
    if not entry:
        return None
    fname = entry.get("file", "")
    if not fname:
        return None
    fp = os.path.join(BASE_DIR, fname)
    return fp if os.path.isfile(fp) else None


def get_oauth_usage_map(clients=None):
    """Kelompokkan channel terhubung berdasarkan OAuth client yang dipakai tokennya."""
    if clients is None:
        clients = bot_config.get("oauth_clients", {})
    usage = {ok: [] for ok in clients}
    channels = load_channels()
    for cid, ch in channels.items():
        token_path = os.path.join(TOKENS_DIR, f"{cid}.json")
        token_cid = ""
        if os.path.exists(token_path):
            try:
                with open(token_path, "r", encoding="utf-8") as f:
                    tdata = json.load(f)
                token_cid = str(tdata.get("client_id") or "").strip()
            except Exception:
                token_cid = ""
        matched = None
        if token_cid:
            for ok, entry in clients.items():
                if entry.get("client_id") == token_cid:
                    matched = ok
                    break
            if matched is None:
                tpk = _client_id_to_proj_key(token_cid)
                for ok, entry in clients.items():
                    if _client_id_to_proj_key(entry.get("client_id", "")) == tpk:
                        matched = ok
                        break
        elif len(clients) == 1:
            matched = next(iter(clients.keys()))
        if matched is not None:
            usage.setdefault(matched, []).append({"id": cid, **ch})
    return usage


def can_use_oauth_for_channel(oauth_key, channel_id=None):
    """Cek apakah OAuth aktif, file ada, dan belum mencapai batas maksimal channel."""
    clients = bot_config.get("oauth_clients", {})
    entry = clients.get(oauth_key)
    if not entry:
        return False, "missing", 0, 0
    if not get_oauth_secret_path(oauth_key):
        return False, "file_missing", 0, int(entry.get("max_channels", 0) or 0)
    usage = get_oauth_usage_map(clients)
    used_list = usage.get(oauth_key, [])
    used_cids = {c["id"] for c in used_list}
    used_cnt = len(used_list)
    max_ch = int(entry.get("max_channels", 0) or 0)
    if not entry.get("enabled", True):
        return False, "disabled", used_cnt, max_ch
    if channel_id and channel_id in used_cids:
        return True, "reauth", used_cnt, max_ch
    if max_ch > 0 and used_cnt >= max_ch:
        return False, "full", used_cnt, max_ch
    return True, "ok", used_cnt, max_ch


def pick_auto_oauth_key():
    """Pilih otomatis OAuth aktif yang belum penuh (prioritas channel & kuota paling sedikit)."""
    clients = sync_oauth_clients()
    usage = get_oauth_usage_map(clients)
    _, quota_map = get_quota_summary()
    candidates = []
    for ok, entry in clients.items():
        allowed, _, used_cnt, _ = can_use_oauth_for_channel(ok)
        if not allowed:
            continue
        pk = _client_id_to_proj_key(entry.get("client_id", ""))
        q_used = int(quota_map.get(pk, 0))
        candidates.append((used_cnt, q_used, ok))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][2]


def record_quota_usage(channel_id, units):
    today_pt = datetime.now(PT_TZ).strftime("%Y-%m-%d")
    proj_key = get_channel_client_key(channel_id)
    with quota_lock:
        data = {}
        if os.path.exists(QUOTA_FILE):
            try:
                with open(QUOTA_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
            except Exception:
                data = {}
        # Simpan maksimal 3 hari terakhir
        keep_dates = sorted(data.keys())[-2:]
        cleaned = {d: data[d] for d in keep_dates if isinstance(data.get(d), dict)}
        day_map = cleaned.setdefault(today_pt, {})
        day_map[proj_key] = int(day_map.get(proj_key, 0)) + int(units)
        with open(QUOTA_FILE, "w", encoding="utf-8") as f:
            json.dump(cleaned, f, indent=2)


def get_quota_summary():
    today_pt = datetime.now(PT_TZ).strftime("%Y-%m-%d")
    with quota_lock:
        if not os.path.exists(QUOTA_FILE):
            return today_pt, {}
        try:
            with open(QUOTA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            day_map = data.get(today_pt, {})
            return today_pt, dict(day_map) if isinstance(day_map, dict) else {}
        except Exception:
            return today_pt, {}


def cleanup_orphan_dirs():
    removed = 0
    for item in os.listdir(BASE_DIR):
        p = os.path.join(BASE_DIR, item)
        if item.startswith(("dl_", "raw_", "pod_", ".restore_stage_", ".restore_rollback_")) and os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
        elif (
            (item.startswith("seo_") and item.endswith(".txt"))
            or (item.startswith("backup_bot_yt_") and item.endswith(".zip"))
            or (item.startswith(".restore_upload_") and item.endswith(".zip"))
        ) and os.path.isfile(p):
            try:
                os.remove(p)
                removed += 1
            except Exception:
                pass
    return removed


def cleanup_expired_state():
    now = time.time()
    expired_sessions = []
    expired_jobs = []
    with state_lock:
        for key in [k for k, v in list(user_sessions.items()) if now - v.get("created_at", now) > SESSION_TTL_SEC]:
            sess = user_sessions.pop(key, None)
            if sess and sess.get("source_dir"):
                expired_sessions.append(sess["source_dir"])
        for key in [k for k, v in list(preview_jobs.items()) if now - v.get("created_at", now) > SESSION_TTL_SEC]:
            job = preview_jobs.pop(key, None)
            if job:
                expired_jobs.append(job)
    for src_dir in expired_sessions:
        shutil.rmtree(src_dir, ignore_errors=True)
    for job in expired_jobs:
        shutil.rmtree(job.get("work_dir", ""), ignore_errors=True)
        if job.get("source_dir_to_clean"):
            shutil.rmtree(job["source_dir_to_clean"], ignore_errors=True)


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


def _read_pending_comments_unlocked():
    if not os.path.exists(PENDING_COMMENTS_FILE):
        return []
    try:
        with open(PENDING_COMMENTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def _write_pending_comments_unlocked(items):
    with open(PENDING_COMMENTS_FILE, "w", encoding="utf-8") as f:
        json.dump(items, f, indent=2, ensure_ascii=False)


def load_pending_comments():
    with comments_lock:
        return _read_pending_comments_unlocked()


def save_pending_comments(items):
    with comments_lock:
        _write_pending_comments_unlocked(items)


def add_pending_comment(channel_id, video_id, comment_text, publish_at_iso, chat_id, title=""):
    dt_pub = datetime.fromisoformat(publish_at_iso.replace("Z", "+00:00"))
    # Tambah jeda 60 detik agar status YouTube sudah benar-benar berubah ke Publik
    next_try = (dt_pub + timedelta(seconds=60)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_item = {
        "id": uuid.uuid4().hex[:8],
        "channel_id": channel_id,
        "video_id": video_id,
        "comment_text": comment_text,
        "publish_at_iso": publish_at_iso,
        "next_try_iso": next_try,
        "chat_id": chat_id,
        "title": title or video_id,
        "retries": 0,
    }
    with comments_lock:
        items = _read_pending_comments_unlocked()
        items.append(new_item)
        _write_pending_comments_unlocked(items)
    return new_item["id"]


def remove_pending_comment(item_id):
    removed = None
    with comments_lock:
        items = _read_pending_comments_unlocked()
        remaining = []
        for it in items:
            if it.get("id") == item_id and removed is None:
                removed = it
            else:
                remaining.append(it)
        if removed is not None:
            _write_pending_comments_unlocked(remaining)
    return removed


def update_pending_comment(item_id, new_text):
    updated = None
    with comments_lock:
        items = _read_pending_comments_unlocked()
        for it in items:
            if it.get("id") == item_id:
                it["comment_text"] = new_text
                it["retries"] = 0
                updated = dict(it)
                break
        if updated is not None:
            _write_pending_comments_unlocked(items)
    return updated


def clear_pending_comments(filter_ch="all"):
    with comments_lock:
        if filter_ch == "all":
            cnt = len(_read_pending_comments_unlocked())
            _write_pending_comments_unlocked([])
            return cnt
        items = _read_pending_comments_unlocked()
        kept = [it for it in items if it.get("channel_id") != filter_ch]
        removed_cnt = len(items) - len(kept)
        if removed_cnt:
            _write_pending_comments_unlocked(kept)
        return removed_cnt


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


def fetch_channel_metadata_from_creds(creds, channel_id=None, proxy_url=None):
    px = proxy_url if proxy_url is not None else get_channel_proxy(channel_id)
    if px:
        http = build_httplib2_http(px)
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=http)
        yt = build("youtube", "v3", http=authed_http, cache_discovery=False)
    else:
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
        refresh_creds_for_channel(creds, channel_id)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return build_youtube_client(creds, channel_id)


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
sync_oauth_clients()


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
            BotCommand("0auth", "Kelola multi-OAuth & limit channel"),
            BotCommand("proxy", "Atur proxy IP per channel YouTube"),
            BotCommand("aset", "Kelola Intro, Outro & Overlay PNG"),
            BotCommand("podcast", "Kelola & buat Podcast YouTube"),
            BotCommand("jadwal", "Cek jadwal tayang, antrean & komen tertahan"),
            BotCommand("komen", "Kirim komentar ke video YouTube"),
            BotCommand("setkomen", "Atur template komentar otomatis"),
            BotCommand("status", "Cek memori VPS & antrean"),
            BotCommand("setdeskripsi", "Atur template deskripsi YouTube"),
            BotCommand("backup", "Backup konfigurasi & token ke zip"),
            BotCommand("restore", "Pulihkan data dari file backup .zip"),
            BotCommand("autobackup", "Atur auto-backup mingguan"),
            BotCommand("setjam", "Atur jam tayang inline & smart schedule"),
            BotCommand("listuser", "Daftar teman yang diizinkan"),
            BotCommand("tambahuser", "Tambah akses teman lewat ID"),
            BotCommand("hapususer", "Cabut akses teman"),
            BotCommand("accupload", "Izinkan Auto Upload untuk user tertentu"),
            BotCommand("cabutupload", "Cabut izin Auto Upload user"),
            BotCommand("update_bot", "Tarik kode terbaru dari GitHub & restart"),
            BotCommand("update_ytdlp", "Perbarui yt-dlp dari Telegram"),
            BotCommand("restart", "Mulai ulang bot"),
            BotCommand("reset", "Reset sesi & bersihkan file sementara"),
            BotCommand("bersihkan", "Hapus folder sisa download"),
            BotCommand("batal", "Batalkan proses input aktif"),
        ]
        bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
        bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(ADMIN_ID))
        if ALLOWED_GROUP_ID != 0:
            bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(ALLOWED_GROUP_ID))
    except Exception as e:
        print(f"⚠️ Gagal mendaftarkan daftar command bot: {e}")


def restart_bot_process():
    def _do_restart():
        time.sleep(0.8)
        try:
            bot.stop_polling()
        except Exception:
            pass
        time.sleep(1.5)
        try:
            last_id = getattr(bot, "last_update_id", 0)
            if last_id:
                bot.get_updates(offset=last_id + 1, timeout=1)
        except Exception:
            pass
        script_path = os.path.abspath(__file__)
        if os.name == "nt":
            subprocess.Popen([sys.executable, script_path], cwd=BASE_DIR)
            os._exit(0)
        os.execv(sys.executable, [sys.executable, script_path])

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


def can_auto_upload(user_id):
    if is_admin_id(user_id):
        return True
    info = bot_config.get("allowed_users", {}).get(str(user_id))
    return bool(info and info.get("auto_upload", False))


def get_accessible_channels(user_id):
    channels = load_channels()
    if is_admin_id(user_id):
        return channels
    return {cid: ch for cid, ch in channels.items() if ch.get("owner_id") == user_id}


def pi_key(chat_id, user_id):
    return (chat_id, user_id)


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


def safe_err(text, limit=300):
    return strip_ansi(text).replace("`", "'")[:limit]


def find_downloaded_file(work_dir, preferred_exts):
    files = [
        f for f in os.listdir(work_dir)
        if not f.endswith((".part", ".ytdl", ".temp"))
        and os.path.isfile(os.path.join(work_dir, f))
    ]
    for ext in preferred_exts:
        for f in files:
            if f.lower().endswith(ext):
                return os.path.join(work_dir, f)
    raise FileNotFoundError("File hasil unduhan tidak ditemukan.")


def escape_md(text):
    return re.sub(r"([_*`\[])", r"\\\1", str(text))


def make_bar(percent, length=10):
    filled = int(length * min(max(percent, 0), 100) / 100)
    return "▓" * filled + "░" * (length - filled)


def get_ydl_base_opts(use_cookies=False, ck=None, cookie_path=None):
    need_cookies = bool(ck if ck is not None else use_cookies)
    o = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "remote_components": ["ejs:github"],
    }
    if need_cookies:
        o["cookiesfrombrowser"] = ("firefox",)
    return o


@contextmanager
def open_ydl(use_cookies=False, extra_opts=None):
    """Open YoutubeDL, optionally loading the signed-in Firefox browser session."""
    opts = get_ydl_base_opts(use_cookies=use_cookies)
    if extra_opts:
        opts.update(extra_opts)
    with yt_dlp.YoutubeDL(opts) as ydl:
        yield ydl


def download_with_cookie_fallback(
    url, extra_opts, use_cookies=False, chat_id=None, context_label="unduhan", on_cookie_retry=None
):
    """Retry media download with cookies only for authentication/403 failures."""
    try:
        with open_ydl(use_cookies=use_cookies, extra_opts=extra_opts) as ydl:
            ydl.download([url])
    except Exception as err:
        if not should_fallback_to_cookies(err):
            raise
        if use_cookies:
            if chat_id is not None:
                notify_cookie_import_needed(chat_id, err, context_label)
            raise
        if on_cookie_retry:
            on_cookie_retry()
        try:
            with open_ydl(use_cookies=True, extra_opts=extra_opts) as ydl:
                ydl.download([url])
        except Exception as cookie_err:
            if chat_id is not None and (is_http_403_error(err) or should_fallback_to_cookies(cookie_err)):
                notice_err = cookie_err if should_fallback_to_cookies(cookie_err) else err
                notify_cookie_import_needed(chat_id, notice_err, context_label)
            raise


_last_cookie_alert_ts = 0


def is_cookie_auth_error(err):
    msg = str(err).lower()
    markers = (
        "sign in to confirm your age",
        "confirm you're not a bot",
        "cookies are no longer valid",
        "this video may be inappropriate",
        "login_required",
    )
    return any(m in msg for m in markers)


def is_http_403_error(err):
    if getattr(err, "status_code", None) == 403:
        return True
    return bool(re.search(r"(?<!\d)403(?!\d)", str(err)))


def should_fallback_to_cookies(err):
    return is_http_403_error(err) or is_cookie_auth_error(err)


def cookie_import_notice(context_label="", err=None):
    action = f" saat {context_label}" if context_label else ""
    reason = "HTTP 403" if err is not None and is_http_403_error(err) else "perlu login/verifikasi"
    return (
        f"⚠️ YouTube menolak akses video{action} ({reason}).\n"
        "yt-dlp memakai cookies dari profil Firefox di VPS. Pastikan akun YouTube sudah login "
        "dan sesi masih aktif di Firefox, lalu coba lagi.\n"
        "Jika pesan ini tetap muncul, periksa bahwa yt-dlp berjalan dengan user yang sama dan profil Firefox dapat dibaca."
    )


def notify_cookie_import_needed(chat_id, err, context_label=""):
    try:
        bot.send_message(chat_id, cookie_import_notice(context_label, err))
    except Exception:
        pass


def extract_info_with_cookie_fallback(url, chat_id=None):
    try:
        with open_ydl(use_cookies=False) as ydl:
            return ydl.extract_info(url, download=False), False
    except Exception as err:
        if not should_fallback_to_cookies(err):
            raise
        try:
            with open_ydl(use_cookies=True) as ydl:
                return ydl.extract_info(url, download=False), True
        except Exception as cookie_err:
            if chat_id is not None and (is_http_403_error(err) or is_http_403_error(cookie_err)):
                notice_err = cookie_err if is_http_403_error(cookie_err) else err
                notify_cookie_import_needed(chat_id, notice_err, "memindai link")
            elif is_cookie_auth_error(cookie_err):
                notify_cookie_revoked(cookie_err, "Scan Link")
            raise


def notify_cookie_revoked(err, context_label=""):
    global _last_cookie_alert_ts
    if not is_cookie_auth_error(err):
        return
    now_ts = time.time()
    if now_ts - _last_cookie_alert_ts < 900:
        return
    _last_cookie_alert_ts = now_ts
    ctx = f" ({escape_md(context_label)})" if context_label else ""
    try:
        bot.send_message(
            get_admin_notify_chat_id(),
            f"⚠️ *Peringatan: Sesi Firefox YouTube Ditolak*{ctx}\n\n"
            f"YouTube menolak cookies dari profil Firefox saat ini:\n`{safe_err(err, 220)}`\n\n"
            f"Pastikan akun masih login di Firefox dan profilnya dapat dibaca oleh user bot, lalu coba lagi.",
            parse_mode="Markdown",
        )
    except Exception:
        pass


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


def sanitize_yt_metadata(session, channel_id=None):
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

    ch_id = channel_id if channel_id is not None else (session.get("channel_id") or "")
    if session.get("use_template_desc"):
        tmpl_desc = get_channel_template(ch_id, "desc")
        raw_desc = render_template_vars(tmpl_desc, title, ch_id) if tmpl_desc else (info.get("description") or "")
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


def make_telegram_compatible_video(input_path, output_path):
    """Encode a video as iOS-friendly MP4 (H.264 video and AAC audio)."""
    run_cmd([
        "ffmpeg", "-y", "-i", input_path,
        "-map", "0:v:0", "-map", "0:a?",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", "-f", "mp4", output_path,
    ])
    return output_path


def is_telegram_compatible_video(file_path):
    """Return whether a file already meets the MP4/H.264/AAC iOS target."""
    out = run_cmd([
        "ffprobe", "-v", "error",
        "-show_entries", "format=format_name:stream=codec_type,codec_name,pix_fmt",
        "-of", "json", file_path,
    ])
    info = json.loads(out)
    container_names = info.get("format", {}).get("format_name", "").split(",")
    video_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    audio_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    return (
        "mp4" in container_names
        and bool(video_streams)
        and all(s.get("codec_name") == "h264" and s.get("pix_fmt") == "yuv420p" for s in video_streams)
        and all(s.get("codec_name") == "aac" for s in audio_streams)
    )


def prepare_telegram_video(input_path, output_path):
    """Reuse compatible downloads and transcode only when iOS compatibility requires it."""
    if is_telegram_compatible_video(input_path):
        return input_path
    return make_telegram_compatible_video(input_path, output_path)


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
    Audio intro/outro dibatasi 70% + fade-in/out. Preset ultrafast untuk VPS.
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


def format_thumbnail_16_9(src_path, dst_path):
    """Crop & resize gambar ke rasio 16:9 (1280x720) untuk thumbnail YouTube."""
    run_cmd([
        "ffmpeg", "-y", "-i", src_path,
        "-vf", "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720",
        "-q:v", "2", dst_path,
    ])


def download_thumbnail_16_9(info, fallback_thumb_url, work_dir, output_name="thumb.jpg", proxy_url=None):
    sess = build_proxy_requests_session(proxy_url) if proxy_url else None
    getter = sess if sess is not None else requests
    try:
        video_id_src = info.get("id")
        if not video_id_src:
            return None
        need_crop = False
        resp = getter.get(f"https://i.ytimg.com/vi/{video_id_src}/maxresdefault.jpg", timeout=15)
        if resp.status_code != 200:
            need_crop = True
            for fb in [
                f"https://i.ytimg.com/vi/{video_id_src}/sddefault.jpg",
                f"https://i.ytimg.com/vi/{video_id_src}/hqdefault.jpg",
                fallback_thumb_url,
            ]:
                if fb:
                    r = getter.get(fb, timeout=15)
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
    finally:
        if sess is not None:
            sess.close()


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
    record_quota_usage(channel_id, 50)
    pl_id = pl["id"]

    img_note = "✅ Cover 1:1 terpasang"
    try:
        yt.playlistImages().insert(
            part="snippet",
            body={"snippet": {"playlistId": pl_id, "type": "hero"}},
            media_body=MediaFileUpload(thumb_jpg, mimetype="image/jpeg"),
        ).execute()
        record_quota_usage(channel_id, 50)
    except Exception as e:
        img_note = f"⚠️ Cover gagal ({str(e)[:80]})"

    pod_note = "✅ Status Podcast aktif"
    try:
        yt.playlists().update(
            part="status",
            body={"id": pl_id, "status": {"privacyStatus": "public", "podcastStatus": "enabled"}},
        ).execute()
        record_quota_usage(channel_id, 50)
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
    record_quota_usage(channel_id, 50)


def comment_scheduler_loop():
    """Worker latar belakang: otomatis memposting komentar tertahan & bersihkan sesi kedaluwarsa."""
    tick = 0
    while True:
        try:
            tick += 1
            if tick % 40 == 0:
                cleanup_expired_state()
            if tick % 120 == 0 and bot_config.get("auto_backup_enabled", True):
                if time.time() - float(bot_config.get("last_auto_backup_ts", 0)) >= 7 * 24 * 3600:
                    bot_config["last_auto_backup_ts"] = time.time()
                    save_config(bot_config)
                    threading.Thread(target=lambda: create_and_send_backup(get_admin_notify_chat_id(), is_auto=True), daemon=True).start()
            items = load_pending_comments()
            if items:
                now_utc = datetime.now(timezone.utc)
                due_items = []

                for it in items:
                    next_iso = it.get("next_try_iso") or it.get("publish_at_iso")
                    try:
                        run_at = datetime.fromisoformat(next_iso.replace("Z", "+00:00"))
                    except Exception:
                        run_at = now_utc

                    if now_utc >= run_at:
                        due_items.append(it)

                if due_items:
                    to_remove = set()
                    to_retry = {}

                    for it in due_items:
                        item_id = it.get("id")
                        try:
                            post_youtube_comment(it["channel_id"], it["video_id"], it["comment_text"])
                            to_remove.add(item_id)
                            studio_url = f"https://studio.youtube.com/video/{it['video_id']}/comments"
                            mk = InlineKeyboardMarkup()
                            mk.row(InlineKeyboardButton("📌 Buka Komentar di Studio", url=studio_url))
                            try:
                                bot.send_message(
                                    it.get("chat_id") or get_admin_notify_chat_id(),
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
                            retries = it.get("retries", 0) + 1
                            if retries < 5:
                                # Coba lagi 2 menit kemudian (antisipasi delay publikasi YouTube)
                                to_retry[item_id] = {
                                    "retries": retries,
                                    "next_try_iso": (now_utc + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                }
                            else:
                                to_remove.add(item_id)
                                try:
                                    bot.send_message(
                                        it.get("chat_id") or get_admin_notify_chat_id(),
                                        f"❌ *Komentar Terjadwal Gagal (5x percobaan)*\n\n"
                                        f"🎬 Video: `{it['video_id']}`\n"
                                        f"Error: `{safe_err(e, 220)}`",
                                        parse_mode="Markdown",
                                    )
                                except Exception:
                                    pass

                    with comments_lock:
                        latest_items = _read_pending_comments_unlocked()
                        updated_items = []
                        for cur in latest_items:
                            cid_key = cur.get("id")
                            if cid_key in to_remove:
                                continue
                            if cid_key in to_retry:
                                cur["retries"] = to_retry[cid_key]["retries"]
                                cur["next_try_iso"] = to_retry[cid_key]["next_try_iso"]
                            updated_items.append(cur)
                        _write_pending_comments_unlocked(updated_items)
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


def get_session_target_channels(session, channels):
    owner_id = session.get("owner_id", ADMIN_ID)
    raw = session.get("target_channels")
    targets = []
    if isinstance(raw, list):
        for cid in raw:
            if cid in channels and cid not in targets:
                targets.append(cid)
    if not targets:
        ch_id = session.get("channel_id")
        if ch_id not in channels:
            ch_id = (
                bot_config.get("default_channel")
                if (is_admin_id(owner_id) and bot_config.get("default_channel") in channels)
                else next(iter(channels.keys()), "")
            )
        if ch_id and ch_id in channels:
            targets = [ch_id]
    session["target_channels"] = targets
    session["channel_id"] = targets[0] if targets else ""
    if len(targets) > 1:
        session["playlist_id"] = None
        session["playlist_title"] = None
    return targets


def get_channel_assets_signature(channel_id, edit_mode):
    if edit_mode == "raw":
        return ("raw",)
    adir = get_channel_assets_dir(channel_id)
    names = ("overlay.png",) if edit_mode == "overlay" else ("intro.mp4", "overlay.png", "outro.mp4")
    sig = [edit_mode]
    for fn in names:
        fp = os.path.join(adir, fn)
        if os.path.exists(fp):
            st = os.stat(fp)
            sig.append((fn, st.st_size, getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))))
        else:
            sig.append((fn, None, None))
    return tuple(sig)


def build_channel_picker_markup(session, msg_id):
    owner_id = session.get("owner_id", ADMIN_ID)
    channels = get_accessible_channels(owner_id)
    cids = list(channels.keys())
    session["picker_cids"] = cids
    selected = set(get_session_target_channels(session, channels))

    markup = InlineKeyboardMarkup()
    for idx, cid in enumerate(cids):
        mark = "✅" if cid in selected else "⬜"
        lbl = format_channel_label(channels[cid])
        markup.row(
            InlineKeyboardButton(f"{mark} {lbl[:34]}", callback_data=f"tog_ch|{idx}|{msg_id}")
        )

    if len(cids) > 1:
        all_selected = len(selected) == len(cids)
        tog_lbl = "🧹 Sisakan 1" if all_selected else "☑️ Pilih Semua"
        markup.row(
            InlineKeyboardButton(tog_lbl, callback_data=f"tog_all|0|{msg_id}"),
            InlineKeyboardButton(f"➡️ Lanjut ({len(selected)} ch)", callback_data=f"ch_done|0|{msg_id}"),
        )
    else:
        markup.row(
            InlineKeyboardButton(f"➡️ Lanjut ({len(selected)} ch)", callback_data=f"ch_done|0|{msg_id}"),
        )

    if session.get("source_type") == "link":
        markup.row(InlineKeyboardButton("⬅️ Kembali ke Menu Utama", callback_data=f"menu_main|0|{msg_id}"))
    return markup


def get_channel_picker_text(session):
    owner_id = session.get("owner_id", ADMIN_ID)
    channels = get_accessible_channels(owner_id)
    selected = get_session_target_channels(session, channels)
    if not channels:
        return "📺 *Pilih Channel Tujuan Upload*\n\n⚠️ Belum ada channel terhubung. Gunakan `/addchannel`."
    names = ", ".join(f"`{escape_md(channels[cid]['title'])}`" for cid in selected if cid in channels)
    return (
        f"📺 *Pilih Channel Tujuan Upload*\n"
        f"Tap untuk mencentang satu atau beberapa channel sekaligus.\n\n"
        f"Terpilih (*{len(selected)}/{len(channels)}*): {names}"
    )


def build_upload_markup(session, msg_id):
    owner_id = session.get("owner_id", ADMIN_ID)
    channels = get_accessible_channels(owner_id)
    targets = get_session_target_channels(session, channels)
    ch_id = targets[0] if targets else ""
    ch_title = channels[ch_id]["title"] if ch_id in channels else "Belum ada"

    edit_mode = session.get("edit_mode", "raw")
    cat_id = session.get("category_id", bot_config.get("default_category", "20"))
    cat_name = CAT_MAP.get(cat_id, "Gaming")
    if cat_id == "20" and session.get("game_preset") == "hgi":
        cat_name = "Gaming (HGI)"

    seo_lbl = "✅ SEO.txt" if session.get("seo_data") else (
        "Template" if (session.get("use_template_desc") and any(get_channel_template(cid, "desc") for cid in targets)) else "Asli"
    )
    pl_lbl = "Khusus 1 ch" if len(targets) > 1 else (session.get("playlist_title") or "Tidak ada")

    cmt_val = session.get("comment_text")
    if cmt_val is None:
        has_tmpl_cmt = any(get_channel_template(cid, "comment") for cid in targets)
        cmt_lbl = "✅ Template" if has_tmpl_cmt else "Kosong"
    else:
        cmt_lbl = "✅ Terisi" if cmt_val else "Kosong"

    ch_btn_lbl = f"📺 Target: {len(targets)} Channel" if len(targets) > 1 else f"📺 Channel: {ch_title[:18]}"
    ch_cb = f"pick_chs|0|{msg_id}" if len(channels) > 1 else f"cycle_ch|0|{msg_id}"

    markup = InlineKeyboardMarkup()
    markup.row(
        InlineKeyboardButton(ch_btn_lbl, callback_data=ch_cb),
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
    owner_id = session.get("owner_id", ADMIN_ID)
    channels = get_accessible_channels(owner_id)
    targets = get_session_target_channels(session, channels)
    ch_id = targets[0] if targets else ""
    if not targets:
        ch_line = "• Channel: `⚠️ Belum ada channel (/addchannel)`"
    elif len(targets) == 1:
        ch_line = f"• Channel: `{escape_md(format_channel_label(channels[ch_id]))}`"
    else:
        ch_names = ", ".join(escape_md(channels[cid]["title"]) for cid in targets)
        ch_line = f"• Target ({len(targets)} Channel): `{ch_names}`"

    active_title = session.get("custom_title") or (session.get("seo_data") or {}).get("title") or session.get("title", "Video")
    edit_mode = EDIT_MODE_MAP.get(session.get("edit_mode", "raw"), "Polos")
    cat_id = session.get("category_id", "20")
    cat_name = CAT_MAP.get(cat_id, "Gaming")
    if cat_id == "20" and session.get("game_preset") == "hgi":
        cat_name += " • Higgs Games Island"
    pl_lbl = "Tidak tersedia (>1 channel)" if len(targets) > 1 else (session.get("playlist_title") or "Tidak dimasukkan")
    seo_info = "File SEO.txt terpasang" if session.get("seo_data") else (
        "Template Channel" if (session.get("use_template_desc") and any(get_channel_template(cid, "desc") for cid in targets)) else "Metadata Asli"
    )
    cmt_active = session.get("comment_text")
    if cmt_active is None:
        if len(targets) > 1:
            cnt_cmt = sum(1 for cid in targets if get_channel_template(cid, "comment"))
            cmt_preview = f"`Template ({cnt_cmt}/{len(targets)} channel)`" if cnt_cmt else "`Kosong`"
        else:
            cmt_val = get_channel_template(ch_id, "comment")
            cmt_preview = f"`{escape_md(cmt_val[:45])}`" if cmt_val else "`Kosong`"
    else:
        cmt_preview = f"`{escape_md(cmt_active[:45])}`" if cmt_active else "`Kosong`"

    return (
        f"🚀 *Pengaturan Upload YouTube:*\n"
        f"{ch_line}\n"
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
    except Exception as e:
        if "can't parse entities" in str(e).lower():
            plain_text = f"🎬 {title}\n\n{status_text}"
            try:
                if is_photo:
                    bot.edit_message_caption(plain_text, chat_id, bot_msg_id, reply_markup=markup)
                else:
                    bot.edit_message_text(plain_text, chat_id, bot_msg_id, reply_markup=markup)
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


def set_queue_status(qid, status):
    with task_lock:
        if qid in local_queue:
            local_queue[qid]["status"] = status


def get_queue_snapshot():
    with task_lock:
        return [(qid, dict(q)) for qid, q in local_queue.items()]


def run_in_queue(update_fn, task_fn, queue_label="Proses", chat_id=None):
    def wrapper():
        global active_tasks, queued_tasks
        qid = uuid.uuid4().hex[:6]
        with task_lock:
            queued_tasks += 1
            pos = queued_tasks
            curr_active = active_tasks
            local_queue[qid] = {"label": queue_label, "status": "Menunggu antrean"}

        notif_msg_id = None
        if curr_active >= MAX_CONCURRENT:
            if chat_id:
                try:
                    sent = bot.send_message(
                        chat_id,
                        f"⏳ *Pending — Nomor Antrean #{pos}*\n\n"
                        f"Server sedang memproses `{curr_active}` tugas lain. "
                        f"Notifikasi ini akan otomatis dihapus saat giliran Anda mulai diproses.",
                        parse_mode="Markdown",
                    )
                    notif_msg_id = sent.message_id
                except Exception:
                    pass
            update_fn(f"⏳ Pending di antrean ke-{pos}, harap tunggu...")

        try:
            task_semaphore.acquire()
            if notif_msg_id and chat_id:
                safe_delete(chat_id, notif_msg_id)
                notif_msg_id = None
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
        except Exception:
            if notif_msg_id and chat_id:
                safe_delete(chat_id, notif_msg_id)
            with task_lock:
                queued_tasks = max(0, queued_tasks - 1)
                local_queue.pop(qid, None)

    threading.Thread(target=wrapper, daemon=True).start()


# ==============================================================================
# PIPELINE RENDER + PREVIEW 1 FRAME -> KONFIRMASI -> UPLOAD YOUTUBE
# ==============================================================================
def start_prepare_and_preview(chat_id, bot_msg_id, is_photo, msg_id, privacy_status="private", publish_at_iso=None, jadwal_label=None):
    with state_lock:
        session = user_sessions.get(msg_id)
    if not session:
        bot.send_message(chat_id, "⚠️ Sesi kedaluwarsa, silakan kirim ulang link/video.")
        return

    owner_id = session.get("owner_id", ADMIN_ID)
    channels = get_accessible_channels(owner_id)
    target_cids = get_session_target_channels(session, channels)
    if not target_cids:
        bot.send_message(chat_id, "❌ Belum ada channel YouTube Anda yang terdaftar/disetujui. Gunakan `/addchannel`.", parse_mode="Markdown")
        return
    ch_id = target_cids[0]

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
                set_queue_status(qid, "Mengunduh sumber")
                update_status("📥 Menyiapkan unduhan video sumber...")
                ch_proxy = get_channel_proxy(ch_id)
                extra_opts = {
                    "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
                    "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
                    "merge_output_format": "mp4",
                    "progress_hooks": [make_progress_hook(update_status, "📥 Mengunduh video sumber")],
                }
                if ch_proxy:
                    extra_opts["proxy"] = ch_proxy
                download_with_cookie_fallback(
                    session["url"],
                    extra_opts,
                    session.get("use_cookies", False),
                    chat_id=chat_id,
                    context_label="unduh video sumber",
                    on_cookie_retry=lambda: session.__setitem__("use_cookies", True),
                )
                src_video = find_downloaded_file(work_dir, (".mp4", ".mkv", ".webm"))
                thumb_path = download_thumbnail_16_9(session["info"], session.get("thumb_url"), work_dir, "thumb.jpg", proxy_url=ch_proxy)
            else:
                src_video = session["local_video_path"]
                if not os.path.exists(src_video):
                    raise FileNotFoundError("File video sumber sudah dibersihkan, silakan kirim ulang.")
                thumb_path = None

            edit_mode = session.get("edit_mode", "raw")
            render_cache = {}
            target_jobs = []
            preview_jpg = os.path.join(work_dir, "preview.jpg")

            for idx, cid in enumerate(target_cids):
                sig = get_channel_assets_signature(cid, edit_mode)
                if sig in render_cache:
                    final_video = render_cache[sig]
                else:
                    final_video = os.path.join(work_dir, f"final_{len(render_cache)}.mp4")
                    adir = get_channel_assets_dir(cid)
                    render_label = f"Rendering FFmpeg ({edit_mode})"
                    if len(target_cids) > 1:
                        render_label += f" [{idx + 1}/{len(target_cids)}]"
                    set_queue_status(qid, render_label)
                    ch_short = escape_md(channels[cid]["title"])
                    status_note = f"🎬 Memproses video untuk *{ch_short}* (`{EDIT_MODE_MAP.get(edit_mode)}`)..." if len(target_cids) > 1 else f"🎬 Memproses video (`{EDIT_MODE_MAP.get(edit_mode)}`)..."
                    update_status(status_note)
                    preview_ts = process_video_ffmpeg(src_video, final_video, edit_mode, adir)
                    if not os.path.exists(preview_jpg):
                        extract_preview_frame(final_video, preview_ts, preview_jpg)
                    render_cache[sig] = final_video

                yt_title, yt_desc, yt_tags = sanitize_yt_metadata(session, channel_id=cid)
                cmt_text = session.get("comment_text")
                if cmt_text is None:
                    cmt_text = get_channel_template(cid, "comment")
                cmt_text = render_template_vars(cmt_text, yt_title, cid)

                target_jobs.append({
                    "channel_id": cid,
                    "channel_label": format_channel_label(channels[cid]),
                    "final_video": final_video,
                    "title": yt_title,
                    "description": yt_desc,
                    "tags": yt_tags,
                    "comment_text": cmt_text,
                })

            primary = target_jobs[0]
            job_id = uuid.uuid4().hex[:8]
            with state_lock:
                preview_jobs[job_id] = {
                    "created_at": time.time(),
                    "owner_id": owner_id,
                    "work_dir": work_dir,
                    "final_video": primary["final_video"],
                    "thumb_path": thumb_path,
                    "channel_id": primary["channel_id"],
                    "title": primary["title"],
                    "description": primary["description"],
                    "tags": primary["tags"],
                    "category_id": session.get("category_id", "20"),
                    "game_preset": session.get("game_preset", ""),
                    "playlist_id": session.get("playlist_id") if len(target_jobs) == 1 else None,
                    "playlist_title": session.get("playlist_title") if len(target_jobs) == 1 else None,
                    "comment_text": primary["comment_text"],
                    "target_jobs": target_jobs,
                    "privacy_status": privacy_status,
                    "publish_at_iso": publish_at_iso,
                    "jadwal_label": jadwal_label,
                    "orig_bot_msg_id": bot_msg_id,
                    "source_dir_to_clean": session.get("source_dir"),
                }

            mode_info = f"📅 Jadwal: `{jadwal_label} {TZ_LABEL}`" if jadwal_label else f"👁️ Status: `{privacy_status.upper()}`"
            size_str = format_size(os.path.getsize(primary["final_video"]))
            if len(target_jobs) == 1:
                ch_block = f"📺 *Channel:* `{escape_md(primary['channel_label'])}`"
            else:
                ch_list = "\n".join(f"  • `{escape_md(t['channel_label'])}`" for t in target_jobs)
                ch_block = f"📺 *Target ({len(target_jobs)} Channel):*\n{ch_list}"
            caption = (
                f"🖼 *Preview 1 Frame (Tengah Video Utama)*\n\n"
                f"{ch_block}\n"
                f"🎬 *Mode:* `{EDIT_MODE_MAP.get(edit_mode)}` ({size_str})\n"
                f"📌 *Judul:* `{escape_md(primary['title'])}`\n"
                f"{mode_info}\n\n"
                f"Periksa posisi overlay, lalu klik *✅ Lanjut Upload*."
            )
            mk = InlineKeyboardMarkup()
            mk.row(InlineKeyboardButton("🖼 Ganti Thumbnail (16:9)", callback_data=f"set_thumb|{job_id}|0"))
            mk.row(
                InlineKeyboardButton("✅ Lanjut Upload", callback_data=f"conf_up|{job_id}|0"),
                InlineKeyboardButton("❌ Batal", callback_data=f"canc_up|{job_id}|0"),
            )
            safe_delete(chat_id, bot_msg_id)
            with open(preview_jpg, "rb") as pf:
                bot.send_photo(chat_id, pf, caption=caption, parse_mode="Markdown", reply_markup=mk)

        except Exception as e:
            if session.get("use_cookies"):
                notify_cookie_revoked(e, f"Upload: {title[:30]}")
            shutil.rmtree(work_dir, ignore_errors=True)
            update_status(f"❌ Gagal memproses video:\n`{safe_err(e, 300)}`", show_retry=True)

    run_in_queue(update_status, job, queue_label=f"Render {title[:22]}", chat_id=chat_id)


def execute_final_youtube_upload(chat_id, preview_msg_id, job_id):
    with state_lock:
        job_data = preview_jobs.pop(job_id, None)
    if not job_data:
        bot.send_message(chat_id, "⚠️ Job preview sudah kedaluwarsa.")
        return

    def update_caption(text):
        try:
            bot.edit_message_caption(text, chat_id, preview_msg_id, parse_mode="Markdown")
        except Exception as e:
            if "can't parse entities" in str(e).lower():
                try:
                    bot.edit_message_caption(text, chat_id, preview_msg_id)
                except Exception:
                    pass

    def _upload_single_target(qid, target, idx, total):
        cid = target["channel_id"]
        ch_label = target.get("channel_label") or cid
        video_path = target["final_video"]
        total_size = os.path.getsize(video_path)
        size_str = format_size(total_size)
        prefix = f"[{idx}/{total}] *{escape_md(ch_label)}*\n" if total > 1 else ""
        set_queue_status(qid, f"Upload YouTube ({idx}/{total})" if total > 1 else "Upload YouTube")

        update_caption(f"{prefix}🚀 Menghubungkan ke YouTube API ({size_str})...")
        youtube = get_youtube_service(cid)

        status_body = {
            "privacyStatus": "private" if job_data["publish_at_iso"] else job_data["privacy_status"],
            "selfDeclaredMadeForKids": False,
        }
        if job_data["publish_at_iso"]:
            status_body["publishAt"] = job_data["publish_at_iso"]

        body = {
            "snippet": {
                "title": target["title"],
                "description": target["description"],
                "tags": target["tags"],
                "categoryId": job_data["category_id"],
            },
            "status": status_body,
        }

        media = MediaFileUpload(video_path, mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

        spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        response = None
        start_up = time.time()
        last_up = 0
        spin_idx = 0

        update_caption(f"{prefix}📤 Memulai unggahan ke YouTube...\n`[░░░░░░░░░░] 0.0%`\n📦 0 MB / {size_str}")

        chunk_retries = 0
        max_chunk_retries = 8
        while response is None:
            try:
                status, response = request.next_chunk()
                chunk_retries = 0
            except Exception as chunk_err:
                err_low = str(chunk_err).lower()
                is_transient = isinstance(chunk_err, (OSError, TimeoutError)) or any(
                    code in err_low for code in ("500", "502", "503", "504", "429", "connection", "timed out", "reset", "abort", "broken pipe", "eof")
                )
                if not is_transient or chunk_retries >= max_chunk_retries:
                    raise
                chunk_retries += 1
                wait_s = min(2 ** chunk_retries, 30)
                update_caption(f"{prefix}🔄 Koneksi terputus, menyambung ulang ({chunk_retries}/{max_chunk_retries}) dalam {wait_s}d...")
                time.sleep(wait_s)
                continue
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
                        f"{prefix}📤 Mengunggah ke YouTube... {spin}\n"
                        f"`[{make_bar(pct)}] {pct:.1f}%`\n"
                        f"📦 {format_size(uploaded)} / {size_str}\n"
                        f"⚡ {format_speed(speed_bps)} | ⏱ Sisa: {format_eta(eta_sec)}"
                    )

        new_video_id = response["id"]
        record_quota_usage(cid, 1600)
        new_video_url = f"https://youtu.be/{new_video_id}"
        studio_url = f"https://studio.youtube.com/video/{new_video_id}/edit"

        thumb_note = ""
        thumb_path = job_data.get("thumb_path")
        if thumb_path and os.path.exists(thumb_path):
            update_caption(f"{prefix}🖼️ Memasang Thumbnail HD 16:9...")
            try:
                youtube.thumbnails().set(
                    videoId=new_video_id,
                    media_body=MediaFileUpload(thumb_path, mimetype="image/jpeg"),
                ).execute()
                record_quota_usage(cid, 50)
                thumb_note = "\n🖼️ Thumbnail HD 16:9 terpasang"
            except Exception as te:
                thumb_note = f"\n⚠️ Thumbnail gagal (`{str(te)[:60]}`)"

        pl_note = ""
        if total == 1 and job_data.get("playlist_id"):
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
                record_quota_usage(cid, 50)
                pl_note = f"\n🎙 Masuk ke: `{escape_md(job_data.get('playlist_title') or 'Playlist')}`"
            except Exception as pe:
                pl_note = f"\n⚠️ Gagal masuk Playlist (`{str(pe)[:60]}`)"

        cmt_note = ""
        cmt_text = (target.get("comment_text") or "").strip()
        if cmt_text:
            if job_data["publish_at_iso"]:
                add_pending_comment(
                    cid,
                    new_video_id,
                    cmt_text,
                    job_data["publish_at_iso"],
                    chat_id,
                    target["title"],
                )
                cmt_note = f"\n💬 Komentar ditahan & otomatis diposting saat tayang (`{job_data['jadwal_label']} {TZ_LABEL}`)"
            elif job_data["privacy_status"] == "private":
                cmt_note = "\n💬 _Auto-komen dilewati (video Privat tanpa jadwal)._"
            else:
                try:
                    post_youtube_comment(cid, new_video_id, cmt_text)
                    cmt_note = "\n💬 Komentar otomatis terkirim _(tinggal Pin di Studio)_"
                except Exception as ce:
                    cmt_note = f"\n⚠️ Gagal kirim komentar (`{str(ce)[:60]}`)"

        return {
            "ok": True,
            "channel_id": cid,
            "channel_label": ch_label,
            "video_id": new_video_id,
            "video_url": new_video_url,
            "studio_url": studio_url,
            "thumb_note": thumb_note,
            "pl_note": pl_note,
            "cmt_note": cmt_note,
        }

    def upload_job(qid):
        work_dir = job_data["work_dir"]
        try:
            targets = job_data.get("target_jobs") or [{
                "channel_id": job_data["channel_id"],
                "channel_label": job_data["channel_id"],
                "final_video": job_data["final_video"],
                "title": job_data["title"],
                "description": job_data["description"],
                "tags": job_data["tags"],
                "comment_text": job_data.get("comment_text", ""),
            }]
            total = len(targets)

            game_hint = (
                "\n🎮 _Tap tombol YouTube Studio untuk menautkan kartu game Higgs Games Island._"
                if job_data.get("game_preset") == "hgi" else ""
            )
            mode_info = (
                f"📅 Jadwal: `{job_data['jadwal_label']} {TZ_LABEL}`"
                if job_data["jadwal_label"] else f"👁️ Status: `{job_data['privacy_status'].upper()}`"
            )

            if total == 1:
                res = _upload_single_target(qid, targets[0], 1, 1)
                final_caption = (
                    f"🎬 *{escape_md(targets[0]['title'])}*\n\n"
                    f"✅ *Berhasil Diunggah ke YouTube!*\n"
                    f"{mode_info}{res['thumb_note']}{res['pl_note']}{res['cmt_note']}{game_hint}"
                )
                done_markup = InlineKeyboardMarkup()
                done_markup.row(
                    InlineKeyboardButton("▶️ Buka Video", url=res["video_url"]),
                    InlineKeyboardButton("🛠 YouTube Studio", url=res["studio_url"]),
                )
                done_markup.row(
                    InlineKeyboardButton("💬 Tulis Komentar", callback_data=f"quick_cmt|{res['video_id']}|{res['channel_id']}"),
                )
                bot.edit_message_caption(final_caption, chat_id, preview_msg_id, parse_mode="Markdown", reply_markup=done_markup)
                return

            results = []
            for idx, target in enumerate(targets, start=1):
                try:
                    results.append(_upload_single_target(qid, target, idx, total))
                except Exception as ch_err:
                    results.append({
                        "ok": False,
                        "channel_id": target["channel_id"],
                        "channel_label": target.get("channel_label") or target["channel_id"],
                        "error": safe_err(ch_err, 160),
                    })

            ok_list = [r for r in results if r["ok"]]
            lines = [
                f"🎬 *{escape_md(job_data['title'])}*",
                "",
                f"📊 *Hasil Upload Multi-Channel ({len(ok_list)}/{total} Berhasil):*",
                mode_info,
            ]
            done_markup = InlineKeyboardMarkup()
            for r in results:
                lbl = escape_md(r["channel_label"])
                if r["ok"]:
                    extras = " | ".join(
                        part.strip()
                        for part in (r["thumb_note"], r["cmt_note"])
                        if part.strip()
                    )
                    extra_line = f"\n  {extras}" if extras else ""
                    lines.append(f"\n✅ *{lbl}*\n  🔗 {r['video_url']}{extra_line}")
                    if len(done_markup.keyboard) < 8:
                        done_markup.row(
                            InlineKeyboardButton(f"▶️ {r['channel_label'][:18]}", url=r["video_url"]),
                            InlineKeyboardButton("🛠 Studio", url=r["studio_url"]),
                        )
                else:
                    lines.append(f"\n❌ *{lbl}*\n  `{r['error']}`")
            if ok_list and game_hint:
                lines.append(game_hint)
            bot.edit_message_caption(
                "\n".join(lines),
                chat_id,
                preview_msg_id,
                parse_mode="Markdown",
                reply_markup=done_markup if ok_list else None,
            )

        except Exception as e:
            update_caption(f"❌ Gagal upload ke YouTube:\n`{safe_err(e, 300)}`")
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            if job_data.get("source_dir_to_clean"):
                shutil.rmtree(job_data["source_dir_to_clean"], ignore_errors=True)

    run_in_queue(update_caption, upload_job, queue_label=f"Upload {job_data['title'][:22]}", chat_id=chat_id)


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
    if channels:
        mk.row(InlineKeyboardButton("🩺 Cek Kesehatan Token", callback_data="ch_health|0|0"))
    return "\n".join(lines), mk


def render_proxy_menu():
    channels = load_channels()
    clients = sync_oauth_clients()
    lines = [
        "🌐 *Kelola Proxy IP (Akun OAuth & Channel)*",
        "_Atur proxy per akun Google OAuth (/0auth) atau khusus per channel._\n",
    ]
    mk = InlineKeyboardMarkup()
    has_any_proxy = False

    lines.append("🔑 *Proxy per Akun OAuth:*")
    if not clients:
        lines.append("_(Belum ada akun OAuth terdaftar.)_")
    else:
        for ok, entry in clients.items():
            lbl = entry.get("label") or ok
            oa_px = get_oauth_proxy(ok)
            if oa_px:
                has_any_proxy = True
            icon = "🛡️" if oa_px else "🏠"
            lines.append(f"{icon} *{escape_md(lbl)}* (`{ok}`)\n    └ `{escape_md(mask_proxy_url(oa_px))}`")
            mk.row(InlineKeyboardButton(f"🔑 {icon} {lbl[:20]}", callback_data=f"px_oa|{ok}|0"))

    lines.append("\n📺 *Proxy per Channel YouTube:*")
    if not channels:
        lines.append("_(Belum ada channel terhubung. Gunakan /addchannel.)_")
    else:
        for cid, ch in channels.items():
            px, src = get_channel_proxy_info(cid)
            if px:
                has_any_proxy = True
            icon = "🛡️" if px else "🏠"
            src_note = ""
            if src.startswith("oauth:"):
                ok_id = src.split(":", 1)[1]
                ok_lbl = clients.get(ok_id, {}).get("label") or ok_id
                src_note = f" _(via OAuth {escape_md(ok_lbl)})_"
            lines.append(f"{icon} *{escape_md(format_channel_label(ch))}*{src_note}\n    └ `{escape_md(mask_proxy_url(px))}`")
            mk.row(InlineKeyboardButton(f"📺 {icon} {ch['title'][:20]}", callback_data=f"px_ch|{cid}|0"))

    if has_any_proxy:
        mk.row(InlineKeyboardButton("🧪 Tes Semua Proxy", callback_data="px_test_all|0|0"))
    mk.row(InlineKeyboardButton("🔄 Refresh", callback_data="px_ref|0|0"))
    return "\n".join(lines), mk


def render_proxy_oauth_detail(oauth_key):
    clients = sync_oauth_clients()
    entry = clients.get(oauth_key)
    if not entry:
        return "❌ Akun OAuth tidak ditemukan.", InlineKeyboardMarkup()
    lbl = entry.get("label") or oauth_key
    oa_px = get_oauth_proxy(oauth_key)
    status_txt = f"`{escape_md(mask_proxy_url(oa_px))}`" if oa_px else "`Langsung (IP VPS)`"
    txt = (
        f"🔑 *Proxy OAuth: {escape_md(lbl)}*\n\n"
        f"• Status: {status_txt}\n"
        f"• Cakupan: _Login awal (/addchannel), Refresh Token, & semua channel di OAuth ini_"
    )
    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("✏️ Set / Ganti Proxy OAuth", callback_data=f"px_oa_set|{oauth_key}|0"))
    if oa_px:
        mk.row(
            InlineKeyboardButton("🧪 Tes Koneksi IP", callback_data=f"px_oa_test|{oauth_key}|0"),
            InlineKeyboardButton("🗑 Hapus (Pakai IP VPS)", callback_data=f"px_oa_del|{oauth_key}|0"),
        )
    mk.row(
        InlineKeyboardButton("⬅️ Menu Proxy", callback_data="px_ref|0|0"),
        InlineKeyboardButton("🔑 Detail OAuth", callback_data=f"oa_view|{oauth_key}|0"),
    )
    return txt, mk


def render_proxy_channel_detail(cid):
    channels = load_channels()
    ch = channels.get(cid)
    if not ch:
        return "❌ Channel tidak ditemukan.", InlineKeyboardMarkup()
    px, src = get_channel_proxy_info(cid)
    status_txt = f"`{escape_md(mask_proxy_url(px))}`" if px else "`Langsung (IP VPS)`"
    src_note = ""
    oa_key = ""
    if src.startswith("oauth:"):
        oa_key = src.split(":", 1)[1]
        oa_lbl = bot_config.get("oauth_clients", {}).get(oa_key, {}).get("label") or oa_key
        src_note = f"\n• Sumber: _Mengikuti proxy OAuth *{escape_md(oa_lbl)}*_"
    elif src == "channel":
        src_note = "\n• Sumber: _Override khusus channel_"
    txt = (
        f"🌐 *Proxy Channel: {escape_md(format_channel_label(ch))}*\n\n"
        f"• Status: {status_txt}{src_note}\n"
        f"• Cakupan: _YouTube Data API v3, Refresh Token, & Download Sumber_"
    )
    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("✏️ Set / Ganti Proxy Channel", callback_data=f"px_set|{cid}|0"))
    if src == "channel":
        mk.row(
            InlineKeyboardButton("🧪 Tes Koneksi IP", callback_data=f"px_test|{cid}|0"),
            InlineKeyboardButton("🗑 Hapus Override Channel", callback_data=f"px_del|{cid}|0"),
        )
    elif px:
        mk.row(
            InlineKeyboardButton("🧪 Tes Koneksi IP", callback_data=f"px_test|{cid}|0"),
            InlineKeyboardButton("🔑 Atur Proxy OAuth", callback_data=f"px_oa|{oa_key}|0"),
        )
    mk.row(InlineKeyboardButton("⬅️ Kembali ke Menu Proxy", callback_data="px_ref|0|0"))
    return txt, mk


def render_oauth_menu():
    clients = sync_oauth_clients()
    usage = get_oauth_usage_map(clients)
    today_pt, quota_map = get_quota_summary()
    lines = ["🔑 *Kelola Multi-OAuth Google*\n"]
    mk = InlineKeyboardMarkup()
    if not clients:
        lines.append("_(Belum ada file client\\_secret OAuth terdaftar)_")
        lines.append("\nTap tombol *➕ Tambah OAuth* di bawah lalu kirim file `client_secret*.json` dari Google Cloud Console.")
    else:
        for ok, entry in clients.items():
            label = entry.get("label") or ok
            enabled = entry.get("enabled", True)
            max_ch = int(entry.get("max_channels", 0) or 0)
            used_chs = usage.get(ok, [])
            used_cnt = len(used_chs)
            file_ok = bool(get_oauth_secret_path(ok))
            pk = _client_id_to_proj_key(entry.get("client_id", ""))
            q_used = int(quota_map.get(pk, 0))
            if not file_ok:
                badge = "⚠️ File Hilang"
            elif not enabled:
                badge = "⏸ Nonaktif"
            elif max_ch > 0 and used_cnt >= max_ch:
                badge = "⛔ PENUH"
            else:
                badge = "✅ Aktif"
            lim_txt = f"{used_cnt}/{max_ch}" if max_ch > 0 else f"{used_cnt}/∞"
            px_fn = globals().get("get_oauth_proxy")
            oa_px = px_fn(ok) if callable(px_fn) else str(bot_config.get("oauth_proxies", {}).get(ok, "") or "").strip()
            mask_fn = globals().get("mask_proxy_url")
            px_disp = mask_fn(oa_px) if callable(mask_fn) else oa_px
            px_line = f"\n  🌐 Proxy: `{escape_md(px_disp)}`" if oa_px else ""
            lines.append(
                f"• *{escape_md(label)}* (`{pk}`) — {badge}\n"
                f"  📺 Slot: `{lim_txt}` | 📈 Kuota ({today_pt} PT): `{q_used:,}/10,000`\n"
                f"  📄 File: `{escape_md(entry.get('file', '-'))}`{px_line}"
            )
            if used_chs:
                ch_names = ", ".join(escape_md(c.get("title", c["id"])) for c in used_chs[:5])
                if len(used_chs) > 5:
                    ch_names += f", +{len(used_chs) - 5} lagi"
                lines.append(f"  └ Channel: _{ch_names}_")
            mk.row(
                InlineKeyboardButton(
                    f"⚙️ {label[:18]} ({lim_txt})",
                    callback_data=f"oa_view|{ok}|0",
                )
            )
    mk.row(InlineKeyboardButton("➕ Tambah OAuth (.json)", callback_data="oa_add|0|0"))
    return "\n".join(lines), mk


def render_oauth_detail(oauth_key):
    clients = sync_oauth_clients()
    entry = clients.get(oauth_key)
    if not entry:
        return "❌ OAuth tidak ditemukan.", InlineKeyboardMarkup()
    usage = get_oauth_usage_map(clients)
    used_chs = usage.get(oauth_key, [])
    used_cnt = len(used_chs)
    max_ch = int(entry.get("max_channels", 0) or 0)
    enabled = entry.get("enabled", True)
    file_ok = bool(get_oauth_secret_path(oauth_key))
    pk = _client_id_to_proj_key(entry.get("client_id", ""))
    today_pt, quota_map = get_quota_summary()
    q_used = int(quota_map.get(pk, 0))

    if not file_ok:
        st_txt = "⚠️ File JSON tidak ditemukan"
    elif not enabled:
        st_txt = "⏸ Nonaktif"
    elif max_ch > 0 and used_cnt >= max_ch:
        st_txt = "⛔ PENUH (terblokir untuk channel baru)"
    else:
        st_txt = "✅ Aktif"

    px_fn = globals().get("get_oauth_proxy")
    oa_px = px_fn(oauth_key) if callable(px_fn) else str(bot_config.get("oauth_proxies", {}).get(oauth_key, "") or "").strip()
    mask_fn = globals().get("mask_proxy_url")
    px_disp = mask_fn(oa_px) if callable(mask_fn) else (oa_px or "Langsung (IP VPS)")
    lim_label = f"{max_ch} channel" if max_ch > 0 else "Unlimited (tanpa batas)"
    lines = [
        f"🔑 *Detail OAuth — {escape_md(entry.get('label') or oauth_key)}*\n",
        f"• Status: {st_txt}",
        f"• Project Key: `{pk}`",
        f"• File: `{escape_md(entry.get('file', '-'))}`",
        f"• Proxy IP: `{escape_md(px_disp)}`",
        f"• Slot Channel: `{used_cnt}` terpakai / `{lim_label}`",
        f"• Kuota ({today_pt} PT): `{q_used:,}/10,000` unit",
    ]
    if used_chs:
        lines.append("\n*Channel Terhubung:*")
        for c in used_chs:
            lines.append(f"  • {escape_md(format_channel_label(c))}")

    mk = InlineKeyboardMarkup()
    mk.row(
        InlineKeyboardButton("🔢 Set Limit Channel", callback_data=f"oa_limm|{oauth_key}|0"),
        InlineKeyboardButton("✏️ Ubah Label", callback_data=f"oa_lbl|{oauth_key}|0"),
    )
    mk.row(InlineKeyboardButton("🌐 Atur Proxy OAuth", callback_data=f"px_oa|{oauth_key}|0"))
    tog_lbl = "⏸ Nonaktifkan" if enabled else "▶️ Aktifkan"
    mk.row(
        InlineKeyboardButton(tog_lbl, callback_data=f"oa_tog|{oauth_key}|0"),
        InlineKeyboardButton("🗑 Hapus OAuth", callback_data=f"oa_dela|{oauth_key}|0"),
    )
    mk.row(InlineKeyboardButton("⬅️ Kembali ke /0auth", callback_data="oa_list|0|0"))
    return "\n".join(lines), mk


def render_oauth_limit_menu(oauth_key):
    clients = sync_oauth_clients()
    entry = clients.get(oauth_key)
    if not entry:
        return "❌ OAuth tidak ditemukan.", InlineKeyboardMarkup()
    usage = get_oauth_usage_map(clients)
    used_cnt = len(usage.get(oauth_key, []))
    max_ch = int(entry.get("max_channels", 0) or 0)
    lim_label = f"{max_ch} channel" if max_ch > 0 else "Unlimited"
    text = (
        f"🔢 *Atur Limit Channel — {escape_md(entry.get('label') or oauth_key)}*\n\n"
        f"Terpakai saat ini: `{used_cnt}` channel\n"
        f"Limit saat ini: `{lim_label}`\n\n"
        f"Pilih batas maksimal channel untuk akun OAuth ini (jika penuh, tidak bisa dipaksa tambah channel baru):"
    )
    mk = InlineKeyboardMarkup()
    mk.row(
        InlineKeyboardButton("1", callback_data=f"oa_lim|{oauth_key}|1"),
        InlineKeyboardButton("2", callback_data=f"oa_lim|{oauth_key}|2"),
        InlineKeyboardButton("3", callback_data=f"oa_lim|{oauth_key}|3"),
        InlineKeyboardButton("5", callback_data=f"oa_lim|{oauth_key}|5"),
        InlineKeyboardButton("10", callback_data=f"oa_lim|{oauth_key}|10"),
    )
    mk.row(
        InlineKeyboardButton("♾️ Unlimited (0)", callback_data=f"oa_lim|{oauth_key}|0"),
        InlineKeyboardButton("✏️ Angka Custom", callback_data=f"oa_limc|{oauth_key}|0"),
    )
    mk.row(InlineKeyboardButton("⬅️ Kembali", callback_data=f"oa_view|{oauth_key}|0"))
    return text, mk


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

    lines.append("\n⚙️ *Antrean Lokal (VPS)*")
    queue_snap = get_queue_snapshot()
    if not queue_snap:
        lines.append("_(Tidak ada proses aktif)_")
    else:
        for qid, q in queue_snap:
            lines.append(f"• `{qid}` | {escape_md(q['label'])} — _{escape_md(q['status'])}_")

    if errs:
        lines.append("\n⚠️ _Error: " + escape_md("; ".join(errs)) + "_")

    mk = InlineKeyboardMarkup()
    if pend_cmts:
        mk.row(InlineKeyboardButton(f"💬 Kelola Komen Tertahan ({len(pend_cmts)})", callback_data=f"pcm_list|{filter_ch}|0"))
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


def render_pending_comments_menu(filter_ch="all"):
    items = load_pending_comments()
    if filter_ch != "all":
        items = [c for c in items if c.get("channel_id") == filter_ch]

    lines = ["💬 *Kelola Antrean Komentar Tertahan*\n"]
    mk = InlineKeyboardMarkup()
    if not items:
        lines.append("_(Tidak ada komentar yang sedang mengantri)_")
    else:
        channels = load_channels()
        for idx, c in enumerate(items[:10], 1):
            try:
                dt_l = datetime.fromisoformat(c["publish_at_iso"].replace("Z", "+00:00")).astimezone(LOCAL_TZ)
                t_c = dt_l.strftime(f"%d %b, %H:%M {TZ_LABEL}")
            except Exception:
                t_c = "-"
            ch_name = channels.get(c.get("channel_id", ""), {}).get("title", "-")
            vtitle = (c.get("title") or c["video_id"])[:38]
            lines.append(
                f"{idx}. *{escape_md(vtitle)}* (`{c['video_id']}`)\n"
                f"   📺 {escape_md(ch_name)} | 🕒 `{t_c}`\n"
                f"   💬 `{escape_md(c['comment_text'][:70])}`"
            )
            mk.row(
                InlineKeyboardButton(f"✏️ Ganti #{idx}", callback_data=f"pcm_edit|{c['id']}|{filter_ch}"),
                InlineKeyboardButton(f"🗑 Hapus #{idx}", callback_data=f"pcm_del|{c['id']}|{filter_ch}"),
            )
        if len(items) > 1:
            mk.row(InlineKeyboardButton("🗑 Hapus Semua Antrean", callback_data=f"pcm_clr|{filter_ch}|0"))
    mk.row(InlineKeyboardButton("⬅️ Kembali ke Jadwal", callback_data=f"jdw|{filter_ch}|0"))
    return "\n".join(lines), mk


# ==============================================================================
# COMMAND HANDLERS
# ==============================================================================
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    uid = message.from_user.id
    if is_admin_id(uid):
        channels = load_channels()
        teks = (
            "🤖 *YouTube Downloader & Auto-Uploader Bot (Admin)*\n\n"
            "• Kirim **Link YouTube** untuk *Download* atau *Auto-Edit & Upload*.\n"
            "• Kirim langsung **Video Mentahan (hingga 2 GB)** untuk Auto-Edit & Upload.\n"
            "• Cookies YouTube dibaca otomatis dari profil Firefox di VPS.\n\n"
            "*Menu Utama:*\n"
            "• `/channel` | `/addchannel` | `/0auth` — Multi-Channel & Multi-OAuth\n"
            "• `/aset` — Kelola Intro, Outro & Overlay PNG per channel\n"
            "• `/podcast` — Kelola & buat Podcast YouTube (auto-crop 1:1)\n"
            "• `/jadwal` — Cek jadwal tayang, antrean & komentar tertahan\n"
            "• `/komen` | `/setkomen` — Kirim komentar & template auto-komen\n"
            "• `/status` | `/setdeskripsi` | `/listuser` | `/update_bot` | `/restart`\n\n"
            f"🍪 Cookies YouTube: `Firefox` | 📺 Channel: `{len(channels)}` terdaftar"
        )
        bot.reply_to(message, teks, parse_mode="Markdown")
        return

    if can_auto_upload(uid):
        my_ch = get_accessible_channels(uid)
        bot.reply_to(
            message,
            "🤖 *YouTube Downloader & Auto-Uploader Bot*\n\n"
            "• Kirim **Link YouTube** untuk *Download* atau *Auto-Upload*.\n"
            "• Kirim langsung **Video Mentahan (hingga 2 GB)** untuk Auto-Upload.\n"
            "• Gunakan `/addchannel` untuk menghubungkan channel YouTube Anda (menunggu ACC Admin).\n"
            "• Gunakan `/batal` untuk membatalkan input aktif.\n\n"
            f"📺 Channel Anda: `{len(my_ch)}` terdaftar",
            parse_mode="Markdown",
        )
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
        get_admin_notify_chat_id(),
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


@bot.message_handler(commands=["proxy"])
def cmd_proxy(message):
    if not is_admin_id(message.from_user.id):
        return
    txt, mk = render_proxy_menu()
    bot.reply_to(message, txt, parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=["0auth"])
def cmd_oauth(message):
    if not is_admin_id(message.from_user.id):
        return
    txt, mk = render_oauth_menu()
    bot.reply_to(message, txt, parse_mode="Markdown", reply_markup=mk)


@bot.message_handler(commands=["addchannel"])
def cmd_addchannel(message):
    if not can_auto_upload(message.from_user.id):
        return
    prompt_addchannel_oauth(message.chat.id, message.from_user.id)


def prompt_addchannel_oauth(chat_id, owner_id=None):
    if owner_id is None:
        owner_id = ADMIN_ID
    clients = sync_oauth_clients()
    if not clients:
        if is_admin_id(owner_id):
            mk = InlineKeyboardMarkup()
            mk.row(InlineKeyboardButton("🔑 Kelola /0auth", callback_data="oa_open|0|0"))
            bot.send_message(
                chat_id,
                "❌ Belum ada file OAuth (`client_secret*.json`). Tambahkan dulu lewat `/0auth`.",
                parse_mode="Markdown",
                reply_markup=mk,
            )
        else:
            bot.send_message(chat_id, "❌ OAuth belum dikonfigurasi oleh Admin.")
        return

    if not is_admin_id(owner_id):
        chosen = pick_auto_oauth_key()
        if not chosen:
            bot.send_message(
                chat_id,
                "⛔ Semua slot OAuth untuk menambah channel sedang penuh. Silakan hubungi Admin.",
            )
            return
        start_oauth_flow(chat_id, owner_id, oauth_key=chosen)
        return

    usage = get_oauth_usage_map(clients)
    _, quota_map = get_quota_summary()
    available_keys = []
    for ok in clients:
        allowed, _, _, _ = can_use_oauth_for_channel(ok)
        if allowed:
            available_keys.append(ok)

    if not available_keys:
        lines = ["⛔ *Semua akun OAuth penuh atau nonaktif (tidak bisa dipaksa):*\n"]
        for ok, entry in clients.items():
            used_cnt = len(usage.get(ok, []))
            max_ch = int(entry.get("max_channels", 0) or 0)
            lim_txt = f"{used_cnt}/{max_ch}" if max_ch > 0 else f"{used_cnt}/∞"
            st = "⚠️ File hilang" if not get_oauth_secret_path(ok) else ("⏸ Nonaktif" if not entry.get("enabled", True) else "⛔ PENUH")
            lines.append(f"• *{escape_md(entry.get('label') or ok)}* (`{lim_txt}`) — {st}")
        lines.append("\nTambahkan OAuth baru atau ubah limit di `/0auth`.")
        mk = InlineKeyboardMarkup()
        mk.row(InlineKeyboardButton("🔑 Buka /0auth", callback_data="oa_open|0|0"))
        bot.send_message(chat_id, "\n".join(lines), parse_mode="Markdown", reply_markup=mk)
        return

    if len(clients) == 1:
        start_oauth_flow(chat_id, owner_id, oauth_key=available_keys[0])
        return

    lines = ["🔑 *Pilih Akun OAuth untuk Tambah Channel*\n"]
    mk = InlineKeyboardMarkup()
    for ok, entry in clients.items():
        label = entry.get("label") or ok
        used_cnt = len(usage.get(ok, []))
        max_ch = int(entry.get("max_channels", 0) or 0)
        lim_txt = f"{used_cnt}/{max_ch}" if max_ch > 0 else f"{used_cnt}/∞"
        pk = _client_id_to_proj_key(entry.get("client_id", ""))
        q_used = int(quota_map.get(pk, 0))
        allowed, reason, _, _ = can_use_oauth_for_channel(ok)
        if allowed:
            lines.append(f"• ✅ *{escape_md(label)}* — Slot `{lim_txt}` | Kuota `{q_used:,}/10,000`")
            mk.row(InlineKeyboardButton(f"🔑 {label[:18]} ({lim_txt} ch)", callback_data=f"oa_pick|{ok}|0"))
        else:
            st_lbl = "PENUH" if reason == "full" else ("Nonaktif" if reason == "disabled" else "File hilang")
            lines.append(f"• ⛔ *{escape_md(label)}* — `{lim_txt}` ({st_lbl})")
            mk.row(InlineKeyboardButton(f"⛔ {label[:16]} ({lim_txt} {st_lbl})", callback_data=f"oa_blk|{ok}|0"))
    mk.row(InlineKeyboardButton("⚙️ Kelola /0auth", callback_data="oa_open|0|0"))
    bot.send_message(chat_id, "\n".join(lines), parse_mode="Markdown", reply_markup=mk)


def start_oauth_flow(chat_id, owner_id=None, oauth_key=None):
    if owner_id is None:
        owner_id = ADMIN_ID
    clients = sync_oauth_clients()
    if oauth_key is None:
        oauth_key = pick_auto_oauth_key() if clients else None
    if not oauth_key or oauth_key not in clients:
        bot.send_message(chat_id, "❌ Tidak ada akun OAuth yang tersedia. Atur di `/0auth`.", parse_mode="Markdown")
        return

    allowed, reason, used_cnt, max_ch = can_use_oauth_for_channel(oauth_key)
    entry = clients[oauth_key]
    label = entry.get("label") or oauth_key
    if not allowed:
        if reason == "full":
            bot.send_message(
                chat_id,
                f"⛔ OAuth *{escape_md(label)}* sudah mencapai batas ({used_cnt}/{max_ch} channel) dan tidak bisa dipaksa.",
                parse_mode="Markdown",
            )
        elif reason == "disabled":
            bot.send_message(chat_id, f"⏸ OAuth *{escape_md(label)}* sedang dinonaktifkan di `/0auth`.", parse_mode="Markdown")
        else:
            bot.send_message(chat_id, f"❌ File OAuth untuk *{escape_md(label)}* tidak ditemukan.", parse_mode="Markdown")
        return

    secret_path = get_oauth_secret_path(oauth_key)
    if not secret_path:
        bot.send_message(chat_id, "❌ File client_secret JSON tidak ditemukan di folder bot.")
        return

    flow = Flow.from_client_secrets_file(
        secret_path, scopes=SCOPES, redirect_uri="http://localhost"
    )
    auth_url, _ = flow.authorization_url(
        prompt="consent", access_type="offline", include_granted_scopes="true"
    )
    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("🔗 Buka Login Google", url=auth_url))
    oauth_note = f"🔑 OAuth: {label}\n" if is_admin_id(owner_id) else ""
    sent = bot.send_message(
        chat_id,
        f"🔐 Tambah Channel Baru\n{oauth_note}\n"
        "1️⃣ Tap tombol '🔗 Buka Login Google' di bawah (atau salin link ini ke Chrome/Safari):\n\n"
        f"{auth_url}\n\n"
        "2️⃣ Login Google → pilih Channel/Brand Account → centang SEMUA izin → klik Izinkan.\n"
        "3️⃣ Browser akan membuka halaman localhost error (itu normal).\n"
        "4️⃣ Salin seluruh URL dari address bar browser lalu kirim ke chat ini.\n"
        "Ketik /batal untuk membatalkan.",
        reply_markup=mk,
    )
    pending_input[pi_key(chat_id, owner_id)] = {
        "type": "oauth_url",
        "flow": flow,
        "oauth_key": oauth_key,
        "prompt_msg_id": sent.message_id,
        "owner_id": owner_id,
    }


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


def build_template_target_markup(kind):
    mk = InlineKeyboardMarkup()
    mk.row(InlineKeyboardButton("🌐 Global (Semua Channel)", callback_data=f"tmpl_pick|{kind}|global"))
    for cid, ch in load_channels().items():
        mk.row(InlineKeyboardButton(f"📺 {format_channel_label(ch)}", callback_data=f"tmpl_pick|{kind}|{cid}"))
    return mk


@bot.message_handler(commands=["setkomen"])
def cmd_setkomen(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().lower() == "hapus":
        set_channel_template("global", "comment", "")
        bot.reply_to(message, "🗑️ Template komentar otomatis global dihapus.")
        return
    if len(parts) == 2:
        set_channel_template("global", "comment", parts[1].strip())
        bot.reply_to(message, "✅ Template komentar otomatis global disimpan!")
        return
    curr = bot_config.get("comment_template")
    prev = f"\n\n*Template global saat ini:*\n`{escape_md(curr[:250])}`" if curr else ""
    bot.reply_to(
        message,
        f"💬 *Atur Template Komentar Otomatis*{prev}\n\n"
        f"Placeholder tersedia: `{{JUDUL}}`, `{{CHANNEL}}`, `{{TANGGAL}}`\n"
        f"Pilih target template di bawah (atau ketik `/setkomen hapus`):",
        parse_mode="Markdown",
        reply_markup=build_template_target_markup("comment"),
    )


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
    api_mode_txt = f"Local Bot API ({LOCAL_BOT_API_URL}, Limit 2 GB)" if USE_LOCAL_BOT_API else "Telegram Official API (Limit 50 MB)"
    today_pt, quota_map = get_quota_summary()
    oauth_clients = sync_oauth_clients(save_if_changed=False)
    pk_labels = {
        _client_id_to_proj_key(entry.get("client_id", "")): entry.get("label") or ok
        for ok, entry in oauth_clients.items()
    }
    if quota_map:
        q_lines = []
        for pk, used_u in quota_map.items():
            rem_up = max(0, (10000 - used_u) // 1750)
            lbl = pk_labels.get(pk)
            pk_disp = f"{escape_md(lbl)} (`{pk}`)" if lbl else f"`{pk}`"
            q_lines.append(f"  • {pk_disp}: `{used_u:,}/10,000` unit (~sisa {rem_up} upload)")
        quota_txt = f"\n📈 *Estimasi Kuota YouTube ({today_pt} PT):*\n" + "\n".join(q_lines)
    else:
        quota_txt = f"\n📈 *Estimasi Kuota YouTube ({today_pt} PT):* `0/10,000` unit (~5 upload)"
    teks = (
        "📊 *Status Server Bot (VPS)*\n\n"
        f"💾 Penyimpanan: `{free_gb:.2f} GB` tersisa dari `{total_gb:.2f} GB` ({used_pct:.1f}%)\n"
        f"⚙️ Proses Aktif: `{active_tasks}/{MAX_CONCURRENT}` | ⏳ Antrean: `{queued_tasks}`\n"
        f"💬 Komentar Tertahan: `{pend_cmt_cnt}` antrean\n"
        f"📺 Channel Terhubung: `{len(channels)}` channel\n"
        f"🔑 Akun OAuth: `{len(oauth_clients)}` terdaftar\n"
        f"👥 Teman Diizinkan: `{len(bot_config['allowed_users'])}` orang\n"
        f"🍪 Cookies YouTube: `Firefox`\n"
        f"🌐 Bot API: `{api_mode_txt}`{quota_txt}"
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
    lines = ["👥 *Daftar Teman Terdaftar:*\n"]
    for uid, info in users.items():
        role_badge = "🚀 Auto Upload" if info.get("auto_upload") else "📥 Downloader"
        lines.append(f"• {escape_md(info.get('name', 'User'))} ({escape_md(info.get('username', '-'))}) — `{uid}` [{role_badge}]")
    lines.append("\n• Beri izin upload: `/accupload <ID>`")
    lines.append("• Cabut izin upload: `/cabutupload <ID>`")
    lines.append("• Hapus akses: `/hapususer <ID>`")
    bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")


@bot.message_handler(commands=["accupload"])
def cmd_accupload(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(message, "Gunakan format: `/accupload 123456789`", parse_mode="Markdown")
        return
    target_id = parts[1]
    users = bot_config["allowed_users"]
    if target_id in users:
        users[target_id]["auto_upload"] = True
    else:
        users[target_id] = {"name": "Manual", "username": "-", "auto_upload": True}
    save_config(bot_config)
    bot.reply_to(message, f"🚀 Izin *Auto Upload* diberikan ke ID `{target_id}`.", parse_mode="Markdown")
    try:
        bot.send_message(
            int(target_id),
            "🎉 *Selamat!* Admin telah meng-ACC fitur **Auto Upload** untuk akun Anda.\n"
            "Gunakan `/addchannel` untuk menghubungkan channel YouTube Anda (menunggu ACC Admin), atau ketik `/start` untuk melihat panduan.",
            parse_mode="Markdown",
        )
    except Exception:
        pass


@bot.message_handler(commands=["cabutupload"])
def cmd_cabutupload(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(message, "Gunakan format: `/cabutupload 123456789`", parse_mode="Markdown")
        return
    target_id = parts[1]
    users = bot_config["allowed_users"]
    if target_id not in users:
        bot.reply_to(message, f"⚠️ ID `{target_id}` tidak ditemukan di daftar user.", parse_mode="Markdown")
        return
    users[target_id]["auto_upload"] = False
    save_config(bot_config)
    bot.reply_to(message, f"🔒 Izin *Auto Upload* untuk ID `{target_id}` dicabut (tetap bisa Downloader).", parse_mode="Markdown")
    try:
        bot.send_message(int(target_id), "ℹ️ Izin **Auto Upload** Anda telah dicabut oleh Admin. Anda masih dapat menggunakan fitur Downloader.", parse_mode="Markdown")
    except Exception:
        pass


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
    parts = message.text.split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().lower() == "hapus":
        set_channel_template("global", "desc", "")
        bot.reply_to(message, "🗑️ Template deskripsi global dihapus.")
        return
    if len(parts) == 2:
        set_channel_template("global", "desc", parts[1].strip())
        bot.reply_to(message, "✅ Template deskripsi global disimpan!")
        return
    curr = bot_config.get("desc_template")
    prev = f"\n\n*Template global saat ini:*\n`{escape_md(curr[:250])}`" if curr else ""
    bot.reply_to(
        message,
        f"📝 *Atur Template Deskripsi*{prev}\n\n"
        f"Placeholder tersedia: `{{JUDUL}}`, `{{CHANNEL}}`, `{{TANGGAL}}`\n"
        f"Pilih target template di bawah (atau ketik `/setdeskripsi hapus`):",
        parse_mode="Markdown",
        reply_markup=build_template_target_markup("desc"),
    )


def create_and_send_backup(target_chat_id, wait_msg_id=None, is_auto=False):
    ts = datetime.now(LOCAL_TZ).strftime("%Y%m%d_%H%M%S")
    zip_path = os.path.join(BASE_DIR, f"backup_bot_yt_{ts}.zip")
    try:
        def _write_backup(include_assets):
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fn in os.listdir(BASE_DIR):
                    fp = os.path.join(BASE_DIR, fn)
                    if os.path.isfile(fp) and (
                        fn in (".env", "cookies.txt", "bot_config.json", "channels.json", "pending_comments.json", "quota_usage.json")
                        or (fn.startswith("client_secret") and fn.endswith(".json"))
                    ):
                        zf.write(fp, arcname=os.path.join("backup-bot-yt", fn))
                dirs_to_pack = [TOKENS_DIR] + ([ASSETS_DIR] if include_assets else [])
                for root_dir in dirs_to_pack:
                    if os.path.exists(root_dir):
                        for root, _, files in os.walk(root_dir):
                            for f in files:
                                full = os.path.join(root, f)
                                rel = os.path.relpath(full, BASE_DIR)
                                zf.write(full, arcname=os.path.join("backup-bot-yt", rel))

        _write_backup(include_assets=True)
        note = "Lengkap (konfigurasi, token & aset)"
        if not USE_LOCAL_BOT_API and os.path.getsize(zip_path) > 45 * 1024 * 1024:
            _write_backup(include_assets=False)
            note = "Konfigurasi & token saja (aset >45 MB dilewati karena mode Official API)"

        sz = format_size(os.path.getsize(zip_path))
        prefix = "🤖 *Auto-Backup Mingguan*" if is_auto else "📦 *Backup Bot Selesai*"
        with open(zip_path, "rb") as doc:
            bot.send_document(
                target_chat_id, doc,
                caption=f"{prefix} ({sz})\n_{note}_\n⚠️ _Simpan di tempat aman (berisi token & .env)._",
                parse_mode="Markdown",
            )
        if wait_msg_id:
            safe_delete(target_chat_id, wait_msg_id)
    except Exception as e:
        if wait_msg_id:
            bot.edit_message_text(f"❌ Gagal membuat backup:\n`{safe_err(e, 250)}`", target_chat_id, wait_msg_id, parse_mode="Markdown")
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)


@bot.message_handler(commands=["backup"])
def cmd_backup(message):
    if not is_admin_id(message.from_user.id):
        return
    wait = bot.reply_to(message, "⏳ Mengarsipkan konfigurasi, token & aset...")
    threading.Thread(target=lambda: create_and_send_backup(message.chat.id, wait.message_id, is_auto=False), daemon=True).start()


@bot.message_handler(commands=["restore"])
def cmd_restore(message):
    if not is_admin_id(message.from_user.id):
        return
    if message.chat.type != "private":
        bot.reply_to(message, "🔒 Jalankan `/restore` di chat pribadi dengan bot.")
        return

    key = pi_key(message.chat.id, message.from_user.id)
    state = pending_input.get(key)
    parts = (message.text or "").split(maxsplit=1)
    action = parts[1].strip().lower() if len(parts) > 1 else ""

    if action == "cancel":
        if state and state.get("type") == "restore_processing":
            bot.reply_to(message, "⏳ restore.zip sedang diperiksa dan belum bisa dibatalkan.")
            return
        state = pending_input.pop(key, None)
        if state and state.get("plan"):
            discard_restore_plan(state["plan"])
        bot.reply_to(message, "🛑 Proses restore dibatalkan.")
        return

    if action == "confirm":
        if not state or state.get("type") != "restore_confirm" or not state.get("plan"):
            bot.reply_to(message, "Tidak ada restore yang menunggu konfirmasi. Kirim `/restore` lalu `restore.zip` terlebih dahulu.")
            return
        if time.time() - state.get("created_at", 0) > RESTORE_CONFIRM_TTL:
            pending_input.pop(key, None)
            discard_restore_plan(state["plan"])
            bot.reply_to(message, "⏱️ Konfirmasi restore kedaluwarsa. Jalankan `/restore` lagi.")
            return
        pending_input.pop(key, None)
        wait = bot.reply_to(message, "⏳ Menerapkan restore...")
        threading.Thread(
            target=_apply_restore_job,
            args=(message, state["plan"], wait),
            daemon=True,
        ).start()
        return

    if action:
        bot.reply_to(message, "Gunakan `/restore`, `/restore confirm`, atau `/restore cancel`.")
        return
    if state and state.get("type") == "restore_processing":
        bot.reply_to(message, "⏳ restore.zip sedang diperiksa. Tunggu sebentar.")
        return
    if state and state.get("type") not in ("await_restore", "restore_confirm"):
        bot.reply_to(message, "Selesaikan atau batalkan input aktif sebelum memulai restore.")
        return
    if state and state.get("plan"):
        discard_restore_plan(state["plan"])

    pending_input[key] = {"type": "await_restore", "created_at": time.time()}
    bot.reply_to(
        message,
        "Kirim file backup `.zip` (`backup_bot_yt_*.zip` atau `restore.zip`) sebagai dokumen di chat pribadi ini. "
        "Saya akan memeriksa isinya dan meminta konfirmasi sebelum menimpa file.",
    )


@bot.message_handler(commands=["autobackup"])
def cmd_autobackup(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.strip().split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg == "on":
        bot_config["auto_backup_enabled"] = True
        save_config(bot_config)
        bot.reply_to(message, "✅ Auto-backup mingguan *DIAKTIFKAN* (dikirim setiap 7 hari ke chat Admin).", parse_mode="Markdown")
    elif arg == "off":
        bot_config["auto_backup_enabled"] = False
        save_config(bot_config)
        bot.reply_to(message, "🔕 Auto-backup mingguan *DINONAKTIFKAN*.", parse_mode="Markdown")
    elif arg == "now":
        wait = bot.reply_to(message, "⏳ Menjalankan backup sekarang ke chat Admin...")
        bot_config["last_auto_backup_ts"] = time.time()
        save_config(bot_config)
        threading.Thread(target=lambda: create_and_send_backup(message.chat.id, wait.message_id, is_auto=True), daemon=True).start()
    else:
        st = "✅ Aktif" if bot_config.get("auto_backup_enabled", True) else "🔕 Nonaktif"
        last_ts = float(bot_config.get("last_auto_backup_ts", 0))
        last_lbl = datetime.fromtimestamp(last_ts, LOCAL_TZ).strftime("%d-%m-%Y %H:%M") if last_ts else "Belum pernah"
        bot.reply_to(
            message,
            f"🤖 *Status Auto-Backup Mingguan:* {st}\n"
            f"🕒 *Backup Terakhir:* `{last_lbl} {TZ_LABEL}`\n\n"
            f"Gunakan `/autobackup on`, `/autobackup off`, atau `/autobackup now`.",
            parse_mode="Markdown",
        )


@bot.message_handler(commands=["setjam"])
def cmd_setslot(message):
    if not is_admin_id(message.from_user.id):
        return
    parts = message.text.strip().split(maxsplit=1)
    if len(parts) == 1:
        curr = bot_config.get("schedule_slots") or ["12:00", "19:00"]
        bot.reply_to(
            message,
            f"⏰ *Slot Jam Tayang Inline & Smart Schedule ({TZ_LABEL}):*\n`{', '.join(curr)}`\n\n"
            f"Untuk mengubah, ketik:\n`/setjam 17:30` atau `/setjam 12:00, 19:00`",
            parse_mode="Markdown",
        )
        return
    raw_slots = [s.strip() for s in re.split(r"[,;\s]+", parts[1]) if s.strip()]
    valid_slots = []
    for s in raw_slots:
        m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", s)
        if not m:
            bot.reply_to(message, f"❌ Format jam tidak valid: `{escape_md(s)}`. Gunakan format `HH:MM` (contoh: `12:00, 19:00`).", parse_mode="Markdown")
            return
        hhmm = f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"
        if hhmm not in valid_slots:
            valid_slots.append(hhmm)
    if not valid_slots:
        bot.reply_to(message, "❌ Minimal masukkan 1 slot jam tayang.")
        return
    valid_slots.sort()
    bot_config["schedule_slots"] = valid_slots
    save_config(bot_config)
    bot.reply_to(message, f"✅ Slot Smart Schedule diperbarui ({TZ_LABEL}):\n`{', '.join(valid_slots)}`", parse_mode="Markdown")


@bot.message_handler(commands=["update_ytdlp"])
def cmd_update_ytdlp(message):
    if not is_admin_id(message.from_user.id):
        return
    status_msg = bot.reply_to(message, "⏳ Memperbarui `yt-dlp`...", parse_mode="Markdown")

    def updater():
        try:
            res = subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp", "yt-dlp-ejs"], capture_output=True, text=True, timeout=180)
            last = "\n".join((res.stdout or res.stderr or "").strip().splitlines()[-6:])
            icon = "✅ *Selesai!*" if res.returncode == 0 else "❌ *Gagal:*"
            bot.edit_message_text(f"{icon}\n\n`{escape_md(last[:600])}`", message.chat.id, status_msg.message_id, parse_mode="Markdown")
        except Exception as e:
            bot.edit_message_text(f"❌ Error: `{safe_err(e, 300)}`", message.chat.id, status_msg.message_id, parse_mode="Markdown")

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
    with state_lock:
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
    if not is_allowed_id(message.from_user.id):
        return
    key = pi_key(message.chat.id, message.from_user.id)
    state = pending_input.get(key)
    if state and state.get("type") == "restore_processing":
        bot.reply_to(message, "⏳ restore.zip sedang diperiksa dan belum bisa dibatalkan.")
        return
    state = pending_input.pop(key, None)
    if state:
        if state.get("plan"):
            discard_restore_plan(state["plan"])
        safe_delete(message.chat.id, state.get("prompt_msg_id"))
        bot.reply_to(message, "❌ Input dibatalkan.")
    else:
        bot.reply_to(message, "ℹ️ Tidak ada input aktif.")


MAX_RESTORE_UPLOAD_BYTES = 2 * 1024**3
RESTORE_CONFIRM_TTL = 15 * 60


def _prepare_restore_upload(message, pkey, status_msg):
    upload_path = None
    plan = None
    try:
        doc = message.document
        file_size = getattr(doc, "file_size", None)
        if file_size and file_size > MAX_RESTORE_UPLOAD_BYTES:
            raise RestoreArchiveError("restore.zip melewati batas unggah 2 GB.")
        fd, upload_path = tempfile.mkstemp(prefix=".restore_upload_", suffix=".zip", dir=BASE_DIR)
        os.close(fd)
        os.chmod(upload_path, 0o600)
        download_tg_file(doc.file_id, upload_path)
        if os.path.getsize(upload_path) > MAX_RESTORE_UPLOAD_BYTES:
            raise RestoreArchiveError("restore.zip melewati batas unggah 2 GB.")

        plan = prepare_restore_archive(upload_path, BASE_DIR)
        pending_input[pkey] = {
            "type": "restore_confirm",
            "plan": plan,
            "created_at": time.time(),
        }
        preview = "\n".join(f"• {name}" for name in plan.files[:12])
        if len(plan.files) > 12:
            preview += f"\n• ... dan {len(plan.files) - 12} file lainnya"
        note = "\n.env diabaikan dan tidak dipulihkan." if plan.ignored else "\n.env tidak dipulihkan."
        text = (
            f"✅ Arsip valid: {len(plan.files)} file ({format_size(plan.total_bytes)}).\n"
            f"Yang akan dipulihkan:\n{preview}\n\n"
            "File yang tidak ada di ZIP tidak akan dihapus."
            f"{note}\n\n"
            "Balas `/restore confirm` untuk menerapkan atau `/restore cancel` untuk membatalkan."
        )
        bot.edit_message_text(text, message.chat.id, status_msg.message_id)
    except RestoreArchiveError as exc:
        if plan:
            discard_restore_plan(plan)
        pending_input.pop(pkey, None)
        bot.edit_message_text(f"❌ restore.zip ditolak: {exc}", message.chat.id, status_msg.message_id)
    except Exception:
        if plan:
            discard_restore_plan(plan)
        pending_input.pop(pkey, None)
        bot.edit_message_text(
            "❌ Gagal membaca restore.zip dari Telegram. File yang ada belum diubah.",
            message.chat.id,
            status_msg.message_id,
        )
    finally:
        if upload_path and os.path.exists(upload_path):
            try:
                os.remove(upload_path)
            except OSError:
                pass


def _apply_restore_job(message, plan, status_msg):
    try:
        restored_count = apply_restore_plan(plan, BASE_DIR)
        bot.edit_message_text(
            f"✅ Restore selesai: {restored_count} file dipulihkan. File yang tidak ada di ZIP tetap dibiarkan.",
            message.chat.id,
            status_msg.message_id,
        )
        restart_bot_process()
    except RestoreArchiveError as exc:
        bot.edit_message_text(f"❌ Restore gagal: {exc}", message.chat.id, status_msg.message_id)
    except Exception:
        bot.edit_message_text(
            "❌ Restore gagal. Periksa log server; file sebelumnya dipulihkan sebisa mungkin.",
            message.chat.id,
            status_msg.message_id,
        )
    finally:
        discard_restore_plan(plan)


# ==============================================================================
# MEDIA HANDLER (COOKIES, RESTORE ZIP, ASET, COVER PODCAST, SEO.TXT, VIDEO MENTAHAN <=2GB)
# ==============================================================================
@bot.message_handler(content_types=["document", "video", "photo"])
def handle_media(message):
    uid = message.from_user.id
    if not can_auto_upload(uid):
        return
    chat_id = message.chat.id
    pkey = pi_key(chat_id, uid)
    state = pending_input.get(pkey)

    # 0. Restore arsip hanya untuk admin di private chat (mendukung restore.zip & backup_bot_yt_*.zip).
    doc_name_low = (message.document.file_name or "").lower() if message.document else ""
    is_restore_zip = bool(
        message.document
        and doc_name_low.endswith(".zip")
        and (
            doc_name_low == "restore.zip"
            or doc_name_low.startswith("backup_bot_yt_")
            or (state and state.get("type") == "await_restore")
        )
    )
    if is_restore_zip:
        if not is_admin_id(uid):
            return
        if message.chat.type != "private":
            bot.reply_to(message, "🔒 Jalankan `/restore` dan kirim arsip di chat pribadi dengan bot.")
            return
        if not state or state.get("type") != "await_restore":
            bot.reply_to(message, "Ketik `/restore` terlebih dahulu, lalu kirim file backup `.zip` sebagai dokumen.")
            return
        if message.document.file_size and message.document.file_size > MAX_RESTORE_UPLOAD_BYTES:
            pending_input.pop(pkey, None)
            bot.reply_to(message, "❌ `restore.zip` melewati batas unggah 2 GB.")
            return
        pending_input[pkey] = {"type": "restore_processing", "created_at": time.time()}
        wait = bot.reply_to(message, "⏳ Memeriksa dan menyiapkan restore.zip...")
        threading.Thread(
            target=_prepare_restore_upload,
            args=(message, pkey, wait),
            daemon=True,
        ).start()
        return

    # 1b. Upload file client_secret*.json untuk Multi-OAuth /0auth (Khusus Admin)
    doc_fname = (message.document.file_name or "") if message.document else ""
    is_oauth_json_upload = bool(
        message.document
        and (
            (state and state.get("type") == "await_oauth_json")
            or (
                doc_fname.lower().startswith("client_secret")
                and doc_fname.lower().endswith(".json")
            )
        )
    )
    if is_oauth_json_upload:
        if not is_admin_id(uid):
            return
        if not doc_fname.lower().endswith(".json"):
            bot.reply_to(message, "❌ File OAuth harus berformat `.json` (`client_secret*.json`). Kirim ulang atau ketik `/batal`.", parse_mode="Markdown")
            return
        tmp_oauth = None
        try:
            fd, tmp_oauth = tempfile.mkstemp(prefix=".oauth_upload_", suffix=".json", dir=BASE_DIR)
            os.close(fd)
            os.chmod(tmp_oauth, 0o600)
            download_tg_file(message.document.file_id, tmp_oauth)
            with open(tmp_oauth, "rb") as f:
                raw_bytes = f.read()
            ok, _entry, is_new = register_oauth_client_from_json_bytes(raw_bytes)
            if state and state.get("type") == "await_oauth_json":
                pending_input.pop(pkey, None)
                safe_delete(chat_id, state.get("prompt_msg_id"))
            txt, mk = render_oauth_detail(ok)
            status_hdr = "✅ *Akun OAuth baru berhasil ditambahkan!*" if is_new else "✅ *File kredensial OAuth berhasil diperbarui!*"
            bot.reply_to(message, f"{status_hdr}\n\n{txt}", parse_mode="Markdown", reply_markup=mk)
        except Exception as e:
            bot.reply_to(message, f"❌ Gagal membaca file OAuth: `{safe_err(e, 250)}`", parse_mode="Markdown")
        finally:
            if tmp_oauth and os.path.exists(tmp_oauth):
                try:
                    os.remove(tmp_oauth)
                except OSError:
                    pass
        return

    # 2. Upload Aset Channel (Intro / Outro / Overlay PNG) - Khusus Admin
    if state and state["type"] == "await_asset":
        if not is_admin_id(uid):
            return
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
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        txt, mk = render_aset_status(cid)
        bot.edit_message_text(f"✅ Aset *{atype}* tersimpan!\n\n{txt}", chat_id, wait.message_id, parse_mode="Markdown", reply_markup=mk)
        return

    # 3b. Upload Custom Thumbnail untuk Preview Job
    if state and state["type"] == "preview_thumb":
        fid = message.document.file_id if message.document else (message.photo[-1].file_id if message.photo else None)
        if not fid:
            bot.reply_to(message, "❌ Kirim gambar JPG/PNG untuk thumbnail video.")
            return
        job = preview_jobs.get(state["job_id"])
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        if not job or not os.path.exists(job["work_dir"]):
            bot.reply_to(message, "⚠️ Job preview sudah kedaluwarsa.")
            return
        wait = bot.reply_to(message, "⏳ Memproses thumbnail 16:9 (`1280x720`)...", parse_mode="Markdown")
        try:
            raw_img = download_tg_file(fid, os.path.join(job["work_dir"], "custom_thumb_raw"))
            custom_thumb = os.path.join(job["work_dir"], "custom_thumb.jpg")
            format_thumbnail_16_9(raw_img, custom_thumb)
            job["thumb_path"] = custom_thumb
            bot.edit_message_text("✅ *Thumbnail custom 16:9 tersimpan!* Silakan klik *✅ Lanjut Upload* pada pesan preview di atas.", chat_id, wait.message_id, parse_mode="Markdown")
        except Exception as e:
            bot.edit_message_text(f"❌ Gagal memproses thumbnail:\n`{safe_err(e, 200)}`", chat_id, wait.message_id, parse_mode="Markdown")
        return

    # 3. Upload Cover Podcast Baru (Auto-Crop 1:1) - Khusus Admin
    if state and state["type"] == "pod_thumb":
        if not is_admin_id(uid):
            return
        fid = message.document.file_id if message.document else (message.photo[-1].file_id if message.photo else None)
        if not fid:
            bot.reply_to(message, "❌ Kirim gambar JPG/PNG untuk cover Podcast.")
            return
        pending_input.pop(pkey, None)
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
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        if not session or (session.get("owner_id") and session["owner_id"] != uid):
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
            channels = get_accessible_channels(uid)
            def_ch = (bot_config.get("default_channel") if is_admin_id(uid) else "") or next(iter(channels.keys()), "")
            if def_ch not in channels:
                def_ch = next(iter(channels.keys()), "")

            session_data = {
                "created_at": time.time(),
                "source_type": "telegram_video",
                "source_dir": src_dir,
                "local_video_path": local_vid,
                "title": title_guess,
                "custom_title": None,
                "use_template_desc": bool(get_channel_template(def_ch, "desc")),
                "category_id": bot_config.get("default_category", "20"),
                "game_preset": "hgi" if bot_config.get("default_category", "20") == "20" else "",
                "channel_id": def_ch,
                "target_channels": [def_ch] if def_ch else [],
                "edit_mode": "full",
                "owner_id": message.from_user.id,
            }
            user_sessions[msg_id] = session_data
            if len(channels) > 1:
                bot.edit_message_text(
                    f"🎬 *{escape_md(title_guess)}*\n\n{get_channel_picker_text(session_data)}",
                    chat_id, wait.message_id, parse_mode="Markdown",
                    reply_markup=build_channel_picker_markup(session_data, msg_id),
                )
            else:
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
@bot.message_handler(func=lambda m: m.text and ("youtube.com/" in m.text or "youtu.be/" in m.text) and pi_key(m.chat.id, m.from_user.id) not in pending_input)
def handle_youtube_link(message):
    uid = message.from_user.id
    if not is_allowed_id(uid):
        return

    urls = re.findall(r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/[^\s]+", message.text)
    if not urls:
        urls = [message.text.strip()]
    # Hapus duplikat sambil menjaga urutan
    unique_urls = list(dict.fromkeys(urls))

    if len(unique_urls) == 1:
        _process_single_youtube_link(message, unique_urls[0], msg_id=str(message.message_id))
        return

    batch = unique_urls[:5]
    extra_note = f"\n_(Maksimal 5 link per batch; {len(unique_urls) - 5} link sisanya dilewati.)_" if len(unique_urls) > 5 else ""
    batch_msg = bot.reply_to(message, f"📦 Mendeteksi *{len(batch)}* link YouTube. Memindai satu per satu...{extra_note}", parse_mode="Markdown")

    def _run_batch():
        for idx, u in enumerate(batch, start=1):
            _process_single_youtube_link(message, u, msg_id=f"{message.message_id}_{idx}")
        safe_delete(message.chat.id, batch_msg.message_id)

    threading.Thread(target=_run_batch, daemon=True).start()


def _process_single_youtube_link(message, url, msg_id):
    uid = message.from_user.id
    chat_id = message.chat.id
    has_upload = can_auto_upload(uid)
    status_msg = bot.reply_to(message, "🔍 Memindai informasi video & thumbnail...")

    try:
        info, used_cookies = extract_info_with_cookie_fallback(url, chat_id)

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

        channels = get_accessible_channels(uid)
        def_ch = (bot_config.get("default_channel") if is_admin_id(uid) else "") or next(iter(channels.keys()), "")
        if def_ch not in channels:
            def_ch = next(iter(channels.keys()), "")
        session_data = {
            "created_at": time.time(),
            "source_type": "link",
            "url": url,
            "info": info,
            "title": title,
            "custom_title": None,
            "use_template_desc": bool(get_channel_template(def_ch, "desc")),
            "category_id": bot_config.get("default_category", "20"),
            "game_preset": "hgi" if bot_config.get("default_category", "20") == "20" else "",
            "channel_id": def_ch,
            "target_channels": [def_ch] if def_ch else [],
            "edit_mode": "raw",
            "thumb_url": thumb_url,
            "res_map": res_map,
            "use_cookies": used_cookies,
            "owner_id": uid,
        }
        user_sessions[msg_id] = session_data

        if has_upload:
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


@bot.message_handler(func=lambda m: pi_key(m.chat.id, m.from_user.id) in pending_input and m.text and not m.text.startswith("/"))
def handle_pending_text(message):
    uid = message.from_user.id
    if not can_auto_upload(uid):
        return
    chat_id = message.chat.id
    pkey = pi_key(chat_id, uid)
    state = pending_input.get(pkey)
    if not state:
        return
    text = message.text.strip()

    # 1. URL OAuth dari Browser HP
    if state["type"] == "oauth_url":
        try:
            code = parse_qs(urlparse(text).query).get("code", [None])[0]
            if not code:
                bot.reply_to(message, "❌ Parameter `code=` tidak ditemukan. Pastikan salin seluruh URL dari address bar browser.", parse_mode="Markdown")
                return
            flow = state["flow"]
            oauth_key = state.get("oauth_key")
            oauth_proxy = get_oauth_proxy(oauth_key)
            if oauth_proxy:
                req_url = "socks5h://" + oauth_proxy[len("socks5://"):] if oauth_proxy.startswith("socks5://") else oauth_proxy
                flow.oauth2session.proxies.update({"http": req_url, "https": req_url})
            flow.fetch_token(code=code)
            creds = flow.credentials
            meta = fetch_channel_metadata_from_creds(creds, proxy_url=oauth_proxy)
            if oauth_key:
                meta["oauth_key"] = oauth_key
            cid = meta["id"]
            pending_input.pop(pkey, None)
            safe_delete(chat_id, state.get("prompt_msg_id"))

            if oauth_key:
                allowed, _reason, used_cnt, max_ch = can_use_oauth_for_channel(oauth_key, channel_id=cid)
                if not allowed:
                    entry_lbl = escape_md(bot_config.get("oauth_clients", {}).get(oauth_key, {}).get("label") or oauth_key)
                    bot.reply_to(
                        message,
                        f"⛔ Channel tidak disimpan: OAuth *{entry_lbl}* sudah mencapai batas ({used_cnt}/{max_ch} channel) atau nonaktif, dan tidak bisa dipaksa.",
                        parse_mode="Markdown",
                    )
                    return

            if is_admin_id(uid):
                token_path = os.path.join(TOKENS_DIR, f"{cid}.json")
                with open(token_path, "w", encoding="utf-8") as f:
                    f.write(creds.to_json())
                os.chmod(token_path, 0o600)
                channels = load_channels()
                channels[cid] = meta
                save_channels(channels)
                get_channel_assets_dir(cid)
                if not bot_config.get("default_channel"):
                    bot_config["default_channel"] = cid
                    save_config(bot_config)
                px_info = f"\n🌐 Proxy OAuth: `{escape_md(mask_proxy_url(oauth_proxy))}`" if oauth_proxy else ""
                bot.reply_to(message, f"✅ Channel berhasil ditambahkan!\n📺 *{escape_md(format_channel_label(meta))}*{px_info}", parse_mode="Markdown")
            else:
                full_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip() or "Teman"
                username = f"@{message.from_user.username}" if message.from_user.username else "-"
                meta["owner_id"] = uid
                req_id = uuid.uuid4().hex[:8]
                pending_channels[req_id] = {
                    "creds_json": creds.to_json(),
                    "meta": meta,
                    "oauth_key": oauth_key,
                    "owner_id": uid,
                    "chat_id": chat_id,
                    "name": full_name,
                    "username": username,
                }
                bot.reply_to(
                    message,
                    f"⏳ Channel *{escape_md(format_channel_label(meta))}* berhasil diverifikasi dan sedang **menunggu persetujuan Admin**.",
                    parse_mode="Markdown",
                )
                mk_acc = InlineKeyboardMarkup()
                mk_acc.row(
                    InlineKeyboardButton("✅ ACC Channel", callback_data=f"acc_ch|{req_id}|0"),
                    InlineKeyboardButton("❌ Tolak", callback_data=f"rej_ch|{req_id}|0"),
                )
                bot.send_message(
                    get_admin_notify_chat_id(),
                    f"📺 *Pengajuan Tambah Channel Baru*\n\n"
                    f"👤 Pengaju: {escape_md(full_name)} ({escape_md(username)})\n"
                    f"🆔 User ID: `{uid}`\n"
                    f"📺 Channel: *{escape_md(format_channel_label(meta))}*\n"
                    f"🆔 Channel ID: `{cid}`",
                    parse_mode="Markdown",
                    reply_markup=mk_acc,
                )
        except Exception as e:
            bot.reply_to(message, f"❌ Gagal verifikasi OAuth: `{escape_md(str(e)[:250])}`", parse_mode="Markdown")
        return

    # 1b. Input Label / Limit Custom OAuth (/0auth) - Khusus Admin
    if state["type"] == "oa_label":
        if not is_admin_id(uid):
            return
        ok = state.get("oauth_key")
        new_lbl = text.strip()[:40]
        if not new_lbl:
            bot.reply_to(message, "❌ Label tidak boleh kosong. Ketik label baru atau `/batal`.", parse_mode="Markdown")
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        clients = sync_oauth_clients(save_if_changed=False)
        if ok not in clients:
            bot.reply_to(message, "❌ Akun OAuth tidak ditemukan.")
            return
        clients[ok]["label"] = new_lbl
        save_config(bot_config)
        txt, mk = render_oauth_detail(ok)
        bot.reply_to(message, f"✅ Label OAuth diperbarui!\n\n{txt}", parse_mode="Markdown", reply_markup=mk)
        return

    if state["type"] == "oa_limit_custom":
        if not is_admin_id(uid):
            return
        ok = state.get("oauth_key")
        if not text.isdigit():
            bot.reply_to(message, "❌ Masukkan angka bulat `>= 0` (`0` untuk Unlimited), atau `/batal`.", parse_mode="Markdown")
            return
        limit_val = int(text)
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        clients = sync_oauth_clients(save_if_changed=False)
        if ok not in clients:
            bot.reply_to(message, "❌ Akun OAuth tidak ditemukan.")
            return
        clients[ok]["max_channels"] = limit_val
        save_config(bot_config)
        txt, mk = render_oauth_detail(ok)
        bot.reply_to(message, f"✅ Limit channel OAuth diperbarui!\n\n{txt}", parse_mode="Markdown", reply_markup=mk)
        return

    # 2. Buat Podcast Baru (Judul -> Deskripsi -> Cover) - Khusus Admin
    if state["type"] == "pod_title":
        if not is_admin_id(uid):
            return
        state["title"] = text
        state["type"] = "pod_desc"
        bot.reply_to(message, "📝 Sekarang ketik **Deskripsi Podcast**:", parse_mode="Markdown")
        return

    if state["type"] == "pod_desc":
        if not is_admin_id(uid):
            return
        state["desc"] = text
        state["type"] = "pod_thumb"
        bot.reply_to(message, "🖼 Kirim **Gambar Cover Podcast** (otomatis di-crop 1:1 oleh bot).", parse_mode="Markdown")
        return

    # 3. Template Deskripsi (Global atau Per Channel) - Khusus Admin
    if state["type"] == "set_desc":
        if not is_admin_id(uid):
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        tch = state.get("target_ch", "global")
        if text.lower() == "hapus":
            set_channel_template(tch, "desc", "")
            bot.reply_to(message, "🗑️ Template deskripsi dihapus.")
        else:
            set_channel_template(tch, "desc", text)
            bot.reply_to(message, "✅ Template deskripsi berhasil disimpan!")
        return

    # 3b. Atur Proxy IP Per Channel - Khusus Admin
    if state["type"] == "set_channel_proxy":
        if not is_admin_id(uid):
            return
        cid = state.get("channel_id", "")
        safe_delete(chat_id, message.message_id)
        if text.lower() in ("hapus", "off", "none", "reset", "-"):
            pending_input.pop(pkey, None)
            safe_delete(chat_id, state.get("prompt_msg_id"))
            set_channel_proxy(cid, "")
            txt, mk = render_proxy_channel_detail(cid)
            bot.send_message(chat_id, "✅ Proxy channel dihapus (kembali ke IP VPS).\n\n" + txt, parse_mode="Markdown", reply_markup=mk)
            return
        try:
            normalized = normalize_proxy_url(text)
        except ValueError as err:
            bot.send_message(
                chat_id,
                f"❌ `{escape_md(str(err))}`\n\n"
                f"Kirim ulang dengan format:\n"
                f"• `http://user:pass@ip:port`\n"
                f"• `socks5://user:pass@ip:port`\n"
                f"• `ip:port:user:pass`\n"
                f"Atau ketik `hapus` / `/batal`.",
                parse_mode="Markdown",
            )
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        set_channel_proxy(cid, normalized)
        mk = InlineKeyboardMarkup()
        mk.row(InlineKeyboardButton("🧪 Tes Koneksi Sekarang", callback_data=f"px_test|{cid}|0"))
        mk.row(InlineKeyboardButton("⬅️ Menu Proxy", callback_data="px_ref|0|0"))
        bot.send_message(
            chat_id,
            f"✅ Proxy channel disimpan:\n`{escape_md(mask_proxy_url(normalized))}`\n"
            f"_(Pesan kredensial Anda telah dihapus otomatis demi keamanan)_",
            parse_mode="Markdown",
            reply_markup=mk,
        )
        return

    # 3c. Atur Proxy IP Per Akun OAuth - Khusus Admin
    if state["type"] == "set_oauth_proxy":
        if not is_admin_id(uid):
            return
        oauth_key = state.get("oauth_key", "")
        safe_delete(chat_id, message.message_id)
        if text.lower() in ("hapus", "off", "none", "reset", "-"):
            pending_input.pop(pkey, None)
            safe_delete(chat_id, state.get("prompt_msg_id"))
            set_oauth_proxy(oauth_key, "")
            txt, mk = render_proxy_oauth_detail(oauth_key)
            bot.send_message(chat_id, "✅ Proxy OAuth dihapus (kembali ke IP VPS).\n\n" + txt, parse_mode="Markdown", reply_markup=mk)
            return
        try:
            normalized = normalize_proxy_url(text)
        except ValueError as err:
            bot.send_message(
                chat_id,
                f"❌ `{escape_md(str(err))}`\n\n"
                f"Kirim ulang dengan format:\n"
                f"• `socks5://user:pass@ip:port`\n"
                f"• `http://user:pass@ip:port`\n"
                f"• `ip:port:user:pass`\n"
                f"Atau ketik `hapus` / `/batal`.",
                parse_mode="Markdown",
            )
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        set_oauth_proxy(oauth_key, normalized)
        mk = InlineKeyboardMarkup()
        mk.row(InlineKeyboardButton("🧪 Tes Koneksi Sekarang", callback_data=f"px_oa_test|{oauth_key}|0"))
        mk.row(InlineKeyboardButton("⬅️ Menu Proxy", callback_data="px_ref|0|0"))
        bot.send_message(
            chat_id,
            f"✅ Proxy OAuth disimpan:\n`{escape_md(mask_proxy_url(normalized))}`\n"
            f"_(Pesan kredensial Anda telah dihapus otomatis demi keamanan)_",
            parse_mode="Markdown",
            reply_markup=mk,
        )
        return

    # 4. Template Komentar Otomatis (Global atau Per Channel) - Khusus Admin
    if state["type"] == "set_comment_tmpl":
        if not is_admin_id(uid):
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        tch = state.get("target_ch", "global")
        if text.lower() == "hapus":
            set_channel_template(tch, "comment", "")
            bot.reply_to(message, "🗑️ Template komentar otomatis dihapus.")
        else:
            set_channel_template(tch, "comment", text)
            bot.reply_to(message, "✅ Template komentar otomatis disimpan!")
        return

    # 5. Paste Teks SEO langsung
    if state["type"] == "await_seo":
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        if session and (not session.get("owner_id") or session["owner_id"] == uid):
            session["seo_data"] = parse_seo_text(text)
            session["custom_title"] = None
            edit_bot_message(chat_id, state["bot_msg_id"], state["is_photo"], session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    # 6. Edit Judul
    if state["type"] == "edit_title":
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        if session and (not session.get("owner_id") or session["owner_id"] == uid):
            session["custom_title"] = text[:100]
            edit_bot_message(chat_id, state["bot_msg_id"], state["is_photo"], session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    # 7. Edit Komentar Per Video di Menu Upload
    if state["type"] == "edit_comment":
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        msg_id = state["msg_id"]
        session = user_sessions.get(msg_id)
        if session and (not session.get("owner_id") or session["owner_id"] == uid):
            session["comment_text"] = "" if text.lower() in ("hapus", "-") else text
            edit_bot_message(
                chat_id, state["bot_msg_id"], state["is_photo"],
                session["title"], get_upload_menu_text(session), build_upload_markup(session, msg_id),
            )
        return

    # 8. Input Link Video untuk /komen Manual - Khusus Admin
    if state["type"] == "manual_cmt_url":
        if not is_admin_id(uid):
            return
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
        if not can_auto_upload(uid) or state.get("channel_id") not in get_accessible_channels(uid):
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        wait = bot.reply_to(message, "⏳ Mengecek status video & menyiapkan komentar...")

        def _process_cmt():
            try:
                privacy, pub_iso, vtitle = get_video_schedule_info(state["channel_id"], state["video_id"])
                if pub_iso:
                    dt_pub = datetime.fromisoformat(pub_iso.replace("Z", "+00:00"))
                    if dt_pub > datetime.now(timezone.utc):
                        pcm_id = add_pending_comment(
                            state["channel_id"], state["video_id"], text, pub_iso, chat_id, vtitle
                        )
                        dt_local = dt_pub.astimezone(LOCAL_TZ).strftime(f"%d %b %Y, %H:%M {TZ_LABEL}")
                        mk_p = InlineKeyboardMarkup()
                        mk_p.row(
                            InlineKeyboardButton("✏️ Ganti Komen", callback_data=f"pcm_edit|{pcm_id}|all"),
                            InlineKeyboardButton("🗑 Hapus Antrean", callback_data=f"pcm_del|{pcm_id}|all"),
                        )
                        bot.edit_message_text(
                            f"⏳ *Video Masih Terjadwal Tayang!*\n\n"
                            f"🎬 *{escape_md(vtitle)}*\n"
                            f"📅 Jadwal: `{dt_local}`\n\n"
                            f"💬 Komentar ditahan dan akan **otomatis diposting** ±1 menit setelah video tayang.\n"
                            f"Cek atau kelola antrean di `/jadwal`.",
                            chat_id, wait.message_id, parse_mode="Markdown", reply_markup=mk_p,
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

    # 9b. Ganti Teks Komentar Tertahan
    if state["type"] == "pcm_edit_text":
        if not is_admin_id(uid):
            return
        pending_input.pop(pkey, None)
        safe_delete(chat_id, state.get("prompt_msg_id"))
        item_id = state["item_id"]
        fch = state.get("filter_ch", "all")
        if text.lower() in ("hapus", "-"):
            removed = remove_pending_comment(item_id)
            msg_res = "🗑️ Antrean komentar dihapus." if removed else "⚠️ Antrean komentar sudah tidak ditemukan."
        else:
            updated = update_pending_comment(item_id, text)
            msg_res = "✅ Teks komentar tertahan diperbarui!" if updated else "⚠️ Antrean komentar sudah tidak ditemukan."
        mk = InlineKeyboardMarkup()
        mk.row(InlineKeyboardButton("💬 Lihat Antrean Komen", callback_data=f"pcm_list|{fch}|0"))
        bot.reply_to(message, msg_res, reply_markup=mk)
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
        sched = pending_input.pop(pkey)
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

    # --- PERSETUJUAN TAMBAH CHANNEL OLEH TEMAN ---
    if action in ("acc_ch", "rej_ch"):
        if not is_admin_id(uid):
            return
        req = pending_channels.get(param)
        if not req:
            bot.answer_callback_query(call.id, "⚠️ Pengajuan channel sudah kedaluwarsa/diproses.", show_alert=True)
            return
        meta = req["meta"]
        cid = meta["id"]
        ch_lbl = format_channel_label(meta)
        if action == "acc_ch":
            req_ok = req.get("oauth_key")
            if req_ok:
                allowed, _reason, used_cnt, max_ch = can_use_oauth_for_channel(req_ok, channel_id=cid)
                if not allowed:
                    bot.answer_callback_query(
                        call.id,
                        f"⛔ OAuth sudah penuh ({used_cnt}/{max_ch} channel) atau nonaktif. Tidak bisa dipaksa! Naikkan limit / tambah OAuth di /0auth dulu.",
                        show_alert=True,
                    )
                    return
            pending_channels.pop(param, None)
            token_path = os.path.join(TOKENS_DIR, f"{cid}.json")
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(req["creds_json"])
            os.chmod(token_path, 0o600)
            channels = load_channels()
            channels[cid] = meta
            save_channels(channels)
            get_channel_assets_dir(cid)
            bot.answer_callback_query(call.id, "✅ Channel disetujui!")
            bot.edit_message_text(
                f"✅ Channel *{escape_md(ch_lbl)}* (`{cid}`) milik *{escape_md(req['name'])}* (`{req['owner_id']}`) *DISETUJUI*.",
                chat_id, bot_msg_id, parse_mode="Markdown",
            )
            try:
                bot.send_message(
                    req["chat_id"],
                    f"🎉 Channel *{escape_md(ch_lbl)}* telah **disetujui Admin** dan siap dipakai untuk Auto Upload!",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        else:
            pending_channels.pop(param, None)
            bot.answer_callback_query(call.id, "❌ Channel ditolak.")
            bot.edit_message_text(
                f"❌ Pengajuan channel *{escape_md(ch_lbl)}* dari *{escape_md(req['name'])}* (`{req['owner_id']}`) *DITOLAK*.",
                chat_id, bot_msg_id, parse_mode="Markdown",
            )
            try:
                bot.send_message(
                    req["chat_id"],
                    f"❌ Pengajuan channel *{escape_md(ch_lbl)}* ditolak oleh Admin.",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        return

    # --- PREVIEW & KONFIRMASI UPLOAD (ADMIN & USER AUTO-UPLOAD) ---
    if action in ("sched_cancel", "set_thumb", "conf_up", "canc_up"):
        if not can_auto_upload(uid):
            bot.answer_callback_query(call.id, "⛔ Tidak ada akses Auto Upload.")
            return
        if action == "sched_cancel":
            st = pending_input.pop(pi_key(chat_id, uid), None)
            safe_delete(chat_id, st.get("prompt_msg_id") if st else bot_msg_id)
            bot.answer_callback_query(call.id, "Jadwal dibatalkan")
            return
        with state_lock:
            job = preview_jobs.get(param)
        if not job:
            bot.answer_callback_query(call.id, "⚠️ Job preview sudah kedaluwarsa.")
            return
        if job.get("owner_id") and job["owner_id"] != uid:
            bot.answer_callback_query(call.id, "⛔ Preview ini terkunci milik user lain.", show_alert=True)
            return
        if action == "set_thumb":
            bot.answer_callback_query(call.id, "🖼 Kirim gambar thumbnail 16:9")
            sent = bot.send_message(
                chat_id,
                "🖼 *Ganti Thumbnail Video*\n\nKirim foto/gambar (JPG/PNG) untuk thumbnail YouTube (otomatis di-crop 16:9 `1280x720`), atau ketik `/batal`.",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "preview_thumb",
                "job_id": param,
                "preview_msg_id": bot_msg_id,
                "prompt_msg_id": sent.message_id,
            }
            return
        if action == "conf_up":
            bot.answer_callback_query(call.id, "🚀 Memulai upload ke YouTube!")
            execute_final_youtube_upload(chat_id, bot_msg_id, param)
            return
        if action == "canc_up":
            with state_lock:
                j = preview_jobs.pop(param, None)
            if j:
                shutil.rmtree(j["work_dir"], ignore_errors=True)
                if j.get("source_dir_to_clean"):
                    shutil.rmtree(j["source_dir_to_clean"], ignore_errors=True)
            bot.answer_callback_query(call.id, "❌ Dibatalkan")
            bot.edit_message_caption("❌ Upload dibatalkan dan file sementara telah dibersihkan.", chat_id, bot_msg_id)
            return

    if action == "quick_cmt":
        if not can_auto_upload(uid) or msg_id not in get_accessible_channels(uid):
            bot.answer_callback_query(call.id, "⛔ Tidak ada akses ke channel ini.")
            return
        bot.answer_callback_query(call.id, "Ketik isi komentar")
        sent = bot.send_message(chat_id, f"💬 Ketik isi komentar untuk video `{param}` (atau `/batal`):", parse_mode="Markdown")
        pending_input[pi_key(chat_id, uid)] = {"type": "quick_cmt_text", "video_id": param, "channel_id": msg_id, "prompt_msg_id": sent.message_id}
        return

    # --- MENU KELOLA CHANNEL, MULTI-OAUTH, ASET, PODCAST, JADWAL & KOMENTAR (ADMIN) ---
    if action in (
        "ch_def", "ch_del", "ch_add", "ch_ref", "ch_health",
        "oa_open", "oa_list", "oa_view", "oa_add", "oa_limm", "oa_lim", "oa_limc", "oa_lbl", "oa_tog", "oa_dela", "oa_delc", "oa_pick", "oa_blk",
        "px_ref", "px_oa", "px_oa_set", "px_oa_del", "px_oa_test", "px_ch", "px_set", "px_del", "px_test", "px_test_all",
        "tmpl_pick", "pcm_list", "pcm_edit", "pcm_del", "pcm_clr", "as_ch", "as_set", "as_clr", "as_back", "pod_ch", "pod_new", "pod_back", "jdw", "cmt_ch",
    ):
        if not is_admin_id(uid):
            bot.answer_callback_query(call.id, "⛔ Khusus Admin.")
            return

        if action == "ch_add":
            bot.answer_callback_query(call.id, "Menyiapkan OAuth...")
            prompt_addchannel_oauth(chat_id, uid)
            return

        if action in ("oa_open", "oa_list"):
            bot.answer_callback_query(call.id, "🔑 Menu Multi-OAuth")
            txt, mk = render_oauth_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "oa_view":
            bot.answer_callback_query(call.id, "Detail OAuth")
            txt, mk = render_oauth_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "oa_add":
            bot.answer_callback_query(call.id, "Kirim file client_secret*.json")
            sent = bot.send_message(
                chat_id,
                "📤 *Tambah Akun OAuth Baru*\n\n"
                "Kirim file `client_secret*.json` (tipe Desktop/Web dari Google Cloud Console) sebagai **File/Document** ke chat ini.\n"
                "Ketik `/batal` untuk membatalkan.",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {"type": "await_oauth_json", "prompt_msg_id": sent.message_id}
            return
        if action == "oa_limm":
            bot.answer_callback_query(call.id, "Atur limit channel")
            txt, mk = render_oauth_limit_menu(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "oa_lim":
            clients = sync_oauth_clients(save_if_changed=False)
            if param not in clients:
                bot.answer_callback_query(call.id, "❌ OAuth tidak ditemukan.", show_alert=True)
                return
            lim_val = max(0, int(msg_id)) if str(msg_id).isdigit() else 0
            clients[param]["max_channels"] = lim_val
            save_config(bot_config)
            lbl_lim = f"{lim_val} channel" if lim_val > 0 else "Unlimited"
            bot.answer_callback_query(call.id, f"✅ Limit diatur: {lbl_lim}")
            txt, mk = render_oauth_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "oa_limc":
            bot.answer_callback_query(call.id, "Ketik angka limit")
            sent = bot.send_message(
                chat_id,
                "🔢 Ketik batas maksimal channel untuk OAuth ini (angka bulat, `0` untuk Unlimited), atau `/batal`:",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "oa_limit_custom",
                "oauth_key": param,
                "prompt_msg_id": sent.message_id,
            }
            return
        if action == "oa_lbl":
            bot.answer_callback_query(call.id, "Ketik label baru")
            sent = bot.send_message(
                chat_id,
                "✏️ Ketik **nama/label baru** untuk akun OAuth ini (maks. 40 karakter), atau `/batal`:",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "oa_label",
                "oauth_key": param,
                "prompt_msg_id": sent.message_id,
            }
            return
        if action == "oa_tog":
            clients = sync_oauth_clients(save_if_changed=False)
            if param not in clients:
                bot.answer_callback_query(call.id, "❌ OAuth tidak ditemukan.", show_alert=True)
                return
            new_state = not clients[param].get("enabled", True)
            clients[param]["enabled"] = new_state
            save_config(bot_config)
            bot.answer_callback_query(call.id, "▶️ OAuth diaktifkan" if new_state else "⏸ OAuth dinonaktifkan")
            txt, mk = render_oauth_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "oa_dela":
            clients = sync_oauth_clients(save_if_changed=False)
            entry = clients.get(param)
            if not entry:
                bot.answer_callback_query(call.id, "❌ OAuth tidak ditemukan.", show_alert=True)
                return
            usage = get_oauth_usage_map(clients)
            used_cnt = len(usage.get(param, []))
            warn = (
                f"\n\n⚠️ *Catatan:* Saat ini ada `{used_cnt}` channel terhubung ke OAuth ini. "
                "Channel yang sudah terhubung tetap memakai token masing-masing, tetapi OAuth ini tidak bisa dipakai untuk `/addchannel` baru."
                if used_cnt else ""
            )
            bot.answer_callback_query(call.id, "Konfirmasi hapus OAuth")
            mk_del = InlineKeyboardMarkup()
            mk_del.row(
                InlineKeyboardButton("✅ Ya, Hapus", callback_data=f"oa_delc|{param}|0"),
                InlineKeyboardButton("⬅️ Batal", callback_data=f"oa_view|{param}|0"),
            )
            bot.edit_message_text(
                f"🗑 *Hapus Akun OAuth?*\n\n"
                f"• Label: *{escape_md(entry.get('label') or param)}*\n"
                f"• File: `{escape_md(entry.get('file', '-'))}`{warn}",
                chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk_del,
            )
            return
        if action == "oa_delc":
            clients = sync_oauth_clients(save_if_changed=False)
            entry = clients.pop(param, None)
            if entry:
                if isinstance(bot_config.get("oauth_proxies"), dict):
                    bot_config["oauth_proxies"].pop(param, None)
                fname = entry.get("file", "")
                if fname:
                    fp = os.path.join(BASE_DIR, fname)
                    if os.path.isfile(fp):
                        try:
                            os.remove(fp)
                        except OSError:
                            pass
                save_config(bot_config)
                bot.answer_callback_query(call.id, "🗑 Akun OAuth dihapus.")
            else:
                bot.answer_callback_query(call.id, "⚠️ OAuth sudah tidak ada.")
            txt, mk = render_oauth_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "oa_pick":
            allowed, reason, used_cnt, max_ch = can_use_oauth_for_channel(param)
            if not allowed:
                msg_err = (
                    f"⛔ OAuth ini sudah penuh ({used_cnt}/{max_ch} channel) dan tidak bisa dipaksa."
                    if reason == "full"
                    else "⏸ OAuth ini sedang nonaktif atau file tidak ditemukan."
                )
                bot.answer_callback_query(call.id, msg_err, show_alert=True)
                return
            bot.answer_callback_query(call.id, "Membuat link OAuth...")
            safe_delete(chat_id, bot_msg_id)
            start_oauth_flow(chat_id, uid, oauth_key=param)
            return
        if action == "oa_blk":
            allowed, reason, used_cnt, max_ch = can_use_oauth_for_channel(param)
            if reason == "full":
                msg_err = f"⛔ OAuth ini sudah penuh ({used_cnt}/{max_ch} channel)! Tidak bisa dipaksa. Pilih OAuth lain atau atur limit di /0auth."
            elif reason == "disabled":
                msg_err = "⏸ OAuth ini sedang dinonaktifkan di /0auth."
            else:
                msg_err = "⚠️ File OAuth tidak ditemukan."
            bot.answer_callback_query(call.id, msg_err, show_alert=True)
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
            if isinstance(bot_config.get("channel_proxies"), dict) and param in bot_config["channel_proxies"]:
                bot_config["channel_proxies"].pop(param, None)
                save_config(bot_config)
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
                    old_ch = channels.get(cid, {})
                    fresh = fetch_channel_metadata_from_creds(creds, channel_id=cid)
                    if old_ch.get("oauth_key"):
                        fresh["oauth_key"] = old_ch["oauth_key"]
                    if old_ch.get("owner_id"):
                        fresh["owner_id"] = old_ch["owner_id"]
                    channels[cid] = fresh
                except Exception:
                    pass
            save_channels(channels)
            txt, mk = render_channel_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "ch_health":
            bot.answer_callback_query(call.id, "🩺 Mengecek kesehatan token...")
            bot.edit_message_text("⏳ *Mengecek kesehatan token OAuth seluruh channel...*", chat_id, bot_msg_id, parse_mode="Markdown")

            def _check_tokens():
                channels = load_channels()
                lines = ["🩺 *Hasil Cek Kesehatan Token Channel*\n"]
                for cid, ch in channels.items():
                    lbl = escape_md(format_channel_label(ch))
                    tp = os.path.join(TOKENS_DIR, f"{cid}.json")
                    if not os.path.exists(tp):
                        lines.append(f"❌ {lbl} — _File token tidak ditemukan_")
                        continue
                    try:
                        creds = Credentials.from_authorized_user_file(tp, SCOPES)
                        if creds.expired and creds.refresh_token:
                            refresh_creds_for_channel(creds, cid)
                            with open(tp, "w", encoding="utf-8") as f:
                                f.write(creds.to_json())
                        yt = build_youtube_client(creds, cid)
                        yt.channels().list(part="id", mine=True).execute()
                        pk = get_channel_client_key(cid)
                        px = get_channel_proxy(cid)
                        px_note = f" | Proxy: `{escape_md(mask_proxy_url(px))}`" if px else ""
                        lines.append(f"✅ {lbl} — `Aktif` (Project: `{pk}`){px_note}")
                    except Exception as e:
                        lines.append(f"❌ {lbl} — `{safe_err(e, 90)}` _(perlu /addchannel ulang)_")
                mk = InlineKeyboardMarkup()
                mk.row(InlineKeyboardButton("⬅️ Kembali ke Menu Channel", callback_data="ch_ref|0|0"))
                bot.edit_message_text("\n".join(lines), chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)

            threading.Thread(target=_check_tokens, daemon=True).start()
            return
        if action == "px_ref":
            bot.answer_callback_query(call.id, "🔄 Menu proxy")
            txt, mk = render_proxy_menu()
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "px_oa":
            bot.answer_callback_query(call.id, "Detail proxy OAuth")
            txt, mk = render_proxy_oauth_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "px_oa_set":
            bot.answer_callback_query(call.id, "Kirim alamat proxy OAuth")
            clients = sync_oauth_clients(save_if_changed=False)
            oa_lbl = clients.get(param, {}).get("label") or param
            sent = bot.send_message(
                chat_id,
                f"🔑 *Atur Proxy OAuth: {escape_md(oa_lbl)}*\n\n"
                f"Kirim proxy dengan salah satu format berikut:\n"
                f"• `socks5://user:pass@ip:port`\n"
                f"• `http://user:pass@ip:port`\n"
                f"• `ip:port:user:pass` atau `ip:port`\n\n"
                f"Ketik `hapus` untuk kembali memakai IP VPS, atau `/batal`.",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "set_oauth_proxy",
                "oauth_key": param,
                "prompt_msg_id": sent.message_id,
            }
            return
        if action == "px_oa_del":
            set_oauth_proxy(param, "")
            bot.answer_callback_query(call.id, "🗑 Proxy OAuth dihapus")
            txt, mk = render_proxy_oauth_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "px_oa_test":
            px = get_oauth_proxy(param)
            if not px:
                bot.answer_callback_query(call.id, "OAuth ini belum memakai proxy.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "🧪 Mengecek IP proxy OAuth...")
            bot.edit_message_text(
                f"⏳ *Menguji koneksi proxy OAuth...*\n`{escape_md(mask_proxy_url(px))}`",
                chat_id, bot_msg_id, parse_mode="Markdown",
            )

            def _run_px_oa_test():
                ok, res = test_channel_proxy(px)
                clients = sync_oauth_clients(save_if_changed=False)
                oa_lbl = clients.get(param, {}).get("label") or param
                badge = "✅ *Proxy OAuth Terhubung!*" if ok else "❌ *Gagal Konek ke Proxy OAuth*"
                mk = InlineKeyboardMarkup()
                mk.row(InlineKeyboardButton("🔄 Detail Proxy OAuth", callback_data=f"px_oa|{param}|0"))
                mk.row(InlineKeyboardButton("⬅️ Menu Proxy", callback_data="px_ref|0|0"))
                bot.edit_message_text(
                    f"{badge}\n\n🔑 *{escape_md(oa_lbl)}*\n"
                    f"• Proxy: `{escape_md(mask_proxy_url(px))}`\n"
                    f"• Hasil IP: `{escape_md(res)}`",
                    chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk,
                )

            threading.Thread(target=_run_px_oa_test, daemon=True).start()
            return
        if action == "px_ch":
            bot.answer_callback_query(call.id, "Detail proxy")
            txt, mk = render_proxy_channel_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "px_set":
            bot.answer_callback_query(call.id, "Kirim alamat proxy")
            channels = load_channels()
            ch_lbl = format_channel_label(channels.get(param, {"title": param}))
            sent = bot.send_message(
                chat_id,
                f"🌐 *Atur Proxy — {escape_md(ch_lbl)}*\n\n"
                f"Kirim proxy dengan salah satu format berikut:\n"
                f"• `http://user:pass@ip:port`\n"
                f"• `socks5://user:pass@ip:port`\n"
                f"• `ip:port:user:pass` atau `ip:port`\n\n"
                f"Ketik `hapus` untuk kembali memakai IP VPS, atau `/batal`.",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "set_channel_proxy",
                "channel_id": param,
                "prompt_msg_id": sent.message_id,
            }
            return
        if action == "px_del":
            set_channel_proxy(param, "")
            bot.answer_callback_query(call.id, "🗑 Proxy channel dihapus")
            txt, mk = render_proxy_channel_detail(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "px_test":
            px = get_channel_proxy(param)
            if not px:
                bot.answer_callback_query(call.id, "Channel ini belum memakai proxy.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "🧪 Mengecek IP proxy...")
            bot.edit_message_text(
                f"⏳ *Menguji koneksi proxy...*\n`{escape_md(mask_proxy_url(px))}`",
                chat_id, bot_msg_id, parse_mode="Markdown",
            )

            def _run_px_test():
                ok, res = test_channel_proxy(px)
                channels = load_channels()
                ch_lbl = format_channel_label(channels.get(param, {"title": param}))
                badge = "✅ *Proxy Terhubung!*" if ok else "❌ *Gagal Konek ke Proxy*"
                mk = InlineKeyboardMarkup()
                mk.row(InlineKeyboardButton("🔄 Detail Channel", callback_data=f"px_ch|{param}|0"))
                mk.row(InlineKeyboardButton("⬅️ Menu Proxy", callback_data="px_ref|0|0"))
                bot.edit_message_text(
                    f"{badge}\n\n📺 *{escape_md(ch_lbl)}*\n"
                    f"• Proxy: `{escape_md(mask_proxy_url(px))}`\n"
                    f"• Hasil IP: `{escape_md(res)}`",
                    chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk,
                )

            threading.Thread(target=_run_px_test, daemon=True).start()
            return
        if action == "px_test_all":
            bot.answer_callback_query(call.id, "🧪 Menguji semua proxy...")
            bot.edit_message_text("⏳ *Menguji semua proxy OAuth & channel terdaftar...*", chat_id, bot_msg_id, parse_mode="Markdown")

            def _run_px_all():
                clients = sync_oauth_clients(save_if_changed=False)
                channels = load_channels()
                lines = ["🧪 *Hasil Tes Proxy (OAuth & Channel)*\n", "🔑 *Akun OAuth:*"]
                for ok_key, entry in clients.items():
                    lbl = escape_md(entry.get("label") or ok_key)
                    oa_px = get_oauth_proxy(ok_key)
                    if not oa_px:
                        lines.append(f"🏠 {lbl} - `Langsung (IP VPS)`")
                        continue
                    ok, res = test_channel_proxy(oa_px)
                    icon = "✅" if ok else "❌"
                    lines.append(f"{icon} {lbl} - `{escape_md(res)}`")
                lines.append("\n📺 *Channel YouTube:*")
                for cid, ch in channels.items():
                    px = get_channel_proxy(cid)
                    lbl = escape_md(format_channel_label(ch))
                    if not px:
                        lines.append(f"🏠 {lbl} - `Langsung (IP VPS)`")
                        continue
                    ok, res = test_channel_proxy(px)
                    icon = "✅" if ok else "❌"
                    lines.append(f"{icon} {lbl} - `{escape_md(res)}`")
                mk = InlineKeyboardMarkup()
                mk.row(InlineKeyboardButton("⬅️ Kembali ke Menu Proxy", callback_data="px_ref|0|0"))
                bot.edit_message_text("\n".join(lines), chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)

            threading.Thread(target=_run_px_all, daemon=True).start()
            return
        if action == "tmpl_pick":
            kind, tch = param, msg_id
            bot.answer_callback_query(call.id, "Ketik template baru")
            channels = load_channels()
            tlabel = "Global (Semua Channel)" if tch == "global" else format_channel_label(channels.get(tch, {"title": tch}))
            curr = bot_config.get("desc_template" if kind == "desc" else "comment_template", "") if tch == "global" else bot_config.get("channel_templates", {}).get(tch, {}).get(kind, "")
            prev = f"\n\n*Template saat ini:*\n`{escape_md(curr[:250])}`" if curr else ""
            kind_lbl = "Deskripsi" if kind == "desc" else "Auto-Komen"
            sent = bot.send_message(
                chat_id,
                f"✏️ *Template {kind_lbl} — {escape_md(tlabel)}*{prev}\n\n"
                f"Kirim teks template baru (bisa pakai `{{JUDUL}}`, `{{CHANNEL}}`, `{{TANGGAL}}`).\n"
                f"Ketik `hapus` untuk mengosongkan, atau `/batal`.",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "set_desc" if kind == "desc" else "set_comment_tmpl",
                "target_ch": tch,
                "prompt_msg_id": sent.message_id,
            }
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
            pending_input[pi_key(chat_id, uid)] = {"type": "await_asset", "asset_type": atype, "channel_id": cid, "prompt_msg_id": sent.message_id}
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
            pending_input[pi_key(chat_id, uid)] = {"type": "pod_title", "channel_id": param, "prompt_msg_id": sent.message_id}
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

        if action == "pcm_list":
            bot.answer_callback_query(call.id, "💬 Antrean komentar tertahan")
            txt, mk = render_pending_comments_menu(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "pcm_del":
            removed = remove_pending_comment(param)
            bot.answer_callback_query(call.id, "🗑 Komentar dihapus dari antrean" if removed else "⚠️ Sudah tidak ada")
            txt, mk = render_pending_comments_menu(msg_id)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "pcm_clr":
            cnt = clear_pending_comments(param)
            bot.answer_callback_query(call.id, f"🗑 {cnt} antrean komentar dihapus")
            txt, mk = render_pending_comments_menu(param)
            bot.edit_message_text(txt, chat_id, bot_msg_id, parse_mode="Markdown", reply_markup=mk)
            return
        if action == "pcm_edit":
            items = [it for it in load_pending_comments() if it.get("id") == param]
            if not items:
                bot.answer_callback_query(call.id, "⚠️ Antrean komentar sudah tidak ada.", show_alert=True)
                return
            bot.answer_callback_query(call.id, "✏️ Ketik komentar pengganti")
            cur = items[0]
            sent = bot.send_message(
                chat_id,
                f"✏️ *Ganti Komentar Tertahan*\n\n"
                f"🎬 Video: *{escape_md(cur.get('title', cur['video_id']))}*\n"
                f"💬 Saat ini: `{escape_md(cur['comment_text'][:120])}`\n\n"
                f"Ketik isi komentar baru, ketik `hapus` untuk membatalkan antrean ini, atau `/batal`.",
                parse_mode="Markdown",
            )
            pending_input[pi_key(chat_id, uid)] = {
                "type": "pcm_edit_text",
                "item_id": param,
                "filter_ch": msg_id,
                "prompt_msg_id": sent.message_id,
            }
            return

        if action == "cmt_ch":
            bot.answer_callback_query(call.id, "Kirim link video YouTube")
            sent = bot.send_message(chat_id, "🔗 Kirim **Link Video YouTube** yang ingin dikomentari (atau `/batal`):", parse_mode="Markdown")
            pending_input[pi_key(chat_id, uid)] = {"type": "manual_cmt_url", "channel_id": param, "prompt_msg_id": sent.message_id}
            return

    # --- SESI VIDEO (DOWNLOAD & UPLOAD) ---
    if not is_allowed_id(uid):
        bot.answer_callback_query(call.id, "⛔ Tidak ada akses.")
        return

    with state_lock:
        session = user_sessions.get(msg_id)
    if not session:
        bot.answer_callback_query(call.id, "⚠️ Sesi kedaluwarsa, kirim ulang link/video.")
        return

    if session.get("owner_id") and session["owner_id"] != uid:
        bot.answer_callback_query(call.id, "⛔ Sesi ini terkunci milik user lain.", show_alert=True)
        return

    title = session["title"]
    has_upload = can_auto_upload(uid)

    upload_only = {"menu_main", "menu_up", "pick_chs", "tog_ch", "tog_all", "ch_done", "cycle_ch", "cycle_mode", "cycle_cat", "pick_pl", "set_pl", "seo_menu", "edit_title", "edit_comment", "up_now", "up_sched", "sched_q"}
    if action in upload_only and not has_upload:
        bot.answer_callback_query(call.id, "⛔ Fitur Auto Upload belum di-ACC Admin.")
        return

    if action == "menu_main":
        bot.answer_callback_query(call.id, "⬅️ Menu Utama")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "👇 Pilih tindakan yang diinginkan:", build_main_markup(msg_id))
        return

    if action == "menu_dl":
        bot.answer_callback_query(call.id, "📥 Menu Download")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, "📥 Pilih format unduhan:", build_download_markup(session, msg_id, show_back=has_upload))
        return

    if action == "menu_up":
        acc_ch = get_accessible_channels(uid)
        if len(acc_ch) > 1:
            bot.answer_callback_query(call.id, "📺 Pilih channel tujuan")
            edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_channel_picker_text(session), build_channel_picker_markup(session, msg_id))
        else:
            bot.answer_callback_query(call.id, "🚀 Menu Upload")
            edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "pick_chs":
        bot.answer_callback_query(call.id, "📺 Pilih channel tujuan")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_channel_picker_text(session), build_channel_picker_markup(session, msg_id))
        return

    if action == "tog_ch":
        acc_ch = get_accessible_channels(uid)
        cids = session.get("picker_cids") or list(acc_ch.keys())
        try:
            idx = int(param)
            cid = cids[idx]
        except (ValueError, IndexError):
            bot.answer_callback_query(call.id, "⚠️ Daftar channel berubah, silakan muat ulang.")
            edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_channel_picker_text(session), build_channel_picker_markup(session, msg_id))
            return
        if cid not in acc_ch:
            bot.answer_callback_query(call.id, "⚠️ Channel tidak tersedia.")
            edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_channel_picker_text(session), build_channel_picker_markup(session, msg_id))
            return
        selected = get_session_target_channels(session, acc_ch)
        if cid in selected:
            if len(selected) <= 1:
                bot.answer_callback_query(call.id, "Minimal 1 channel harus dipilih.", show_alert=False)
                return
            selected = [c for c in selected if c != cid]
            toast = f"⬜ {acc_ch[cid]['title']}"
        else:
            selected = [c for c in cids if c in set(selected) or c == cid]
            toast = f"✅ {acc_ch[cid]['title']}"
        session["target_channels"] = selected
        session["channel_id"] = selected[0]
        session["use_template_desc"] = any(bool(get_channel_template(c, "desc")) for c in selected)
        session["playlist_id"] = None
        session["playlist_title"] = None
        bot.answer_callback_query(call.id, toast[:60])
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_channel_picker_text(session), build_channel_picker_markup(session, msg_id))
        return

    if action == "tog_all":
        acc_ch = get_accessible_channels(uid)
        cids = list(acc_ch.keys())
        if not cids:
            bot.answer_callback_query(call.id, "⚠️ Belum ada channel.")
            return
        selected = get_session_target_channels(session, acc_ch)
        if len(selected) == len(cids):
            session["target_channels"] = [selected[0]]
            toast = "🧹 Sisakan 1 channel"
        else:
            session["target_channels"] = cids
            toast = f"☑️ Semua {len(cids)} channel dipilih"
        session["channel_id"] = session["target_channels"][0]
        session["use_template_desc"] = any(bool(get_channel_template(c, "desc")) for c in session["target_channels"])
        session["playlist_id"] = None
        session["playlist_title"] = None
        bot.answer_callback_query(call.id, toast)
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_channel_picker_text(session), build_channel_picker_markup(session, msg_id))
        return

    if action == "ch_done":
        bot.answer_callback_query(call.id, "🚀 Pengaturan Upload")
        edit_bot_message(chat_id, bot_msg_id, is_photo, title, get_upload_menu_text(session), build_upload_markup(session, msg_id))
        return

    if action == "cycle_ch":
        acc_ch = get_accessible_channels(uid)
        cids = list(acc_ch.keys())
        if len(cids) > 1:
            curr = session.get("channel_id")
            nxt = cids[(cids.index(curr) + 1) % len(cids)] if curr in cids else cids[0]
            session["channel_id"] = nxt
            session["target_channels"] = [nxt]
            session["use_template_desc"] = bool(get_channel_template(nxt, "desc"))
            session["playlist_id"] = None
            session["playlist_title"] = None
            bot.answer_callback_query(call.id, f"📺 {acc_ch[nxt]['title']}")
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
        acc_ch = get_accessible_channels(uid)
        targets = get_session_target_channels(session, acc_ch)
        if len(targets) > 1:
            bot.answer_callback_query(call.id, "Podcast/Playlist hanya tersedia jika memilih 1 channel.", show_alert=True)
            return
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
        pending_input[pi_key(chat_id, uid)] = {
            "type": "await_seo", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    if action == "edit_title":
        bot.answer_callback_query(call.id, "✏️ Ketik judul baru")
        sent = bot.send_message(chat_id, "✏️ Ketik judul baru (maks. 100 karakter) atau `/batal`.", parse_mode="Markdown")
        pending_input[pi_key(chat_id, uid)] = {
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
        pending_input[pi_key(chat_id, uid)] = {
            "type": "edit_comment", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    if action == "up_now":
        bot.answer_callback_query(call.id, "🎬 Menyiapkan render & preview...")
        start_prepare_and_preview(chat_id, bot_msg_id, is_photo, msg_id, privacy_status=param)
        return

    if action == "up_sched":
        bot.answer_callback_query(call.id, f"📅 Pilih slot atau ketik jadwal ({TZ_LABEL})")
        now_l = datetime.now(LOCAL_TZ)
        slots_cfg = bot_config.get("schedule_slots") or ["12:00", "19:00"]
        mk = InlineKeyboardMarkup()
        added_plus2h = False
        for s in slots_cfg[:3]:
            try:
                hh, mm = map(int, s.split(":"))
            except Exception:
                continue
            hhmm_code = f"{hh:02d}{mm:02d}"
            today_slot = now_l.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if today_slot > now_l + timedelta(minutes=10):
                b1 = InlineKeyboardButton(f"⚡ Hari Ini {hh:02d}:{mm:02d}", callback_data=f"sched_q|today_{hhmm_code}|{msg_id}")
            elif not added_plus2h:
                b1 = InlineKeyboardButton("⚡ +2 Jam", callback_data=f"sched_q|plus2h|{msg_id}")
                added_plus2h = True
            else:
                b1 = None
            b2 = InlineKeyboardButton(f"📅 Besok {hh:02d}:{mm:02d}", callback_data=f"sched_q|tmrw_{hhmm_code}|{msg_id}")
            if b1 is not None:
                mk.row(b1, b2)
            else:
                mk.row(b2)
        mk.row(InlineKeyboardButton(f"🤖 Slot Kosong Berikutnya ({', '.join(slots_cfg[:3])})", callback_data=f"sched_q|next19|{msg_id}"))
        mk.row(InlineKeyboardButton("❌ Batal", callback_data="sched_cancel|0|0"))
        sent = bot.send_message(
            chat_id,
            f"📅 *Jadwalkan Tayang ({TZ_LABEL})*\n"
            f"Slot aktif: `{'`, `'.join(slots_cfg)}` _(ubah via /setjam)_\n"
            f"Pilih tombol cepat di bawah, atau ketik manual `DD-MM-YYYY HH:MM` (contoh: `29-11-2026 19:00`).\n"
            f"Ketik `/batal` untuk batal.",
            parse_mode="Markdown",
            reply_markup=mk,
        )
        pending_input[pi_key(chat_id, uid)] = {
            "type": "schedule", "msg_id": msg_id, "bot_msg_id": bot_msg_id,
            "is_photo": is_photo, "prompt_msg_id": sent.message_id,
        }
        return

    if action == "sched_q":
        sched = pending_input.pop(pi_key(chat_id, uid), None)
        prompt_mid = sched.get("prompt_msg_id") if sched else bot_msg_id
        orig_bot_mid = sched["bot_msg_id"] if sched else bot_msg_id
        orig_is_photo = sched["is_photo"] if sched else is_photo

        def _run_quick_sched():
            try:
                now_l = datetime.now(LOCAL_TZ)
                if param.startswith("today_") and len(param) == 10:
                    hh, mm = int(param[6:8]), int(param[8:10])
                    dt_local = now_l.replace(hour=hh, minute=mm, second=0, microsecond=0)
                    if dt_local <= now_l + timedelta(minutes=2):
                        dt_local = now_l + timedelta(hours=2)
                elif param == "plus2h":
                    base = now_l + timedelta(hours=2)
                    mins = 30 if base.minute >= 30 else 0
                    dt_local = base.replace(minute=mins, second=0, microsecond=0)
                    if dt_local <= now_l + timedelta(minutes=2):
                        dt_local += timedelta(minutes=30)
                elif param.startswith("tmrw_") and len(param) == 10:
                    hh, mm = int(param[6:8]), int(param[8:10])
                    dt_local = (now_l + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
                else:  # next19 / smart slot
                    channels = get_accessible_channels(uid)
                    targets = get_session_target_channels(session, channels)
                    busy_times = []
                    for tc_id in targets:
                        if tc_id in channels:
                            try:
                                for sv in fetch_scheduled_videos(tc_id, channels[tc_id]):
                                    busy_times.append(sv["publish_local"])
                            except Exception:
                                pass
                    slots_cfg = bot_config.get("schedule_slots") or ["12:00", "19:00"]
                    slot_hm = []
                    for s in slots_cfg:
                        try:
                            hh, mm = map(int, s.split(":"))
                            slot_hm.append((hh, mm))
                        except Exception:
                            pass
                    if not slot_hm:
                        slot_hm = [(19, 0)]
                    slot_hm.sort()

                    dt_local = None
                    min_allowed = now_l + timedelta(minutes=15)
                    for day_off in range(31):
                        d = (now_l + timedelta(days=day_off)).date()
                        for hh, mm in slot_hm:
                            cand_dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=LOCAL_TZ)
                            if cand_dt <= min_allowed:
                                continue
                            if any(abs((cand_dt - bt).total_seconds()) < 5400 for bt in busy_times):
                                continue
                            dt_local = cand_dt
                            break
                        if dt_local is not None:
                            break
                    if dt_local is None:
                        cand = (now_l + timedelta(days=1)).date()
                        dt_local = datetime(cand.year, cand.month, cand.day, slot_hm[0][0], slot_hm[0][1], tzinfo=LOCAL_TZ)

                dt_utc = dt_local.astimezone(timezone.utc)
                lbl = dt_local.strftime("%d-%m-%Y %H:%M")
                safe_delete(chat_id, prompt_mid)
                start_prepare_and_preview(
                    chat_id, orig_bot_mid, orig_is_photo, msg_id,
                    privacy_status="private", publish_at_iso=dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), jadwal_label=lbl,
                )
            except Exception as e:
                bot.send_message(chat_id, f"❌ Gagal menentukan jadwal cepat: `{safe_err(e, 200)}`", parse_mode="Markdown")

        bot.answer_callback_query(call.id, "📅 Menyiapkan slot jadwal...")
        threading.Thread(target=_run_quick_sched, daemon=True).start()
        return

    # --- MODE DOWNLOAD (ADMIN & TEMAN) ---
    url = session["url"]
    info = session["info"]
    safe_title = clean_filename(title) or "youtube_media"
    current_markup = build_download_markup(session, msg_id, show_back=has_upload)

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
                extra_opts = {
                    "format": "bestaudio/best",
                    "outtmpl": os.path.join(work_dir, f"{safe_title}.%(ext)s"),
                    "progress_hooks": [make_progress_hook(lambda t: update_status(t, False), "📥 Mengunduh Audio")],
                    "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}],
                }
                download_with_cookie_fallback(
                    url, extra_opts, session.get("use_cookies", False),
                    chat_id=chat_id, context_label="unduh media",
                )
                file_path = find_downloaded_file(work_dir, (".mp3", ".m4a", ".webm", ".opus"))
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
                extra_opts = {
                    "format": f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={height}]+bestaudio/best[height<={height}]",
                    "format_sort": ["vcodec:h264", "acodec:m4a", "ext:mp4"],
                    "outtmpl": os.path.join(work_dir, f"{safe_title}_{height}p.%(ext)s"),
                    "merge_output_format": "mp4",
                    "progress_hooks": [make_progress_hook(lambda t: update_status(t, False), f"📥 Mengunduh {height}p")],
                }
                download_with_cookie_fallback(
                    url, extra_opts, session.get("use_cookies", False),
                    chat_id=chat_id, context_label="unduh media",
                )
                source_path = find_downloaded_file(work_dir, (".mp4", ".mkv", ".webm"))
                update_status("⚙️ Menyiapkan format video untuk iPhone (konversi hanya jika diperlukan)...", keep_markup=False)
                output_path = os.path.join(work_dir, f"{safe_title}_{height}p_ios.mp4")
                file_path = prepare_telegram_video(source_path, output_path)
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
            if session.get("use_cookies"):
                notify_cookie_revoked(e, f"Download: {title[:30]}")
            update_status(f"❌ Terjadi kesalahan:\n`{safe_err(e, 250)}`", keep_markup=True)
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    if action in ("txt", "thm"):
        threading.Thread(target=download_job, daemon=True).start()
    else:
        run_in_queue(lambda t: update_status(t, False), download_job, queue_label=f"DL {title[:20]}", chat_id=chat_id)


def main():
    cleanup_orphan_dirs()
    setup_bot_commands()
    threading.Thread(target=comment_scheduler_loop, daemon=True).start()
    api_label = f"Local Bot API ({LOCAL_BOT_API_URL})" if USE_LOCAL_BOT_API else "Telegram Official API"
    print(f"🚀 Bot YouTube Downloader & Auto-Uploader aktif... [{api_label}]")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)


if __name__ == "__main__":
    main()
