"""余额加权选号回归：富号优先、穷号降权、余额未知不崩。"""
from __future__ import annotations

import unittest
from unittest import mock

from core import workbuddy_native as wn


def _cred(uid: str) -> wn.Credential:
    return wn.Credential(uid=uid, uin=uid, nickname=uid, access_token="t-" + uid,
                         refresh_token="r-" + uid, expires_at=None,
                         refresh_expires_at=None, domain=None, enterprise_id=None)


class BalanceWeightedPickTests(unittest.TestCase):
    def _pool(self, creds):
        pool = wn.AccountPool()
        pool.credentials = list(creds)
        pool.scanned_at = __import__("time").time() * 1000  # 阻止 _scan 重扫
        return pool

    def test_no_session_prefers_high_balance(self):
        """无会话时富号被选中的概率显著高于穷号。"""
        rich, poor = _cred("rich"), _cred("poor")
        pool = self._pool([rich, poor])
        cfg = {"stickyRouting": False, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        # 富号 3000，穷号 50；按比例富号应占绝大多数
        bal = {"rich": 3000.0, "poor": 50.0}
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            picks = [pool.pick() for _ in range(200)]
        rich_n = sum(1 for c in picks if c.uid == "rich")
        self.assertGreater(rich_n, 150, f"富号被选次数应明显更多，实际 {rich_n}/200")

    def test_sticky_migrates_when_balance_low(self):
        """sticky 命中的账号余额低于阈值时，迁移到余额达标的账号。"""
        poor, rich = _cred("poor"), _cred("rich")
        pool = self._pool([poor, rich])
        cfg = {"stickyRouting": True, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        bal = {"poor": 50.0, "rich": 3000.0}
        # 构造一个 sha256 哈希恰好命中 poor 的 session_key
        session = None
        for i in range(1000):
            s = f"session-{i}"
            want = pool.credentials[int.from_bytes(
                __import__("hashlib").sha256(s.encode()).digest()[:8], "big") % len(pool.credentials)]
            if want.uid == "poor":
                session = s
                break
        self.assertIsNotNone(session, "找不到命中 poor 的 session_key（测试构造失败）")
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            got = pool.pick(session_key=session)
            got2 = pool.pick(session_key=session)  # 第二轮应复用迁移记忆
        self.assertEqual(got.uid, "rich")
        self.assertEqual(got2.uid, "rich", "迁移后下一轮应保持同一富号，避免横跳")

    def test_all_low_balance_picks_richest(self):
        """全部账号余额都低于阈值时，应选相对最富的，而不是 hash 后第一个。"""
        a, b, c = _cred("a"), _cred("b"), _cred("c")
        pool = self._pool([a, b, c])
        cfg = {"stickyRouting": True, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        bal = {"a": 5.0, "b": 199.0, "c": 150.0}  # 全部 < 200，b 相对最富
        # 构造命中 a（最穷）的 session，验证回退选 b 而不是顺序第一个
        session = None
        for i in range(1000):
            s = f"session-{i}"
            want = pool.credentials[int.from_bytes(
                __import__("hashlib").sha256(s.encode()).digest()[:8], "big") % len(pool.credentials)]
            if want.uid == "a":
                session = s
                break
        self.assertIsNotNone(session)
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            got = pool.pick(session_key=session)
        self.assertEqual(got.uid, "b", "全部低余额时应选相对最富的 b")

    def test_migration_memory_rechecks_balance(self):
        """迁移到的富号降到阈值以下后，记忆必须失效并重新迁移。"""
        poor, rich, other = _cred("poor"), _cred("rich"), _cred("other")
        pool = self._pool([poor, rich, other])
        cfg = {"stickyRouting": True, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        session = None
        for i in range(1000):
            s = f"session-{i}"
            want = pool.credentials[int.from_bytes(
                __import__("hashlib").sha256(s.encode()).digest()[:8], "big") % len(pool.credentials)]
            if want.uid == "poor":
                session = s
                break
        self.assertIsNotNone(session)
        with mock.patch.object(wn, "_load_cfg", return_value=cfg):
            with mock.patch("core.workbuddy_data.credits_by_uid", return_value={"poor": 50.0, "rich": 3000.0, "other": 2500.0}):
                first = pool.pick(session_key=session)
            self.assertEqual(first.uid in ("rich", "other"), True)
            migrated_to = first.uid
            # 富号被消耗到阈值以下；此时记忆命中应被拒绝，迁到另一富号
            bal2 = {"poor": 50.0, "rich": 50.0, "other": 2500.0}
            bal2[migrated_to] = 50.0
            with mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal2):
                second = pool.pick(session_key=session)
            self.assertNotEqual(second.uid, migrated_to,
                                "迁移目标变穷后记忆必须失效，不能钉在穷号上")

    def test_threshold_zero_is_respected(self):
        """lowBalanceThreshold=0 应生效（禁用硬性迁移），不能被 or 兜底成 200。"""
        poor, rich = _cred("poor"), _cred("rich")
        pool = self._pool([poor, rich])
        cfg = {"stickyRouting": False, "balanceWeightedPick": True, "lowBalanceThreshold": 0}
        # 阈值 0：余额 50 不算低，无会话加权时 poor 仍有保底权重，不会被强制排除
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value={"poor": 50.0, "rich": 3000.0}):
            picks = {pool.pick().uid for _ in range(200)}
        self.assertIn("poor", picks, "阈值 0 时低余额账号不应被硬性排除")

    def test_balance_query_failure_falls_back(self):
        """余额查询抛异常时降级为原轮询，不崩溃。"""
        a, b = _cred("a"), _cred("b")
        pool = self._pool([a, b])
        cfg = {"stickyRouting": False, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", side_effect=RuntimeError("boom")):
            got = pool.pick()
        self.assertIn(got, (a, b))

    def test_unknown_balance_gets_baseline_weight(self):
        """余额为 None（查询失败）的账号给保底权重，不被歧视。"""
        a, b = _cred("a"), _cred("b")
        pool = self._pool([a, b])
        cfg = {"stickyRouting": False, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        bal = {"a": None, "b": 3000.0}
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            picks = [pool.pick() for _ in range(200)]
        # b 占优，但 a 有保底权重（最高余额 5%），200 次里应被选到若干次
        a_n = sum(1 for c in picks if c.uid == "a")
        self.assertGreater(a_n, 0, "未知余额账号不应被完全饿死")
        self.assertLess(a_n, 80, "未知余额账号不应与富号平起平坐")


class SessionKeyDeviceBlobTests(unittest.TestCase):
    """设备信息 JSON 不能被当成稳定会话键，否则所有请求挤到同一账号。"""

    def test_device_blob_user_id_skipped(self):
        blob = '{"device_id":"8de8df12","platform":"win32","version":"1.2"}'
        req = {"messages": [{"role": "user", "content": "hello"}],
               "metadata": {"user_id": blob}}
        key = wn.session_key(req)
        self.assertFalse(key.startswith("uid:"), f"设备 JSON 不应作会话键: {key}")
        self.assertTrue(key.startswith("msg:"), key)

    def test_device_id_camelcase_also_skipped(self):
        """deviceId（驼峰）也应被识别为设备 blob，两处规则一致。"""
        from core.auto_route import is_device_blob
        self.assertTrue(is_device_blob('{"deviceId":"x"}'))
        self.assertTrue(is_device_blob('  {"device_id":"x"}  '))  # 带空白
        self.assertFalse(is_device_blob("simple-user"))

    def test_plain_user_id_and_conversation_id_used(self):
        req = {"messages": [{"role": "user", "content": "hello"}],
               "metadata": {"user_id": "simple-user-1"}}
        self.assertEqual(wn.session_key(req), "uid:simple-user-1")
        req2 = {"messages": [{"role": "user", "content": "hello"}],
                "metadata": {"user_id": '{"device_id":"x"}', "conversation_id": "conv-xyz"}}
        self.assertEqual(wn.session_key(req2), "conv:conv-xyz")


if __name__ == "__main__":
    unittest.main()
