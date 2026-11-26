"""按能力分级 + 会话粘性的多渠道路由（Anthropic / OpenAI 两端点共用）。

设计原则（来自实测 + qoder2api-hub / Agent2API 等成熟项目）：
- 不是按平台均摊，而是按请求特征分流：带 tools / 工具历史 / 图片 → 能力强的平台；纯文本 → 全平台 sticky。
- 显式 `平台/模型` 前缀永远优先，不自动改。
- 同一会话固定平台（保住 prompt caching），只在 429/限流/排队时才迁移并记住。
- 排队信号（qoder 10605/isQueued）不当成普通限流，要单独识别。
- 路由日志只记 session hash / 平台 / 模型 / 原因 / 结果与脱敏 token 计数，绝不记 prompt 或凭据。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
from pathlib import Path
from typing import Any, Iterable

from .adapter import ROOT

LOG_FILE = ROOT / "data" / "route-log.jsonl"
_SESSION_SALT = secrets.token_hex(16)  # 进程随机：外部无法离线反推 prompt
_LOG_LOCK = threading.Lock()


def enabled() -> bool:
    """自动路由开关：config/auto-route.json 或环境变量 AUTO_ROUTE，默认开启。"""
    import os
    env = os.environ.get("AUTO_ROUTE")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "off", "no")
    cfg = ROOT / "config" / "auto-route.json"
    if cfg.exists():
        try:
            d = json.loads(cfg.read_text(encoding="utf-8-sig"))
            if isinstance(d, dict) and "enabled" in d:
                return bool(d["enabled"])
        except (OSError, ValueError):
            pass
    return True

# 平台能力标签（基于 2026-11-25 实测，详见 issue/multi-ai-hub-autoroute-research.md）
def _capability(key: str, default: frozenset[str]) -> frozenset[str]:
    """允许 config/auto-route.json 覆盖能力集合；客户端升级后无需改代码即可调整路由池。"""
    try:
        cfg = ROOT / "config" / "auto-route.json"
        if cfg.exists():
            d = json.loads(cfg.read_text(encoding="utf-8-sig"))
            if isinstance(d, dict) and isinstance(d.get(key), list):
                return frozenset(str(x) for x in d[key])
    except (OSError, ValueError):
        pass
    return default


TOOL_CAPABLE = _capability("toolCapable", frozenset({"workbuddy", "xiaohuanxiong"}))
PLAIN_CAPABLE = _capability("plainCapable",
                            frozenset({"workbuddy", "xiaohuanxiong", "traework", "qwenwork", "qoder-intl"}))
NATIVE_SSE = frozenset({"workbuddy"})                          # 只有 WorkBuddy 原生返回 Anthropic SSE

# 排队/限流信号特征（迁移到其他平台）
_MIGRATE_HINTS = ("rate", "limit", "429", "overload", "isqueued", "10605", "resource_limit",
                  "retryafter", "queued", "unsupported", "unknown model", "service info not found")


def route_log(*, endpoint: str, session_hash: str, platform: str, model: str,
              reason: str, ok: bool, error_type: str = "", usage: dict[str, Any] | None = None) -> None:
    """追加一条脱敏路由记录；失败不影响主流程。"""
    rec = {"ts": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
           "endpoint": endpoint, "session": session_hash[:16], "platform": platform,
           "model": model, "reason": reason, "ok": bool(ok)}
    if error_type:
        rec["error_type"] = error_type[:60]
    if usage:
        # 只保留数值型 token/credit，供按平台成本统计聚合。
        for src, dst in (("prompt_tokens", "in"), ("completion_tokens", "out"),
                         ("credit", "credit")):
            v = usage.get(src)
            if isinstance(v, (int, float)):
                rec[dst] = v
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_LOCK:
            _rotate_log_if_needed()
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass




_ROTATE_MAX_BYTES = 5 * 1024 * 1024
_ROTATE_KEEP = 3


def _rotate_log_if_needed() -> None:
    """route-log 按大小轮转，与 gateway.log 口径一致（.1/.2，最多 3 份）。"""
    try:
        if not LOG_FILE.exists() or LOG_FILE.stat().st_size < _ROTATE_MAX_BYTES:
            return
        for i in range(_ROTATE_KEEP - 1, 0, -1):
            src = Path(f"{LOG_FILE}.{i}")
            if i == _ROTATE_KEEP - 1:
                if src.exists():
                    src.unlink()
                continue
            if src.exists():
                src.replace(f"{LOG_FILE}.{i + 1}")
        LOG_FILE.replace(f"{LOG_FILE}.1")
    except OSError:
        pass

def route_stats(limit: int = 50) -> dict[str, Any]:
    """路由统计：各平台调用/成功率 + 最近 N 条脱敏记录。"""
    per: dict[str, dict[str, Any]] = {}
    recent: list[dict[str, Any]] = []
    try:
        for log_path in (LOG_FILE, Path(f"{LOG_FILE}.1"), Path(f"{LOG_FILE}.2")):
            if not log_path.exists():
                continue
            for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                p = r.get("platform") or "?"
                slot = per.setdefault(p, {"calls": 0, "ok": 0, "fail": 0})
                slot["calls"] += 1
                if r.get("ok"):
                    slot["ok"] += 1
                else:
                    slot["fail"] += 1
                recent.append({k: r.get(k) for k in
                               ("ts", "endpoint", "platform", "model", "reason", "ok", "error_type")})
        recent.sort(key=lambda x: x.get("ts") or "")
        recent = recent[-limit:]
    except OSError:
        pass
    for v in per.values():
        v["rate"] = round(v["ok"] / v["calls"] * 100, 1) if v["calls"] else 0
    return {"platforms": per, "recent": recent, "ok": True}


def _first_user_text(messages: Any) -> str:
    """第一条非空 user 消息文本，作为整段对话的稳定 anchor。"""
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            text = c
        elif isinstance(c, list):
            text = " ".join(str(b.get("text") or "") for b in c
                            if isinstance(b, dict) and b.get("type") == "text")
        else:
            text = ""
        if text.strip():
            return text.strip()
    return ""


MAX_PREFIX_KEYS = 16  # 参考 qoder2api-hub 的 127 前缀，自用规模降到 16 足够


def session_hash(payload: dict[str, Any], header_session: str | None = None) -> str:
    """会话主键：稳定 ID > 第一条 user 消息 anchor（同一对话跨轮稳定，保住 prompt 缓存）。"""
    key = ""
    if header_session:
        key = "hdr:" + header_session
    if not key:
        meta = payload.get("metadata")
        if isinstance(meta, dict):
            for k in ("conversation_id", "conversationId", "user_id"):
                v = meta.get(k)
                if isinstance(v, str) and v.strip():
                    key = "meta:" + v.strip()
                    break
    if not key:
        anchor = _first_user_text(payload.get("messages"))
        key = "anchor:" + anchor if anchor else "anon:" + __import__("uuid").uuid4().hex
    return hashlib.sha256((_SESSION_SALT + "|" + key).encode("utf-8")).hexdigest()


def _user_texts(messages: Any) -> list[str]:
    """所有非空 user 消息文本，按出现顺序。"""
    out: list[str] = []
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            text = c
        elif isinstance(c, list):
            text = " ".join(str(b.get("text") or "") for b in c
                            if isinstance(b, dict) and b.get("type") == "text")
        else:
            text = ""
        if text.strip():
            out.append(text.strip())
    return out


def affinity_keys(payload: dict[str, Any], header_session: str | None = None) -> list[str]:
    """会话亲和候选键（从最具体到最宽泛），借鉴 qoder2api-hub 前缀 HMAC。

    - 有稳定 ID 时只有主键；
    - 无稳定 ID 时：最长前缀 → 最短前缀 → 第一句 anchor 主键。
    连续两轮共享至少 MAX_PREFIX_KEYS-1 个前缀键，话题突变/首句重复时也能区分会话。
    """
    primary = session_hash(payload, header_session)
    if header_session:
        return [primary]
    meta = payload.get("metadata")
    if isinstance(meta, dict) and any(isinstance(meta.get(k), str) and meta.get(k, "").strip()
                                      for k in ("conversation_id", "conversationId", "user_id")):
        return [primary]
    texts = _user_texts(payload.get("messages"))
    if not texts:
        return [primary]
    keys: list[str] = []
    recent = texts[-MAX_PREFIX_KEYS:]
    for k in range(len(recent), 0, -1):
        joined = "\x1f".join(recent[-k:])  # 最近 k 条，话题突变也能精确区分
        keys.append("pfx:" + hashlib.sha256(
            (_SESSION_SALT + "|" + joined).encode("utf-8")).hexdigest())
    keys.append(primary)
    return keys


def request_features(payload: dict[str, Any]) -> str:
    """判断请求特征，决定能力池：tools / images / plain。"""
    if isinstance(payload.get("tools"), list) and payload["tools"]:
        return "tools"
    # 历史里有 tool 调用也按 tools 处理（成熟项目的共识）
    for m in payload.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if m.get("tool_calls") or m.get("role") == "tool":
            return "tools"
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") in
                                       ("tool_result", "tool_use", "image") for b in c):
            return "tools"  # 图片也走能力强的平台（避免多模态在弱平台出错）
    return "plain"


def has_large_image(payload: dict[str, Any], threshold: int = 2 * 1024 * 1024) -> bool:
    """是否存在大 base64 图片。参考 Trae2api-cn：大图片失败不 fallback，避免重复传大 payload。"""
    for m in payload.get("messages") or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if not isinstance(c, list):
            continue
        for b in c:
            if not isinstance(b, dict):
                continue
            # Anthropic 格式：{type: image, source: {data: base64}}
            if b.get("type") == "image":
                src = b.get("source") or {}
                data = src.get("data") if isinstance(src, dict) else None
                if isinstance(data, str) and len(data) > threshold:
                    return True
            # OpenAI 格式：{type: image_url, image_url: {url: "data:...;base64,..."}}
            if b.get("type") == "image_url":
                iu = b.get("image_url") or {}
                url = iu.get("url") if isinstance(iu, dict) else None
                if isinstance(url, str) and ";base64," in url:
                    if len(url.split(";base64,", 1)[1]) > threshold:
                        return True
    return False


def filter_routes(routes: list[tuple[str, str]], feature: str,
                  logged: set[str] | None = None) -> list[tuple[str, str]]:
    """按请求特征与已登录平台过滤候选渠道，保持原顺序。"""
    allowed = TOOL_CAPABLE if feature == "tools" else PLAIN_CAPABLE
    out = [(p, m) for p, m in routes if p in allowed and (logged is None or p in logged)]
    return out or [(p, m) for p, m in routes if p in allowed] or list(routes)


def should_migrate(result: dict[str, Any]) -> bool:
    """是否应该迁移到其它平台。

    参考成熟网关：限流/排队/暂不可用（5xx、超时、连接失败、空内容）都换渠道；
    只有明确的认证/参数错误才停在原渠道（换平台也无用）。
    """
    err = result.get("error") if isinstance(result.get("error"), dict) else {}
    text = f"{err.get('type','')} {err.get('message','')}".lower()
    # 明确不可迁移：认证失败、参数错误、未知模型（换渠道也救不了）
    if any(h in text for h in ("invalid api key", "unauthorized", "401", "403",
                               "invalid_request", "unknown account")):
        return False
    # 排队信号单独识别
    if "isqueued" in text or "10605" in text or "resource_limit" in text:
        return True
    if any(h in text for h in _MIGRATE_HINTS):
        return True
    # transient 上游故障：5xx / 超时 / 连接失败 / 服务不可用 → 换渠道重试
    if any(h in text for h in ("500", "502", "503", "504", "5xx", "timeout", "timed out",
                               "connection", "connect", "unavailable", "bad gateway",
                               "upstream_error", "temporarily", "try again")):
        return True
    return False
