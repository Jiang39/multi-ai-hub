"""#7 会话亲和回归：salt 跨进程一致、per-model 绑定、显式释放。"""
from __future__ import annotations

import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import auto_route as ar
from core import route_policy as rp


class SaltTests(unittest.TestCase):
    def test_salt_persists_across_loads(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "salt.json"
            cfg = Path(td) / "auto-route.json"
            cfg.write_text(json.dumps({"sessionSaltPersist": True,
                                       "sessionSaltFile": str(target)}))
            with mock.patch.object(ar, "ROOT", Path(td)), \
                 mock.patch.object(ar, "_salt_config", return_value=(True, str(target))):
                s1 = ar._load_or_create_session_salt()
                s2 = ar._load_or_create_session_salt()
            self.assertEqual(s1, s2)
            self.assertEqual(len(s1), 32)
            self.assertIn("salt", json.loads(target.read_text()))

    def test_persist_disabled_returns_random(self):
        with mock.patch.object(ar, "_salt_config", return_value=(False, "")):
            s1 = ar._load_or_create_session_salt()
            s2 = ar._load_or_create_session_salt()
        self.assertNotEqual(s1, s2)


class PerModelBindingTests(unittest.TestCase):
    def test_per_model_keys_coexist_with_legacy(self):
        routes = (("workbuddy", "m"), ("workbuddy", "m2"))
        router = rp.StickyRouter(routes)
        session = "sess-1"
        p1 = router.pick(session, None, model="hy4")
        # 模型专属键记下 p1；legacy 键也刷新成 p1
        self.assertEqual(router.pick(session, None, model="hy4"), p1)
        # advance 把专属键迁到下一个，legacy 也跟着迁
        p2 = router.advance(session, None, model="hy4")
        self.assertNotEqual(p2, p1)
        self.assertEqual(router.pick(session, None, model="hy4"), p2)
        # 切换模型时先查专属键不存在 → 用 legacy 键（平台级粘性）
        p_other = router.pick(session, None, model="deepseek")
        self.assertEqual(p_other, p2)

    def test_release_removes_exact_model_binding(self):
        routes = (("workbuddy", "m"), ("workbuddy", "m2"))
        router = rp.StickyRouter(routes)
        session = "sess-release"
        router.pick(session, None, model="hy4")
        self.assertGreater(router.release(session, model="hy4"), 0)
        self.assertNotIn(f"{session}|{routes}|model:hy4", router._sticky)

    def test_per_model_key_survives_reload(self):
        routes = (("workbuddy", "m"), ("workbuddy", "m2"))
        session = "sess-reload"
        ck = f"{session}|{routes}|model:hy4"
        with mock.patch.object(rp, "_PERSISTED_STICKY",
                               {ck: ["workbuddy", "m", 0]}):
            router = rp.StickyRouter(routes)
        self.assertIn(ck, router._sticky)
        self.assertEqual(router.pick(session, None, model="hy4"), ("workbuddy", "m"))

    def test_release_all_model_bindings(self):
        routes = (("workbuddy", "m"), ("workbuddy", "m2"))
        router = rp.StickyRouter(routes)
        session = "sess-all"
        router.pick(session, None, model="hy4")
        router.pick(session, None)
        removed = router.release(session)
        self.assertGreaterEqual(removed, 2)
        self.assertFalse(any(k.startswith(f"{session}|{routes}") for k in router._sticky))


class ReleaseSessionTests(unittest.TestCase):
    def test_release_session_clears_memory_and_disk(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sticky_file = root / "sticky.json"
            routes = (("workbuddy", "m"), ("workbuddy", "m2"))
            key = "sess-disk"
            ck = f"{key}|{routes}"
            sticky_file.write_text(json.dumps({ck: ["workbuddy", "m", 0]}))
            router = rp.StickyRouter(routes)
            router._sticky[ck] = (("workbuddy", "m"), 0)
            with mock.patch.object(rp, "STICKY_FILE", sticky_file), \
                 mock.patch.object(rp, "_STICKY_ROUTERS", {"r": router}), \
                 mock.patch.object(rp, "_PERSISTED_STICKY", {ck: ["workbuddy", "m", 0]}):
                removed = ar.release_session(key)
            self.assertGreater(removed, 0)
            self.assertNotIn(ck, router._sticky)
            self.assertEqual(json.loads(sticky_file.read_text()), {})

    def test_release_session_with_model_only_clears_that_model(self):
        routes = (("workbuddy", "m"), ("workbuddy", "m2"))
        session = "sess-model-filter"
        ck_hy4 = f"{session}|{routes}|model:hy4"
        ck_ds = f"{session}|{routes}|model:deepseek"
        data = {ck_hy4: ["workbuddy", "m", 0], ck_ds: ["workbuddy", "m", 0]}
        router = rp.StickyRouter(routes)
        router._sticky[ck_hy4] = (("workbuddy", "m"), 0)
        router._sticky[ck_ds] = (("workbuddy", "m2"), 0)
        with mock.patch.object(rp, "STICKY_FILE", Path("unused")), \
             mock.patch.object(rp, "_STICKY_ROUTERS", {"r": router}), \
             mock.patch.object(rp, "_PERSISTED_STICKY", dict(data)):
            removed = ar.release_session(session, model="hy4")
        self.assertGreater(removed, 0)
        self.assertNotIn(ck_hy4, router._sticky)
        self.assertIn(ck_ds, router._sticky)

    def test_model_filter_exact_not_substring(self):
        """model=hy4 不能误清 hy4flash-free 的绑定。"""
        routes = (("workbuddy", "m"), ("workbuddy", "m2"))
        session = "sess-exact"
        ck_full = f"{session}|{routes}|model:hy4flash-free"
        router = rp.StickyRouter(routes)
        router._sticky[ck_full] = (("workbuddy", "m"), 0)
        with mock.patch.object(rp, "STICKY_FILE", Path("unused")), \
             mock.patch.object(rp, "_STICKY_ROUTERS", {"r": router}), \
             mock.patch.object(rp, "_PERSISTED_STICKY", {}):
            removed = ar.release_session(session, model="hy4")
        self.assertEqual(removed, 0)
        self.assertIn(ck_full, router._sticky)

    def test_legacy_sticky_file_loads(self):
        # _load_sticky 只要求 [route, model, ts]，旧格式无字段天然兼容
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "sticky.json"
            f.write_text(json.dumps({"k|(('workbuddy', 'm'),)": ["workbuddy", "m", 0]}))
            with mock.patch.object(rp, "STICKY_FILE", f):
                d = rp._load_sticky()
            self.assertIn("k|(('workbuddy', 'm'),)", d)


class AffinityDeviceBlobTests(unittest.TestCase):
    """设备 blob 形式的 user_id 不应被 affinity_keys 当成稳定 ID。"""

    def test_device_blob_user_id_uses_prefix_keys(self):
        blob = '{"device_id":"8de8df12","platform":"win32"}'
        payload = {"messages": [{"role": "user", "content": "first question"}],
                   "metadata": {"user_id": blob}}
        keys = ar.affinity_keys(payload)
        # 有真实稳定 ID 时只有 1 个主键；设备 blob 应走前缀键，产生多个键
        self.assertGreater(len(keys), 1, "设备 blob 不能当稳定 ID，应保留前缀亲和键")
        self.assertTrue(all(isinstance(k, str) for k in keys))

    def test_real_stable_id_still_single_key(self):
        payload = {"messages": [{"role": "user", "content": "x"}],
                   "metadata": {"conversation_id": "conv-abc"}}
        self.assertEqual(len(ar.affinity_keys(payload)), 1)


if __name__ == "__main__":
    unittest.main()
