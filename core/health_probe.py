"""登录态健康探测：真实鉴权调用上游，识别服务端会话吊销。

背景：WorkBuddy 的 accessToken 是 JWT，本地 expires_at 还有几周时，
上游也可能提前吊销整个会话（refresh 返回 code 12153 / session revoked）。
只看本地字段会把死号显示成「已登录」，直到签到或真实请求拿到 401 才暴露。

设计（参考 cli2api#616 / workbuddy2api-panel#296 的社区结论）：
- 用余额读接口做鉴权探测，不用 refresh 探测（refresh 会轮换 refreshToken，
  且探测本身不应改动令牌状态）。
- 超时/网络错误保留上次结论，不误报成「需重登」。
- 缓存 TTL 内不重复打上游，避免面板刷新造成请求放大。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .adapter import DATA_DIR
from .adapter import read_json, write_json

STATE_FILE = DATA_DIR / "health-probe.json"
TTL_SECONDS = 300.0  # 面板 10 秒刷新，5 分钟内复用探测结论
TIMEOUT_SECONDS = 8.0
BALANCE_URL = "https://copilot.tencent.com/billing/meter/get-user-resource-summary"

# 上游吊销信号：code 12153、invalid_grant、session revoked 等。
# 只匹配明确的吊销文本；普通 HTTP 错误不归类为吊销。
_REVOKED_RE = re.compile(
    r"12153|invalid_grant|session[\s_-]*revoked|refresh token revoked|"
    r"token is not valid|offline user session not found|登录态已失效",
    re.I,
)

_lock = threading.RLock()
_cache: dict[str, dict[str, Any]] = {}
_loaded = False

# 刷新令牌状态：区分「rt 死了但 access token 还能用」与「access token 已被明确拒绝」。
# 借鉴 workbuddy2api-panel 的 renew_dead / auth_rejected 语义：前者仍可选号跑量，
# 后者必须退出选号直到重登。与 health-probe.json 同文件、独立 key 前缀，便于统一持久化。
_RT_PREFIX = "rt:"
_RT_KINDS = ("revoked", "expired", "invalid_grant", "12153", "gateway401", "unknown")


def _rt_key(uid: str) -> str:
    return _RT_PREFIX + str(uid)


def mark_renew_dead(uid: str, kind: str = "unknown") -> str:
    """标记 refresh token 已失效但 access token 仍可用（仍能跑量，到期即断服）。

    kind 取 upstream 判词，供面板区分「等窗口重登」还是「彻底废了」。
    """
    if kind not in _RT_KINDS:
        kind = "unknown"
    with _lock:
        _load()
        key = _rt_key(uid)
        old = _cache.get(key) or {}
        rec = {"state": "renew_dead", "kind": kind,
               "checked_at": old.get("checked_at") or time.time()}
        _cache[key] = rec
        _persist()
        return str(rec["checked_at"])


def mark_auth_rejected(uid: str, kind: str = "gateway401") -> str:
    """标记 access token 已被上游明确拒绝：完全不可用，必须重登。

    与 renew_dead 互斥——信号更严重，覆盖前者；重登后由 clear_account_state 清除。
    """
    if kind not in _RT_KINDS:
        kind = "unknown"
    with _lock:
        _load()
        key = _rt_key(uid)
        rec = {"state": "auth_rejected", "kind": kind, "checked_at": time.time()}
        _cache[key] = rec
        _persist()
        return str(rec["checked_at"])


def account_state(uid: str) -> dict[str, Any]:
    """返回账号的刷新态：{state: ok|renew_dead|auth_rejected, kind, checked_at}。"""
    with _lock:
        _load()
        rec = _cache.get(_rt_key(uid)) or {}
        if rec.get("state") not in ("renew_dead", "auth_rejected"):
            return {"state": "ok"}
        return dict(rec)


def clear_account_state(uid: str) -> None:
    """重登/刷新成功后清除失效标记（磁盘同步清，避免 _load 再读回旧状态）。"""
    with _lock:
        _cache.pop(_rt_key(uid), None)
        try:
            data = read_json(STATE_FILE, {})
            if isinstance(data, dict):
                data.pop(_rt_key(uid), None)
                write_json(STATE_FILE, data, backup=True)
        except (OSError, ValueError):
            pass


def _load() -> None:
    """每次都读盘：refresh-accounts.py 是独立进程，它写的吊销状态必须能被面板看到。

    只在内存里缓存会让外部写入的主号吊销状态一直不显示。文件很小（9 个号），
    读盘成本可忽略；TTL 探测缓存仍在 probe_account 里生效，不会放大上游请求。
    """
    global _loaded, _cache
    with _lock:
        data = read_json(STATE_FILE, {})
        if isinstance(data, dict) and data:
            # 以磁盘为准：外部进程（保活脚本）写的吊销状态优先
            _cache = data
        _loaded = True


def _persist() -> None:
    with _lock:
        write_json(STATE_FILE, _cache, backup=True)


def classify(status: int, body: str) -> str:
    """返回 ok / revoked / unknown。只有明确信号才判 revoked。

    只解析 JSON 信封的 code/msg 字段（上游吊销信号就在那里），不对响应体做
    全文正则匹配——余额接口会返回 TotalCredits=12153 这类正常数字，全文匹配
    会把健康账号误判成需重登。
    """
    code, msg = "", ""
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            code = str(payload.get("code") or "")
            msg = str(payload.get("msg") or "")
    except (ValueError, TypeError):
        # 非 JSON 文本（如 "Offline user session not found"）没有信封结构，
        # 只能把它当作 msg 判断；但余额接口的正常数字不会走这里（那是 JSON）。
        msg = body[:240]
    signal = f"{code} {msg}"
    if status == 401:
        # 401 本身即会话无效；HTML 错误页没有 code/msg 也算吊销
        return "revoked"
    if status >= 300 or (code and code != "0"):
        # 非 200 或非成功码：只有明确吊销信号才归类 revoked
        return "revoked" if _REVOKED_RE.search(signal) else "unknown"
    if status == 200 and code in ("0", ""):
        # code=0 正常，但 msg 里明确写了吊销文本也算（上游有时这样返回）
        return "revoked" if _REVOKED_RE.search(msg) else "ok"
    return "unknown"


def probe_account(uid: str, token: str, intl: bool = False) -> dict[str, Any]:
    """探测单个账号。返回 {state, checked_at, detail}。

    state: ok | revoked | unknown。unknown 不覆盖上一次的明确结论。

    注意：这里刻意不探测 refreshToken。refresh 接口会轮换 RT，探测本身
    不能改变令牌状态——RT 的真实状态由 refresh-accounts.py 的保活结果
    暴露（失败即需重登），不在这里重复调用。
    """
    _load()  # 每次都读盘，外部保活脚本的吊销状态才能及时生效
    now = time.time()
    # rt: 前缀是刷新令牌状态，不与 AT 探测结果混用；探测结果按 uid 独立存放。
    with _lock:
        cached = _cache.get(uid) or {}
        if (cached.get("state") != "unknown"
                and now - float(cached.get("checked_at") or 0) < TTL_SECONDS):
            # 保活脚本写的 revoked 带新时间戳，不能被 AT 探测的 TTL 缓存盖掉
            return cached

    state, detail = "unknown", ""
    # 国际号必须打国际站余额接口（打国内站会 401 → 误判 revoked）；
    # 路径相同、UA 用 axios 抓包口径，与 workbuddy_data.fetch_credits 一致。
    url = ("https://www.workbuddy.ai/billing/meter/get-user-resource-summary"
           if intl else BALANCE_URL)
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "authorization": "Bearer " + token,
            "x-user-id": uid,
            "user-agent": "axios/1.16.1" if intl else "WorkBuddy",
            "x-domain": "www.workbuddy.ai" if intl else "www.workbuddy.cn",
            "content-type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            status, body = resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
    except Exception as exc:
        # 网络错误/超时：只记 unknown，保留旧结论
        detail = type(exc).__name__
        status, body = 0, ""

    state = classify(status, body)
    if state == "unknown" and not detail:
        detail = f"HTTP {status}" if status else "network error"

    with _lock:
        old = _cache.get(uid) or {}
        # unknown 不能把上次的明确结论冲掉（避免网络抖动误报）
        if state == "unknown" and old.get("state") in ("ok", "revoked"):
            return old
        # refresh 保活一旦确认 12153/session revoked，就是权威的「需重登」：
        # 此时 AT 靠 JWT 验签可能还能用，AT 探测返回 ok 也不能把吊销状态洗掉。
        # 只有重新登录后显式刷新（force_refresh）才能解除。
        if (old.get("state") == "revoked" and state == "ok"
                and "refreshToken" in str(old.get("detail") or "")):
            return old
        _cache[uid] = {"state": state, "checked_at": now, "detail": detail[:120]}
        _persist()
        return _cache[uid]


def snapshot() -> dict[str, dict[str, Any]]:
    _load()
    with _lock:
        out = {}
        for uid, v in _cache.items():
            v = dict(v)
            v["age_s"] = int(time.time() - float(v.get("checked_at") or 0))
            out[uid] = v
        return out


def force_refresh(uids: dict[str, str]) -> dict[str, dict[str, Any]]:
    """显式刷新（签到/重登后调用），忽略 TTL 并清除旧吊销状态。

    _load() 每次读盘会把文件里的旧 revoked 重新载入，所以只 pop 内存不够，
    必须把磁盘状态也删掉；否则重登后 AT 探测返回 ok 又会被「不洗掉吊销」
    守卫拦回，面板一直显示需重登。
    """
    with _lock:
        for uid in uids:
            # 只清 AT 探测态：rt: 前缀的 auth_rejected/renew_dead 是上游明确拒绝
            # 的刷新态，必须由重登/刷新成功路径 clear_account_state 显式解除，
            # 否则一次余额探测就能把已吊销账号放回网关选号池。
            _cache.pop(uid, None)
        # 同步清磁盘，避免下一次 _load() 重新载入旧状态
        try:
            data = read_json(STATE_FILE, {})
            if isinstance(data, dict):
                for uid in uids:
                    data.pop(uid, None)
                write_json(STATE_FILE, data, backup=True)
        except (OSError, ValueError):
            pass
    return {uid: probe_account(uid, token) for uid, token in uids.items()}
