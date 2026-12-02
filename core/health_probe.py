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


def _load() -> None:
    global _loaded, _cache
    with _lock:
        if _loaded:
            return
        _loaded = True
        data = read_json(STATE_FILE, {})
        if isinstance(data, dict):
            _cache = data


def _persist() -> None:
    with _lock:
        write_json(STATE_FILE, _cache, backup=True)


def classify(status: int, body: str) -> str:
    """返回 ok / revoked / unknown。只有明确信号才判 revoked。"""
    if status == 200 and not _REVOKED_RE.search(body):
        return "ok"
    if _REVOKED_RE.search(body):
        return "revoked"
    if status == 401:
        return "revoked"
    return "unknown"


def probe_account(uid: str, token: str) -> dict[str, Any]:
    """探测单个账号。返回 {state, checked_at, detail}。

    state: ok | revoked | unknown。unknown 不覆盖上一次的明确结论。
    """
    _load()
    now = time.time()
    with _lock:
        cached = _cache.get(uid) or {}
        if (cached.get("state") != "unknown"
                and now - float(cached.get("checked_at") or 0) < TTL_SECONDS):
            return cached

    state, detail = "unknown", ""
    req = urllib.request.Request(
        BALANCE_URL,
        data=b"{}",
        method="POST",
        headers={
            "authorization": "Bearer " + token,
            "x-user-id": uid,
            "user-agent": "WorkBuddy",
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
        # unknown 不能把上次的 ok/revoked 冲掉（避免网络抖动误报）
        if state == "unknown" and old.get("state") in ("ok", "revoked"):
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
    """显式刷新（签到/重登后调用），忽略 TTL。"""
    with _lock:
        for uid in uids:
            _cache.pop(uid, None)
    return {uid: probe_account(uid, token) for uid, token in uids.items()}
