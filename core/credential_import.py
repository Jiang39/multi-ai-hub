"""从粘贴的令牌 JSON 导入账号（反代池 + 面板 + 签到 + 保活）。

复用 device_pool.install() 完成全部接入；这里只负责：
- 解析多种 JSON 形态（单对象 / 数组 / 包装层），兼容 access_token / accessToken、
  refresh_token / refreshToken、expires_at(秒) / expiresAt(毫秒)；
- 校验 uid/token 与时效，规范化成 device_pool.install() 要的 result；
- 保留原始 domain（www.codebuddy.cn / www.workbuddy.ai 等），不写死国内域。

凭据只在本机内存中流转，不输出、不记日志、不入仓库。
"""
from __future__ import annotations

import time
from typing import Any

from . import device_pool


def _first_of(d: dict, *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def _flatten(item: dict) -> dict:
    """兼容 {account:{...}, auth:{...}} 嵌套凭据文件：展平到顶层。

    网页/手机号登录导出的凭据文件把 uid/nickname 放在 account、token/domain/有效期
    放在 auth；历史扁平 JSON 顶层就有这些字段，不受影响。只补顶层缺失的键，
    不覆盖用户显式给出的值。
    """
    if not isinstance(item, dict):
        return item
    if _first_of(item, "uid", "user_id", "sub") and _first_of(item, "access_token", "accessToken"):
        return item  # 顶层已完整，无需展平
    out = dict(item)
    for key in ("account", "auth"):
        src = item.get(key)
        if isinstance(src, dict):
            for k, v in src.items():
                if k not in out or out[k] in (None, ""):
                    out[k] = v
    return out


def _unwrap(data: Any) -> list[dict]:
    """把粘贴内容归一成账号 dict 列表。支持单对象 / 数组 / {accounts:[...]} 及嵌套 account/auth。"""
    if isinstance(data, dict):
        for key in ("accounts", "data", "items"):
            v = data.get(key)
            if isinstance(v, list):
                return [_flatten(x) for x in v if isinstance(x, dict)]
            if isinstance(v, dict):
                return [_flatten(v)]
        return [_flatten(data)]
    if isinstance(data, list):
        return [_flatten(x) for x in data if isinstance(x, dict)]
    return []


def _as_ms(value: Any, now_ms: int) -> int:
    """expires_at 兼容秒 / 毫秒 / 字符串数字；没有则默认 28 天。"""
    if isinstance(value, (int, float)):
        v = int(value)
        return v * 1000 if v < 1e12 else v
    if isinstance(value, str) and value.strip():
        try:
            v = int(float(value.strip()))
            return v * 1000 if v < 1e12 else v
        except (ValueError, OverflowError):
            pass
    return now_ms + 28 * 86400 * 1000


def import_accounts(raw: Any) -> dict[str, Any]:
    """导入一个或多个账号。返回 {ok, imported:[...], errors:[...]}。"""
    items = _unwrap(raw)
    if not items:
        return {"ok": False, "error": "JSON 里没有可识别的账号对象", "imported": [], "errors": []}

    now_ms = int(time.time() * 1000)
    imported: list[dict[str, Any]] = []
    errors: list[str] = []
    for item in items:
        uid = str(_first_of(item, "uid", "user_id", "sub", default="") or "").strip()
        # 保留 token 原始类型：$wbEncrypted 信封是 dict，必须先解密再转字符串。
        # 早期版本在这里直接 str()，导致下面的 dict 分支永远为假、信封被当垃圾串导入。
        token_raw = _first_of(item, "access_token", "accessToken", default="")
        if isinstance(token_raw, dict):
            try:
                from . import workbuddy_native as wn
                token = wn._plain_token(token_raw)
            except Exception:
                token = None
            if not token:
                errors.append(f"{uid[:8]}: access_token 是加密信封且本机无法解密")
                continue
        else:
            token = str(token_raw or "").strip()
        if not uid or not token:
            errors.append("账号缺少 uid 或 access_token")
            continue
        exp_ms = _as_ms(_first_of(item, "expires_at", "expiresAt"), now_ms)
        rt_exp_ms = _as_ms(_first_of(item, "refresh_expires_at", "refreshExpiresAt"),
                           now_ms + 30 * 86400 * 1000)
        refresh_token = str(_first_of(item, "refresh_token", "refreshToken", default="") or "")
        # 已过期且无有效 refreshToken：拒绝导入，避免生成 1 秒有效期的僵尸账号。
        # 有 refreshToken 则允许（保活可能续期成功），在 errors 里提示用户留意。
        if exp_ms <= now_ms and not refresh_token:
            errors.append(f"{uid[:8]}: 凭据已过期且无 refreshToken，无法导入")
            continue
        # install() 用 expiresIn(秒) 反推绝对时间，这里把绝对时间换算成剩余秒。
        expires_in = max(1, int((exp_ms - now_ms) / 1000))
        refresh_expires_in = max(1, int((rt_exp_ms - now_ms) / 1000))
        nickname = str(_first_of(item, "nickname", "name", "preferred_username", default="") or "")
        domain = str(_first_of(item, "domain", default="") or "")
        result = {
            "uid": uid,
            "accessToken": token,
            "refreshToken": refresh_token,
            "expiresIn": expires_in,
            "refreshExpiresIn": refresh_expires_in,
            "nickname": nickname,
        }
        try:
            report = device_pool.install(result, label=nickname, domain=domain)
            if report.get("error"):
                errors.append(f"{uid[:8]}: {report['error']}")
            else:
                imported.append(report)
        except Exception as exc:
            errors.append(f"{uid[:8]}: 导入失败 {type(exc).__name__}: {str(exc)[:120]}")

    return {"ok": bool(imported), "imported": imported, "errors": errors}
