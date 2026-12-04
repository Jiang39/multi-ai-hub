"""平台适配器接口（本项目只保留 WorkBuddy）。

关于凭据：discover_accounts() 只读本机登录态文件并提取非敏感标识，
绝不返回令牌；令牌由适配器内部在 chat() / checkin() 时读取，不出适配器边界。
"""

from __future__ import annotations

import json
import os
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Iterator

from .models import Account, Credits, ModelLimit, SigninResult, UsageRecord

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


class PlatformAdapter(ABC):
    platform: str = ""
    display_name: str = ""
    # 该平台对外暴露的模型清单（源码/文档确认）。实际可用性以账号套餐为准。
    declared_models: tuple[str, ...] = ()

    # --- 必须实现 ---------------------------------------------------------
    @abstractmethod
    def discover_accounts(self) -> list[Account]:
        """从本机登录态发现账号；无登录态返回 []，不抛异常。"""

    @abstractmethod
    def fetch_credits(self, account: Account) -> Credits:
        """读取该账号积分/额度。平台无此接口时返回 ok=False 并说明原因。"""

    @abstractmethod
    def checkin(self, account: Account) -> SigninResult:
        """签到/领取每日积分。重复签到必须幂等（返回 ALREADY）。"""

    @abstractmethod
    def fetch_limits(self, accounts: list[Account]) -> list[ModelLimit]:
        """读取账号×模型限流状态。无实时接口时返回 []。"""

    @abstractmethod
    def chat(self, account: Account, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        """把统一请求转成平台请求并调用上游，返回 OpenAI 兼容响应 dict。"""

    # --- 可选实现 ---------------------------------------------------------
    def usage(self, accounts: list[Account]) -> list[UsageRecord]:
        return []

    def health(self) -> tuple[bool, str]:
        """检查登录态是否就绪；返回 (可用, 说明)。"""
        accts = self.discover_accounts()
        if not accts:
            return False, "未发现本机登录态"
        return True, f"发现 {len(accts)} 个账号"

def load_registry() -> dict[str, PlatformAdapter]:
    """加载适配器实例（本项目只保留 WorkBuddy）。导入失败不拖垮整个框架。"""
    from adapters import workbuddy

    registry: dict[str, PlatformAdapter] = {}
    for module in (workbuddy,):
        for attr in dir(module):
            cls = getattr(module, attr)
            if isinstance(cls, type) and issubclass(cls, PlatformAdapter) and cls is not PlatformAdapter:
                inst = cls()
                if inst.platform:
                    registry[inst.platform] = inst
    return registry


def write_json(path: Path, data: Any, *, backup: bool = False) -> None:
    """原子写：临时名含 pid+uuid，避免面板/网关/CLI 并发写相互踩踏。

    backup=True 时在替换前把旧文件复制为 .bak，启动时可恢复损坏的主文件。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if backup and path.exists():
            # 先把旧主文件复制到 .bak（自身也走原子替换），全程主文件始终存在，
            # 避免 rename 与 replace 之间读侧拿到“文件不存在”的空默认值。
            bak = path.with_suffix(path.suffix + ".bak")
            bak_tmp = bak.with_name(f"{bak.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            try:
                bak_tmp.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
                bak_tmp.replace(bak)
            except OSError:
                pass
            finally:
                try:
                    bak_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        pass
    # 主文件损坏：尝试从 .bak 恢复（write_json backup=True 写入）
    bak = path.with_suffix(path.suffix + ".bak")
    try:
        if bak.exists():
            return json.loads(bak.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        pass
    return default
