"""设备授权登录回归测试：mock 上游，不联网、不写真实凭据。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import device_login as dl  # noqa: E402


class DeviceLoginTests(unittest.TestCase):
    def test_start_returns_state_and_decorated_url(self):
        resp = (200, {"code": 0, "data": {
            "state": "s1", "authUrl": "https://www.workbuddy.cn/login?platform=workbuddy&state=s1"}})
        with mock.patch.object(dl, "_request", return_value=resp):
            out = dl.start()
        self.assertEqual(out["state"], "s1")
        self.assertIn("version=", out["url"])
        self.assertIn("loginSessionId=", out["url"])
        self.assertIn("state=s1", out["url"])

    def test_poll_pending_codes(self):
        with mock.patch.object(dl, "_request", return_value=(200, {"code": 11217, "msg": "login ing"})):
            dl._sessions["s2"] = {"created": __import__("time").time() - 10, "url": ""}
            out = dl.poll("s2")
        self.assertEqual(out["status"], "pending")

    def test_poll_ok_extracts_uid_from_jwt_fallback(self):
        import base64, json, time
        payload = base64.urlsafe_b64encode(json.dumps({"uid": "new-uid-123"}).encode()).decode().rstrip("=")
        token = "h." + payload + ".s"
        with mock.patch.object(dl, "_request", side_effect=[
            (200, {"code": 0, "data": {"accessToken": token, "refreshToken": "r", "expiresIn": 100}}),
            (200, {"code": 0, "data": {}}),
        ]):
            dl._sessions["s3"] = {"created": time.time() - 10, "url": ""}
            out = dl.poll("s3")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["uid"], "new-uid-123")
        self.assertEqual(out["accessToken"], token)

    def test_expired_session_rejected(self):
        out = dl.poll("does-not-exist")
        self.assertEqual(out["status"], "error")


class DevicePoolNameTests(unittest.TestCase):
    """设备授权昵称含非法字符时不能写坏签到注册表。"""

    def test_illegal_nickname_chars_sanitized(self):
        from core import device_pool as dp
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "accounts").mkdir()
            (root / "pool").mkdir()
            saved = (dp.REGISTRY, dp.POOL_DIR, dp.SIGNIN_DIR, dp.HEALTH_FILE, dp.ROOT)
            try:
                dp.REGISTRY = root / "accounts" / "accounts.json"
                dp.SIGNIN_DIR = root
                dp.POOL_DIR = root / "pool"
                dp.HEALTH_FILE = root / "health.json"
                dp.ROOT = root  # install 会改 config，隔离到临时目录
                # 禁止 install 触发后台签到线程（会持有临时目录导致 Windows 清理失败）
                dp._checkin_async = lambda uid: None
                (root / "config").mkdir()
                (root / "config" / "workbuddy-gateway.json").write_text(
                    json.dumps({"accounts": {"extraFiles": []}}), encoding="utf-8")
                out = dp.install({
                    "uid": "new-uid-1234", "nickname": "180****0059",
                    "accessToken": "t", "refreshToken": "r",
                })
                reg = json.loads(dp.REGISTRY.read_text(encoding="utf-8"))
                name = reg["accounts"][0]["name"]
                self.assertNotIn("*", name)
                self.assertEqual(name, "1800059")
                self.assertEqual(out["name"], "1800059")
                # 新池文件必须立即登记进 extraFiles，不等下一次 sync
                cfg = json.loads((root / "config" / "workbuddy-gateway.json").read_text(encoding="utf-8"))
                self.assertIn("runtime/pool/pool-new-uid-.info",
                              cfg["accounts"]["extraFiles"])
                # 登录完成后应立即触发单账号签到
                self.assertEqual(out.get("checkin"), "started")
            finally:
                dp.REGISTRY, dp.POOL_DIR, dp.SIGNIN_DIR, dp.HEALTH_FILE, dp.ROOT = saved


class DevicePoolUniqueNameTests(unittest.TestCase):
    """两个不同 uid 用相同昵称时不能写坏签到注册表。"""

    def test_duplicate_nickname_gets_suffix(self):
        from core import device_pool as dp
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "accounts").mkdir()
            (root / "pool").mkdir()
            (root / "config").mkdir()
            (root / "config" / "workbuddy-gateway.json").write_text(
                json.dumps({"accounts": {"extraFiles": []}}), encoding="utf-8")
            saved = (dp.REGISTRY, dp.POOL_DIR, dp.SIGNIN_DIR, dp.HEALTH_FILE, dp.ROOT)
            try:
                dp.REGISTRY = root / "accounts" / "accounts.json"
                dp.SIGNIN_DIR = root
                dp.POOL_DIR = root / "pool"
                dp.HEALTH_FILE = root / "health.json"
                dp.ROOT = root
                dp._checkin_async = lambda uid: None  # 禁止后台线程持有临时目录
                dp.install({"uid": "uid-one", "nickname": "AAA",
                            "accessToken": "t", "refreshToken": "r"})
                out2 = dp.install({"uid": "uid-two", "nickname": "AAA",
                                   "accessToken": "t", "refreshToken": "r"})
                reg = json.loads(dp.REGISTRY.read_text(encoding="utf-8"))
                names = [a["name"] for a in reg["accounts"]]
                self.assertEqual(len(names), 2)
                self.assertEqual(len(set(names)), 2)
                self.assertEqual(out2["name"], "AAA-2")
            finally:
                dp.REGISTRY, dp.POOL_DIR, dp.SIGNIN_DIR, dp.HEALTH_FILE, dp.ROOT = saved


if __name__ == "__main__":
    unittest.main()
