"""2026-12-23 开机后问题修复的回归测试。"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
# 直接用文件路径加载 signin/signin.py，避免与 signin/ 包目录同名冲突。
_spec = importlib.util.spec_from_file_location("wb_signin_script", ROOT / "signin" / "signin.py")
signin = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = signin
_spec.loader.exec_module(signin)


class LoginPopupTests(unittest.TestCase):
    def test_preopened_window_keeps_handle(self):
        """window.open('', '_blank', 'noopener') 按规范返回 null，必须去掉 noopener。"""
        html = (ROOT / "hub.py").read_text(encoding="utf-8")
        start = html.index("async function loginStart()")
        end = html.index("async function loginPoll(", start)
        code = html[start:end]
        self.assertIn("win = window.open('', '_blank', 'noreferrer')", code)
        self.assertNotIn("window.open('', '_blank', 'noopener')", code)
        self.assertIn("win.opener = null", code)
        self.assertIn("win.location.href = d.url", code)

    def test_usable_account_kpi_removed(self):
        """面板不再统计「可用账号」。"""
        html = (ROOT / "hub.py").read_text(encoding="utf-8")
        self.assertNotIn("'可用账号'", html)


class SigninProxyFallbackTests(unittest.TestCase):
    def test_connection_refused_on_proxy_falls_back_to_direct(self):
        calls = []

        def fake(url, headers, method="GET", payload=None, timeout=None, direct=False):
            calls.append(direct)
            if not direct:
                return signin.CODE_NO_NETWORK, {
                    "error": "[WinError 10061] 由于目标计算机积极拒绝，无法连接。"
                }
            return 200, {"ok": True}

        with patch.object(signin, "_request_once", side_effect=fake), \
             patch.object(signin, "_proxy_configured", return_value=True):
            code, body = signin._request("https://copilot.tencent.com", {})
        self.assertEqual(code, 200)
        self.assertEqual(body, {"ok": True})
        self.assertEqual(calls, [False, True])

    def test_non_proxy_connection_refused_does_not_retry(self):
        calls = []

        def fake(url, headers, method="GET", payload=None, timeout=None, direct=False):
            calls.append(direct)
            return signin.CODE_NO_NETWORK, {"error": "[WinError 10061] refused"}

        with patch.object(signin, "_request_once", side_effect=fake), \
             patch.object(signin, "_proxy_configured", return_value=False):
            code, _ = signin._request("https://copilot.tencent.com", {})
        self.assertEqual(code, signin.CODE_NO_NETWORK)
        self.assertEqual(calls, [False])

    def test_other_network_error_does_not_retry_direct(self):
        calls = []

        def fake(url, headers, method="GET", payload=None, timeout=None, direct=False):
            calls.append(direct)
            return signin.CODE_NO_NETWORK, {"error": "timed out"}

        with patch.object(signin, "_request_once", side_effect=fake), \
             patch.object(signin, "_proxy_configured", return_value=True):
            code, _ = signin._request("https://copilot.tencent.com", {})
        self.assertEqual(code, signin.CODE_NO_NETWORK)
        self.assertEqual(calls, [False])


class RestartScriptTests(unittest.TestCase):
    def test_stops_port_owners_for_both_services(self):
        text = (ROOT / "scripts" / "restart-hub.ps1").read_text(encoding="utf-8")
        self.assertIn("Stop-PortOwner 8899", text)
        self.assertIn("Stop-PortOwner 8798", text)
        self.assertIn("gateway_launcher.py", text)


if __name__ == "__main__":
    unittest.main()
