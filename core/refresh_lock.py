"""跨进程 refresh token 刷新锁。

网关（401 被动刷新）与 refresh-accounts.py（保活）会同时操作同一批账号。
若两边用同一个旧 RT 各打一次上游，其中一个成功轮换后，另一个大概率拿到
12153 并把整条令牌链作废。这里用一个按 uid 的锁保证同一时刻只有一个进程
在刷新某个账号；拿不到锁的调用方可选择等待或直接放弃（让对方成功）。

实现用标准库：锁是一个目录（os.mkdir 在 Windows/POSIX 都是原子的），目录里
的 owner.json 记录 pid + token 用于过期接管与安全释放。不用 fcntl/msvcrt，
保持跨平台。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .adapter import DATA_DIR

LOCK_DIR = DATA_DIR / "refresh-locks"
STALE_SECONDS = 90.0   # 刷新请求超时 30s，留 3 倍余量
_held: dict[str, str] = {}   # uid -> token，进程内记录自己持有的锁
_local_lock = threading.RLock()   # 进程内串行化 acquire/release


def _lock_path(uid: str) -> Path:
    import hashlib
    key = hashlib.sha256(str(uid).encode("utf-8")).hexdigest()[:24]
    return LOCK_DIR / key


def _token() -> str:
    """锁持有者标识：pid + 随机 nonce，避免同 pid 内多次 acquire 互相误判。"""
    import uuid
    return f"{os.getpid()}:{uuid.uuid4().hex}"


def _read_owner(p: Path) -> dict[str, Any]:
    try:
        data = json.loads((p / "owner.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_owner(p: Path, token: str) -> None:
    payload = json.dumps({"pid": os.getpid(), "token": token, "at": time.time()})
    tmp = p / f"owner.{os.getpid()}.{token.split(':')[-1][:8]}.tmp"
    tmp.write_text(payload, encoding="utf-8")
    os.replace(str(tmp), str(p / "owner.json"))


def acquire(uid: str) -> bool:
    """尝试拿到 uid 的刷新锁；拿不到返回 False。"""
    with _local_lock:
        LOCK_DIR.mkdir(parents=True, exist_ok=True)
        p = _lock_path(uid)
        token = _token()

        # 快路径：目录不存在 → mkdir 原子创建即为持锁
        try:
            os.mkdir(str(p))
        except FileExistsError:
            pass
        except OSError:
            return False
        else:
            _write_owner(p, token)
            _held[uid] = token
            return True

        # 目录已存在：判断是否过期。非过期直接放弃。
        owner = _read_owner(p)
        at = float(owner.get("at") or 0)
        if time.time() - at < STALE_SECONDS:
            return False

        # 过期锁的安全接管：先把目录原子改名带走（rename 在 Windows 上若目标
        # 已存在会失败，这里目标带随机后缀不会冲突），再创建新目录；若期间
        # 别的进程先接管，os.mkdir 会失败，保守放弃。
        stale = p.with_name(p.name + ".stale." + token.split(":")[-1][:8])
        try:
            os.replace(str(p), str(stale))
        except OSError:
            return False
        try:
            os.mkdir(str(p))
        except OSError:
            # 别人抢先创建了锁目录；恢复旧目录也无意义（已被判定过期），放弃。
            return False
        _write_owner(p, token)
        _held[uid] = token
        return True


def release(uid: str) -> None:
    """释放 uid 的刷新锁（只删自己的，避免误删别人重新拿到的锁）。"""
    with _local_lock:
        p = _lock_path(uid)
        try:
            owner = _read_owner(p)
            held = _held.pop(uid, "")
            if not held or str(owner.get("token") or "") != held:
                return
            # 删 owner 后再删目录；即使删目录失败，下次 acquire 读不到 owner
            # 会按过期锁处理，不会永久死锁。
            try:
                (p / "owner.json").unlink()
            except OSError:
                pass
            try:
                os.rmdir(str(p))
            except OSError:
                pass
        except Exception:
            pass


class guard:
    """上下文管理器：with refresh_lock.guard(uid) as got: ..."""

    def __init__(self, uid: str):
        self.uid = uid
        self.got = False

    def __enter__(self) -> bool:
        self.got = acquire(self.uid)
        return self.got

    def __exit__(self, *args: Any) -> None:
        if self.got:
            release(self.uid)
