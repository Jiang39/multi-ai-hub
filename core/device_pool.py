"""把设备授权拿到的令牌落进网关池与签到快照，并立即生效。

只新增/更新目标 uid 自己的文件，不触碰其它账号——这是「不退旧号加新号」的关键。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .adapter import ROOT, DATA_DIR, read_json, write_json

POOL_DIR = ROOT / "runtime" / "pool"
SIGNIN_DIR = ROOT / "signin"
REGISTRY = SIGNIN_DIR / "accounts" / "accounts.json"
HEALTH_FILE = DATA_DIR / "health-probe.json"


def install(result: dict[str, Any], label: str = "", domain: str = "") -> dict[str, Any]:
    """落池 + 快照 + 清理吊销状态 + 热加载。返回简要报告。

    domain 非空时用它（导入的凭据可能来自 codebuddy.cn / workbuddy.ai），
    否则沿用设备授权默认的 www.workbuddy.cn。
    """
    uid = str(result.get("uid") or "")
    if not uid or not result.get("accessToken"):
        return {"error": "令牌响应缺少 uid 或 accessToken"}
    short = uid[:8]
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    pool_file = POOL_DIR / f"pool-{short}.info"
    now = int(time.time() * 1000)
    expires = now + int(result.get("expiresIn") or 28 * 86400) * 1000
    refresh_expires = now + int(result.get("refreshExpiresIn") or 30 * 86400) * 1000

    # 保留已有池文件的 account 段（uin/nickname），只更新认证信息。
    # uin 是冷却矩阵的键，设备授权的 account 接口不一定返回；旧池/备份里的
    # uin 必须留住，否则重登后限流状态会按空 uin 记，面板与网关对不上。
    old = read_json(pool_file, {}) if pool_file.exists() else {}
    account = dict(old.get("account") or {})
    # 已有账号（重登）保留快照里的备注名（主号/三号…），不用微信昵称覆盖，
    # 否则同一个 uid 在网关日志里显示「星期五」、面板里显示「主号」。
    old_name = ""
    reg = read_json(REGISTRY, {"version": 1, "accounts": []})
    for a in (reg.get("accounts") or []):
        if str(a.get("uid")) == uid:
            old_name = str(a.get("name") or "")
            break
    if old_name and isinstance(account.get("nickname"), str):
        account["nickname"] = old_name
    if not account.get("uin"):
        for bak in sorted(POOL_DIR.glob(f"pool-{short}.info.bak*")):
            b = read_json(bak, {})
            if (b.get("account") or {}).get("uin"):
                account["uin"] = b["account"]["uin"]
                break
    if result.get("uin") and not account.get("uin"):
        account["uin"] = str(result["uin"])
    account["uid"] = uid
    payload = {
        "account": account,
        "auth": {
            "accessToken": result["accessToken"],
            "refreshToken": result.get("refreshToken") or "",
            "expiresAt": expires,
            "refreshExpiresAt": refresh_expires,
            "domain": domain or "www.workbuddy.cn",
        },
    }
    write_json(pool_file, payload, backup=True)

    # 签到快照：新增或更新同名条目（不动其它账号）
    accounts = reg.setdefault("accounts", [])
    # 签到快照的名字受 signin.ACCOUNT_NAME_RE 约束（仅中英文/数字/._-），
    # 微信昵称常带 * 等符号（如 180****0059），直接写入会让整个注册表损坏，
    # 签到脚本读不到任何账号。清掉非法字符，空了就用 uid 前缀兜底。
    raw_name = label or result.get("nickname") or f"wb-{short}"
    name = re.sub(r"[^0-9A-Za-z一-鿿._-]", "", str(raw_name))[:32] or f"wb-{short}"
    cred_name = f"acct-{uuid.uuid4().hex}.info"
    # 新账号按 uid 找；找不到就是新号。名字必须与已有账号唯一——
    # signin._registry_from 遇到重复 name 会抛错，整个签到注册表都读不出来。
    entry = None
    for a in accounts:
        if str(a.get("uid")) == uid:
            entry = a
            break
    if entry is None:
        used_names = {str(a.get("name") or "") for a in accounts}
        base = name
        suffix = 2
        while name in used_names:
            tail = f"-{suffix}"
            name = base[:32 - len(tail)] + tail
            suffix += 1
        # 国际号注册表 endpoint 必须按 domain 推导：签到脚本 endpoint_for_session
        # 优先读凭据 auth.domain（下面写入），注册表 endpoint 仅作展示/兜底，
        # 写死国内域会让面板误显示国际号为国内端点。
        endpoint = "https://www.workbuddy.ai" if "workbuddy.ai" in str(domain or "").lower() \
            else "https://copilot.tencent.com"
        entry = {"name": name, "uid": uid, "endpoint": endpoint}
        accounts.append(entry)
    else:
        entry["last_result"] = "ALREADY"
    entry.setdefault("credential", cred_name)
    write_json(REGISTRY, reg, backup=True)
    # 快照凭据文件：signin.py 读明文 auth
    cred_file = SIGNIN_DIR / "accounts" / str(entry["credential"])
    write_json(cred_file, {
        "account": {"uid": uid, "nickname": name},
        "auth": {
            "accessToken": result["accessToken"],
            "refreshToken": result.get("refreshToken") or "",
            "expiresAt": expires,
            "refreshExpiresAt": refresh_expires,
            # 签到脚本 endpoint_for_session() 读 auth.domain 决定国内/国际端点；
            # 不写这里会让国际号签到打国内 copilot.tencent.com 而 401。
            "domain": domain or "www.workbuddy.cn",
        },
    }, backup=True)

    # 网关只扫描 config 的 extraFiles 列表，不 glob 整个 pool 目录。
    # 必须把新池文件登记进去，否则新号要等到下一次 MultiHubSync 任务才进反代池。
    cfg_file = ROOT / "config" / "workbuddy-gateway.json"
    cfg = read_json(cfg_file, {})
    extra = list((cfg.get("accounts") or {}).get("extraFiles") or [])
    entry_path = f"runtime/pool/{pool_file.name}"
    if entry_path not in extra:
        extra.append(entry_path)
        cfg.setdefault("accounts", {})["extraFiles"] = sorted(extra)
        write_json(cfg_file, cfg, backup=True)

    # 新号刚登录，清掉吊销状态（旧 uid 条目可能是之前失效时留下的）
    hp_data = read_json(HEALTH_FILE, {})
    if isinstance(hp_data, dict) and uid in hp_data:
        hp_data.pop(uid, None)
        write_json(HEALTH_FILE, hp_data, backup=True)
    # 重登成功本身就是 refresh token 链路被重新证明：必须撤掉旧的 renew_dead /
    # auth_rejected 标记，否则面板一直显示需重登，且旧标记会继续把号排除在选号外。
    try:
        from . import health_probe
        # 只清状态：force_refresh 会额外打一次上游余额接口，登录路径不该阻塞在该请求上。
        health_probe.clear_account_state(uid)
        with health_probe._lock:
            health_probe._cache.pop(uid, None)
            health_probe._persist()
    except Exception:
        pass

    # 热加载：POOL 下一次 pick 会 _scan()；强制刷新以立即生效
    try:
        import core.workbuddy_native as wn
        # 重登换新凭证后必须同时撤掉进程内 auth_rejected 集合，否则 _scan 重新
        # 载入账号后 pick 仍会因旧标记过滤掉它（新号反代始终 503）。
        wn.POOL.unmark_auth_rejected(uid)
        wn.POOL._scan(force=True)
    except Exception:
        pass

    # 立即签到一次：新号不用等到定时任务。后台线程执行，不阻塞面板响应；
    # 签到脚本幂等，已签会返回 ALREADY，重复调用不会重复领积分。
    threading.Thread(target=_checkin_async, args=(uid,), daemon=True,
                     name=f"checkin-{short}").start()
    return {"uid": uid, "short": short, "name": name, "pool": pool_file.name,
            "checkin": "started"}


def _checkin_async(uid: str) -> None:
    """后台单账号签到；按 uid 定位账号，不受重名/改名影响。"""
    try:
        script = SIGNIN_DIR / "signin.py"
        # 新号登录自动签到必须立即执行：显式关闭计划任务的随机启动抖动。
        env = {**__import__("os").environ, "WB_SIGNIN_JITTER_S": "0"}
        subprocess.run([sys.executable, str(script), "silent", "--uid", uid],
                       cwd=str(ROOT), timeout=300, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False, env=env)
    except Exception:
        pass
