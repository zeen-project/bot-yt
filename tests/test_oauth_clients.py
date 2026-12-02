import ast
import json
import os
import re
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

BOT_SOURCE = Path(__file__).resolve().parents[1] / "bot_yt.py"


def _make_secret_bytes(client_id, client_secret="sec-xyz", project_id="proj-demo"):
    payload = {
        "installed": {
            "client_id": client_id,
            "project_id": project_id,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_secret": client_secret,
            "redirect_uris": ["http://localhost"],
        }
    }
    return json.dumps(payload).encode("utf-8")


def _load_oauth_namespace(base_dir, tokens_dir, channels_data=None, quota_data=None, bot_config=None):
    tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
    target_names = {
        "_client_id_to_proj_key",
        "_parse_oauth_secret_data",
        "_list_client_secret_files",
        "sync_oauth_clients",
        "register_oauth_client_from_json_bytes",
        "get_oauth_secret_path",
        "get_oauth_usage_map",
        "can_use_oauth_for_channel",
        "pick_auto_oauth_key",
        "prompt_addchannel_oauth",
        "render_oauth_menu",
        "render_oauth_detail",
        "cmd_oauth",
        "handle_media",
    }
    funcs = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in target_names
    ]

    cfg = bot_config if bot_config is not None else {"oauth_clients": {}}
    channels = channels_data if channels_data is not None else {}
    qdata = quota_data if quota_data is not None else {}
    sent_messages = []
    replies = []
    started_flows = []

    class FakeMarkup:
        def __init__(self):
            self.rows = []

        def row(self, *buttons):
            self.rows.append(buttons)

    class FakeButton:
        def __init__(self, text, callback_data=None, url=None):
            self.text = text
            self.callback_data = callback_data
            self.url = url

    def no_op_decorator(**_kwargs):
        return lambda fn: fn

    namespace = {
        "os": os,
        "re": re,
        "json": json,
        "shutil": shutil,
        "tempfile": tempfile,
        "time": __import__("time"),
        "BASE_DIR": str(base_dir),
        "CLIENT_SECRET_FILE": str(Path(base_dir) / "client_secret.json"),
        "TOKENS_DIR": str(tokens_dir),
        "COOKIES_FILE": str(Path(base_dir) / "cookies.txt"),
        "ADMIN_ID": 1,
        "bot_config": cfg,
        "pending_input": {},
        "save_config": lambda c: None,
        "load_channels": lambda: dict(channels),
        "get_quota_summary": lambda: ("2026-12-03", dict(qdata)),
        "is_admin_id": lambda uid: uid == 1,
        "can_auto_upload": lambda uid: uid in (1, 2),
        "pi_key": lambda cid, uid: (cid, uid),
        "safe_delete": lambda *_args: None,
        "safe_err": lambda e, limit=250: str(e)[:limit],
        "escape_md": lambda s: str(s),
        "format_channel_label": lambda ch: ch.get("title", ch.get("id", "ch")),
        "InlineKeyboardMarkup": FakeMarkup,
        "InlineKeyboardButton": FakeButton,
        "start_oauth_flow": lambda chat_id, owner_id=None, oauth_key=None: started_flows.append((chat_id, owner_id, oauth_key)),
        "bot": SimpleNamespace(
            message_handler=no_op_decorator,
            send_message=lambda chat_id, text, **kwargs: sent_messages.append((chat_id, text, kwargs)) or SimpleNamespace(message_id=99),
            reply_to=lambda msg, text, **kwargs: replies.append((msg, text, kwargs)),
        ),
        "_sent_messages": sent_messages,
        "_replies": replies,
        "_started_flows": started_flows,
    }
    module = ast.Module(body=funcs, type_ignores=[])
    exec(compile(module, str(BOT_SOURCE), "exec"), namespace)
    return namespace


class MultiOAuthLimitTests(unittest.TestCase):
    def test_sync_and_register_new_oauth_json_with_0600_perms(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tokens = root / "tokens"
            tokens.mkdir()
            (root / "client_secret.json").write_bytes(
                _make_secret_bytes("111111111111-aaa.apps.googleusercontent.com", project_id="proj-one")
            )
            ns = _load_oauth_namespace(root, tokens)

            clients = ns["sync_oauth_clients"](save_if_changed=False)
            self.assertIn("111111111111", clients)
            self.assertEqual(clients["111111111111"]["file"], "client_secret.json")

            ok, entry, is_new = ns["register_oauth_client_from_json_bytes"](
                _make_secret_bytes("222222222222-bbb.apps.googleusercontent.com", project_id="proj-two")
            )
            self.assertTrue(is_new)
            self.assertEqual(ok, "222222222222")
            saved_path = root / entry["file"]
            self.assertTrue(saved_path.is_file())
            self.assertEqual(stat.S_IMODE(saved_path.stat().st_mode), 0o600)

            with self.assertRaises(ValueError):
                ns["register_oauth_client_from_json_bytes"](b'{"invalid": true}')

    def test_hard_block_when_oauth_reaches_channel_limit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tokens = root / "tokens"
            tokens.mkdir()
            cid1_secret = "111111111111-aaa.apps.googleusercontent.com"
            cid2_secret = "222222222222-bbb.apps.googleusercontent.com"
            (root / "client_secret.json").write_bytes(_make_secret_bytes(cid1_secret, project_id="proj-1"))
            (root / "client_secret_222222222222.json").write_bytes(_make_secret_bytes(cid2_secret, project_id="proj-2"))

            (tokens / "UC_A.json").write_text(json.dumps({"client_id": cid1_secret}), encoding="utf-8")
            (tokens / "UC_B.json").write_text(json.dumps({"client_id": cid1_secret}), encoding="utf-8")

            channels = {
                "UC_A": {"id": "UC_A", "title": "Channel A"},
                "UC_B": {"id": "UC_B", "title": "Channel B"},
            }
            cfg = {
                "oauth_clients": {
                    "111111111111": {
                        "label": "Akun 1",
                        "file": "client_secret.json",
                        "client_id": cid1_secret,
                        "max_channels": 2,
                        "enabled": True,
                    },
                    "222222222222": {
                        "label": "Akun 2",
                        "file": "client_secret_222222222222.json",
                        "client_id": cid2_secret,
                        "max_channels": 1,
                        "enabled": True,
                    },
                }
            }
            ns = _load_oauth_namespace(root, tokens, channels_data=channels, bot_config=cfg)

            allowed_new, reason_new, used, max_ch = ns["can_use_oauth_for_channel"]("111111111111")
            self.assertFalse(allowed_new)
            self.assertEqual(reason_new, "full")
            self.assertEqual((used, max_ch), (2, 2))

            # Re-auth of existing channel on same OAuth stays allowed
            allowed_reauth, reason_reauth, _, _ = ns["can_use_oauth_for_channel"]("111111111111", channel_id="UC_A")
            self.assertTrue(allowed_reauth)
            self.assertEqual(reason_reauth, "reauth")

            # Auto-pick skips full Akun 1 and chooses Akun 2
            self.assertEqual(ns["pick_auto_oauth_key"](), "222222222222")

            # If Akun 2 also reaches limit, prompt_addchannel_oauth hard-blocks Admin (no flow started)
            (tokens / "UC_C.json").write_text(json.dumps({"client_id": cid2_secret}), encoding="utf-8")
            channels["UC_C"] = {"id": "UC_C", "title": "Channel C"}
            ns["load_channels"] = lambda: dict(channels)

            self.assertIsNone(ns["pick_auto_oauth_key"]())
            ns["prompt_addchannel_oauth"](chat_id=100, owner_id=1)
            self.assertEqual(ns["_started_flows"], [])
            self.assertIn("tidak bisa dipaksa", ns["_sent_messages"][-1][1])

    def test_cmd_oauth_and_document_upload_are_admin_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tokens = root / "tokens"
            tokens.mkdir()
            incoming = root / "incoming.json"
            incoming.write_bytes(_make_secret_bytes("333333333333-ccc.apps.googleusercontent.com", project_id="proj-3"))

            ns = _load_oauth_namespace(root, tokens)
            ns["download_tg_file"] = lambda _fid, dest: shutil.copy(incoming, dest)

            # Non-admin calling /0auth gets ignored
            ns["cmd_oauth"](SimpleNamespace(from_user=SimpleNamespace(id=2), chat=SimpleNamespace(id=2)))
            self.assertEqual(ns["_replies"], [])

            # Admin calling /0auth gets menu
            ns["cmd_oauth"](SimpleNamespace(from_user=SimpleNamespace(id=1), chat=SimpleNamespace(id=1)))
            self.assertEqual(len(ns["_replies"]), 1)
            self.assertIn("Kelola Multi-OAuth", ns["_replies"][0][1])

            # Admin uploading client_secret_new.json saves and registers it
            msg = SimpleNamespace(
                from_user=SimpleNamespace(id=1),
                chat=SimpleNamespace(id=1),
                document=SimpleNamespace(file_name="client_secret_new.json", file_id="f1"),
                video=None,
                photo=None,
            )
            ns["handle_media"](msg)
            self.assertIn("333333333333", ns["bot_config"]["oauth_clients"])
            self.assertIn("Akun OAuth baru berhasil ditambahkan", ns["_replies"][-1][1])


if __name__ == "__main__":
    unittest.main()
