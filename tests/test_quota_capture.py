"""#1 原始 usage 帧捕获：默认关闭、开关两态、原始键保留、异常不抛。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import workbuddy_native as wn


class QuotaCaptureTests(unittest.TestCase):
    def test_disabled_by_default(self):
        self.assertFalse(wn.quota_capture_enabled({}))

    def test_on_off_and_raw_keys_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "capture.jsonl"
            usage = {"prompt_tokens": 100, "weird_field": "keep-me", "nested": {"a": 1}}
            # 关闭：不写
            wn._quota_capture(usage, "m", "acct", cfg={"quotaCapture": False,
                                                        "quotaCapturePath": str(path)})
            self.assertFalse(path.exists())
            # 开启：原样写入，含非标准字段
            wn._quota_capture(usage, "m", "acct", cfg={"quotaCapture": True,
                                                        "quotaCapturePath": str(path)})
            rec = json.loads(path.read_text(encoding="utf-8").strip())
            self.assertEqual(rec["usage"], usage)
            self.assertEqual(rec["model"], "m")
            self.assertEqual(rec["account"], "acct")
            self.assertIn("ts", rec)

    def test_non_dict_and_bad_path_do_not_raise(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = {"quotaCapture": True, "quotaCapturePath": str(Path(td) / "no" / "dir" / "x.jsonl")}
            wn._quota_capture("not-a-dict", "m", "acct", cfg=cfg)
            wn._quota_capture(None, "m", "acct", cfg=cfg)
            wn._quota_capture({"credit": 1}, "m", "acct", cfg=cfg)  # 目录不存在也不抛

    def test_rotation_on_oversize(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "capture.jsonl"
            path.write_text("x" * (wn._QUOTA_CAPTURE_MAX_BYTES + 1), encoding="utf-8")
            cfg = {"quotaCapture": True, "quotaCapturePath": str(path)}
            wn._quota_capture({"credit": 1}, "m", "acct", cfg=cfg)
            self.assertTrue(path.with_suffix(".jsonl.1").exists())
            self.assertEqual(len(path.read_text(encoding="utf-8").strip().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
