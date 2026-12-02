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
