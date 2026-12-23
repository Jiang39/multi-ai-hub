"""2026-12-21 审查发现的 bug 回归测试。

覆盖：加密信封导入、字符串时间戳、国际号 domain 写入、
429 首次双计数、11140 换号在 service.chat 被识别。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import credential_import as ci
from core import device_pool as dp
from core import service as svc
from core import workbuddy_native as wn
import hub


class CredentialImportTests(unittest.TestCase):
    def test_encrypted_envelope_is_decrypted(self):
        """加密信封是 dict，不能被 str() 提前转成垃圾串。"""
        envelope = {"$wbEncrypted": 1, "envelope": "sealed"}
        item = {"uid": "u-12345678", "access_token": envelope}
        with patch.object(ci.device_pool, "install", return_value={"uid": "u-12345678"}) as inst, \
             patch("core.workbuddy_native._plain_token", return_value="plain-token") as dec:
            out = ci.import_accounts(item)
        self.assertTrue(out["ok"])
        dec.assert_called_once_with(envelope)
        self.assertEqual(inst.call_args.args[0]["accessToken"], "plain-token")

    def test_string_expiry_is_parsed(self):
        now = 1_700_000_000_000
        self.assertEqual(ci._as_ms("1735689600", now), 1735689600000)
        self.assertEqual(ci._as_ms("1735689600000", now), 1735689600000)
        self.assertEqual(ci._as_ms("not-a-number", now), now + 28 * 86400 * 1000)


class ServiceRateLimitTests(unittest.TestCase):
    def test_11140_switch_error_is_retryable(self):
        """chat_sync 的 11140 错误必须被识别为限流，才能触发换号。"""
        result = {"error": {"message": '账号受限已暂停，正在切换其他账号 {"retryAfter":14400}',
                            "type": "rate_limit_error", "status": 403,
                            "retryAfterSeconds": 14400}}
        limited, _ = svc.HubService._is_rate_limited(result)
        self.assertTrue(limited)

    def test_plain_400_is_not_retryable(self):
        result = {"error": {"message": "invalid request", "type": "invalid_request", "status": 400}}
        limited, _ = svc.HubService._is_rate_limited(result)
        self.assertFalse(limited)


class ProtocolConversionTests(unittest.TestCase):
    def test_openai_tool_calls_and_tool_results_survive(self):
        """OpenAI 的 assistant.tool_calls 与 role=tool 必须翻成 Anthropic blocks。"""
        msgs = [
            {"role": "user", "content": "天气?"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "call_1", "type": "function",
                             "function": {"name": "get_weather", "arguments": '{"city":"北京"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "晴 25℃"},
        ]
        system, out = wn._openai_messages_to_anthropic(msgs)
        self.assertEqual(system, "")
        self.assertEqual(out[0], {"role": "user", "content": "天气?"})
        self.assertEqual(out[1]["role"], "assistant")
        blocks = out[1]["content"]
        self.assertEqual(blocks[0]["type"], "tool_use")
        self.assertEqual(blocks[0]["id"], "call_1")
        self.assertEqual(blocks[0]["name"], "get_weather")
        self.assertEqual(blocks[0]["input"], {"city": "北京"})
        self.assertEqual(out[2], {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "call_1", "content": "晴 25℃"}]})

    def test_openai_image_url_is_converted(self):
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "看图"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]}]
        _, out = wn._openai_messages_to_anthropic(msgs)
        blocks = out[0]["content"]
        self.assertEqual(blocks[0], {"type": "text", "text": "看图"})
        self.assertEqual(blocks[1], {"type": "image", "source": {
            "type": "base64", "media_type": "image/png", "data": "AAAA"}})

    def test_tool_call_without_id_gets_stable_placeholder(self):
        """客户端省略 tool_call id 时不能生成空 id，否则 tool_result 配对失败。"""
        msgs = [
            {"role": "assistant", "content": None,
             "tool_calls": [{"type": "function",
                             "function": {"name": "search", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "toolu_0", "content": "结果"},
        ]
        _, out = wn._openai_messages_to_anthropic(msgs)
        self.assertEqual(out[0]["content"][0]["id"], "toolu_0")
        self.assertEqual(out[1]["content"][0]["tool_use_id"], "toolu_0")

    def test_header_reset_is_parsed(self):
        """响应头的限流重置时间优先于响应体文本。"""
        import time as _t
        # retry-after 相对秒
        got = wn.parse_header_reset({"retry-after": "30"})
        self.assertIsNotNone(got)
        self.assertLess(abs(got[0] - (int(_t.time() * 1000) + 30000)), 2000)
        # 绝对 Unix 秒
        fut = int(_t.time()) + 120
        got2 = wn.parse_header_reset({"anthropic-ratelimit-reset": str(fut)})
        self.assertIsNotNone(got2)
        self.assertLess(abs(got2[0] - fut * 1000), 2000)
        # 异常大值不采信
        self.assertIsNone(wn.parse_header_reset({"x-ratelimit-reset": "999999999999999"}))
        self.assertIsNone(wn.parse_header_reset({}))

    def test_tool_result_image_preserved(self):
        """role=tool 的 content 含 image_url 时，必须翻成 Anthropic 图片 block。"""
        msgs = [{"role": "tool", "tool_call_id": "call_img", "content": [
            {"type": "text", "text": "截图"},
            {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
        ]}]
        _, out = wn._openai_messages_to_anthropic(msgs)
        blocks = out[0]["content"][0]["content"]
        self.assertEqual(blocks[0], {"type": "text", "text": "截图"})
        self.assertEqual(blocks[1]["type"], "image")

    def test_openai_error_status_mapping(self):
        self.assertEqual(hub.openai_error_status({"error": {"type": "rate_limit_error"}}), 429)
        self.assertEqual(hub.openai_error_status({"error": {"type": "upstream_error"}}), 502)
        self.assertEqual(hub.openai_error_status({"error": {"type": "all_routes_unavailable"}}), 503)
        self.assertEqual(hub.openai_error_status({"error": {"type": "invalid_request"}}), 400)
        self.assertEqual(hub.openai_error_status({"error": {"type": "upstream_error", "status": 401}}), 502)
        self.assertEqual(hub.openai_error_status({"choices": []}), 200)

class GovernanceRetryTests(unittest.TestCase):
    def test_relative_and_absolute_retry_semantics(self):
        """retryAfter 是相对秒，reset_at 是绝对时间戳，都要返回相对毫秒。"""
        from core import governance as gv
        self.assertEqual(gv.parse_retry_ms('{"retryAfter":30}'), 30000)
        self.assertEqual(gv.parse_retry_ms('{"retry_after_ms":1500}'), 1500)
        self.assertEqual(gv.parse_retry_ms('{"retry_after":1735689600000}'), 1735689600000)
        now = int(__import__("time").time() * 1000)
        got = gv.parse_retry_ms('{"reset_at":%d}' % ((now + 60000) // 1000))
        self.assertIsNotNone(got)
        self.assertLess(abs(got - 60000), 2000)
        self.assertIsNone(gv.parse_retry_ms('no retry info'))


class ReviewFixTests(unittest.TestCase):
    def test_omitted_tool_call_id_aligned_after_ordinary_messages(self):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "tool_calls": [
                {"type": "function", "function": {"name": "get", "arguments": "{}"}}]},
            {"role": "tool", "content": "ok"},
        ]
        _, out = wn._openai_messages_to_anthropic(msgs)
        tu_id = out[1]["content"][0]["id"]
        tr_id = out[2]["content"][0]["tool_use_id"]
        self.assertEqual(tu_id, "toolu_0")
        self.assertEqual(tr_id, tu_id)

    def test_parse_header_reset_http_date(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        future = datetime.now(timezone.utc) + timedelta(seconds=120)
        got = wn.parse_header_reset({"retry-after": format_datetime(future, usegmt=True)})
        self.assertIsNotNone(got)
        self.assertGreater(got[0], wn.now_ms())
        self.assertLess(abs(got[0] - int(future.timestamp() * 1000)), 2000)

    def test_main_401_refresh_clears_stale_headers(self):
        from core import workbuddy_native as wn_mod
        cfg = {"upstream": {}}
        cred = wn_mod.Credential(uid="u1", uin="", nickname="", access_token="a",
                                 refresh_token=None, expires_at=None, refresh_expires_at=None,
                                 domain=None, enterprise_id=None)
        refreshed = wn_mod.Credential(uid="u1", uin="", nickname="", access_token="b",
                                      refresh_token=None, expires_at=None, refresh_expires_at=None,
                                      domain=None, enterprise_id=None)
        calls = []

        def fake_forward(cfg_, cur, token, body, headers_out=None):
            calls.append(token)
            if headers_out is not None:
                headers_out.clear()
                if token == "a":
                    headers_out["retry-after"] = "99999"
                else:
                    headers_out["retry-after"] = "30"
            return (401 if token == "a" else 429), "rate limited"

        with patch.object(wn_mod, "POOL") as pool, \
             patch.object(wn_mod, "forward_chat", side_effect=fake_forward), \
             patch.object(wn_mod, "parse_header_reset", side_effect=lambda h: (
                 (wn_mod.now_ms() + int(float(h["retry-after"]) * 1000), "x")
                 if "retry-after" in h else None)), \
             patch.object(wn_mod, "parse_rate_limit_reset", return_value=None), \
             patch.object(wn_mod, "MODEL_COOLDOWNS") as mc:
            pool.pick.return_value = cred
            pool.token_for.side_effect = lambda c: c.access_token
            pool.refresh.return_value = refreshed
            pool.mark_auth_rejected.return_value = None
            pool.note_rate_limit.return_value = 0
            pool.label.return_value = "u1"
            pool.cooldown_key.return_value = "u1"
            with patch.object(wn_mod, "build_upstream_body", return_value={}), \
                 patch.object(wn_mod, "_serve_success", return_value=(200, {}, True, {})):
                status, result, is_stream, meta = wn_mod.handle_messages(
                    {"model": "m", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(calls, ["a", "b"])
        self.assertEqual(status, 429)
        # 只应采信刷新后 429 的 30s，不沿用旧 401 的 99999s
        mc.mark.assert_called_once()
        until = mc.mark.call_args.args[2]
        self.assertLess(until - wn_mod.now_ms(), 60_000)

    def test_model_usage_cache_includes_ratelimit_signature(self):
        from core import workbuddy_data as wd
        wd._MODEL_USAGE_CACHE.clear()
        with patch.object(wd, "_gateway_log_signature", return_value=("g",)), \
             patch.object(wd, "_aliases_source_key", return_value=("a",)), \
             patch.object(wd, "_live_cooldown_signature", side_effect=[("r1",), ("r2",)]), \
             patch.object(wd, "_model_usage_uncached", return_value={"ok": True}) as unc:
            wd.model_usage()
            wd.model_usage()
            self.assertEqual(unc.call_count, 2)
        wd._MODEL_USAGE_CACHE.clear()

    def test_delete_account_model_cooldown_exact_owner(self):
        import json
        import os
        import tempfile
        from core.adapter import write_json
        from core import health_probe as hp
        from core import workbuddy_native as wn_mod
        uid = "a1b2c3d4-1111-2222-3333-444455556666"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            acct_dir = root / "signin-accounts"
            acct_dir.mkdir()
            with patch.dict(os.environ, {"WORKBUDDY_ACCOUNTS_DIR": str(acct_dir)}):
                reg = {"version": 1, "active": "acct", "accounts": [
                    {"name": "acct", "uid": uid, "credential": "acct.info"}]}
                write_json(acct_dir / "accounts.json", reg)
                write_json(acct_dir / "acct.info", {"account": {"uid": uid}, "auth": {}})
                pool_dir = root / "runtime" / "pool"
                pool_dir.mkdir(parents=True)
                write_json(pool_dir / f"pool-{uid[:8]}.info",
                           {"account": {"uid": uid, "uin": "1234"}, "auth": {}})
                rl = root / "ratelimit.json"
                write_json(rl, {"accounts": {}, "models": {
                    "1234|m": {"until": 1}, "123456|m": {"until": 2}}})
                with patch.object(wn_mod, "POOL_DIR", root / "runtime"), \
                     patch.object(wn_mod, "RL_FILE", rl), \
                     patch.object(wn_mod, "GW_CONFIG", root / "gw.json"), \
                     patch.object(svc, "DATA_DIR", root / "data"), \
                     patch.object(hp, "STATE_FILE", root / "data" / "hp.json"):
                    r = svc.delete_account(uid)
                self.assertTrue(r["ok"], r)
                left = json.loads(rl.read_text(encoding="utf-8"))["models"]
                self.assertNotIn("1234|m", left)
                self.assertIn("123456|m", left)

    def test_force_refresh_preserves_rt_state(self):
        import json
        import time
        from core import health_probe as hp
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "hp.json"
            st.write_text(json.dumps({
                "u1": {"state": "revoked", "checked_at": 1},
                "rt:u1": {"state": "auth_rejected", "kind": "gateway401", "checked_at": 1},
            }), encoding="utf-8")
            with patch.object(hp, "STATE_FILE", st), \
                 patch.object(hp, "_cache", {}), \
                 patch.object(hp, "probe_account", return_value={"state": "ok"}):
                hp.force_refresh({"u1": "token"})
            disk = json.loads(st.read_text(encoding="utf-8"))
            self.assertNotIn("u1", disk)
            self.assertEqual(disk["rt:u1"]["state"], "auth_rejected")


if __name__ == "__main__":
    unittest.main()
