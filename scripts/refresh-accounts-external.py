"""兼容入口：转发到 refresh-accounts.py。

历史上此文件与 refresh-accounts.py 是两份逐字重复的脚本，容易改一处漏一处。
保留文件名是因为旧计划任务（migrate-and-tune-admin.ps1）还引用它。
"""
import os
import runpy

# 目标脚本用 __file__ 推导 ROOT；runpy 下 __file__ 是目标路径，不依赖 external 位置。
_TARGET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "refresh-accounts.py")

if __name__ == "__main__":
    # runpy 让目标脚本以 __main__ 执行，argparse/SystemExit 行为与直接运行一致。
    runpy.run_path(_TARGET, run_name="__main__")
