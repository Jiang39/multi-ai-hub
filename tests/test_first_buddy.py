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
