"""#4 签到状态回读 + 21:00 补跑：status 字段、补跑判据、SKIPPED 不告警。"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# signin.py 文件名带下划线路径，用 importlib 载入
_spec = importlib.util.spec_from_file_location("wb_signin", ROOT / "signin" / "signin.py")
sg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sg)


class StatusFieldsTests(unittest.TestCase):
    def test_extract_fields(self):
        body = {"today_checked_in": True, "active": True, "streak_days": 7,
                "total_credits": 1200, "unrelated": "x"}
        self.assertEqual(sg._status_fields(body), {
            "today_checked_in": True, "active": True, "streak_days": 7,
            "total_credits": 1200})
        self.assertEqual(sg._status_fields(None), {})

    def test_run_auto_attaches_status(self):
        status_body = {"today_checked_in": True, "active": True, "streak_days": 7,
                       "total_credits": 1200}
        with mock.patch.object(sg, "post", return_value=(200, status_body)):
            code, out = sg.run_auto({"h": "1"}, "http://x")
        self.assertEqual(code, 0)
        self.assertEqual(out["result"], "ALREADY")
        self.assertEqual(out["status"], sg._status_fields(status_body))


class NightRetryTests(unittest.TestCase):
    def test_daytime_failure_retries_immediately(self):
        out = {"result": "ALL", "_rotation_summary": True,
               "accounts": [{"result": "NETWORK"}, {"result": "CLAIMED"}]}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(sg, "NIGHT_RETRY_FILE", str(Path(td) / "nr.json")):
            with mock.patch.object(sg, "datetime") as dt:
                dt.now.return_value.hour = 10
                dt.now.return_value.strftime.return_value = "2026-12-03"
                self.assertTrue(sg._night_retry_due(out, {}, "silent"))
                # 白天失败过（attempts=1）正是最需要补跑的场景：仍应补跑
                self.assertTrue(sg._night_retry_due(
                    out, {"checkin_last_attempt_date": "2026-12-03", "checkin_attempts_today": 1}, "silent"))
                # 今日补跑标记落盘后 → 不再补
                sg._mark_night_retried()
                self.assertFalse(sg._night_retry_due(out, {}, "silent"))

    def test_single_account_failure_does_not_consume_retry(self):
        """单账号失败不能写掉当天补跑标记，否则轮转中第一个失败号会饿死其余账号。"""
        with tempfile.TemporaryDirectory() as td, mock.patch.object(sg, "NIGHT_RETRY_FILE", str(Path(td) / "nr.json")):
            with mock.patch.object(sg, "datetime") as dt:
                dt.now.return_value.hour = 10
                dt.now.return_value.strftime.return_value = "2026-12-03"
                self.assertFalse(sg._night_retry_due({"result": "NETWORK"}, {}, "silent"))
                summary = {"result": "ALL", "_rotation_summary": True,
                           "accounts": [{"result": "NETWORK"}, {"result": "CLAIMED"}]}
                self.assertTrue(sg._night_retry_due(summary, {}, "silent"))

    def test_night_retry_marker_survives_registry_failure(self):
        """补跑标记独立于注册表：注册表条目为空也不影响判据。"""
        with tempfile.TemporaryDirectory() as td, mock.patch.object(sg, "NIGHT_RETRY_FILE", str(Path(td) / "nr.json")):
            with mock.patch.object(sg, "datetime") as dt:
                dt.now.return_value.hour = 22
                dt.now.return_value.strftime.return_value = "2026-12-03"
                sg._mark_night_retried()
                summary = {"result": "ALL", "_rotation_summary": True,
                           "accounts": [{"result": "NETWORK"}]}
                self.assertFalse(sg._night_retry_due(summary, None, "silent"))

    def test_normal_result_no_retry(self):
        summary = {"result": "ALL", "_rotation_summary": True,
                   "accounts": [{"result": "CLAIMED"}, {"result": "ALREADY"}]}
        with mock.patch.object(sg, "datetime") as dt:
            dt.now.return_value.hour = 10
            self.assertFalse(sg._night_retry_due(summary, {}, "silent"))

    def test_merge_skipped_keeps_result(self):
        out = {"result": "NETWORK", "report": "网络不可达", "needs_attention": True}
        merged = sg._merge_night_retry(out, {"result": "NETWORK", "report": "仍失败"}, 1)
        self.assertTrue(merged["skipped"])
        self.assertTrue(merged["night_retried"])
        self.assertEqual(merged["result"], "NETWORK")  # 原文案保留
        # needs_attention 由 emit 按 result 判定，merge 阶段不再强行清除

    def test_merge_auth_failure_surfaces(self):
        out = {"result": "NETWORK", "report": "网络不可达"}
        merged = sg._merge_night_retry(
            out, {"result": "AUTH_REJECTED", "report": "登录态已失效"}, 1)
        self.assertEqual(merged["result"], "AUTH_REJECTED")  # 认证失败必须浮出
        self.assertTrue(merged["skipped"])

    def test_merge_success_uses_new_result(self):
        out = {"result": "NETWORK", "report": "网络不可达"}
        merged = sg._merge_night_retry(out, {"result": "CLAIMED", "report": "成功领取 100 积分"}, 0)
        self.assertEqual(merged["result"], "CLAIMED")
        self.assertIn("补跑成功", merged["report"])


class AccountAttemptsTests(unittest.TestCase):
    def test_attempts_counter(self):
        reg = {"accounts": [{"name": "A", "uid": "u", "credential": "c", "bound_at": 1}]}
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "accounts.json"
            f.write_text(json.dumps(reg))
            with mock.patch.object(sg, "load_registry", return_value=reg), \
                 mock.patch.object(sg, "save_registry"):
                sg._record_account_run("A", {"result": "NETWORK"}, 1,
                                       {"name": "A", "uid": "u", "credential": "c", "bound_at": 1})
        self.assertEqual(reg["accounts"][0]["checkin_attempts_today"], 1)
        self.assertTrue(reg["accounts"][0]["checkin_last_attempt_date"])


class EmitSkippedTests(unittest.TestCase):
    def test_skipped_no_attention(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "signin.log"
            with mock.patch.object(sg.os.environ, "get", side_effect=lambda k, d=None: str(log) if k == "WORKBUDDY_SIGNIN_LOG" else d):
                sg.emit({"result": "NETWORK", "needs_attention": True, "skipped": True}, "silent")
            line = log.read_text(encoding="utf-8").strip().splitlines()[-1]
            payload = json.loads(line.split("] ", 1)[1])
            self.assertFalse(payload.get("needs_attention"))

    def test_auth_failure_keeps_attention_even_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "signin.log"
            with mock.patch.object(sg.os.environ, "get", side_effect=lambda k, d=None: str(log) if k == "WORKBUDDY_SIGNIN_LOG" else d):
                sg.emit({"result": "AUTH_REJECTED", "needs_attention": False, "skipped": True}, "silent")
            line = log.read_text(encoding="utf-8").strip().splitlines()[-1]
            payload = json.loads(line.split("] ", 1)[1])
            self.assertTrue(payload.get("needs_attention"))


if __name__ == "__main__":
    unittest.main()
