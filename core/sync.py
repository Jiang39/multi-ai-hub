"""统一账号纳管：扫描各平台当前/历史账号，自动加入签到与网关池。

设计要点：
- 桌面客户端同一时刻只保存一个登录态，所以「当前登录」不能代表全部账号。
  以 当前登录态 + 历史签到快照 + 网关池文件 的并集为准，按 uid 去重。
- WorkBuddy：未 bind 的 uid 用 pool 快照 bind 进签到脚本；同时确保网关池
  文件和 config.extraFiles 覆盖所有 uid。
- 其它 5 家：登录态即当前账号，网关/面板天然自动识别；这里只做清单报告，
  并把「可签到」的账号纳入统一签到调度（由 hub.py checkin 执行）。
- 全程不打印令牌；只输出 uid 前缀、别名与动作。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

from .adapter import DATA_DIR, read_json, write_json

ROOT = Path(__file__).resolve().parent.parent
POOL_DIR = ROOT / "runtime" / "pool"
CONFIG_FILE = ROOT / "config" / "workbuddy-gateway.json"
SIGNIN_DIR = ROOT / "signin"
SIGNIN_SCRIPT = SIGNIN_DIR / "signin.py"
REGISTRY_FILE = SIGNIN_DIR / "accounts" / "accounts.json"


def _signin_module() -> Any:
    spec = importlib.util.spec_from_file_location("hub_signin", SIGNIN_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_sessions() -> list[tuple[str, dict[str, Any]]]:
    """返回 [(来源标签, session)]，session 含 auth/account，不含对外输出。"""
    found: list[tuple[str, dict[str, Any]]] = []
    sg = _signin_module()
    # 1. 历史签到快照（已 bind 的账号）
    try:
        reg = sg.load_registry()
        for entry in reg.get("accounts", []):
            path = sg.credential_path(entry)
            if Path(path).exists():
                found.append((f"快照:{entry['name']}", sg.load_session(path)))
    except Exception:
        pass
    # 2. 网关池文件（含只存在于池里的号，如第 5/6 号）
    for p in sorted(POOL_DIR.glob("pool-*.info")):
        try:
            found.append((f"池:{p.stem[5:13]}", json.loads(p.read_text(encoding="utf-8-sig"))))
        except (OSError, ValueError):
            continue
    # 3. 客户端当前登录
    try:
        auth_file, _ = sg.find_auth_file()
        if auth_file and Path(auth_file).exists():
            found.append(("客户端当前登录", sg.load_session(auth_file)))
    except Exception:
        pass
    return found


def _plain_token(sg: Any, value: Any) -> str | None:
    if isinstance(value, str) and "wbEncrypted" not in value:
        return value
    if value is None:
        return None
    try:
        helper = sg._run_auth_helper(sg.find_workbuddy_runtime(),
                                     {"operation": "decrypt", "value": value})
        return helper.get("accessToken")
    except Exception:
        return None


def _pool_payload(sg: Any, session: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    auth = session.get("auth") or {}
    acct = session.get("account") or {}
    uid = acct.get("uid") or auth.get("uid")
    if not uid:
        return None
    payload = {
        "account": {"uid": uid, "nickname": acct.get("nickname"), "uin": acct.get("uin")},
        "auth": {
            "accessToken": _plain_token(sg, auth.get("accessToken")),
            "refreshToken": _plain_token(sg, auth.get("refreshToken")),
            "expiresAt": auth.get("expiresAt"),
            "refreshExpiresAt": auth.get("refreshExpiresAt"),
            "domain": auth.get("domain"),
        },
    }
    if not payload["auth"]["accessToken"]:
        return None
    return str(uid), payload


def sync_workbuddy() -> dict[str, Any]:
    """把 WorkBuddy 所有已知账号纳管进签到快照与网关池。返回变更报告。"""
    sg = _signin_module()
    sessions = _load_sessions()
    # 按 uid 去重，取 refresh 有效期更长的那份
    by_uid: dict[str, dict[str, Any]] = {}
    for label, session in sessions:
        got = _pool_payload(sg, session)
        if not got:
            continue
        uid, pool = got
        old = by_uid.get(uid)
        old_exp = (old["auth"].get("refreshExpiresAt") or 0) if old else 0
        new_exp = pool["auth"].get("refreshExpiresAt") or 0
        if old and old_exp >= new_exp:
            continue
        by_uid[uid] = pool

    report: dict[str, Any] = {"workbuddy": {"found": len(by_uid), "pool_written": [],
                                            "bind_added": [], "bind_skipped": []}}

    # 1. 写网关池文件（含 uid 前缀标记）
    POOL_DIR.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for uid, pool in by_uid.items():
        short = uid[:8]
        path = POOL_DIR / f"pool-{short}.info"
        path.write_text(json.dumps(pool, ensure_ascii=False, indent=2), encoding="utf-8")
        written.append(f"runtime/pool/{path.name}")
    report["workbuddy"]["pool_written"] = [w.split("/")[-1] for w in written]

    # 2. 更新 config.extraFiles（相对路径，指向新框架内）
    cfg = read_json(CONFIG_FILE, {})
    cfg.setdefault("accounts", {})["extraFiles"] = sorted(written)
    write_json(CONFIG_FILE, cfg)

    # 3. bind 未纳管的 uid 进签到脚本
    try:
        reg = sg.load_registry()
        bound_uids = {str(a.get("uid")) for a in reg.get("accounts", [])}
    except Exception:
        bound_uids = set()
    for uid, pool in by_uid.items():
        if uid in bound_uids:
            report["workbuddy"]["bind_skipped"].append(uid[:8])
            continue
        short = uid[:8]
        # 账号名用 uid 前缀，稳定且可读
        name = f"wb-{short}"
        source = POOL_DIR / f"pool-{short}.info"
        try:
            sg.bind_account(name, source=source, force=False)
            report["workbuddy"]["bind_added"].append({"name": name, "uid": short})
        except Exception as e:
            report["workbuddy"]["bind_added"].append(
                {"name": name, "uid": short, "error": str(e)[:120]})
    return report


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """原子写 JSON，避免客户端/网关读到半个文件。临时名含 pid+uuid 防并发踩踏。"""
    import os
    import uuid
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.sync.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _newer(a: Any, b: Any) -> bool:
    """a 的 refreshExpiresAt 是否严格新于 b（毫秒时间戳）。"""
    av = a.get("refreshExpiresAt") if isinstance(a, dict) else None
    bv = b.get("refreshExpiresAt") if isinstance(b, dict) else None
    av = av if isinstance(av, (int, float)) else 0
    bv = bv if isinstance(bv, (int, float)) else 0
    return av > bv


def _should_sync_token(client_auth: Any, existing_auth: Any) -> bool:
    """客户端令牌是否应覆盖已有令牌。

    只在客户端 refreshExpiresAt 不早于已有令牌、且 accessToken/refreshToken 不同才覆盖；
    避免旧客户端登录态把池里更新的令牌打回去（会造成 401 登录失效）。
    """
    c = client_auth if isinstance(client_auth, dict) else {}
    e = existing_auth if isinstance(existing_auth, dict) else {}
    if _newer(e, c):
        return False  # 已有令牌更新，绝不回退
    c_access = c.get("accessToken")
    e_access = e.get("accessToken")
    c_refresh = c.get("refreshToken")
    e_refresh = e.get("refreshToken")
    # access 相同且 refresh 也没变（或客户端没有 refresh）才跳过；
    # 只轮换 refresh token 时也必须覆盖，否则旧 refresh 到期后 401。
    if c_access and c_access == e_access and (not c_refresh or c_refresh == e_refresh):
        return False
    return bool(c_access or c_refresh)


def _sync_one_client_session(sg: Any, client: dict[str, Any],
                             report: dict[str, Any]) -> None:
    """把一个客户端登录态的新令牌同步到对应网关池和签到快照。"""
    got = _pool_payload(sg, client)
    if not got:
        return
    uid, payload = got
    short = uid[:8]
    cauth = client.get("auth") or {}
    client_access = payload["auth"]["accessToken"]
    client_refresh = payload["auth"]["refreshToken"]

    # 1) 网关池
    pool_path = POOL_DIR / f"pool-{short}.info"
    if pool_path.exists():
        try:
            pool = json.loads(pool_path.read_text(encoding="utf-8-sig"))
            pa = pool.get("auth") or {}
            if _should_sync_token(cauth, pa):
                pa["accessToken"] = client_access
                pa["refreshToken"] = client_refresh
                for k in ("expiresAt", "refreshExpiresAt", "domain"):
                    if k in cauth:
                        pa[k] = cauth[k]
                pool["auth"] = pa
                _atomic_write_json(pool_path, pool)
                report["synced"].append(f"pool:{short}")
            else:
                report["skipped"].append(f"pool:{short}(已是最新)")
        except Exception as e:
            report["errors"].append(f"池写入失败 {short}: {type(e).__name__}")
    else:
        report["skipped"].append(f"pool:{short}(不存在)")

    # 2) 签到快照：找 uid 匹配的已绑定账号
    try:
        reg = sg.load_registry()
        accounts = reg.get("accounts", [])
    except Exception:
        accounts = []
    found_snapshot = False
    for entry in accounts:
        if str(entry.get("uid")) != uid:
            continue
        found_snapshot = True
        snap_path = Path(sg.credential_path(entry))
        if not snap_path.exists():
            continue
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8-sig"))
            sa = snap.get("auth") or {}
            if _should_sync_token(cauth, sa):
                sa["accessToken"] = client_access
                sa["refreshToken"] = client_refresh
                for k in ("expiresAt", "refreshExpiresAt", "expiresIn",
                          "refreshExpiresIn", "lastRefreshTime", "tokenType",
                          "sessionState", "domain"):
                    if k in cauth:
                        sa[k] = cauth[k]
                snap["auth"] = sa
                _atomic_write_json(snap_path, snap)
                report["synced"].append(f"snapshot:{entry.get('name', short)}")
            else:
                report["skipped"].append(f"snapshot:{entry.get('name', short)}(已是最新)")
        except Exception as e:
            report["errors"].append(f"快照写入失败 {short}: {type(e).__name__}")
    if not found_snapshot:
        report["skipped"].append(f"snapshot:{short}(未绑定，可由 sync 纳管)")


def sync_client_session() -> dict[str, Any]:
    """把客户端所有已知登录态的新令牌同步到网关池和签到快照。

    遍历历史快照、网关池文件与桌面端当前登录态，按 uid 去重取 refresh
    有效期最新的那份。只覆盖不比目标更旧的令牌，不做令牌轮换。
    """
    sg = _signin_module()
    report: dict[str, Any] = {"synced": [], "skipped": [], "errors": []}
    try:
        sources: list[tuple[str, dict[str, Any]]] = []
        # 已绑定账号的快照（每个账号的最新客户端登录态来源）
        try:
            reg = sg.load_registry()
            for entry in reg.get("accounts", []):
                path = sg.credential_path(entry)
                if Path(path).exists():
                    sources.append((f"快照:{entry.get('name', '')}", sg.load_session(path)))
        except Exception:
            pass
        # 网关池文件（CLI 可能直接刷新写入池，必须作为来源参与去重取最新）
        for p in sorted(POOL_DIR.glob("pool-*.info")):
            try:
                sources.append((f"池:{p.stem[5:13]}", json.loads(p.read_text(encoding="utf-8-sig"))))
            except (OSError, ValueError):
                continue
        # 桌面端当前登录
        try:
            auth_file, _ = sg.find_auth_file()
            if auth_file and Path(auth_file).exists():
                sources.append(("客户端当前登录", sg.load_session(auth_file)))
        except Exception:
            pass
        if not sources:
            report["errors"].append("未找到客户端登录态")
            return report
        # 按 uid 去重，取 refreshExpiresAt 最新的那份
        by_uid: dict[str, dict[str, Any]] = {}
        for _label, session in sources:
            got = _pool_payload(sg, session)
            if not got:
                continue
            uid, _payload = got
            old = by_uid.get(uid)
            old_exp = ((old.get("auth") or {}).get("refreshExpiresAt") or 0) if old else 0
            new_exp = (session.get("auth") or {}).get("refreshExpiresAt") or 0
            if not isinstance(new_exp, (int, float)):
                new_exp = 0
            if old and old_exp >= new_exp:
                continue
            by_uid[uid] = session
        for session in by_uid.values():
            _sync_one_client_session(sg, session, report)
    except Exception as e:
        report["errors"].append(f"会话同步失败: {type(e).__name__}")
    return report


def sync_all(svc: Any) -> dict[str, Any]:
    """全平台纳管：WorkBuddy 做池+签到同步，其余平台报告当前账号。"""
    report = sync_workbuddy()
    platforms: dict[str, list[str]] = {}
    for platform, adapter in svc.adapters.items():
        if platform == "workbuddy":
            continue
        try:
            accts = adapter.discover_accounts()
            platforms[platform] = [f"{a.uid[:12]}({a.label})" for a in accts]
        except Exception as e:
            platforms[platform] = [f"发现失败:{str(e)[:60]}"]
    report["platforms"] = platforms
    report["note"] = ("其它平台登录态即当前账号，网关/面板自动识别；"
                      "签到由 hub.py checkin 统一调度。")
    return report
