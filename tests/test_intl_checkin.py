"""国际版签到回归测试：端点按 domain 推导；国际号只签到、跳过成长中心。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from signin import signin as s


class EndpointForSessionTests(unittest.TestCase):
    def test_cn_domain_uses_default_endpoint(self):
        self.assertEqual(s.endpoint_for_session({"auth": {"domain": "www.codebuddy.cn"}}),
                         s.DEFAULT_ENDPOINT)

    def test_intl_domain_uses_intl_endpoint(self):
        self.assertEqual(s.endpoint_for_session({"auth": {"domain": "www.workbuddy.ai"}}),
                         s.INTL_ENDPOINT)

    def test_explicit_endpoint_wins(self):
        self.assertEqual(s.endpoint_for_session(
            {"auth": {"domain": "www.workbuddy.ai", "endpoint": "https://x.example/"}}),
            "https://x.example")


class RunDailyIntlTests(unittest.TestCase):
    def test_intl_skips_growth(self):
        headers = {"X-Domain": "www.workbuddy.ai", "X-User-Id": "u"}
        with patch.object(s, "run_auto", return_value=(0, {"result": "CLAIMED", "credit": 25, "report": "ok"})), \
             patch.object(s, "run_growth") as growth:
            code, out, quiet = s.run_daily(headers, s.INTL_ENDPOINT)
        self.assertEqual(code, 0)
        self.assertEqual(out["growth_result"], "SKIPPED")
        self.assertEqual(out["credits_gained"], 25)
        self.assertFalse(out["needs_attention"])
        growth.assert_not_called()

    def test_cn_still_runs_growth(self):
        headers = {"X-Domain": "www.workbuddy.cn", "X-User-Id": "u"}
        with patch.object(s, "run_auto", return_value=(0, {"result": "CLAIMED", "credit": 100, "report": "ok"})), \
             patch.object(s, "run_growth", return_value=(0, {"report": "ok", "credits_gained": 5})) as growth:
            code, out, quiet = s.run_daily(headers, s.DEFAULT_ENDPOINT)
        self.assertEqual(out["credits_gained"], 105)
        growth.assert_called_once()


if __name__ == "__main__":
    unittest.main()
