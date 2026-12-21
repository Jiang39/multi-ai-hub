#!/usr/bin/env python3
"""一次性补签：把今日未签账号按哈希随机分散在接下来 60 分钟内逐个补跑。

用法：
  python scripts/catchup-signin-random.py            # 默认从当前+5分钟起，60分钟窗口
  python scripts/catchup-signin-random.py --dry-run  # 只打印计划，不执行

每个账号用 `silent --account <名字>`：签到（幂等 ALREADY）+ 成长中心（旅行礼物/Buddy）
一次跑完，且 silent 模式自动写 signin.log，面板收益统计直接可见，无需事后补录。
窗口关闭（WORKBUDDY_SIGNIN_WINDOW=0）避免触发 3-7 点等待。
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIGNIN = ROOT / "signin" / "signin.py"
PY = sys.executable

# 2026-12-21 03:00 主签到里 DEFERRED 的 21 个账号；已签的 4 个不在此列。
NAMES = [
    "XF", "1788764", "lxn", "18294055828", "15250542604", "1817327",
    "空白", "15338922363", "wb-efcb3ecd", "1514070", "wb-2506a69a",
    "fyx", "pb", "新号", "四号", "三号", "主号", "1360192", "intl",
    "1761231", "wb-4560041a",
]
SPAN_SECONDS = 60 * 60
START_DELAY = 5 * 60  # 给脚本启动和人工确认留缓冲


def slot_offset(name: str) -> float:
    frac = int(hashlib.sha256(name.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
    return frac * SPAN_SECONDS


def main() -> None:
    dry = "--dry-run" in sys.argv
    base = datetime.now().astimezone() + timedelta(seconds=START_DELAY)
    base = base.replace(second=0, microsecond=0)
    plan = sorted((base + timedelta(seconds=slot_offset(n)), n) for n in NAMES)

    print("补签计划（%d 个账号，窗口 %s → %s）:" % (
        len(plan), plan[0][0].strftime("%H:%M:%S"), plan[-1][0].strftime("%H:%M:%S")))
    for t, n in plan:
        print("  %s  %s" % (t.strftime("%H:%M:%S"), n))
    sys.stdout.flush()
    if dry:
        return

    env = dict(os.environ)
    env["WORKBUDDY_SIGNIN_WINDOW"] = "0"
    env["WB_SIGNIN_JITTER_S"] = "0"
    env["WORKBUDDY_ACCOUNT_GAP_S"] = "0"
    ok = fail = 0
    for target, name in plan:
        wait = (target - datetime.now().astimezone()).total_seconds()
        if wait > 0:
            time.sleep(wait)
        print("[%s] 补签 %s ..." % (datetime.now().astimezone().strftime("%H:%M:%S"), name), flush=True)
        try:
            p = subprocess.run(
                [PY, str(SIGNIN), "silent", "--account", name],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180,
            )
            # silent 把结果写日志；stdout 通常为空，失败时 stderr 有线索
            if p.returncode == 0:
                ok += 1
                print("  -> 完成", flush=True)
            else:
                fail += 1
                print("  -> 失败 rc=%d %s" % (p.returncode, (p.stderr or "")[:200]), flush=True)
        except Exception as exc:
            fail += 1
            print("  -> 失败: %s" % exc, flush=True)
    print("完成：成功 %d，失败 %d" % (ok, fail), flush=True)


if __name__ == "__main__":
    main()
