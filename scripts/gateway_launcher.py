#!/usr/bin/env python3
"""以隧道模式启动 8899 网关：在进程内设置环境变量后调用 hub.main。"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["HUB_ALLOW_TUNNEL_HOST"] = "1"
os.environ["HUB_GATEWAY_KEYS"] = str(ROOT / "config" / "gateway-keys.json")

import hub  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(hub.main(["gateway", "--port", "8899"]))
