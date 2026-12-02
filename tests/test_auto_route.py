"""按能力分级路由的回归测试：tools 只进工具池，plain 进全平台池。"""
from __future__ import annotations

import unittest

from core.auto_route import (RouteConfig, affinity_keys, filter_routes,
                             has_large_image, request_features, session_hash, should_migrate)
from core.route_policy import get_sticky_router

ROUTES = [
    ("workbuddy", "m"), ("traework", "m"), ("xiaohuanxiong", "m"),
    ("qwenwork", "m"),
]


class FeatureTests(unittest.TestCase):
    def test_tools_field(self):
        self.assertEqual(request_features({"tools": [{"name": "x"}]}), "tools")

    def test_tool_history_without_tools_field(self):
        payload = {"messages": [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "tool_call_id": "1", "content": "ok"},
        ]}
        self.assertEqual(request_features(payload), "tools")

    def test_plain(self):
        self.assertEqual(request_features({"messages": [{"role": "user", "content": "hi"}]}), "plain")


class PoolTests(unittest.TestCase):
    def test_tools_pool_only_capable(self):
        # 显式默认能力池，避免测试受运行时 config/auto-route.json 影响。
        cfg = RouteConfig(True, frozenset({"workbuddy", "xiaohuanxiong"}),
                          frozenset({"workbuddy", "xiaohuanxiong", "traework", "qwenwork"}), "", 0)
        pool = filter_routes(ROUTES, "tools", {p for p, _ in ROUTES}, config=cfg)
        self.assertEqual({p for p, _ in pool}, {"workbuddy", "xiaohuanxiong"})

    def test_plain_pool_all(self):
        cfg = RouteConfig(True, frozenset({"workbuddy", "xiaohuanxiong"}),
                          frozenset({"workbuddy", "xiaohuanxiong", "traework", "qwenwork"}), "", 0)
        pool = filter_routes(ROUTES, "plain", {p for p, _ in ROUTES}, config=cfg)
        self.assertEqual({p for p, _ in pool}, {p for p, _ in ROUTES})

    def test_logged_filter(self):
        cfg = RouteConfig(True, frozenset({"workbuddy", "xiaohuanxiong"}),
                          frozenset({"workbuddy", "xiaohuanxiong", "traework", "qwenwork"}), "", 0)
        pool = filter_routes(ROUTES, "plain", {"workbuddy", "traework"}, config=cfg)
        self.assertEqual({p for p, _ in pool}, {"workbuddy", "traework"})


class StickyTests(unittest.TestCase):
    def test_same_session_stable_across_pools(self):
        r1 = get_sticky_router(filter_routes(ROUTES, "plain", None))
        r2 = get_sticky_router(filter_routes(ROUTES, "tools", None))
        p1 = r1.pick("s1", None)
        p2 = r2.pick("s1", None)
        self.assertEqual(p1, r1.pick("s1", None))
        self.assertEqual(p2, r2.pick("s1", None))
        self.assertIn(p2[0], ("workbuddy", "xiaohuanxiong"))


class MiscTests(unittest.TestCase):
    def test_queue_signal_migrates(self):
        self.assertTrue(should_migrate({"error": {"message": "isQueued 10605 RESOURCE_LIMIT"}}))
        self.assertFalse(should_migrate({"error": {"message": "invalid api key"}}))

    def test_transient_upstream_error_migrates(self):
        # 小浣熊 500/超时是暂时故障，必须换渠道，否则客户端对话直接中断。
        for msg in ("HTTP 500 upstream error", "bad gateway 502", "timed out",
                    "connection reset", "upstream_error"):
            self.assertTrue(should_migrate({"error": {"type": "upstream_error", "message": msg}}), msg)

    def test_large_image_detected(self):
        small = {"messages": [{"role": "user", "content": [
            {"type": "image", "source": {"data": "abc"}}]}]}
        big = {"messages": [{"role": "user", "content": [
            {"type": "image", "source": {"data": "x" * (2 * 1024 * 1024 + 1)}}]}]}
        self.assertFalse(has_large_image(small))
        self.assertTrue(has_large_image(big))

    def test_affinity_keys_share_prefix_across_turns(self):
        t1 = {"messages": [{"role": "user", "content": "anchor"}]}
        t2 = {"messages": [{"role": "user", "content": "anchor"},
                           {"role": "assistant", "content": "x"},
                           {"role": "user", "content": "follow"}]}
        self.assertTrue(set(affinity_keys(t1)) & set(affinity_keys(t2)))

    def test_auth_error_does_not_migrate(self):
        self.assertFalse(should_migrate({"error": {"type": "invalid_request", "message": "unauthorized"}}))

    def test_session_hash_first_user_anchor_stable_across_turns(self):
        turn1 = {"messages": [{"role": "user", "content": "anchor question"}]}
        turn2 = {"messages": [{"role": "user", "content": "anchor question"},
                              {"role": "assistant", "content": "answer"},
                              {"role": "user", "content": "follow up"}]}
        self.assertEqual(session_hash(turn1), session_hash(turn2))

    def test_session_hash_first_user_anchor_differs_by_conversation(self):
        a = {"messages": [{"role": "user", "content": "topic A"},
                          {"role": "assistant", "content": "x"},
                          {"role": "user", "content": "same follow"}]}
        b = {"messages": [{"role": "user", "content": "topic B"},
                          {"role": "assistant", "content": "x"},
                          {"role": "user", "content": "same follow"}]}
        self.assertNotEqual(session_hash(a), session_hash(b))

    def test_session_hash_header_overrides_anchor(self):
        payload = {"messages": [{"role": "user", "content": "anchor"}]}
        self.assertNotEqual(session_hash(payload, "s1"), session_hash(payload, "s2"))
        self.assertEqual(session_hash(payload, "s1"), session_hash(payload, "s1"))


if __name__ == "__main__":
    unittest.main()
