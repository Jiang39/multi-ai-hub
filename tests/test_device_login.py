"""设备授权登录回归测试：mock 上游，不联网、不写真实凭据。"""
from __future__ import annotations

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


if __name__ == "__main__":
    unittest.main()
