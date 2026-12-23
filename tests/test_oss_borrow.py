"""借鉴开源项目的六项能力回归测试：状态二分、防重放、429 退避、候选池、四态余额。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import health_probe as hp  # noqa: E402
from core import workbuddy_data as wd  # noqa: E402
from core import workbuddy_native as wn  # noqa: E402
from core.models import Credits, credits_to_dict  # noqa: E402
from adapters import workbuddy as wa  # noqa: E402


class _TempState:
    """把 health_probe 状态文件隔离到临时目录，避免污染真实 health-probe.json。"""

    def __enter__(self):
        self._td = tempfile.TemporaryDirectory()
        self._patch = mock.patch.object(hp, "STATE_FILE", Path(self._td.name) / "health.json")
        self._patch.start()
        hp._cache.clear()
        hp._loaded = False
        return self

    def __exit__(self, *args):
        self._patch.stop()
        hp._cache.clear()
        hp._loaded = False
        self._td.cleanup()


class AccountStateTests(unittest.TestCase):
    def test_renew_dead_and_auth_rejected_are_distinct_and_clearable(self):
        with _TempState():
            hp.mark_renew_dead("u1", "12153")
            self.assertEqual(hp.account_state("u1")["state"], "renew_dead")
            self.assertEqual(hp.account_state("u1")["kind"], "12153")
            # 更严重的 401 拒绝覆盖 renew_dead
            hp.mark_auth_rejected("u1", "gateway401")
            self.assertEqual(hp.account_state("u1")["state"], "auth_rejected")
            # 重登清标记：内存和磁盘都清掉
            hp.clear_account_state("u1")
            hp._loaded = False
            self.assertEqual(hp.account_state("u1")["state"], "ok")

    def test_pick_excludes_auth_rejected(self):
        a = wn.Credential(uid="a", uin="a", nickname="a", access_token="t", refresh_token="r",
                          expires_at=None, refresh_expires_at=None, domain=None, enterprise_id=None)
        pool = wn.AccountPool()
        pool.credentials = [a]
        pool.scanned_at = wn.now_ms()
        with mock.patch.object(wn, "POOL", pool), \
             mock.patch.object(wd, "credits_by_uid", return_value={}), \
             mock.patch.object(pool, "_scan"):
            self.assertIs(pool.pick(), a)
            pool.auth_rejected.add("a")
            self.assertIsNone(pool.pick())


class RefreshWriteBackTests(unittest.TestCase):
    def test_write_back_refuses_stale_overwrite(self):
        """别的进程已写入更新令牌链时，本次旧链结果不得覆盖。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pool-u1.info"
            p.write_text(json.dumps({"account": {"uid": "u1"}, "auth": {
                "accessToken": "disk-new", "refreshToken": "rt-disk", "refreshExpiresAt": 500}}),
                encoding="utf-8")
            cred = wn.Credential(uid="u1", uin="u1", nickname="N", access_token="old",
                                 refresh_token="rt-old", expires_at=None, refresh_expires_at=None,
                                 domain=None, enterprise_id=None, source_path=str(p))
            # 本次结果 RT 已变成第三个值(rt-this)，磁盘是 rt-disk 且到期更晚 → 不覆盖
            wrote = wn.AccountPool._write_back_token(cred, "this-at", "rt-this", None, 100)
            self.assertFalse(wrote)
            saved = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(saved["auth"]["refreshToken"], "rt-disk")

    def test_refresh_single_flight_and_write_back(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pool-u1.info"
            p.write_text(json.dumps({"account": {"uid": "u1", "nickname": "N", "uin": "u1"},
                                     "auth": {"accessToken": "old", "refreshToken": "rt1"}}),
                         encoding="utf-8")
            cred = wn.Credential(uid="u1", uin="u1", nickname="N", access_token="old",
                                 refresh_token="rt1", expires_at=None, refresh_expires_at=None,
                                 domain=None, enterprise_id=None, source_path=str(p))
            pool = wn.AccountPool()
            pool.credentials = [cred]
            calls = []

            def fake_urlopen(req, timeout=None):
                calls.append(1)
                body = json.dumps({"accessToken": "new", "refreshToken": "rt2",
                                   "expiresAt": 123, "refreshExpiresAt": 456}).encode()
                return mock.MagicMock(__enter__=mock.Mock(return_value=mock.MagicMock(
                    read=mock.Mock(return_value=body))), __exit__=mock.Mock(return_value=False))

            import urllib.request
            with mock.patch.object(wn, "urlopen", side_effect=fake_urlopen), \
                 mock.patch.object(urllib.request, "Request", wraps=urllib.request.Request):
                out = pool._refresh_once(cred)
            self.assertIsNotNone(out)
            self.assertEqual(out.access_token, "new")
            # 新令牌先落盘：磁盘不能停留在旧 RT
            saved = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(saved["auth"]["refreshToken"], "rt2")
            self.assertEqual(pool.refreshed["u1"], "new")


class RefreshLockTests(unittest.TestCase):
    def test_stale_takeover_is_mutually_exclusive(self):
        """过期锁接管也只允许一个持锁者，不能 A/B 同时刷新同一个 RT。"""
        from core import refresh_lock as rl
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(rl, "LOCK_DIR", Path(td) / "locks"):
                p = rl._lock_path("u1")
                p.mkdir(parents=True)
                (p / "owner.json").write_text(
                    json.dumps({"pid": 1, "token": "old", "at": 0}), encoding="utf-8")
                self.assertTrue(rl.acquire("u1"))
                self.assertFalse(rl.acquire("u1"), "刚接管的锁不允许第二个持有者")
                rl.release("u1")

    def test_cross_process_lock_exclusive_and_release(self):
        from core import refresh_lock as rl
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(rl, "LOCK_DIR", Path(td) / "locks"):
                self.assertTrue(rl.acquire("u1"))
                self.assertFalse(rl.acquire("u1"), "同一 uid 第二个进程不能同时拿到锁")
                rl.release("u1")
                self.assertTrue(rl.acquire("u1"), "释放后应可重新获取")
                rl.release("u1")


class StartupRejectRestoreTests(unittest.TestCase):
    def test_scan_restores_auth_rejected_from_disk(self):
        with _TempState():
            hp.mark_auth_rejected("u1", "gateway401")
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "pool-u1.info"
                p.write_text(json.dumps({"account": {"uid": "u1", "uin": "u1", "nickname": "N"},
                                         "auth": {"accessToken": "t", "refreshToken": "r"}}),
                             encoding="utf-8")
                cfg = Path(td) / "cfg.json"
                cfg.write_text(json.dumps({"accounts": {"extraFiles": [str(p)]}}), encoding="utf-8")
                pool = wn.AccountPool()
                with mock.patch.object(wn, "GW_CONFIG", cfg), \
                     mock.patch.object(wd, "credits_by_uid", return_value={}):
                    pool._scan(force=True)
                self.assertIn("u1", pool.auth_rejected, "重启后应从磁盘恢复 auth_rejected")
                self.assertIsNone(pool.pick(), "被拒绝账号不应参与选号")

                # 跨进程场景：面板重登只清磁盘状态，网关进程内存里还留着旧标记。
                # 下一次 _scan 必须以磁盘为准重建，移除已恢复的账号。
                hp.clear_account_state("u1")
                with mock.patch.object(wn, "GW_CONFIG", cfg), \
                     mock.patch.object(wd, "credits_by_uid", return_value={}):
                    pool._scan(force=True)
                self.assertNotIn("u1", pool.auth_rejected,
                                 "磁盘已清除后，网关进程内存标记也必须同步移除")
                self.assertIsNotNone(pool.pick(), "恢复后的账号应重新参与选号")


class PausedAccountTests(unittest.TestCase):
    def test_is_account_paused_by_prefix_and_pick_excludes(self):
        cred = wn.Credential(uid="efcb3ecd-full", uin="", nickname="jwp",
                             access_token="t", refresh_token=None, expires_at=None,
                             refresh_expires_at=None, domain=None, enterprise_id=None)
        cfg = {"pausedAccounts": ["efcb3ecd"]}
        self.assertTrue(wn.is_account_paused(cred, cfg))
        self.assertFalse(wn.is_account_paused(cred, {"pausedAccounts": []}))
        pool = wn.AccountPool()
        pool.credentials = [cred]
        pool.scanned_at = wn.now_ms()
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wd, "credits_by_uid", return_value={}), \
             mock.patch.object(pool, "_scan"):
            self.assertIsNone(pool.pick())


class BalanceWeightedStickyTests(unittest.TestCase):
    def test_sticky_uses_balance_weight_not_hash_shortcut(self):
        """固定会话也必须按余额加权：富号多消耗，低余额号(200 保护)不选中。

        此前 sticky 路径 want 命中达标号就直接 return，绕过加权；实测余额 3251
        的号只用 1 次、651 的号用 608 次。这里锁定修复后的分布口径。
        """
        bal = {"rich": 3251.0, "mid": 1000.0, "low": 100.0}
        creds = [wn.Credential(uid=u, uin=u, nickname=u, access_token="t", refresh_token="r",
                               expires_at=None, refresh_expires_at=None, domain=None,
                               enterprise_id=None) for u in bal]
        pool = wn.AccountPool()
        pool.credentials = creds
        pool.scanned_at = wn.now_ms()
        cfg = {"stickyRouting": True, "balanceWeightedPick": True, "lowBalanceThreshold": 200}
        with mock.patch.object(wn, "_load_cfg", return_value=cfg), \
             mock.patch.object(wd, "credits_by_uid", return_value=bal), \
             mock.patch.object(pool, "_scan"):
            from collections import Counter
            c = Counter()
            for i in range(300):
                c[pool.pick(session_key=f"conv-{i % 20}").uid] += 1
        self.assertEqual(c["low"], 0, "低于 200 的号不能被选中")
        self.assertGreater(c["rich"], c["mid"], "富号应比中等余额号消耗更多")


class ReLoginClearsRejectionTests(unittest.TestCase):
    def test_unmark_and_health_clear(self):
        """重登路径必须同时清内存 auth_rejected 与磁盘状态。"""
        with _TempState():
            pool = wn.AccountPool()
            pool.mark_auth_rejected("u1")
            self.assertIn("u1", pool.auth_rejected)
            self.assertEqual(hp.account_state("u1")["state"], "auth_rejected")
            # 模拟 device_pool.install / sync 的清理动作
            pool.unmark_auth_rejected("u1")
            hp.clear_account_state("u1")
            hp._loaded = False
            self.assertNotIn("u1", pool.auth_rejected)
            self.assertEqual(hp.account_state("u1")["state"], "ok")


class RateLimitBackoffTests(unittest.TestCase):
    def test_note_rate_limit_escalates_model_then_account(self):
        pool = wn.AccountPool()
        cred = wn.Credential(uid="a", uin="a", nickname="a", access_token="t", refresh_token="r",
                             expires_at=None, refresh_expires_at=None, domain=None, enterprise_id=None)
        pool.credentials = [cred]
        pool.scanned_at = wn.now_ms()
        cfg = {"rateLimitBackoffBaseMs": 1000, "rateLimitBackoffMaxMs": 5000}
        with mock.patch.object(wn, "MODEL_COOLDOWNS", mock.MagicMock()), \
             mock.patch("core.workbuddy_native.random.uniform", return_value=1.0):
            d1 = pool.note_rate_limit("a", "m", cfg)
            self.assertAlmostEqual(d1, 1.0)
            self.assertFalse(pool.is_cooling("a"))
            self.assertEqual(pool.recent_429_count("a"), 1)
            d2 = pool.note_rate_limit("a", "m", cfg)
            self.assertAlmostEqual(d2, 2.0)
            self.assertTrue(pool.is_cooling("a"))


class BalanceStateTests(unittest.TestCase):
    def test_fetch_credits_empty_packages_is_no_packages(self):
        payload = {"code": 0, "data": {"Packages": [], "TotalCredits": 0}}
        with mock.patch.object(wd.urllib.request, "urlopen", return_value=mock.MagicMock(
                __enter__=mock.Mock(return_value=mock.MagicMock(
                    read=mock.Mock(return_value=json.dumps(payload).encode()))),
                __exit__=mock.Mock(return_value=False))):
            got = wd.fetch_credits({"token": "t", "uid": "u"})
        self.assertTrue(got["ok"])
        self.assertEqual(got["state"], "no_packages")

    def test_credits_dict_exposes_state(self):
        self.assertEqual(credits_to_dict(Credits(state="no_packages"))["state"], "no_packages")

    def test_adapter_keeps_none_for_no_packages(self):
        with mock.patch.object(wa, "_collect_cached", return_value=[{
                "uidFull": "u1", "uid": "u1", "uin": "", "name": "N", "source": "",
                "ok": True, "state": "no_packages", "remain": 0, "total": 0, "used": 0}]):
            acct = mock.Mock(uid="u1", uin="", label="N")
            c = wa.WorkBuddyAdapter().fetch_credits(acct)
            self.assertEqual(c.state, "no_packages")
            self.assertIsNone(c.remain)


class InternationalRoutingTests(unittest.TestCase):
    """国际版别名只选国际号，国内号绝不打国际站。"""

    def _cred(self, uid, domain):
        return wn.Credential(uid=uid, uin="", nickname=uid[:8], access_token="t",
                             refresh_token=None, expires_at=None, refresh_expires_at=None,
                             domain=domain, enterprise_id=None)

    def test_realm_derived_from_domain_and_alias_resolution(self):
        cn = self._cred("cn-uid-00000000", "www.workbuddy.cn")
        intl = self._cred("intl-uid-0000000", "www.workbuddy.ai")
        self.assertEqual((cn.realm, intl.realm), ("cn", "intl"))
        self.assertTrue(wn.is_intl_request("deepseek-intl"))
        self.assertFalse(wn.is_intl_request("deepseek-v4.1-flash"))
        cfg = wn._load_cfg()
        self.assertEqual(wn.resolve_model("deepseek-intl", cfg), "deepseek-v4.1-flash")
        self.assertEqual(wn._upstream_base(cfg, intl), "https://www.workbuddy.ai")
        self.assertEqual(wn._upstream_base(cfg, cn), cfg["upstream"]["baseUrl"].rstrip("/"))

    def test_pick_realm_isolation(self):
        cn = self._cred("cn-uid-00000000", "www.workbuddy.cn")
        intl = self._cred("intl-uid-0000000", "www.workbuddy.ai")
        pool = wn.AccountPool()  # 真实 pick 实现，避免 MagicMock 把被测逻辑也替掉
        pool.credentials = [cn, intl]
        with mock.patch.object(pool, "_scan"), \
             mock.patch.object(wn, "_load_cfg", return_value={"balanceWeightedPick": False}):
            self.assertEqual(pool.pick(realm="intl").uid, intl.uid)
            self.assertEqual(pool.pick(realm="cn").uid, cn.uid)
            # 不传 realm 保持旧行为（全池候选），兼容现有调用方
            self.assertIn(pool.pick().uid, (cn.uid, intl.uid))


class CredentialImportTests(unittest.TestCase):
    """粘贴 JSON 导入：解析/归一化正确，且不触碰真实文件。"""

    def test_import_normalizes_snake_case_and_seconds(self):
        from core import credential_import as ci
        captured = []
        def fake_install(result, label="", domain=""):
            captured.append((result, label, domain))
            return {"uid": result["uid"], "short": result["uid"][:8], "name": label}
        raw = [{
            "uid": "u-12345678", "access_token": "tok", "refresh_token": "rtok",
            "expires_at": 1799833159, "nickname": "新号A", "domain": "www.codebuddy.cn",
        }]
        with mock.patch.object(ci.device_pool, "install", side_effect=fake_install):
            out = ci.import_accounts(raw)
        self.assertTrue(out["ok"])
        self.assertEqual(len(captured), 1)
        result, label, domain = captured[0]
        self.assertEqual(result["uid"], "u-12345678")
        self.assertEqual(result["accessToken"], "tok")
        self.assertEqual(result["refreshToken"], "rtok")
        self.assertGreater(result["expiresIn"], 0)
        self.assertEqual(label, "新号A")
        self.assertEqual(domain, "www.codebuddy.cn")

    def test_import_nested_account_auth_shape(self):
        """手机号/网页登录导出的 {account:{}, auth:{}} 嵌套凭据能展平导入。"""
        from core import credential_import as ci
        captured = []
        def fake_install(result, label="", domain=""):
            captured.append((result, label, domain))
            return {"uid": result["uid"], "short": result["uid"][:8], "name": label}
        raw = {
            "account": {"uid": "ce369102-f155", "nickname": "+85260787076"},
            "auth": {"accessToken": "tok", "refreshToken": "rtok",
                     "expiresAt": 1799843194173, "refreshExpiresAt": 1800015993173,
                     "domain": "www.workbuddy.cn"},
            "_credits": {"value": 500},
        }
        with mock.patch.object(ci.device_pool, "install", side_effect=fake_install):
            out = ci.import_accounts(raw)
        self.assertTrue(out["ok"])
        self.assertEqual(len(captured), 1)
        result, label, domain = captured[0]
        self.assertEqual(result["uid"], "ce369102-f155")
        self.assertEqual(result["accessToken"], "tok")
        self.assertEqual(result["refreshToken"], "rtok")
        self.assertEqual(domain, "www.workbuddy.cn")
        self.assertEqual(label, "+85260787076")
        self.assertGreater(result["expiresIn"], 0)

    def test_import_rejects_missing_token_without_install(self):
        from core import credential_import as ci
        with mock.patch.object(ci.device_pool, "install") as inst:
            out = ci.import_accounts([{"uid": "u-1", "nickname": "x"}])
        self.assertFalse(out["ok"])
        inst.assert_not_called()
        self.assertTrue(out["errors"])

    def test_import_wrapped_accounts_shape(self):
        from core import credential_import as ci
        captured = []
        with mock.patch.object(ci.device_pool, "install",
                               side_effect=lambda r, label="", domain="": captured.append(r) or {"uid": r["uid"]}):
            out = ci.import_accounts({"accounts": [
                {"uid": "u-a", "accessToken": "t1"},
                {"uid": "u-b", "access_token": "t2"},
            ]})
        self.assertTrue(out["ok"])
        self.assertEqual([c["uid"] for c in captured], ["u-a", "u-b"])


if __name__ == "__main__":
    unittest.main()
