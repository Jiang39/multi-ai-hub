"""统一服务层：聚合所有平台的账号、额度、签到、限流、用量。

网关、签到调度、面板只依赖这一层，不直接碰适配器。
所有结果都写入 data/ 下的 JSON，供面板读取；不缓存令牌。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import workbuddy_data as wd
from .adapter import DATA_DIR, PlatformAdapter, read_json, write_json
from .governance import GOVERNANCE, RATE_GATE, parse_retry_ms
from .models import Account, Credits, SigninResult, account_to_dict, credits_to_dict, money

TZ_CN = timezone(timedelta(hours=8))
SNAPSHOT_FILE = DATA_DIR / "credits-history.json"
SIGNIN_LOG = DATA_DIR / "signin.jsonl"
LIMITS_FILE = DATA_DIR / "limits.json"
STATUS_FILE = DATA_DIR / "status.json"
ALIASES_FILE = DATA_DIR / "aliases.json"


def wb_module() -> Any:
    """WorkBuddy 数据层（自包含），提供 usage_stats/signin_gains/model_usage。"""
    return wd


def safe_error(exc: BaseException, limit: int = 200) -> str:
    """面板错误字段脱敏（统一实现见 core.redact）。"""
    from .redact import safe_error as _safe
    return _safe(exc, limit)


def now_ms() -> int:
    return int(time.time() * 1000)


def local_clock(ms: int | None) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, TZ_CN).strftime("%m-%d %H:%M:%S")


class HubService:
    def __init__(self, adapters: dict[str, PlatformAdapter]):
        self.adapters = adapters

    # --- 账号 & 额度 ------------------------------------------------------
    def accounts(self) -> list[Account]:
        out: list[Account] = []
        for adapter in self.adapters.values():
            try:
                out.extend(adapter.discover_accounts())
            except Exception as exc:  # 单个平台失败不影响其它平台
                out.append(Account(
                    platform=adapter.platform, uid="__error__",
                    label=f"{adapter.display_name} 发现账号失败",
                    raw={"error": safe_error(exc)},
                ))
        return out

    def snapshot_credits(self) -> dict[str, Any]:
        """聚合额度 + 签到今日入账 + 写每日快照。面板 /api/overview 用。"""
        rows: list[dict[str, Any]] = []
        for acct in self.accounts():
            adapter = self.adapters.get(acct.platform)
            if acct.uid == "__error__":
                rows.append({**account_to_dict(acct), "ok": False,
                             "error": acct.raw.get("error", "unknown")})
                continue
            try:
                c: Credits = adapter.fetch_credits(acct) if adapter else Credits(ok=False, error="无适配器")
            except Exception as exc:
                c = Credits(ok=False, error=safe_error(exc))
            # remain/total 为 None 时如实传 None（面板显示「—」），不填 0 冒充无余额
            rows.append({**account_to_dict(acct), **credits_to_dict(c)})

        # 每日快照：key 用 platform:uid，不依赖展示名
        day = datetime.now(TZ_CN).strftime("%Y-%m-%d")
        history = read_json(SNAPSHOT_FILE, {})
        slot = history.setdefault(day, {})
        for row in rows:
            if row.get("ok"):
                slot[row["key"]] = row["remain"]
        write_json(SNAPSHOT_FILE, history, backup=True)

        # 登录态健康探测：余额接口的 401 代表上游会话已吊销，本地 JWT 的
        # expires_at 看不出来。只探 WorkBuddy：其它平台没有等价鉴权读接口。
        # 探测带 5 分钟 TTL 缓存，且未知状态不覆盖旧结论，不会放大请求。
        try:
            from .health_probe import probe_account
            for r in rows:
                if r.get("platform") != "workbuddy":
                    continue
                # 余额查询失败的账号恰恰最可能是吊销，不能跳过探测
                # 令牌不离开适配器边界：这里用 discover_accounts 拿到的 uid，
                # 由适配器内部提供探测所需的鉴权读，不在返回值里放令牌。
                adapter = self.adapters.get("workbuddy")
                probe = getattr(adapter, "probe_health", None)
                if probe is None:
                    continue
                result = probe(str(r.get("uid") or r.get("uidFull") or ""))
                if result and result.get("state") == "revoked":
                    r["health"] = "revoked"
                    r["error"] = "登录态已吊销，请重新登录"
                    r["ok"] = False
                else:
                    r["health"] = result.get("state", "unknown") if result else "unknown"
        except Exception:
            pass

        return {
            "at": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
            "accounts": rows,
            "gains": self.today_gains(),
            "usage": self.usage(),
        }

    def today_gains(self) -> dict[str, Any]:
        """今日签到收益 = WorkBuddy 签到日志 + 新框架其它平台签到。

        signin_gains() 日志缺失时正常返回 0（不抛异常），所以不能靠 except 兜底：
        主动合并 data/signin.jsonl，避免非 WorkBuddy 平台的收益被吞掉。
        """
        try:
            g = wb_module().signin_gains()
            by_day = dict(g.get("by_day") or {})
        except Exception:
            by_day = {}
        # 新框架 hub.py checkin 的收益（Trae/小浣熊等）
        from decimal import Decimal
        by_day_dec = {k: Decimal(str(v or 0)) for k, v in by_day.items()}
        for line in self._read_signin_log():
            d = str(line.get("at", ""))[:10]
            if not d or line.get("status") not in ("CLAIMED", "ALREADY", "OK"):
                continue
            try:
                gained = Decimal(str(line.get("gained") or 0))
            except (TypeError, ValueError):
                continue
            if gained > 0:
                by_day_dec[d] = by_day_dec.get(d, Decimal(0)) + gained
        today = datetime.now(TZ_CN).strftime("%Y-%m-%d")
        return {"today": money(by_day_dec.get(today, Decimal(0))),
                "byDay": {k: money(v) for k, v in by_day_dec.items()}}

    def today_usage(self) -> dict[str, Any]:
        # 协议待补阶段没有网关日志，返回 0 而不是编造
        return {"today": 0.0, "d7": 0.0, "d30": 0.0, "note": "用量统计待网关接入后启用"}

    def usage(self) -> dict[str, Any]:
        """近 7/30 天消耗：WorkBuddy 网关日志 + 小浣熊积分流水合并，token 口径来自 route-log。"""
        try:
            wb = wb_module()
            u = wb.usage_stats()
            g = self.today_gains()  # 与面板今日签到同源（含非 WorkBuddy 平台）
            gb = g.get("byDay") or {}
            from decimal import Decimal
            g7 = money(sum((Decimal(str(v)) for d, v in gb.items() if self._within(d, 7)), Decimal(0)))
            g30 = money(sum((Decimal(str(v)) for d, v in gb.items() if self._within(d, 30)), Decimal(0)))
            # 用户只使用反代、不使用小浣熊客户端，bills 流水即网关消耗，可与 WB 合并。
            try:
                import importlib
                protocols = importlib.import_module("core.protocols")
                xhx = protocols.xiaohuanxiong_usage()
                xhx_by_day = xhx.get("by_day", {}) if xhx.get("ok") else {}
            except Exception:
                xhx_by_day = {}
            wb_by_day = u.get("by_day", {}) or {}
            merged: dict[str, Decimal] = {}
            for day, value in {**wb_by_day}.items():
                merged[day] = merged.get(day, Decimal(0)) + Decimal(str(value or 0))
            for day, value in xhx_by_day.items():
                merged[day] = merged.get(day, Decimal(0)) + Decimal(str(value or 0))
            merged = {k: money(v) for k, v in sorted(merged.items())}
            today = datetime.now(TZ_CN).date().isoformat()

            def window(days: int) -> float:
                return money(sum((Decimal(str(v)) for d, v in merged.items()
                                  if 0 <= (datetime.now(TZ_CN).date()
                                           - datetime.strptime(d, "%Y-%m-%d").date()).days < days),
                                 Decimal(0)))

            # token 用量仅作参考展示（各平台计价不同，不换算成 credit）。
            pu = self.platform_usage().get("window", {}).get("today") or {}
            token_today = {k: pu.get(k, 0) for k in ("calls", "in", "out")}
            return {
                "today": money(merged.get(today, 0.0)),
                "last7": window(7), "last30": window(30), "by_day": merged,
                "gains_today": money(g.get("today", 0.0)), "gains_last7": g7,
                "gains_last30": g30,
                "token_today": token_today,
                "xhx_by_day": xhx_by_day,
                "xhx_today": xhx_by_day.get(today, 0.0),
                "note": "消耗 = WorkBuddy 网关日志 + 小浣熊积分流水（均为反代消耗）；"
                        "token 为全平台 route-log 参考值，不换算 credit",
                "ok": True,
            }
        except Exception as e:
            return {"today": 0.0, "last7": 0.0, "last30": 0.0,
                    "note": f"用量统计读取失败：{str(e)[:100]}", "ok": False}

    def platform_usage(self) -> dict[str, Any]:
        """从 route-log 聚合各平台 token/credit 用量（非 WorkBuddy 也可见）。"""
        from .auto_route import LOG_FILE
        from decimal import Decimal
        per: dict[str, dict[str, Any]] = {}
        credit_acc: dict[str, Decimal] = {}
        seen: set[tuple[Any, ...]] = set()
        try:
            for log_path in (LOG_FILE, Path(f"{LOG_FILE}.1"), Path(f"{LOG_FILE}.2")):
                if not log_path.exists():
                    continue
                for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if not r.get("ok"):
                        continue
                    # 轮转临界点同一条可能出现在两份文件，按内容指纹去重。
                    fingerprint = (r.get("ts"), r.get("session"), r.get("platform"),
                                   r.get("model"), r.get("reason"))
                    if fingerprint in seen:
                        continue
                    seen.add(fingerprint)
                    p = r.get("platform") or "?"
                    slot = per.setdefault(p, {"calls": 0, "in": 0, "out": 0, "credit": 0.0, "by_day": {}})
                    slot["calls"] += 1
                    tin = int(r.get("in") or 0)
                    tout = int(r.get("out") or 0)
                    slot["in"] += tin
                    slot["out"] += tout
                    credit_acc[p] = credit_acc.get(p, Decimal(0)) + Decimal(str(r.get("credit") or 0))
                    day = str(r.get("ts") or "")[:10]
                    if day:
                        dslot = slot["by_day"].setdefault(day, {"calls": 0, "in": 0, "out": 0})
                        dslot["calls"] += 1
                        dslot["in"] += tin
                        dslot["out"] += tout
        except OSError:
            pass
        # 按今日/7天/30天汇总（UTC+8 本地日期）
        today = datetime.now(TZ_CN).date()
        windows = {"today": 1, "last7": 7, "last30": 30}
        summary = {}
        for label, days in windows.items():
            agg = {"calls": 0, "in": 0, "out": 0}
            for slot in per.values():
                for day, d in slot.get("by_day", {}).items():
                    try:
                        delta = (today - datetime.strptime(day, "%Y-%m-%d").date()).days
                    except ValueError:
                        continue
                    if 0 <= delta < days:
                        for k in agg:
                            agg[k] += d[k]
            summary[label] = agg
        for p, slot in per.items():
            slot["credit"] = money(credit_acc.get(p, Decimal(0)))
        return {"platforms": per, "window": summary, "ok": True}

    @staticmethod
    def _within(day: str, days: int) -> bool:
        try:
            d = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            return False
        from datetime import date
        return 0 <= (datetime.now(TZ_CN).date() - d).days < days

    def model_status(self) -> dict[str, Any]:
        """账号×模型限流矩阵：WorkBuddy 用原面板口径（含 429 累计/恢复时间）。"""
        try:
            return wb_module().model_usage()
        except Exception as e:
            return {"modelStatus": [], "note": f"限流状态读取失败：{str(e)[:100]}"}

    # --- 签到 -------------------------------------------------------------
    def run_checkin(self, platform: str | None = None) -> list[dict[str, Any]]:
        """跑签到，结果追加 JSONL 日志。重复签到由适配器保证幂等。"""
        results: list[dict[str, Any]] = []
        for p, adapter in self.adapters.items():
            if platform and p != platform:
                continue
            for acct in adapter.discover_accounts():
                try:
                    r: SigninResult = adapter.checkin(acct)
                except Exception as exc:
                    r = SigninResult(ok=False, status="ERROR", message=safe_error(exc))
                item = {
                    "at": datetime.now(TZ_CN).isoformat(timespec="seconds"),
                    "platform": p, "uid": acct.uid, "label": acct.label,
                    "ok": r.ok, "status": r.status,
                    "gained": r.gained, "message": r.message,
                }
                # 无签到能力的平台（如 QwenWork：积分由上游自动发放）不是"签到失败"，
                # 定时全量签到不应每 4 小时写一条 UNSUPPORTED 噪音日志。
                # 显式 --platform 指定时仍返回说明，避免用户以为命令没执行。
                if r.status == "UNSUPPORTED" and not platform:
                    continue
                results.append(item)
                self._append_signin_log(item)
        return results

    # --- 限流矩阵 ---------------------------------------------------------
    def refresh_limits(self) -> dict[str, Any]:
        all_limits: list[dict[str, Any]] = []
        for adapter in self.adapters.values():
            accts = adapter.discover_accounts()
            try:
                limits = adapter.fetch_limits(accts)
            except Exception:
                limits = []
            for lim in limits:
                all_limits.append({
                    "platform": lim.platform, "uid": lim.uid, "model": lim.model,
                    "name": str(lim.raw.get("name") or lim.uid),
                    "limited": lim.limited,
                    "until": lim.until, "local": lim.local or local_clock(lim.until),
                    "source": lim.source,
                })
        data = {
            "updatedAt": now_ms(),
            "updatedLocal": datetime.now(TZ_CN).strftime("%m-%d %H:%M:%S"),
            "limits": all_limits,
            "note": "WorkBuddy 限流来自统一网关 ratelimit.json，其余平台待网关接入",
        }
        write_json(LIMITS_FILE, data, backup=True)
        return data

    def status(self) -> dict[str, Any]:
        """平台健康状态：面板用它显示「已接入/协议待补」。"""
        items = []
        for adapter in self.adapters.values():
            ok, msg = adapter.health()
            items.append({
                "platform": adapter.platform, "displayName": adapter.display_name,
                "ok": ok, "message": msg,
                "declaredModels": list(adapter.declared_models),
                "stubReason": getattr(adapter, "stub_reason", ""),
            })
        data = {"at": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"), "platforms": items}
        write_json(STATUS_FILE, data, backup=True)
        return data

    # --- 网关调用 ---------------------------------------------------------
    @staticmethod
    def _is_rate_limited(result: dict[str, Any]) -> tuple[bool, str]:
        """判断适配器返回的错误是否属于限流，并提取上游给的重试时间文本。"""
        err = result.get("error") if isinstance(result.get("error"), dict) else {}
        text = f"{err.get('type', '')} {err.get('message', '')}".lower()
        status = int(err.get("status") or 0)
        limited = status == 429 or any(k in text for k in (
            "429", "rate limit", "ratelimit", "too many requests", "限流", "频率",
            "额度不足", "code 112", "pricingurl", "1005",
        ))
        return limited, str(err.get("message") or "")

    def chat(self, platform: str, model: str, payload: dict[str, Any],
             preferred_uid: str | None = None, *, session_key: str | None = None,
             max_tries: int = 3) -> dict[str, Any]:
        """统一网关入口：sticky 选号 + 冷却 preflight + 429 换号/模型回退。

        新 5 家每家只有一个本机登录态账号，所以重试主要在「账号级/模型级冷却」
        之间切换等待；发现多账号时才会真正换号。WorkBuddy 走原生层，不经过这里。
        """
        adapter = self.adapters.get(platform)
        if not adapter:
            return {"error": {"message": f"未知平台 {platform}", "type": "invalid_request"}}
        accts = [a for a in adapter.discover_accounts() if a.enabled]
        if preferred_uid:
            accts = [a for a in accts if a.uid == preferred_uid] or accts
        if not accts:
            return adapter.chat(Account(platform=platform, uid=""), model, payload)

        tried: list[str] = []
        last: dict[str, Any] = {}
        for _ in range(max_tries):
            acct = GOVERNANCE.pick(platform, accts, model, session_key=session_key,
                                   preferred=preferred_uid)
            if acct is None:
                return {"error": {"message": "所有账号已被临时停用，请稍后重试",
                                  "type": "rate_limit_error"}}
            tried.append(acct.uid)
            # preflight：账号或该账号×模型在冷却中，直接换下一个/返回等待时间
            wait = GOVERNANCE.wait_reason(platform, acct.uid, model)
            preflight_blocked = bool(wait)
            if wait:
                candidates = [a for a in accts if a.uid not in tried and
                              not GOVERNANCE.wait_reason(platform, a.uid, model)]
                if candidates:
                    continue
                result: dict[str, Any] = {"error": {
                    "message": f"上游限流中，{wait}", "type": "rate_limit_error"}}
            else:
                with RATE_GATE.slot(platform, acct.uid):
                    result = adapter.chat(acct, model, payload)
                # 排队信号：按 retryAfterSeconds 有界等待后同账号重试一次（最多 6s，超时 fail-open 交给迁移）。
                err_msg_now = str((result.get("error") or {}).get("message") or "")
                if "isqueued" in err_msg_now.lower() or "10605" in err_msg_now or "排队" in err_msg_now:
                    wait_ms = parse_retry_ms(err_msg_now)
                    if wait_ms and wait_ms <= 6000:
                        time.sleep(wait_ms / 1000.0)
                        with RATE_GATE.slot(platform, acct.uid):  # 重试也要遵守并发闸门
                            result = adapter.chat(acct, model, payload)
            limited, err_msg = self._is_rate_limited(result)
            if "error" not in result:
                GOVERNANCE.note_success(platform, acct.uid)
                return result
            from .auto_route import ErrorClass, classify_error
            err_cls = classify_error(result)
            result["error"]["class"] = err_cls  # 仅观测，不改状态/换号逻辑
            # 请求级错误（参数/内容）不是账号或渠道的问题：不记失败、不罚账号，
            # 直接返回给客户端。否则一次 400 会把健康账号逐步推入自动停用。
            if err_cls == ErrorClass.REQUEST:
                return result
            # preflight 拦截是已知冷却，不算新的上游失败，避免误触发自动停用
            if not preflight_blocked:
                GOVERNANCE.note_failure(platform, acct.uid, err_msg)
            if not limited:
                return result
            retry = parse_retry_ms(err_msg)
            GOVERNANCE.mark_account(platform, acct.uid, retry)
            GOVERNANCE.mark_model(platform, acct.uid, model, retry)
            last = result
            if len(tried) >= len(accts):
                break
        return last or {"error": {"message": "所有账号限流", "type": "rate_limit_error"}}

    # --- 账号备注（服务端持久化，不绑浏览器/端口） -------------------------
    def get_aliases(self) -> dict[str, str]:
        data = read_json(ALIASES_FILE, {})
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}

    def set_alias(self, key: str, value: str) -> dict[str, str]:
        data = self.get_aliases()
        if value.strip():
            data[key] = value.strip()
        else:
            data.pop(key, None)
        write_json(ALIASES_FILE, data, backup=True)
        return data

    # --- 内部 -------------------------------------------------------------
    @staticmethod
    def _read_signin_log() -> list[dict[str, Any]]:
        if not SIGNIN_LOG.exists():
            return []
        out = []
        for line in SIGNIN_LOG.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    @staticmethod
    def _append_signin_log(item: dict[str, Any]) -> None:
        SIGNIN_LOG.parent.mkdir(parents=True, exist_ok=True)
        with SIGNIN_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
