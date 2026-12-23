"""统一账号池治理层：sticky 选号 / 冷却 / preflight / 健康检测。

边界（重要）：WorkBuddy 有自己的 6 号池和完整的 429 换号 + token 刷新，
在 core/workbuddy_native.py 里实现，不走本层。本层服务于新 5 家平台——
它们目前每家只有一个本机登录态账号，所以「429 换号」实际退化为
「模型级冷却 + 明确等待时间」，不会假装存在多账号轮换。

所有状态落盘到 data/hub-cooldowns.json，重启后仍生效。网关(8899)和面板(8798)
是不同进程，所以每次访问都从磁盘重载，以文件为唯一事实来源。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .adapter import DATA_DIR, read_json, write_json
from .models import Account

COOL_FILE = DATA_DIR / "hub-cooldowns.json"
DEFAULT_ACCOUNT_MS = 60_000
DEFAULT_MODEL_MS = 60_000
FAIL_THRESHOLD = 3
DISABLE_MS = 5 * 60_000
MAX_COOL_MS = 24 * 3600_000


def _safe_int(value: Any, default: int = 0) -> int:
    """损坏的状态值按默认处理，避免健康/metrics 端点整体 500。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def now_ms() -> int:
    return int(time.time() * 1000)


# retryAfter / retry_after 是「相对秒数」；reset / reset_at 是「绝对时间戳」。
_RETRY_MS_RE = re.compile(r'"retry_after_ms"\s*:\s*"?(\d+(?:\.\d+)?)"?', re.I)
_RETRY_REL_RE = re.compile(r'"(?:retryAfter|retry_after)"\s*:\s*"?(\d+(?:\.\d+)?)"?', re.I)
_RETRY_ABS_RE = re.compile(r'"(?:reset|reset_at|resetAt)"\s*:\s*"?(\d+(?:\.\d+)?)"?', re.I)


def parse_retry_ms(text: str) -> int | None:
    """解析上游错误体里的重试时间，统一返回「相对毫秒」。

    retryAfter / retry_after 是相对秒数：小于 1e12 乘 1000，否则已是毫秒。
    reset / reset_at 是绝对时间戳：需减去当前时间换算成相对时长。
    两种来源都返回相对毫秒，可直接用于 sleep 或与 now_ms() 相加得到绝对截止；
    已过期的绝对时间戳返回 None，让调用方使用默认冷却。
    """
    if not text:
        return None
    now = now_ms()
    m = _RETRY_MS_RE.search(text)
    if m:
        try:
            return int(float(m.group(1)))
        except ValueError:
            return None
    m = _RETRY_REL_RE.search(text)
    if m:
        try:
            v = float(m.group(1))
        except ValueError:
            return None
        return int(v * 1000) if v < 1e12 else int(v)
    m = _RETRY_ABS_RE.search(text)
    if m:
        try:
            v = float(m.group(1))
        except ValueError:
            return None
        if v < 1e12:  # 绝对秒
            v *= 1000
        delta = int(v) - now
        # 已过期/恰好到期：返回 None 让调用方用默认冷却，
        # 不要返回 0（调用方 `if retry_rel` 会当假值，语义虽同但更易误读）。
        return delta if delta > 0 else None
    return None


class Governance:
    """线程安全 + 跨进程一致的冷却/健康状态存储。mark 才写盘。"""

    def __init__(self, path: Path = COOL_FILE) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.data: dict[str, Any] = {}

    def _load(self) -> None:
        """调用方必须已持有 self.lock。以磁盘为准重载。"""
        raw = read_json(self.path, {})
        self.data = raw if isinstance(raw, dict) else {}
        for bucket in ("accounts", "models", "health", "platforms"):
            if not isinstance(self.data.get(bucket), dict):
                self.data[bucket] = {}

    def _write(self) -> None:
        write_json(self.path, self.data, backup=True)

    def _prune(self) -> None:
        now = now_ms()
        for bucket in ("accounts", "models"):
            for key, val in list(self.data[bucket].items()):
                try:
                    expired = int(val) <= now
                except (TypeError, ValueError):
                    expired = True
                if expired:
                    self.data[bucket].pop(key, None)

    @staticmethod
    def account_key(platform: str, uid: str) -> str:
        return f"{platform}|{uid}"

    @staticmethod
    def model_key(platform: str, uid: str, model: str) -> str:
        return f"{platform}|{uid}|{model}"

    # --- 冷却 -------------------------------------------------------------
    def account_until(self, platform: str, uid: str) -> int:
        with self.lock:
            self._load()
            self._prune()
            try:
                return int(self.data["accounts"].get(self.account_key(platform, uid), 0) or 0)
            except (TypeError, ValueError):
                return 0

    def model_until(self, platform: str, uid: str, model: str) -> int:
        with self.lock:
            self._load()
            self._prune()
            try:
                return int(self.data["models"].get(self.model_key(platform, uid, model), 0) or 0)
            except (TypeError, ValueError):
                return 0

    def mark_account(self, platform: str, uid: str, until_ms: int | None = None,
                     ms: int = DEFAULT_ACCOUNT_MS) -> int:
        now = now_ms()
        until = min(max(until_ms if until_ms is not None else now + max(1000, ms), now + 1000), now + MAX_COOL_MS)
        with self.lock:
            self._load()
            key = self.account_key(platform, uid)
            self.data["accounts"][key] = max(until, int(self.data["accounts"].get(key, 0) or 0))
            self._write()
            return int(self.data["accounts"][key])

    def mark_model(self, platform: str, uid: str, model: str, until_ms: int | None = None,
                   ms: int = DEFAULT_MODEL_MS) -> int:
        now = now_ms()
        until = min(max(until_ms if until_ms is not None else now + max(1000, ms), now + 1000), now + MAX_COOL_MS)
        with self.lock:
            self._load()
            key = self.model_key(platform, uid, model)
            self.data["models"][key] = max(until, int(self.data["models"].get(key, 0) or 0))
            self._write()
            return int(self.data["models"][key])

    def clear(self, platform: str, uid: str, model: str | None = None) -> None:
        with self.lock:
            self._load()
            self.data["accounts"].pop(self.account_key(platform, uid), None)
            if model:
                self.data["models"].pop(self.model_key(platform, uid, model), None)
            self._write()

    # --- 平台级熔断 -------------------------------------------------------
    @staticmethod
    def _plat_key(platform: str) -> str:
        return f"platform:{platform}"

    def platform_disabled_until(self, platform: str) -> int:
        """平台级熔断截止时间（毫秒）；连续失败达阈值后临时移除渠道。"""
        with self.lock:
            self._load()
            st = self.data["platforms"].get(self._plat_key(platform))
            if not isinstance(st, dict):
                return 0
            try:
                return int(st.get("disabledUntil", 0) or 0)
            except (TypeError, ValueError):
                return 0

    def is_platform_down(self, platform: str) -> bool:
        return self.platform_disabled_until(platform) > now_ms()

    def note_platform_failure(self, platform: str, error: str, *, threshold: int = 3,
                              disable_ms: int = DISABLE_MS) -> None:
        with self.lock:
            self._load()
            key = self._plat_key(platform)
            st = dict(self.data["platforms"].get(key) or {})
            st["fails"] = _safe_int(st.get("fails")) + 1
            st["lastError"] = str(error)[:200]
            st["lastAt"] = now_ms()
            if st["fails"] >= max(1, threshold):
                until = now_ms() + max(1000, disable_ms)
                st["disabledUntil"] = max(_safe_int(st.get("disabledUntil")), until)
                st["fails"] = 0
            self.data["platforms"][key] = st
            self._write()

    def note_platform_success(self, platform: str) -> None:
        with self.lock:
            self._load()
            key = self._plat_key(platform)
            st = self.data["platforms"].get(key)
            if not isinstance(st, dict):
                return
            changed = bool(st.get("fails") or st.get("disabledUntil"))
            st["fails"] = 0
            st.pop("disabledUntil", None)
            st["lastOkAt"] = now_ms()
            if changed:
                self._write()

    # --- 健康 -------------------------------------------------------------
    def health_state(self, platform: str, uid: str) -> dict[str, Any]:
        with self.lock:
            self._load()
            st = self.data["health"].get(self.account_key(platform, uid))
            return dict(st) if isinstance(st, dict) else {}

    def is_disabled(self, platform: str, uid: str) -> bool:
        try:
            return int(self.health_state(platform, uid).get("disabledUntil", 0) or 0) > now_ms()
        except (TypeError, ValueError):
            return False

    def note_failure(self, platform: str, uid: str, error: str) -> None:
        with self.lock:
            self._load()
            key = self.account_key(platform, uid)
            st = dict(self.data["health"].get(key) or {})
            st["fails"] = int(st.get("fails", 0) or 0) + 1
            st["lastError"] = str(error)[:200]
            st["lastAt"] = now_ms()
            if st["fails"] >= FAIL_THRESHOLD:
                st["disabledUntil"] = now_ms() + DISABLE_MS
                st["fails"] = 0
            self.data["health"][key] = st
            self._write()

    def note_success(self, platform: str, uid: str) -> None:
        with self.lock:
            self._load()
            key = self.account_key(platform, uid)
            st = self.data["health"].get(key)
            if not isinstance(st, dict):
                return
            changed = bool(st.get("fails") or st.get("disabledUntil"))
            st["fails"] = 0
            st.pop("disabledUntil", None)
            st["lastOkAt"] = now_ms()
            if changed:
                self._write()

    # --- 选号 -------------------------------------------------------------
    def pick(self, platform: str, accounts: list[Account], model: str, *,
             session_key: str | None = None, preferred: str | None = None) -> Account | None:
        """按 sticky 哈希选号，跳过禁用/冷却；全冷却时返回 sticky 命中的账号。"""
        usable = [a for a in accounts if not self.is_disabled(platform, a.uid)]
        if preferred:
            for a in usable:
                if a.uid == preferred or a.uin == preferred:
                    return a
        if not usable:
            return None
        if session_key:
            digest = hashlib.sha256(session_key.encode("utf-8")).digest()
            start = int.from_bytes(digest[:8], "big") % len(usable)
        else:
            start = 0
        for i in range(len(usable)):
            acct = usable[(start + i) % len(usable)]
            if not self.account_until(platform, acct.uid) and not self.model_until(platform, acct.uid, model):
                return acct
        return usable[start % len(usable)]

    def wait_reason(self, platform: str, uid: str, model: str) -> str:
        """给客户端看的等待说明，不暴露凭据。"""
        parts = []
        for name, until in (("账号", self.account_until(platform, uid)),
                            ("模型", self.model_until(platform, uid, model))):
            if until > now_ms():
                sec = (until - now_ms()) // 1000
                parts.append(f"{name}冷却剩余约 {sec}s")
        st = self.health_state(platform, uid)
        if self.is_disabled(platform, uid):
            sec = (_safe_int(st.get("disabledUntil")) - now_ms()) // 1000
            parts.append(f"账号连续失败已临时停用，剩余约 {sec}s")
        return "；".join(parts)

    def snapshot(self) -> dict[str, Any]:
        """供 /api/health 展示，不含敏感字段。"""
        with self.lock:
            self._load()
            self._prune()
            return {
                "accounts": dict(self.data["accounts"]),
                "models": dict(self.data["models"]),
                "platforms": {
                    k.removeprefix("platform:"): {"fails": v.get("fails", 0),
                        "disabled": bool(_safe_int(v.get("disabledUntil")) > now_ms()),
                        "lastError": v.get("lastError", "")}
                    for k, v in self.data["platforms"].items() if isinstance(v, dict)
                },
                "health": {
                    k: {"fails": v.get("fails", 0), "disabled": bool(
                        _safe_int(v.get("disabledUntil")) > now_ms()),
                        "lastError": v.get("lastError", "")}
                    for k, v in self.data["health"].items() if isinstance(v, dict)
                },
            }


GOVERNANCE = Governance()


class RateGate:
    """每账号并发 1 + 最小调用间隔；有界等待，超时 fail-open 放行。

    参考 qoder2api-hub risk-control-and-queueing：突发并发会放大上游排队概率，
    默认串行 + 400ms 间隔能显著降低触发率；但绝不无限等待阻塞请求。
    """

    MAX_KEYS = 200
    IDLE_TTL_SEC = 3600

    def __init__(self, min_interval_ms: int = 400, max_wait_s: float = 8.0) -> None:
        self.min_interval = min_interval_ms / 1000.0
        self.max_wait = max_wait_s
        self._locks: dict[str, threading.Lock] = {}
        self._last: dict[str, float] = {}
        self._touched: dict[str, float] = {}
        self._in_flight: dict[str, int] = {}   # 当前占用槽位的请求数（并发上限 1 时为 0/1）
        self._waiting: dict[str, int] = {}     # 正在等待锁的请求数
        self._guard = threading.Lock()

    def _prune(self) -> None:
        """在 _guard 内调用：清理长期未用的账号锁，避免 uid 漂移导致内存增长。"""
        now = time.monotonic()
        idle = [k for k, t in self._touched.items() if now - t > self.IDLE_TTL_SEC]
        for k in idle:
            self._locks.pop(k, None)
            self._last.pop(k, None)
            self._touched.pop(k, None)
        if len(self._locks) > self.MAX_KEYS:
            for k in sorted(self._touched, key=self._touched.get)[:len(self._locks) - self.MAX_KEYS]:
                self._locks.pop(k, None)
                self._last.pop(k, None)
                self._touched.pop(k, None)

    def _key(self, platform: str, uid: str) -> str:
        return f"{platform}:{uid}"

    @contextmanager
    def slot(self, platform: str, uid: str) -> Iterator[bool]:
        """占用一个账号槽位：锁覆盖整个上游调用，退出时释放。

        用法：`with RATE_GATE.slot(p, uid): result = adapter.chat(...)`。
        拿不到锁/等待超时时 fail-open，仍 yield False 放行（不永久阻塞请求）。
        """
        key = self._key(platform, uid)
        with self._guard:
            self._prune()
            lock = self._locks.setdefault(key, threading.Lock())
            self._touched[key] = time.monotonic()
        with self._guard:
            self._waiting[key] = self._waiting.get(key, 0) + 1
        acquired = lock.acquire(timeout=self.max_wait)
        with self._guard:
            self._waiting[key] = max(0, self._waiting.get(key, 1) - 1)
            if acquired:
                self._in_flight[key] = self._in_flight.get(key, 0) + 1
        try:
            if acquired:
                try:
                    write_gate_state()  # 进入时立刻落盘，面板能看到 in_flight=1
                except NameError:
                    pass
                with self._guard:
                    last = self._last.get(key, 0.0)
                wait = self.min_interval - (time.monotonic() - last)
                if wait > 0:
                    time.sleep(min(wait, self.max_wait))
                with self._guard:
                    self._last[key] = time.monotonic()  # 在持锁期间更新，严格保证间隔
            yield acquired
        finally:
            if acquired:
                with self._guard:
                    self._in_flight[key] = max(0, self._in_flight.get(key, 1) - 1)
                lock.release()
            # 状态变化时落盘，面板进程只读文件即可看到实时并发（失败静默）。
            try:
                write_gate_state()
            except NameError:
                pass


    def snapshot(self) -> dict[str, Any]:
        """按平台聚合并发状态（只读，供面板展示）。"""
        with self._guard:
            per: dict[str, Any] = {}
            for key, n in self._in_flight.items():
                platform = key.split(":", 1)[0]
                slot = per.setdefault(platform, {"in_flight": 0, "waiting": 0, "accounts": 0})
                slot["in_flight"] += n
                slot["accounts"] += 1
            for key, n in self._waiting.items():
                platform = key.split(":", 1)[0]
                per.setdefault(platform, {"in_flight": 0, "waiting": 0, "accounts": 0})["waiting"] += n
            for slot in per.values():
                slot["parallel_limit"] = 1
            return per


GATE_STATE_FILE = DATA_DIR / "gate-state.json"


def write_gate_state() -> None:
    """网关把并发快照写共享文件，供面板进程读取（跨进程可见）。"""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = GATE_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rate_gate": RATE_GATE.snapshot(),
                                   "ts": time.time()}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(GATE_STATE_FILE)
    except OSError:
        pass


def read_gate_state() -> dict[str, Any]:
    """面板读网关写入的并发快照。"""
    try:
        if GATE_STATE_FILE.exists():
            d = json.loads(GATE_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d.get("rate_gate") or {}
    except (OSError, ValueError):
        pass
    return {}


RATE_GATE = RateGate()
