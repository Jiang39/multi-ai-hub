"""WorkBuddy 适配器回归：空 uin 不能导致余额串到别的账号。"""
from __future__ import annotations

import unittest
from unittest import mock

from adapters import workbuddy as wa
from core.models import Account


class FetchCreditsMatchTests(unittest.TestCase):
    def test_empty_uin_does_not_match_wrong_account(self):
        """两个账号 uin 都为空时，查 uid=B 不能拿到 uid=A 的余额。"""
        rows = [
            {"uidFull": "uid-A", "uin": "", "remain": 2129.56, "total": 2200,
             "used": 70.44, "ok": True, "name": "A", "source": "pool-a.info"},
            {"uidFull": "uid-B", "uin": "", "remain": 0.0, "total": 2200,
             "used": 2200, "ok": True, "name": "B", "source": "pool-b.info"},
        ]
        with mock.patch.object(wa, "_collect_cached", return_value=rows):
            got = wa.WorkBuddyAdapter().fetch_credits(Account(platform="workbuddy", uid="uid-B", uin=""))
        self.assertEqual(got.remain, 0.0)
        self.assertIn("pool-b.info", got.detail)

    def test_nonempty_uin_still_matches(self):
        rows = [
            {"uidFull": "uid-A", "uin": "123456", "remain": 50, "ok": True,
             "name": "A", "source": "pool-a.info"},
        ]
        with mock.patch.object(wa, "_collect_cached", return_value=rows):
            got = wa.WorkBuddyAdapter().fetch_credits(Account(platform="workbuddy", uid="other", uin="123456"))
        self.assertEqual(got.remain, 50)


if __name__ == "__main__":
    unittest.main()
