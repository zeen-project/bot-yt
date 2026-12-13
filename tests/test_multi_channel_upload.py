import ast
import os
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

BOT_SOURCE = Path(__file__).resolve().parents[1] / "bot_yt.py"


class _FakeMarkup:
    def __init__(self):
        self.rows = []
        self.keyboard = self.rows

    def row(self, *buttons):
        self.rows.append(buttons)


class _FakeButton:
    def __init__(self, text, callback_data=None, url=None):
        self.text = text
        self.callback_data = callback_data
        self.url = url


def _load_multi_channel_namespace(base_dir, channels_data, templates=None, assets_dirs=None):
    tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
    target_names = {
        "get_channel_template",
        "render_template_vars",
        "sanitize_yt_metadata",
        "get_session_target_channels",
        "get_channel_assets_signature",
        "build_channel_picker_markup",
        "get_channel_picker_text",
        "build_upload_markup",
        "get_upload_menu_text",
        "start_prepare_and_preview",
        "execute_final_youtube_upload",
    }
    funcs = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in target_names
    ]

    templates_map = templates or {}
    assets_map = assets_dirs or {}
    cfg = {
        "default_channel": next(iter(channels_data.keys()), ""),
        "default_category": "20",
        "channel_templates": templates_map,
    }
    sent_photos = []
    sent_messages = []
    edited_captions = []
    deleted_msgs = []
    download_calls = []
    ffmpeg_calls = []
    upload_calls = []
    comment_calls = []

    def fake_get_channel_assets_dir(cid):
        p = assets_map.get(cid) or os.path.join(str(base_dir), "assets", cid)
        os.makedirs(p, exist_ok=True)
        return p

    def fake_download_with_cookie_fallback(url, extra_opts, *_args, **_kwargs):
        download_calls.append(url)
        out_path = extra_opts["outtmpl"].replace("%(ext)s", "mp4")
        Path(out_path).write_bytes(b"source-video-bytes")

    def fake_process_video_ffmpeg(src, out_path, mode, assets_dir):
        ffmpeg_calls.append((src, out_path, mode, assets_dir))
        Path(out_path).write_bytes(f"rendered-{mode}-{Path(assets_dir).name}".encode("utf-8"))
        return 1.0

    def fake_extract_preview_frame(_vid, _ts, out_jpg):
        Path(out_jpg).write_bytes(b"jpg-bytes")

    class FakeInsertReq:
        def __init__(self, cid, body):
            self.cid = cid
            self.body = body

        def next_chunk(self):
            upload_calls.append((self.cid, self.body))
            if self.cid == "UC_FAIL":
                raise RuntimeError("Upload channel gagal")
            return None, {"id": f"vid_{self.cid}"}

    def fake_get_youtube_service(cid=None):
        return SimpleNamespace(
            videos=lambda: SimpleNamespace(
                insert=lambda part=None, body=None, media_body=None: FakeInsertReq(cid, body)
            ),
            thumbnails=lambda: SimpleNamespace(
                set=lambda **_kwargs: SimpleNamespace(execute=lambda: None)
            ),
            playlistItems=lambda: SimpleNamespace(
                insert=lambda **_kwargs: SimpleNamespace(execute=lambda: None)
            ),
        )

    ns = {
        "os": os,
        "shutil": shutil,
        "time": time,
        "uuid": uuid,
        "datetime": datetime,
        "LOCAL_TZ": timezone(timedelta(hours=7)),
        "BASE_DIR": str(base_dir),
        "ADMIN_ID": 1,
        "TZ_LABEL": "WIB",
        "CATEGORIES": [("20", "Gaming")],
        "CAT_MAP": {"20": "Gaming"},
        "EDIT_MODES": [("raw", "Polos"), ("full", "Full"), ("overlay", "Overlay")],
        "EDIT_MODE_MAP": {"raw": "Polos", "full": "Full", "overlay": "Overlay"},
        "bot_config": cfg,
        "user_sessions": {},
        "preview_jobs": {},
        "state_lock": threading.RLock(),
        "InlineKeyboardMarkup": _FakeMarkup,
        "InlineKeyboardButton": _FakeButton,
        "is_admin_id": lambda uid: uid == 1,
        "load_channels": lambda: dict(channels_data),
        "get_accessible_channels": lambda _uid: dict(channels_data),
        "get_channel_assets_dir": fake_get_channel_assets_dir,
        "format_channel_label": lambda ch: ch.get("title", ch.get("id", "ch")),
        "escape_md": lambda s: str(s),
        "clean_filename": lambda s: "video",
        "format_size": lambda n: f"{n} B",
        "format_speed": lambda _s: "1 MB/s",
        "format_eta": lambda _e: "0d",
        "make_bar": lambda _p: "██████████",
        "safe_err": lambda e, limit=250: str(e)[:limit],
        "safe_delete": lambda cid, mid: deleted_msgs.append((cid, mid)),
        "set_queue_status": lambda *_args: None,
        "run_in_queue": lambda _upd, fn, **_kw: fn("q1"),
        "edit_bot_message": lambda *_args, **_kw: None,
        "get_channel_proxy": lambda _cid: "",
        "make_progress_hook": lambda *_args: (lambda *_a: None),
        "download_with_cookie_fallback": fake_download_with_cookie_fallback,
        "find_downloaded_file": lambda wd, _exts: str(next(Path(wd).glob("*.mp4"))),
        "download_thumbnail_16_9": lambda *_args, **_kw: None,
        "process_video_ffmpeg": fake_process_video_ffmpeg,
        "extract_preview_frame": fake_extract_preview_frame,
        "get_youtube_service": fake_get_youtube_service,
        "MediaFileUpload": lambda path, **_kw: path,
        "record_quota_usage": lambda *_args: None,
        "add_pending_comment": lambda *args: comment_calls.append(("pending", args)),
        "post_youtube_comment": lambda *args: comment_calls.append(("post", args)),
        "bot": SimpleNamespace(
            send_message=lambda cid, txt, **kw: sent_messages.append((cid, txt, kw)),
            send_photo=lambda cid, pf, **kw: sent_photos.append((cid, kw)),
            edit_message_caption=lambda txt, cid, mid, **kw: edited_captions.append((txt, cid, mid, kw)),
        ),
        "_sent_photos": sent_photos,
        "_edited_captions": edited_captions,
        "_download_calls": download_calls,
        "_ffmpeg_calls": ffmpeg_calls,
        "_upload_calls": upload_calls,
        "_comment_calls": comment_calls,
    }
    module = ast.Module(body=funcs, type_ignores=[])
    exec(compile(module, str(BOT_SOURCE), "exec"), ns)
    return ns


class MultiChannelUploadTests(unittest.TestCase):
    def test_picker_markup_short_callback_data_and_target_sync(self):
        with tempfile.TemporaryDirectory() as td:
            channels = {
                "UC1111111111111111111111": {"id": "UC1111111111111111111111", "title": "Channel Satu"},
                "UC2222222222222222222222": {"id": "UC2222222222222222222222", "title": "Channel Dua"},
            }
            ns = _load_multi_channel_namespace(Path(td), channels)
            session = {
                "owner_id": 1,
                "source_type": "link",
                "title": "Test Video",
                "playlist_id": "PL123",
                "playlist_title": "My Podcast",
                "target_channels": list(channels.keys()),
            }

            mk = ns["build_channel_picker_markup"](session, "987654321_5")
            for row in mk.rows:
                for btn in row:
                    if btn.callback_data:
                        self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

            self.assertIsNone(session["playlist_id"])
            self.assertEqual(session["channel_id"], "UC1111111111111111111111")

    def test_raw_mode_downloads_once_renders_once_and_uploads_both_channels(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            channels = {
                "UC_A": {"id": "UC_A", "title": "Channel A"},
                "UC_B": {"id": "UC_B", "title": "Channel B"},
            }
            templates = {
                "UC_A": {"desc": "Desc A {JUDUL}", "comment": "Komen A"},
                "UC_B": {"desc": "Desc B {JUDUL}", "comment": "Komen B"},
            }
            ns = _load_multi_channel_namespace(root, channels, templates=templates)
            session = {
                "owner_id": 1,
                "source_type": "link",
                "url": "https://youtube.com/watch?v=abc12345678",
                "info": {"title": "Judul Keren", "description": "Original", "tags": ["tag1"]},
                "title": "Judul Keren",
                "use_template_desc": True,
                "category_id": "20",
                "edit_mode": "raw",
                "target_channels": ["UC_A", "UC_B"],
                "channel_id": "UC_A",
            }
            ns["user_sessions"]["100"] = session

            ns["start_prepare_and_preview"](chat_id=10, bot_msg_id=20, is_photo=True, msg_id="100", privacy_status="public")

            self.assertEqual(len(ns["_download_calls"]), 1)
            self.assertEqual(len(ns["_ffmpeg_calls"]), 1)
            self.assertEqual(len(ns["preview_jobs"]), 1)

            job_id = next(iter(ns["preview_jobs"].keys()))
            ns["execute_final_youtube_upload"](chat_id=10, preview_msg_id=30, job_id=job_id)

            self.assertEqual([c[0] for c in ns["_upload_calls"]], ["UC_A", "UC_B"])
            self.assertEqual(ns["_upload_calls"][0][1]["snippet"]["description"], "Desc A Judul Keren")
            self.assertEqual(ns["_upload_calls"][1][1]["snippet"]["description"], "Desc B Judul Keren")
            self.assertEqual(len(ns["_comment_calls"]), 2)
            final_caption = ns["_edited_captions"][-1][0]
            self.assertIn("2/2 Berhasil", final_caption)

    def test_overlay_mode_with_different_assets_renders_per_channel_and_isolates_failures(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            asset_a = root / "assets" / "UC_FAIL"
            asset_b = root / "assets" / "UC_OK"
            asset_a.mkdir(parents=True)
            asset_b.mkdir(parents=True)
            (asset_a / "overlay.png").write_bytes(b"overlay-a")
            (asset_b / "overlay.png").write_bytes(b"overlay-b-different")

            channels = {
                "UC_FAIL": {"id": "UC_FAIL", "title": "Channel Fail"},
                "UC_OK": {"id": "UC_OK", "title": "Channel OK"},
            }
            ns = _load_multi_channel_namespace(
                root, channels, assets_dirs={"UC_FAIL": str(asset_a), "UC_OK": str(asset_b)}
            )
            session = {
                "owner_id": 1,
                "source_type": "link",
                "url": "https://youtube.com/watch?v=xyz12345678",
                "info": {"title": "Video Dua", "description": "Info", "tags": []},
                "title": "Video Dua",
                "use_template_desc": False,
                "category_id": "20",
                "edit_mode": "overlay",
                "target_channels": ["UC_FAIL", "UC_OK"],
                "channel_id": "UC_FAIL",
            }
            ns["user_sessions"]["101"] = session

            ns["start_prepare_and_preview"](chat_id=10, bot_msg_id=20, is_photo=True, msg_id="101", privacy_status="unlisted")
            self.assertEqual(len(ns["_download_calls"]), 1)
            self.assertEqual(len(ns["_ffmpeg_calls"]), 2)

            job_id = next(iter(ns["preview_jobs"].keys()))
            ns["execute_final_youtube_upload"](chat_id=10, preview_msg_id=30, job_id=job_id)

            final_caption = ns["_edited_captions"][-1][0]
            self.assertIn("1/2 Berhasil", final_caption)
            self.assertIn("https://youtu.be/vid_UC_OK", final_caption)
            self.assertIn("Upload channel gagal", final_caption)


if __name__ == "__main__":
    unittest.main()
