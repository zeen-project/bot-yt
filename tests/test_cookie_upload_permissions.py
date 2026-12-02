import ast
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

BOT_SOURCE = Path(__file__).resolve().parents[1] / "bot_yt.py"


class CookieUploadPermissionTest(unittest.TestCase):
    def test_cookie_upload_restricts_permissions_to_owner(self):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        handler = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "handle_media"
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "incoming-cookie-file"
            destination = Path(temp_dir) / "cookies.txt"
            source.write_bytes(b"cookie fixture")
            source.chmod(0o640)
            replies = []

            def download_tg_file(_file_id, dest_path):
                return shutil.copy(source, dest_path)

            def no_op_decorator(**_kwargs):
                return lambda function: function

            namespace = {
                "os": os,
                "can_auto_upload": lambda _uid: True,
                "pi_key": lambda chat_id, uid: (chat_id, uid),
                "pending_input": {},
                "is_admin_id": lambda _uid: True,
                "download_tg_file": download_tg_file,
                "COOKIES_FILE": str(destination),
                "bot": SimpleNamespace(
                    message_handler=no_op_decorator,
                    reply_to=lambda *args, **kwargs: replies.append(args),
                ),
            }
            module = ast.Module(body=[handler], type_ignores=[])
            exec(compile(module, str(BOT_SOURCE), "exec"), namespace)

            message = SimpleNamespace(
                from_user=SimpleNamespace(id=7),
                chat=SimpleNamespace(id=9),
                document=SimpleNamespace(file_name="cookies.txt", file_id="fixture-id"),
                video=None,
                photo=None,
            )
            namespace["handle_media"](message)

            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
            self.assertTrue(replies)


class YtDlpRuntimeConfigTest(unittest.TestCase):
    def test_base_options_allow_yt_dlp_to_auto_detect_runtime(self):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "get_ydl_base_opts"
        )
        namespace = {"os": os, "COOKIES_FILE": "/missing/cookies.txt"}
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, str(BOT_SOURCE), "exec"), namespace)

        self.assertNotIn("js_runtimes", namespace["get_ydl_base_opts"]())


if __name__ == "__main__":
    unittest.main()
