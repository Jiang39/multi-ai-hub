"""WorkBuddy 设备授权登录：不碰桌面客户端，扫码/手机号登录后新增账号。

协议来自 workbuddy2api-panel 真机抓包（internal/loginsite + internal/panel/login.go）：
  POST /v2/plugin/auth/state?platform=workbuddy  → state + authUrl
  浏览器打开 authUrl，用户扫码或用手机号验证码完成登录
  GET  /v2/plugin/auth/token?state=<state>       → 轮询，code 11217 表示还在等
  GET  /v2/plugin/login/account?state=<state>    → 取 uid/nickname（带 Bearer）

与桌面客户端登录完全独立，不会退出/替换任何已登录账号。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

API = "https://copilot.tencent.com"
PLATFORM = "workbuddy"
UA = "WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.176.0"
DOMAIN = "www.workbuddy.cn"
VERSION = "5.11.3"
TTL_SECONDS = 300.0  # 一次登录会话 5 分钟
POLL_INTERVAL = 3.0

# 11217=RetryFetchToken / 11218=RetryFetchAccount，都表示「还没登完，继续轮询」
_PENDING_CODES = {11217, 11218}

_lock = threading.RLock()
_sessions: dict[str, dict[str, Any]] = {}


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    h = {
        "accept": "application/json, text/plain, */*",
        "user-agent": UA,
        "x-product": "SaaS",
        "x-request-id": uuid.uuid4().hex,
        "x-no-user-id": "true",
        "x-no-enterprise-id": "true",
        "x-no-department-info": "true",
    }
    if extra:
        h.update(extra)
    return h


def _request(method: str, url: str, headers: dict[str, str],
             body: bytes | None = None, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except Exception as e:
        return 0, {"code": -1, "msg": f"{type(e).__name__}: {str(e)[:120]}"}
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return status, {"code": -1, "msg": f"HTTP {status} 非 JSON 响应"}
    return status, payload if isinstance(payload, dict) else {"code": -1, "msg": "响应格式错误"}


def start() -> dict[str, Any]:
    """发起授权，返回 {state, url}。url 交给浏览器打开。"""
    url = f"{API}/v2/plugin/auth/state?platform={PLATFORM}"
    extra = {
        "content-type": "application/json",
        "x-domain": DOMAIN,
        "x-custom-channel-id": "unknown",
        "x-no-authorization": "true",
    }
    # 设备风控 token/nonce 可选：从官方客户端导出，环境变量注入
    dt = os.environ.get("CODEBUDDY_LOGIN_DEVICE_TOKEN", "")
    if dt:
        extra["x-device-token"] = dt
    status, payload = _request("POST", url, _headers(extra), b"{}")
    if status != 200 or payload.get("code") not in (0, None):
        return {"error": f"发起授权失败：HTTP {status} {str(payload.get('msg'))[:120]}"}
    data = payload.get("data") or {}
    state, auth_url = str(data.get("state") or ""), str(data.get("authUrl") or "")
    if not state or not auth_url:
        return {"error": "授权响应缺少 state 或 authUrl"}
    # 对齐官方：补 version / loginSessionId / ww_device_nonce
    parts = urllib.parse.urlsplit(auth_url)
    q = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    qd = dict(q)
    qd.setdefault("version", VERSION)
    if qd.get("platform", PLATFORM) == PLATFORM:
        qd.setdefault("loginSessionId", uuid.uuid4().hex)
        nonce = os.environ.get("CODEBUDDY_LOGIN_DEVICE_NONCE", "")
        if nonce:
            qd.setdefault("ww_device_nonce", nonce)
    auth_url = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(qd), parts.fragment))
    with _lock:
        _sessions[state] = {"created": time.time(), "url": auth_url}
        # 回收过期会话
        now = time.time()
        for k in [k for k, v in _sessions.items() if now - v["created"] > TTL_SECONDS]:
            _sessions.pop(k, None)
    return {"state": state, "url": auth_url}


def poll(state: str) -> dict[str, Any]:
    """轮询一次。返回 pending / ok / error。

    ok 时返回 accessToken/refreshToken/uid/nickname，由调用方落池。
    """
    with _lock:
        sess = _sessions.get(state)
    if not sess or time.time() - sess["created"] > TTL_SECONDS:
        return {"status": "error", "msg": "登录会话已过期，请重新发起"}
    if time.time() - sess["created"] < POLL_INTERVAL - 0.5:
        return {"status": "pending"}

    url = f"{API}/v2/plugin/auth/token?state={urllib.parse.quote(state)}"
    status, payload = _request("GET", url, _headers())
    code = payload.get("code")
    if code in _PENDING_CODES:
        return {"status": "pending"}
    if status != 200 or code not in (0, None):
        return {"status": "error", "msg": f"HTTP {status} code={code} {str(payload.get('msg'))[:120]}"}

    data = payload.get("data") or {}
    token = str(data.get("accessToken") or data.get("access_token") or "")
    refresh = str(data.get("refreshToken") or data.get("refresh_token") or "")
    if not token:
        return {"status": "error", "msg": "授权成功但未拿到 accessToken"}
    # 取账号信息
    acct_url = f"{API}/v2/plugin/login/account?state={urllib.parse.quote(state)}"
    astatus, apayload = _request("GET", acct_url, _headers({
        "x-domain": DOMAIN,
        "authorization": "Bearer " + token,
    }))
    uid, nickname, uin = "", "", ""
    if astatus == 200 and isinstance(apayload.get("data"), dict):
        ad = apayload["data"]
        uid = str(ad.get("uid") or ad.get("userId") or ad.get("id") or "")
        nickname = str(ad.get("nickname") or ad.get("name") or "")
        # uin 是网关冷却/限流矩阵的键，尽量从 account 接口取
        uin = str(ad.get("uin") or ad.get("user_id") or ad.get("phone") or "")
    if not uid:
        # 兜底：从 JWT payload 取 uid
        try:
            seg = token.split(".")[1]
            seg += "=" * (-len(seg) % 4)
            claims = json.loads(__import__("base64").urlsafe_b64decode(seg))
            uid = str(claims.get("uid") or claims.get("sub") or claims.get("userId") or "")
        except Exception:
            pass
    if not uid:
        return {"status": "error", "msg": "拿到令牌但无法确定账号 uid"}

    with _lock:
        _sessions.pop(state, None)
    return {
        "status": "ok", "uid": uid, "nickname": nickname, "uin": uin,
        "accessToken": token, "refreshToken": refresh,
        "expiresIn": int(data.get("expiresIn") or 0),
        "refreshExpiresIn": int(data.get("refreshExpiresIn") or 0),
    }
