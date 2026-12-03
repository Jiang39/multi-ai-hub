"""统计口径回归测试：不联网、不读真实凭据，用固定 fixture 验证解析逻辑。"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from core import workbuddy_data as wd


class SigninGainsTests(unittest.TestCase):
    @staticmethod
    def _today_stamp() -> str:
        # signin_gains() 的 today 按运行时当天(UTC+8)归日，fixture 必须动态取当天，
        # 否则跨天后固定日期会落到 last7、today 恒为 0，测试假失败。
        tz = timezone(timedelta(hours=8))
        return datetime.now(tz).strftime("%Y-%m-%d 10:00:00")

    def _run(self, lines: list[tuple[str, dict]]) -> dict:
        text = "\n".join(
            f"[{stamp}] " + json.dumps(payload, ensure_ascii=False)
            for stamp, payload in lines
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "signin.log"
            p.write_text(text, encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", p):
                return wd.signin_gains()

    def test_single_account_gifts_and_redeem(self):
        payload = {
            "result": "ALL",
            "accounts": [{
                "uid": "u1",
                "report": "成功领取 100 积分；领旅行礼物 +15 积分；"
                          "领任务奖「看广告」+credit50+energy5；"
                          "连登兑换「进阶」（+50 积分）；今日 +100",
            }],
        }
        gains = self._run([(self._today_stamp(), payload)])
        # 签到分 100（取一次）+ 礼物 15 + 任务 50 + 连登 50；今日+100 不重复加
        self.assertEqual(gains["today"], 215.0)

    def test_multi_account_already_not_double_counted(self):
        payload = {
            "result": "ALL",
            "accounts": [
                {"uid": "u1", "report": "今日 +100，今日 +100；领旅行礼物 +15"},
                {"uid": "u2", "report": "成功领取 200 积分"},
            ],
        }
        gains = self._run([(self._today_stamp(), payload)])
        # u1: 100 + 15，u2: 200
        self.assertEqual(gains["today"], 315.0)


class Fail429PatternTests(unittest.TestCase):
    def test_arrow_and_plain_formats(self):
        from core.workbuddy_data import FAIL_429_RE
        samples = [
            "[2026-11-24T07:39:03.750Z] ← deepseek-v4.1-flash 失败 HTTP 429",
            "[2026-11-22T12:57:06.935Z]    deepseek-v4.1-flash 失败 HTTP 429，放弃",
            "[2026-11-21T16:10:25.225Z]    hy4flash-free 失败 HTTP 429",
        ]
        for line in samples:
            m = FAIL_429_RE.match(line)
            self.assertIsNotNone(m, line)
            self.assertIn(m.group(2), ("deepseek-v4.1-flash", "hy4flash-free"))


class ModelMatrixUidFallbackTests(unittest.TestCase):
    """设备授权新号没有 uin 时，限流矩阵必须用 uid 兜底展示。"""

    def test_pool_account_without_uin_appears(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "pool" / "pool-abc12345.info").write_text(json.dumps({
                "account": {"uid": "abc12345-full-uid", "nickname": "新号A", "uin": ""},
                "auth": {"accessToken": "t"},
            }), encoding="utf-8")
            (root / "ratelimit.json").write_text("{}", encoding="utf-8")
            (root / "gateway.log").write_text("", encoding="utf-8")
            with patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.object(wd, "RL_FILE", root / "ratelimit.json"), \
                 patch.object(wd, "ACCOUNTS_FILE", root / "none.json"):
                out = wd.model_usage()
        accounts = {c["account"] for c in out["modelStatus"][0]["cells"]}
        self.assertIn("abc12345-full-uid", accounts)


class RouteLogUsageKeysTests(unittest.TestCase):
    """route_log 必须同时认适配器与原生层的 usage 键名，否则 WB 的 in/out 恒为空。"""

    def test_both_key_styles_recorded(self):
        from core import auto_route as ar
        saved = ar.LOG_FILE
        with tempfile.TemporaryDirectory() as td:
            try:
                for usage, want in (
                    ({"prompt": 100, "completion": 20, "credit": 0.5}, (100, 20, 0.5)),
                    ({"prompt_tokens": 200, "completion_tokens": 30, "credit": 1.0}, (200, 30, 1.0)),
                ):
                    ar.LOG_FILE = Path(td) / "r.jsonl"
                    ar.LOG_FILE.unlink(missing_ok=True)
                    ar.route_log(endpoint="anthropic", session_hash="s", platform="p",
                                 model="m", reason="r", ok=True, usage=usage)
                    rec = json.loads(ar.LOG_FILE.read_text(encoding="utf-8").strip())
                    self.assertEqual((rec.get("in"), rec.get("out"), rec.get("credit")), want)
                    ar.LOG_FILE.unlink()
            finally:
                ar.LOG_FILE = saved


class AccountCooldownVisibleTests(unittest.TestCase):
    """账号级冷却必须出现在面板矩阵里，否则会显示成「正常」而网关实际不可用。"""

    def test_account_level_cooldown_marks_cell_limited(self):
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        until = now_ms + 3600_000
        local = "12-03 13:40:37"
        pool = {  # uin -> uid，模拟两个账号
            "330138653144": "80b4253f-6725-4f2d-b694-6c266d43f99a",
            "330144167175": "8dffbbf3-fec2-4fa3-b504-670473bfeff0",
        }
        rl = {
            # 只有账号级冷却，models 段里没有这一条（401 失效 / 单独写 accounts 的路径）
            "accounts": {
                "330144167175": {"until": until, "local": local,
                                 "uid": pool["330144167175"]},
            },
            "models": {
                f"330138653144|hy4flash-free": {"until": until, "local": local},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            for uin, uid in pool.items():
                (root / "pool" / f"pool-{uid[:8]}.info").write_text(json.dumps({
                    "account": {"uid": uid, "uin": uin, "nickname": ""},
                    "auth": {"accessToken": "t"},
                }), encoding="utf-8")
            (root / "ratelimit.json").write_text(json.dumps(rl), encoding="utf-8")
            (root / "gateway.log").write_text("", encoding="utf-8")
            with patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.object(wd, "RL_FILE", root / "ratelimit.json"):
                out = wd.model_usage()

        cell = next(c for c in out["modelStatus"]
                    if c["model"] == "hy4flash-free")["cells"]
        by_acct = {c["account"]: c for c in cell}
        self.assertEqual(by_acct["330144167175"]["state"], "limited")
        self.assertEqual(by_acct["330144167175"]["recovery"], local)
        self.assertEqual(by_acct["330144167175"]["reason"], "account")
        # models 段那条照旧生效，并标明来源是模型级
        self.assertEqual(by_acct["330138653144"]["state"], "limited")
        self.assertEqual(by_acct["330138653144"]["reason"], "model")


class MoneyPrecisionTests(unittest.TestCase):
    """金额统一量化到 2 位小数，消除 float 累加尾数。"""

    def test_money_quantizes_and_handles_invalid(self):
        from core.models import money
        # money 是「累加终点」量化，输入 float 尾数在出口被清掉
        self.assertEqual(money(0.1 + 0.2), 0.3)
        self.assertEqual(money("1654.65000133"), 1654.65)
        self.assertEqual(money(None), 0.0)
        self.assertEqual(money(""), 0.0)
        self.assertEqual(money("bad"), 0.0)
        self.assertEqual(money(float("nan")), 0.0)  # NaN 不能污染累加
        self.assertEqual(money("NaN"), 0.0)
        self.assertEqual(money(float("inf")), 0.0)
        self.assertEqual(money(1.005), 1.01)  # ROUND_HALF_UP

    def test_signin_gains_no_float_tail(self):
        from decimal import Decimal
        from core.models import money
        # 模拟 signin_gains 内多账号 0.1 + 0.2 的累加口径
        acc = Decimal(0)
        for v in ("0.1", "0.2"):
            acc += Decimal(v)
        self.assertEqual(money(acc), 0.3)

    def test_usage_merge_no_float_tail(self):
        from decimal import Decimal
        from core.models import money
        merged = Decimal(0)
        for v in (0.1, 0.2, 1654.35000133):
            merged += Decimal(str(v))
        self.assertEqual(money(merged), 1654.65)

    def test_xhx_by_day_precision(self):
        """xiaohuanxiong_usage 按日汇总不得留下浮点尾数。"""
        import core.protocols as protocols
        fake_rows = [
            {"points": -0.1, "created_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d 10:00:00")},
            {"points": -0.2, "created_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d 11:00:00")},
        ]
        with patch.object(protocols.pm, "xhx_session", return_value={"token": "t"}), \
             patch.object(protocols, "_request", return_value=(200, json.dumps({"data": {"items": fake_rows}}))), \
             patch.dict(protocols._XHX_USAGE_CACHE, {"at": 0, "data": None}):
            out = protocols.xiaohuanxiong_usage()
        self.assertTrue(out["ok"])
        day = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        self.assertEqual(out["by_day"][day], 0.3)


if __name__ == "__main__":
    unittest.main()
