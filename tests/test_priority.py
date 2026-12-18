"""账号优先选择（priorityAccounts / priorityBalanceFloor）回归测试，纯 mock 不联网。"""
from __future__ import annotations

import unittest
from unittest import mock

from core import workbuddy_native as wn


def _cred(uid: str, nickname: str = "", uin: str = "") -> wn.Credential:
    return wn.Credential(uid=uid, uin=uin or uid, nickname=nickname or uid,
                         access_token="t-" + uid, refresh_token="r-" + uid,
                         expires_at=None, refresh_expires_at=None,
                         domain=None, enterprise_id=None)


class PriorityAccountPickTests(unittest.TestCase):
    def _pool(self, creds) -> wn.AccountPool:
        pool = wn.AccountPool()
        pool.credentials = list(creds)
        pool.scanned_at = __import__("time").time() * 1000  # 阻止 _scan 重扫真实目录
        pool.auth_rejected.clear()
        pool.cooldowns.clear()
        return pool

    def _cfg(self, **overrides):
        cfg = {
            "stickyRouting": False,
            "balanceWeightedPick": True,
            "lowBalanceThreshold": 200,
            "priorityAccounts": ["P1"],
            "priorityBalanceFloor": 100,
        }
        cfg.update(overrides)
        return cfg

    def _pick(self, pool, cfg, bal):
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            return pool.pick()

    def test_priority_account_with_enough_balance_is_picked(self):
        """优先账号余额 >= 阈值时被直接选中。"""
        p1, other = _cred("P1"), _cred("other")
        pool = self._pool([other, p1])
        got = self._pick(pool, self._cfg(), {"P1": 100.0, "other": 5000.0})
        self.assertEqual(got.uid, "P1")

    def test_priority_account_below_floor_falls_back(self):
        """优先账号余额低于阈值时不返回，走原加权逻辑选其他账号。"""
        p1, rich = _cred("P1"), _cred("rich")
        pool = self._pool([p1, rich])
        cfg = self._cfg(stickyRouting=False)
        bal = {"P1": 50.0, "rich": 3000.0}
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            picks = [pool.pick().uid for _ in range(50)]
        # 低于阈值的优先号不再被优先短路，只按原加权权重参与（保底权重仍可能偶尔命中）；
        # 富号应占绝大多数。
        rich_n = picks.count("rich")
        self.assertGreater(rich_n, 40, f"富号应占绝大多数，实际 {rich_n}/50")

    def test_unknown_balance_fails_open_to_priority_account(self):
        """余额未知（None / 查询失败 / no_packages）时 fail-open 选中优先账号。"""
        p1, other = _cred("P1"), _cred("other")
        pool = self._pool([other, p1])
        # None 值
        got = self._pick(pool, self._cfg(), {"P1": None, "other": 3000.0})
        self.assertEqual(got.uid, "P1")
        # bal 缺失该 uid（同样视为未知）
        got2 = self._pick(pool, self._cfg(), {"other": 3000.0})
        self.assertEqual(got2.uid, "P1")
        # 查询整体失败（bal 为 None）
        with mock.patch.object(wn, "_load_cfg", return_value=self._cfg()), \
             mock.patch("core.workbuddy_data.credits_by_uid", side_effect=RuntimeError("boom")):
            got3 = pool.pick()
        self.assertEqual(got3.uid, "P1")

    def test_non_priority_account_uses_original_logic(self):
        """当前账号不在优先列表时走原有逻辑（加权/轮询）。"""
        a, b = _cred("a"), _cred("b")
        pool = self._pool([a, b])
        cfg = self._cfg(priorityAccounts=["not-present"])
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value={"a": 3000.0, "b": 3000.0}):
            picks = [pool.pick().uid for _ in range(50)]
        self.assertEqual(set(picks), {"a", "b"}, "非优先场景应走原加权/轮询，避免单一账号饿死")

    def test_blocked_priority_account_is_skipped(self):
        """优先账号处于冷却（blocked）时跳过，选其他账号。"""
        p1, other = _cred("P1"), _cred("other")
        pool = self._pool([p1, other])
        pool.cooldowns["P1"] = __import__("time").time() * 1000 + 60_000
        cfg = self._cfg()
        bal = {"P1": 5000.0, "other": 5000.0}
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value=bal):
            got = pool.pick()
        self.assertEqual(got.uid, "other")

    def test_preferred_pin_takes_highest_priority(self):
        """显式 pin（preferred）优先级高于 priorityAccounts。"""
        p1, pinned = _cred("P1"), _cred("pinned")
        pool = self._pool([p1, pinned])
        cfg = self._cfg(priorityAccounts=["P1"])
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch("core.workbuddy_data.credits_by_uid", return_value={"P1": 5000.0, "pinned": 5000.0}):
            got = pool.pick(preferred="pinned")
        self.assertEqual(got.uid, "pinned")

    def test_multiple_priority_accounts_follow_config_order(self):
        """多个优先账号按配置列表顺序取第一个可用的。"""
        p1, p2, other = _cred("P1"), _cred("P2"), _cred("other")
        pool = self._pool([other, p2, p1])
        cfg = self._cfg(priorityAccounts=["P2", "P1"])
        # P2 余额充足，应排在 P1 前面
        got = self._pick(pool, cfg, {"P1": 5000.0, "P2": 5000.0, "other": 5000.0})
        self.assertEqual(got.uid, "P2")
        # P2 余额不足、P1 充足，应降级取 P1
        got2 = self._pick(pool, cfg, {"P1": 5000.0, "P2": 10.0, "other": 5000.0})
        self.assertEqual(got2.uid, "P1")
        # P2 冷却，应取 P1
        pool.cooldowns["P2"] = __import__("time").time() * 1000 + 60_000
        got3 = self._pick(pool, cfg, {"P1": 5000.0, "P2": 5000.0, "other": 5000.0})
        self.assertEqual(got3.uid, "P1")

    def test_priority_match_case_insensitive_and_uin_nickname(self):
        """匹配口径与 preferred 一致：uid/uin/nickname 大小写不敏感。"""
        target = _cred("UID-FULL", nickname="NickName", uin="12345")
        other = _cred("other")
        pool = self._pool([other, target])
        bal = {"UID-FULL": 5000.0, "other": 5000.0}
        # uid 全串（大小写不敏感）
        self.assertEqual(self._pick(pool, self._cfg(priorityAccounts=["uid-full"]), bal).uid, "UID-FULL")
        # nickname
        self.assertEqual(self._pick(pool, self._cfg(priorityAccounts=["nickname"]), bal).uid, "UID-FULL")
        # uin
        self.assertEqual(self._pick(pool, self._cfg(priorityAccounts=["12345"]), bal).uid, "UID-FULL")

    def test_invalid_floor_falls_back_to_default(self):
        """priorityBalanceFloor 非法值时回落默认 100，pick 不抛异常。"""
        p1 = _cred("P1")
        pool = self._pool([p1])
        cfg = self._cfg(priorityBalanceFloor="not-a-number")
        # 余额 100 >= 默认阈值 100，应仍选中
        got = self._pick(pool, cfg, {"P1": 100.0})
        self.assertEqual(got.uid, "P1")


if __name__ == "__main__":
    unittest.main()
