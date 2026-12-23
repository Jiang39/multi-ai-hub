"""自动续期签到账号快照 + 网关池文件。

原理：
  WorkBuddy 的 refresh 接口会轮换 refreshToken（旧的随即失效），所以网关和签到
  不能各自刷新——否则互相把对方的 refreshToken 打掉。本工具是唯一的刷新入口：
  1. 从签到快照的加密信封解出明文 refreshToken
  2. 调 /v2/plugin/auth/token/refresh 换新令牌（access 与 refresh 都轮换）
  3. 把新令牌写回签到快照（明文形式，signin.py 的 resolve_session 原生支持）
  4. 同步写回网关 runtime/pool/pool-<uid8>.info，保证两条链路用同一份令牌

用法：
  python refresh-accounts.py            # 刷新所有快到期（<7 天）的账号
  python refresh-accounts.py --days 30  # 自定义阈值
  python refresh-accounts.py --force    # 忽略阈值，全部刷新
  python refresh-accounts.py --check    # 只检查，不刷新

注意：本脚本是令牌轮换的唯一入口。签到快照与网关池必须同时写入，否则两端
各自刷新会把对方刚换发的 refreshToken 打掉。
"""
import argparse
import base64
import datetime
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

# 新统一框架：签到快照与网关池都在 multi-ai-hub 内。旧体系路径
# (workbuddy-auto-signin / workbuddy-anthropic-gateway) 已弃用，网关不再读取。
# ROOT 从脚本位置推导，避免硬编码本机绝对路径。
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIGNIN_DIR = os.path.join(ROOT, "signin")
# 计划任务 WorkingDirectory 是上一级 wb-tools，必须显式把仓库根加入 sys.path，
# 否则后面的 `from core import refresh_lock / health_probe` 会 ImportError。
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, SIGNIN_DIR)
import signin  # noqa: E402

REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"
REGISTRY = os.path.join(SIGNIN_DIR, "accounts", "accounts.json")
POOL_DIR = os.path.join(ROOT, "runtime", "pool")


def plain(value):
    """解密信封 -> 明文；已是明文则原样返回。"""
    if value is None:
        return None
    if isinstance(value, str) and signin._token_format(value) == "plaintext":
        return value
    helper = signin._run_auth_helper(
        signin.find_workbuddy_runtime(), {"operation": "decrypt", "value": value}
    )
    return helper.get("accessToken")


def load_registry():
    with open(REGISTRY, encoding="utf-8-sig") as f:
        data = json.load(f)
    return data.get("accounts", data)


def fmt_ts(ms):
    if not isinstance(ms, (int, float)):
        return "-"
    return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def do_refresh(refresh_token):
    req = urllib.request.Request(
        REFRESH_URL,
        method="POST",
        headers={
            "x-refresh-token": refresh_token,
            "x-auth-refresh-source": "plugin",
            "user-agent": "WorkBuddy",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        body = json.loads(r.read().decode("utf-8"))
    data = body.get("data") or body
    if not data.get("accessToken") or not data.get("refreshToken"):
        raise RuntimeError("刷新响应缺少令牌")
    return data


def atomic_write(path, data):
    # tmp 名带 pid，避免保活脚本与网关/sync 同时写同一池文件时互相踩踏。
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    # 阈值 30 天对齐 accessToken 全生命周期：此前默认 7 天，新号前 21 天
    # 完全不在保活范围，上游提前吊销 refreshToken 时无人重试，等到进窗口
    # 才发现已经死了（workbuddy2api-panel#296 已实测此结构性盲区）。
    ap.add_argument("--days", type=float, default=30, help="剩余天数阈值（默认 30）")
    ap.add_argument("--force", action="store_true", help="忽略阈值全部刷新")
    ap.add_argument("--check", action="store_true", help="只检查不刷新")
    # 任务错峰：减少固定整点集中轮换带来的上游风控信号。默认 2-5 秒/号 +
    # 0-120 秒启动抖动；设为 --slot-jitter 0 --account-jitter 0 可关闭。
    ap.add_argument("--slot-jitter", type=float, default=120.0,
                    help="启动随机抖动上限秒（默认 120）")
    ap.add_argument("--account-jitter", type=float, default=3.0,
                    help="账号间附加随机抖动上限秒（默认 3）")
    args = ap.parse_args()

    if args.slot_jitter > 0 and not args.check:
        time.sleep(random.uniform(0, args.slot_jitter))

    accounts = load_registry()
    now_ms = int(time.time() * 1000)
    print("检查 %d 个账号（阈值 %g 天）" % (len(accounts), args.days))
    targets = []
    for entry in accounts:
        path = os.path.join(SIGNIN_DIR, "accounts", entry["credential"])
        if not os.path.exists(path):
            print("  %-10s 快照缺失，跳过" % entry["name"])
            continue
        with open(path, encoding="utf-8-sig") as f:
            session = json.load(f)
        exp = session["auth"].get("expiresAt")
        days = (exp - now_ms) / 86400000 if isinstance(exp, (int, float)) else -1
        flag = "需刷新" if args.force or days < args.days else "未到期"
        print("  %-10s %-12s 到期 %s（%.1f 天） %s" % (
            entry["name"], entry.get("uid", "")[:8], fmt_ts(exp), days, flag))
        if args.force or days < args.days:
            targets.append((entry, path, session))

    if args.check or not targets:
        return

    print("\n开始刷新 %d 个账号..." % len(targets))
    failed = 0
    for idx, (entry, path, session) in enumerate(targets):
        name = entry["name"]
        if idx > 0 and args.account_jitter > 0:
            time.sleep(random.uniform(0, args.account_jitter))
        uid = ""
        locked = False
        try:
            uid = str(session.get("account", {}).get("uid") or entry.get("uid") or "")
            # 跨进程刷新锁：网关 401 被动刷新用同一把锁，避免两边拿同一个旧 RT
            # 同时打上游（其中一个轮换成功后，另一个会拿到 12153 整链吊销）。
            if uid:
                from core import refresh_lock
                locked = refresh_lock.acquire(uid)
                if not locked:
                    print("  SKIP %-10s 网关正在刷新该账号，本轮跳过" % name)
                    continue
            old_refresh = plain(session["auth"]["refreshToken"])
            data = do_refresh(old_refresh)
            now = int(time.time() * 1000)
            auth = session["auth"]
            auth["accessToken"] = data["accessToken"]
            auth["refreshToken"] = data["refreshToken"]
            auth["expiresAt"] = now + int(data["expiresIn"]) * 1000
            auth["refreshExpiresAt"] = now + int(data["refreshExpiresIn"]) * 1000
            auth["lastRefreshTime"] = now
            for k in ("expiresIn", "refreshExpiresIn"):
                if k in data:
                    auth[k] = int(data[k])
            atomic_write(path, session)

            # 同步网关池文件（明文）
            pool = os.path.join(POOL_DIR, "pool-%s.info" % uid[:8])
            if os.path.exists(pool):
                with open(pool, encoding="utf-8-sig") as f:
                    pool_data = json.load(f)
                # 跨进程单调性守卫：网关 401 被动刷新可能刚把新链写进池文件。
                # 若池里的 RT 已不是本次用来刷新的 old_refresh，说明别人更新了；
                # 本次结果源自旧 RT，不能回退覆盖，否则重新触发 12153 整链吊销。
                disk_rt = str((pool_data.get("auth") or {}).get("refreshToken") or "")
                if disk_rt and old_refresh and disk_rt != old_refresh:
                    disk_exp = (pool_data.get("auth") or {}).get("refreshExpiresAt")
                    if not isinstance(disk_exp, (int, float)) or disk_exp >= auth["refreshExpiresAt"]:
                        pool_note = "池已被网关刷新为更新令牌，跳过覆盖"
                    else:
                        pool_note = "池令牌较旧，同步覆盖"
                else:
                    pool_note = "池已同步"
                if pool_note in ("池已同步", "池令牌较旧，同步覆盖"):
                    pool_data["auth"].update({
                        "accessToken": data["accessToken"],
                        "refreshToken": data["refreshToken"],
                        "expiresAt": auth["expiresAt"],
                        "refreshExpiresAt": auth["refreshExpiresAt"],
                        "lastRefreshTime": now,
                    })
                    atomic_write(pool, pool_data)
            else:
                pool_note = "池文件不存在"
            print("  OK %-10s -> access %s / refresh %s；%s" % (
                name, fmt_ts(auth["expiresAt"]), fmt_ts(auth["refreshExpiresAt"]), pool_note))
        except Exception as e:
            failed += 1
            print("  FAIL %-10s %s: %s" % (name, type(e).__name__, str(e)[:120]))
            msg = str(e)
            if "12153" in msg or "revoked" in msg.lower() or "401" in msg:
                try:
                    if ROOT not in sys.path:
                        sys.path.insert(0, ROOT)
                    from core import health_probe as hp
                    if uid:
                        if "401" in msg:
                            hp.mark_auth_rejected(uid, "gateway401")
                        else:
                            kind = "12153" if "12153" in msg else (
                                "invalid_grant" if "invalid_grant" in msg.lower() else "revoked")
                            hp.mark_renew_dead(uid, kind)
                        hp._load()
                        hp._cache[uid] = {
                            "state": "revoked", "checked_at": time.time(),
                            "detail": "refreshToken 已被吊销，需重新登录",
                        }
                        hp._persist()
                except Exception:
                    pass
        finally:
            if locked:
                from core import refresh_lock
                refresh_lock.release(uid)

    if failed:
        print("\n%d 个账号刷新失败，需手动登录" % failed)
        sys.exit(1)
    print("\n完成。网关会自动热加载池文件（60 秒内）。")


if __name__ == "__main__":
    main()
