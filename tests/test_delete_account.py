#!/usr/bin/env python3
"""面板删除账号：验证解绑 + 网关池 + 优先/暂停 + 别名 + 健康状态全部清理。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import service as svc  # noqa: E402
from core import workbuddy_native as wn  # noqa: E402
from core import health_probe as hp  # noqa: E402
from core.adapter import write_json  # noqa: E402

UID = "a1b2c3d4-1111-2222-3333-444455556666"
SHORT = UID[:8]


class TestDeleteAccount(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        # 签到注册表目录：用 signin 自身识别的环境变量隔离
        self.acct_dir = self.root / "signin-accounts"
        self.acct_dir.mkdir()
        self.env = mock.patch.dict(os.environ, {"WORKBUDDY_ACCOUNTS_DIR": str(self.acct_dir)})
        self.env.start()
        # 造一个绑定记录 + 凭据副本
        self.cred = self.acct_dir / "acct-test.info"
        write_json(self.cred, {"account": {"uid": UID}, "auth": {"accessToken": "x"}})
        write_json(self.acct_dir / "accounts.json", {
            "version": 1, "active": "test-acct",
            "accounts": [{"name": "test-acct", "uid": UID, "credential": self.cred.name,
                          "endpoint": "https://copilot.tencent.com"}],
        })
        # 网关池文件
        self.pool_dir = self.root / "runtime" / "pool"
        self.pool_dir.mkdir(parents=True)
        self.pool_file = self.pool_dir / f"pool-{SHORT}.info"
        # nickname/uin 故意与另一账号同名，用于验证删号黑名单只登记 uid 派生标识
        write_json(self.pool_file, {"account": {"uid": UID, "nickname": "shared-name",
                                               "uin": "12345678"}, "auth": {}})
        # 网关配置：优先/暂停名单都含这个 uid，extraFiles 也含它的池路径
        self.gw_cfg = self.root / "config.json"
        write_json(self.gw_cfg, {
            "priorityAccounts": [UID, "other-uid"],
            "pausedAccounts": [SHORT],
            "accounts": {"extraFiles": [
                f"runtime/pool/pool-{SHORT}.info",   # 目标，应被删除
                "runtime/pool/pool-other01.info",    # 其它账号，应保留
            ]},
        })
        # 别名
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        self.aliases = self.data_dir / "aliases.json"
        write_json(self.aliases, {f"workbuddy:{UID}": "测试别名", "workbuddy:other": "其它"})
        # 健康状态
        self.hp_state = self.data_dir / "health-probe.json"
        write_json(self.hp_state, {UID: {"state": "revoked", "checked_at": 1},
                                   f"rt:{UID}": {"state": "auth_rejected", "checked_at": 1}})
        # 额度快照：含目标 uid 和另一个账号
        self.snapshot = self.data_dir / "credits-history.json"
        write_json(self.snapshot, {"2026-12-19": {
            f"workbuddy:{UID}": 471.02, "workbuddy:other": 100.0,
        }})
        # 已删账号黑名单
        self.deleted = self.data_dir / "deleted-accounts.json"
        write_json(self.deleted, {"accounts": []})

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def test_delete_account_clears_everywhere(self):
        with mock.patch.object(wn, "POOL_DIR", self.root / "runtime"), \
             mock.patch.object(wn, "GW_CONFIG", self.gw_cfg), \
             mock.patch.object(svc, "DATA_DIR", self.data_dir), \
             mock.patch.object(svc, "SNAPSHOT_FILE", self.snapshot), \
             mock.patch.object(svc, "DELETED_ACCOUNTS_FILE", self.deleted), \
             mock.patch.object(hp, "STATE_FILE", self.hp_state), \
             mock.patch.object(hp, "_cache", {}), \
             mock.patch.object(wn.POOL, "scanned_at", 999, create=True):
            r = svc.delete_account(UID)

        self.assertTrue(r["ok"], r)
        self.assertEqual(r["name"], "test-acct")
        # 签到注册表：账号被移除，凭据副本被删
        reg = json.loads((self.acct_dir / "accounts.json").read_text(encoding="utf-8"))
        self.assertEqual(reg["accounts"], [])
        self.assertFalse(self.cred.exists())
        # 网关池文件被删
        self.assertFalse(self.pool_file.exists())
        # 优先/暂停名单只留其他 uid
        cfg = json.loads(self.gw_cfg.read_text(encoding="utf-8"))
        self.assertEqual(cfg["priorityAccounts"], ["other-uid"])
        self.assertEqual(cfg["pausedAccounts"], [])
        # extraFiles 只移除目标池路径，其它账号保留
        self.assertEqual(cfg["accounts"]["extraFiles"], ["runtime/pool/pool-other01.info"])
        # 别名只留其他账号
        aliases = json.loads(self.aliases.read_text(encoding="utf-8"))
        self.assertEqual(list(aliases), ["workbuddy:other"])
        # 健康状态 AT + rt 两条都清掉
        state = json.loads(self.hp_state.read_text(encoding="utf-8"))
        self.assertNotIn(UID, state)
        self.assertNotIn(f"rt:{UID}", state)
        # 额度快照只移除目标 uid，其它账号保留
        snap = json.loads(self.snapshot.read_text(encoding="utf-8"))
        self.assertNotIn(f"workbuddy:{UID}", snap["2026-12-19"])
        self.assertIn("workbuddy:other", snap["2026-12-19"])
        # 已删账号黑名单只登记完整 uid + 短 uid，不登记 nickname/uin（防误伤同名健康账号）
        deleted = json.loads(self.deleted.read_text(encoding="utf-8"))["accounts"]
        self.assertIn(UID.lower(), deleted)
        self.assertIn(SHORT.lower(), deleted)
        self.assertNotIn("shared-name", deleted)
        self.assertNotIn("12345678", deleted)
        self.assertEqual(r["warnings"], [])

    def test_delete_missing_uid_is_error(self):
        with mock.patch.object(wn, "POOL_DIR", self.root / "runtime"), \
             mock.patch.object(wn, "GW_CONFIG", self.gw_cfg), \
             mock.patch.object(svc, "DATA_DIR", self.data_dir):
            r = svc.delete_account("")
        self.assertFalse(r["ok"])

    def test_statistics_exclude_deleted_accounts(self):
        """汇总统计的 exclude 集合要同时含暂停号和已删号。"""
        write_json(self.deleted, {"accounts": [UID.lower(), SHORT.lower()]})
        with mock.patch.object(svc, "DELETED_ACCOUNTS_FILE", self.deleted), \
             mock.patch.object(svc, "paused_accounts", return_value=["paused-uid"]):
            ids = svc.HubService._paused_identifiers()
        self.assertIn("paused-uid", ids)
        self.assertIn(UID.lower(), ids)
        self.assertIn(SHORT.lower(), ids)

    def test_delete_unknown_uid_is_error(self):
        unknown = "99999999-0000-0000-0000-000000000000"
        with mock.patch.object(wn, "POOL_DIR", self.root / "runtime"), \
             mock.patch.object(wn, "GW_CONFIG", self.gw_cfg), \
             mock.patch.object(svc, "DATA_DIR", self.data_dir):
            r = svc.delete_account(unknown)
        self.assertFalse(r["ok"])
        self.assertIn("找不到", r["error"])


if __name__ == "__main__":
    unittest.main()
