#!/usr/bin/env python3
"""补录补签结果到 signin.log：查上游 status，把今天已签但未进统计日志的账号补写一行。

背景：claim 命令默认只 print 到 stdout 不写日志，导致随机补签在上游成功但面板收益不涨。
本脚本不重复签到，只根据上游 status 把结果补进统计日志。幂等：日志里已有当天该账号的
CLAIMED 行就跳过。

用法：
  python scripts/backfill-catchup-log.py --dry-run   # 只打印将要补写的账号
  python scripts/backfill-catchup-log.py             # 实际补写
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIGNIN = ROOT / "signin" / "signin.py"
SIGNIN_LOG = ROOT / "signin" / "signin.log"
PY = sys.executable

NAMES = [
    "lxn", "1800059", "紫色卫衣派大星", "wb-2506a69a", "1788764",
    "wb-4560041a", "1360192", "1387548", "1761231", "主号", "fyx",
    "15338922363", "18294055828", "1523585", "15250542604", "四号",
    "1514070", "1817327",
]


def already_recorded(name: str, day: str) -> bool:
    if not SIGNIN_LOG.exists():
        return False
    for line in SIGNIN_LOG.read_text(encoding="utf-8", errors="ignore").splitlines():
        if day not in line:
            continue
        try:
            payload = json.loads(line[line.find("] ") + 2:])
        except Exception:
            continue
        if payload.get("result") == "CLAIMED" and str(payload.get("account") or "") == name:
            return True
    return False


def main() -> None:
    dry = "--dry-run" in sys.argv
    day = datetime.now().strftime("%Y-%m-%d")
    env = dict(os.environ)
    env["WORKBUDDY_SIGNIN_WINDOW"] = "0"
    env["WB_SIGNIN_JITTER_S"] = "0"
    todo = []
    for name in NAMES:
        if already_recorded(name, day):
            print("跳过（已记录）:", name)
            continue
        try:
            p = subprocess.run(
                [PY, str(SIGNIN), "status", "--account", name],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
            )
            d = json.loads(p.stdout)
            data = (d.get("body") or {}).get("data") or {}
            if not data.get("today_checked_in"):
                print("跳过（今天未签）:", name)
                continue
            credit = int(data.get("today_credit") or data.get("daily_credit") or 0)
            streak = int(data.get("streak_days") or 0)
            todo.append((name, credit, streak))
            print("将补录:", name, "credit=", credit, "streak=", streak)
        except Exception as exc:
            print("查询失败:", name, exc)
    sys.stdout.flush()
    if dry:
        print("dry-run，共 %d 条待补录" % len(todo))
        return
    for name, credit, streak in todo:
        row = {
            "account": name,
            "result": "CLAIMED",
            "report": "成功领取 %d 积分（连续 %d 天，累计 %d 积分）" % (credit, streak, streak * credit),
            "credit": credit,
        }
        line = "[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                              json.dumps(row, ensure_ascii=False))
        with open(SIGNIN_LOG, "a", encoding="utf-8") as f:
            f.write(line)
        print("已补录:", name)
    print("完成，补录 %d 条" % len(todo), flush=True)


if __name__ == "__main__":
    main()
