"""客户端登录态自动同步的单元测试（临时目录，不碰真实账号）。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import sync as cs  # noqa: E402


class SessionSyncTests(unittest.TestCase):
    def test_sync_writes_newer_client_token_to_pool_and_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pool_dir = td / "pool"
            pool_dir.mkdir()
            signin_dir = td / "signin"
            accounts_dir = signin_dir / "accounts"
            accounts_dir.mkdir(parents=True)
            uid = "3f14e0f1-5656-44-aaaa-bbbbbbbbbbbb"
            short = uid[:8]

            # 客户端新登录态（明文令牌，refreshExpiresAt 更新）
            client = {
                "auth": {"accessToken": "new-access", "refreshToken": "new-refresh",
                         "expiresAt": 2000, "refreshExpiresAt": 3000, "domain": "d"},
                "account": {"uid": uid, "uin": "123", "nickname": "主号"},
            }
            # 池里是旧令牌
            pool = {"account": {"uid": uid, "uin": "123", "nickname": "主号"},
                    "auth": {"accessToken": "old-access", "refreshToken": "old-refresh",
                             "expiresAt": 1000, "refreshExpiresAt": 2000}}
            (pool_dir / f"pool-{short}.info").write_text(
                json.dumps(pool, ensure_ascii=False), encoding="utf-8")
            # 快照里也是旧令牌
            snap_name = "acct-main.info"
            snap = {"auth": dict(pool["auth"]), "account": dict(pool["account"])}
            (accounts_dir / snap_name).write_text(
                json.dumps(snap, ensure_ascii=False), encoding="utf-8")
            reg = {"accounts": [{"name": "主号", "uid": uid, "credential": snap_name}]}
            (accounts_dir / "accounts.json").write_text(
                json.dumps(reg, ensure_ascii=False), encoding="utf-8")

            (td / "client.info").write_text("{}", encoding="utf-8")
            fake_sg = mock.MagicMock()
            fake_sg.find_auth_file.return_value = (str(td / "client.info"), [])
            fake_sg.load_session.return_value = client
            fake_sg.load_registry.return_value = reg
            fake_sg.credential_path.side_effect = lambda e: str(accounts_dir / e["credential"])

            with mock.patch.object(cs, "POOL_DIR", pool_dir), \
                 mock.patch.object(cs, "_signin_module", return_value=fake_sg), \
                 mock.patch.object(cs, "_plain_token", side_effect=lambda sg, v: v):
                report = cs.sync_client_session()

            self.assertEqual(report["errors"], [])
            pd = json.loads((pool_dir / f"pool-{short}.info").read_text(encoding="utf-8"))
            sd = json.loads((accounts_dir / snap_name).read_text(encoding="utf-8"))
            self.assertEqual(pd["auth"]["accessToken"], "new-access")
            self.assertEqual(sd["auth"]["refreshToken"], "new-refresh")
            self.assertEqual(sd["auth"]["expiresAt"], 2000)
            self.assertIn(f"pool:{short}", report["synced"])
            self.assertIn("snapshot:主号", report["synced"])

    def test_sync_skips_when_client_not_newer(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pool_dir = td / "pool"
            pool_dir.mkdir()
            uid = "abcdef12-0000-0000-0000-000000000000"
            short = uid[:8]
            client = {"auth": {"accessToken": "same", "refreshToken": "r",
                               "expiresAt": 1000, "refreshExpiresAt": 2000},
                      "account": {"uid": uid}}
            pool = {"account": {"uid": uid},
                    "auth": {"accessToken": "same", "refreshToken": "r",
                             "expiresAt": 1000, "refreshExpiresAt": 2000}}
            (pool_dir / f"pool-{short}.info").write_text(
                json.dumps(pool, ensure_ascii=False), encoding="utf-8")
            (td / "client.info").write_text("{}", encoding="utf-8")
            fake_sg = mock.MagicMock()
            fake_sg.find_auth_file.return_value = (str(td / "client.info"), [])
            fake_sg.load_session.return_value = client
            fake_sg.load_registry.return_value = {"accounts": []}
            with mock.patch.object(cs, "POOL_DIR", pool_dir), \
                 mock.patch.object(cs, "_signin_module", return_value=fake_sg), \
                 mock.patch.object(cs, "_plain_token", side_effect=lambda sg, v: v):
                report = cs.sync_client_session()
            self.assertEqual(report["synced"], [])
            self.assertTrue(any("已是最新" in s for s in report["skipped"]))



    def test_old_client_token_does_not_overwrite_new_pool_token(self):
        """客户端令牌更旧时绝不回退池里新令牌（401 根因回归）。"""
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pool_dir = td / "pool"
            pool_dir.mkdir()
            uid = "11111111-0000-0000-0000-000000000000"
            short = uid[:8]
            # 池里是新令牌（refresh 有效期更晚）
            pool_auth = {"accessToken": "new-access", "refreshToken": "new-refresh",
                         "refreshExpiresAt": 5000}
            # 客户端是旧令牌
            client = {"auth": {"accessToken": "old-access", "refreshToken": "old-refresh",
                               "refreshExpiresAt": 3000},
                      "account": {"uid": uid}}
            (pool_dir / f"pool-{short}.info").write_text(
                json.dumps({"account": {"uid": uid}, "auth": pool_auth}, ensure_ascii=False),
                encoding="utf-8")
            (td / "client.info").write_text("{}", encoding="utf-8")
            fake_sg = mock.MagicMock()
            fake_sg.find_auth_file.return_value = (str(td / "client.info"), [])
            fake_sg.load_session.return_value = client
            fake_sg.load_registry.return_value = {"accounts": []}
            with mock.patch.object(cs, "POOL_DIR", pool_dir),                  mock.patch.object(cs, "_signin_module", return_value=fake_sg),                  mock.patch.object(cs, "_plain_token", side_effect=lambda sg, v: v):
                report = cs.sync_client_session()
            pd = json.loads((pool_dir / f"pool-{short}.info").read_text(encoding="utf-8"))
            self.assertEqual(pd["auth"]["accessToken"], "new-access")
            self.assertEqual(pd["auth"]["refreshToken"], "new-refresh")
            self.assertEqual(report["synced"], [])



    def test_sync_covers_multiple_accounts_from_registry(self):
        """重登多个账号时，每个账号的池文件都应被同步（不只是当前登录）。"""
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pool_dir = td / "pool"; pool_dir.mkdir()
            accounts_dir = td / "accounts"; accounts_dir.mkdir()
            uids = ["aaaaaaaa-0000-0000-0000-000000000001",
                    "bbbbbbbb-0000-0000-0000-000000000002"]
            reg = {"accounts": []}
            for i, uid in enumerate(uids, 1):
                short = uid[:8]
                snap_name = f"acct{i}.info"
                client = {"auth": {"accessToken": f"new-{i}", "refreshToken": f"rn-{i}",
                                   "refreshExpiresAt": 5000 + i},
                          "account": {"uid": uid}}
                pool = {"account": {"uid": uid}, "auth": {"accessToken": f"old-{i}",
                        "refreshToken": f"ro-{i}", "refreshExpiresAt": 3000 + i}}
                (pool_dir / f"pool-{short}.info").write_text(
                    json.dumps(pool, ensure_ascii=False), encoding="utf-8")
                (accounts_dir / snap_name).write_text("{}", encoding="utf-8")
                reg["accounts"].append({"name": f"号{i}", "uid": uid, "credential": snap_name})
            (td / "current.info").write_text("{}", encoding="utf-8")
            fake_sg = mock.MagicMock()
            fake_sg.load_registry.return_value = reg
            fake_sg.credential_path.side_effect = lambda e: str(accounts_dir / e["credential"])
            fake_sg.find_auth_file.return_value = (str(td / "current.info"), [])
            # 当前登录态返回第一个账号的旧令牌；快照返回两个新令牌
            sessions = {}
            for entry in reg["accounts"]:
                sessions[entry["credential"]] = {
                    "auth": {"accessToken": "new-" + entry["name"][-1],
                             "refreshToken": "rn-" + entry["name"][-1],
                             "refreshExpiresAt": 5000 + int(entry["name"][-1])},
                    "account": {"uid": entry["uid"]}}
            fake_sg.load_session.side_effect = lambda path: (
                sessions[Path(path).name] if Path(path).name in sessions
                else {"auth": {"accessToken": "stale", "refreshToken": "stale", "refreshExpiresAt": 1000},
                      "account": {"uid": uids[0]}})
            with mock.patch.object(cs, "POOL_DIR", pool_dir),                  mock.patch.object(cs, "_signin_module", return_value=fake_sg),                  mock.patch.object(cs, "_plain_token", side_effect=lambda sg, v: v):
                report = cs.sync_client_session()
            for i, uid in enumerate(uids, 1):
                pd = json.loads((pool_dir / f"pool-{uid[:8]}.info").read_text(encoding="utf-8"))
                self.assertEqual(pd["auth"]["accessToken"], f"new-{i}", uid)
            self.assertEqual(report["errors"], [])


    def test_refresh_token_rotation_with_same_access_is_synced(self):
        """accessToken 不变但 refreshToken 更新时也必须同步（finding 1 回归）。"""
        client = {"accessToken": "same", "refreshToken": "refresh-new", "refreshExpiresAt": 2000}
        pool = {"accessToken": "same", "refreshToken": "refresh-old", "refreshExpiresAt": 2000}
        self.assertTrue(cs._should_sync_token(client, pool))

    def test_pool_file_used_as_source_for_newer_token(self):
        """池里的新令牌应作为来源，不被快照里的旧令牌覆盖（finding 2 回归）。"""
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            pool_dir = td / "pool"; pool_dir.mkdir()
            accounts_dir = td / "accounts"; accounts_dir.mkdir(parents=True)
            uid = "cccccccc-0000-0000-0000-000000000001"
            short = uid[:8]
            # 池里是最新令牌（CLI 刷新写入）
            pool_auth = {"accessToken": "pool-new", "refreshToken": "prn",
                         "refreshExpiresAt": 9000}
            (pool_dir / f"pool-{short}.info").write_text(
                json.dumps({"account": {"uid": uid}, "auth": pool_auth}, ensure_ascii=False),
                encoding="utf-8")
            # 快照是旧令牌，且会被作为来源读取
            snap_name = "old.info"
            reg = {"accounts": [{"name": "旧", "uid": uid, "credential": snap_name}]}
            (accounts_dir / snap_name).write_text(json.dumps({
                "account": {"uid": uid},
                "auth": {"accessToken": "snap-old", "refreshToken": "sro",
                         "refreshExpiresAt": 1000}}, ensure_ascii=False), encoding="utf-8")
            (td / "client.info").write_text("{}", encoding="utf-8")
            fake_sg = mock.MagicMock()
            fake_sg.load_registry.return_value = reg
            fake_sg.credential_path.side_effect = lambda e: str(accounts_dir / e["credential"])
            fake_sg.find_auth_file.return_value = (str(td / "client.info"), [])
            fake_sg.load_session.side_effect = lambda path: (
                {"account": {"uid": uid},
                 "auth": {"accessToken": "snap-old", "refreshToken": "sro",
                          "refreshExpiresAt": 1000}}
                if Path(path).name == snap_name else
                {"account": {"uid": uid},
                 "auth": {"accessToken": "stale", "refreshToken": "stale", "refreshExpiresAt": 100}})
            with mock.patch.object(cs, "POOL_DIR", pool_dir), \
                 mock.patch.object(cs, "_signin_module", return_value=fake_sg), \
                 mock.patch.object(cs, "_plain_token", side_effect=lambda sg, v: v):
                cs.sync_client_session()
            pd = json.loads((pool_dir / f"pool-{short}.info").read_text(encoding="utf-8"))
            self.assertEqual(pd["auth"]["accessToken"], "pool-new")


class CooldownRestoreTests(unittest.TestCase):
    def test_same_uin_accounts_do_not_share_cooldown_key(self):
        """两个账号共用 uin 时落盘冷却项各有独立 uid（finding 3 回归）。"""
        from core import workbuddy_native as w
        with tempfile.TemporaryDirectory() as td:
            rl = Path(td) / "ratelimit.json"
            saved_creds, saved_cool, saved_rl = w.POOL.credentials, w.POOL.cooldowns, w.RL_FILE
            try:
                w.RL_FILE = rl
                c1 = w.Credential("uid-a", "same-uin", "A", "a", None, None, None, None, None)
                c2 = w.Credential("uid-b", "same-uin", "B", "b", None, None, None, None, None)
                w.POOL.credentials = [c1, c2]
                w.POOL.cooldowns = {"uid-a": 9_999_999_999_999, "uid-b": 9_999_999_999_999}
                w.MODEL_COOLDOWNS.write()
                data = json.loads(rl.read_text(encoding="utf-8-sig"))
                items = list((data.get("accounts") or {}).values())
                self.assertEqual(len(items), 2)
                self.assertEqual({i.get("uid") for i in items}, {"uid-a", "uid-b"})
                # 恢复时优先按项里的 uid
                w.POOL.cooldowns = {}
                w.POOL._scan(force=True)
                self.assertIn("uid-a", w.POOL.cooldowns)
                self.assertIn("uid-b", w.POOL.cooldowns)
            finally:
                w.POOL.credentials, w.POOL.cooldowns, w.RL_FILE = saved_creds, saved_cool, saved_rl

    def test_model_cooldowns_survive_restart(self):
        """模型级冷却必须在进程重启后从磁盘恢复，否则首次 mark 会覆盖掉其它条目。

        回归：ModelCooldowns 曾只写不读，网关重启后内存为空，第一次 429 就把
        models 段覆盖成一条，其它账号的模型级冷却被静默丢弃。
        """
        from core import workbuddy_native as w
        with tempfile.TemporaryDirectory() as td:
            rl = Path(td) / "ratelimit.json"
            saved_rl, saved_items = w.RL_FILE, dict(w.MODEL_COOLDOWNS.items)
            saved_loaded = w.MODEL_COOLDOWNS.loaded
            far = 9_999_999_999_999
            try:
                w.RL_FILE = rl
                rl.write_text(json.dumps({"accounts": {}, "models": {
                    "uin-1|hy4flash-free": {"until": far},
                    "uin-2|hy4flash-free": {"until": far},
                }}), encoding="utf-8")
                # 模拟重启：内存清空
                w.MODEL_COOLDOWNS.items = {}
                w.MODEL_COOLDOWNS.loaded = False
                # 新建一条冷却后，原有的两条必须还在
                w.MODEL_COOLDOWNS.mark("uin-3", "hy4flash-free", far)
                data = json.loads(rl.read_text(encoding="utf-8-sig"))
                keys = set((data.get("models") or {}).keys())
                self.assertEqual(keys, {"uin-1|hy4flash-free", "uin-2|hy4flash-free",
                                        "uin-3|hy4flash-free"})
                self.assertGreater(w.MODEL_COOLDOWNS.limited("uin-2", "hy4flash-free"), 0)
            finally:
                w.RL_FILE = saved_rl
                w.MODEL_COOLDOWNS.items = saved_items
                w.MODEL_COOLDOWNS.loaded = saved_loaded


if __name__ == "__main__":
    unittest.main()
