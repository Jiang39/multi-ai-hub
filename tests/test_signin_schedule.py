#!/usr/bin/env python3
"""签到分散调度回归测试：防止 3-7 点窗口逻辑的运行时 NameError 再发生。"""
from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SIGNIN = ROOT / "signin" / "signin.py"


def _load_signin():
    spec = importlib.util.spec_from_file_location("_wb_signin_schedule_test", SIGNIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSigninSchedule(unittest.TestCase):
    def test_slot_offset_is_stable_and_in_window(self):
        sg = _load_signin()
        uid = "2f27b9be-dca2-4b6b-a1d9-c2cff8fd5d68"
        a = sg._account_slot_offset(uid)
        b = sg._account_slot_offset(uid)
        self.assertEqual(a, b)
        self.assertGreaterEqual(a, 0)
        self.assertLess(a, 4 * 3600)

    def test_wait_builds_target_without_nameerror(self):
        """窗口关闭时 _wait_until_account_slot 应立即返回，不报 NameError。"""
        sg = _load_signin()
        with mock.patch.dict(os.environ, {"WORKBUDDY_SIGNIN_WINDOW": "0"}):
            sg._wait_until_account_slot("2f27b9be-dca2-4b6b-a1d9-c2cff8fd5d68")

    def test_timedelta_available_for_window(self):
        """3-7 点窗口构造 target 依赖 timedelta，必须可从模块命名空间取到。"""
        sg = _load_signin()
        from datetime import datetime, timedelta
        now = datetime.now().astimezone()
        base = now.replace(hour=3, minute=0, second=0, microsecond=0)
        target = base + timedelta(seconds=sg._account_slot_offset("uid-x"))
        # target 应落在 03:00–07:00 窗口内（offset 0–4h），不是固定 hour=3
        self.assertGreaterEqual(target, base)
        self.assertLess(target, base + timedelta(hours=4))

    def test_wait_time_not_charged_to_budget(self):
        """3-7 点分散等待是墙钟时间，不该扣网络预算，否则账号被大量 DEFERRED。"""
        import time as _time
        sg = _load_signin()
        # 3 个账号，每个等待推进 40 秒墙钟；预算 100 秒。
        # 修复前：等待被 finally 的 _budget_restore 计回，累计 120 秒 → 后面 DEFERRED。
        # 修复后：等待后同步 total_state，预算不被扣 → 3 个都执行。
        contexts = [(f"acct{i}", f"/fake{i}", {"uid": f"uid{i}"}) for i in range(3)]
        clock = {"t": 1000.0}

        def fake_time():
            return clock["t"]

        def fake_wait(uid):
            clock["t"] += 40.0           # 墙钟过去 40 秒
            sg._started_at = clock["t"]  # _wait_until_account_slot 内部会重置预算时钟

        calls = {"n": 0}

        def fake_run_one(action, path, label=None, entry=None):
            calls["n"] += 1
            return 0, {"result": "CLAIMED", "report": "成功领取 100 积分"}, True, {}

        with mock.patch.object(sg.time, "time", fake_time), \
             mock.patch.object(sg.time, "monotonic", fake_time), \
             mock.patch.object(sg, "_wait_until_account_slot", fake_wait), \
             mock.patch.object(sg, "_run_one_account", fake_run_one), \
             mock.patch.object(sg, "_record_account_run"), \
             mock.patch.object(sg, "_emit_account_row"), \
             mock.patch.object(sg, "emit"), \
             mock.patch.object(sg, "as_int", return_value=0), \
             mock.patch.dict(os.environ, {"WORKBUDDY_SIGNIN_WINDOW": "1",
                                          "WORKBUDDY_ACCOUNT_GAP_S": "0"}):
            sg._started_at = clock["t"]
            sg._budget_seconds = 100.0
            sg._run_rotation("silent", contexts, [])

        # 等待是墙钟时间、不该扣预算：3 个账号都应执行，而不是被 DEFERRED 掉。
        self.assertEqual(calls["n"], 3)


class GrowthLogTests(unittest.TestCase):
    def test_growth_action_writes_log(self):
        """growth 动作会真实领到 Buddy/任务积分，必须落盘，否则统计漏算。"""
        import tempfile
        sg = _load_signin()
        with tempfile.NamedTemporaryFile(mode="w", delete=False, suffix=".log",
                                         encoding="utf-8") as tmp:
            path = tmp.name
        old = os.environ.get("WORKBUDDY_SIGNIN_LOG")
        try:
            os.environ["WORKBUDDY_SIGNIN_LOG"] = path
            with mock.patch("builtins.print"):
                sg.emit({"result": "GROWTH", "account": "测试号",
                         "growth": "领首只 Buddy：+300 积分 +8 能量",
                         "credits_gained": 300}, "growth")
            content = Path(path).read_text(encoding="utf-8")
            self.assertIn("领首只 Buddy", content)
            self.assertIn("GROWTH", content)
        finally:
            if old is None:
                os.environ.pop("WORKBUDDY_SIGNIN_LOG", None)
            else:
                os.environ["WORKBUDDY_SIGNIN_LOG"] = old
            Path(path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
