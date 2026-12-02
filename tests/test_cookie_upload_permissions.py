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


class NetscapeCookieNormalizationTest(unittest.TestCase):
    def test_converts_cookie_header_without_mutating_original(self):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "normalize_cookie_file"
        )
        namespace = {"re": __import__("re"), "open": open}
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, str(BOT_SOURCE), "exec"), namespace)

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "cookies.txt"
            source.write_text("SID=session-value; PREF=lang=en;", encoding="utf-8")
            normalized = Path(temp_dir) / "temporary-cookies.txt"
            shutil.copyfile(source, normalized)

            namespace["normalize_cookie_file"](str(normalized))

            rows = normalized.read_text(encoding="utf-8").splitlines()
            self.assertEqual(rows[0], "# Netscape HTTP Cookie File")
            self.assertEqual(rows[1].split("\t"), [".youtube.com", "TRUE", "/", "TRUE", "0", "SID", "session-value"])
            self.assertEqual(rows[2].split("\t"), [".youtube.com", "TRUE", "/", "TRUE", "0", "PREF", "lang=en"])
            self.assertEqual(source.read_text(encoding="utf-8"), "SID=session-value; PREF=lang=en;")

    def test_rejects_malformed_cookie_data(self):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "normalize_cookie_file"
        )
        namespace = {"re": __import__("re"), "open": open, "ValueError": ValueError}
        module = ast.Module(body=[function], type_ignores=[])
        exec(compile(module, str(BOT_SOURCE), "exec"), namespace)

        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "cookies.txt"
            source.write_text("not a cookie", encoding="utf-8")
            with self.assertRaises(ValueError):
                namespace["normalize_cookie_file"](str(source))


class CookieDownloadFallbackTest(unittest.TestCase):
    def load_download_helper(self, namespace):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        names = {
            "is_http_403_error", "is_cookie_auth_error", "should_fallback_to_cookies",
            "download_with_cookie_fallback",
        }
        functions = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names
        ]
        body: list[ast.stmt] = []
        body.extend(functions)
        module = ast.Module(body=body, type_ignores=[])
        exec(compile(module, str(BOT_SOURCE), "exec"), namespace)

    def test_retries_403_with_cookies_when_available(self):
        calls = []

        def open_ydl(use_cookies=False, extra_opts=None):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def download(self, _urls):
                            calls.append(use_cookies)
                            if not use_cookies:
                                raise RuntimeError("HTTP Error 403: Forbidden")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            cookies = Path(temp_dir) / "cookies.txt"
            cookies.write_text("fixture", encoding="utf-8")
            namespace = {"os": os, "re": __import__("re"), "COOKIES_FILE": str(cookies), "open_ydl": open_ydl}
            self.load_download_helper(namespace)
            namespace["download_with_cookie_fallback"]("https://youtube.example/video", {})

        self.assertEqual(calls, [False, True])

    def test_does_not_retry_generic_network_errors_with_cookies(self):
        calls = []

        def open_ydl(use_cookies=False, extra_opts=None):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def download(self, _urls):
                            calls.append(use_cookies)
                            raise RuntimeError("Connection timed out")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            cookies = Path(temp_dir) / "cookies.txt"
            cookies.write_text("fixture", encoding="utf-8")
            namespace = {"os": os, "re": __import__("re"), "COOKIES_FILE": str(cookies), "open_ydl": open_ydl}
            self.load_download_helper(namespace)
            with self.assertRaisesRegex(RuntimeError, "Connection timed out"):
                namespace["download_with_cookie_fallback"]("https://youtube.example/video", {})

        self.assertEqual(calls, [False])

    def test_notifies_how_to_import_when_cookie_retry_still_gets_403(self):
        calls = []
        notices = []

        def open_ydl(use_cookies=False, extra_opts=None):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def download(self, _urls):
                            calls.append(use_cookies)
                            raise RuntimeError("HTTP Error 403: Forbidden")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            cookies = Path(temp_dir) / "cookies.txt"
            cookies.write_text("fixture", encoding="utf-8")
            namespace = {
                "os": os, "re": __import__("re"), "COOKIES_FILE": str(cookies),
                "open_ydl": open_ydl,
                "notify_cookie_import_needed": lambda chat_id, err, context: notices.append((chat_id, str(err), context)),
            }
            self.load_download_helper(namespace)
            with self.assertRaisesRegex(RuntimeError, "403"):
                namespace["download_with_cookie_fallback"](
                    "https://youtube.example/video", {}, chat_id=99, context_label="test"
                )

        self.assertEqual(calls, [False, True])
        self.assertEqual(notices[0][0], 99)
        self.assertEqual(notices[0][2], "test")
    def test_notifies_after_403_even_if_cookie_retry_fails_for_other_reason(self):
        calls = []
        notices = []

        def open_ydl(use_cookies=False, extra_opts=None):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def download(self, _urls):
                            calls.append(use_cookies)
                            if use_cookies:
                                raise RuntimeError("Connection timed out")
                            raise RuntimeError("HTTP Error 403: Forbidden")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            cookies = Path(temp_dir) / "cookies.txt"
            cookies.write_text("fixture", encoding="utf-8")
            namespace = {
                "os": os, "re": __import__("re"), "COOKIES_FILE": str(cookies),
                "open_ydl": open_ydl,
                "notify_cookie_import_needed": lambda chat_id, err, context: notices.append((chat_id, str(err), context)),
            }
            self.load_download_helper(namespace)
            with self.assertRaisesRegex(RuntimeError, "Connection timed out"):
                namespace["download_with_cookie_fallback"](
                    "https://youtube.example/video", {}, chat_id=99, context_label="test"
                )

        self.assertEqual(calls, [False, True])
        self.assertEqual(notices[0][0], 99)
        self.assertIn("403", notices[0][1])


class CookieScanFallbackTest(unittest.TestCase):
    def load_scan_helper(self, namespace):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        names = {
            "is_http_403_error", "is_cookie_auth_error", "should_fallback_to_cookies",
            "extract_info_with_cookie_fallback",
        }
        functions = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names
        ]
        body: list[ast.stmt] = []
        body.extend(functions)
        module = ast.Module(body=body, type_ignores=[])
        exec(compile(module, str(BOT_SOURCE), "exec"), namespace)

    def test_retries_scan_403_with_existing_cookies(self):
        calls = []

        def open_ydl(use_cookies=False):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def extract_info(self, _url, download=False):
                            calls.append(use_cookies)
                            if not use_cookies:
                                raise RuntimeError("HTTP Error 403: Forbidden")
                            return {"title": "fixture"}
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            cookies = Path(temp_dir) / "cookies.txt"
            cookies.write_text("fixture", encoding="utf-8")
            namespace = {
                "os": os, "re": __import__("re"), "COOKIES_FILE": str(cookies),
                "open_ydl": open_ydl, "notify_cookie_import_needed": lambda *_args: self.fail("unexpected notice"),
                "notify_cookie_revoked": lambda *_args: None,
            }
            self.load_scan_helper(namespace)
            result = namespace["extract_info_with_cookie_fallback"]("https://youtube.example/video", 9)

        self.assertEqual(result, ({"title": "fixture"}, True))
        self.assertEqual(calls, [False, True])

    def test_scan_403_without_cookies_notifies_import_steps(self):
        notices = []

        def open_ydl(use_cookies=False):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def extract_info(self, _url, download=False):
                            raise RuntimeError("HTTP Error 403: Forbidden")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            namespace = {
                "os": os, "re": __import__("re"), "COOKIES_FILE": str(Path(temp_dir) / "missing.txt"),
                "open_ydl": open_ydl,
                "notify_cookie_import_needed": lambda chat_id, err, context: notices.append((chat_id, str(err), context)),
                "notify_cookie_revoked": lambda *_args: None,
            }
            self.load_scan_helper(namespace)
            with self.assertRaisesRegex(RuntimeError, "403"):
                namespace["extract_info_with_cookie_fallback"]("https://youtube.example/video", 9)

        self.assertEqual(notices[0][0], 9)
        self.assertEqual(notices[0][2], "memindai link")

    def test_scan_does_not_retry_generic_network_errors_with_cookies(self):
        calls = []

        def open_ydl(use_cookies=False):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def extract_info(self, _url, download=False):
                            calls.append(use_cookies)
                            raise RuntimeError("Connection timed out")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        with tempfile.TemporaryDirectory() as temp_dir:
            cookies = Path(temp_dir) / "cookies.txt"
            cookies.write_text("fixture", encoding="utf-8")
            namespace = {
                "os": os, "re": __import__("re"), "COOKIES_FILE": str(cookies),
                "open_ydl": open_ydl, "notify_cookie_import_needed": lambda *_args: self.fail("unexpected notice"),
                "notify_cookie_revoked": lambda *_args: None,
            }
            self.load_scan_helper(namespace)
            with self.assertRaisesRegex(RuntimeError, "Connection timed out"):
                namespace["extract_info_with_cookie_fallback"]("https://youtube.example/video", 9)

        self.assertEqual(calls, [False])


class CookieFallbackPolicyTest(unittest.TestCase):
    def load_helpers(self):
        tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
        names = {"is_http_403_error", "is_cookie_auth_error", "should_fallback_to_cookies", "cookie_import_notice"}
        functions = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in names
        ]
        namespace = {"re": __import__("re")}
        body: list[ast.stmt] = []
        body.extend(functions)
        module = ast.Module(body=body, type_ignores=[])
        exec(compile(module, str(BOT_SOURCE), "exec"), namespace)
        return namespace

    def test_only_auth_or_403_errors_trigger_cookie_fallback(self):
        namespace = self.load_helpers()

        self.assertTrue(namespace["should_fallback_to_cookies"](RuntimeError("HTTP Error 403: Forbidden")))
        self.assertTrue(namespace["should_fallback_to_cookies"](RuntimeError("Sign in to confirm your age")))
        self.assertFalse(namespace["should_fallback_to_cookies"](RuntimeError("Connection timed out")))

    def test_cookie_notice_explains_how_to_import_file(self):
        namespace = self.load_helpers()

        notice = namespace["cookie_import_notice"]("scan link", RuntimeError("HTTP Error 403"))

        self.assertIn("cookies.txt", notice)
        self.assertIn("Dokumen", notice)
        self.assertIn("chat pribadi", notice)
        self.assertIn("403", notice)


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
