"""错误三级分类回归测试：request/account/edge 的判定与旧行为 parity。"""
from __future__ import annotations

import unittest
from unittest import mock

from core import auto_route as ar
from core.auto_route import ErrorClass, classify_error, should_migrate


class ClassifyTests(unittest.TestCase):
    def test_table_driven(self):
        cases = [
            # (result, status, message, expected)
            ({"error": {"type": "authentication_error", "message": "invalid api key"}}, None, "", ErrorClass.ACCOUNT),
            ({"error": {"type": "error", "message": "session revoked 12153"}}, None, "", ErrorClass.ACCOUNT),
            ({"error": {"type": "invalid_request", "message": "bad param"}}, None, "", ErrorClass.REQUEST),
            ({}, 400, "invalid_request: content moderation", ErrorClass.REQUEST),
            ({}, 403, "forbidden", ErrorClass.REQUEST),
            # 上游账号风控 11140/restricted 是账号级，不能被 403 归成 REQUEST 直接放走
            ({"error": {"type": "error", "code": 11140,
                        "message": "request illegal: Your account has been restricted due to unusual activity"}},
             None, "", ErrorClass.ACCOUNT),
            ({}, 403, "code 11140 request illegal, account restricted", ErrorClass.ACCOUNT),
            ({}, 413, "body too large", ErrorClass.REQUEST),
            ({}, 422, "unprocessable", ErrorClass.REQUEST),
            ({}, 429, "rate limit", ErrorClass.EDGE),
            ({}, 500, "upstream error", ErrorClass.EDGE),
            ({}, 503, "service unavailable", ErrorClass.EDGE),
            ({"error": {"message": "isQueued 10605 RESOURCE_LIMIT"}}, None, "", ErrorClass.EDGE),
            ({"error": {"type": "upstream_error", "message": "timed out"}}, None, "", ErrorClass.EDGE),
            ({}, None, "totally unexpected", ErrorClass.UNKNOWN),
        ]
        for result, status, message, want in cases:
            with self.subTest(result=result, status=status, message=message):
                self.assertEqual(classify_error(result, status=status, message=message), want)

    def test_bare_request_illegal_is_not_account_class(self):
        """裸 'request illegal' 子串太宽，400 参数错误不能被误判为账号级。

        误判为 ACCOUNT 会绕过 service.py 的 REQUEST 守卫，罚到健康账号。
        """
        self.assertEqual(classify_error({}, status=400, message="request illegal: invalid parameter"),
                         ErrorClass.REQUEST)
        self.assertEqual(classify_error({}, status=422, message="request illegal: missing field"),
                         ErrorClass.REQUEST)
        # 真正的风控（11140 / unusual activity）仍须是 ACCOUNT
        self.assertEqual(classify_error({}, status=403, message="Your account has been restricted due to unusual activity"),
                         ErrorClass.ACCOUNT)

    def test_should_migrate_parity(self):
        """重构后 should_migrate 只认 EDGE，旧断言必须保持。"""
        self.assertTrue(should_migrate({"error": {"message": "isQueued 10605 RESOURCE_LIMIT"}}))
        self.assertFalse(should_migrate({"error": {"message": "invalid api key"}}))
        self.assertFalse(should_migrate({"error": {"type": "invalid_request", "message": "unauthorized"}}))
        for msg in ("HTTP 500 upstream error", "bad gateway 502", "timed out",
                    "connection reset", "upstream_error"):
            self.assertTrue(should_migrate({"error": {"type": "upstream_error", "message": msg}}), msg)


class ServiceChatGateTests(unittest.TestCase):
    """REQUEST 类错误不触发 note_failure / mark_account / mark_model。"""

    def test_request_error_not_penalized(self):
        from core import service as svc
        adapter = mock.Mock()
        adapter.discover_accounts.return_value = [
            __import__("core.models", fromlist=["Account"]).Account(
                platform="p", uid="u1", enabled=True)
        ]
        adapter.chat.return_value = {"error": {"type": "invalid_request", "message": "bad param"}}
        hub = svc.HubService({"p": adapter})
        with mock.patch.object(svc.GOVERNANCE, "pick", return_value=adapter.discover_accounts()[0]), \
             mock.patch.object(svc.GOVERNANCE, "note_failure") as nf, \
             mock.patch.object(svc.GOVERNANCE, "mark_account") as ma, \
             mock.patch.object(svc.GOVERNANCE, "mark_model") as mm:
            result = hub.chat("p", "m", {})
        self.assertEqual(result["error"]["class"], ErrorClass.REQUEST)
        nf.assert_not_called()
        ma.assert_not_called()
        mm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
