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

    def test_summary_row_not_double_count_gift(self):
        """同一账号既有逐账号行、又有 ALL 汇总行含相同礼物时，礼物只算一次。"""
        stamp = self._today_stamp()
        lines = [
            (stamp, {"uid_hint": "abc12345…", "result": "ALREADY",
                     "report": "今日已签过（今日 +100）；领旅行礼物 +7 积分",
                     "account": "账号甲"}),
            (stamp, {"result": "ALL", "accounts": [
                {"uid": "abc12345-full", "account": "账号甲",
                 "report": "今日已签过（今日 +100）；领旅行礼物 +7 积分"}]}),
        ]
        aliases = {"abc12345": {"abc12345-full"}, "账号甲": {"abc12345-full"},
                   "abc12345-full": {"abc12345-full"}}
        with patch.object(wd, "_account_aliases", aliases, create=True):
            gains = self._run(lines)
        # 签到 100 + 礼物 7（汇总行不重复计 7），不是 100+14
        self.assertEqual(gains["today"], 107.0)

    def test_uid_hint_and_account_name_not_double_counted(self):
        """同一账号的 uid_hint("8位…") 行和 account(账号名) 行只算一次签到分。"""
        stamp = self._today_stamp()
        lines = [
            (stamp, {"uid_hint": "abc12345…", "result": "CLAIMED",
                     "report": "成功领取 100 积分"}),
            (stamp, {"account": "账号甲", "result": "CLAIMED",
                     "report": "成功领取 100 积分"}),
        ]
        aliases = {
            "abc12345": {"uid-full-1"},
            "账号甲": {"uid-full-1"},
        }
        with patch.object(wd, "_account_aliases", aliases, create=True):
            gains = self._run(lines)
        # 两行指向同一 uid，签到分当日只取一次 100，不是 200
        self.assertEqual(gains["today"], 100.0)

    def test_first_buddy_and_growth_field_counted(self):
        payload = {
            "accounts": [{
                "uid": "u2", "report": "成功领取 100 积分",
                "growth": "领首只 Buddy：+300 积分 +8 能量；领旅行礼物 +7 积分",
            }],
        }
        gains = self._run([(self._today_stamp(), payload)])
        # 签到 100 + 首只 Buddy 300 + 礼物 7 = 407（growth 字段也要解析）
        self.assertEqual(gains["today"], 407.0)

    def test_single_account_growth_field_counted(self):
        stamp = self._today_stamp()
        text = "[%s] %s" % (stamp, json.dumps({
            "uid_hint": "u3", "result": "GROWTH",
            "report": "", "growth": "领首只 Buddy：+300 积分 +8 能量",
        }, ensure_ascii=False))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "signin.log"
            p.write_text(text, encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", p):
                gains = wd.signin_gains()
        self.assertEqual(gains["today"], 300.0)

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

    def test_switch_429_pattern(self):
        """换号重试打的「限流(429)，换 X 重试」也是 429，必须识别。"""
        from core.workbuddy_data import SWITCH_429_RE
        lines = [
            "[2026-12-05T14:03:10.638Z]    四号 限流(429)，换 紫色卫衣派大星 重试",
            "[2026-12-05T17:14:49.704Z]    紫色卫衣派大星 限流(429)，换 星期五 重试",
        ]
        for line in lines:
            self.assertIsNotNone(SWITCH_429_RE.match(line), line)

    def test_switch_429_counted_in_model_matrix(self):
        """换号 429 不带模型名，须归到最近 → 请求的模型并计入 rate429。"""
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "pool" / "pool-a.info").write_text(json.dumps({
                "account": {"uid": "uid-a", "nickname": "A", "uin": ""},
                "auth": {"accessToken": "t"},
            }), encoding="utf-8")
            (root / "ratelimit.json").write_text("{}", encoding="utf-8")
            (root / "gateway.log").write_text("\n".join([
                "[2026-12-05T14:03:09.000Z] → 流式 model=hy4flash-free account=A",
                "[2026-12-05T14:03:10.638Z]    A 限流(429)，换 B 重试",
            ]), encoding="utf-8")
            with patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.object(wd, "RL_FILE", root / "ratelimit.json"), \
                 patch.object(wd, "ACCOUNTS_FILE", root / "none.json"):
                out = wd.model_usage()
        hy4 = next(m for m in out["modelStatus"] if m["model"] == "hy4flash-free")
        self.assertEqual(hy4["rate429"], 1)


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



class CollectConcurrentTests(unittest.TestCase):
    """collect() 有界并发查余额，且保持账号顺序稳定。"""

    def test_collect_is_concurrent_and_ordered(self):
        import time
        accounts = [
            {"uid": f"uid-{i}", "uin": "", "nickname": f"N{i}", "source": "", "token": "t"}
            for i in range(6)
        ]

        def fake_fetch(account):
            # 每个账号固定 0.1s：串行需 ~0.6s，4 路并发需 ~0.2s
            time.sleep(0.1)
            return {"ok": True, "uid": account["uid"], "remain": 1}

        with patch.object(wd, "load_accounts", return_value=accounts), \
             patch.object(wd, "signin_names", return_value={}), \
             patch.object(wd, "fetch_credits", side_effect=fake_fetch):
            t0 = time.time()
            rows = wd.collect()
            dt = time.time() - t0

        self.assertEqual([r["uidFull"] for r in rows], [a["uid"] for a in accounts])
        # 并发应明显快于串行（0.6s），留余量避免 CI 抖动误判
        self.assertLess(dt, 0.45, f"collect 未并发：{dt:.2f}s")


class BalanceCacheTests(unittest.TestCase):
    """credits_by_uid 缓存：空结果也要按 TTL 缓存，避免全失败时每次重查。"""

    def test_empty_result_is_cached(self):
        import time as _t
        with patch.object(wd, "collect", return_value=[]) as coll:
            # 重置缓存状态
            wd._BALANCE_CACHE, wd._BALANCE_AT, wd._BALANCE_FETCHING = {}, 0.0, False
            wd.credits_by_uid()
            wd.credits_by_uid()
            wd.credits_by_uid()
            self.assertEqual(coll.call_count, 1,
                             "余额全失败（空结果）也应缓存，不能每次 pick 都重查")
        # 复原，避免影响其它测试
        wd._BALANCE_CACHE, wd._BALANCE_AT, wd._BALANCE_FETCHING = {}, 0.0, False

    def test_network_io_not_under_lock(self):
        """持锁 collect 会阻塞并发 pick；这里验证 collect 执行时锁未被持有。"""
        import threading
        observed = {}

        def slow_collect():
            observed["locked_in_collect"] = wd._BALANCE_LOCK.locked()
            return []

        with patch.object(wd, "collect", side_effect=slow_collect):
            wd._BALANCE_CACHE, wd._BALANCE_AT, wd._BALANCE_FETCHING = {}, 0.0, False
            wd.credits_by_uid()
        self.assertFalse(observed.get("locked_in_collect"),
                         "collect() 网络 I/O 不应在 _BALANCE_LOCK 临界区内")
        wd._BALANCE_CACHE, wd._BALANCE_AT, wd._BALANCE_FETCHING = {}, 0.0, False


class PerAccountTodayTests(unittest.TestCase):
    """单账号卡片今日 +/-：签到分取一次、礼物累加、消耗按 credit 归账号。"""

    def setUp(self):
        # per_account_today 有 30s 缓存，每个测试用不同 fixture，必须重置；
        # _FLOW_AT 用 monotonic 计时，不重置会让下一个测试命中上一条 fixture 的缓存。
        wd._FLOW_CACHE, wd._FLOW_AT, wd._FLOW_FETCHING = {}, 0.0, False

    def test_income_checkin_once_and_gifts_accumulate(self):
        import json as _json
        from datetime import datetime as _dt, timedelta, timezone
        tz = timezone(timedelta(hours=8))
        stamp = _dt.now(tz).strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            f"[{stamp}] " + _json.dumps({"accounts": [
                {"account": "A", "result": "CLAIMED",
                 "report": "成功领取 100 积分（连续 1 天）；领旅行礼物 +10 积分"}]}),
            f"[{stamp}] " + _json.dumps({"accounts": [
                {"account": "A", "result": "ALREADY", "report": "今日已签过（今日 +100）"}]}),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "signin.log").write_text("\n".join(lines), encoding="utf-8")
            (root / "gateway.log").write_text("", encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", root / "signin.log"), \
                 patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.multiple(wd, ACCOUNTS_FILE=root / "none.json"):
                got = wd.per_account_today()
        # 签到分只取一次 100，礼物 +10 累加，不应因 ALREADY 轮重复计 100
        self.assertEqual(got["A"]["gained"], 110.0)

    def test_single_account_row_counted_in_per_account(self):
        """逐账号落盘/补签补录的单账号行（无 accounts 数组）也要计入卡片收益。"""
        import json as _json
        from datetime import datetime as _dt, timedelta, timezone
        tz = timezone(timedelta(hours=8))
        stamp = _dt.now(tz).strftime("%Y-%m-%d %H:%M:%S")
        lines = [
            f"[{stamp}] " + _json.dumps({"account": "补签号", "result": "CLAIMED",
                                          "report": "成功领取 100 积分（连续 3 天，累计 300 积分）",
                                          "credit": 100}),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "signin.log").write_text("\n".join(lines), encoding="utf-8")
            (root / "gateway.log").write_text("", encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", root / "signin.log"), \
                 patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.multiple(wd, ACCOUNTS_FILE=root / "none.json"):
                got = wd.per_account_today()
        self.assertEqual(got["补签号"]["gained"], 100.0)

    def test_first_buddy_in_growth_field_counted(self):
        import json as _json
        from datetime import datetime as _dt, timedelta, timezone
        tz = timezone(timedelta(hours=8))
        stamp = _dt.now(tz).strftime("%Y-%m-%d %H:%M:%S")
        lines = [f"[{stamp}] " + _json.dumps({"accounts": [
            {"account": "B", "result": "GROWTH", "report": "",
             "growth": "领首只 Buddy：+300 积分 +8 能量"}]})]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "signin.log").write_text("\n".join(lines), encoding="utf-8")
            (root / "gateway.log").write_text("", encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", root / "signin.log"), \
                 patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.multiple(wd, ACCOUNTS_FILE=root / "none.json"):
                got = wd.per_account_today()
        self.assertEqual(got["B"]["gained"], 300.0)

    def test_spend_attributed_by_credit_and_nickname_mapping(self):
        import json as _json
        from datetime import datetime as _dt, timezone
        # 网关日志时间戳是 UTC（带 Z），per_account_today 会 +8h 归日；fixture 必须用
        # UTC 时间，否则 UTC+8 的下午时间再加 8h 会落到次日，消耗被算到明天。
        stamp = _dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        lines = [
            f"[{stamp}] → 流式 model=deepseek account=wiki in=1 out=1 credit=0",
            f"[{stamp}] ← deepseek account=wiki in=1 out=1 credit=0.75 100ms",
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "gateway.log").write_text("\n".join(lines), encoding="utf-8")
            (root / "signin.log").write_text("", encoding="utf-8")
            # nickname=wiki -> uid=u1 -> 签到 label=新号
            (root / "pool" / "pool-u1.info").write_text(_json.dumps({
                "account": {"uid": "u1", "nickname": "wiki"}}), encoding="utf-8")
            (root / "signin-accounts").mkdir()
            (root / "signin-accounts" / "accounts.json").write_text(_json.dumps({
                "accounts": [{"uid": "u1", "name": "新号"}]}), encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", root / "signin.log"), \
                 patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.object(wd, "ACCOUNTS_FILE", root / "signin-accounts" / "accounts.json"):
                got = wd.per_account_today()
        self.assertEqual(got["新号"]["spent"], 0.75)

    def test_spend_uses_response_line_account_not_last_request(self):
        """并发交错时 ← 行自带 account，不能记到最近的 → 行账号上。"""
        import json as _json
        from datetime import datetime as _dt, timezone
        # 同上：网关日志按 UTC 记时，这里必须用 UTC 避免二次 +8h 跨日。
        stamp = _dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        lines = [
            f"[{stamp}] → 流式 model=m account=A in=1 out=1 credit=0",
            f"[{stamp}] → 流式 model=m account=B in=1 out=1 credit=0",
            # B 先返回，A 后返回：各自 ← 行带自己的 account=
            f"[{stamp}] ← m account=B in=1 out=1 credit=2.00 100ms",
            f"[{stamp}] ← m account=A in=1 out=1 credit=0.50 100ms",
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "gateway.log").write_text("\n".join(lines), encoding="utf-8")
            (root / "signin.log").write_text("", encoding="utf-8")
            with patch.object(wd, "SIGNIN_LOG", root / "signin.log"), \
                 patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.multiple(wd, ACCOUNTS_FILE=root / "none.json"):
                got = wd.per_account_today()
        self.assertEqual(got["A"]["spent"], 0.5, "A 的消耗应来自自己的 ← 行")
        self.assertEqual(got["B"]["spent"], 2.0, "B 的消耗应来自自己的 ← 行，不是最近的 →")


class PausedExclusionTests(unittest.TestCase):
    """汇总统计剔除暂停账号：日志 account= 用昵称/快照名，暂停名单存 uid 前缀。"""

    def test_usage_and_signin_exclude_by_alias(self):
        from datetime import datetime as _dt, timezone
        stamp = _dt.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        local_stamp = _dt.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool").mkdir()
            (root / "gateway.log").write_text("\n".join([
                f"[{stamp}] ← m account=PBnick in=1 out=1 credit=5.00 100ms",
                f"[{stamp}] ← m account=live in=1 out=1 credit=2.00 100ms",
            ]), encoding="utf-8")
            (root / "signin.log").write_text("\n".join([
                f"[{local_stamp}] " + json.dumps({"accounts": [
                    {"uid": "paused-full-uid", "account": "PBnick",
                     "report": "成功领取 100 积分"}]}),
                f"[{local_stamp}] " + json.dumps({"accounts": [
                    {"uid": "live-full-uid", "account": "live",
                     "report": "成功领取 100 积分"}]}),
            ]), encoding="utf-8")
            (root / "pool" / "pool-paused.info").write_text(json.dumps({
                "account": {"uid": "paused-full-uid", "nickname": "PBnick", "uin": ""},
                "auth": {"accessToken": "t"},
            }), encoding="utf-8")
            (root / "signin-accounts.json").write_text(json.dumps({"accounts": [
                {"uid": "paused-full-uid", "name": "PBnick"},
                {"uid": "live-full-uid", "name": "live"},
            ]}), encoding="utf-8")
            with patch.object(wd, "POOL_DIR", root), \
                 patch.object(wd, "POOL_FILES_DIR", root / "pool"), \
                 patch.object(wd, "ACCOUNTS_FILE", root / "signin-accounts.json"), \
                 patch.object(wd, "SIGNIN_LOG", root / "signin.log"):
                usage = wd.usage_stats(exclude=["paused-f"])
                gains = wd.signin_gains(exclude=["paused-f"])
        self.assertEqual(usage["today"], 2.0)
        self.assertEqual(gains["today"], 100.0)

    def test_service_jsonl_excludes_paused_by_nickname_label(self):
        """service 合并的 data/signin.jsonl：暂停名单是 uid，日志 label 是昵称也要剔除。"""
        from core import service as svcmod
        svc = svcmod.HubService({})
        today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        lines = [
            {"at": f"{today}T10:00:00+08:00", "status": "CLAIMED", "gained": 100,
             "uid": "paused-full-uid", "label": "PBnick"},
            {"at": f"{today}T10:01:00+08:00", "status": "CLAIMED", "gained": 100,
             "uid": "live-full-uid", "label": "live"},
        ]
        saved_aliases, saved_key = wd._account_aliases, wd._ALIASES_KEY
        try:
            with patch.object(svcmod, "paused_accounts", return_value=["paused-f"]), \
                 patch.object(wd, "signin_names", return_value={
                     "paused-full-uid": "PBnick", "live-full-uid": "live"}), \
                 patch.object(wd, "ACCOUNTS_FILE", Path("nonexistent-accounts.json")), \
                 patch.object(wd, "SIGNIN_LOG", Path("nonexistent-signin.log")), \
                 patch.object(svc, "_read_signin_log", return_value=lines):
                # 强制重建映射；_excluded_accounts 内部也会按需重建（签名缓存保证一致）
                wd._ALIASES_KEY = None
                wd._load_account_aliases()
                got = svc.today_gains()
        finally:
            wd._account_aliases, wd._ALIASES_KEY = saved_aliases, saved_key
        self.assertEqual(got["today"], 100.0)


class StatsCacheTests(unittest.TestCase):
    def test_signin_gains_cache_reused_when_source_unchanged(self):
        """同一日志/别名签名下第二次调用必须命中缓存，不再重解析。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "signin.log"
            p.write_text("[]\n", encoding="utf-8")
            wd._GAINS_CACHE.clear()
            with patch.object(wd, "SIGNIN_LOG", p):
                with patch.object(wd, "_signin_gains_uncached", wraps=wd._signin_gains_uncached) as unc:
                    wd.signin_gains()
                    wd.signin_gains()
                    self.assertEqual(unc.call_count, 1)
            wd._GAINS_CACHE.clear()

    def test_signin_gains_cache_expires_on_day_change(self):
        """跨天且日志未变时缓存必须失效，否则今日收益会一直显示昨天的值。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "signin.log"
            p.write_text("[]\n", encoding="utf-8")
            wd._GAINS_CACHE.clear()
            day = {"now": datetime(2026, 12, 21, 12, 0, 0)}

            class FakeDatetime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return day["now"]

            with patch.object(wd, "SIGNIN_LOG", p), \
                 patch.object(wd, "_aliases_source_key", return_value=("fixed",)), \
                 patch.object(wd, "datetime", FakeDatetime), \
                 patch.object(wd, "_signin_gains_uncached", wraps=wd._signin_gains_uncached) as unc:
                wd.signin_gains()
                wd.signin_gains()
                self.assertEqual(unc.call_count, 1)  # 同一天命中缓存
                # 跨天（日志签名、别名签名均不变）：缓存必须失效
                day["now"] = datetime(2026, 12, 22, 12, 0, 0)
                wd.signin_gains()
                self.assertEqual(unc.call_count, 2)
            wd._GAINS_CACHE.clear()

    def test_model_usage_cache_reused_when_source_unchanged(self):
        wd._MODEL_USAGE_CACHE.clear()
        # 网关在实时写日志，签名每次都变；固定签名才能验证缓存命中逻辑。
        fixed_sig = ((100, 1000), (200, 2000), (300, 3000))
        with patch.object(wd, "_gateway_log_signature", return_value=fixed_sig), \
             patch.object(wd, "_aliases_source_key", return_value=("fixed",)), \
             patch.object(wd, "_model_usage_uncached", wraps=wd._model_usage_uncached) as unc:
            wd.model_usage()
            wd.model_usage()
            self.assertEqual(unc.call_count, 1)
        wd._MODEL_USAGE_CACHE.clear()

    def test_canon_is_case_insensitive(self):
        """日志 uid 大小写与别名表不一致时也必须归一到同一账号。"""
        saved_aliases, saved_key = wd._account_aliases, wd._ALIASES_KEY
        try:
            # 真实 _load_account_aliases 同时登记完整 uid 与 8 位前缀，均为小写
            wd._account_aliases = {"abcd1234efgh": {"uid-full"}, "abcd1234": {"uid-full"}}
            forced_key = ("forced",)
            wd._ALIASES_KEY = forced_key
            alias_key_patch = patch.object(wd, "_aliases_source_key", return_value=forced_key)
            alias_key_patch.start()
            # 通过 signin_gains 的 _canon 间接验证：两条不同大小写的 uid 只算一次签到。
            # 日期必须动态取当天，否则跨天后 today 恒为 0（test_stats 其它用例同理）。
            today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            text = "\n".join([
                f"[{today} 10:00:00] " + json.dumps({"result": "single", "uid_hint": "abcd1234…",
                                                        "report": "成功领取 100 积分"}, ensure_ascii=False),
                f"[{today} 10:01:00] " + json.dumps({"result": "single", "account": "ABCD1234EFGH",
                                                        "report": "成功领取 100 积分"}, ensure_ascii=False),
            ])
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "signin.log"
                p.write_text(text, encoding="utf-8")
                wd._GAINS_CACHE.clear()
                with patch.object(wd, "SIGNIN_LOG", p):
                    gains = wd.signin_gains()
            # 同一账号签到分只算一次 => 100，不是 200
            self.assertEqual(gains["today"], 100.0)
            wd._GAINS_CACHE.clear()
            alias_key_patch.stop()
        finally:
            wd._account_aliases, wd._ALIASES_KEY = saved_aliases, saved_key


if __name__ == "__main__":
    unittest.main()
