"""登录态失效/限流/11140 风控时的账号切换回归测试（不联网，全部 mock）。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import workbuddy_native as wn  # noqa: E402


def _cred(uid: str) -> wn.Credential:
    return wn.Credential(uid=uid, uin=uid, nickname=uid, access_token="t-" + uid,
                         refresh_token="r-" + uid, expires_at=None,
                         refresh_expires_at=None, domain=None, enterprise_id=None)


class AuthFailOverTests(unittest.TestCase):
    def setUp(self):
        # 11140 命中会写 pausedAccounts 配置；测试里 mock 掉，避免改动真实配置。
        self._pause_patch = mock.patch.object(wn, "pause_account_on_restriction", return_value=True)
        self._pause_mock = self._pause_patch.start()
        self.addCleanup(self._pause_patch.stop)

    def test_401_switches_to_healthy_account(self):
        bad, good = _cred("bad"), _cred("good")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "authFailureCooldownMs": 300_000}
        # 初始选 bad；bad 的第一/二次请求（含刷新重试）都 401；换到 good 后 200。
        calls = {"n": 0}

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            calls["n"] += 1
            if cred.uid == "bad":
                return 401, "unauthorized"
            return 200, "ok-sse"

        pool = mock.MagicMock()
        pool.credentials = [bad, good]
        pool.pick.side_effect = lambda preferred, key, model=None: bad if calls["n"] < 3 else good
        pool.token_for.side_effect = lambda c: c.access_token
        pool.label.side_effect = lambda c: c.nickname
        pool.refresh.return_value = None  # 刷新失败，触发换号

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, payload, is_stream, meta = wn.handle_messages(req)

        self.assertEqual(status, 200)
        self.assertEqual(payload, "ok-sse")
        self.assertEqual(meta["account"], "good")
        # bad 被打了冷却（401 分支），good 最终成功
        pool.mark_limited.assert_called()
        self.assertIn(("bad",), [c.args for c in pool.mark_limited.call_args_list])

    def test_401_all_accounts_expired_returns_401(self):
        bad = _cred("bad")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "authFailureCooldownMs": 300_000}
        pool = mock.MagicMock()
        pool.credentials = [bad]
        pool.pick.return_value = bad
        pool.token_for.side_effect = lambda c: c.access_token
        pool.label.side_effect = lambda c: c.nickname
        pool.refresh.return_value = None

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", return_value=(401, "unauthorized")), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, payload, _, _ = wn.handle_messages(req)

        self.assertEqual(status, 401)
        self.assertIn("所有账号登录态均已失效", payload["error"]["message"])


    def test_429_retries_next_account_when_pick_is_fail_open(self):
        """全部账号冷却时 POOL.pick 是 fail-open，仍要按顺序试完其它账号。

        否则第一轮换号就会拿到同一个冷却账号并 break，只试 1 个就报「全部限流」。
        """
        a, b, c = _cred("a"), _cred("b"), _cred("c")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "retryOnRateLimit": True, "rateLimitCooldownMs": 60_000,
               "authFailureCooldownMs": 300_000}
        seen: list[str] = []

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            seen.append(cred.uid)
            if cred.uid == "c":
                return 200, "ok-sse"
            return 429, "限流，2026-12-03 12:00:00 UTC+8 恢复"

        pool = mock.MagicMock()
        pool.credentials = [a, b, c]
        # fail-open：无论怎么挑都返回第一个账号 a
        pool.pick.return_value = a
        pool.token_for.side_effect = lambda x: x.access_token
        pool.label.side_effect = lambda x: x.nickname

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "limited", return_value=0), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, payload, _, meta = wn.handle_messages(req)

        self.assertEqual(status, 200)
        self.assertEqual(meta["account"], "c")
        # a 429 后没有卡在 a 上重试，而是走到了 b、c
        self.assertEqual(seen, ["a", "b", "c"])

    def test_429_loop_keeps_going_when_next_account_is_401(self):
        """429 换号换到登录态失效的账号时，必须继续换，不能把 401 当最终结果。"""
        a, dead, good = _cred("a"), _cred("dead"), _cred("good")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "retryOnRateLimit": True, "rateLimitCooldownMs": 60_000,
               "authFailureCooldownMs": 300_000}
        seen: list[str] = []

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            seen.append(cred.uid)
            if cred.uid == "a":
                return 429, "限流"
            if cred.uid == "dead":
                return 401, "unauthorized"
            return 200, "ok-sse"

        pool = mock.MagicMock()
        pool.credentials = [a, dead, good]
        pool.pick.return_value = a
        pool.token_for.side_effect = lambda x: x.access_token
        pool.label.side_effect = lambda x: x.nickname
        pool.refresh.return_value = None  # dead 刷新失败

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "limited", return_value=0), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, payload, _, meta = wn.handle_messages(req)

        self.assertEqual(status, 200)
        self.assertEqual(meta["account"], "good")
        self.assertIn("dead", seen)
        self.assertIn("good", seen)


    def test_429_does_not_mark_account_level_cooldown(self):
        """429 是账号×模型级：不能写账号级冷却，否则该账号其它模型也被停用。

        回归：429 分支曾同时调 POOL.mark_limited，导致 deepseek 明明可用，
        面板却把整个账号标成限流。
        """
        a, b = _cred("a"), _cred("b")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "retryOnRateLimit": True, "rateLimitCooldownMs": 60_000,
               "authFailureCooldownMs": 300_000}

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            if cred.uid == "a":
                return 429, "限流，2026-12-03 12:00:00 UTC+8 恢复"
            return 200, "ok-sse"

        pool = mock.MagicMock()
        pool.credentials = [a, b]
        pool.pick.side_effect = lambda preferred, key, model=None: (
            a if len(pool.pick.call_args_list) == 0 else b)
        pool.token_for.side_effect = lambda x: x.access_token
        pool.label.side_effect = lambda x: x.nickname

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "limited", return_value=0), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, _, _, _ = wn.handle_messages(req)

        self.assertEqual(status, 200)
        # 429 只能进模型级，不能进账号级
        pool.mark_limited.assert_not_called()

    def test_403_restricted_pauses_account_and_fails_over(self):
        """账号级风控 403/11140：暂停该号（持久化）+ 本次换其他号成功。

        用户无感：坏号退出选号，请求继续由健康账号完成。
        """
        bad, good = _cred("bad"), _cred("good")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "retryOnRateLimit": True, "rateLimitCooldownMs": 60_000,
               "authFailureCooldownMs": 300_000}
        seen: list[str] = []
        restricted = ('{"code":11140,"msg":"request illegal","displayMsg":'
                      '{"en":"Your account has been restricted due to unusual activity"}}')

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            seen.append(cred.uid)
            if cred.uid == "bad":
                return 403, restricted
            return 200, "ok-sse"

        pool = mock.MagicMock()
        pool.credentials = [bad, good]
        pool.pick.side_effect = lambda preferred, key, model=None: bad if "bad" not in seen else good
        pool.token_for.side_effect = lambda c: c.access_token
        pool.label.side_effect = lambda c: c.nickname

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "limited", return_value=0), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, _, _, meta = wn.handle_messages(req)

        self.assertEqual(status, 200)  # 换到 good 成功
        self.assertEqual(meta["account"], "good")
        self.assertEqual(seen, ["bad", "good"])  # 命中坏号后换了号
        self._pause_mock.assert_called_with("bad", cfg)  # 坏号被暂停
        pool.mark_limited.assert_called()

    def test_403_after_429_cools_the_real_403_account(self):
        """429 换号后收到 403：必须冷却真正返回 403 的账号，不是最初 429 的号。"""
        a, b, c = _cred("a"), _cred("b"), _cred("c")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "retryOnRateLimit": True, "rateLimitCooldownMs": 60_000,
               "authFailureCooldownMs": 300_000}
        seen: list[str] = []
        restricted = '{"code":11140,"msg":"request illegal, restricted"}'

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            seen.append(cred.uid)
            if cred.uid == "a":
                return 429, "限流"
            if cred.uid == "b":
                return 403, restricted
            return 200, "ok-sse"

        pool = mock.MagicMock()
        pool.credentials = [a, b, c]
        # 首次选 a（429）；429 循环换到 b（403）；403 分支换到 c（200）
        def fake_pick(preferred, key, model=None):
            if "a" not in seen:
                return a
            if "b" not in seen:
                return b
            return c
        pool.pick.side_effect = fake_pick
        pool.token_for.side_effect = lambda x: x.access_token
        pool.label.side_effect = lambda x: x.nickname

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "limited", return_value=0), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, _, _, meta = wn.handle_messages(req)

        self.assertEqual(status, 200)  # 命中 11140 暂停 b 后，换到 c 成功
        self.assertEqual(meta["account"], "c")
        self.assertEqual(seen, ["a", "b", "c"], "必须依次 a(429)→b(403受限)→c(200)")
        self._pause_mock.assert_any_call("b", cfg)  # 真正返回 403/11140 的 b 被暂停
        cooled = {call.args[0] for call in pool.mark_limited.call_args_list}
        self.assertIn("b", cooled, "真正返回 403/11140 的账号 b 必须被冷却")
        self.assertEqual(seen.count("a"), 1, "不能因为 403 分支重置而重试回 429 的账号 a")

    def test_401_failover_to_403_cools_the_403_account(self):
        """401 换号后拿到 403 风控：必须冷却真正返回 403 的账号，不能被 401 循环吞掉。"""
        a, b, c = _cred("a"), _cred("b"), _cred("c")
        cfg = {"stickyRouting": False, "modelFallback": False,
               "retryOnRateLimit": True, "rateLimitCooldownMs": 60_000,
               "authFailureCooldownMs": 300_000}
        seen: list[str] = []
        restricted = '{"code":11140,"msg":"request illegal, restricted"}'

        def fake_forward(cfg_, cred, token, body, headers_out=None):
            seen.append(cred.uid)
            if cred.uid == "a":
                return 401, "unauthorized"
            if cred.uid == "b":
                return 403, restricted
            return 200, "ok-sse"

        pool = mock.MagicMock()
        pool.credentials = [a, b, c]
        def fake_pick(preferred, key, model=None):
            if "a" not in seen:
                return a
            if "b" not in seen:
                return b
            return c
        pool.pick.side_effect = fake_pick
        pool.token_for.side_effect = lambda x: x.access_token
        pool.label.side_effect = lambda x: x.nickname
        pool.refresh.return_value = None  # a 刷新失败

        req = {"messages": [{"role": "user", "content": "hi"}], "model": "m"}
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wn, "forward_chat", side_effect=fake_forward), \
             mock.patch.object(wn, "model_candidates", return_value=["m"]), \
             mock.patch.object(wn, "build_upstream_body", return_value={}), \
             mock.patch.object(wn, "_serve_success",
                               side_effect=lambda res, model, req_, stream, meta: (200, res, stream, meta)), \
             mock.patch.object(wn, "_log"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "clear"), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "limited", return_value=0), \
             mock.patch.object(wn.MODEL_COOLDOWNS, "mark"):
            status, _, _, meta = wn.handle_messages(req)

        self.assertEqual(status, 200)  # 命中 11140 暂停 b 后，换到 c 成功
        self.assertEqual(meta["account"], "c")
        self.assertEqual(seen, ["a", "b", "c"], "必须依次 a(401)→b(403受限)→c(200)")
        self._pause_mock.assert_any_call("b", cfg)  # 真正返回 403/11140 的 b 被暂停
        cooled = {call.args[0] for call in pool.mark_limited.call_args_list}
        self.assertIn("a", cooled, "401 账号 a 应被冷却")
        self.assertIn("b", cooled, "真正返回 403/11140 的账号 b 必须被冷却")


if __name__ == "__main__":
    unittest.main()
