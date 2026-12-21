"""首只 Buddy 补建回归测试：不联网，用 mock 验证 ensure_first_buddy 的判据与写链路。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from signin import signin as s


HEADERS = {"X-User-Id": "u-12345678", "X-Domain": "www.workbuddy.cn",
           "Authorization": "Bearer x"}
ENDPOINT = "https://copilot.tencent.com"


class EnsureFirstBuddyTests(unittest.TestCase):
    def test_has_buddy_skips_all_writes(self):
        with patch.object(s, "get", return_value=(200, {"code": 0, "data": {"has_buddy": True}})) as g, \
             patch.object(s, "post") as p:
            out = s.ensure_first_buddy(HEADERS, ENDPOINT)
        self.assertFalse(out["failed"])
        self.assertEqual(out["gained"], 0)
        p.assert_not_called()
        g.assert_called_once()

    def test_no_buddy_full_chain(self):
        def fake_post(url, headers, payload=None, retry=False):
            if url.endswith("/v2/report"):
                return (200, {"code": 0})
            if url.endswith("/buddy/agreement"):
                return (200, {"code": 0})
            if url.endswith("/buddy/first"):
                return (200, {"code": 0, "data": {"credit": 300, "energy": 8}})
            self.fail("unexpected post: " + url)

        with patch.object(s, "get", return_value=(200, {"code": 0, "data": {"has_buddy": False}})), \
             patch.object(s, "post", side_effect=fake_post) as p, \
             patch.object(s.time, "sleep"):
            out = s.ensure_first_buddy(HEADERS, ENDPOINT)
        self.assertTrue(out["ok"])
        self.assertEqual(out["gained"], 300)
        self.assertFalse(out["failed"])
        urls = [c.args[0] for c in p.call_args_list]
        self.assertTrue(any(u.startswith(s.REPORT_BASE) for u in urls))
        self.assertTrue(any(u.endswith("/v2/activity/growth/buddy/agreement") for u in urls))
        self.assertTrue(any(u.endswith("/v2/activity/growth/buddy/first") for u in urls))

    def test_conversation_prerequisite_retries_in_same_run(self):
        """新号首次 /buddy/first 会因会话前置未入库被拒，需重报事件并重试。"""
        first_calls = {"n": 0}

        def fake_post(url, headers, payload=None, retry=False):
            if url.endswith("/v2/report"):
                return (200, {"code": 0})
            if url.endswith("/buddy/agreement"):
                return (200, {"code": 0})
            if url.endswith("/buddy/first"):
                first_calls["n"] += 1
                if first_calls["n"] < 3:
                    return (400, {"code": 10002,
                                  "msg": "first_buddy task not completed yet (need at least one conversation)"})
                return (200, {"code": 0, "data": {"credit": 300, "energy": 8}})
            self.fail("unexpected post: " + url)

        with patch.object(s, "get", return_value=(200, {"code": 0, "data": {"has_buddy": False}})), \
             patch.object(s, "post", side_effect=fake_post) as p, \
             patch.object(s.time, "sleep"):
            out = s.ensure_first_buddy(HEADERS, ENDPOINT)
        self.assertTrue(out["ok"])
        self.assertEqual(out["gained"], 300)
        self.assertEqual(first_calls["n"], 3)
        reports = [c for c in p.call_args_list if c.args[0].endswith("/v2/report")]
        self.assertGreaterEqual(len(reports), 3)  # 首次 + 两次重试各上报一次

    def test_non_conversation_failure_does_not_retry(self):
        """活动结束等业务拒绝不能被误判成会话前置而反复重试。"""
        first_calls = {"n": 0}

        def fake_post(url, headers, payload=None, retry=False):
            if url.endswith("/v2/report"):
                return (200, {"code": 0})
            if url.endswith("/buddy/agreement"):
                return (200, {"code": 0})
            if url.endswith("/buddy/first"):
                first_calls["n"] += 1
                return (400, {"code": 10001, "msg": "活动已结束"})
            self.fail("unexpected post: " + url)

        with patch.object(s, "get", return_value=(200, {"code": 0, "data": {"has_buddy": False}})), \
             patch.object(s, "post", side_effect=fake_post), \
             patch.object(s.time, "sleep"):
            out = s.ensure_first_buddy(HEADERS, ENDPOINT)
        self.assertFalse(out["ok"])
        self.assertEqual(first_calls["n"], 1)
        self.assertIn("活动已结束", out["msg"])

    def test_conversation_retry_wait_not_charged_to_budget(self):
        """重试等待是墙钟时间，不能吃掉网络预算，否则多账号轮转会被 DEFERRED。"""
        real_mono = s.time.monotonic
        tick = {"v": 0.0}
        first_calls = {"n": 0}

        def fake_mono():
            return tick["v"]

        def fake_sleep(seconds):
            tick["v"] += seconds  # 模拟墙钟推进

        def fake_post(url, headers, payload=None, retry=False):
            if url.endswith("/v2/report"):
                return (200, {"code": 0})
            if url.endswith("/buddy/agreement"):
                return (200, {"code": 0})
            if url.endswith("/buddy/first"):
                first_calls["n"] += 1
                if first_calls["n"] < 3:
                    return (400, {"code": 10002,
                                  "msg": "first_buddy task not completed yet (need at least one conversation)"})
                return (200, {"code": 0, "data": {"credit": 300, "energy": 8}})
            self.fail("unexpected post: " + url)

        # 只给 3 秒预算：若等待被计入预算，重试会因 budget<=0 放弃。
        snap = s._budget_snapshot()
        left_after = None
        try:
            s._budget_restore((0.0, 3.0))
            with patch.object(s, "get", return_value=(200, {"code": 0, "data": {"has_buddy": False}})), \
                 patch.object(s, "post", side_effect=fake_post), \
                 patch.object(s.time, "monotonic", side_effect=fake_mono), \
                 patch.object(s.time, "sleep", side_effect=fake_sleep):
                out = s.ensure_first_buddy(HEADERS, ENDPOINT)
                left_after = s._budget_left()
        finally:
            s._budget_restore(snap)
        self.assertTrue(out["ok"])
        self.assertEqual(out["gained"], 300)
        self.assertEqual(first_calls["n"], 3)
        # 等待前快照预算、等待后还原，等效剩余预算应回到初始的 3 秒（未被 sleep 吃掉）。
        self.assertAlmostEqual(left_after, 3.0, places=1)

    def test_visible_failure_does_not_write(self):
        with patch.object(s, "get", return_value=(-1, {"error": "timeout"})), \
             patch.object(s, "post") as p:
            out = s.ensure_first_buddy(HEADERS, ENDPOINT)
        self.assertTrue(out["failed"])
        self.assertTrue(out["hard"])
        p.assert_not_called()

    def test_claim_failure_is_reported(self):
        def fake_post(url, headers, payload=None, retry=False):
            if url.endswith("/v2/report"):
                return (200, {"code": 0})
            if url.endswith("/buddy/agreement"):
                return (200, {"code": 0})
            if url.endswith("/buddy/first"):
                return (400, {"code": 10001, "msg": "活动已结束"})
            self.fail("unexpected post: " + url)

        with patch.object(s, "get", return_value=(200, {"code": 0, "data": {"has_buddy": False}})), \
             patch.object(s, "post", side_effect=fake_post), \
             patch.object(s.time, "sleep"):
            out = s.ensure_first_buddy(HEADERS, ENDPOINT)
        self.assertFalse(out["ok"])
        self.assertTrue(out["failed"])
        self.assertFalse(out["hard"])  # 4xx 业务拒绝不算硬失败
        self.assertIn("活动已结束", out["msg"])

    def test_intl_account_is_skipped(self):
        with patch.object(s, "get") as g, patch.object(s, "post") as p:
            out = s.ensure_first_buddy(
                {"X-User-Id": "u-x", "X-Domain": "www.workbuddy.ai"},
                "https://www.workbuddy.ai")
        self.assertEqual(out, {"gained": 0, "msg": "", "ok": False,
                               "failed": False, "hard": False})
        g.assert_not_called()
        p.assert_not_called()


if __name__ == "__main__":
    unittest.main()
