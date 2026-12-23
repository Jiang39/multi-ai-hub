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
SALT_FILE = ROOT / "data" / "session-salt.json"
_LOG_LOCK = threading.Lock()


def is_device_blob(value: str) -> bool:
    """判断 user_id 是否是设备信息 JSON/类 JSON（而非稳定会话 ID）。

    Claude Code / cc-switch 实测把 user_id 设成含 device_id 的设备 JSON，
    每个请求都相同——若拿它当会话键，所有请求会 hash 到同一个账号，
    造成「穷号被打爆、富号闲置」。这类值必须跳过，由调用方回退到消息锚点。
    """
    s = value.strip()
    if not s:
        return True
    if s[0] in ("{", "["):
        return True
    return "device_id" in s or "deviceId" in s or '"' in s


def _salt_config() -> tuple[bool, str]:
    """读取 salt 持久化配置：返回 (persist, file_path_override)。

    sessionSaltPersist: false 退回旧的「每进程随机」行为；默认 true 落盘，
    让 session hash 跨重启稳定（这正是本能力的价值）。
    """
    import os
    env = os.environ.get("SESSION_SALT_PERSIST")
    persist = True
    path = ""
    try:
        cfg = ROOT / "config" / "auto-route.json"
        if cfg.exists():
            d = json.loads(cfg.read_text(encoding="utf-8-sig"))
            if isinstance(d, dict):
                persist = bool(d.get("sessionSaltPersist", True))
                path = str(d.get("sessionSaltFile") or "")
    except (OSError, ValueError):
        pass
    if env is not None:
        persist = env.strip().lower() not in ("0", "false", "off", "no")
    return persist, path


def _load_or_create_session_salt() -> str:
    """加载落盘 salt（不存在则生成并原子写）；关闭持久化时退回进程随机。"""
    persist, path_override = _salt_config()
    target = Path(path_override) if path_override else SALT_FILE
    if persist:
        try:
            if target.exists():
                d = json.loads(target.read_text(encoding="utf-8"))
                salt = str(d.get("salt") or "")
                if salt and all(c in "0123456789abcdefABCDEF" for c in salt):
                    return salt
        except (OSError, ValueError):
            pass
        salt = secrets.token_hex(16)
        tmp = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f"{target.name}.{__import__('os').getpid()}.tmp")
            tmp.write_text(json.dumps({"salt": salt}), encoding="utf-8")
            try:
                tmp.chmod(0o600)  # POSIX 收紧权限；Windows 继承目录权限
            except OSError:
                pass
            tmp.replace(target)
        except OSError:
            pass
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        return salt
    return secrets.token_hex(16)


_SESSION_SALT = _load_or_create_session_salt()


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


# 本项目只保留 WorkBuddy 一条渠道；能力池保留结构以便配置驱动，但默认只有它。
DEFAULT_TOOL_CAPABLE = frozenset({"workbuddy"})
DEFAULT_PLAIN_CAPABLE = frozenset({"workbuddy"})
NATIVE_SSE = frozenset({"workbuddy"})


class RouteConfig:
    """一次热加载的不可变快照；请求链路全程引用它，避免并发改全局导致选路漂移。"""

    __slots__ = ("enabled", "tool_capable", "plain_capable", "stream_mode", "loaded_at")

    def __init__(self, enabled: bool, tool_capable: frozenset[str],
                 plain_capable: frozenset[str], stream_mode: str, loaded_at: float) -> None:
        object.__setattr__(self, "enabled", enabled)
        object.__setattr__(self, "tool_capable", tool_capable)
        object.__setattr__(self, "plain_capable", plain_capable)
        object.__setattr__(self, "stream_mode", stream_mode)
        object.__setattr__(self, "loaded_at", loaded_at)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("RouteConfig 不可修改")


METRICS_STATE_FILE = ROOT / "data" / "metrics-state.json"
_METRICS_LOCK = threading.Lock()


def _write_metrics_state(counters: dict[str, Any], loaded_at: float, enabled: bool = True) -> None:
    """网关写累计计数/配置加载时间/自动路由开关，供面板 /api/metrics 读取。

    进程内加锁避免并发 reload 与 route_log 互相覆盖；跨进程用 pid 唯一临时名 + replace，
    避免半文件被读到。
    """
    with _METRICS_LOCK:
        tmp = None
        try:
            METRICS_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = METRICS_STATE_FILE.with_name(
                f"{METRICS_STATE_FILE.name}.{__import__('os').getpid()}.{__import__('uuid').uuid4().hex}.tmp")
            tmp.write_text(json.dumps({"counters": counters, "config_loaded_at": loaded_at,
                                       "enabled": bool(enabled)}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(METRICS_STATE_FILE)
        except OSError:
            pass
        finally:
            # 写入/替换失败时 tmp 会残留（历史上积累过 458 个），必须清理。
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


def _load_config() -> RouteConfig:
    """只读 config/auto-route.json 构造一份新快照。"""
    tool = _capability("toolCapable", DEFAULT_TOOL_CAPABLE)
    plain = _capability("plainCapable", DEFAULT_PLAIN_CAPABLE)
    stream_mode = ""
    cfg = ROOT / "config" / "auto-route.json"
    if cfg.exists():
        try:
            d = json.loads(cfg.read_text(encoding="utf-8-sig"))
            if isinstance(d, dict):
                stream_mode = str(d.get("streamMode") or "")
        except (OSError, ValueError):
            pass
    return RouteConfig(enabled(), tool, plain, stream_mode, __import__("time").time())


_CONFIG: RouteConfig = _load_config()
_COUNTERS: dict[str, Any] = {}


def reload_config() -> RouteConfig:
    """热加载配置：返回不可变快照。

    只有配置内容真正变化时才写 metrics 状态文件——网关每请求都会调用本函数，
    无条件写盘会让每次请求多一次全量序列化+原子替换（Windows 上尤其明显）。
    """
    global _CONFIG
    new = _load_config()
    old = _CONFIG
    signature = lambda c: (c.enabled, c.tool_capable, c.plain_capable, c.stream_mode)
    if old is None or signature(old) != signature(new):
        _CONFIG = new
        _write_metrics_state(_COUNTERS, new.loaded_at, new.enabled)
    return _CONFIG


def current_config() -> RouteConfig:
    """返回当前生效的不可变快照，请求链路取一次后全程复用。"""
    return _CONFIG


def config_snapshot() -> dict[str, Any]:
    """只读返回最近一次热加载配置的字典视图（供面板/自检展示）。"""
    c = _CONFIG
    return {"enabled": c.enabled, "streamMode": c.stream_mode,
            "toolCapable": sorted(c.tool_capable), "plainCapable": sorted(c.plain_capable),
            "__loaded": c.loaded_at}


def counters_snapshot() -> dict[str, Any]:
    """读取网关持久化的单调累计计数（不随日志轮转回退）。"""
    try:
        if METRICS_STATE_FILE.exists():
            d = json.loads(METRICS_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except (OSError, ValueError):
        pass
    return {"counters": {}, "config_loaded_at": 0, "enabled": _CONFIG.enabled}


# 排队/限流信号特征（迁移到其他平台）
_MIGRATE_HINTS = ("rate", "limit", "429", "overload", "isqueued", "10605", "resource_limit",
                  "retryafter", "queued", "unsupported", "unknown model", "service info not found")

# 上游瞬时故障特征（5xx / 超时 / 连接失败）：换渠道有意义
_TRANSIENT_HINTS = ("500", "502", "503", "504", "5xx", "timeout", "timed out", "connection",
                    "connect", "unavailable", "bad gateway", "upstream_error",
                    "temporarily", "try again")

# 账号级鉴权失效/风控：换渠道也救不了，需重新登录或等风控解除。
# 11140（"account has been restricted due to unusual activity"）是上游账号级风控，
# 归 ACCOUNT 才不会被当成 REQUEST 直接放走。只认独特子串：裸 "request illegal" /
# "restricted" 太宽，会把 400 参数错误误判为账号级、进而罚健康账号。
_ACCOUNT_HINTS = ("invalid api key", "unauthorized", "401", "session revoked",
                  "invalid_grant", "登录态失效", "登录态已失效", "authentication_error",
                  "unknown account", "11140", "unusual activity",
                  "account has been restricted", "账号受限", "账号异常")

# 请求级错误：参数/内容问题，换渠道无意义
_REQUEST_HINTS = ("invalid_request", "403", "413", "422", "sensitive", "content moderation",
                  "内容审核", "敏感词", "参数错误", "bad request")


class ErrorClass:
    """错误三级分类，供网关/面板决定「换号、换渠道还是直接返回」。"""

    ACCOUNT = "account"   # 账号鉴权失效 → 需重登，换号/换渠道无意义
    REQUEST = "request"   # 请求/参数错误 → 直接返回，不罚账号、不迁移
    EDGE = "edge"         # 限流/排队/上游瞬时故障 → 可迁移/冷却
    UNKNOWN = "unknown"   # 无法判断 → 保持旧行为


def classify_error(result: dict[str, Any], status: int | str | None = None,
                   message: str = "") -> str:
    """把一次失败归类为 account / request / edge / unknown。

    保守策略：只显式列出 REQUEST 与 ACCOUNT 的明确信号，其余沿用
    `_MIGRATE_HINTS` / `_TRANSIENT_HINTS` 的旧判定，确保 `should_migrate`
    的既有行为不变。返回字符串常量，便于写入 route_log.error_type 观测。
    """
    err = result.get("error") if isinstance(result.get("error"), dict) else {}
    if not message:
        message = f"{err.get('type', '')} {err.get('message', '')}"
    text = str(message).lower()
    if status is None:
        status = err.get("status") or err.get("code") or result.get("status")
    try:
        code = int(status) if status is not None else None
    except (TypeError, ValueError):
        code = None

    # 11140 是上游账号级风控码（request illegal / restricted），必须先于 403 REQUEST 判断。
    if code == 401 or code == 11140 or any(h in text for h in _ACCOUNT_HINTS):
        return ErrorClass.ACCOUNT
    if code in (400, 403, 413, 422) or any(h in text for h in _REQUEST_HINTS):
        return ErrorClass.REQUEST
    if code == 429 or (code is not None and code >= 500) \
            or any(h in text for h in _MIGRATE_HINTS) \
            or any(h in text for h in _TRANSIENT_HINTS):
        return ErrorClass.EDGE
    return ErrorClass.UNKNOWN



def route_log(*, endpoint: str, session_hash: str, platform: str, model: str,
              reason: str, ok: bool, error_type: str = "", usage: dict[str, Any] | None = None,
              request_id: str = "") -> None:
    """追加一条脱敏路由记录；失败不影响主流程。"""
    rec = {"ts": __import__("time").strftime("%Y-%m-%dT%H:%M:%S"),
           "level": "INFO" if ok else "ERROR",
           "endpoint": endpoint, "session": session_hash[:16], "platform": platform,
           "request_id": request_id[:32],
           "model": model, "reason": reason, "ok": bool(ok)}
    if error_type:
        rec["error_type"] = error_type[:60]
    if usage:
        # 只保留数值型 token/credit，供按平台成本统计聚合。
        # 适配器与 WorkBuddy 原生层的 usage 键名不同（prompt_tokens/completion_tokens
        # 与 prompt/completion），两种都要认，否则 WB 的 in/out 恒为空。
        for src, dst in (("prompt_tokens", "in"), ("prompt", "in"),
                         ("completion_tokens", "out"), ("completion", "out"),
                         ("credit", "credit")):
            v = usage.get(src)
            if isinstance(v, (int, float)) and dst not in rec:
                rec[dst] = v
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _LOG_LOCK:
            _rotate_log_if_needed()
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            # 单调累计计数：不随日志轮转回退，供 /api/metrics 的 counter 使用。
            slot = _COUNTERS.setdefault(platform, {"calls": 0, "ok": 0, "fail": 0})
            slot["calls"] += 1
            slot["ok" if ok else "fail"] += 1
            _write_metrics_state(_COUNTERS, _CONFIG.loaded_at, _CONFIG.enabled)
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
            # user_id 若是设备信息 JSON（cc-switch/Claude Code 实测），不能当会话键，
            # 否则所有请求 hash 到同一账号。优先真正的会话 ID，跳过设备 blob。
            for k in ("conversation_id", "conversationId"):
                v = meta.get(k)
                if isinstance(v, str) and v.strip():
                    key = "meta:" + v.strip()
                    break
            if not key:
                uid = meta.get("user_id")
                if isinstance(uid, str) and uid.strip() and not is_device_blob(uid):
                    key = "meta:" + uid.strip()
    if not key:
        anchor = _first_user_text(payload.get("messages"))
        key = "anchor:" + anchor if anchor else "anon:" + __import__("uuid").uuid4().hex
    return hashlib.sha256((_SESSION_SALT + "|" + key).encode("utf-8")).hexdigest()


def release_session(session_key: str | Iterable[str], model: str | None = None) -> int:
    """显式释放会话亲和绑定（跨所有 router + 磁盘 sticky.json）。

    传入 session_hash 或 affinity_keys 返回的键列表；model 指定时只清该模型
    的 per-model 绑定。返回值是被删除的绑定数。用于面板「释放会话绑定」按钮。
    """
    from . import route_policy as rp
    raw_keys = ({session_key} if isinstance(session_key, str)
                else set(session_key or []))
    if not raw_keys:
        return 0
    removed = 0
    model_suffix = f"|model:{model}" if model else None

    def matches(cache_key: str) -> bool:
        # cache_key 形如 f"{key}|{routes}" 或 f"{key}|{routes}|model:{model}"；
        # key 是 hash/前缀 hash，直接按前缀匹配，兼容两种格式。
        prefix_match = any(cache_key == rk or cache_key.startswith(rk + "|")
                           for rk in raw_keys)
        if not prefix_match:
            return False
        if model_suffix:
            return cache_key.endswith(model_suffix)
        return True

    with rp._STICKY_LOCK:
        routers = list(rp._STICKY_ROUTERS.values())
    for router in routers:
        with router._lock:
            for ck in [k for k in router._sticky if matches(k)]:
                router._sticky.pop(ck, None)
                removed += 1

    # 磁盘：以当前文件为准删除，避免覆盖其它进程的绑定
    with rp._STICKY_LOCK:
        data = rp._load_sticky()
        remaining = {k: v for k, v in data.items() if not matches(k)}
        removed += len(data) - len(remaining)
        rp._PERSISTED_STICKY.clear()
        rp._PERSISTED_STICKY.update(remaining)
        tmp = None
        try:
            rp.STICKY_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = rp.STICKY_FILE.with_name(
                f"{rp.STICKY_FILE.name}.{__import__('os').getpid()}.tmp")
            tmp.write_text(json.dumps(remaining, ensure_ascii=False), encoding="utf-8")
            tmp.replace(rp.STICKY_FILE)
        except OSError:
            pass
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
    return removed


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
    # 稳定 ID 才能只用主键；设备 blob 形式的 user_id 不是稳定 ID（与 session_hash
    # 判定保持一致），应继续走下面的前缀键逻辑，话题变化时才能复用会话亲和。
    stable_id = False
    if isinstance(meta, dict):
        for k in ("conversation_id", "conversationId"):
            v = meta.get(k)
            if isinstance(v, str) and v.strip():
                stable_id = True
                break
        if not stable_id:
            uid = meta.get("user_id")
            if isinstance(uid, str) and uid.strip() and not is_device_blob(uid):
                stable_id = True
    if stable_id:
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
    """是否存在大 base64 图片。大图片失败不 fallback，避免重复传大 payload。"""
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
                  logged: set[str] | None = None, *,
                  config: "RouteConfig | None" = None,
                  exclude: set[str] | None = None) -> list[tuple[str, str]]:
    """按请求特征与已登录平台过滤候选渠道，保持原顺序。

    - config：一次请求取一次的不可变配置快照；None 时退回当前快照。
    - exclude：显式剔除的平台（如平台级熔断）；即使回退也不放回来。
    - 回退只取消 logged 限制，不放宽能力池，也不绕过 exclude。
    """
    cfg = config or _CONFIG
    allowed = cfg.tool_capable if feature == "tools" else cfg.plain_capable
    excluded = exclude or set()
    out = [(p, m) for p, m in routes
           if p in allowed and p not in excluded and (logged is None or p in logged)]
    if out:
        return out
    # 没有已登录/可用的候选时，退回全部能力池，但仍尊重能力池与熔断排除。
    return [(p, m) for p, m in routes if p in allowed and p not in excluded]


def should_migrate(result: dict[str, Any]) -> bool:
    """失败后是否应该迁移到下一个渠道。

    委托 `classify_error`：只有 EDGE（限流/排队/上游瞬时故障）才换渠道；
    ACCOUNT/REQUEST/UNKNOWN 都停在原渠道，与旧行为保持一致。
    """
    return classify_error(result) == ErrorClass.EDGE
