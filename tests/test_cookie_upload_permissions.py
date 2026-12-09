import ast
import re
import unittest
from pathlib import Path

BOT_SOURCE = Path(__file__).resolve().parents[1] / "bot_yt.py"


def load_functions(names, namespace=None):
    tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
    functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    module = ast.Module(body=functions, type_ignores=[])
    target = {"re": re}
    if namespace:
        target.update(namespace)
    exec(compile(module, str(BOT_SOURCE), "exec"), target)
    return target


class FirefoxCookieOptionsTest(unittest.TestCase):
    def test_enables_firefox_cookies_when_requested(self):
        namespace = load_functions({"get_ydl_base_opts"})

        options = namespace["get_ydl_base_opts"](use_cookies=True)

        self.assertEqual(options["cookiesfrombrowser"], ("firefox",))
        self.assertNotIn("cookiefile", options)

    def test_does_not_use_manual_cookie_file(self):
        namespace = load_functions({"get_ydl_base_opts"})

        options = namespace["get_ydl_base_opts"]()

        self.assertNotIn("cookiefile", options)
        self.assertNotIn("cookiesfrombrowser", options)

    def test_auth_and_bot_checks_trigger_fallback(self):
        namespace = load_functions({"is_http_403_error", "is_cookie_auth_error", "should_fallback_to_cookies"})

        self.assertTrue(namespace["should_fallback_to_cookies"](RuntimeError("Sign in to confirm your age")))
        self.assertTrue(namespace["should_fallback_to_cookies"](RuntimeError("Sign in to confirm you're not a bot")))
        self.assertFalse(namespace["should_fallback_to_cookies"](RuntimeError("Connection timed out")))

    def test_notice_points_to_firefox_profile(self):
        namespace = load_functions({"is_http_403_error", "cookie_import_notice"})

        notice = namespace["cookie_import_notice"]("scan link", RuntimeError("HTTP Error 403"))

        self.assertIn("Firefox", notice)
        self.assertNotIn("cookies.txt", notice)


class BrowserCookieFallbackTest(unittest.TestCase):
    def test_retries_auth_error_using_firefox_cookies(self):
        calls = []

        def open_ydl(use_cookies=False, extra_opts=None):
            class Context:
                def __enter__(self):
                    class Ydl:
                        def download(self, _urls):
                            calls.append(use_cookies)
                            if not use_cookies:
                                raise RuntimeError("Sign in to confirm your age")
                    return Ydl()

                def __exit__(self, *_args):
                    return False
            return Context()

        namespace = load_functions(
            {"is_http_403_error", "is_cookie_auth_error", "should_fallback_to_cookies", "download_with_cookie_fallback"},
            {"open_ydl": open_ydl},
        )

        namespace["download_with_cookie_fallback"]("https://youtube.example/video", {})

        self.assertEqual(calls, [False, True])

    def test_generic_network_error_does_not_retry(self):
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

        namespace = load_functions(
            {"is_http_403_error", "is_cookie_auth_error", "should_fallback_to_cookies", "download_with_cookie_fallback"},
            {"open_ydl": open_ydl},
        )

        with self.assertRaisesRegex(RuntimeError, "Connection timed out"):
            namespace["download_with_cookie_fallback"]("https://youtube.example/video", {})

        self.assertEqual(calls, [False])


if __name__ == "__main__":
    unittest.main()
