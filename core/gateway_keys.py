"""网关 API key 白名单（可选鉴权）。

设计要点：
- 配置文件不存在时完全不启用鉴权，保持本机现有行为不变。
- 配置文件存在但无启用 key 时同样放行（便于先建文件再逐步添加）。
- 每个 key 可单独限定允许的模型（models 白名单），兼容 Claude 假名/统一别名/平台前缀。
- 热加载：按 mtime 缓存，改文件无需重启网关。
- 可选放行公网隧道 Host：仅当 HUB_ALLOW_TUNNEL_HOST=1 时允许非本地 Host，
  用于 cloudflared 快速隧道转发（面板服务不设置该变量，仍保持本地限制）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any

from core.adapter import read_json

KEYS_FILE = Path(os.environ.get("HUB_GATEWAY_KEYS", str(Path(__file__).resolve().parent.parent / "config" / "gateway-keys.json")))
ALLOW_TUNNEL_HOST = os.environ.get("HUB_ALLOW_TUNNEL_HOST") == "1"

_CACHE_MTIME: float | None = None
_CACHE_DATA: dict[str, Any] | None = None


def _load() -> dict[str, Any]:
    """按文件修改时间热加载；返回归一化后的配置。"""
    global _CACHE_MTIME, _CACHE_DATA
    try:
        mtime = KEYS_FILE.stat().st_mtime
    except OSError:
        return {}
    if _CACHE_DATA is not None and _CACHE_MTIME == mtime:
        return _CACHE_DATA
    raw = read_json(KEYS_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    entries: dict[str, dict[str, Any]] = {}
    for item in raw.get("keys") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        models = item.get("models")
        if models is not None and (not isinstance(models, list) or not models):
            models = None
        entries[key] = {
            "name": str(item.get("name") or ""),
            "models": None if models is None else [str(m) for m in models],
        }
    data: dict[str, Any] = {
        "enabled": bool(raw.get("enabled", True)),
        "keys": entries,
    }
    _CACHE_MTIME, _CACHE_DATA = mtime, data
    return data


def auth_enabled() -> bool:
    """文件不存在或未启用时不需要鉴权。"""
    try:
        if not KEYS_FILE.exists():
            return False
    except OSError:
        return False
    return bool(_load().get("enabled"))


def _extract_token(headers: Any) -> str:
    """从 Authorization: Bearer / x-api-key / api-key 提取 key。"""
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    for name in ("x-api-key", "api-key"):
        v = (headers.get(name) or "").strip()
        if v:
            return v
    return ""


def _safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def authenticate(headers: Any) -> dict[str, Any] | None:
    """校验请求头中的 key，返回该 key 的配置；无鉴权/通过均返回 dict。

    返回 None 表示鉴权失败（调用方应回 401）。
    """
    data = _load()
    if not data.get("enabled"):
        return {}
    entries = data["keys"]
    if not entries:
        return {}
    token = _extract_token(headers)
    if not token:
        return None
    for key, info in entries.items():
        if _safe_equal(token, key):
            return info
    return None


def model_allowed(info: dict[str, Any], model: str) -> bool:
    """检查 key 是否可使用指定模型。未限制 models 时全部放行。

    白名单匹配同时考虑：客户端原名、Claude 别名归一化后的统一别名、
    白名单项归一化后的名字，以及显式平台前缀（platform/model）中的模型名。
    """
    allowed = info.get("models")
    if allowed is None:
        return True
    try:
        import hub
        norm = hub.normalize_alias
    except Exception:
        norm = lambda x: x  # noqa: E731
    candidates = {model, norm(model)}
    allowed_set = set(allowed)
    for item in allowed:
        allowed_set.add(norm(item))
    base = model.partition("/")[2]
    if base != model:
        candidates.add(base)
        candidates.add(norm(base))
    return bool(candidates & allowed_set)


def key_fingerprint(key: str) -> str:
    """日志用短指纹，避免打印明文 key。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
