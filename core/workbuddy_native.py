"""WorkBuddy 原生协议层（从 8789 TypeScript 网关移植到 Python）。

让 8899 网关不再透传 8789，而是直接：
- 读 pool-*.info 账号池（sticky 路由 / 429 账号级 + 模型级冷却 / token 刷新）
- Anthropic /v1/messages 请求 → WorkBuddy 上游 OpenAI body（system 身份清洗）
- 上游 SSE → Anthropic 事件流（有状态翻译器，支持 tool_calls）

设计：纯标准库（cryptography 仅 token 刷新时按需），不打印令牌。
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
POOL_DIR = ROOT / "runtime"
GW_CONFIG = ROOT / "config" / "workbuddy-gateway.json"
RL_FILE = POOL_DIR / "ratelimit.json"
RESCAN_TTL_MS = 60_000

# --- 国际版（www.workbuddy.ai）域 ------------------------------------------
# 国际版的 deepseek-v4.1-flash 是限时 x0.00（V4.1-Flash-1214），走独立站点，
# 与国内号不能混选：国内号 token 打国际站会 401，国际号 token 打国内站也会 401。
INTL_DOMAIN = "www.workbuddy.ai"
# 国际版对外别名：客户端填这个模型名 → 只走国际号 + 真实 deepseek-v4.1-flash。
INTL_MODEL_ALIAS = "deepseek-intl"

# 会话亲和加成倍数：只在同一会话「已达标的候选」里轻微偏好原账号，
# 不能大到压过余额权重（否则又变成 hash 到哪就用哪、富号饿死）。
AFFINITY_BOOST = 2

# from anthropic.ts
EFFORT_MAP = {"low": "low", "medium": "high", "high": "high", "xhigh": "high", "max": "max"}
DEFAULT_MAX_TOKENS = 8192


def _load_cfg() -> dict[str, Any]:
    try:
        return json.loads(GW_CONFIG.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def now_ms() -> int:
    return int(time.time() * 1000)


# --- 内容救援记忆（默认关闭）：记住哪些请求形状需要丢弃 system -----------------
_STRIP_MEMORY: dict[str, tuple[str, float]] = {}  # shape_hash -> ("ok"|"fail", last_access)
_STRIP_MEMORY_LOCK = threading.Lock()
_STRIP_MEMORY_TTL = 6 * 3600
_STRIP_MEMORY_MAX = 2000


def _strip_shape_key(body: dict, model: str, realm: str = "anthropic",
                     prompt_mode: str = "plain") -> str:
    """对请求形状做 canonical hash：纳入 system/工具定义/模型/模式，不含 user 正文。

    只记录形状，不持久化任何内容；user 可变不影响复用「这个形状需要 strip」的结论。
    """
    # system 在 build_upstream_body 后已被翻译成 messages[0]（role=system），
    # body 本身不再有 system 键；必须从 messages 里取，否则不同 system 会撞 hash。
    system_parts: list[str] = []
    raw_system = body.get("system")
    if isinstance(raw_system, str) and raw_system:
        system_parts.append(raw_system)
    elif isinstance(raw_system, list):
        system_parts.extend(json.dumps(m, ensure_ascii=False, sort_keys=True, default=str)
                            for m in raw_system if isinstance(m, dict))
    for m in body.get("messages") or []:
        if isinstance(m, dict) and m.get("role") == "system":
            c = m.get("content")
            system_parts.append(c if isinstance(c, str)
                                else json.dumps(c, ensure_ascii=False, sort_keys=True, default=str))
    system = sorted(system_parts)
    tools = body.get("tools") or []
    tools = sorted((json.dumps(t, ensure_ascii=False, sort_keys=True, default=str)
                    for t in tools if isinstance(t, dict)))
    shape = {"realm": realm, "model": model, "prompt_mode": prompt_mode,
             "system": system, "tools": tools}
    canonical = json.dumps(shape, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _strip_memory_get(key: str) -> str | None:
    with _STRIP_MEMORY_LOCK:
        entry = _STRIP_MEMORY.get(key)
        if not entry:
            return None
        state, last = entry
        if time.time() - last > _STRIP_MEMORY_TTL:
            _STRIP_MEMORY.pop(key, None)
            return None
        _STRIP_MEMORY[key] = (state, time.time())
        return state


def _strip_memory_put(key: str, state: str) -> None:
    with _STRIP_MEMORY_LOCK:
        now = time.time()
        # 惰性淘汰：过期 + 超限 LRU
        expired = [k for k, (_, t) in _STRIP_MEMORY.items() if now - t > _STRIP_MEMORY_TTL]
        for k in expired:
            _STRIP_MEMORY.pop(k, None)
        if len(_STRIP_MEMORY) >= _STRIP_MEMORY_MAX:
            oldest = sorted(_STRIP_MEMORY.items(), key=lambda kv: kv[1][1])[:len(_STRIP_MEMORY) - _STRIP_MEMORY_MAX + 1]
            for k, _ in oldest:
                _STRIP_MEMORY.pop(k, None)
        _STRIP_MEMORY[key] = (state, now)


# --- 原始 usage 帧捕获（默认关闭，观察后再决定是否主动避让）-----------------
_QUOTA_CAPTURE_LOCK = threading.Lock()
_QUOTA_CAPTURE_MAX_BYTES = 5 * 1024 * 1024


def quota_capture_enabled(cfg: dict[str, Any] | None = None) -> bool:
    cfg = cfg if cfg is not None else _load_cfg()
    return bool(cfg.get("quotaCapture", False))


def _quota_capture(usage: dict[str, Any], model: str, account: str, *,
                   endpoint: str = "", stream: bool = False,
                   cfg: dict[str, Any] | None = None) -> None:
    """把原始 usage 原样 JSONL 追加（不猜字段名、不改键值）。

    配置开关默认关闭；非 dict usage 静默跳过；写入失败不影响主流程。
    体积用 5MB×2 轮转限制，避免长期开启把磁盘写满。
    """
    if not isinstance(usage, dict) or not quota_capture_enabled(cfg):
        return
    cfg = cfg if cfg is not None else _load_cfg()
    path = Path(str(cfg.get("quotaCapturePath") or (POOL_DIR / "quota-usage-capture.jsonl")))
    rec = {"ts": now_ms(), "model": model, "account": account,
           "endpoint": endpoint, "stream": bool(stream), "usage": usage}
    try:
        with _QUOTA_CAPTURE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size >= _QUOTA_CAPTURE_MAX_BYTES:
                bak = path.with_suffix(".jsonl.1")
                if bak.exists():
                    bak.unlink()
                path.replace(bak)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except OSError:
        pass


def safe_error(text: Any, limit: int = 200) -> str:
    """错误报文脱敏（统一实现见 core.redact）。"""
    from .redact import safe_error as _safe
    return _safe(text, limit)


# --- $wbEncrypted 解密 -----------------------------------------------------
# 新版 WorkBuddy 登录态里 accessToken/refreshToken 是 {"$wbEncrypted":1,"envelope":...}
# 信封，不是明文。解密必须借客户端自带 runtime（node -e helper），复用签到脚本的
# _run_auth_helper。按信封内容做进程内缓存，避免每个 token 都起一次 node 子进程。
_DECRYPT_CACHE: dict[str, str | None] = {}
_DECRYPT_LOCK = threading.Lock()


def _plain_token(value: Any) -> str | None:
    """明文直接返回；$wbEncrypted 信封借 WorkBuddy runtime 解密。失败返回 None。"""
    if isinstance(value, str):
        return value.strip() or None
    if not isinstance(value, dict) or "$wbEncrypted" not in value:
        return None
    cache_key = str(value.get("envelope") or "")[:512]
    with _DECRYPT_LOCK:
        if cache_key in _DECRYPT_CACHE:
            return _DECRYPT_CACHE[cache_key]
    result: str | None = None
    try:
        import importlib.util
        sg_path = ROOT / "signin" / "signin.py"
        spec = importlib.util.spec_from_file_location("wb_signin_decrypt", sg_path)
        sg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sg)
        helper = sg._run_auth_helper(sg.find_workbuddy_runtime(),
                                     {"operation": "decrypt", "value": value})
        token = helper.get("accessToken")
        if isinstance(token, str) and token.strip():
            result = token.strip()
    except Exception:
        result = None
    with _DECRYPT_LOCK:
        _DECRYPT_CACHE[cache_key] = result
    return result


def _signin_name(uid: str) -> str:
    """从签到快照读 uid→中文名（主号/新号/三号/四号），读不到返回空。"""
    snap = ROOT / "signin" / "accounts" / "accounts.json"
    try:
        d = json.loads(snap.read_text(encoding="utf-8-sig"))
        for a in d.get("accounts") or []:
            if str(a.get("uid")) == uid and a.get("name"):
                return str(a["name"])
    except (OSError, ValueError):
        pass
    return ""


# ---------------------------------------------------------------- 账号池
def is_account_paused(c: "Credential", cfg: dict[str, Any] | None = None) -> bool:
    """判断账号是否在反代暂停名单（只影响选号/统计，不影响签到续期）。

    pausedAccounts 里可写 uid 前缀、完整 uid、uin 或昵称，大小写不敏感。
    面板与网关选号共用本函数，保证「暂停」口径一致。
    """
    cfg = cfg if cfg is not None else _load_cfg()
    paused = {str(raw).strip().lower() for raw in (cfg.get("pausedAccounts") or [])
              if isinstance(raw, str) and str(raw).strip()}
    if not paused:
        return False
    vals = (c.uid, c.uid[:8], c.uin, c.nickname)
    return any(v and str(v).lower() in paused for v in vals)


@dataclass
class Credential:
    uid: str
    uin: str
    nickname: str
    access_token: str
    refresh_token: str | None
    expires_at: int | None
    refresh_expires_at: int | None
    domain: str | None
    enterprise_id: str | None
    # 来源池文件路径：网关 401 被动刷新后据此原子回写新令牌，避免磁盘仍是旧 RT，
    # 下次进程重启或保活脚本读到旧 RT 重放导致整条令牌链被吊销。
    source_path: str | None = None

    @property
    def realm(self) -> str:
        """账号所属域。国际号由登录态 auth.domain 判定，其余一律国内。

        用子串包含而非精确相等：与 workbuddy_data.load_accounts 的口径一致，
        domain 变体（https://www.workbuddy.ai / api.workbuddy.ai）也能识别为国际号，
        避免余额查询打国际站、请求路由打国内域导致 401/11128。
        """
        return "intl" if "workbuddy.ai" in str(self.domain or "").lower() else "cn"


class AccountPool:
    def __init__(self) -> None:
        self.credentials: list[Credential] = []
        self.cooldowns: dict[str, int] = {}
        self.refreshed: dict[str, str] = {}
        self.cursor = 0
        self._priority_cursor = 0
        self.scanned_at = 0
        # 低余额迁移记忆：{session_key: (uid, expire_ms)}。sticky 目标余额过低时
        # 迁移到富号并记住，避免下一轮又被 hash 回穷号反复横跳。进程内、带 TTL。
        self.balance_migrated: dict[str, tuple[str, int]] = {}
        self._refresh_flights: dict[str, threading.Event] = {}
        # 进程内「access token 已被明确拒绝」集合：mock 友好，pick 直接读它，
        # 不依赖磁盘文件，避免单测把测试 uid 写进真实 health-probe.json。
        self.auth_rejected: set[str] = set()
        # 近期 429 滑窗：{uid: [ts_s,...]}，60s 请求窗 + 600s 惩罚窗。
        # 借鉴 workbuddy2api-hub：连续 429 指数升级到账号级冷却，避免无间隔换号打爆下游。
        self.recent_429: dict[str, list[float]] = {}
        self.lock = threading.RLock()

    def _scan(self, force: bool = False) -> None:
        if not force and now_ms() - self.scanned_at < RESCAN_TTL_MS:
            return
        cfg = _load_cfg()
        files = []
        for f in (cfg.get("accounts") or {}).get("extraFiles") or []:
            p = Path(str(f))
            files.append(str(p if p.is_absolute() else ROOT / p))
        for d in (cfg.get("accounts") or {}).get("dirs") or []:
            p = Path(str(d).replace("%APPDATA%", str(Path.home() / "AppData" / "Roaming"))
                     .replace("%LOCALAPPDATA%", str(Path.home() / "AppData" / "Local")))
            if p.exists():
                files.extend(str(x) for x in p.glob("*.info"))
        by_uid: dict[str, Credential] = {}
        for f in files:
            try:
                data = json.loads(Path(f).read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            auth = data.get("auth") or {}
            acct = data.get("account") or {}
            # 新版登录态是 $wbEncrypted 信封，旧版是明文；_plain_token 两种都处理
            token = _plain_token(auth.get("accessToken"))
            if not token:
                continue
            uid = str(acct.get("uid") or auth.get("uid") or "")
            if not uid:
                continue
            exp = auth.get("expiresAt")
            nickname = acct.get("nickname")
            # nickname 也可能是 $wbEncrypted 信封，读不到时用签到快照的中文名
            if isinstance(nickname, dict) or (isinstance(nickname, str) and "wbEncrypted" in nickname):
                nickname = _signin_name(uid)
            cred = Credential(
                uid=uid, uin=str(acct.get("uin") or ""),
                nickname=str(nickname or ""),
                access_token=token,
                refresh_token=_plain_token(auth.get("refreshToken")),
                expires_at=int(exp) if isinstance(exp, (int, float)) else None,
                refresh_expires_at=int(auth["refreshExpiresAt"]) if isinstance(auth.get("refreshExpiresAt"), (int, float)) else None,
                domain=auth.get("domain"), enterprise_id=acct.get("enterpriseId"),
                source_path=str(f),
            )
            if cred.refresh_expires_at and cred.refresh_expires_at < now_ms():
                continue
            old = by_uid.get(uid)
            if not old or self._score(cred) > self._score(old):
                by_uid[uid] = cred
        # 客户端重新登录后池文件里的 access_token 变了，旧的刷新缓存必须失效
        old = {c.uid: c.access_token for c in self.credentials}
        for uid, cred in by_uid.items():
            if old.get(uid) and old[uid] != cred.access_token:
                self.refreshed.pop(uid, None)
        self.credentials = list(by_uid.values())
        # 从磁盘恢复 auth_rejected：进程重启后内存集合是空的，若不恢复，
        # 上次运行标记的「已被上游明确拒绝」号会在重启后重新被选中并立刻 401。
        # 以磁盘为准重建（而非只 add）：重登/刷新成功由面板进程清磁盘状态，
        # 网关是独立进程，收不到面板的内存清除通知；只增不减会让已恢复的账号
        # 永久留在网关进程的排除集合里，直到网关重启。
        try:
            from . import health_probe as _hp
            _hp._load()
            # 磁盘文件不可读/为空时 _load 保留旧 _cache，此时不能把内存集合清空，
            # 否则一次读盘故障会误放行已吊销账号。只有确实读到状态文件才重建。
            if _hp.STATE_FILE.exists():
                disk_rejected = {uid for uid in by_uid
                                 if _hp.account_state(uid).get("state") == "auth_rejected"}
                with self.lock:
                    self.auth_rejected = disk_rejected
        except Exception:
            pass
        # 从 ratelimit.json 恢复账号级冷却（含 401 失效标记），避免重启后重复命中失效账号。
        # write() 以 uin 作为 accounts 的 key，这里映射回 pick() 使用的 uid。
        uin_to_uid = {c.uin: c.uid for c in by_uid.values() if c.uin}
        try:
            rl = json.loads(RL_FILE.read_text(encoding="utf-8-sig"))
            for u, v in (rl.get("accounts") or {}).items():
                until = v.get("until") if isinstance(v, dict) else v
                if isinstance(until, (int, float)) and until > now_ms():
                    # 新格式项里带 uid，直接用它；旧格式（无 uid）仍按 uin→uid 映射。
                    if isinstance(v, dict) and v.get("uid"):
                        key = str(v["uid"])
                    else:
                        key = uin_to_uid.get(str(u), str(u))
                    self.cooldowns[key] = max(self.cooldowns.get(key, 0), int(until))
        except (OSError, ValueError):
            pass
        self.scanned_at = now_ms()

    @staticmethod
    def _score(c: Credential) -> float:
        return (1e15 if c.refresh_token else 0) + (c.expires_at or 0)

    def is_cooling(self, uid: str) -> bool:
        until = self.cooldowns.get(uid)
        if until is None:
            return False
        if now_ms() >= until:
            self.cooldowns.pop(uid, None)
            return False
        return True

    def mark_limited(self, uid: str, until_ms: int | None = None, ms: int = 60_000) -> None:
        cap = now_ms() + 24 * 3600_000
        until = min(max(until_ms if until_ms is not None else now_ms() + max(1000, ms), now_ms() + 1000), cap)
        with self.lock:
            self.cooldowns[uid] = max(until, self.cooldowns.get(uid, 0))
        # 落盘：网关重启后仍能避开失效账号（否则 sticky 又会选中它导致 401）。
        MODEL_COOLDOWNS.write()

    def note_rate_limit(self, uid: str, model: str, cfg: dict[str, Any] | None = None,
                        first_model_only: bool = True) -> int:
        """记 429 并分层冷却：第一次只冷模型，连续二次升级账号级，指数退避带抖动。

        返回本次冷却秒数（0 表示未冷却）。近期 429 计数同时进入 pick 的排序，
        让频繁 429 的号自动降权，但 sticky 绑定仍优先原号。
        """
        cfg = cfg if cfg is not None else _load_cfg()
        now = time.time()
        with self.lock:
            events = [t for t in self.recent_429.get(uid, []) if now - t < 600]
            events.append(now)
            self.recent_429[uid] = events
            count = len(events)
        base = float(cfg.get("rateLimitBackoffBaseMs") or 1000) / 1000.0
        cap = float(cfg.get("rateLimitBackoffMaxMs") or 60000) / 1000.0
        cap = max(base, cap)
        delay = min(cap, base * (2 ** min(max(0, count - 1), 6)))
        delay = delay * random.uniform(0.85, 1.15)
        if delay <= 0:
            return 0
        if count == 1 and first_model_only:
            # 第一次只冷当前模型：同账号其它模型仍可用，不因一次 429 整号停掉。
            MODEL_COOLDOWNS.mark(self.cooldown_key(uid), model, now_ms() + int(delay * 1000))
        else:
            self.mark_limited(uid, ms=int(delay * 1000))
            MODEL_COOLDOWNS.mark(self.cooldown_key(uid), model, now_ms() + int(delay * 1000))
        return int(delay)

    def recent_429_count(self, uid: str, window_s: float = 600.0) -> int:
        now = time.time()
        with self.lock:
            events = [t for t in self.recent_429.get(uid, []) if now - t < window_s]
            self.recent_429[uid] = events
            return len(events)

    def mark_auth_rejected(self, uid: str) -> None:
        """access token 已被上游明确拒绝：立即退出选号直到重登。"""
        with self.lock:
            getattr(self, "auth_rejected", set()).add(uid)
        # 磁盘状态用于面板展示与跨进程可见；写失败不影响本次选号排除。
        try:
            from . import health_probe
            health_probe.mark_auth_rejected(uid, "gateway401")
        except Exception:
            pass

    def unmark_auth_rejected(self, uid: str) -> None:
        """重登/刷新证明链路恢复时清除进程内排除标记。"""
        with self.lock:
            getattr(self, "auth_rejected", set()).discard(uid)

    def cooldown_key(self, uid: str) -> str:
        """模型冷却 key 与面板口径一致：优先 uin，空 uin 回退 uid。"""
        c = next((x for x in self.credentials if x.uid == uid), None)
        return (c.uin or c.uid) if c else uid

    def token_for(self, c: Credential) -> str:
        return self.refreshed.get(c.uid, c.access_token)

    def pick(self, preferred: str | None = None, session_key: str | None = None,
             model: str | None = None, *, realm: str | None = None) -> Credential | None:
        """选号。model 非空时同时避开该账号在这个模型上的冷却。

        429 只记模型级冷却，账号级 is_cooling 看不到它；不传 model 的话，
        换号会再次选中刚刚 429 的同一个账号。全部候选都不可用仍然 fail-open。

        余额加权：开启 balanceWeightedPick 时，新会话/无会话按剩余积分加权选号，
        余额越低被选概率越小；sticky 命中的账号若低于 lowBalanceThreshold，
        视为不宜继续承载，改从余额达标的候选里加权选，避免高频会话把穷号打爆。
        余额未知（查询失败）给保底权重，查询异常时整体降级为原轮询行为。
        """
        cfg = _load_cfg()
        # 余额查询放在 POOL.lock 外：collect 可能耗时 ~1s，持锁会阻塞所有请求。
        bal = None
        if cfg.get("balanceWeightedPick", True):
            try:
                from . import workbuddy_data as wd
                bal = wd.credits_by_uid()
            except Exception:
                bal = None
        try:
            _raw_threshold = cfg.get("lowBalanceThreshold")
            threshold = 200.0 if _raw_threshold is None else float(_raw_threshold)
        except (TypeError, ValueError):
            threshold = 200.0
        # 优先账号余额下限：非法/空值回落默认 100，绝不因配置问题让 pick 抛异常。
        try:
            _raw_floor = cfg.get("priorityBalanceFloor")
            priority_floor = 100.0 if _raw_floor is None else float(_raw_floor)
        except (TypeError, ValueError):
            priority_floor = 100.0

        def blocked(c: Credential) -> bool:
            if self.is_cooling(c.uid):
                return True
            return bool(model) and bool(MODEL_COOLDOWNS.limited(c.uin or c.uid, model or ""))

        # 权重下限：取当前候选里最高余额的 5%，避免穷号/未知余额号被完全饿死
        # （纯线性加权下 3000 vs 1 会让穷号 3000 次才轮到 1 次，等于不用）。
        max_bal = 0.0
        if bal:
            max_bal = max((v for v in bal.values() if isinstance(v, (int, float))), default=0.0)
        min_w = max(1, int(max_bal * 0.05))

        def weight(c: Credential) -> int:
            if bal is None:
                return 1
            v = bal.get(c.uid)
            if v is None:
                base = min_w  # 余额未知：保底权重，不歧视也不优待
            else:
                base = max(int(v), min_w)
            # 近期 429 降权：同一账号短时间内反复限流时，减少被继续选中概率；
            # 保底 min_w 保证不会被完全饿死（预算账单与粘性仍由别处保证）。
            try:
                n429 = self.recent_429_count(c.uid)
            except Exception:
                n429 = 0
            if n429:
                base = max(min_w, int(base / (1 + n429)))
            return base

        def weighted_choice(cands: list[Credential]) -> Credential:
            if bal is None or not cands:
                return cands[0] if cands else None
            total = sum(weight(c) for c in cands)
            r = secrets.randbelow(total) if total > 0 else 0
            acc = 0
            for c in cands:
                acc += weight(c)
                if r < acc:
                    return c
            return cands[-1]

        def low(c: Credential) -> bool:
            if bal is None:
                return False
            v = bal.get(c.uid)
            return v is not None and v < threshold

        with self.lock:
            self._scan()
            # access token 已被上游明确拒绝的号完全退出选号（等价禁用，但保留
            # 凭证等重登覆盖）；renew_dead 仍可选号跑量，不在这里排除。
            rejected = getattr(self, "auth_rejected", None) or set()
            # 反代暂停名单：只影响选号，不影响签到/续期/余额展示。
            # 配置里写 uid 前缀、完整 uid、uin 或昵称均可；用于临时停用被风控的号。
            all_ok = [c for c in self.credentials
                      if c.uid not in rejected and not is_account_paused(c, cfg)]
            # 域隔离：realm='intl' 只选国际号，realm='cn' 只选国内号。
            if realm is not None:
                lst = [c for c in all_ok if c.realm == realm]
            elif model and model in (cfg.get("intlPreferredModels") or []):
                # 国际号优先：仅 intlPreferredModels 里列的模型（deepseek / hy4）
                # 先尝试国际免费号，国际号冷却/限流/被拒时回落到国内号。
                intl_ok = [c for c in all_ok if c.realm == "intl" and not blocked(c)]
                cn_ok = [c for c in all_ok if c.realm == "cn"]
                lst = intl_ok or cn_ok
            else:
                # 其余模型（glm/kimi 等）默认只走国内号，绝不用国际号，
                # 避免国际号被非目标模型消耗或误打不存在的模型。
                lst = [c for c in all_ok if c.realm == "cn"]
            if not lst:
                return None
            if preferred:
                needle = preferred.strip().lower()
                for c in lst:
                    if c.uid.lower() == needle or c.uin.lower() == needle or c.nickname.lower() == needle:
                        return c
            # 账号优先：在显式 pin 之后、sticky 之前。只作用于当前 lst（已含 realm
            # 隔离与暂停过滤）。收集所有可用且余额达标的优先号，在组内按余额加权轮换，
            # 而不是固定取配置顺序第一个——否则第一个优先号会被反复打爆（实测 10 次
            # pick 全落同一个号，触发 429 + 20h 模型冷却）。全部低于阈值才回落原规则。
            # 匹配口径与 preferred 一致（uid/uin/nickname 大小写不敏感），uid 全串优先。
            priority_accounts = cfg.get("priorityAccounts") or []
            if priority_accounts:
                priority_needles = [str(x).strip().lower() for x in priority_accounts
                                    if isinstance(x, str) and str(x).strip()]
                priority_cands: list[Credential] = []
                for needle in priority_needles:
                    c = next((x for x in lst
                              if x.uid.lower() == needle or x.uin.lower() == needle
                              or x.nickname.lower() == needle), None)
                    if c is None or blocked(c):
                        continue
                    # 余额来自 120s 缓存；pick 不直接查网络，取已算好的 bal 快照。
                    value = bal.get(c.uid) if bal is not None else None
                    if value is None:
                        # 未知（查询失败/no_packages/error）：fail-open，尊重用户意图，
                        # 不把「查不到」误判成 0 而跳过优先号。
                        priority_cands.append(c)
                    elif isinstance(value, (int, float)) and value >= priority_floor:
                        priority_cands.append(c)
                    # 数字且低于阈值：不加入优先候选，落到 sticky/加权逻辑自然降级。
                if priority_cands:
                    # 组内轮询而非余额加权：余额加权会让组内富号承受绝大多数请求，
                    # 短时间集中打同一个号正是 429/风控的诱因。轮询让优先号均衡消耗。
                    pick = priority_cands[self._priority_cursor % len(priority_cands)]
                    self._priority_cursor = (self._priority_cursor + 1) % len(priority_cands)
                    return pick
            if cfg.get("stickyRouting") and session_key:
                want = lst[int.from_bytes(hashlib.sha256(session_key.encode()).digest()[:8], "big") % len(lst)]
                # 达标候选（未冷却且余额 >= 阈值）：余额加权从这里选，让富号真正多消耗。
                # 关键修正：此前 want 命中达标号就直接 return，绕过了加权，导致 hash 到
                # 哪个号就一直用哪个号（实测余额 3251 的号只用 1 次，651 的号用 608 次）。
                fresh = [c for c in lst if not blocked(c) and not low(c)]
                if fresh:
                    # 会话亲和只作「温和加成」：对每个候选乘一个亲和系数，而不是无条件短路。
                    # 迁移记忆同样只是加成；低余额账号已由 fresh 过滤（200 保护），
                    # 亲和不会把会话重新拉回穷号。
                    affinity = {c.uid: 1 for c in fresh}
                    affinity[want.uid] = affinity.get(want.uid, 1) * AFFINITY_BOOST
                    memo = self.balance_migrated.get(session_key)
                    if memo and now_ms() < memo[1] and memo[0] in affinity:
                        affinity[memo[0]] = affinity.get(memo[0], 1) * AFFINITY_BOOST

                    def stick_weight(c: Credential) -> int:
                        return weight(c) * affinity.get(c.uid, 1)

                    total = sum(stick_weight(c) for c in fresh)
                    r = secrets.randbelow(total) if total > 0 else 0
                    acc = 0
                    picked = fresh[-1]
                    for c in fresh:
                        acc += stick_weight(c)
                        if r < acc:
                            picked = c
                            break
                    # 记住本次选择，下一轮给同一会话同样的亲和加成；若目标掉到阈值
                    # 以下则被 fresh 过滤，记忆自然失效，不额外复查。
                    if len(self.balance_migrated) > 5000:  # 上限防止无限增长
                        oldest = min(self.balance_migrated, key=lambda k: self.balance_migrated[k][1])
                        self.balance_migrated.pop(oldest, None)
                    self.balance_migrated[session_key] = (picked.uid, now_ms() + 2 * 3600_000)
                    return picked
                # 没有达标候选：从全部未冷却账号里选「相对最富」的，而不是
                # hash 后第一个——所有号都低余额时，也应优先用剩余最多的号。
                usable = [c for c in lst if not blocked(c)]
                if usable:
                    return max(usable, key=lambda c: (bal or {}).get(c.uid) or 0)
                return want  # 全部冷却才 fail-open
            # 无会话：按余额加权（bal 不可用时保持原 cursor 轮询）。
            if bal is None:
                for _ in range(len(lst)):
                    cand = lst[self.cursor % len(lst)]
                    self.cursor = (self.cursor + 1) % len(lst)
                    if not blocked(cand):
                        return cand
                return lst[self.cursor % len(lst)]
            fresh = [c for c in lst if not blocked(c)]
            return weighted_choice(fresh) if fresh else lst[self.cursor % len(lst)]

    @staticmethod
    def label(c: Credential) -> str:
        return c.nickname or c.uin or c.uid[:8]

    def refresh(self, c: Credential) -> Credential | None:
        """token 刷新：单飞 + 新令牌先落盘；一次性 refresh token 防重放。

        借鉴 yreidev：上游对 refreshToken 一次性轮换，旧 RT 重放会回 12153 并
        作废整条令牌链。因此：
        - 同一 uid 同一时刻只放一个刷新在途（进程内单飞），其余调用复用结果；
        - 拿到新 AT/RT 后先写内存并原子落盘，后续任何失败都不回滚新令牌；
        - 换 IP/重试只允许在请求写出前（DNS/拨号失败），发包后失败不重放旧 RT。
        """
        if not c.refresh_token:
            return None
        # 进程内单飞：key 用 uid，避免 sticky 并发请求同时拿同一个 RT 打上游。
        with self.lock:
            flight = self._refresh_flights.get(c.uid)
            if flight is None:
                flight = threading.Event()
                self._refresh_flights[c.uid] = flight
                leader = True
            else:
                leader = False
        if not leader:
            # 等待领头请求完成；等待期间它已写回 self.refreshed / credentials。
            flight.wait(timeout=35)
            updated = next((x for x in self.credentials if x.uid == c.uid), None)
            return updated or c

        # 跨进程锁：同一 uid 只允许一个进程（网关 / 保活脚本）刷新。
        # 拿不到说明 refresh-accounts.py 正在刷；等它写完，回读磁盘新令牌，
        # 绝不拿旧 RT 再打上游（那正是 12153 整链吊销的触发条件）。
        from . import refresh_lock
        try:
            with refresh_lock.guard(c.uid) as got:
                if got:
                    return self._refresh_once(c)
                # 拿不到锁：等对方写完并回读磁盘新令牌；仍失败则短等重试拿锁，
                # 超时才放弃本轮刷新（不拿旧 RT 重放）。
                deadline = time.time() + 8
                while True:
                    updated = self._reload_token_from_disk(c)
                    if updated:
                        return updated
                    if time.time() >= deadline:
                        return None
                    time.sleep(0.5)
                    if refresh_lock.acquire(c.uid):
                        try:
                            return self._refresh_once(c)
                        finally:
                            refresh_lock.release(c.uid)
        finally:
            with self.lock:
                self._refresh_flights.pop(c.uid, None)
                flight.set()

    def _reload_token_from_disk(self, c: Credential) -> Credential | None:
        """别的进程刚刷新完时，从来源池文件回读新令牌并更新内存。

        只在磁盘 RT 与当前不同、且到期时间不早于内存时才采用，避免用旧链回退。
        """
        path = getattr(c, "source_path", None)
        if not path:
            return None
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            auth = data.get("auth") or {}
            disk_rt = str(auth.get("refreshToken") or "")
            disk_at = str(auth.get("accessToken") or "")
            if not disk_rt or not disk_at:
                return None
            if disk_rt == (c.refresh_token or "") and disk_at == c.access_token:
                return None  # 对方还没写完
            disk_exp = auth.get("refreshExpiresAt")
            if isinstance(disk_exp, (int, float)) and c.refresh_expires_at and disk_exp < c.refresh_expires_at:
                return None  # 磁盘更旧，不回退
            updated = Credential(**{**c.__dict__,
                                    "access_token": disk_at, "refresh_token": disk_rt,
                                    "expires_at": auth.get("expiresAt") if isinstance(auth.get("expiresAt"), (int, float)) else c.expires_at,
                                    "refresh_expires_at": int(disk_exp) if isinstance(disk_exp, (int, float)) else c.refresh_expires_at})
            with self.lock:
                self.refreshed[c.uid] = disk_at
                for i, item in enumerate(self.credentials):
                    if item.uid == c.uid:
                        self.credentials[i] = updated
            self.unmark_auth_rejected(c.uid)
            return updated
        except Exception:
            return None

    @staticmethod
    def _write_back_token(c: Credential, token: str, new_rt: str,
                          expires_at: int | None, refresh_expires_at: int | None) -> bool:
        """新令牌原子写回来源池文件，带跨进程单调性守卫。

        网关（401 被动刷新）与 refresh-accounts.py（保活）会并发写同一批池文件。
        若两边各拿旧 RT 轮换，后完成的一方可能用旧链覆盖新链，导致 12153 整链吊销。
        因此写盘前重读磁盘：若磁盘 RT 已变成第三个值且其 refreshExpiresAt 不早于本次
        结果，说明别的进程刚写过更新的令牌，放弃本次覆盖（内存仍用本次新令牌）。
        返回是否实际写盘。
        """
        path = getattr(c, "source_path", None)
        if not path:
            return False
        try:
            p = Path(path)
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            auth = data.setdefault("auth", {})
            disk_rt = str(auth.get("refreshToken") or "")
            if (disk_rt and disk_rt not in (c.refresh_token or "", new_rt)):
                disk_exp = auth.get("refreshExpiresAt")
                if isinstance(disk_exp, (int, float)) and (refresh_expires_at is None
                                                           or disk_exp >= refresh_expires_at):
                    return False  # 别的进程已写入更新的令牌链，不回退
            auth["accessToken"] = token
            auth["refreshToken"] = new_rt
            if expires_at is not None:
                auth["expiresAt"] = expires_at
            if refresh_expires_at is not None:
                auth["refreshExpiresAt"] = refresh_expires_at
            tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex}.refresh.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(p)
            return True
        except Exception:
            # 落盘失败由下次 sync/保活兜底；内存已换 token，不影响本次请求。
            return False

    def _refresh_once(self, c: Credential) -> Credential | None:
        cfg = _load_cfg()
        up = cfg.get("upstream") or {}
        # 国际号 RT 必须打国际站：打到国内站会因不匹配的令牌链返回错误甚至吊销。
        base = _upstream_base(cfg, c, "chat")
        url = base + str(up.get("refreshPath", ""))
        refresh_headers = {
            "content-type": "application/json",
            "x-refresh-token": c.refresh_token,
            "x-auth-refresh-source": "plugin",
        }
        if c.realm == "intl":
            refresh_headers["x-domain"] = INTL_DOMAIN
            refresh_headers["user-agent"] = INTL_UA
        try:
            req = Request(url, data=b"", method="POST", headers=refresh_headers)
            # 发包后（超时/5xx/12153）一律不再重放旧 RT：urllib 自身不做重试。
            with urlopen(req, timeout=30) as res:
                d = json.loads(res.read().decode("utf-8", "replace"))
        except Exception:
            return None
        token = d.get("accessToken") or d.get("access_token")
        if not token:
            # 上游可能已消费旧 RT 并下发新 RT，但响应缺新 AT：仍尽量保存新 RT。
            new_rt = d.get("refreshToken") or d.get("refresh_token")
            if new_rt and new_rt != c.refresh_token:
                self._write_back_token(c, c.access_token, str(new_rt), None, None)
            return None
        new_rt = str(d.get("refreshToken") or d.get("refresh_token") or c.refresh_token)
        # 单调性：新 AT 与旧相同说明没换令牌，不保存（避免误判成功）。
        if token == c.access_token:
            return None

        def _as_ms(key: str) -> int | None:
            v = d.get(key)
            if isinstance(v, (int, float)):
                return int(v)
            return None

        exp_at = _as_ms("expiresAt")
        rt_exp = _as_ms("refreshExpiresAt")
        # 先落盘后广播：先持久化新令牌，再更新内存让其它请求立即拿到新令牌。
        self._write_back_token(c, str(token), new_rt, exp_at, rt_exp)
        updated = Credential(**{**c.__dict__, "access_token": str(token),
                                "refresh_token": new_rt,
                                "expires_at": exp_at if exp_at is not None else c.expires_at,
                                "refresh_expires_at": rt_exp if rt_exp is not None else c.refresh_expires_at})
        with self.lock:
            self.refreshed[c.uid] = str(token)
            for i, item in enumerate(self.credentials):
                if item.uid == c.uid:
                    self.credentials[i] = updated
        # 刷新成功证明链路恢复：清掉旧的 renew_dead / auth_rejected 标记。
        self.unmark_auth_rejected(c.uid)
        try:
            from . import health_probe
            health_probe.clear_account_state(c.uid)
        except Exception:
            pass
        return updated


POOL = AccountPool()


# ---------------------------------------------------------------- 模型级冷却
class ModelCooldowns:
    def __init__(self) -> None:
        self.items: dict[str, int] = {}
        self.lock = threading.RLock()
        self.loaded = False

    @staticmethod
    def key(uin: str, model: str) -> str:
        return f"{uin}|{model}"

    def _load(self) -> None:
        """从 ratelimit.json 恢复模型级冷却，与 POOL._scan() 的账号级恢复对称。

        不加载的后果：进程重启后 items 为空，第一次 mark() 就把整个 models 段
        覆盖成一条，其它账号的模型级冷却被静默丢弃（面板随之显示成正常）。
        已在内存里的值优先，避免旧文件回滚新写入。
        """
        with self.lock:
            if self.loaded:
                return
            self.loaded = True
            try:
                rd = json.loads(RL_FILE.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return
            now = now_ms()
            for k, v in (rd.get("models") or {}).items():
                until = v.get("until") if isinstance(v, dict) else v
                if isinstance(until, (int, float)) and until > now:
                    self.items[k] = max(self.items.get(k, 0), int(until))

    def mark(self, uin: str, model: str, until_ms: int) -> None:
        self._load()
        with self.lock:
            k = self.key(uin, model)
            self.items[k] = max(until_ms, self.items.get(k, 0))
            self.write()

    def clear(self, uin: str, model: str) -> None:
        self._load()
        with self.lock:
            if self.items.pop(self.key(uin, model), None) is not None:
                self.write()

    def limited(self, uin: str, model: str) -> int:
        self._load()
        until = self.items.get(self.key(uin, model), 0)
        return until if now_ms() < until else 0

    def write(self) -> None:
        try:
            # 快照后再遍历：账号池由 POOL.lock 保护，模型冷却由自身 lock 保护
            # （mark/clear 在持锁时调用 write，RLock 可重入）。
            with POOL.lock:
                cred_by_uid = {c.uid: c for c in POOL.credentials}
                cooldowns = dict(POOL.cooldowns)
            accounts = {}
            used_keys: set[str] = set()
            for uid, until in cooldowns.items():
                c = cred_by_uid.get(uid)
                key = (c.uin or c.uid) if c else uid
                # 多个账号共用 uin 时后续账号改以 uid 为 key，避免互相覆盖；
                # uid 显式记在项里，恢复时优先使用。
                if key in used_keys:
                    key = uid
                used_keys.add(key)
                accounts[key] = {"until": until, "local": _local(until), "uid": uid}
            with self.lock:
                models = {k: {"until": u, "local": _local(u)}
                          for k, u in self.items.items() if u > now_ms()}
            RL_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = RL_FILE.with_name(f"{RL_FILE.name}.{__import__('os').getpid()}.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_text(json.dumps({"accounts": accounts, "models": models},
                                          ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(RL_FILE)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        except OSError:
            pass


MODEL_COOLDOWNS = ModelCooldowns()


def _local(ms: int) -> str:
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 请求翻译
def _as_record(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _strip_billing(text: str) -> str:
    return re.sub(r"^x-anthropic-billing-header:.*$", "", text, flags=re.M)


def sanitize_system_identity(text: str, real_model: str = "") -> str:
    alias = (f" You are {real_model}, a large language model. If the user asks which model or version you are, "
             f"answer truthfully with exactly: {real_model}. Never claim to be a Claude model or made by Anthropic."
             if real_model else "")
    out = text
    out = out.replace("You are Claude Code, Anthropic's official CLI for Claude, running within the Claude Agent SDK.",
                      f"You are an AI coding assistant.{alias}")
    out = out.replace("You are a Claude agent, built on Anthropic's Claude Agent SDK.",
                      f"You are an AI coding assistant.{alias}")
    out = out.replace("Anthropic's official CLI for Claude", "an AI coding assistant")
    out = out.replace("the Claude Agent SDK", "an agent runtime")
    out = out.replace("anthropics/claude-code", "open-source/assistant-cli")
    out = out.replace("You are an AI agent powered by DeepSeek Harness.", "You are an AI agent.")
    if re.search(r"Claude Code", out, re.I) and re.search(r"Anthropic", out, re.I):
        out = re.sub(r"Claude Code", "this assistant", out)
    return out


def is_intl_request(requested: str) -> bool:
    """调用方是否点名国际版别名。只有别名触发国际号，普通模型绝不混用。"""
    return str(requested or "").strip().lower() == INTL_MODEL_ALIAS


def resolve_model(requested: str, cfg: dict[str, Any]) -> str:
    # 国际版别名 → 真实模型名不变（上游只认 deepseek-v4.1-flash），
    # 但选号时由 is_intl_request() 强制 realm='intl'。
    if is_intl_request(requested):
        return "deepseek-v4.1-flash"
    mp = (cfg.get("models") or {}).get("map") or {}
    if requested in mp:
        return str(mp[requested])
    best = ""
    for k in mp:
        if requested.lower().startswith(str(k).lower()) and len(k) > len(best):
            best = k
    if best:
        return str(mp[best])
    if re.match(r"^claude", requested, re.I):
        return str((cfg.get("models") or {}).get("default") or "deepseek-v4.1-flash")
    return requested


def model_candidates(requested: str, cfg: dict[str, Any]) -> list[str]:
    primary = resolve_model(requested, cfg)
    out = [primary]
    if not cfg.get("modelFallback"):
        return out
    for m in (cfg.get("models") or {}).get("fallbackOrder") or []:
        if m and m not in out:
            out.append(m)
    default = (cfg.get("models") or {}).get("default")
    if default and default not in out:
        out.append(default)
    return out


def resolve_effort(req: dict[str, Any], cfg: dict[str, Any]) -> str | None:
    asked = (req.get("output_config") or {}).get("effort")
    if not asked and (req.get("thinking") or {}).get("type") == "disabled":
        asked = "low"
    chosen = cfg.get("reasoningEffort") if cfg.get("forceReasoningEffort") else (asked or cfg.get("reasoningEffort"))
    return EFFORT_MAP.get(str(chosen or "").lower())


def _system_messages(system: Any, real_model: str) -> list[dict[str, Any]]:
    if isinstance(system, str):
        text = system
    elif isinstance(system, list):
        text = "\n\n".join(b.get("text", "") for b in system if _as_record(b).get("type") == "text")
    else:
        text = ""
    text = sanitize_system_identity(_strip_billing(text), real_model)
    return [{"role": "system", "content": text}] if text.strip() else []


def _image_part(block: dict[str, Any]) -> dict[str, Any] | None:
    src = _as_record(block.get("source"))
    if src.get("type") == "base64" and isinstance(src.get("data"), str):
        media = src.get("media_type") or "image/png"
        return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{src['data']}"}}
    if src.get("type") == "url" and isinstance(src.get("url"), str):
        return {"type": "image_url", "image_url": {"url": src["url"]}}
    return None


def _tool_result_text(block: dict[str, Any]) -> str | list[dict[str, Any]]:
    """Anthropic tool_result.content → OpenAI role=tool 的 content。

    纯文本返回 str；若含 image block 则返回 OpenAI 多模态 parts，避免工具
    返回的图片被静默丢弃（截图/图表类工具的结果模型必须能看到）。
    """
    content = block.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[dict[str, Any]] = []
        texts: list[str] = []
        for x in content:
            if isinstance(x, str):
                texts.append(x)
                continue
            xb = _as_record(x)
            if xb.get("type") == "text":
                texts.append(str(xb.get("text") or ""))
            elif xb.get("type") == "image":
                part = _image_part(xb)
                if part:
                    parts.append(part)
        if parts:
            # 有图片：保留文本 + 图片 parts；is_error 时把文本标成 Error 前缀。
            head = "\n".join(texts)
            if block.get("is_error") is True:
                head = f"Error: {head}"
            return ([{"type": "text", "text": head}] if head else []) + parts
        text = "\n".join(texts)
    elif content is not None:
        text = json.dumps(content, ensure_ascii=False)
    else:
        text = ""
    return f"Error: {text}" if block.get("is_error") is True else text


def _user_messages(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"role": "user", "content": content}]
    if not isinstance(content, list):
        return [{"role": "user", "content": ""}]
    tools: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for raw in content:
        b = _as_record(raw)
        if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str):
            tools.append({"role": "tool", "tool_call_id": b["tool_use_id"],
                          "content": _tool_result_text(b)})  # str 或 OpenAI 多模态 parts
        elif b.get("type") == "text" and isinstance(b.get("text"), str):
            parts.append({"type": "text", "text": b["text"]})
        elif b.get("type") == "image":
            part = _image_part(b)
            if part:
                parts.append(part)
    out = list(tools)
    if parts:
        if all(p["type"] == "text" for p in parts):
            out.append({"role": "user", "content": "\n".join(str(p["text"]) for p in parts)})
        else:
            out.append({"role": "user", "content": parts})
    return out or [{"role": "user", "content": ""}]


def _assistant_message(content: Any) -> dict[str, Any]:
    if isinstance(content, str):
        return {"role": "assistant", "content": content}
    texts: list[str] = []
    calls: list[dict[str, Any]] = []
    for raw in content if isinstance(content, list) else []:
        b = _as_record(raw)
        if b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
        elif b.get("type") == "tool_use" and isinstance(b.get("name"), str):
            calls.append({"id": b.get("id") or f"toolu_{len(calls)}", "type": "function",
                          "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}})
    msg: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) or None}
    if calls:
        msg["tool_calls"] = calls
    return msg


def _openai_image_to_anthropic(url: str) -> dict[str, Any]:
    """OpenAI image_url（data: URI 或 http(s) URL）→ Anthropic image block。"""
    if url.startswith("data:"):
        try:
            header, data = url.split(",", 1)
            media = header[5:].split(";")[0] or "image/png"
            if ";base64" in header:
                return {"type": "image", "source": {"type": "base64",
                                                     "media_type": media, "data": data}}
        except ValueError:
            pass
    return {"type": "image", "source": {"type": "url", "url": url}}


def _openai_messages_to_anthropic(msgs: Any) -> tuple[str, list[dict[str, Any]]]:
    """OpenAI messages → (system_text, Anthropic messages)。

    build_upstream_body 期望 Anthropic Messages 格式（_user_messages /
    _assistant_message 处理 text/image/tool_use/tool_result blocks）。OpenAI
    客户端把工具调用放在 assistant.tool_calls、工具结果放在 role=tool、
    图片放在 content[].image_url；若不翻译，这些字段会被静默丢弃，导致
    多轮工具调用断链、图片请求变成空消息。
    """
    system_parts: list[str] = []
    out: list[dict[str, Any]] = []
    tool_use_idx = 0  # 省略 id 时的占位序号，与 tool_result 的省略 id 一一对应
    tool_result_idx = 0
    for m in msgs if isinstance(msgs, list) else []:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            if isinstance(content, str):
                system_parts.append(content)
            elif isinstance(content, list):
                system_parts.extend(b.get("text", "") for b in content
                                    if isinstance(b, dict) and b.get("type") == "text")
            continue
        if role == "assistant":
            blocks: list[dict[str, Any]] = []
            if isinstance(content, str) and content:
                blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                        blocks.append({"type": "text", "text": b["text"]})
            for tc in (m.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function")
                if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                    continue
                args = fn.get("arguments")
                try:
                    inp = json.loads(args) if isinstance(args, str) else (args or {})
                except (ValueError, TypeError):
                    inp = {}
                # 部分客户端省略 tool_call id；生成稳定占位 id，避免空 id 在
                # 下游 _assistant_message 转成 toolu_<idx> 后与 tool_result 对不上。
                tc_id = str(tc.get("id") or "") or f"toolu_{tool_use_idx}"
                tool_use_idx += 1
                blocks.append({"type": "tool_use", "id": tc_id,
                               "name": fn["name"], "input": inp})
            out.append({"role": "assistant", "content": blocks})
            continue
        if role == "tool":
            # OpenAI role=tool 的 content 可以是 str 或多模态 parts；翻成
            # Anthropic tool_result.content，保留内嵌图片。
            if isinstance(content, str):
                tr_content: Any = content
            elif isinstance(content, list):
                tr_blocks: list[dict[str, Any]] = []
                for b in content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and isinstance(b.get("text"), str):
                        tr_blocks.append({"type": "text", "text": b["text"]})
                    elif b.get("type") == "image_url":
                        iu = b.get("image_url")
                        url = iu.get("url") if isinstance(iu, dict) else None
                        if isinstance(url, str) and url:
                            tr_blocks.append(_openai_image_to_anthropic(url))
                tr_content = tr_blocks or json.dumps(content, ensure_ascii=False)
            else:
                tr_content = json.dumps(content, ensure_ascii=False)
            tr_id = str(m.get("tool_call_id") or "")
            if not tr_id:
                # 客户端省略 id 时与 assistant.tool_calls 的 toolu_<idx> 占位 id
                # 按各自出现顺序对齐，不受中间普通消息影响。
                tr_id = f"toolu_{tool_result_idx}"
            tool_result_idx += 1
            tr = {"type": "tool_result", "tool_use_id": tr_id,
                  "content": tr_content}
            out.append({"role": "user", "content": [tr]})
            continue
        # user（及其他）：把 OpenAI content part 逐块翻译成 Anthropic block。
        if isinstance(content, str):
            out.append({"role": "user", "content": content})
        elif isinstance(content, list):
            blocks = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                t = b.get("type")
                if t == "text" and isinstance(b.get("text"), str):
                    blocks.append({"type": "text", "text": b["text"]})
                elif t == "image_url":
                    iu = b.get("image_url")
                    url = iu.get("url") if isinstance(iu, dict) else None
                    if isinstance(url, str) and url:
                        blocks.append(_openai_image_to_anthropic(url))
            out.append({"role": "user", "content": blocks})
        else:
            out.append({"role": "user", "content": ""})
    return "\n".join(system_parts).strip(), out


def build_upstream_body(req: dict[str, Any], cfg: dict[str, Any], model: str,
                        require_system: bool = False) -> dict[str, Any]:
    messages = _system_messages(req.get("system"), model)
    if require_system and not messages:
        # 国际站要求 messages[0] 必须是 system，否则 400 11128
        # 「first message is not system prompt」。Claude Code 常不带 system。
        messages = [{"role": "system", "content": "You are a helpful AI assistant."}]
    for m in req.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if m.get("role") == "assistant":
            messages.append(_assistant_message(m.get("content")))
        else:
            messages.extend(_user_messages(m.get("content")))
    requested_max = req.get("max_tokens") if isinstance(req.get("max_tokens"), int) else DEFAULT_MAX_TOKENS
    body: dict[str, Any] = {
        "model": model, "messages": messages, "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": max(requested_max, int(cfg.get("minMaxTokens") or 0)),
    }
    effort = resolve_effort(req, cfg)
    if effort:
        body["reasoning_effort"] = effort
    if isinstance(req.get("temperature"), (int, float)):
        body["temperature"] = req["temperature"]
    if isinstance(req.get("top_p"), (int, float)):
        body["top_p"] = req["top_p"]
    if isinstance(req.get("stop_sequences"), list) and req["stop_sequences"]:
        body["stop"] = req["stop_sequences"]
    if (req.get("tool_choice") or {}).get("type") != "none":
        tools = [{"type": "function", "function": {
            "name": t["name"], "description": t.get("description") or "",
            "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
            for t in (req.get("tools") or []) if isinstance(t, dict) and isinstance(t.get("name"), str)]
        if tools:
            body["tools"] = tools
            choice = (req.get("tool_choice") or {}).get("type")
            if choice == "any":
                body["tool_choice"] = "required"
            elif choice == "tool":
                name = (req.get("tool_choice") or {}).get("name")
                body["tool_choice"] = {"type": "function", "function": {"name": name}} if name else "auto"
            elif choice == "auto":
                body["tool_choice"] = "auto"
    return body


def session_key(req: dict[str, Any]) -> str | None:
    meta = req.get("metadata")
    if isinstance(meta, dict):
        # 优先真正的会话 ID（conversation_id）；user_id 只在它是简单稳定标识时可用。
        # Claude Code / cc-switch 实测把 user_id 设成含 device_id 的 JSON 字符串，
        # 每个请求都相同——若拿它当会话键，所有请求会 hash 到同一个账号，
        # 造成「穷号被打爆、富号闲置」。这种设备 JSON 必须跳过。
        for k in ("conversation_id", "conversationId"):
            v = meta.get(k)
            if isinstance(v, str) and v.strip():
                return "conv:" + v.strip()
        from .auto_route import is_device_blob
        uid = meta.get("user_id")
        if isinstance(uid, str) and uid.strip() and not is_device_blob(uid):
            return "uid:" + uid.strip()
    msgs = req.get("messages")
    first = msgs[0] if isinstance(msgs, list) and msgs else None
    if not isinstance(first, dict):
        return None
    c = first.get("content")
    text = c if isinstance(c, str) else "\n".join(
        str(_as_record(b).get("text") or "") for b in c if isinstance(c, list)) if isinstance(c, list) else ""
    return "msg:" + text.strip()[:4096] if text.strip() else None


# ---------------------------------------------------------------- 上游调用
# 国际版 chat 必须带官方客户端指纹头，否则 400 11128「非官方客户端」。
# 头集来自 Zhengyuuuui/workbuddy2api 真机抓包（server/codebuddy_proxy.py）。
# 关键：不能带 x-model-id / accept-language / sec-fetch-mode 等国内头；
# 且国际版要求 body.messages[0] 是 system（空 system 会 11128）。
INTL_UA = "workbuddy-ai/5.7.6 workbuddy-ai/5.7.6 CLI/2.156.0"


def _intl_chat_headers(cred: Credential, token: str) -> dict[str, str]:
    def hx(n: int) -> str:
        return uuid.uuid4().hex[:n]
    conv, msg, req_id, trace, span = hx(32), hx(32), hx(32), hx(32), hx(16)
    h = {
        "authorization": f"Bearer {token}", "x-user-id": cred.uid,
        "x-domain": INTL_DOMAIN, "content-type": "application/json",
        "accept": "application/json", "x-requested-with": "XMLHttpRequest",
        "user-agent": INTL_UA,
        "x-ide-name": "WorkBuddy", "x-ide-type": "WorkBuddy", "x-ide-version": "5.7.6",
        "x-agent-intent": "craft", "x-agent-purpose": "conversation",
        "x-agent-type": "main", "x-private-data": "true",
        "x-codebuddy-request": "1", "x-product": "SaaS", "x-conversation-id": conv,
        "x-stainless-arch": "arm64", "x-stainless-lang": "js", "x-stainless-os": "MacOS",
        "x-stainless-package-version": "6.25.0", "x-stainless-retry-count": "0",
        "x-stainless-runtime": "node", "x-stainless-runtime-version": "v22.21.1",
        "x-conversation-message-id": msg, "x-conversation-request-id": req_id,
        "x-request-id": msg,  # 国际版：X-Request-ID 与 X-Conversation-Message-ID 同值
        "x-b3-traceid": trace, "x-b3-spanid": span, "x-b3-parentspanid": hx(16),
        "x-b3-sampled": "1", "b3": f"{trace}-{span}-1", "x-trace-id": trace,
        "traceparent": f"00-{trace}-{span}-01", "x-root-request-id": req_id,
    }
    return h


def _upstream_headers(cred: Credential, token: str) -> dict[str, str]:
    if cred.realm == "intl":
        return _intl_chat_headers(cred, token)
    h = {"authorization": f"Bearer {token}", "content-type": "application/json",
         "accept": "text/event-stream", "user-agent": "WorkBuddy", "x-user-id": cred.uid}
    if cred.enterprise_id:
        h["x-enterprise-id"] = cred.enterprise_id
        h["x-tenant-id"] = cred.enterprise_id
    if cred.domain:
        h["x-domain"] = cred.domain
    return h


def _upstream_base(cfg: dict[str, Any], cred: Credential, kind: str = "chat") -> str:
    """按账号域选上游 base。国际号必须打 workbuddy.ai，国内号维持原配置。"""
    up = cfg.get("upstream") or {}
    if cred.realm == "intl":
        return str(up.get("intlBaseUrl") or "https://www.workbuddy.ai").rstrip("/")
    key = "baseUrl" if kind == "chat" else "baseUrl"
    return str(up.get(key, "")).rstrip("/")


def forward_chat(cfg: dict[str, Any], cred: Credential, token: str, body: dict[str, Any],
                 headers_out: dict[str, str] | None = None) -> tuple[int, Any]:
    """调用上游 chat；headers_out 传入 dict 时回填响应头（不改返回值，兼容旧调用）。

    上游把限流重置时间放在响应头（retry-after / anthropic-ratelimit-reset /
    x-ratelimit-reset），之前被丢弃，只能靠响应体猜。需要冷却时调用方传入
    headers_out 即可拿到权威值。
    """
    up = cfg.get("upstream") or {}
    url = _upstream_base(cfg, cred, "chat") + str(up.get("chatPath", ""))
    req = Request(url, data=json.dumps(body, ensure_ascii=False).encode(),
                  headers=_upstream_headers(cred, token), method="POST")
    try:
        with urlopen(req, timeout=int(up.get("timeoutMs") or 300000) / 1000) as res:
            if headers_out is not None:
                headers_out.update({str(k).lower(): str(v) for k, v in res.headers.items()})
            return res.status, res.read().decode("utf-8", "replace")
    except HTTPError as e:
        if headers_out is not None:
            headers_out.update({str(k).lower(): str(v) for k, v in e.headers.items()})
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:
        return 0, str(e)[:300]


def parse_rate_limit_reset(msg: str) -> tuple[int, str] | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\s*UTC\+8", msg)
    if not m:
        return None
    from datetime import datetime, timezone, timedelta
    try:
        dt = datetime(*[int(x) for x in m.groups()], tzinfo=timezone(timedelta(hours=8)))
        return int(dt.timestamp() * 1000), dt.strftime("%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_header_reset(headers: dict[str, str]) -> tuple[int, str] | None:
    """从上游响应头解析限流重置时间 → (绝对毫秒截止, 可读文本)。

    retry-after 是相对秒数（也可能是 HTTP 日期）；anthropic-ratelimit-reset /
    x-ratelimit-reset 是 Unix 秒时间戳。优先用绝对值头，其次 retry-after。
    没有可信头时返回 None，调用方回退到响应体解析。
    """
    if not headers:
        return None
    from datetime import datetime
    from email.utils import parsedate_to_datetime
    # 绝对时间戳头（Unix 秒）
    for name in ("anthropic-ratelimit-reset", "x-ratelimit-reset", "ratelimit-reset"):
        raw = headers.get(name)
        if not raw:
            continue
        try:
            v = float(str(raw).strip())
            if v <= 0:
                continue
            # 秒级时间戳（<1e12）转毫秒；已经是毫秒则直接用。
            until = int(v * 1000) if v < 1e12 else int(v)
            if until <= now_ms() + 7 * 86400_000:  # 防异常值（超过 7 天不采信）
                return until, datetime.fromtimestamp(until / 1000).strftime("%m-%d %H:%M:%S")
        except (ValueError, OverflowError, OSError):
            continue
    # retry-after：相对秒数，或 HTTP 日期（RFC 7231）
    raw = headers.get("retry-after")
    if raw:
        text = str(raw).strip()
        try:
            secs = float(text)
        except ValueError:
            try:
                dt = parsedate_to_datetime(text)
            except (TypeError, ValueError, OverflowError):
                dt = None
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
                until = int(dt.timestamp() * 1000)
                if until > now_ms() and until <= now_ms() + 7 * 86400_000:
                    return until, datetime.fromtimestamp(until / 1000).strftime("%m-%d %H:%M:%S")
        else:
            if secs >= 0:
                until = now_ms() + int(secs * 1000)
                return until, datetime.fromtimestamp(until / 1000).strftime("%m-%d %H:%M:%S")
    return None


# ---------------------------------------------------------------- Anthropic 流式翻译
def sse_events(raw: str) -> list[dict[str, Any]]:
    out = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s.startswith("data:"):
            d = s[5:].strip()
            if d and d != "[DONE]":
                try:
                    out.append(json.loads(d))
                except ValueError:
                    pass
    return out


def format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def map_stop(reason: str | None) -> str:
    return {"length": "max_tokens", "tool_calls": "tool_use", "function_call": "tool_use"}.get(reason or "", "end_turn")


class AnthropicTranslator:
    def __init__(self, model: str, input_tokens: int = 0) -> None:
        self.message_id = "msg_" + secrets.token_hex(12)
        self.model = model
        self.input_tokens = input_tokens
        self.started = False
        self.next_index = 0
        self.open_index: int | None = None
        self.open_type: str | None = None
        self.pending: dict[Any, dict[str, Any]] = {}
        self._anon_counter = 0
        self.stop_reason: str | None = None
        self.output_tokens = 0
        self.reported_input: int | None = None
        # 缓存命中/写入与思考 token：标准 usage 字段，透传给客户端统计工具（ccswitch 等）。
        self.cache_read_tokens = 0
        self.cache_creation_tokens = 0
        self.reasoning_tokens = 0
        self.cache_miss_tokens = 0
        self.usage_extra: dict[str, Any] = {}  # credit/quota 等非标准扩展

    def set_cache_usage(self, read: int = 0, creation: int = 0,
                        reasoning: int = 0, miss: int = 0,
                        extra: dict[str, Any] | None = None) -> None:
        """收到上游 usage 后更新计数（message_start 先发 0 占位，delta 带真实值）。"""
        for attr, val in (("cache_read_tokens", read), ("cache_creation_tokens", creation),
                          ("reasoning_tokens", reasoning), ("cache_miss_tokens", miss)):
            if isinstance(val, (int, float)):
                setattr(self, attr, int(val))
        if isinstance(extra, dict):
            self.usage_extra.update(extra)

    def _usage(self, *, output: int) -> dict[str, Any]:
        """构造带缓存/思考字段的标准 Anthropic usage。"""
        u: dict[str, Any] = {
            "input_tokens": self.reported_input or self.input_tokens,
            "output_tokens": output,
            "cache_read_input_tokens": self.cache_read_tokens,
            "cache_creation_input_tokens": self.cache_creation_tokens,
        }
        if self.reasoning_tokens:
            u["reasoning_tokens"] = self.reasoning_tokens
        # 非标准扩展（credit/quota 等）单独放一个键，不影响标准客户端解析。
        if self.usage_extra:
            u["x-wb-usage"] = dict(self.usage_extra)
        return u

    def _started(self, out: list[dict[str, Any]]) -> None:
        if self.started:
            return
        self.started = True
        out.append(("message_start", {"type": "message_start", "message": {
            "id": self.message_id, "type": "message", "role": "assistant", "model": self.model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": self._usage(output=0)}}))

    def _close(self, out: list) -> None:
        if self.open_index is not None:
            out.append(("content_block_stop", {"type": "content_block_stop", "index": self.open_index}))
            self.open_index = self.open_type = None

    def _open(self, out: list, block: dict[str, Any]) -> int:
        idx = self.next_index
        self.next_index += 1
        self.open_index = idx
        self.open_type = str(block.get("type"))
        out.append(("content_block_start", {"type": "content_block_start", "index": idx, "content_block": block}))
        return idx

    def _text(self, out: list, text: str) -> None:
        if self.open_type != "text":
            self._close(out)
            self._open(out, {"type": "text", "text": ""})
        out.append(("content_block_delta", {"type": "content_block_delta", "index": self.open_index,
                                            "delta": {"type": "text_delta", "text": text}}))

    def _open_tool(self, out: list, e: dict[str, Any]) -> None:
        self._close(out)
        idx = self.next_index
        e["blockIndex"] = self._open(out, {"type": "tool_use", "id": e.get("id") or f"toolu_{idx}",
                                            "name": e.get("name") or "", "input": {}})
        if e.get("args"):
            out.append(("content_block_delta", {"type": "content_block_delta", "index": e["blockIndex"],
                                                "delta": {"type": "input_json_delta", "partial_json": e["args"]}}))
            e["args"] = ""

    def _tool_delta(self, out: list, call: dict[str, Any]) -> None:
        # 优先按上游 index 隔离；无 index 时按 id；都没有则分配匿名序号。
        # key 带类型标签，避免 JSON false 与 0 在 dict 里撞 key（bool 是 int 子类）。
        idx = call.get("index")
        if isinstance(idx, int) and not isinstance(idx, bool):
            key: Any = ("idx", idx)
        elif call.get("id"):
            key = ("id", str(call["id"]))
        else:
            key = ("anon", self._anon_counter)
            self._anon_counter += 1
        e = self.pending.setdefault(key, {"id": None, "name": None, "args": "", "blockIndex": None})
        if call.get("id"):
            e["id"] = call["id"]
        fn = call.get("function") or {}
        if fn.get("name"):
            # 流式里同一 name 会重复发全名，不能拼接（否则 get_weather 变 get_weatherget_weather）
            e["name"] = fn["name"]
        frag = fn.get("arguments") or ""
        if e["blockIndex"] is None:
            e["args"] += frag
            if e.get("name"):
                self._open_tool(out, e)
            return
        if frag:
            out.append(("content_block_delta", {"type": "content_block_delta", "index": e["blockIndex"],
                                                "delta": {"type": "input_json_delta", "partial_json": frag}}))

    def push(self, chunk: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        out: list[tuple[str, dict[str, Any]]] = []
        if not isinstance(chunk, dict):
            return out
        # 响应里的 model 必须保持网关侧模型名（客户端请求名），不能被上游 chunk
        # 覆盖：国际站 hy4 上游回 hy4-flash-free，会让客户端看到和请求不一致的名字。
        # 国内 deepseek 本来就一致，这里统一固定，避免同一别名跨渠道显示不同名。
        u = chunk.get("usage")
        if isinstance(u, dict):
            if isinstance(u.get("prompt_tokens"), int):
                self.reported_input = u["prompt_tokens"]
            if isinstance(u.get("completion_tokens"), int):
                self.output_tokens = u["completion_tokens"]
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            return out
        for ch in choices:
            ch = _as_record(ch)
            delta = _as_record(ch.get("delta"))
            text = delta.get("content")
            if isinstance(text, str) and text:
                self._started(out)
                self._text(out, text)
            calls = delta.get("tool_calls")
            if isinstance(calls, list):
                for call in calls:
                    self._started(out)
                    self._tool_delta(out, _as_record(call))
            if ch.get("finish_reason"):
                self.stop_reason = ch["finish_reason"]
        return out

    def finish(self) -> list[tuple[str, dict[str, Any]]]:
        out: list[tuple[str, dict[str, Any]]] = []
        self._started(out)
        for e in self.pending.values():
            if e.get("blockIndex") is None and e.get("name"):
                self._open_tool(out, e)
        self._close(out)
        out.append(("message_delta", {"type": "message_delta",
                                      "delta": {"stop_reason": map_stop(self.stop_reason), "stop_sequence": None},
                                      "usage": self._usage(output=self.output_tokens)}))
        out.append(("message_stop", {"type": "message_stop"}))
        return out


def events_to_message(events: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    message: dict[str, Any] = {}
    blocks: dict[int, dict[str, Any]] = {}
    raw_args: dict[int, str] = {}
    for event, data in events:
        d = data
        if event == "message_start":
            message = dict(d.get("message") or {})
        elif event == "content_block_start":
            blocks[d["index"]] = dict(d.get("content_block") or {})
        elif event == "content_block_delta":
            block = blocks.get(d["index"])
            if not block:
                continue
            delta = d.get("delta") or {}
            if delta.get("type") == "text_delta":
                block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
            elif delta.get("type") == "input_json_delta":
                raw_args[d["index"]] = raw_args.get(d["index"], "") + str(delta.get("partial_json") or "")
        elif event == "message_delta":
            message["stop_reason"] = (d.get("delta") or {}).get("stop_reason")
            message["stop_sequence"] = (d.get("delta") or {}).get("stop_sequence")
            message["usage"] = {**(message.get("usage") or {}), **(d.get("usage") or {})}
    for i, block in blocks.items():
        if block.get("type") == "tool_use":
            try:
                block["input"] = json.loads(raw_args.get(i) or "{}")
            except ValueError:
                block["input"] = {}
    message["content"] = [blocks[i] for i in sorted(blocks)]
    message.setdefault("type", "message")
    message.setdefault("role", "assistant")
    return message


def estimate_tokens(value: Any) -> int:
    text = value if isinstance(value, str) else json.dumps(value or "", ensure_ascii=False)
    wide = sum(1 for c in text if ord(c) > 0x2e80)
    return (wide * 3 + (len(text) - wide)) // 4 + (1 if (wide * 3 + (len(text) - wide)) % 4 else 0)

# ---------------------------------------------------------------- 日志（兼容原面板用量统计）
LOG_FILE = POOL_DIR / "gateway.log"

# 日志轮转/清理：与旧 TS 网关（src/log.ts）和 wb-credits.py 的口径一致。
# 面板统计只读 gateway.log / .1 / .2，所以最多保留这 3 份，不写 .3。
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 3
LOG_CHECK_INTERVAL_SEC = 3600       # 定时检查周期：1 小时
LOG_MAX_AGE_DAYS = 14               # 轮转文件超过 14 天自动删除


class LogManager:
    """gateway.log 按大小轮转 + 定时清理。以 LOG_FILE 为唯一目标。

    - 写日志时检查大小，超过 LOG_MAX_BYTES 就 gateway.log→.1→.2，最多 LOG_KEEP 份
      （wb-credits.py 只读 .log/.1/.2，所以不产生 .3）。
    - 后台守护线程每 LOG_CHECK_INTERVAL_SEC 检查一次：超龄的轮转文件删除；
      若主日志在无写入时已超限（例如别的进程写的），也补一次轮转。
    任何失败都静默降级，不影响网关主流程。
    """

    def __init__(self, file: Path = LOG_FILE, max_bytes: int = LOG_MAX_BYTES,
                 keep: int = LOG_KEEP, interval: int = LOG_CHECK_INTERVAL_SEC,
                 max_age_days: int = LOG_MAX_AGE_DAYS) -> None:
        self.file = file
        self.max_bytes = max_bytes
        self.keep = keep
        self.interval = interval
        self.max_age_days = max_age_days
        self.lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def rotate_if_needed(self) -> None:
        try:
            with self.lock:
                # 在锁内复核大小，避免并发两次调用重复轮转
                if not self.file.exists() or self.file.stat().st_size < self.max_bytes:
                    return
                # 从最老一份往前挪：.2 删除，.1→.2，主→.1
                for i in range(self.keep - 1, 0, -1):
                    src = Path(f"{self.file}.{i}")
                    if i == self.keep - 1:  # 最老一份直接删
                        if src.exists():
                            src.unlink()
                        continue
                    dst = Path(f"{self.file}.{i + 1}")
                    if src.exists():
                        try:
                            src.replace(dst)
                        except OSError:
                            pass
                self.file.replace(f"{self.file}.1")
        except OSError:
            pass

    def clean_expired(self) -> None:
        """删除超过 max_age_days 的轮转文件（绝不删主日志）。

        与 rotate_if_needed 共用 self.lock，避免删掉刚轮转出来的 .1。
        """
        import time as _t
        cutoff = _t.time() - self.max_age_days * 86400
        with self.lock:
            for i in range(1, self.keep):
                p = Path(f"{self.file}.{i}")
                try:
                    if p.exists() and p.stat().st_mtime < cutoff:
                        p.unlink()
                except OSError:
                    pass

    def _loop(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                self.clean_expired()
                self.rotate_if_needed()
            except Exception:
                pass

    def start(self) -> None:
        """幂等启动定时清理线程（daemon，随进程退出）。"""
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="log-cleanup", daemon=True)
        self._thread.start()

    def append(self, line: str) -> None:
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(time.time()*1000)%1000:03d}Z"
        try:
            self.rotate_if_needed()
            with self.lock:
                with self.file.open("a", encoding="utf-8") as f:
                    f.write(f"[{ts}] {line}\n")
        except OSError:
            pass


LOG_MANAGER = LogManager()


def _log(line: str) -> None:
    LOG_MANAGER.append(line)


# 上游账号级风控响应：code 11140 / "account has been restricted due to unusual
# activity"。区别于普通 403（内容审核/权限），这个必须换号并冷却。
# 只认独特子串：裸 "request illegal"/"restricted" 太宽，会误判普通业务错误。
_RESTRICTED_HINTS = ("11140", "unusual activity", "account has been restricted",
                     "账号受限", "账号异常")


def _failover_limit(cfg: dict, pool: "AccountPool") -> int:
    """换号重试上限：默认最多 3 个号，避免一个请求横扫全池放大风控。

    配置 maxFailoverAccounts 可覆盖；始终 >=1 且不超过池大小。
    """
    try:
        cap = int(cfg.get("maxFailoverAccounts") or 3)
    except (TypeError, ValueError):
        cap = 3
    cap = max(1, cap)
    return min(cap, max(1, len(pool.credentials)))


# 11140 账号级风控：命中后只终止本次请求，并把该账号加入 pausedAccounts
# （持久化、立即退出选号），不影响其它账号继续服务。不再用全局暂停标志——
# 那样会让一个号的风控误伤整池。官方申诉 1-3 工作日，恢复需手动移除暂停。
_PAUSE_WRITE_LOCK = threading.Lock()


def _is_account_restricted(message: Any) -> bool:
    text = str(message or "").lower()
    return any(h in text for h in _RESTRICTED_HINTS)


def pause_account_on_restriction(uid: str, cfg: dict[str, Any] | None = None) -> bool:
    """把命中 11140 的账号加入 pausedAccounts（只停该号，不影响其它号）。

    配置是面板与网关共享的持久化状态，写完即生效；面板卡片会显示「已暂停」。
    用锁串行化读-改-写，避免并发命中时互相覆盖。
    """
    ident = str(uid or "").strip()
    if not ident:
        return False
    with _PAUSE_WRITE_LOCK:
        cfg = cfg if cfg is not None else _load_cfg()
        cur = [str(x).strip() for x in (cfg.get("pausedAccounts") or [])
               if isinstance(x, str) and str(x).strip()]
        low = {x.lower() for x in cur}
        # 去重口径必须与 is_account_paused 一致（uid/uid[:8]/uin/nickname 精确相等）。
        # 旧代码用 startswith 宽松匹配：名单里有 "a1b2" 这类短前缀时会误判"已暂停"
        # 而不写入，但 is_account_paused 精确比较判为未暂停，重启后该号又被选中。
        cred = Credential(uid=ident, uin="", nickname="", access_token="",
                          refresh_token=None, expires_at=None, refresh_expires_at=None,
                          domain=None, enterprise_id=None)
        # 真实账号的 uin/nickname 从池里补齐，确保四候选都参与精确比较。
        for c in POOL.credentials:
            if c.uid == ident or c.uid.startswith(ident) or ident.startswith(c.uid):
                cred = c
                break
        candidates = {str(v).lower() for v in (
            cred.uid, cred.uid[:8] if cred.uid else "", cred.uin, cred.nickname) if v}
        if candidates & low:
            return False
        cur.append(ident)
        cfg["pausedAccounts"] = cur
        try:
            tmp = GW_CONFIG.with_suffix(GW_CONFIG.suffix + ".tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(GW_CONFIG)
            return True
        except OSError:
            return False


def client_status(status: int) -> int:
    if status in (400, 401, 403, 404, 413, 422, 429):
        return status
    return 500


FALLBACK_STATUSES = {400, 403, 404, 413, 422, 429, 500, 502, 503, 504}


def _alias_to_real() -> dict[str, str]:
    """桌面端动态发现的假名 claude-xxx-n → 真实模型（config.json models.curated）。"""
    cfg = _load_cfg()
    out: dict[str, str] = {}
    for item in (cfg.get("models") or {}).get("curated") or []:
        rid = item.get("real") or item.get("id")
        iid = item.get("id")
        if rid and iid:
            out[str(iid)] = str(rid)
            # claude-sonnet-1/2 之类变体剥掉尾部数字
            m = re.fullmatch(r"(.+)-(\d+)", str(iid))
            if m:
                out.setdefault(m.group(1), str(rid))
    return out


def chat_sync(model: str, payload: dict[str, Any],
              preferred: str | None = None) -> dict[str, Any]:
    """OpenAI 格式 payload → WorkBuddy 原生上游 → OpenAI 格式响应。

    供 WorkBuddy 适配器使用，彻底不依赖已停掉的 8789 网关。
    复用本模块的账号池/请求翻译/冷却/换号能力，只把 Anthropic 事件流聚合回
    OpenAI 的 message 结构（工具调用、usage 一并保留）。
    """
    cfg = _load_cfg()
    intl = is_intl_request(model)
    real = resolve_model(model, cfg)
    if intl:
        payload = dict(payload)
        sys_val = payload.get("system")
        if not (isinstance(sys_val, str) and sys_val.strip()):
            payload["system"] = "You are a helpful AI assistant."
    cred = (POOL.pick(preferred, session_key(payload), model=real, realm="intl")
            if intl else POOL.pick(preferred, session_key(payload), model=real))
    if not cred:
        return {"error": {"message": "本机没有可用的 WorkBuddy 账号", "type": "overloaded_error"}}
    req: dict[str, Any] = {
        "model": real,
        "system": "",
        "messages": [],
        "max_tokens": payload.get("max_tokens") or DEFAULT_MAX_TOKENS,
    }
    # OpenAI messages → 原生 body（复用 build_upstream_body 的 _system/_user/_assistant 翻译）
    # 必须先把 OpenAI 特有的 tool_calls / role=tool / image_url 翻译成 Anthropic
    # blocks，否则多轮工具调用与图片会被静默丢弃。
    sys_text, anthropic_msgs = _openai_messages_to_anthropic(payload.get("messages"))
    req["system"] = sys_text
    req["messages"] = anthropic_msgs
    body = build_upstream_body(req, cfg, real, require_system=(cred.realm == "intl"))
    # Anthropic tools → OpenAI function（build_upstream_body 只认 input_schema，这里补一层）
    oa_tools = payload.get("tools") or []
    if oa_tools and "tools" not in body:
        body["tools"] = oa_tools
        if payload.get("tool_choice") is not None:
            body["tool_choice"] = payload["tool_choice"]
    started = now_ms()
    status, res = forward_chat(cfg, cred, POOL.token_for(cred), body)
    if status == 401:
        refreshed = POOL.refresh(cred)
        if refreshed:
            cred = refreshed
            status, res = forward_chat(cfg, cred, POOL.token_for(cred), body)
    if status != 200:
        if status == 403 and _is_account_restricted(res if isinstance(res, str) else ""):
            # 命中 11140：暂停该号（持久化）+ 长冷却（让 service.chat 重试时跳过），
            # 本次返回错误，由上层 for 循环换其他号重试。
            pause_account_on_restriction(cred.uid, cfg)
            POOL.mark_limited(cred.uid, ms=24 * 3600_000)
            _log(f"← {real} account={POOL.label(cred)} 账号受限(11140)，已暂停该号，换其他号重试")
            # 用 rate_limit_error + retryAfterSeconds 让 service.chat 把它当可重试
            # 限流处理：mark_account 后 for 循环自动换下一个未冷却账号。
            return {"error": {"message": '账号受限已暂停，正在切换其他账号 {"retryAfter":14400}',
                              "type": "rate_limit_error", "status": 403, "code": 11140,
                              "retryAfterSeconds": 14400}}
        if status == 429:
            # 上游 429 是「账号×模型」级：只封这个账号的当前模型，
            # 不能写账号级冷却，否则该账号其它模型（如 deepseek）也被一起停用。
            reset = parse_rate_limit_reset(res if isinstance(res, str) else "")
            if reset:
                MODEL_COOLDOWNS.mark(cred.uin or cred.uid, real, reset[0])
            else:
                POOL.note_rate_limit(cred.uid, real, cfg)
        _log(f"← {real} account={POOL.label(cred)} 失败 HTTP {status}")
        return {"error": {"message": safe_error(res),
                          "type": "upstream_error", "status": status}}
    try:
        # 上游返回的是 OpenAI SSE chunk（data: {...delta...}），不是 Anthropic 事件。
        # 必须与 handle_messages() 一样用 AnthropicTranslator.push() 逐个翻译，
        # 再 finish() 收尾，最后 events_to_message() 聚合成一条 message。
        translator = AnthropicTranslator(real, estimate_tokens(payload.get("messages")))
        events: list[tuple[str, dict[str, Any]]] = []
        upstream_usage: dict[str, Any] = {}
        for chunk in sse_events(res if isinstance(res, str) else ""):
            if isinstance(chunk.get("usage"), dict):
                u = chunk["usage"]
                _quota_capture(u, real, POOL.label(cred), endpoint="openai", stream=True, cfg=cfg)
                for src, dst in (("prompt_tokens", "prompt"), ("completion_tokens", "completion"),
                                 ("prompt_cache_hit_tokens", "cached"), ("credit", "credit"),
                                 ("prompt_cache_creation_tokens", "cache_creation"),
                                 ("cache_creation_input_tokens", "cache_creation")):
                    if isinstance(u.get(src), (int, float)):
                        upstream_usage[dst] = u[src]
                # 思考 token / 额度等非标准字段（嵌套字段要单独取）
                reasoning = (u.get("completion_tokens_details") or {}).get("reasoning_tokens") \
                    or u.get("completion_thinking_tokens")
                if isinstance(reasoning, (int, float)):
                    upstream_usage["reasoning"] = int(reasoning)
                for k in ("original_credit", "quota", "prompt_cache_miss_tokens"):
                    if k in u:
                        upstream_usage[k] = u[k]
            events.extend(translator.push(chunk))
        events.extend(translator.finish())
        amsg = events_to_message(events)
    except Exception as e:
        return {"error": {"message": f"响应解析失败：{str(e)[:150]}", "type": "upstream_error"}}
    blocks = amsg.get("content") or []
    text = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    tool_calls = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "tool_use":
            tool_calls.append({"id": str(b.get("id") or ""), "type": "function", "function": {
                "name": str(b.get("name") or ""),
                "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}})
    u = amsg.get("usage") or {}
    # 优先用上游 usage（translator 只有估算的 input_tokens），fallback 到聚合值
    inp = int(upstream_usage.get("prompt") or u.get("input_tokens") or 0)
    out = int(upstream_usage.get("completion") or u.get("output_tokens") or 0)
    message: dict[str, Any] = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    _log_usage(real, started, {"prompt": inp, "completion": out,
                               "cached": upstream_usage.get("cached", 0),
                               "credit": upstream_usage.get("credit", 0)},
               account=POOL.label(cred))
    return {
        "id": str(amsg.get("id") or "chatcmpl-" + uuid.uuid4().hex[:12]),
        "object": "chat.completion", "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if tool_calls else (
                         "length" if amsg.get("stop_reason") == "max_tokens" else "stop")}],
        "usage": {
            "prompt_tokens": inp, "completion_tokens": out, "total_tokens": inp + out,
            # 标准字段：ccswitch 等工具据此统计缓存命中率和思考 token。
            "prompt_tokens_details": {"cached_tokens": int(upstream_usage.get("cached", 0))},
            "completion_tokens_details": {"reasoning_tokens": int(upstream_usage.get("reasoning", 0))},
            "cache_creation_input_tokens": int(upstream_usage.get("cache_creation", 0)),
            # 非标准扩展（credit/quota 等）单独放，不影响标准客户端解析。
            "x-wb-usage": {k: upstream_usage[k] for k in
                           ("credit", "original_credit", "quota", "prompt_cache_miss_tokens")
                           if k in upstream_usage},
        },
    }


def handle_messages(req: dict[str, Any], preferred: str | None = None
                    ) -> tuple[int, Any, bool, dict[str, Any]]:
    """原生处理 Anthropic /v1/messages。

    返回 (http_status, payload, is_stream, meta)。
    is_stream=True 时 payload 是生成器，产出 SSE 字符串块。
    """
    cfg = _load_cfg()
    msgs = req.get("messages")
    if not isinstance(msgs, list):
        return 400, {"type": "error", "error": {"type": "invalid_request", "message": "缺少 messages 数组"}}, False, {}

    default_model = str((cfg.get("models") or {}).get("default") or "deepseek-v4.1-flash")
    requested_raw = req.get("model") if isinstance(req.get("model"), str) and req.get("model") else default_model
    requested = re.sub(r"\[1m\]$", "", requested_raw, flags=re.I)
    intl = is_intl_request(requested)
    requested = _alias_to_real().get(requested, requested)
    wants_stream = req.get("stream") is True
    meta: dict[str, Any] = {}
    if intl:
        # 国际站要求 body.messages[0] 为 system；Claude Code 常不带 system，
        # 这里补一条最小 system，避免 11128 first message is not system prompt。
        req = dict(req)
        sys_val = req.get("system")
        if not (isinstance(sys_val, str) and sys_val.strip()) and not (
                isinstance(sys_val, list) and any(
                    isinstance(b, dict) and str(b.get("text") or "").strip() for b in sys_val)):
            req["system"] = "You are a helpful AI assistant."

    # 先用首个候选模型避让模型级冷却：首次选号也可能猜中正在限流的账号。
    # 普通请求不传 realm（None）：pick 内部按 intlPreferredModels 决定是否优先国际号，
    # 只有显式 deepseek-intl 别名才强制 realm='intl'。
    cred = (POOL.pick(preferred, session_key(req),
                      model=model_candidates(requested, cfg)[0], realm="intl")
            if intl else
            POOL.pick(preferred, session_key(req),
                      model=model_candidates(requested, cfg)[0]))
    if not cred:
        return 503, {"type": "error", "error": {"type": "overloaded_error", "message": "本机没有可用的 WorkBuddy 账号"}}, False, meta
    route = "pin" if preferred else ("sticky" if cfg.get("stickyRouting") else "rotate")
    effort_in = (req.get("output_config") or {}).get("effort") or \
        ("low" if (req.get("thinking") or {}).get("type") == "disabled" else "-")
    effort_out = resolve_effort(req, cfg) or "off"
    _log(f"→ {'流式' if wants_stream else '非流式'} model={requested} account={POOL.label(cred)} route={route} effort={effort_in}→{effort_out}")
    meta["account"] = POOL.label(cred)

    candidates = model_candidates(requested, cfg)
    last_status, last_message, used_model = 0, "", candidates[0]

    for model in candidates:
        used_model = model
        body = build_upstream_body(req, cfg, model, require_system=(cred.realm == "intl"))
        started = now_ms()
        resp_headers: dict[str, str] = {}
        status, res = forward_chat(cfg, cred, POOL.token_for(cred), body, resp_headers)
        token_expired = False

        if status == 401:
            token_expired = True
            refreshed = POOL.refresh(cred)
            if refreshed:
                cred = refreshed
                _log(f"   {POOL.label(cred)} 令牌已刷新，重试")
                resp_headers.clear()  # 刷新重试的响应头不能沿用旧 401 的头
                status, res = forward_chat(cfg, cred, POOL.token_for(cred), body, resp_headers)
            else:
                # 401 且刷新失败：access token 已被上游明确拒绝 → 完全不可用，必须重登。
                POOL.mark_auth_rejected(cred.uid)

        if status == 200:
            MODEL_COOLDOWNS.clear(cred.uin or cred.uid, model)
            meta.update(used_model=model, started=started)
            return _serve_success(res, model, req, wants_stream, meta)

        last_status = status
        last_message = res if isinstance(res, str) else ""
        # 首次 429 是否已记账：主分支这里记一次，下面 retry 循环首次迭代
        # （cur==cred）也会记。若重复记，recent_429 从 1 变 2，直接触发
        # "连续二次才升级账号级冷却"的分支，与"第一次只冷模型"的设计相反。
        first_429_recorded = False
        if status == 429:
            # 优先用上游响应头的权威重置时间，回退到响应体文本解析。
            reset = parse_header_reset(resp_headers) or parse_rate_limit_reset(last_message)
            if reset:
                MODEL_COOLDOWNS.mark(cred.uin or cred.uid, model, reset[0])
            else:
                POOL.note_rate_limit(cred.uid, model, cfg)
            first_429_recorded = True
        # 内容救援记忆（默认关闭）：同形状请求若已确认必须 strip，直接发无 system 的 body
        mem_enabled = bool(cfg.get("contentRescueMemory", False))
        shape_key = _strip_shape_key(body, model) if mem_enabled else ""
        mem_state = _strip_memory_get(shape_key) if shape_key else None
        mem_hit_sent = False  # 记忆命中已发过一次 strip 请求，不能再重复发
        if mem_enabled and mem_state == "ok":
            no_sys = {**body, "messages": [m for m in body["messages"] if m.get("role") != "system"]}
            _log(f"   {model} 命中内容救援记忆，直接丢弃 system")
            status, res = forward_chat(cfg, cred, POOL.token_for(cred), no_sys)
            last_status, last_message = status, res if isinstance(res, str) else ""
            mem_hit_sent = True
            if status == 200:
                MODEL_COOLDOWNS.clear(cred.uin or cred.uid, model)
                meta.update(used_model=model, started=started)
                return _serve_success(res, model, req, wants_stream, meta)
            # 记忆已失效（strip 后仍被拒）：写回 fail，后续同形状不再走记忆
            if status == 400 and "11128" in last_message:
                _strip_memory_put(shape_key, "fail")

        if mem_enabled and mem_state == "fail" and cfg.get("contentRescueSkipOnFail", False):
            _log(f"   {model} 内容救援记忆=失败，跳过 strip 重试")
            return client_status(400), {"type": "error", "error": {"type": "api_error",
                        "message": safe_error(last_message) or "上游内容校验失败"}}, False, meta

        if (not mem_hit_sent and cfg.get("stripSystemOnReject")
                and status == 400 and "11128" in last_message
                and cred.realm != "intl"):
            # 国际站要求必须有 system，丢弃 system 只会触发 first message is not
            # system prompt；国际号不做这项重试，直接走换号/回落。
            no_sys = {**body, "messages": [m for m in body["messages"] if m.get("role") != "system"]}
            _log(f"   {model} 命中渠道校验(11128)，丢弃 system 重试")
            status, res = forward_chat(cfg, cred, POOL.token_for(cred), no_sys)
            last_status = status
            last_message = res if isinstance(res, str) else ""
            if status == 200:
                if shape_key:
                    _strip_memory_put(shape_key, "ok")
                MODEL_COOLDOWNS.clear(cred.uin or cred.uid, model)
                meta.update(used_model=model, started=started)
                return _serve_success(res, model, req, wants_stream, meta)
            if shape_key:
                _strip_memory_put(shape_key, "fail")

        # 换号相关分支（401/429/403）共用：cur=实际承载请求的账号，tried=已试过的账号。
        # 三类分支可能先后发生（如 401 换号后拿到 403），必须共享状态。
        cur = cred
        tried = {cred.uid}

        if token_expired and status == 401:
            # 登录态失效且刷新失败：标记该账号冷却，改用其它账号重试，避免 sticky
            # 路由反复选中同一个失效账号导致一直报错。
            POOL.mark_limited(cred.uid, ms=int(cfg.get("authFailureCooldownMs") or 300_000))
            if not preferred:
                # 只在仍是 401 时继续换号；拿到 403/429/200 就跳出，交给对应分支处理，
                # 否则会吞掉换号后账号返回的 403 风控（不冷却、下次还选中）。
                while status == 401 and len(tried) < _failover_limit(cfg, POOL):
                    nxt = POOL.pick(None, session_key(req), model=model)
                    if not nxt or nxt.uid in tried:
                        # 候选都试过或被冷却：退化为按 cursor 顺序找一个没试过的
                        nxt = None
                        for cand in POOL.credentials:
                            if cand.uid not in tried:
                                nxt = cand
                                break
                    if not nxt or nxt.uid in tried:
                        break
                    _log(f"   {POOL.label(cur)} 登录态失效(401)，换 {POOL.label(nxt)} 重试")
                    cur = nxt
                    tried.add(nxt.uid)
                    attempt_start = now_ms()
                    status, res = forward_chat(cfg, cur, POOL.token_for(cur), body)
                    last_status, last_message = status, res if isinstance(res, str) else ""
                    if status == 401:
                        refreshed = POOL.refresh(cur)
                        if refreshed:
                            cur = refreshed
                            status, res = forward_chat(cfg, cur, POOL.token_for(cur), body)
                            last_status, last_message = status, res if isinstance(res, str) else ""
                    if status == 200:
                        cred = cur  # 后续模型候选也用已验证可用的账号
                        MODEL_COOLDOWNS.clear(cur.uin or cur.uid, model)
                        meta.update(used_model=model, started=attempt_start, account=POOL.label(cur))
                        return _serve_success(res, model, req, wants_stream, meta)
                    if status == 401:
                        POOL.mark_limited(cur.uid, ms=int(cfg.get("authFailureCooldownMs") or 300_000))
            if status == 401:
                return 401, {"type": "error", "error": {"type": "authentication_error",
                            "message": "所有账号登录态均已失效且刷新失败，请在 WorkBuddy 桌面端重新登录"}}, False, meta

        if cfg.get("retryOnRateLimit") and status == 429 and not preferred:
            # 换上来的账号也可能是登录态失效：只按 429 循环会立刻退出，
            # 把 401 当成最终错误返回（后续健康账号没被试过）。
            while status in (429, 401) and len(tried) < _failover_limit(cfg, POOL):
                # 429 只记模型级（账号级会把该账号其它模型一起停掉）；
                # 401 才是账号级失效，由下面的分支记账号级冷却。
                # 换号后的响应头由下面 forward_chat 的 resp_headers 回填，优先用它。
                reset = parse_header_reset(resp_headers) or parse_rate_limit_reset(last_message)
                if status == 429:
                    # 循环首次迭代的 cur 就是主分支那个 cred，已经记过一次，跳过；
                    # 换到别的账号后的 429 才在这里记。
                    if not (first_429_recorded and cur.uid == cred.uid):
                        if reset:
                            MODEL_COOLDOWNS.mark(cur.uin or cur.uid, model, reset[0])
                        else:
                            POOL.note_rate_limit(cur.uid, model, cfg)
                    first_429_recorded = False
                    # 换号前短退避：避免 429 后立刻把下一个账号也打爆。
                    # 0.25s 起步指数到 2s，±20% 抖动；只影响重试路径，不阻塞首请求。
                    _rb = min(2.0, 0.25 * (2 ** min(len(tried) - 1, 3)))
                    time.sleep(_rb * random.uniform(0.8, 1.2))
                # 传 model 让 pick 同时避开该模型的冷却；POOL.pick 仍是 fail-open，
                # 全部候选都被挡时会硬返回一个账号，所以还要排除已经试过的。
                nxt = POOL.pick(None, session_key(req), model=model)
                if nxt and nxt.uid in tried:
                    nxt = None
                if nxt is None:
                    nxt = next((c for c in POOL.credentials if c.uid not in tried), None)
                if not nxt or nxt.uid in tried:
                    break
                _log(f"   {POOL.label(cur)} 限流(429)，换 {POOL.label(nxt)} 重试")
                cur = nxt
                tried.add(nxt.uid)
                attempt_start = now_ms()
                resp_headers.clear()  # 换号后重新采集该账号的响应头
                status, res = forward_chat(cfg, cur, POOL.token_for(cur), body, resp_headers)
                last_status = status
                last_message = res if isinstance(res, str) else ""
                if status == 401:
                    refreshed = POOL.refresh(cur)
                    if refreshed:
                        cur = refreshed
                        resp_headers.clear()  # 刷新重试的响应头不能沿用旧 401 的头
                        status, res = forward_chat(cfg, cur, POOL.token_for(cur), body, resp_headers)
                        last_status = status
                        last_message = res if isinstance(res, str) else ""
                    if status == 401:
                        # 失效账号要打账号级冷却，否则下一轮 pick 还会选中它
                        POOL.mark_limited(cur.uid, ms=int(cfg.get("authFailureCooldownMs") or 300_000))
                if status == 200:
                    MODEL_COOLDOWNS.clear(cur.uin or cur.uid, model)
                    meta.update(used_model=model, started=attempt_start, account=POOL.label(cur))
                    return _serve_success(res, model, req, wants_stream, meta)
            if status == 429:
                return 429, {"type": "error", "error": {"type": "rate_limit_error",
                            "message": "所有账号都在限流中，等一会儿再试"}}, False, meta
            if status == 401:
                return 401, {"type": "error", "error": {"type": "authentication_error",
                            "message": "所有账号登录态均已失效且刷新失败，请在 WorkBuddy 桌面端重新登录"}}, False, meta

        # 账号级风控：HTTP 403 + 11140 (request illegal / restricted / unusual activity)。
        # 上游因单号高频/异常活动临时限制该账号，换号有意义；必须给被限制账号打
        # 账号级冷却，否则 sticky 下一轮又会选到它，反复 403。
        # 注意：403 可能发生在第一次请求，也可能在 429 换号循环之后——此时 cur 是
        # 实际返回 403 的账号、tried 已含所有试过的号，必须沿用，不能退回 cred。
        if status == 403 and _is_account_restricted(last_message) and not preferred:
            # 命中 11140 账号级风控：把该号加入 pausedAccounts（持久化、立即退出
            # 选号），本次请求继续换其他号重试——用户无感，坏号不再被选中。
            # 不做全局暂停（一个号的风控不应误伤整池），也不立即返回错误。
            paused = pause_account_on_restriction(cur.uid, cfg)
            POOL.mark_limited(cur.uid, ms=24 * 3600_000)  # 内存冷却兜底（最多 24h）
            _log(f"   {POOL.label(cur)} 账号受限(403/11140)，已暂停该号"
                 f"{'（写入配置）' if paused else '（已暂停或写配置失败）'}，换其他号重试")
            status = last_status
            while len(tried) < _failover_limit(cfg, POOL):
                nxt = POOL.pick(None, session_key(req), model=model)
                if not nxt or nxt.uid in tried:
                    nxt = next((c for c in POOL.credentials
                                if c.uid not in tried and c.uid != cur.uid), None)
                if not nxt or nxt.uid in tried:
                    break
                _log(f"   换 {POOL.label(nxt)} 重试")
                cur = nxt
                tried.add(nxt.uid)
                attempt_start = now_ms()
                _st, res = forward_chat(cfg, cur, POOL.token_for(cur), body)
                last_status, last_message = _st, res if isinstance(res, str) else ""
                if last_status == 200:
                    MODEL_COOLDOWNS.clear(cur.uin or cur.uid, model)
                    meta.update(used_model=model, started=attempt_start, account=POOL.label(cur))
                    return _serve_success(res, model, req, wants_stream, meta)
                if last_status == 403 and _is_account_restricted(last_message):
                    # 换到的号也被风控：同样暂停它，继续换（受 _failover_limit 约束）
                    pause_account_on_restriction(cur.uid, cfg)
                    POOL.mark_limited(cur.uid, ms=24 * 3600_000)
            # 同步 cred：若所有候选都失败、下面进入模型回退，下一轮必须用已验证
            # 可用的 cur 而不是原始已被暂停的 cred（401 分支在 1944 行已这么做）。
            cred = cur
            status = last_status

        if not cfg.get("modelFallback") or status not in FALLBACK_STATUSES:
            _log(f"   {model} 失败 HTTP {status}，放弃")
            from .auto_route import classify_error
            err = {"type": "api_error", "message": safe_error(last_message) or f"上游 HTTP {status}"}
            err["class"] = classify_error({"error": err}, status=status)
            return client_status(status), {"type": "error", "error": err}, False, meta
        _log(f"   {model} 不可用（HTTP {status}），尝试下一个模型")

    from .auto_route import classify_error
    err = {"type": "api_error",
           "message": f"所有候选模型均不可用，最后一个错误：{safe_error(last_message) or '未知'}"}
    err["class"] = classify_error({"error": err}, status=last_status)
    return client_status(last_status), {"type": "error", "error": err}, False, meta


def _serve_success(upstream: Any, model: str, req: dict[str, Any], wants_stream: bool,
                   meta: dict[str, Any]) -> tuple[int, Any, bool, dict[str, Any]]:
    """把上游 SSE 包装成 Anthropic 流或聚合响应。"""
    input_est = estimate_tokens(req.get("messages")) + estimate_tokens(req.get("system")) + estimate_tokens(req.get("tools"))
    translator = AnthropicTranslator(model, input_est)
    usage: dict[str, Any] = {}
    # 流式响应在 handle_messages 返回后才被消费，此时调用方已记过路由日志，
    # usage 必然为空。把可变字典放进 meta，调用方在流结束后读它就能拿到真实用量。
    meta["usage"] = usage

    def events() -> Any:
        """产出 (event, data) 元组，供流式序列化与非流式聚合共用。"""
        logged = False
        try:
            # 流式时先发 message_start 占位：上游大上下文预填充可能耗时 20s+，
            # Claude Desktop 若长时间收不到任何字节会读超时并 ECONNRESET。
            # Anthropic 协议允许 message_start 内容为空，后续 delta 继续填充。
            if wants_stream and not translator.started:
                first: list[tuple[str, dict[str, Any]]] = []
                translator._started(first)
                for ev, d in first:
                    yield ev, d
            for data in sse_events(_read_all(upstream)):
                if isinstance(data.get("usage"), dict):
                    u = data["usage"]
                    _quota_capture(u, model, str(meta.get("account") or ""),
                                   endpoint="anthropic", stream=wants_stream)
                    for src, dst in (("prompt_tokens", "prompt"), ("completion_tokens", "completion"),
                                     ("prompt_cache_hit_tokens", "cached"), ("credit", "credit")):
                        if isinstance(u.get(src), (int, float)):
                            usage[dst] = u[src]
                    # 透传缓存/思考/额度字段给客户端（ccswitch 等统计工具）
                    creation = u.get("prompt_cache_creation_tokens") or u.get("cache_creation_input_tokens") or 0
                    reasoning = (u.get("completion_tokens_details") or {}).get("reasoning_tokens") \
                        or u.get("completion_thinking_tokens") or 0
                    extra = {k: u[k] for k in ("credit", "original_credit", "quota")
                             if k in u}
                    if "prompt_cache_miss_tokens" in u:
                        extra["cache_miss_tokens"] = u["prompt_cache_miss_tokens"]
                    translator.set_cache_usage(read=usage.get("cached", 0), creation=creation,
                                               reasoning=reasoning, miss=u.get("prompt_cache_miss_tokens", 0),
                                               extra=extra)
                for ev, d in translator.push(data):
                    yield ev, d
            for ev, d in translator.finish():
                yield ev, d
        finally:
            # 客户端提前断连/生成器未消费完时也要记账，避免 credit 漏计。
            if not logged:
                logged = True
                _log_usage(model, meta.get("started", now_ms()), usage,
                           account=str(meta.get("account") or ""))

    if wants_stream:
        return 200, (format_sse(ev, d) for ev, d in events()), True, meta
    return 200, events_to_message(list(events())), False, meta


def _read_all(upstream: Any) -> str:
    if isinstance(upstream, str):
        return upstream
    try:
        return upstream.read().decode("utf-8", "replace")
    except Exception:
        return ""


def _log_usage(model: str, started: int, usage: dict[str, Any], account: str = "") -> None:
    ms = now_ms() - started
    out = usage.get("completion", "?")
    inp = usage.get("prompt", "?")
    cached = usage.get("cached", 0)
    rate = f" {round(out*1000/ms)}tok/s" if isinstance(out, (int, float)) and ms > 0 else ""
    acct = f" account={account}" if account else ""
    _log(f"← {model}{acct} in={inp} out={out} cache={cached} credit={usage.get('credit', 0)} {ms}ms{rate}")
