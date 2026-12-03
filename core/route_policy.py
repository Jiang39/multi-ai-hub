"""会话级 sticky 路由：同一对话固定一个渠道，保住上游 prompt caching。

注意：只用于 OpenAI 端点（无状态 OpenAI 结构）。Anthropic 原生端点保持 WorkBuddy 优先，
避免跨平台 tool/流式协议不一致导致上下文丢失或服务报错。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from .adapter import ROOT

STICKY_TTL_SEC = 2 * 3600      # 会话粘滞记忆有效期，超时后重新哈希选路
STICKY_MAX_ENTRIES = 5000      # 上限，超出淘汰最久未访问的条目
MAX_ROUTER_INSTANCES = 64      # 全局 router 实例上限，防止配置频繁变化时无限增长
STICKY_FILE = ROOT / "data" / "sticky.json"
_SAVE_INTERVAL_SEC = 30.0


_STICKY_ROUTERS: dict[tuple[tuple[str, str], ...], "StickyRouter"] = {}
_ROUTER_LAST_USED: dict[tuple[tuple[str, str], ...], float] = {}
_STICKY_LOCK = threading.Lock()



def _load_sticky() -> dict[str, list[Any]]:
    """加载持久化 sticky：{cache_key: [platform, model, saved_wall_clock]}。"""
    try:
        if STICKY_FILE.exists():
            d = json.loads(STICKY_FILE.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return {str(k): v for k, v in d.items()
                        if isinstance(v, list) and len(v) == 3}
    except (OSError, ValueError):
        pass
    return {}


def _save_sticky() -> None:
    """把所有 router 的 sticky 合并写盘；失败静默降级。"""
    try:
        merged: dict[str, list[Any]] = {}
        now = time.time()
        with _STICKY_LOCK:
            routers = list(_STICKY_ROUTERS.values())
        if not routers:
            return  # 没有 router 的进程（如面板）绝不写空文件覆盖网关数据
        for r in routers:
            with r._lock:
                for key, (route, _) in r._sticky.items():
                    merged[key] = [route[0], route[1], now]
        if not merged:
            return  # router 存在但无条目时也不覆盖已有文件
        STICKY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STICKY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False), encoding="utf-8")
        tmp.replace(STICKY_FILE)
    except (OSError, ValueError):
        pass


_PERSISTED_STICKY = _load_sticky()


def _save_loop() -> None:
    """后台定时写盘：每 30s 一次，避免在请求锁内写文件。"""
    while True:
        time.sleep(_SAVE_INTERVAL_SEC)
        _save_sticky()


threading.Thread(target=_save_loop, name="sticky-save", daemon=True).start()

def get_sticky_router(routes: Iterable[tuple[str, str]]) -> "StickyRouter":
    """按 routes 复用同一个 StickyRouter 实例，保证进程内跨请求记住会话渠道。"""
    key = tuple(routes)
    with _STICKY_LOCK:
        now = time.monotonic()
        router = _STICKY_ROUTERS.get(key)
        if router is None:
            if len(_STICKY_ROUTERS) >= MAX_ROUTER_INSTANCES:
                # LRU：淘汰最久未使用的路由池，避免挤掉热门会话的 sticky 记忆。
                oldest = min(_ROUTER_LAST_USED, key=_ROUTER_LAST_USED.get)
                _STICKY_ROUTERS.pop(oldest, None)
                _ROUTER_LAST_USED.pop(oldest, None)
            router = StickyRouter(key)
            _STICKY_ROUTERS[key] = router
        _ROUTER_LAST_USED[key] = now
        return router


class StickyRouter:
    """按会话哈希选渠道；失败迁移后记住新渠道，避免同会话来回跳。"""

    def __init__(self, routes: Iterable[tuple[str, str]]) -> None:
        self.routes = tuple(routes)
        self._sticky: dict[str, tuple[tuple[str, str], float]] = {}  # key -> (route, last_access)
        self._lock = threading.Lock()
        # 加载本路由池的持久化条目（cache_key 含 routes，天然隔离）
        prefix = f"|{self.routes}"
        for key, val in _PERSISTED_STICKY.items():
            # legacy 键以 |{routes} 结尾；per-model 键还有 |model:xxx 后缀
            base = key.split("|model:", 1)[0]
            if base.endswith(prefix) and val[0] in {r[0] for r in self.routes}:
                self._sticky[key] = ((val[0], val[1]), time.monotonic())
        self._dirty = False

    def _evict_if_needed(self) -> None:
        """在锁内调用：淘汰过期 + 超限条目，避免长期运行内存增长。"""
        now = time.monotonic()
        expired = [k for k, (_, t) in self._sticky.items() if now - t > STICKY_TTL_SEC]
        for k in expired:
            self._sticky.pop(k, None)
        if len(self._sticky) > STICKY_MAX_ENTRIES:
            oldest = sorted(self._sticky.items(), key=lambda kv: kv[1][1])[:len(self._sticky) - STICKY_MAX_ENTRIES]
            for k, _ in oldest:
                self._sticky.pop(k, None)

    def _candidates(self, logged: set[str] | None) -> list[tuple[str, str]]:
        if not logged:
            return list(self.routes)
        usable = [r for r in self.routes if r[0] in logged]
        return usable or list(self.routes)

    @staticmethod
    def _cache_keys(session_key: str | Iterable[str], routes: tuple, model: str | None) -> list[str]:
        """model 指定时优先用专属键（同会话不同模型可分开粘性），同时带 Legacy 键保平台级粘性。"""
        keys = session_key if isinstance(session_key, (list, tuple)) else [session_key]
        if model:
            return [f"{k}|{routes}|model:{model}" for k in keys] + \
                   [f"{k}|{routes}" for k in keys]
        return [f"{k}|{routes}" for k in keys]

    def pick(self, session_key: str | Iterable[str], logged: set[str] | None = None,
             model: str | None = None) -> tuple[str, str]:
        candidates = self._candidates(logged)
        if not candidates:
            return "", ""
        # 多候选键：最具体的历史渠道优先，再退回哈希选新渠道。
        cache_keys = self._cache_keys(session_key, self.routes, model)
        with self._lock:
            self._evict_if_needed()
            for ck in cache_keys:
                entry = self._sticky.get(ck)
                if entry and entry[0] in candidates:
                    now = time.monotonic()
                    for k in cache_keys:  # 刷新所有别名键，避免 TTL 淘汰部分记忆
                        self._sticky[k] = (entry[0], now)
                    return entry[0]
            digest = hashlib.sha256(cache_keys[0].encode("utf-8")).digest()
            chosen = candidates[int.from_bytes(digest[:8], "big") % len(candidates)]
            self._sticky[cache_keys[0]] = (chosen, time.monotonic())
            self._dirty = True
            return chosen

    def advance(self, session_key: str | Iterable[str], logged: set[str] | None = None,
                model: str | None = None) -> tuple[str, str]:
        """当前渠道失败时切到下一个，并记住，后续同会话保持稳定。"""
        candidates = self._candidates(logged)
        if not candidates:
            return "", ""
        cache_keys = self._cache_keys(session_key, self.routes, model)
        with self._lock:
            self._evict_if_needed()
            entry = None
            for ck in cache_keys:
                if ck in self._sticky:
                    entry = self._sticky[ck]
                    break
            if entry is None:
                digest = hashlib.sha256(cache_keys[0].encode("utf-8")).digest()
                cur = candidates[int.from_bytes(digest[:8], "big") % len(candidates)]
            else:
                cur = entry[0]
            try:
                idx = candidates.index(cur)
            except ValueError:
                idx = -1
            nxt = candidates[(idx + 1) % len(candidates)]
            for ck in cache_keys:
                self._sticky[ck] = (nxt, time.monotonic())  # 所有别名键统一迁移
            self._dirty = True
            return nxt

    def release(self, session_key: str | Iterable[str], model: str | None = None) -> int:
        """清除该会话的绑定（model 指定时只清该模型专属键），立即写盘。"""
        keys = session_key if isinstance(session_key, (list, tuple)) else [session_key]
        if model:
            targets = [f"{k}|{self.routes}|model:{model}" for k in keys]
            exact = set(targets)
        else:
            exact = None
            prefix = tuple(f"{k}|{self.routes}" for k in keys)
        removed = 0
        with self._lock:
            if exact is not None:
                for ck in exact:
                    if self._sticky.pop(ck, None) is not None:
                        removed += 1
            else:
                for ck in [k for k in self._sticky
                           if any(k == p or k.startswith(p + "|") for p in prefix)]:
                    self._sticky.pop(ck, None)
                    removed += 1
        if removed:
            _save_sticky()
        return removed
