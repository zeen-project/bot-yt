import ast
import json
import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import google_auth_httplib2
import httplib2
import requests
import socks

BOT_SOURCE = Path(__file__).resolve().parents[1] / "bot_yt.py"


def _load_proxy_namespace():
    tree = ast.parse(BOT_SOURCE.read_text(encoding="utf-8"))
    target_names = {
        "normalize_proxy_url",
        "mask_proxy_url",
        "get_oauth_proxy",
        "set_oauth_proxy",
        "get_channel_oauth_key",
        "get_channel_proxy_info",
        "get_channel_proxy",
        "set_channel_proxy",
        "build_proxy_requests_session",
        "build_httplib2_http",
        "refresh_creds_for_channel",
        "build_youtube_client",
        "fetch_channel_metadata_from_creds",
    }
    selected = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in target_names
    ]
    saved_configs = []
    channels_map = {}
    ns = {
        "os": os,
        "json": json,
        "urlparse": urlparse,
        "requests": requests,
        "httplib2": httplib2,
        "google_auth_httplib2": google_auth_httplib2,
        "socks": socks,
        "TOKENS_DIR": "",
        "bot_config": {"channel_proxies": {}, "oauth_proxies": {}, "oauth_clients": {}},
        "load_channels": lambda: dict(channels_map),
        "save_config": lambda cfg: saved_configs.append(dict(cfg)),
        "Request": MagicMock(),
        "build": MagicMock(),
    }
    mod = ast.Module(body=selected, type_ignores=[])
    exec(compile(mod, str(BOT_SOURCE), "exec"), ns)
    ns["_saved_configs"] = saved_configs
    ns["_channels_map"] = channels_map
    return ns


class ChannelProxyTest(unittest.TestCase):
    def test_normalize_proxy_url_formats(self):
        ns = _load_proxy_namespace()
        norm = ns["normalize_proxy_url"]
        self.assertEqual(norm("1.2.3.4:8080"), "http://1.2.3.4:8080")
        self.assertEqual(norm("1.2.3.4:8080:alice:s3cr3t"), "http://alice:s3cr3t@1.2.3.4:8080")
        self.assertEqual(norm("socks5://bob:pw@9.9.9.9:1080"), "socks5://bob:pw@9.9.9.9:1080")
        self.assertEqual(norm("https://proxy.example.com:8443"), "https://proxy.example.com:8443")

        for bad in ("", "notaproxy", "1.2.3.4:99999", "ftp://1.2.3.4:21", "1.2.3.4:abc"):
            with self.assertRaises(ValueError):
                norm(bad)

    def test_mask_proxy_url(self):
        ns = _load_proxy_namespace()
        mask = ns["mask_proxy_url"]
        self.assertEqual(mask(""), "Langsung (IP VPS)")
        self.assertEqual(mask("http://alice:secret@1.2.3.4:8080"), "http://alice:***@1.2.3.4:8080")
        self.assertEqual(mask("socks5://1.2.3.4:1080"), "socks5://1.2.3.4:1080")

    def test_get_and_set_channel_proxy_persistence(self):
        ns = _load_proxy_namespace()
        ns["set_channel_proxy"]("UC_CH1", "10.0.0.2:3128:u1:p1")
        self.assertEqual(ns["get_channel_proxy"]("UC_CH1"), "http://u1:p1@10.0.0.2:3128")
        self.assertEqual(len(ns["_saved_configs"]), 1)

        ns["set_channel_proxy"]("UC_CH1", "")
        self.assertEqual(ns["get_channel_proxy"]("UC_CH1"), "")
        self.assertEqual(len(ns["_saved_configs"]), 2)

    def test_build_requests_session_and_httplib2_http(self):
        ns = _load_proxy_namespace()
        sess = ns["build_proxy_requests_session"]("socks5://user:pass@1.2.3.4:1080")
        self.assertEqual(sess.proxies["http"], "socks5h://user:pass@1.2.3.4:1080")
        self.assertEqual(sess.proxies["https"], "socks5h://user:pass@1.2.3.4:1080")
        sess.close()

        http_socks = ns["build_httplib2_http"]("socks5://user:pass@1.2.3.4:1080")
        self.assertIsNotNone(http_socks.proxy_info)
        self.assertEqual(http_socks.proxy_info.proxy_type, socks.PROXY_TYPE_SOCKS5)
        self.assertEqual(http_socks.proxy_info.proxy_host, "1.2.3.4")
        self.assertEqual(http_socks.proxy_info.proxy_port, 1080)
        self.assertEqual(http_socks.proxy_info.proxy_user, "user")
        self.assertEqual(http_socks.proxy_info.proxy_pass, "pass")
        self.assertTrue(http_socks.proxy_info.proxy_rdns)

        self.assertNotIn(308, http_socks.redirect_codes)

        http_http = ns["build_httplib2_http"]("http://5.6.7.8:8080")
        self.assertEqual(http_http.proxy_info.proxy_type, socks.PROXY_TYPE_HTTP)
        self.assertNotIn(308, http_http.redirect_codes)
        self.assertNotIn(308, ns["build_httplib2_http"]("").redirect_codes)

    def test_build_youtube_client_routing(self):
        ns = _load_proxy_namespace()
        creds = MagicMock()
        mock_build = ns["build"]

        # Without proxy -> credentials=creds
        ns["build_youtube_client"](creds, "UC_NOPROXY")
        mock_build.assert_called_with("youtube", "v3", credentials=creds)

        # With proxy -> AuthorizedHttp wrapped httplib2.Http
        mock_build.reset_mock()
        ns["set_channel_proxy"]("UC_WITHPROXY", "http://u:p@1.2.3.4:8080")
        with patch.object(ns["google_auth_httplib2"], "AuthorizedHttp", return_value="AUTH_HTTP") as mock_auth:
            ns["build_youtube_client"](creds, "UC_WITHPROXY")
            mock_auth.assert_called_once()
            mock_build.assert_called_once_with("youtube", "v3", http="AUTH_HTTP", cache_discovery=False)

    def test_oauth_proxy_persistence_and_channel_inheritance(self):
        ns = _load_proxy_namespace()
        ns["set_oauth_proxy"]("633544566373", "socks5://u:p@198.51.100.10:50101")
        self.assertEqual(ns["get_oauth_proxy"]("633544566373"), "socks5://u:p@198.51.100.10:50101")

        ns["_channels_map"]["UC_YT2"] = {"id": "UC_YT2", "oauth_key": "633544566373"}
        px, src = ns["get_channel_proxy_info"]("UC_YT2")
        self.assertEqual(px, "socks5://u:p@198.51.100.10:50101")
        self.assertEqual(src, "oauth:633544566373")
        self.assertEqual(ns["get_channel_proxy"]("UC_YT2"), "socks5://u:p@198.51.100.10:50101")

        # Explicit channel proxy overrides OAuth proxy
        ns["set_channel_proxy"]("UC_YT2", "http://9.9.9.9:8080")
        px_ov, src_ov = ns["get_channel_proxy_info"]("UC_YT2")
        self.assertEqual(px_ov, "http://9.9.9.9:8080")
        self.assertEqual(src_ov, "channel")

    def test_fetch_channel_metadata_routes_through_proxy(self):
        ns = _load_proxy_namespace()
        creds = MagicMock()
        yt_mock = MagicMock()
        yt_mock.channels.return_value.list.return_value.execute.return_value = {
            "items": [{
                "id": "UC_NEW",
                "snippet": {"title": "New Ch", "customUrl": "@new"},
                "contentDetails": {"relatedPlaylists": {"uploads": "UU_NEW"}},
            }]
        }
        ns["build"].reset_mock()
        ns["build"].return_value = yt_mock
        with patch.object(ns["google_auth_httplib2"], "AuthorizedHttp", return_value="META_AUTH_HTTP") as mock_auth:
            meta = ns["fetch_channel_metadata_from_creds"](creds, proxy_url="socks5://u:p@198.51.100.10:50101")
            mock_auth.assert_called_once()
            ns["build"].assert_called_once_with("youtube", "v3", http="META_AUTH_HTTP", cache_discovery=False)
            self.assertEqual(meta["id"], "UC_NEW")


if __name__ == "__main__":
    unittest.main()
