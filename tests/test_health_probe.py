"""登录态健康探测回归测试：不联网、不读真实凭据。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import health_probe as hp  # noqa: E402


class ClassifyTests(unittest.TestCase):
    def test_200_is_ok(self):
        self.assertEqual(hp.classify(200, '{"code":0,"data":{}}'), "ok")

    def test_balance_digits_are_not_revoked(self):
        """余额里的 12153 不能误判为吊销（review finding）。"""
        self.assertEqual(
            hp.classify(200, '{"code":0,"data":{"TotalCredits":12153}}'), "ok")
        self.assertEqual(
            hp.classify(200, '{"code":0,"data":{"requestId":"12153abc"}}'), "ok")

    def test_revoked_signals(self):
        for status, body in (
            (401, "<html>401 Authorization Required</html>"),
            (200, '{"code":12153,"msg":"session revoked"}'),
            (200, '{"code":0,"msg":"invalid_grant"}'),
            (200, "Offline user session not found"),
        ):
            with self.subTest(body=body[:30]):
                self.assertEqual(hp.classify(status, body), "revoked")

    def test_server_error_stays_unknown(self):
        # 网络/服务端错误不能误报成需重登
        self.assertEqual(hp.classify(500, '{"code":999}'), "unknown")
        self.assertEqual(hp.classify(0, ""), "unknown")


class CacheTests(unittest.TestCase):
    def test_unknown_does_not_overwrite_known(self):
        with tempfile_patch():
            hp._cache.clear()
            hp._loaded = True
            hp._cache["u1"] = {"state": "revoked", "checked_at": 1, "detail": "old"}
            with mock.patch.object(hp, "classify", return_value="unknown"), \
                 mock.patch.object(hp.urllib.request, "urlopen", side_effect=OSError("net")):
                out = hp.probe_account("u1", "token")
            self.assertEqual(out["state"], "revoked")

    def test_external_write_is_visible(self):
        """保活脚本是独立进程，它写的吊销状态必须能被面板进程看到。"""
        with tempfile_patch():
            hp._cache.clear(); hp._loaded = False
            hp._load()
            hp._cache["u4"] = {"state": "ok", "checked_at": 1, "detail": ""}
            hp._persist()
            # 模拟外部进程改了文件
            d = dict(hp._cache)
            d["u4"] = {"state": "revoked", "checked_at": 2, "detail": "refresh revoked"}
            hp.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            hp.STATE_FILE.write_text(__import__("json").dumps(d), encoding="utf-8")
            hp._load()
            self.assertEqual(hp._cache["u4"]["state"], "revoked")

    def test_at_ok_does_not_clear_refresh_revoked(self):
        """refresh 确认吊销后，AT 探测返回 ok 也不能洗掉「需重登」。"""
        import time
        with tempfile_patch():
            hp._cache.clear(); hp._loaded = True
            hp._cache["u3"] = {"state": "revoked", "checked_at": time.time(),
                               "detail": "refreshToken 已被吊销，需重新登录"}
            with mock.patch.object(hp, "classify", return_value="ok"), \
                 mock.patch.object(hp.urllib.request, "urlopen", return_value=mock.MagicMock()):
                out = hp.probe_account("u3", "token")
            self.assertEqual(out["state"], "revoked")

    def test_force_refresh_clears_disk_state(self):
        """force_refresh 必须清掉磁盘里的旧吊销状态（review finding）。"""
        import json, time
        with tempfile_patch():
            hp._cache.clear(); hp._loaded = False
            hp.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            hp.STATE_FILE.write_text(json.dumps({
                "u5": {"state": "revoked", "checked_at": time.time(),
                       "detail": "refreshToken revoked"}}), encoding="utf-8")
            with mock.patch.object(hp, "classify", return_value="ok"), \
                 mock.patch.object(hp.urllib.request, "urlopen", return_value=mock.MagicMock()):
                out = hp.force_refresh({"u5": "token"})
            self.assertEqual(out["u5"]["state"], "ok")
            disk = json.loads(hp.STATE_FILE.read_text(encoding="utf-8"))
            self.assertEqual(disk["u5"]["state"], "ok")

    def test_ttl_hits_cache(self):
        import time
        with tempfile_patch():
            hp._cache.clear()
            hp._loaded = True
            hp._cache["u2"] = {"state": "ok", "checked_at": time.time(), "detail": ""}
            with mock.patch.object(hp.urllib.request, "urlopen") as urlopen:
                self.assertEqual(hp.probe_account("u2", "token")["state"], "ok")
                urlopen.assert_not_called()


class TempFilePatch:
    """把探测状态文件指向临时目录，避免测试写生产 data/。"""

    def __enter__(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self._saved = hp.STATE_FILE
        hp.STATE_FILE = Path(self._td.name) / "health.json"
        return self

    def __exit__(self, *args):
        hp.STATE_FILE = self._saved
        self._td.cleanup()


def tempfile_patch():
    return TempFilePatch()


if __name__ == "__main__":
    unittest.main()
