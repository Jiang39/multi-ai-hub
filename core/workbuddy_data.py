#!/usr/bin/env python3
"""WorkBuddy 数据层（自包含）。

从旧 wb-credits.py 迁移的只读函数：账号池 / 官方余额 / 签到记录 / 用量统计 / 模型限流。
所有路径已改为指向本框架的 config/ 与 runtime/，不依赖任何外部目录。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import money

ROOT = Path(__file__).resolve().parent.parent
POOL_DIR = ROOT / "runtime"
POOL_FILES_DIR = POOL_DIR / "pool"
LOG_FILE = POOL_DIR / "gateway.log"
RL_FILE = POOL_DIR / "ratelimit.json"
ACCOUNTS_FILE = ROOT / "signin" / "accounts" / "accounts.json"
SIGNIN_LOG = ROOT / "signin" / "signin.log"
ENDPOINT = "https://copilot.tencent.com/billing/meter/get-user-resource-summary"
# 国际版余额：路径相同但站点不同，且字段是字符串小数（axios UA）。
INTL_ENDPOINT = "https://www.workbuddy.ai/billing/meter/get-user-resource-summary"
INTL_AUTH_FILE = "workbuddy-desktop-ai.info"  # 国际版桌面客户端登录态文件名
TIMEOUT = 15
TZ_CN = timezone(timedelta(hours=8))

# 网关 429 日志格式：历史行无箭头 `[ts]    model 失败 HTTP 429`，
# 当前 chat_sync 行带箭头 `[ts] ← model 失败 HTTP 429`。两种都要认。
FAIL_429_RE = re.compile(r"^\[(.*?)\]\s+(?:[←←]\s+)?(\S+)\s+失败 HTTP 429")
# 换号重试时打的另一类 429：`[ts]    账号 限流(429)，换 X 重试`。
# 这行不带模型名，只能归到最近一次 → 请求记录的模型（调用方维护 cur/cur_model）。
SWITCH_429_RE = re.compile(r"^\[(.*?)\]\s+\S+\s+限流\(429\)，换\s+\S+\s+重试")

# 迁移后的路径变量（函数体里引用旧常量名的地方统一在这里兜底）
BASE_DIR = ROOT


def _plain(value) -> str:
    """池文件里的昵称可能是 $wbEncrypted 信封，只取明文。"""
    if isinstance(value, str):
        text = value.strip()
        return "" if "wbEncrypted" in text else text
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def load_accounts() -> list[dict]:
    """读取所有明文池文件；同一 uid 只保留一份。"""
    seen: dict[str, dict] = {}
    for path in sorted(POOL_FILES_DIR.glob("pool-*.info")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        auth = data.get("auth") or {}
        account = data.get("account") or {}
        token = auth.get("accessToken")
        uid = account.get("uid")
        if not isinstance(token, str) or not token or not uid:
            continue
        if uid in seen:
            continue
        # 池文件也可能来自国际版签到绑定（domain=www.workbuddy.ai）；必须按 domain
        # 判定 realm，否则会被国内接口查出 401，进而误标 auth_rejected 判成掉线。
        domain = str(auth.get("domain") or "")
        realm = "intl" if "workbuddy.ai" in domain else "cn"
        seen[uid] = {
            "uid": str(uid),
            "uin": _plain(account.get("uin")),
            "nickname": _plain(account.get("nickname")),
            "token": token,
            "source": path.name,
            "realm": realm,
        }
    # 国际版客户端登录态不在 pool-*.info，单独纳入面板展示。
    # 令牌是 $wbEncrypted 信封，借 workbuddy_native 的解密函数读取（仅内存，不落盘）。
    try:
        auth_dir = Path.home() / "AppData" / "Local" / "CodeBuddyExtension" / "Data" / "Public" / "auth"
        intl_path = auth_dir / INTL_AUTH_FILE
        if intl_path.exists():
            data = json.loads(intl_path.read_text(encoding="utf-8-sig"))
            auth = data.get("auth") or {}
            acct = data.get("account") or {}
            domain = str(auth.get("domain") or "")
            uid = str(acct.get("uid") or "")
            if domain == "www.workbuddy.ai" and uid:
                from . import workbuddy_native as _wn
                token = _wn._plain_token(auth.get("accessToken"))
                if token and uid not in seen:
                    seen[uid] = {
                        "uid": uid,
                        "uin": _plain(acct.get("uin")),
                        "nickname": _plain(acct.get("nickname")) or "国际版免费号",
                        "token": token,
                        "source": INTL_AUTH_FILE,
                        "realm": "intl",
                    }
    except Exception:
        pass
    return list(seen.values())


def fetch_credits(account: dict) -> dict:
    body = b"{}"
    is_intl = account.get("realm") == "intl"
    req = urllib.request.Request(
        INTL_ENDPOINT if is_intl else ENDPOINT,
        data=body,
        method="POST",
        headers={
            "authorization": "Bearer " + account["token"],
            "x-user-id": account["uid"],
            # 国际站余额接口按 axios 抓包口径；沿用国内 UA 会被 12403 拦。
            "user-agent": "axios/1.16.1" if is_intl else "WorkBuddy",
            "x-domain": "www.workbuddy.ai" if is_intl else "www.workbuddy.cn",
            "content-type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "state": "error", "error": f"HTTP {exc.code}"}
    except Exception as exc:  # 网络错误、超时
        return {"ok": False, "state": "error", "error": type(exc).__name__}

    if payload.get("code") not in (0, None):
        return {"ok": False, "state": "error", "error": str(payload.get("msg"))[:60]}

    data = payload.get("data") or {}
    packages = []
    for pkg in data.get("Packages") or []:
        try:
            packages.append(
                {
                    "code": str(pkg.get("PackageCode") or "")[:28],
                    "total": money(pkg.get("CycleTotalCapacity") or 0),
                    "remain": money(pkg.get("CycleRemainCapacity") or 0),
                    "used": money(pkg.get("CycleUsedCapacity") or 0),
                }
            )
        except (TypeError, ValueError):
            continue

    # 用 Decimal 求和再量化，避免多个积分包浮点累加出尾数
    from decimal import Decimal
    total = money(sum((Decimal(str(p["total"])) for p in packages), Decimal(0)))
    remain = money(sum((Decimal(str(p["remain"])) for p in packages), Decimal(0)))
    # 四态：ok=真实积分；no_packages=上游成功返回但没有积分包（不等于余额 0，
    # 可能是新号未开通计费/本区间无请求）；error=查询失败。面板据此显示不同文案，
    # 不再把「未返回」伪装成 0。
    if not packages:
        state = "no_packages"
    else:
        state = "ok"
    return {
        "ok": True,
        "state": state,
        "total": total,
        "remain": remain,
        "used": money(max(total - remain, 0.0)),
        "packages": packages,
        "reported": data.get("TotalCredits"),
    }


def signin_names() -> dict[str, str]:
    """签到快照里的账号名（主号/新号/三号/四号），按完整 uid 索引。

    池文件 nickname 是 $wbEncrypted 信封解不开，只能靠这份本地快照认账号。
    """
    result: dict[str, str] = {}
    snap = ACCOUNTS_FILE
    if snap.exists():
        try:
            for a in (json.loads(snap.read_text(encoding="utf-8-sig")).get("accounts") or []):
                if a.get("uid") and a.get("name"):
                    result[str(a["uid"])] = str(a["name"])
        except (OSError, ValueError):
            pass
    return result


def collect() -> list[dict]:
    # 并发降到 4：13 个号共用同一出口 IP，8 路瞬时批量查询会放大上游风控信号
    # （GitHub workbuddy2api-panel #383 实测多号共用出口会被 11140 连坐）。
    # 面板手动刷新略慢（两批 ~1.6s），但更安全。executor.map 保序，
    # 返回值顺序与 load_accounts() 一致，面板排序不受影响。
    from concurrent.futures import ThreadPoolExecutor
    names = signin_names()
    accounts = load_accounts()
    with ThreadPoolExecutor(max_workers=4) as pool:
        infos = list(pool.map(fetch_credits, accounts))
    rows = []
    for account, info in zip(accounts, infos):
        label = names.get(account["uid"], "") or account["nickname"] or account["uin"] or account["uid"][:8]
        rows.append(
            {
                "name": label,
                "uin": account["uin"],
                "uid": account["uid"][:8],
                "uidFull": account["uid"],
                "source": account["source"],
                "realm": account.get("realm", "cn"),
                **info,
            }
        )
    return rows


# 选号用的余额快照：collect() 每次查 13 个号约 1.6s（4 路并发），不能每次 pick 都调。
# 120s TTL 缓存（从 60s 延长）：降低批量查询密度，减少共用出口下的风控信号；
# 失败项记 None（未知），不惩罚也不参与加权。
_BALANCE_CACHE: dict[str, float | None] = {}
_BALANCE_AT = 0.0  # >0 表示至少加载过一次；空结果也要按 TTL 缓存，避免全失败时每次重查
_BALANCE_TTL = 120.0
_BALANCE_LOCK = __import__("threading").Lock()
_BALANCE_FETCHING = False  # 单飞：缓存过期时只让一个线程执行 collect()


def credits_by_uid() -> dict[str, float | None]:
    """返回 uid -> 剩余积分（查询失败为 None）。供网关选号加权，60s 缓存。"""
    global _BALANCE_CACHE, _BALANCE_AT, _BALANCE_FETCHING
    now = time.monotonic()
    with _BALANCE_LOCK:
        if _BALANCE_AT > 0 and now - _BALANCE_AT < _BALANCE_TTL:
            return dict(_BALANCE_CACHE)
        if _BALANCE_FETCHING:
            # 另一个线程正在查：不持锁等待，直接返回现有缓存（可能为空）。
            # 空缓存时调用方 weight() 给保底权重，等价于余额未知，不会误伤。
            return dict(_BALANCE_CACHE)
        _BALANCE_FETCHING = True

    # 网络 I/O 放在锁外：持锁 collect() 会在缓存过期瞬间阻塞所有并发 pick。
    try:
        out: dict[str, float | None] = {}
        try:
            for r in collect():
                uid = str(r.get("uidFull") or "")
                if uid:
                    # no_packages = 上游未返回积分包，不是余额 0：按未知处理，
                    # 避免余额加权把「无数据」当成穷号而饿死。
                    usable = (r.get("ok") and r.get("state") in (None, "ok")
                              and isinstance(r.get("remain"), (int, float)))
                    out[uid] = float(r["remain"]) if usable else None
        except Exception:
            out = {}
        with _BALANCE_LOCK:
            _BALANCE_CACHE, _BALANCE_AT = out, time.monotonic()
            return dict(out)
    finally:
        with _BALANCE_LOCK:
            _BALANCE_FETCHING = False


def _excluded_accounts(exclude: set[str] | list[str] | None) -> set[str]:
    out = {str(x).strip().lower() for x in (exclude or []) if str(x).strip()}
    if out:
        # 别名映射供 _is_excluded 使用；必须在这里加载，保证 usage_stats /
        # signin_gains / 面板 data/signin.jsonl 合并三处口径一致，不依赖调用顺序。
        _load_account_aliases()
    return out


def _is_excluded(name: str, exclude: set[str]) -> bool:
    n = str(name or "").strip().lower()
    if not n or not exclude:
        return False
    # 支持 uid 前缀 / 完整 uid / 账号名三种形式。
    # 日志里 account= 可能是 nickname（如 pb），暂停名单存的是完整 uid；
    # 靠 pool→uid 映射补齐（_account_aliases），调用方先准备好。
    candidates = {n} | _account_aliases.get(n, set())
    for e in exclude:
        if not e:
            continue
        for c in candidates:
            if c == e:
                return True
            # 前缀匹配只用于 uid（>=8 位）；短昵称做前缀会误伤
            # （如昵称 3f 命中暂停 uid 前缀 3f14e0f1）。
            if len(c) >= 8 and len(e) >= 8 and (c.startswith(e) or e.startswith(c)):
                return True
    return False


# 日志账号名(nickname / uid 前缀) -> 对应 uid 集合，由 _load_account_aliases() 填充。
# 统计缓存共用同一把锁（gains / model_usage），只允许整 dict 原子替换，禁止原地 clear()：面板是多线程服务，读者无锁，
# 原地清空会让并发请求读到半初始化的映射，暂停账号就会漏过滤。
_account_aliases: dict[str, set[str]] = {}
_ALIASES_LOCK = __import__("threading").Lock()
_ALIASES_KEY: tuple | None = None


def _aliases_source_key() -> tuple:
    """池文件/签到快照的 mtime+size 签名，源文件不变就不重复建映射。"""
    items = []
    for path in sorted(POOL_FILES_DIR.glob("pool-*.info")):
        try:
            st = path.stat()
            items.append((str(path), st.st_mtime_ns, st.st_size))
        except OSError:
            items.append((str(path), -1, -1))
    try:
        st = ACCOUNTS_FILE.stat()
        items.append((str(ACCOUNTS_FILE), st.st_mtime_ns, st.st_size))
    except OSError:
        pass
    return tuple(items)


def _mask_uin(uin: str) -> str:
    """UIN 在登录态/网关日志里可能显示为 190****2793 这类脱敏形式。"""
    if len(uin) > 7 and uin.isdigit():
        return f"{uin[:3]}****{uin[-4:]}"
    return ""


def _load_account_aliases() -> None:
    """建立日志账号名到 uid 的映射，供暂停账号过滤使用。

    网关日志 account= 来自 POOL.label()：nickname / uin / uid[:8]，
    而 nickname 可能是 $wbEncrypted 信封，历史日志还用过签到快照名称
    （主号 / fyx / wb-efcb3ecd）。所以这里把池文件和签到快照都纳入映射。

    源文件签名不变直接复用；重建也只在锁内构造局部 dict，最后整 dict 原子替换。
    """
    global _account_aliases, _ALIASES_KEY
    key = _aliases_source_key()
    with _ALIASES_LOCK:
        if _ALIASES_KEY == key:
            return
        built: dict[str, set[str]] = {}
        for path in POOL_FILES_DIR.glob("pool-*.info"):
            try:
                acct = (json.loads(path.read_text(encoding="utf-8-sig")).get("account") or {})
            except Exception:
                continue
            uid = str(acct.get("uid") or "")
            if not uid:
                continue
            uin = str(acct.get("uin") or "")
            aliases = [uid, uid[:8], uin, _mask_uin(uin)]
            nick = acct.get("nickname")
            if isinstance(nick, str) and nick.strip() and "wbEncrypted" not in nick:
                aliases.append(nick.strip())
            for alias in aliases:
                if alias:
                    built.setdefault(alias.lower(), set()).add(uid.lower())
        for uid, name in signin_names().items():
            built.setdefault(name.lower(), set()).add(uid.lower())
            built.setdefault(uid.lower(), set()).add(uid.lower())
            built.setdefault(uid[:8].lower(), set()).add(uid.lower())
        _account_aliases = built
        _ALIASES_KEY = key


# usage_stats 的日志解析缓存：三个网关日志共 13MB，每次面板刷新都重解析约 0.6s。
# 结果依赖日志内容、排除集、当天日期，以及别名映射的源文件（pool 文件/签到快照，
# 用于把昵称映射成 uid 过滤暂停账号）。按这些文件的签名缓存；任一变化即失效。
_USAGE_STATS_CACHE: dict[tuple, dict] = {}


def _gateway_log_signature() -> tuple:
    sig = []
    for name in ("gateway.log", "gateway.log.1", "gateway.log.2"):
        p = POOL_DIR / name
        try:
            st = p.stat()
            sig.append((st.st_size, st.st_mtime_ns))
        except OSError:
            sig.append(None)
    return tuple(sig)


def usage_stats(exclude: set[str] | list[str] | None = None) -> dict:
    """从网关日志统计每日积分消耗，按本地时区 UTC+8 归日。

    上游积分包只有「当前周期已用」，没有周期起点/时间序列，无法按 7/30 天窗口对齐；
    网关日志每行请求结束都记了 credit=，是唯一真实按日可分的消耗数据（仅反代流量，
    且只保留 .log/.1/.2 共约 14 天，故 30 天窗口可能偏低）。不再提供 official_used
    伪对齐参数——接口没给周期起点，任何"官方口径"数字都是编造。
    """
    import re
    from datetime import date, timedelta, timezone
    from decimal import Decimal

    _key = (tuple(sorted(str(x).lower() for x in (exclude or ()))),
            _gateway_log_signature(),
            _aliases_source_key(),  # 别名映射变化会改变暂停账号的过滤结果
            datetime.now(timezone(timedelta(hours=8))).date().isoformat())
    _cached = _USAGE_STATS_CACHE.get(_key)
    if _cached is not None:
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in _cached.items()}

    local_tz = timezone(timedelta(hours=8))
    excluded = _excluded_accounts(exclude)
    # 新日志 ← 行自带 account=；旧日志没有，account 组为 None 时不按账号过滤。
    pattern = re.compile(
        r"^\[(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})\.\d+Z\]"
        r".*?(?:account=(\S+)\s+.*?)?credit=([0-9.]+)"
    )
    by_day: dict[str, Decimal] = {}
    for name in ("gateway.log", "gateway.log.1", "gateway.log.2"):
        path = POOL_DIR / name
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            m = pattern.match(line)
            if not m:
                continue
            d, hh, mm, ss, account, credit = m.groups()
            if _is_excluded(account, excluded):
                continue
            try:
                dt = datetime(
                    int(d[:4]), int(d[5:7]), int(d[8:10]),
                    int(hh), int(mm), int(ss), tzinfo=timezone.utc,
                ).astimezone(local_tz)
            except ValueError:
                continue
            day = dt.date().isoformat()
            by_day[day] = by_day.get(day, Decimal(0)) + Decimal(credit)

    today = datetime.now(local_tz).date()

    def window(days: int) -> float:
        s = Decimal(0)
        for day, value in by_day.items():
            try:
                age = (today - date.fromisoformat(day)).days
            except ValueError:
                continue
            if 0 <= age < days:
                s += value
        return money(s)

    last7 = window(7)
    last30 = window(30)
    _result = {
        "today": money(by_day.get(today.isoformat(), Decimal(0))),
        "last7": last7,
        "last30": last30,
        "by_day": {d: money(v) for d, v in sorted(by_day.items())},
        "since": min(by_day) if by_day else None,
        "log_total": money(sum(by_day.values(), Decimal(0))),
    }
    # 只保留最近 4 个签名，避免日志频繁滚动/排除集多变时缓存无限增长。
    if len(_USAGE_STATS_CACHE) >= 4:
        _USAGE_STATS_CACHE.clear()
    _USAGE_STATS_CACHE[_key] = _result
    return {k: (dict(v) if isinstance(v, dict) else v) for k, v in _result.items()}


_GAINS_CACHE: dict[tuple, dict] = {}
_STATS_CACHE_LOCK = __import__("threading").Lock()


def signin_gains(exclude: set[str] | list[str] | None = None) -> dict:
    """带签名缓存的签到统计入口。

    签到日志可能数 MB，面板每次刷新都全量重解析。用 (排除账号, 日志签名,
    别名表签名) 作键：源文件与排除列表都不变时直接复用，避免重复扫描。
    """
    excl_key = frozenset(str(x).strip().lower() for x in (exclude or []) if str(x).strip())
    try:
        st = SIGNIN_LOG.stat()
        log_sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        log_sig = (-1, -1)
    # 结果里的 today / 近 7/30 天窗口依赖「当天日期」；跨天后若日志尚无新写入
    # （签名不变），必须让缓存失效，否则面板会一直显示昨天的今日收益。
    key = (excl_key, log_sig, _aliases_source_key(),
           datetime.now(TZ_CN).date().isoformat())
    with _STATS_CACHE_LOCK:
        hit = _GAINS_CACHE.get(key)
        if hit is not None:
            return hit
    result = _signin_gains_uncached(exclude)
    with _STATS_CACHE_LOCK:
        if len(_GAINS_CACHE) >= 4:
            _GAINS_CACHE.clear()
        _GAINS_CACHE[key] = result
    return result


def _signin_gains_uncached(exclude: set[str] | list[str] | None = None) -> dict:
    """从签到日志统计积分入账，按本地日期归日（所有账号合计）。

    口径（踩过两次坑后的修正版）：
      - 签到分：每个 (日期, 账号) 只算一次。ALREADY 轮次里的「今日 +100」是
        历史信息、不是本轮入账，全部累加会重复；但客户端自己签的账号（脚本
        看到 ALREADY + credits_gained=0）也必须算进来，否则漏算。
      - 礼物 / 任务奖：每轮 report 里提取，按轮累加（同一天确实可能领多次）。
      - 单账号轮次（无 accounts 字段）的 credits_gained 直接计入。
    """
    import re
    from datetime import date, timedelta, timezone
    from decimal import Decimal

    local_tz = timezone(timedelta(hours=8))
    excluded = _excluded_accounts(exclude)
    path = SIGNIN_LOG
    # (day, account) -> {"checkin": 当日签到分(取一次), "extra": 礼物+任务(累加)}
    per: dict[tuple[str, str], dict[str, int]] = {}
    by_day: dict[str, Decimal] = {}

    # _canon 依赖别名表；_excluded_accounts 只在 exclude 非空时才加载，这里无条件加载。
    _load_account_aliases()

    def _canon(name: str, account: str = "", uid: str = "") -> str:
        """把账号名 / uid_hint(带…) / 完整 uid 归一到完整 uid，避免同一账号拆成多个 slot。

        单账号行（_emit_account_row）用 uid_hint="8 位…"、补录用 account=账号名、
        汇总行用 uid=完整 uid；三种写法指向同一账号时必须合并，否则同一天的签到分
        会被重复计一次（面板 gains_today 虚高约一倍）。
        """
        for raw in (uid, name, account):
            s = str(raw or "").strip().replace("…", "")
            if not s:
                continue
            # 别名表键统一小写；日志里 uid/昵称大小写不一致时也要归一到同一账号。
            low = s.lower()
            hit = _account_aliases.get(low)
            if hit:
                return sorted(hit)[0]
            # uid_hint 截断到 8 位前缀再查一次
            if len(s) >= 8:
                hit = _account_aliases.get(low[:8])
                if hit:
                    return sorted(hit)[0]
        return str(name or account or "?")

    def parse_report(report: str, slot: dict[str, int], with_extra: bool = True) -> None:
        """解析一轮汇报：签到分当天取 max，礼物/任务/连登兑换按轮累加。

        with_extra=False 用于 ALL 汇总行：silent 模式每个账号既写逐账号行、又在末尾
        ALL 汇总里重复写一份，汇总行的 extra 只在没有逐账号行时才计入（见下方
        single_row_slots），否则同一笔旅行礼物被双算（同一天 Buddy 多次往返领取
        相同金额也是多笔，不能靠 report 文本去重）。
        """
        claimed = re.findall(r"成功领取\s*(\d+)\s*积分", report)
        today = re.findall(r"今日\s*\+(\d+)", report)
        checkin = max([int(x) for x in (claimed + today)] or [0])
        slot["checkin"] = max(slot["checkin"], checkin)
        if not with_extra:
            return
        gifts = sum(int(x) for x in re.findall(r"领旅行礼物\s*\+(\d+)", report))
        tasks = sum(int(x) for x in re.findall(r"\+credit(\d+)", report))
        # 首只 Buddy：补建成功文案「领首只 Buddy：+300 积分 +8 能量」
        first_buddy = sum(int(x) for x in re.findall(r"领首只 Buddy[：:]\s*\+(\d+)\s*积分", report))
        # 连登兑换：文案来自服务端 credit_granted，形如「连登兑换「进阶」（+50 积分）」
        redeem = sum(int(x) for x in re.findall(r"连登兑换.*?\+(\d+)\s*积分", report))
        slot["extra"] += gifts + tasks + first_buddy + redeem

    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            lines = []
        # 预扫描：记录哪些 (day, canon_name) 当天已有逐账号行。ALL 汇总行是这些行的
        # 汇总，extra 只从逐账号行取；只有汇总行（老日志）时仍从汇总行取。
        single_row_slots: set[tuple[str, str]] = set()
        for line in lines:
            idx = line.find("] ")
            if idx < 0:
                continue
            try:
                stamp = datetime.strptime(line[1:idx], "%Y-%m-%d %H:%M:%S")
                payload = json.loads(line[idx + 2:])
            except (ValueError, json.JSONDecodeError):
                continue
            if payload.get("accounts"):
                continue
            account = str(payload.get("account") or "")
            uid = str(payload.get("uid") or "")
            nm = _canon(str(payload.get("uid_hint") or account or uid or "?"), account, uid)
            single_row_slots.add((stamp.date().isoformat(), nm))
        for line in lines:
            idx = line.find("] ")
            if idx < 0:
                continue
            try:
                stamp = datetime.strptime(line[1:idx], "%Y-%m-%d %H:%M:%S")
                payload = json.loads(line[idx + 2:])
            except (ValueError, json.JSONDecodeError):
                continue
            day = stamp.date().isoformat()
            accounts = payload.get("accounts") or []
            if not accounts:
                # 单账号格式（silent --account）：用账号名/uid 做 key，按 uid 去重。
                # 不用 credits_gained（会把未到账任务奖励算进去，虚高）。
                account = str(payload.get("account") or "")
                uid = str(payload.get("uid") or "")
                name = _canon(str(payload.get("uid_hint") or account or uid or "?"), account, uid)
                keys = (name, account, uid, str(payload.get("uid_hint") or ""))
                if any(_is_excluded(k, excluded) for k in keys):
                    continue
                slot = per.setdefault((day, name), {"checkin": 0, "extra": 0})
                rep = str(payload.get("report") or "")
                growth = str(payload.get("growth") or "")
                parse_report(rep, slot)
                # run_daily 会把 growth 报告追加进 report；只有 report 里没有
                # 成长奖励文本时才回退解析 growth，否则同一笔奖励会双算。
                if growth and not any(t in rep for t in
                                      ("领旅行礼物", "领任务奖", "领首只 Buddy", "连登兑换")):
                    parse_report(growth, slot)
                continue
            for account in accounts:
                if not isinstance(account, dict):
                    continue
                # 用 uid 做 key：名字可变（备注/重绑），uid 才是账号唯一标识
                acct_name = str(account.get("account") or "")
                acct_uid = str(account.get("uid") or "")
                name = _canon(acct_uid or acct_name, acct_name, acct_uid)
                keys = (name, acct_name, acct_uid)
                if any(_is_excluded(k, excluded) for k in keys):
                    continue
                slot = per.setdefault((day, name), {"checkin": 0, "extra": 0})
                rep = str(account.get("report") or "")
                growth = str(account.get("growth") or "")
                # 该账号当天已有逐账号行时，ALL 汇总行只算签到分、不重复算 extra。
                summary_extra = (day, name) not in single_row_slots
                parse_report(rep, slot, with_extra=summary_extra)
                if growth and not any(t in rep for t in
                                      ("领旅行礼物", "领任务奖", "领首只 Buddy", "连登兑换")):
                    parse_report(growth, slot, with_extra=summary_extra)

    for (day, _), vals in per.items():
        by_day[day] = by_day.get(day, Decimal(0)) + Decimal(vals["checkin"] + vals["extra"])

    today = datetime.now(local_tz).date()

    def window(days: int) -> float:
        s = Decimal(0)
        for day, value in by_day.items():
            try:
                age = (today - date.fromisoformat(day)).days
            except ValueError:
                continue
            if 0 <= age < days:
                s += value
        return money(s)

    return {
        "today": money(by_day.get(today.isoformat(), Decimal(0))),
        "last7": window(7),
        "last30": window(30),
        "by_day": {d: money(v) for d, v in sorted(by_day.items())},
        "since": min(by_day) if by_day else None,
    }


# 面板单个账号卡片上的「今日 +/-」：按账号名（签到快照/网关日志都用昵称）聚合，
# 与 signin_gains 的口径保持一致（签到分当日取一次，礼物/任务累加；消耗按 credit）。
# 日志可能数 MB，30s TTL 缓存，避免每次刷新都重解析（用 (day, monotonic) 判过期）。
_FLOW_CACHE: dict[str, dict[str, float]] = {}
_FLOW_AT = 0.0
_FLOW_TTL = 30.0
_FLOW_LOCK = __import__("threading").Lock()
_FLOW_FETCHING = False


def per_account_today() -> dict[str, dict[str, float]]:
    global _FLOW_CACHE, _FLOW_AT, _FLOW_FETCHING
    today = datetime.now(TZ_CN).date().isoformat()
    now = time.monotonic()
    with _FLOW_LOCK:
        if _FLOW_CACHE.get("__day") == today and now - _FLOW_AT < _FLOW_TTL:
            return {k: dict(v) for k, v in _FLOW_CACHE.items() if k != "__day"}
        if _FLOW_FETCHING:
            return {k: dict(v) for k, v in _FLOW_CACHE.items() if k != "__day"}
        _FLOW_FETCHING = True

    try:
        result = _per_account_today_uncached(today)
        with _FLOW_LOCK:
            _FLOW_CACHE = {"__day": today, **result}
            _FLOW_AT = time.monotonic()
            return dict(result)
    finally:
        with _FLOW_LOCK:
            _FLOW_FETCHING = False


def _per_account_today_uncached(today: str) -> dict[str, dict[str, float]]:
    import re
    from decimal import Decimal
    out: dict[str, dict[str, Decimal]] = {}

    def slot(name: str) -> dict[str, Decimal]:
        return out.setdefault(name, {"checkin": Decimal(0), "extra": Decimal(0),
                                     "spent": Decimal(0)})

    # 账号名归一：网关日志用池 nickname、签到日志用 account 名或 uid 前缀，
    # 统一映射到签到快照 label（如「新号」），让同一账号的收入和消耗落到同一 key。
    nick_to_label: dict[str, str] = {}
    uid_to_label = signin_names()
    for p in POOL_FILES_DIR.glob("pool-*.info"):
        try:
            acct = (json.loads(p.read_text(encoding="utf-8-sig")).get("account") or {})
        except Exception:
            continue
        uid = str(acct.get("uid") or "")
        nick = acct.get("nickname")
        # 加密信封的 nickname 读不到文本，但 uid 仍然有效：
        # 不能因为 nick 是 dict 就跳过整个账号，否则该号的 uid/uin 流水
        # 无法映射到签到快照 label，收入和消耗会落到错误 key。
        nick_text = nick.strip() if isinstance(nick, str) and nick.strip() else ""
        label = uid_to_label.get(uid, "") or nick_text
        if uid and label:
            nick_to_label[uid.lower()] = label            # 完整 uid -> label
            nick_to_label[uid[:8].lower()] = label        # uid 前缀 -> label
        if nick_text and label:
            nick_to_label[nick_text.lower()] = label      # nickname -> label

    def label_of(raw: str) -> str:
        return nick_to_label.get(str(raw or "").strip().lower(), raw)

    # --- 收入：签到日志，按账号 name ---
    if SIGNIN_LOG.exists():
        try:
            lines = SIGNIN_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            lines = []
        # 预扫描：哪些账号当天已有逐账号行。ALL 汇总是这些行的汇总，extra 只从
        # 逐账号行取；否则同一笔旅行礼物会被逐账号行 + 汇总行各算一次（卡片虚高）。
        single_row_slots: set[str] = set()
        for line in lines:
            idx = line.find("] ")
            if idx < 0:
                continue
            try:
                stamp = datetime.strptime(line[1:idx], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if stamp.date().isoformat() != today:
                continue
            try:
                payload = json.loads(line[idx + 2:])
            except (ValueError, json.JSONDecodeError):
                continue
            if payload.get("accounts"):
                continue
            raw = str(payload.get("account") or payload.get("uid_hint") or payload.get("uid") or "").strip()
            if raw:
                single_row_slots.add(label_of(raw))
        for line in lines:
            idx = line.find("] ")
            if idx < 0:
                continue
            try:
                stamp = datetime.strptime(line[1:idx], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if stamp.date().isoformat() != today:
                continue
            try:
                payload = json.loads(line[idx + 2:])
            except (ValueError, json.JSONDecodeError):
                continue
            # 单账号行（_emit_account_row / 补签补录）没有 accounts 数组，也要计入卡片，
            # 否则逐账号落盘/补签的收益只在 signin_gains 汇总里看得到、卡片却是 0。
            accts = payload.get("accounts") or ([payload] if not payload.get("result") == "ERROR" else [])
            for acct in accts:
                if not isinstance(acct, dict):
                    continue
                raw_name = str(acct.get("account") or acct.get("uid_hint") or acct.get("uid") or "").strip()
                if not raw_name:
                    continue
                name = label_of(raw_name)
                report = str(acct.get("report") or "")
                claimed = re.findall(r"成功领取\s*(\d+)\s*积分", report)
                today_plus = re.findall(r"今日\s*\+(\d+)", report)
                checkin = max([int(x) for x in (claimed + today_plus)] or [0])
                s = slot(name)
                s["checkin"] = max(s["checkin"], Decimal(checkin))  # 签到分当日只取一次
                # run_daily 会把 growth 报告追加进 report；仅当 report 未含成长
                # 奖励文本时才把 growth 计入，否则同一笔 +credit/礼物会被双算。
                growth = str(acct.get("growth") or "")
                if growth and any(t in report for t in
                                  ("领旅行礼物", "领任务奖", "领首只 Buddy", "连登兑换")):
                    growth = ""
                text = report + growth
                # ALL 汇总行是逐账号行的汇总：该账号当天已有逐账号行时，汇总行不重复累加 extra。
                if payload.get("accounts") and name in single_row_slots:
                    continue
                gifts = sum(int(x) for x in re.findall(r"领旅行礼物\s*\+(\d+)", text))
                tasks = sum(int(x) for x in re.findall(r"\+credit(\d+)", text))
                first_buddy = sum(int(x) for x in re.findall(
                    r"领首只 Buddy[：:]\s*\+(\d+)\s*积分", text))
                redeem = sum(int(x) for x in re.findall(
                    r"连登兑换.*?\+(\d+)\s*积分", text))
                s["extra"] += Decimal(gifts + tasks + first_buddy + redeem)  # 礼物/任务按轮累加

    # --- 消耗：网关日志 credit= 按账号（label_of 已在函数顶部建立）---
    # ← 行自带 account=，直接从它解析（并发下不能靠「最近的 →」猜账号，
    # usage_stats() 早已踩过这个坑）；旧日志无 account= 时才回退 cur_acct。
    req_re = re.compile(r"^\[(.*?)\]\s+→\s+.*?account=(\S+)")
    ok_re = re.compile(r"^\[(.*?)\]\s+←\s+\S+\s+(?:account=(\S+?)\s+)?in=.*?credit=([0-9.]+)")
    cur_acct = None
    for name in ("gateway.log", "gateway.log.1", "gateway.log.2"):
        path = POOL_DIR / name
        if not path.exists():
            continue
        try:
            glines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in glines:
            m = req_re.match(line)
            if m:
                cur_acct = m.group(2)
                continue
            om = ok_re.match(line)
            if not om:
                continue
            raw_acct, credit = om.group(2) or cur_acct, om.group(3)
            if not raw_acct:
                continue
            stamp_m = re.match(r"^\[(.*?)\]", line)
            if not stamp_m:
                continue
            # 网关日志时间戳是 UTC（Z），按 UTC+8 归日
            try:
                ts = datetime.strptime(stamp_m.group(1)[:19], "%Y-%m-%dT%H:%M:%S")
            except ValueError:
                continue
            if (ts + timedelta(hours=8)).date().isoformat() != today:
                continue
            slot(label_of(raw_acct))["spent"] += Decimal(credit)

    return {
        name: {"gained": money(v["checkin"] + v["extra"]), "spent": money(v["spent"])}
        for name, v in out.items()
    }


_MODEL_USAGE_CACHE: dict[tuple, dict] = {}


def _live_cooldown_signature() -> tuple:
    """ratelimit.json 的内容签名：实时限流冷却变化会改变限流矩阵，但不改网关日志。"""
    p = POOL_DIR / "ratelimit.json"
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (-1, -1)


def model_usage() -> dict:
    """带日志签名缓存的用量统计入口（网关日志数 MB，避免每次刷新重解析）。"""
    _key = (_gateway_log_signature(), _aliases_source_key(),
            _live_cooldown_signature(),
            datetime.now(TZ_CN).date().isoformat())
    with _STATS_CACHE_LOCK:
        hit = _MODEL_USAGE_CACHE.get(_key)
        if hit is not None:
            return hit
    result = _model_usage_uncached()
    with _STATS_CACHE_LOCK:
        if len(_MODEL_USAGE_CACHE) >= 4:
            _MODEL_USAGE_CACHE.clear()
        _MODEL_USAGE_CACHE[_key] = result
    return result


def _model_usage_uncached() -> dict:
    """按账号 + 模型统计网关日志里的用量与限流（429）。

    网关日志每行 `→ model=... account=...` 记请求，`← ... credit=N` 记成功消耗，
    失败行（如「失败 HTTP 429」）记限流。← 行不带 account，按「最近的 →」
    配对归账号。返回 deepseek 分账号统计 + 全局按模型汇总。
    """
    import re
    from datetime import datetime as _dt, timedelta

    stats: dict[str, dict] = {}
    model_totals: dict[str, dict] = {}
    cur_model = cur_acct = None

    def slot(key: str) -> dict:
        if key not in stats:
            stats[key] = {
                "req": 0, "ok": 0, "credit": 0.0, "rate429": 0,
                "last429": "", "lastUse": "", "models": set(),
            }
        return stats[key]

    def mslot(name: str) -> dict:
        if name not in model_totals:
            model_totals[name] = {"req": 0, "ok": 0, "credit": 0.0, "rate429": 0}
        return model_totals[name]

    # Decimal 累加器（键与 stats/model_totals 相同），输出时再 money() 转 float
    from decimal import Decimal
    _credit_acc: dict[str, Decimal] = {}

    req_re = re.compile(r"^\[(.*?)\] → (?:流式|非流式) model=(\S+) account=(\S+)")
    # ← 行现带 account=...（并发下不再靠「最近的 →」猜账号）；旧日志无此字段，回退 cur_acct
    ok_re = re.compile(r"^\[(.*?)\] ← (\S+?)(?:\s+account=(\S+?))?\s+in=.*?credit=([0-9.]+)")
    for name in ("gateway.log", "gateway.log.1", "gateway.log.2"):
        path = POOL_DIR / name
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in lines:
            m = req_re.match(line)
            if m:
                cur_model, cur_acct = m.group(2), m.group(3)
                if "deepseek" in cur_model:
                    s = slot(cur_acct)
                    s["req"] += 1
                    s["lastUse"] = m.group(1)[:19]
                    s["models"].add(cur_model)
                mm = mslot(cur_model)
                mm["req"] += 1
                continue
            # 两类 429 都要计：直接的「失败 HTTP 429」和换号重试的「限流(429)，换 X 重试」。
            # 后者不带模型名，归到最近一次 → 请求记录的 cur_model。
            is_429 = (cur_model and cur_acct and "失败 HTTP 429" in line) or \
                     (cur_model and SWITCH_429_RE.match(line))
            if is_429:
                if "deepseek" in cur_model:
                    s = slot(cur_acct)
                    s["rate429"] += 1
                    stamp = re.match(r"^\[(.*?)\]", line)
                    if stamp:
                        s["last429"] = stamp.group(1)[:19]
                mslot(cur_model)["rate429"] += 1
                continue
            m = ok_re.match(line)
            if m and cur_model:
                credit = Decimal(m.group(4))
                row_acct = m.group(3) or cur_acct
                mm = mslot(m.group(2))
                mm["ok"] += 1
                _credit_acc[f"model|{m.group(2)}"] = _credit_acc.get(
                    f"model|{m.group(2)}", Decimal(0)) + credit
                if "deepseek" in cur_model and row_acct:
                    s = slot(row_acct)
                    s["ok"] += 1
                    _credit_acc[f"acct|{row_acct}"] = _credit_acc.get(
                        f"acct|{row_acct}", Decimal(0)) + credit

    # uin -> 昵称：池文件给 uid↔uin，签到快照给 uid→中文名（主号/新号/三号）
    # 池文件里的 nickname 是加密信封解不开，所以用签到快照的名字
    names: dict[str, str] = {}
    uid_to_name: dict[str, str] = {}
    snap = ACCOUNTS_FILE
    if snap.exists():
        try:
            sd = json.loads(snap.read_text(encoding="utf-8-sig"))
            for a in sd.get("accounts") or []:
                if a.get("uid") and a.get("name"):
                    uid_to_name[str(a["uid"])] = str(a["name"])
        except (OSError, ValueError):
            pass
    for path in POOL_FILES_DIR.glob("pool-*.info"):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        acct = data.get("account") or {}
        uid, uin = str(acct.get("uid") or ""), str(acct.get("uin") or "")
        if uin:
            names[uin] = uid_to_name.get(uid, "") or uin

    # 限流状态优先读网关实时写的 data/ratelimit.json（含上游报文里的真实重置时间）：
    #   accounts：账号级冷却（兼容旧网关）
    #   models：账号×模型级冷却，键 `uin|模型`，每个组合独立重置时间
    live: dict[str, dict] = {}
    live_models: dict[str, dict] = {}
    rl_file = POOL_DIR / "ratelimit.json"
    if rl_file.exists():
        try:
            rd = json.loads(rl_file.read_text(encoding="utf-8-sig"))
            live = rd.get("accounts") or {}
            live_models = rd.get("models") or {}
        except (OSError, ValueError):
            pass

    # 网关的 429 冷却时长(毫秒)从它的 config.json 读，兜底估算用
    cooldown_s = 60.0
    gw_cfg = ROOT / "config" / "workbuddy-gateway.json"
    if gw_cfg.exists():
        try:
            cooldown_s = int(json.loads(gw_cfg.read_text(encoding="utf-8-sig")).get("rateLimitCooldownMs") or 60_000) / 1000
        except (OSError, ValueError):
            pass

    now_local = _dt.now()
    deepseek = []
    for acct, s in sorted(stats.items(), key=lambda x: -x[1]["req"]):
        # last429 记的是 UTC，转成 UTC+8 展示，和面板其它时间一致
        last429 = s["last429"]
        recovery = ""
        cooling = False
        if last429:
            try:
                last429 = (_dt.strptime(last429, "%Y-%m-%dT%H:%M:%S") + timedelta(hours=8)).strftime("%m-%d %H:%M:%S")
            except ValueError:
                pass
        lv = live.get(acct)
        if lv and int(lv.get("until") or 0) / 1000 > _dt.now().timestamp():
            cooling = True
            recovery = str(lv.get("local") or "")
            recovery = recovery[5:] if len(recovery) >= 16 else recovery  # 去掉年份，留 MM-DD HH:MM
        elif last429:
            try:
                dt = _dt.strptime(last429, "%m-%d %H:%M:%S")
                est = dt.replace(year=now_local.year) + timedelta(seconds=cooldown_s)
                if est > now_local:
                    cooling = True
                    recovery = est.strftime("%H:%M:%S")
            except ValueError:
                pass
        deepseek.append({
            "account": acct,
            "name": names.get(acct, "") or acct,  # deepseek 列表口径保持原样（按 uin）
            "req": s["req"],
            "ok": s["ok"],
            "credit": money(_credit_acc.get(f"acct|{acct}", Decimal(0))),
            "rate429": s["rate429"],
            "last429": last429,
            "cooling": cooling,
            "recovery": recovery,
            "lastUse": s["lastUse"][:19],
            "models": sorted(s["models"]),
        })

    totals = {
        name: {**v, "credit": money(_credit_acc.get(f"model|{name}", Decimal(0)))}
        for name, v in sorted(model_totals.items(), key=lambda x: -x[1]["req"])
    }

    # 按「真实下游模型」汇总限流状态，供面板展示指定模型的限流。
    # 网关日志里可能记别名（如 claude-haiku-2），按 config 的 models.map 归一。
    model_map: dict[str, str] = {}
    gw_cfg = ROOT / "config" / "workbuddy-gateway.json"
    if gw_cfg.exists():
        try:
            model_map = {
                str(k): str(v)
                for k, v in (json.loads(gw_cfg.read_text(encoding="utf-8-sig"))
                            .get("models", {}).get("map", {})).items()
            }
        except (OSError, ValueError):
            pass

    def real_model(name: str) -> str:
        return model_map.get(name, name)

    # 每个模型：累计 429 / 最近 429（UTC+8）/ 最近成功；限流中与否看实时账号冷却。
    # 账号限流是全账号池共用，该模型正在使用的账号若冷却中则视为受限。
    focus: dict[str, dict] = {}

    def fslot(name: str) -> dict:
        if name not in focus:
            focus[name] = {"rate429": 0, "last429": "", "lastUse": "", "name": name}
        return focus[name]

    req2_re = re.compile(r"^\[(.*?)\] → (?:流式|非流式) model=(\S+) account=(\S+)")
    ok2_re = re.compile(r"^\[(.*?)\] ← (\S+)")
    fail429_re = FAIL_429_RE
    for name in ("gateway.log", "gateway.log.1", "gateway.log.2"):
        path = POOL_DIR / name
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        cur = None
        for line in lines:
            m = req2_re.match(line)
            if m:
                cur = real_model(m.group(2))
                fs = fslot(cur)
                fs["lastUse"] = m.group(1)[:19]
                continue
            m = fail429_re.match(line)
            if m:
                model = real_model(m.group(2))
                fs = fslot(model)
                fs["rate429"] += 1
                fs["last429"] = m.group(1)[:19]
                continue
            # 换号重试的 429 不带模型名，归到最近一次 → 记录的模型。
            sm = SWITCH_429_RE.match(line)
            if sm and cur:
                fs = fslot(cur)
                fs["rate429"] += 1
                fs["last429"] = sm.group(1)[:19]
                continue
            m = ok2_re.match(line)
            if m:
                model = real_model(m.group(2))
                fslot(cur or model)["lastUse"] = m.group(1)[:19]

    def fmt_429(stamp: str) -> str:
        if not stamp:
            return ""
        try:
            return (_dt.strptime(stamp, "%Y-%m-%dT%H:%M:%S") + timedelta(hours=8)).strftime("%m-%d %H:%M:%S")
        except ValueError:
            return stamp[:19]

    # 当前正在冷却的账号（uin 或 uid）集合 + 最早恢复时间，作为限流中判据
    cooling_accounts: dict[str, int] = {}
    for key, lv in live.items():
        until = int(lv.get("until") or 0)
        if until / 1000 > _dt.now().timestamp():
            cooling_accounts[str(key)] = until

    def account_used_for(model: str) -> set[str]:
        # 取该模型最近 20 次请求用到的账号：代表「当前」由谁承载，
        # 避免把几天前用过、现在已换走的账号也算成正在受限。
        recent: list[str] = []
        p = re.compile(r"^\[(.*?)\] → (?:流式|非流式) model=(\S+) account=(\S+)")
        for name in ("gateway.log", "gateway.log.1", "gateway.log.2"):
            path = POOL_DIR / name
            if not path.exists():
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for line in lines:
                m = p.match(line)
                if m and real_model(m.group(2)) == model:
                    recent.append(m.group(3))
        return set(recent[-20:])

    # 账号×模型限流矩阵：上游 429 是「账号+模型」级，同一账号不同模型状态不同。
    # 权威来源是网关写的 ratelimit.json models 字段（含每个组合的真实重置时间）。
    watching = ("hy4flash-free", "deepseek-v4.1-flash")
    # uin -> 昵称：池文件给 uid↔uin，签到快照给 uid→名字（主号/新号/三号/四号）
    signin_names_map = signin_names()
    uin_names: dict[str, str] = {}
    # 所有账号（来自 ratelimit.json 的 models/accounts 键 + 池文件），按 uin 排序。
    # 设备授权登录的新号可能没有 uin（上游 account 接口不返回），此时用 uid
    # 兜底，否则这些号在限流矩阵里完全消失——面板看起来像没纳管。
    accounts: set[str] = set()
    acct_uid: dict[str, str] = {}   # uin/uid 展示键 -> 完整 uid
    # 反代暂停的账号不展示在限流矩阵：它们不承载请求，限流状态无意义。
    # 用 uid 前缀 / uin 匹配，口径与网关选号 is_account_paused 一致。
    paused_keys: set[str] = set()
    try:
        from . import workbuddy_native as _wn
        _cfg = json.loads(_wn.GW_CONFIG.read_text(encoding="utf-8-sig"))
        for raw in (_cfg.get("pausedAccounts") or []):
            if isinstance(raw, str) and raw.strip():
                paused_keys.add(raw.strip().lower())
    except Exception:
        pass

    def is_paused_account(acct: str, uid: str = "") -> bool:
        vals = (acct, uid, uid[:8])
        return any(v and str(v).lower() in paused_keys for v in vals)

    for key in live_models:
        accounts.add(key.split("|", 1)[0])
    for key in cooling_accounts:
        accounts.add(key)
    for path in POOL_FILES_DIR.glob("pool-*.info"):
        try:
            acct = (json.loads(path.read_text(encoding="utf-8-sig")).get("account") or {})
            uid = str(acct.get("uid") or "")
            uin = str(acct.get("uin") or "") or uid  # uid 兜底
            if not uin:
                continue
            accounts.add(uin)
            acct_uid[uin] = uid
            acct_uid.setdefault(uid, uid)
            if uid and uid in signin_names_map:
                uin_names[uin] = signin_names_map[uid]
            elif uin == uid and isinstance(acct.get("nickname"), str):
                uin_names[uin] = acct["nickname"]
        except Exception:
            pass

    # 面板账号卡片上设的备注（data/aliases.json）优先于签到快照昵称，
    # 让限流矩阵显示的名字和账号卡片一致。key 形如 workbuddy:<uid> 或纯 uid。
    user_aliases: dict[str, str] = {}
    try:
        from .adapter import DATA_DIR as _DATA_DIR
        _ap = _DATA_DIR / "aliases.json"
        if _ap.exists():
            _ad = json.loads(_ap.read_text(encoding="utf-8-sig"))
            if isinstance(_ad, dict):
                user_aliases = {str(k): str(v) for k, v in _ad.items()
                                if isinstance(v, str) and v.strip()}
    except Exception:
        user_aliases = {}

    def display_name(acct: str) -> str:
        """账号展示名：用户备注 > 签到/池昵称 > 原始 account 值。"""
        uid = acct_uid.get(acct, "")
        for k in (f"workbuddy:{uid}" if uid else "", uid, acct):
            if k and user_aliases.get(k):
                return user_aliases[k]
        return uin_names.get(acct, "") or acct

    # 账号级冷却同样会让该账号在这个模型上不可用：401 失效是账号级的，
    # 429 也可能只写了 accounts 段（chat_sync 与换号循环各有一条写路径）。
    # 面板若只读 models 段，这些账号会被错误显示成「正常」，与网关实际不符。
    # write() 用 uin 作键，uin 冲突时改用 uid，所以两种键都要能查到。
    acct_cooldown: dict[str, dict] = {}
    for k, v in live.items():
        if not isinstance(v, dict):
            continue
        acct_cooldown[str(k)] = v
        if v.get("uid"):
            acct_cooldown.setdefault(str(v["uid"]), v)

    now_ts = _dt.now().timestamp()
    model_status = []
    # 限流矩阵覆盖所有出现过的模型：日志里有 429/请求统计的模型 + 网关实时冷却里的
    # 模型 + 原有 watching。原来只写死两个模型，kimi/glm 等的限流在面板上完全看不到。
    watched_models = sorted(set(watching)
                            | set(totals)
                            | {str(k).split("|", 1)[-1] for k in live_models})
    for model in watched_models:
        fs = fslot(model)
        cells = []
        for acct in sorted(accounts):
            # 暂停反代的账号不展示限流状态（不承载请求，状态无意义）
            if is_paused_account(acct, acct_uid.get(acct, "")):
                continue
            key = f"{acct}|{model}"
            lv = live_models.get(key)
            mod_until = int(lv.get("until") or 0) if lv else 0
            av = acct_cooldown.get(acct) or {}
            acct_until = int(av.get("until") or 0)
            # 两个维度都在冷却时取更晚的那个，并用它对应的展示时间
            active = []
            if mod_until / 1000 > now_ts:
                active.append(("model", mod_until, str(lv.get("local") or "")))
            if acct_until / 1000 > now_ts:
                active.append(("account", acct_until, str(av.get("local") or "")))
            label = display_name(acct)
            if active:
                reason, _until, local = max(active, key=lambda x: x[1])
                # ratelimit.json 的 local 字段已是 UTC+8 展示串，直接用，避免二次 +8h
                cells.append({
                    "account": acct,
                    "name": label,
                    "state": "limited",
                    "recovery": local,
                    "reason": reason,
                })
            else:
                cells.append({"account": acct, "name": label, "state": "ok",
                              "recovery": "", "reason": ""})
        limited = [c["account"] for c in cells if c["state"] == "limited"]
        overall = "limited" if limited else ("warn" if fs["rate429"] else "ok")
        model_status.append({
            "model": model,
            "state": overall,
            "cells": cells,
            "limitedAccounts": limited,
            "rate429": fs["rate429"],
            "last429": fmt_429(fs["last429"]),
            "lastUse": fmt_429(fs["lastUse"]),
        })

    return {
        "deepseek": deepseek,
        "models": totals,
        "modelStatus": model_status,
        "note": "429 为账号×模型级；限流中 = 网关实时上报的组合冷却(上游重置时间)；累计 429 读网关日志",
    }
