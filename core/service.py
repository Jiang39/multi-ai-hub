"""统一服务层：聚合所有平台的账号、额度、签到、限流、用量。

网关、签到调度、面板只依赖这一层，不直接碰适配器。
所有结果都写入 data/ 下的 JSON，供面板读取；不缓存令牌。
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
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
# 已删账号黑名单：删号时登记，统计（消耗/收益）像暂停账号一样 exclude。
# 不删日志原文，保留审计；只在汇总口径剔除该号的历史流水。
DELETED_ACCOUNTS_FILE = DATA_DIR / "deleted-accounts.json"


def _deleted_identifiers() -> set[str]:
    """已删除账号的 uid 集合（含短 uid，供日志前缀匹配）。"""
    try:
        data = read_json(DELETED_ACCOUNTS_FILE, {})
        ids = data.get("accounts") if isinstance(data, dict) else data
        return {str(x).strip().lower() for x in (ids or []) if str(x).strip()}
    except Exception:
        return set()


def _flow_of(per: dict, label: str) -> dict:
    """按卡片 label 取当日收支；国际号 label 带「[国际] 」前缀，统计 key 没有。"""
    key = str(label or "")
    return per.get(key) or per.get(key.replace("[国际] ", "")) or {}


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
            except Exception as exc:  # 单个账号失败不影响其它账号
                out.append(Account(
                    platform=adapter.platform, uid="__error__",
                    label=f"{adapter.display_name} 发现账号失败",
                    raw={"error": safe_error(exc)},
                ))
        return out

    def snapshot_credits(self, force: bool = False, on_row=None) -> dict[str, Any]:
        """聚合额度 + 签到今日入账 + 写每日快照。面板 /api/overview 用。

        force=True（面板手动刷新）清掉余额短缓存，确保拿到最新数据。
        on_row(row, done, total) 可选：每查完一个账号即回调，供面板渐进刷新。
        """
        if force:
            try:
                from . import workbuddy_data as _wd
                with _wd._BALANCE_LOCK:
                    _wd._BALANCE_CACHE, _wd._BALANCE_AT = {}, 0.0
                # 适配器 _collect_cache 与余额缓存一起清，避免刷新仍取 15s 旧值。
                from adapters import workbuddy as _wa
                with _wa._COLLECT_LOCK:
                    _wa._COLLECT_CACHE, _wa._COLLECT_AT = [], 0.0
            except Exception:
                pass
        try:
            per_acct = wb_module().per_account_today()
        except Exception:
            per_acct = {}
        rows: list[dict[str, Any]] = []
        _accts = self.accounts()
        for _idx, acct in enumerate(_accts):
            adapter = self.adapters.get(acct.platform)
            if acct.uid == "__error__":
                _erow = {**account_to_dict(acct), "ok": False,
                         "error": acct.raw.get("error", "unknown")}
                rows.append(_erow)
                if on_row is not None:
                    try:
                        on_row(dict(_erow), _idx + 1, len(_accts))
                    except Exception:
                        pass
                continue
            try:
                c: Credits = adapter.fetch_credits(acct) if adapter else Credits(ok=False, error="无适配器")
            except Exception as exc:
                c = Credits(ok=False, error=safe_error(exc))
            # remain/total 为 None 时如实传 None（面板显示「—」），不填 0 冒充无余额
            row = {**account_to_dict(acct), **credits_to_dict(c)}
            # 暂停反代的账号在面板标记，前端据此不计入总剩余；选号侧用同一口径排除。
            try:
                from . import workbuddy_native as _wn
                from .adapter import read_json as _read_json
                _cfg = _read_json(_wn.GW_CONFIG, {})
                row["paused"] = bool(_wn.is_account_paused(
                    _wn.Credential(uid=acct.uid, uin=getattr(acct, "uin", ""),
                                   nickname=acct.label, access_token="", refresh_token=None,
                                   expires_at=None, refresh_expires_at=None,
                                   domain=None, enterprise_id=None), _cfg))
            except Exception:
                row["paused"] = False
            # 优先使用标记：必须与网关 pick() 的全串匹配口径一致
            # （uid/uin/nickname 精确相等），否则面板显示★但网关不优先。
            try:
                _uid = str(acct.uid).lower()
                _uin = str(getattr(acct, "uin", "") or "").lower()
                _label = str(acct.label or "").lower()
                row["priority"] = any(
                    _uid == str(x).lower() or (_uin and _uin == str(x).lower())
                    or _label == str(x).lower() for x in priority_accounts())
            except Exception:
                row["priority"] = False
            flow = _flow_of(per_acct, acct.label)
            row["gained_today"] = flow.get("gained", 0.0)
            row["spent_today"] = flow.get("spent", 0.0)
            rows.append(row)
            if on_row is not None:
                try:
                    on_row(dict(row), _idx + 1, len(_accts))
                except Exception:
                    pass

        # 每日快照：key 用 platform:uid，不依赖展示名
        day = datetime.now(TZ_CN).strftime("%Y-%m-%d")
        history = read_json(SNAPSHOT_FILE, {})
        slot = history.setdefault(day, {})
        for row in rows:
            if row.get("ok"):
                slot[row["key"]] = row["remain"]
        write_json(SNAPSHOT_FILE, history, backup=True)

        # 登录态健康探测：余额接口的 401 代表上游会话已吊销，本地 JWT 的
        # expires_at 看不出来，用余额接口做鉴权探测。
        # 探测带 5 分钟 TTL 缓存，且未知状态不覆盖旧结论，不会放大请求。
        try:
            adapter = self.adapters.get("workbuddy")
            probe = getattr(adapter, "probe_health", None)
            if probe is not None:
                # 令牌不离开适配器边界：这里用 discover_accounts 拿到的 uid，
                # 由适配器内部提供探测所需的鉴权读，不在返回值里放令牌。
                targets = [(r, str(r.get("uid") or r.get("uidFull") or ""))
                           for r in rows if r.get("platform") == "workbuddy"]
                # 串行探测 24 号最坏 192s（每号 TIMEOUT 8s）；4 路并行降到约 48s。
                # probe_health 只读凭据、无共享写，TTL 缓存仍由 health_probe 自己保证。
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=min(4, max(1, len(targets)))) as pool:
                    probe_results = list(pool.map(lambda t: probe(t[1]), targets))
                for (r, uid), result in zip(targets, probe_results):
                    if result and result.get("state") == "revoked":
                        r["health"] = "revoked"
                        r["error"] = "登录态已吊销，请重新登录"
                        r["ok"] = False
                        # 按吊销来源区分两态：
                        # - refreshToken 被吊销但 AT 未验证 → renew_dead，仍能跑量，不退出选号；
                        # - 余额探测拿到真实 401 → auth_rejected，立即退出选号直到重登。
                        try:
                            from . import health_probe as _hp
                            rt_state = _hp.account_state(uid).get("state")
                            if rt_state == "renew_dead":
                                # 保活脚本判 RT 死，AT 仍可用；保留在选号池里跑量。
                                r["ok"] = True
                                r["error"] = "refreshToken 已失效，登录态到期前仍可用"
                                r["health"] = "renew_dead"
                            # 余额探测偶发 401（代理抖动/网关瞬断）不能永久踢出选号：
                            # 真正的 401 由网关选号路径（workbuddy_native.chat_sync 的
                            # 401→refresh 分支）确认后才 mark_auth_rejected。这里只更新
                            # 面板显示状态，避免一次探测误杀仍可用的账号。
                        except Exception:
                            pass
                    else:
                        r["health"] = result.get("state", "unknown") if result else "unknown"
        except Exception:
            pass

        # 今日收益算一次，usage 复用同一结果：原来 gains/usage 各算一遍，
        # 重复读配置并重建别名映射，既慢又放大并发竞态。
        gains = self.today_gains()
        return {
            "at": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
            "accounts": rows,
            "gains": gains,
            "usage": self.usage(gains=gains),
        }

    def refresh_account(self, uid: str) -> dict[str, Any]:
        """只刷新单个账号的余额：直接查该账号，不触发全量 collect（降低风控面）。

        返回与 overview 行同构的 row，供面板替换对应卡片；失败返回 ok=False。
        """
        ident = str(uid or "").strip()
        if not ident:
            return {"ok": False, "error": "缺少 uid"}
        acct = next((a for a in self.accounts()
                     if str(a.uid) == ident or str(a.key).endswith(":" + ident)), None)
        if acct is None:
            return {"ok": False, "error": "账号不在池中"}
        adapter = self.adapters.get(acct.platform)
        if adapter is None:
            return {"ok": False, "error": "无适配器"}
        # WorkBuddy 适配器：绕过 collect 缓存，只查这一个账号。
        if acct.platform == "workbuddy":
            try:
                from . import workbuddy_data as _wd
                raw = next((a for a in _wd.load_accounts()
                            if str(a.get("uid")) == acct.uid), None)
                if raw is None:
                    return {"ok": False, "error": "账号不在 WorkBuddy 池"}
                info = _wd.fetch_credits(raw)
                c = Credits(
                    ok=bool(info.get("ok")),
                    remain=float(info["remain"]) if info.get("state") in (None, "ok") and info.get("remain") is not None else None,
                    total=float(info["total"]) if info.get("state") in (None, "ok") and info.get("total") is not None else None,
                    used=float(info["used"]) if info.get("state") in (None, "ok") and info.get("used") is not None else None,
                    detail=str(info.get("detail") or ""),
                    error=str(info.get("error") or ""),
                    state=str(info.get("state") or ("ok" if info.get("ok") else "error")),
                )
            except Exception as exc:
                return {"ok": False, "error": safe_error(exc)}
        else:
            try:
                c = adapter.fetch_credits(acct)
            except Exception as exc:
                return {"ok": False, "error": safe_error(exc)}
        row = {**account_to_dict(acct), **credits_to_dict(c)}
        try:
            from . import workbuddy_native as _wn
            from .adapter import read_json as _read_json
            _cfg = _read_json(_wn.GW_CONFIG, {})
            row["paused"] = bool(_wn.is_account_paused(
                _wn.Credential(uid=acct.uid, uin=getattr(acct, "uin", ""),
                               nickname=acct.label, access_token="", refresh_token=None,
                               expires_at=None, refresh_expires_at=None,
                               domain=None, enterprise_id=None), _cfg))
        except Exception:
            row["paused"] = False
        try:
            _uid = str(acct.uid).lower()
            _uin = str(getattr(acct, "uin", "") or "").lower()
            _label = str(acct.label or "").lower()
            row["priority"] = any(
                _uid == str(x).lower() or (_uin and _uin == str(x).lower())
                or _label == str(x).lower() for x in priority_accounts())
        except Exception:
            row["priority"] = False
        try:
            flow = _flow_of(wb_module().per_account_today(), acct.label)
            row["gained_today"] = flow.get("gained", 0.0)
            row["spent_today"] = flow.get("spent", 0.0)
        except Exception:
            pass
        row["refreshedAt"] = datetime.now(TZ_CN).strftime("%H:%M:%S")
        return row

    @staticmethod
    def _paused_identifiers() -> set[str]:
        """汇总统计要剔除的账号标识：暂停反代的 + 已删除的。

        单账号卡片仍显示自己的收支；这里只影响 usage/gains 汇总口径。
        已删账号虽然不在池里，但其历史消耗/收益流水还在日志中，按用户口径
        （删号即剔除历史）和暂停号一并排除。
        """
        try:
            out = set(paused_accounts())
        except Exception:
            out = set()
        return out | _deleted_identifiers()

    def today_gains(self) -> dict[str, Any]:
        """今日签到收益 = WorkBuddy 签到日志（signin.log）+ 面板签到脚本日志。

        signin_gains() 日志缺失时正常返回 0（不抛异常），所以不能靠 except 兜底：
        主动合并 data/signin.jsonl，避免手动/计划任务签到的收益被漏掉。
        """
        try:
            g = wb_module().signin_gains(exclude=self._paused_identifiers())
            by_day = dict(g.get("by_day") or {})
        except Exception:
            by_day = {}
        # hub.py checkin / 手动签到写入的收益
        from decimal import Decimal
        by_day_dec = {k: Decimal(str(v or 0)) for k, v in by_day.items()}
        from .workbuddy_data import _is_excluded
        paused = self._paused_identifiers()
        for line in self._read_signin_log():
            d = str(line.get("at", ""))[:10]
            if not d or line.get("status") not in ("CLAIMED", "ALREADY", "OK"):
                continue
            if any(_is_excluded(str(line.get(k) or ""), paused)
                   for k in ("uid", "label", "account")):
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

    def usage(self, gains: dict[str, Any] | None = None) -> dict[str, Any]:
        """近 7/30 天消耗与签到收益：WorkBuddy 网关日志。

        gains 由 snapshot_credits 算好后传入复用；单独调用 /api/usage 时才自算。
        """
        try:
            wb = wb_module()
            u = wb.usage_stats(exclude=self._paused_identifiers())
            g = gains if gains is not None else self.today_gains()  # 与面板今日签到同源
            gb = g.get("byDay") or {}
            from decimal import Decimal
            g7 = money(sum((Decimal(str(v)) for d, v in gb.items() if self._within(d, 7)), Decimal(0)))
            g30 = money(sum((Decimal(str(v)) for d, v in gb.items() if self._within(d, 30)), Decimal(0)))
            merged = u.get("by_day", {}) or {}
            today = datetime.now(TZ_CN).date().isoformat()

            def window(days: int) -> float:
                return money(sum((Decimal(str(v)) for d, v in merged.items()
                                  if 0 <= (datetime.now(TZ_CN).date()
                                           - datetime.strptime(d, "%Y-%m-%d").date()).days < days),
                                 Decimal(0)))

            return {
                "today": money(merged.get(today, 0.0)),
                "last7": window(7), "last30": window(30), "by_day": merged,
                "gains_today": money(g.get("today", 0.0)), "gains_last7": g7,
                "gains_last30": g30,
                "ok": True,
            }
        except Exception as e:
            return {"today": 0.0, "last7": 0.0, "last30": 0.0,
                    "note": f"用量统计读取失败：{str(e)[:100]}", "ok": False}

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
                # 适配器若返回 UNSUPPORTED（如未来某些账号类型无签到能力）不算失败：
                # 定时全量签到不应每 4 小时写一条噪音日志；显式 --platform 才返回说明。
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
            "note": "WorkBuddy 限流来自统一网关 ratelimit.json",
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
        # chat_sync 命中 11140 会暂停该号并返回 type=rate_limit_error + retryAfterSeconds，
        # 期待上层 for 循环换号；但旧判据只看 status==429 或"限流"等关键词，
        # 该错误 status=403、文案含"受限"不含"限流"，被判为不可重试直接返回，
        # 于是"正在切换其他账号"的承诺落空。显式认这个 type + retryAfter 信号。
        limited = (status == 429 or err.get("type") == "rate_limit_error"
                   or bool(err.get("retryAfterSeconds"))
                   or any(k in text for k in (
                       "429", "rate limit", "ratelimit", "too many requests", "限流", "频率",
                       "额度不足", "code 112", "pricingurl", "1005",
                   )))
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
            # parse_retry_ms 返回的是「相对时长」（retryAfter: 30 -> 30000ms），
            # 而 mark_account/mark_model 的 until_ms 是绝对截止时间戳。
            # 直接用相对值会被 max(now+1000, ...) 兜底成默认冷却，上游重置时间丢失。
            retry_rel = parse_retry_ms(err_msg)
            retry_until = (int(time.time() * 1000) + retry_rel) if retry_rel else None
            GOVERNANCE.mark_account(platform, acct.uid, retry_until)
            GOVERNANCE.mark_model(platform, acct.uid, model, retry_until)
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


# --- 反代暂停名单（只影响选号/总剩余统计，不影响签到与续期） ---------------
def paused_accounts() -> list[str]:
    from . import workbuddy_native as _wn
    cfg = read_json(_wn.GW_CONFIG, {})
    return [str(x) for x in (cfg.get("pausedAccounts") or []) if isinstance(x, str) and x.strip()]


def priority_accounts() -> list[str]:
    from . import workbuddy_native as _wn
    cfg = read_json(_wn.GW_CONFIG, {})
    return [str(x) for x in (cfg.get("priorityAccounts") or []) if isinstance(x, str) and x.strip()]


def set_account_priority(identifier: str, priority: bool) -> dict[str, Any]:
    """把账号加入/移出优先名单。网关 pick() 优先选该账号，余额低于阈值时自动降级。

    identifier 用面板行里的完整 uid；移除时用与 pick() 一致的前缀口径，避免关不掉。
    """
    from . import workbuddy_native as _wn
    ident = str(identifier or "").strip()
    if not ident:
        return {"ok": False, "error": "缺少账号标识"}
    cfg = read_json(_wn.GW_CONFIG, {})
    cur = [str(x) for x in (cfg.get("priorityAccounts") or []) if isinstance(x, str) and x.strip()]
    key = ident.lower()

    def matches(entry: str) -> bool:
        # 与网关 pick() / 面板标记口径一致：uid/uin/nickname 全串精确匹配，
        # 不用前缀模糊（前缀相同会误删其他账号的优先配置）。
        return entry.lower() == key

    cur = [x for x in cur if not matches(x)]
    if priority:
        cur.append(ident)
    cfg["priorityAccounts"] = cur
    write_json(_wn.GW_CONFIG, cfg, backup=True)
    return {"ok": True, "priorityAccounts": cur,
            "priority": priority, "identifier": ident}


def set_account_paused(identifier: str, paused: bool) -> dict[str, Any]:
    """把账号加入/移出暂停名单。identifier 用面板行里的 uid（完整 uid）。"""
    from . import workbuddy_native as _wn
    ident = str(identifier or "").strip()
    if not ident:
        return {"ok": False, "error": "缺少账号标识"}
    cfg = read_json(_wn.GW_CONFIG, {})
    cur = [str(x) for x in (cfg.get("pausedAccounts") or []) if isinstance(x, str) and x.strip()]
    # 移除所有会匹配到该账号的条目：名单里可能早期存的是 uid 前缀/uin/昵称，
    # 面板传来的是完整 uid，精确字符串比较会漏掉，导致「恢复」按钮无效。
    # 前缀匹配与 is_account_paused 保持一致（uid 前 8 位）。
    key = ident.lower()

    def matches(entry: str) -> bool:
        e = entry.lower()
        return (e == key or key.startswith(e) or e.startswith(key[:8])
                or key[:8].startswith(e))

    cur = [x for x in cur if not matches(x)]
    if paused:
        cur.append(ident)
    cfg["pausedAccounts"] = cur
    write_json(_wn.GW_CONFIG, cfg, backup=True)
    return {"ok": True, "pausedAccounts": cur,
            "paused": paused, "identifier": ident}


def delete_account(identifier: str) -> dict[str, Any]:
    """彻底删除一个账号：签到解绑 + 网关池 + 优先/暂停名单 + 别名 + 健康状态。

    identifier 用面板行的完整 uid（面板传 r.uid）。按 uid 匹配而不是昵称，避免
    同名账号误删。解绑复用 signin.unbind_account 的原子回滚逻辑；其余清理失败只
    记录警告，不回滚已完成解绑（账号已不再参与签到/路由是主要目标）。
    """
    from pathlib import Path
    from . import workbuddy_native as _wn
    from . import health_probe as _hp

    ident = str(identifier or "").strip()
    if not ident:
        return {"ok": False, "error": "缺少账号标识"}
    key = ident.lower()
    short = ident[:8]
    warnings: list[str] = []

    # 1) 签到注册表解绑（含凭据副本删除，失败时保留绑定）
    # 按文件路径加载，避免 sys.modules 里存在同名 signin 模块时拿到错误对象。
    import importlib.util as _ilu
    root = Path(__file__).resolve().parent.parent
    signin_script = root / "signin" / "signin.py"
    try:
        _spec = _ilu.spec_from_file_location("_wb_signin_for_delete", signin_script)
        _signin = _ilu.module_from_spec(_spec)
        _spec.loader.exec_module(_signin)
        reg = _signin.load_registry()
        name = next((str(a.get("name") or "") for a in reg["accounts"]
                     if str(a.get("uid") or "").lower() == key), None)
        if name is None:
            warnings.append("签到注册表里没有该账号（可能已解绑）")
        else:
            _signin.unbind_account(name)
    except Exception as exc:
        return {"ok": False, "error": "签到解绑失败：%s: %s" % (type(exc).__name__, str(exc)[:120]),
                "warnings": warnings}

    # 注册表和池文件都找不到该 uid：账号不存在。不能返回 ok=true（否则前端弹
    # "已删除"但账号仍在面板，看起来像 bug）。注册表没绑定但池文件还在的半状态
    # 仍继续清理。
    pool_dir_check = _wn.POOL_DIR / "pool"
    has_pool = (pool_dir_check / f"pool-{short}.info").exists() or bool(
        list(pool_dir_check.glob(f"pool-{short}.info.bak*")))
    if name is None and not has_pool:
        return {"ok": False, "error": "找不到该账号（UID 不存在或已被删除）",
                "warnings": warnings}

    # 2) 网关池文件（含备份）：_wn.POOL_DIR 是 runtime 根，池文件在 runtime/pool 下。
    # 删除前先读出该账号的 uin：用于清理以 uin 为键的模型级冷却；
    # 黑名单只登记 uid 派生标识（见 5c），不登记 nickname/uin 避免误伤同名健康账号。
    deleted_uins: set[str] = set()
    try:
        pool_dir = _wn.POOL_DIR / "pool"
        main_pool = pool_dir / f"pool-{short}.info"
        pool_files = [main_pool] + sorted(pool_dir.glob(f"pool-{short}.info.bak*"))
        for p in pool_files:
            try:
                if p.exists():
                    info = read_json(p, {})
                    acct = info.get("account") if isinstance(info, dict) else None
                    if isinstance(acct, dict):
                        v = acct.get("uin")
                        if v and str(v).strip():
                            deleted_uins.add(str(v).strip().lower())
            except Exception:
                pass
        removed_pool = False
        for p in pool_files:
            try:
                p.unlink(missing_ok=True)
                removed_pool = True
            except OSError:
                warnings.append("池文件无法删除：%s" % p.name)
        if not removed_pool:
            warnings.append("没有找到网关池文件")
    except Exception as exc:
        warnings.append("清理网关池失败：%s" % type(exc).__name__)

    # 3) 优先/暂停名单（按 uid 或前缀匹配，与 set_account_paused 口径一致）
    try:
        cfg = read_json(_wn.GW_CONFIG, {})
        def matches(entry: str) -> bool:
            e = str(entry).lower()
            return (e == key or key.startswith(e) or e.startswith(short.lower())
                    or short.lower().startswith(e))
        for field in ("priorityAccounts", "pausedAccounts"):
            cur = [str(x) for x in (cfg.get(field) or []) if isinstance(x, str) and x.strip()]
            cfg[field] = [x for x in cur if not matches(x)]
        # extraFiles 是网关 _scan() 实际扫描的池文件白名单。删了池文件本体但没清这里，
        # 列表会持续变脏，下次 add_account 排序时又把死路径写回。按池文件名匹配，
        # 只移除指向该 uid 的条目，别误删目录或其它账号。
        accounts = cfg.get("accounts")
        if isinstance(accounts, dict):
            extra = list(accounts.get("extraFiles") or [])
            pool_name = "pool-%s.info" % short.lower()
            kept = [x for x in extra
                    if pool_name not in Path(str(x)).name.lower()]
            accounts["extraFiles"] = kept
        write_json(_wn.GW_CONFIG, cfg, backup=True)
    except Exception as exc:
        warnings.append("清理优先/暂停名单失败：%s" % type(exc).__name__)

    # 4) 别名（data/aliases.json，键形如 workbuddy:<uid> 或纯 uid/前缀）
    try:
        aliases_path = DATA_DIR / "aliases.json"
        aliases = read_json(aliases_path, {})
        if isinstance(aliases, dict):
            keep = {k: v for k, v in aliases.items()
                    if key not in str(k).lower() and short.lower() not in str(k).lower()}
            if len(keep) != len(aliases):
                write_json(aliases_path, keep, backup=True)
    except Exception as exc:
        warnings.append("清理别名失败：%s" % type(exc).__name__)

    # 5) 健康探测与吊销状态：AT 探测结果（uid 键） + 刷新令牌状态（rt:uid 键）
    try:
        _hp.clear_account_state(ident)  # 清 rt:uid
        with _hp._lock:
            _hp._cache.pop(ident, None)
            try:
                data = read_json(_hp.STATE_FILE, {})
                if isinstance(data, dict):
                    data.pop(ident, None)
                    write_json(_hp.STATE_FILE, data, backup=True)
            except (OSError, ValueError):
                pass
    except Exception as exc:
        warnings.append("清理健康状态失败：%s" % type(exc).__name__)

    # 5b) 额度快照（data/credits-history.json，键形如 workbuddy:<uid>）：不清掉的话
    # 额度总览/历史曲线会继续带着已删账号的余额，用户看起来像「没删干净」。
    try:
        hist = read_json(SNAPSHOT_FILE, {})
        changed = False
        if isinstance(hist, dict):
            for day, slot in list(hist.items()):
                if isinstance(slot, dict):
                    for k in list(slot):
                        if key in str(k).lower() or short.lower() in str(k).lower():
                            slot.pop(k, None)
                            changed = True
        if changed:
            write_json(SNAPSHOT_FILE, hist, backup=True)
    except Exception as exc:
        warnings.append("清理额度快照失败：%s" % type(exc).__name__)

    # 5c) 登记已删账号黑名单：统计（消耗/收益）按暂停号同口径剔除该号历史流水。
    # 只登记 uid 派生的标识：完整 uid + 8 位短 uid。二者都是该号独有、无现实碰撞。
    # 不登记 nickname/uin：它们可能与其它账号同名，而 _is_excluded 的精确相等
    # 分支会把同名的健康账号流水一起剔除（前缀分支虽有长度>=8 保护，精确分支没有）。
    try:
        deleted = read_json(DELETED_ACCOUNTS_FILE, {})
        ids = list(deleted.get("accounts") or []) if isinstance(deleted, dict) else list(deleted)
        merged = {str(x).strip().lower() for x in ids if str(x).strip()}
        merged.update((key, short.lower()))
        write_json(DELETED_ACCOUNTS_FILE, {"accounts": sorted(merged)}, backup=True)
    except Exception as exc:
        warnings.append("登记已删账号失败：%s" % type(exc).__name__)

    # 5d) 清限流冷却：内存 cooldowns/recent_429 + 模型冷却 + ratelimit.json。
    # 不清的话删号后冷却条目长期残留，新号复用相同 uid/uin 会继承旧冷却被额外跳过。
    try:
        with _wn.POOL.lock:
            for ident_key in (key, short.lower()):
                _wn.POOL.cooldowns.pop(ident_key, None)
                _wn.POOL.recent_429.pop(ident_key, None)
        # 模型冷却键形如 <uin>|<model>：只精确比较 " | " 前的 uin 段，
        # 子串包含会误删同前缀健康账号的冷却。
        ident_keys = deleted_uins | {key, short.lower()}

        def _model_key_matches(k: str) -> bool:
            owner = str(k).split("|", 1)[0].strip().lower()
            return bool(owner) and owner in ident_keys

        mc = getattr(_wn, "MODEL_COOLDOWNS", None)
        if mc is not None:
            mc._load()
            with mc.lock:
                stale = [k for k in list(mc.items) if _model_key_matches(str(k))]
                for k in stale:
                    mc.items.pop(k, None)
                if stale:
                    mc.write()
        # 持久化 ratelimit.json：清 accounts 里目标 uid 的项、models 里目标 uin 的项
        rl = read_json(_wn.RL_FILE, {})
        changed = False
        if isinstance(rl, dict):
            accts = rl.get("accounts")
            if isinstance(accts, dict):
                for k in list(accts):
                    if key in str(k).lower() or short.lower() in str(k).lower() \
                            or str(accts[k].get("uid", "")).lower() == key:
                        accts.pop(k, None)
                        changed = True
            models = rl.get("models")
            if isinstance(models, dict):
                for k in list(models):
                    if _model_key_matches(str(k)):
                        models.pop(k, None)
                        changed = True
            if changed:
                write_json(_wn.RL_FILE, rl, backup=True)
    except Exception as exc:
        warnings.append("清理限流冷却失败：%s" % type(exc).__name__)

    # 6) 让网关/面板立即不再看到该账号：清账号扫描缓存与日志缓存
    try:
        _wn.POOL.scanned_at = 0
    except Exception:
        pass
    try:
        from hub import GatewayHandler
        with GatewayHandler._logged_cache_lock:
            GatewayHandler._logged_cache = None
    except Exception:
        pass

    return {"ok": True, "uid": ident, "name": name,
            "warnings": warnings,
            "report": "已删除账号%s，签到解绑、网关池、优先/暂停、别名、健康状态均已清理"
                      % ("「%s」" % name if name else "")}
