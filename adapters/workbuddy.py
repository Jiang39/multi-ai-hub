"""WorkBuddy 适配器（自包含）。

- 账号与积分：读 runtime/pool/*.info + 官方资源接口（core/workbuddy_data.py）
- 模型级限流：读 runtime/ratelimit.json 的 models 字段
- 签到状态：读 runtime/signin/signin.log（签到由外部调度器负责）
- 反代 chat：直接调用 core/workbuddy_native.py 的原生协议层

不依赖任何外部目录或遗留网关。
"""

from __future__ import annotations

import json
import time
from typing import Any

from core import workbuddy_data as wd
from core.adapter import PlatformAdapter
from core.models import Account, Credits, ModelLimit, SigninResult, UsageRecord

RL_FILE = wd.RL_FILE

PLATFORM = "workbuddy"


def _wb_module():
    return wd


# 一次面板请求里 collect() 会被调用多次；短 TTL 缓存避免重复批量查询。
# 从 8s 延长到 15s：降低共用出口下的批量查询密度（11140 风控）。
# 注意：手动刷新在 TTL 内也可能复用缓存；若要强制刷新需显式清缓存。
_COLLECT_CACHE: list[dict[str, Any]] = []
_COLLECT_AT = 0.0
COLLECT_TTL = 15.0
_COLLECT_LOCK = __import__("threading").Lock()


def _collect_cached() -> list[dict[str, Any]]:
    global _COLLECT_CACHE, _COLLECT_AT
    with _COLLECT_LOCK:
        if _COLLECT_CACHE and time.monotonic() - _COLLECT_AT < COLLECT_TTL:
            return _COLLECT_CACHE
        _COLLECT_CACHE = _wb_module().collect()
        _COLLECT_AT = time.monotonic()
        return _COLLECT_CACHE


class WorkBuddyAdapter(PlatformAdapter):
    platform = PLATFORM
    display_name = "WorkBuddy（腾讯）"
    declared_models = (
        "deepseek-v4.1-flash", "hy4flash-free", "glm-5.4",
        "kimi-k3-1", "deepseek-v4-pro",
    )

    def discover_accounts(self) -> list[Account]:
        try:
            rows = _collect_cached()
        except Exception:
            return []
        out = []
        for r in rows:
            realm = r.get("realm") or "cn"
            label = str(r.get("name") or r.get("uin"))
            if realm == "intl":
                label = f"[国际] {label}"  # 国际版免费号，面板上一眼可辨
            out.append(Account(
                platform=self.platform, uid=str(r.get("uidFull") or r.get("uid") or r.get("uin")),
                label=label, uin=str(r.get("uin") or ""),
                source=str(r.get("source") or ""),
                raw={"ok": r.get("ok"), "realm": realm},
            ))
        return out

    def fetch_credits(self, account: Account) -> Credits:
        try:
            rows = _collect_cached()
        except Exception as e:
            return Credits(ok=False, error=str(e)[:200])
        for r in rows:
            uid = str(r.get("uidFull") or r.get("uid") or r.get("uin"))
            # uid 唯一；uin 只在双方都非空时作为补充匹配，避免空 uin 互相误配。
            if uid == account.uid or (account.uin and str(r.get("uin") or "") == account.uin):
                ok = bool(r.get("ok"))
                state = str(r.get("state") or ("ok" if ok else "error"))
                return Credits(
                    ok=ok,
                    # None 表示「上游未返回数值」，不能压成 0 冒充真实余额。
                    remain=float(r["remain"]) if state == "ok" and r.get("remain") is not None else None,
                    total=float(r["total"]) if state == "ok" and r.get("total") is not None else None,
                    used=float(r["used"]) if state == "ok" and r.get("used") is not None else None,
                    detail=f"{r.get('name')} · {r.get('source')}",
                    error="" if ok else str(r.get("error") or "余额查询失败"),
                    state=state,
                )
        return Credits(ok=False, error="账号不在池中")

    def checkin(self, account: Account) -> SigninResult:
        # 签到由现有计划任务负责；这里只读当天是否已领，不重复触发
        try:
            today = _wb_module().signin_gains().get("today", 0)
            return SigninResult(ok=True, status="ALREADY", gained=0,
                                message=f"WorkBuddy 签到由计划任务负责（今日已入账 {today:.0f}）")
        except Exception as e:
            return SigninResult(ok=False, status="ERROR", message=str(e)[:200])

    def fetch_limits(self, accounts: list[Account]) -> list[ModelLimit]:
        if not RL_FILE.exists():
            return []
        try:
            data = json.loads(RL_FILE.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return []
        names = {a.uin: a.label for a in accounts if a.uin}
        out: list[ModelLimit] = []
        for key, val in (data.get("models") or {}).items():
            uin, _, model = key.partition("|")
            until = int(val.get("until") or 0)
            limited = until > __import__("time").time() * 1000
            out.append(ModelLimit(
                platform=self.platform, uid=uin, model=model, limited=limited,
                until=until or None, local=str(val.get("local") or ""),
                source="live", raw={"name": names.get(uin, uin)},
            ))
        return out

    def chat(self, account: Account, model: str, payload: dict[str, Any]) -> dict[str, Any]:
        # 直接走新框架的 WorkBuddy 原生协议层（self-contained，不依赖任何旧网关）
        import core.workbuddy_native as wn
        try:
            return wn.chat_sync(model, payload, preferred=account.uin or account.uid)
        except Exception as e:
            return {"error": {"message": str(e)[:300], "type": "upstream_error"}}

    def probe_health(self, uid: str) -> dict[str, Any]:
        """鉴权探测单个账号。令牌只在此函数内读取，不进入 Account/返回值。"""
        try:
            from core import health_probe as hp
            acct = next((a for a in _wb_module().load_accounts()
                         if str(a.get("uid")) == str(uid)), None)
            if not acct or not acct.get("token"):
                return {"state": "unknown", "detail": "池中无此账号令牌"}
            return hp.probe_account(str(uid), acct["token"],
                                    intl=acct.get("realm") == "intl")
        except Exception as e:
            return {"state": "unknown", "detail": str(e)[:120]}

    def health(self) -> tuple[bool, str]:
        accts = self.discover_accounts()
        return (True, f"已发现 {len(accts)} 个账号（原生协议层）") if accts else (False, "未发现 WorkBuddy 账号池")
