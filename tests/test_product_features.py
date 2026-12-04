"""新增产品化功能的单元测试：平台熔断 / 配置热加载 / 原子写备份恢复 / metrics 文本。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.adapter import read_json, write_json  # noqa: E402
from core import auto_route as ar  # noqa: E402
from core.governance import Governance  # noqa: E402


class CircuitBreakerTests(unittest.TestCase):
    def test_consecutive_failures_disable_then_success_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            gov = Governance(Path(td) / "cool.json")
            p = "demo"
            self.assertFalse(gov.is_platform_down(p))
            for _ in range(3):
                gov.note_platform_failure(p, "timeout", threshold=3, disable_ms=60_000)
            self.assertTrue(gov.is_platform_down(p))
            self.assertGreater(gov.platform_disabled_until(p), 0)
            gov.note_platform_success(p)
            self.assertFalse(gov.is_platform_down(p))

    def test_snapshot_exposes_platform_state(self):
        with tempfile.TemporaryDirectory() as td:
            gov = Governance(Path(td) / "cool.json")
            gov.note_platform_failure("p", "500", threshold=1, disable_ms=60_000)
            snap = gov.snapshot()
            self.assertIn("p", snap["platforms"])
            self.assertTrue(snap["platforms"]["p"]["disabled"])


class ConfigReloadTests(unittest.TestCase):
    def test_reload_reflects_capability_changes(self):
        cfg = ROOT / "config" / "auto-route.json"
        bak = cfg.read_text(encoding="utf-8") if cfg.exists() else None
        try:
            cfg.write_text(json.dumps({"toolCapable": ["workbuddy"],
                                       "plainCapable": ["workbuddy"],
                                       "streamMode": "native"}), encoding="utf-8")
            snap = ar.reload_config()
            self.assertEqual(sorted(snap.tool_capable), ["workbuddy"])
            self.assertEqual(snap.stream_mode, "native")
            self.assertEqual(ar.filter_routes([("workbuddy", "a"), ("workbuddy", "b")],
                                              "tools", None), [("workbuddy", "a"), ("workbuddy", "b")])
            self.assertEqual(ar.config_snapshot()["plainCapable"], ["workbuddy"])
            # 熔断排除即使在 logged 回退时也不能被绕过
            self.assertEqual(ar.filter_routes([("workbuddy", "a"), ("workbuddy", "b")],
                                              "tools", {"workbuddy"},
                                              exclude={"workbuddy"}), [])
        finally:
            if bak is None:
                cfg.unlink(missing_ok=True)
            else:
                cfg.write_text(bak, encoding="utf-8")
            ar.reload_config()


class BackupRecoveryTests(unittest.TestCase):
    def test_corrupt_main_falls_back_to_bak(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "state.json"
            write_json(f, {"v": 1}, backup=True)
            write_json(f, {"v": 2}, backup=True)
            f.write_text("{broken", encoding="utf-8")
            self.assertEqual(read_json(f, {}), {"v": 1})




class ReasoningSeparationTests(unittest.TestCase):
    def test_anthropic_thinking_block_and_sse(self):
        import hub
        result = {"choices": [{"message": {"content": "答案",
                   "reasoning_content": "English reasoning"}}], "usage": {}}
        amsg = hub._openai_to_anthropic(result, "m")
        types = [b["type"] for b in amsg["content"]]
        self.assertEqual(types, ["thinking", "text"])
        self.assertEqual(amsg["content"][0]["thinking"], "English reasoning")
        self.assertNotIn("signature", amsg["content"][0])
        self.assertNotIn("English reasoning", amsg["content"][1]["text"])
        events = hub.anthropic_message_to_sse(amsg)
        joined = "".join(events)
        self.assertIn("thinking_delta", joined)
        self.assertIn("text_delta", joined)
        self.assertNotIn("signature_delta", joined)


class CorruptStateTests(unittest.TestCase):
    def test_health_snapshot_survives_corrupt_disabled_until(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "cool.json"
            write_json(f, {"accounts": {}, "models": {}, "platforms": {},
                           "health": {"h1": {"disabledUntil": "bogus"}}})
            snap = Governance(f).snapshot()
            self.assertFalse(snap["health"]["h1"]["disabled"])

    def test_platform_failure_survives_corrupt_counts(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "cool.json"
            write_json(f, {"accounts": {}, "models": {},
                           "platforms": {"platform:p": {"fails": "bogus", "disabledUntil": "bogus"}},
                           "health": {}})
            gov = Governance(f)
            gov.note_platform_failure("p", "err", threshold=2)
            self.assertEqual(gov.snapshot()["platforms"]["p"]["fails"], 1)


class MetricsStateTests(unittest.TestCase):
    def test_enabled_persisted_and_counters_monotonic(self):
        state = ar.METRICS_STATE_FILE
        log = ar.LOG_FILE
        bak = state.read_bytes() if state.exists() else None
        with tempfile.TemporaryDirectory() as td:
            ar.LOG_FILE = Path(td) / "route-log.jsonl"  # 不污染真实 route-log
            try:
                ar._COUNTERS.clear()
                ar.reload_config()
                snap = ar.counters_snapshot()
                self.assertIn("enabled", snap)
                expected = ar.current_config().enabled
                self.assertEqual(bool(snap["enabled"]), bool(expected))
                ar.route_log(endpoint="t", session_hash="s", platform="p", model="m",
                             reason="r", ok=True)
                self.assertEqual(ar.counters_snapshot()["counters"]["p"]["calls"], 1)
            finally:
                ar.LOG_FILE = log
                if bak is None:
                    state.unlink(missing_ok=True)
                else:
                    state.write_bytes(bak)
                ar._COUNTERS.clear()


class ReloadDedupTests(unittest.TestCase):
    def test_unchanged_config_does_not_rewrite_state(self):
        """配置没变时 reload_config 不应重写状态文件（finding 4 回归）。"""
        state = ar.METRICS_STATE_FILE
        bak = state.read_bytes() if state.exists() else None
        try:
            ar.reload_config()  # 确保有状态
            before = state.stat().st_mtime_ns if state.exists() else 0
            ar.reload_config()
            after = state.stat().st_mtime_ns if state.exists() else 0
            self.assertEqual(before, after)
        finally:
            if bak is None:
                state.unlink(missing_ok=True)
            else:
                state.write_bytes(bak)


class ReasoningAnswerTests(unittest.TestCase):
    def test_thinking_only_counts_as_answer(self):
        """纯思考回复不应被判空内容（finding 5 回归）。"""
        import hub
        msg = {"content": [{"type": "thinking", "thinking": "let me think"}]}
        self.assertTrue(hub._has_answer_content(msg))
        self.assertFalse(hub._has_answer_content({"content": []}))


class MetricsEndpointTests(unittest.TestCase):
    def test_metrics_text_has_route_and_circuit_families(self):
        # 直接验证指标构造的数据源，避免启动真实 HTTP 服务。
        st = ar.route_stats(limit=1)
        self.assertIn("platforms", st)
        snap = Governance().snapshot()
        self.assertIn("platforms", snap)
        self.assertIn("__loaded", ar.config_snapshot())


class StreamIntegrityTests(unittest.TestCase):
    def test_unsupported_platform_skipped_in_full_checkin(self):
        """全量定时签到不为无签到能力的账号写噪音日志。"""
        from core.service import HubService
        from core.adapter import load_registry
        from core.models import SigninResult
        svc = HubService(load_registry())

        class FakeAdapter:
            def discover_accounts(self):
                class A:
                    uid = 'u1'
                    label = '测试'
                return [A()]

            def checkin(self, acct):
                return SigninResult(ok=False, status='UNSUPPORTED', gained=0, message='自动发放')

        svc.adapters['fake'] = FakeAdapter()
        with unittest.mock.patch.object(svc, '_append_signin_log') as log:
            res = svc.run_checkin(None)
            self.assertFalse([x for x in res if x['platform'] == 'fake'])
            self.assertFalse([c.args[0] for c in log.call_args_list
                              if c.args[0]['platform'] == 'fake'])
        with unittest.mock.patch.object(svc, '_append_signin_log') as log:
            res = svc.run_checkin('fake')
            self.assertEqual(len(res), 1)
            self.assertEqual(log.call_count, 1)


class FinishReasonTests(unittest.TestCase):
    def test_usage_exposes_token_coverage(self):
        """usage 必须带全平台 token 口径，消除非 WB 平台统计盲区。"""
        from core.service import HubService
        from core.adapter import load_registry
        svc = HubService(load_registry())
        u = svc.usage()
        self.assertIn("token_today", u)
        self.assertIn("calls", u["token_today"])
        self.assertIn("in", u["token_today"])
        self.assertIn("out", u["token_today"])
        self.assertIn("credit", u["note"])
