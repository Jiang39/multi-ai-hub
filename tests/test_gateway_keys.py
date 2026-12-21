"""API key 白名单回归测试：不联网、不读真实凭据。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core import gateway_keys as gk


class GatewayKeysTests(unittest.TestCase):
    def setUp(self):
        self._orig_file = gk.KEYS_FILE
        self._orig_mtime = gk._CACHE_MTIME
        self._orig_data = gk._CACHE_DATA

    def tearDown(self):
        gk.KEYS_FILE = self._orig_file
        gk._CACHE_MTIME = self._orig_mtime
        gk._CACHE_DATA = self._orig_data

    def _use(self, data=None):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = Path(td.name) / "gateway-keys.json"
        if data is not None:
            p.write_text(json.dumps(data), encoding="utf-8")
        gk.KEYS_FILE = p
        gk._CACHE_MTIME = None
        gk._CACHE_DATA = None
        return p

    def test_no_file_means_no_auth(self):
        self._use(None)
        self.assertFalse(gk.auth_enabled())
        self.assertEqual(gk.authenticate({}), {})

    def test_missing_key_rejected(self):
        self._use({"enabled": True, "keys": [{"key": "abc", "models": None}]})
        self.assertTrue(gk.auth_enabled())
        self.assertIsNone(gk.authenticate({}))
        self.assertIsNone(gk.authenticate({"authorization": "Bearer wrong"}))

    def test_bearer_and_x_api_key(self):
        self._use({"enabled": True, "keys": [{"name": "a", "key": "abc", "models": ["m1"]}]})
        self.assertEqual(gk.authenticate({"authorization": "Bearer abc"})["name"], "a")
        self.assertEqual(gk.authenticate({"x-api-key": "abc"})["name"], "a")
        self.assertEqual(gk.authenticate({"api-key": "abc"})["name"], "a")

    def test_model_whitelist_alias_normalization(self):
        self._use({"enabled": True, "keys": [
            {"key": "abc", "models": ["claude-haiku-2"]},
        ]})
        info = gk.authenticate({"authorization": "Bearer abc"})
        # 白名单写 Claude 假名，列表里的统一别名 hy4flash-free 也应放行
        self.assertTrue(gk.model_allowed(info, "hy4flash-free"))
        self.assertTrue(gk.model_allowed(info, "claude-haiku-2"))
        self.assertFalse(gk.model_allowed(info, "kimi-k3.1-pro"))

    def test_model_whitelist_unrestricted(self):
        self._use({"enabled": True, "keys": [{"key": "abc", "models": None}]})
        info = gk.authenticate({"authorization": "Bearer abc"})
        self.assertTrue(gk.model_allowed(info, "anything"))

    def test_disabled_allows_all(self):
        self._use({"enabled": False, "keys": [{"key": "abc", "models": ["m1"]}]})
        self.assertFalse(gk.auth_enabled())
        self.assertEqual(gk.authenticate({}), {})

    def test_hot_reload_on_change(self):
        p = self._use({"enabled": True, "keys": [{"key": "abc", "models": ["m1"]}]})
        info = gk.authenticate({"authorization": "Bearer abc"})
        self.assertTrue(gk.model_allowed(info, "m1"))
        p.write_text(json.dumps({"enabled": True,
                                 "keys": [{"key": "abc", "models": ["m2"]}]}), encoding="utf-8")
        import os
        os.utime(p, (p.stat().st_atime, p.stat().st_mtime + 10))
        info = gk.authenticate({"authorization": "Bearer abc"})
        self.assertFalse(gk.model_allowed(info, "m1"))
        self.assertTrue(gk.model_allowed(info, "m2"))


if __name__ == "__main__":
    unittest.main()
