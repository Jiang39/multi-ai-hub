#!/usr/bin/env python3
"""WorkBuddy 统一入口：签到 / 网关 / 面板。

用法：
    python hub.py status              # 查看 WorkBuddy 接入状态
    python hub.py checkin             # 跑签到，结果写 data/signin.jsonl
    python hub.py serve --port 8798   # 本地面板
    python hub.py gateway --port 8899 # OpenAI 兼容反代网关 /v1/chat/completions
    python hub.py selftest            # 框架自检（联网冒烟，确认登录态与协议就绪）

设计：只依赖标准库，走 WorkBuddy 原生协议；不伪造额度或签到成功。
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def netstat_listening_pid(port: int) -> str:
    """从 netstat 找本机端口的监听 PID。中文 Windows 输出是 GBK，必须显式指定编码。"""
    import subprocess
    try:
        txt = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"], capture_output=True,
            text=True, encoding="gbk", errors="replace", timeout=5,
        ).stdout
    except Exception:
        return ""
    for line in txt.splitlines():
        if f"127.0.0.1:{port}" in line and "LISTENING" in line.upper():
            return line.split()[-1]
    return ""

from core.adapter import load_registry, read_json  # noqa: E402
from core.service import HubService, LIMITS_FILE, STATUS_FILE  # noqa: E402

# 模型别名映射，Claude Desktop 等客户端无需改 model 配置
WB_GATEWAY_CONFIG = ROOT / "config" / "workbuddy-gateway.json"


def workbuddy_model_map() -> dict[str, str]:
    """读 WorkBuddy config.json 的 models.map：claude-sonnet -> deepseek-v4.1-flash 等。"""
    cfg = read_json(WB_GATEWAY_CONFIG, {})
    return {str(k): str(v) for k, v in ((cfg.get("models") or {}).get("map") or {}).items()}


# 统一模型别名：客户端只显示这些名字，后台映射到 WorkBuddy 上游模型。
# 本项目只保留 WorkBuddy 一条渠道。
ALIAS_ROUTES: dict[str, tuple[tuple[str, str], ...]] = {
    "deepseek-v4.1-flash": (("workbuddy", "deepseek-v4.1-flash"),),
    "glm-5.4": (("workbuddy", "glm-5.4"),),
    "kimi-k3.1-pro": (("workbuddy", "kimi-k3-1"),),
    "hy4flash-free": (("workbuddy", "hy4flash-free"),),
    # 国际版免费 deepseek（x0.00 / V4.1-Flash-1214）；名字原样透传给原生层，
    # 由 core.workbuddy_native 识别并强制 realm='intl' 选国际号。
    "deepseek-intl": (("workbuddy", "deepseek-intl"),),
}

# Claude 系别名 → 统一别名（保留现有客户端配置，不改 base_url 就想切自动路由时）
CLAUDE_TO_ALIAS = {
    # 桌面端 inferenceModels 的 name 必须是一一对应的 claude-* 格式：
    # opus/sonnet/fable 三个名字分别映射到 kimi/glm/ds，供三模型 skill 使用。
    "claude-opus-1":   "kimi-k3.1-pro",
    "claude-sonnet-1": "glm-5.4",
    "claude-fable-1":  "deepseek-v4.1-flash",
    "claude-haiku-2":  "hy4flash-free",
    "claude-mythos-1": "kimi-k3.1-pro",
}


def normalize_alias(model: str) -> str:
    """Claude 系假名 → 统一别名；已是别名或平台/模型则原样返回。"""
    return CLAUDE_TO_ALIAS.get(model, model)


def alias_routes(model: str) -> list[tuple[str, str]]:
    """返回该模型可自动代理的 (平台, 上游模型) 列表。"""
    alias = normalize_alias(model)
    return list(ALIAS_ROUTES.get(alias, ()))


# Anthropic 原生：8899 的 /v1/messages 由 core/workbuddy_native.py 直接调用
# WorkBuddy 上游（6 号池 / sticky 缓存 / 账号×模型冷却 / token 刷新），不依赖 8789。
ANTHROPIC_PATHS = ("/v1/messages", "/v1/messages/count_tokens")


def anthropic_message_to_sse(message: dict[str, Any]) -> list[str]:
    """把聚合 Anthropic message 包装成合法 SSE（非流式平台承接流式客户端）。

    事件序列经严格解析验证：message_start → [content_* per block] → message_delta → message_stop。
    tool_use 块在 start 时 input={}，参数通过 input_json_delta 增量送出。
    """
    import core.workbuddy_native as wn
    # 入参可能是聚合 OpenAI chat.completion，先统一转成 Anthropic message。
    if not (message.get("type") == "message" and isinstance(message.get("content"), list)):
        message = _openai_to_anthropic(message, str(message.get("model") or ""))
    if message.get("type") == "error":
        # 修不好的工具参数：发 error 事件，绝不发成功 message_stop。
        err = message.get("error") or {}
        return [wn.format_sse("error", {"type": "error", "error": {
            "type": err.get("type") or "api_error",
            "message": str(err.get("message") or "tool error")[:300]}})]
    header = {k: v for k, v in message.items() if k != "content"}
    header["content"] = []
    events: list[tuple[str, dict[str, Any]]] = [
        ("message_start", {"type": "message_start", "message": header}),
    ]
    for i, block in enumerate(message.get("content") or []):
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        cb = dict(block)
        if btype == "text":
            cb["text"] = ""
        elif btype == "thinking":
            cb["thinking"] = ""
        elif btype == "tool_use":
            cb["input"] = {}
        events.append(("content_block_start", {"type": "content_block_start",
                                               "index": i, "content_block": cb}))
        if btype == "text" and block.get("text"):
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                                                   "delta": {"type": "text_delta", "text": block["text"]}}))
        elif btype == "thinking" and block.get("thinking"):
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                                                   "delta": {"type": "thinking_delta",
                                                             "thinking": block["thinking"]}}))
        elif btype == "tool_use" and block.get("input"):
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                                                   "delta": {"type": "input_json_delta",
                                                             "partial_json": json.dumps(block["input"], ensure_ascii=False)}}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": i}))
    events.append(("message_delta", {"type": "message_delta",
                                     "delta": {"stop_reason": message.get("stop_reason") or "end_turn",
                                               "stop_sequence": None},
                                     "usage": message.get("usage") or {}}))
    events.append(("message_stop", {"type": "message_stop"}))
    return [wn.format_sse(ev, data) for ev, data in events]


def _anthropic_to_openai_messages(req: dict[str, Any]) -> list[dict[str, Any]]:
    """Anthropic messages/system → OpenAI messages（新平台适配器用）。"""
    msgs: list[dict[str, Any]] = []
    sys_text = req.get("system")
    if isinstance(sys_text, list):
        sys_text = "\n".join(b.get("text", "") for b in sys_text
                             if isinstance(b, dict) and b.get("type") == "text")
    if isinstance(sys_text, str) and sys_text.strip():
        msgs.append({"role": "system", "content": sys_text})
    for m in req.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role, content = m.get("role"), m.get("content")
        if isinstance(content, list):
            # tool_result / text / image 混排：尽量保留成 OpenAI 结构
            texts: list[str] = []
            parts: list[dict[str, Any]] = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    texts.append(str(b.get("text") or ""))
                elif b.get("type") == "tool_result":
                    msgs.append({"role": "tool", "tool_call_id": b.get("tool_use_id", ""),
                                 "content": str(b.get("content") or "")})
                elif b.get("type") == "image":
                    src = b.get("source") or {}
                    if src.get("type") == "base64":
                        parts.append({"type": "image_url", "image_url": {
                            "url": f"data:{src.get('media_type','image/png')};base64,{src.get('data','')}"}})
            if parts:
                msgs.append({"role": role, "content": parts})
            elif texts:
                msgs.append({"role": role, "content": "\n".join(texts)})
        else:
            msgs.append({"role": role, "content": content if isinstance(content, str) else json.dumps(content or {})})
    return msgs


def _repair_tool_json(raw: str) -> dict[str, Any] | None:
    """修复流式截断的 tool arguments JSON；修不好返回 None。"""
    raw = (raw or "").strip() or "{}"
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else None
    except ValueError:
        pass
    # 只允许结构性截断（末尾缺 } 或逗号），不能是字符串中间被截断：
    # 统计未转义引号数，奇数说明截在字符串内，补全会得到错误的短字符串。
    in_string = False
    escaped = False
    for ch in raw:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
    if in_string:
        return None
    for fix in (raw + "}", raw.rstrip(",") + "}"):
        try:
            d = json.loads(fix)
            if isinstance(d, dict):
                return d
        except ValueError:
            continue
    return None


def _openai_to_anthropic(result: dict[str, Any], model: str) -> dict[str, Any]:
    """OpenAI chat.completion dict → Anthropic message dict。"""
    if "error" in result:
        err = result["error"] or {}
        return {"type": "error", "error": {"type": "api_error",
                "message": str(err.get("message") or err)[:300]}}
    choices = result.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices and isinstance(choices[0], dict) else {}
    content = msg.get("content") or ""
    blocks: list[dict[str, Any]] = []
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        # 推理内容单独成 thinking block，绝不混入 text（避免英文思考被当成回答）。
        # 不伪造 signature：网关无法生成 Anthropic 签名，空签名会让严格客户端拒绝消息。
        blocks.append({"type": "thinking", "thinking": reasoning})
    if content:
        blocks.append({"type": "text", "text": str(content)})
    for tc in msg.get("tool_calls") or []:
        fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
        args = _repair_tool_json(fn.get("arguments") or "{}")
        if args is None:
            # 修不好绝不发空参数的成功 tool_use，发 error 让客户端感知。
            return {"type": "error", "error": {"type": "api_error",
                    "message": f"工具参数 JSON 截断且无法修复: {fn.get('name') or ''}"}}
        blocks.append({"type": "tool_use", "id": tc.get("id") or "",
                       "name": fn.get("name") or "", "input": args})
    u = result.get("usage") or {}
    stop = (choices[0].get("finish_reason") if choices else None) or "end_turn"
    usage_out: dict[str, Any] = {
        "input_tokens": u.get("prompt_tokens") or 0,
        "output_tokens": u.get("completion_tokens") or 0,
    }
    details = u.get("prompt_tokens_details") or {}
    if isinstance(details, dict) and details.get("cached_tokens"):
        usage_out["cache_read_input_tokens"] = details["cached_tokens"]
    return {
        "id": "msg_" + uuid.uuid4().hex[:24], "type": "message", "role": "assistant",
        "model": model, "content": blocks,
        "stop_reason": {"length": "max_tokens", "tool_calls": "tool_use"}.get(stop, "end_turn"),
        "stop_sequence": None,
        "usage": usage_out,
    }


def _has_answer_content(message: dict[str, Any]) -> bool:
    """是否有可呈现的内容：正文、工具调用或推理思考块。

    纯思考回复（reasoning-only）对思考模型是合法结果，客户端能显示 thinking block，
    不应判为空内容而触发 fallback/400。
    """
    return any(isinstance(b, dict) and b.get("type") in ("text", "tool_use", "thinking")
               for b in (message.get("content") or []))


def _dispatch_platform_model(svc: HubService, model: str, req: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """本项目只保留 WorkBuddy；其它平台前缀直接明确拒绝。"""
    platform, _, _ = model.partition("/")
    if not platform or platform == "workbuddy":
        return False, {}
    return True, {"type": "error", "error": {"type": "invalid_request",
                  "message": f"平台 {platform} 不存在（本项目仅支持 WorkBuddy）"}}



def openai_error_status(result: Any) -> int:
    """OpenAI 端点错误 → HTTP 状态码。

    限流/账号受限回 429（客户端据此退避），服务不可用/空响应回 503，
    上游或网络错误回 502；只有明确的参数/认证错误才回 400。
    全部压成 400 会让客户端无限重试坏请求、且丢失退避信号。
    """
    if not isinstance(result, dict) or "error" not in result:
        return 200
    err = result.get("error") or {}
    if not isinstance(err, dict):
        return 400
    etype = str(err.get("type") or "")
    declared = err.get("status")
    if etype in ("rate_limit_error", "overloaded_error") or declared == 429:
        return 429
    if etype in ("all_routes_unavailable", "empty_response"):
        return 503
    if etype in ("upstream_error", "api_error"):
        return 502
    if isinstance(declared, int) and not isinstance(declared, bool) and 400 <= declared < 600:
        return declared
    return 400


def utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def build_service() -> HubService:
    return HubService(load_registry())


def cmd_status(svc: HubService, service: bool = False) -> None:
    data = svc.status()
    print(f"平台状态  {data['at']}")
    for p in data["platforms"]:
        flag = "OK" if p["ok"] else "待补"
        print(f"  [{flag:4s}] {p['displayName']} ({p['platform']}): {p['message']}")
        print(f"           声明模型: {', '.join(p['declaredModels'][:6])}" +
              (" ..." if len(p["declaredModels"]) > 6 else ""))
    if service:
        print("\n服务状态")
        for name, port, probe in (("面板", 8798, "/api/status"),
                                   ("网关", 8899, "/v1/models")):
            info = probe_service(port, probe)
            if info["alive"]:
                print(f"  [RUN ] {name}  127.0.0.1:{port}  PID {info['pid']}  HTTP {info['http']}")
            else:
                print(f"  [STOP] {name}  127.0.0.1:{port}  {info['reason']}")


def probe_service(port: int, probe_path: str) -> dict[str, Any]:
    """只读探测本地服务：端口是否有人监听 + HTTP 探针响应。"""
    import socket
    from urllib.request import urlopen

    out: dict[str, Any] = {"alive": False, "pid": "", "http": "", "reason": ""}
    # 端口监听检测（尝试连接本地端口）
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
        listening = True
    except OSError:
        listening = False
    if not listening:
        out["reason"] = "端口未监听"
        return out
    # 尝试拿 PID（Windows 用 netstat，失败不影响探测）
    out["pid"] = netstat_listening_pid(port)
    try:
        with urlopen(f"http://127.0.0.1:{port}{probe_path}", timeout=3) as res:
            out["http"] = res.status
            out["alive"] = 200 <= res.status < 400
    except Exception as e:
        out["reason"] = f"端口通但探测失败：{str(e)[:60]}"
    return out


def cmd_probe(svc: HubService, platform: str | None = None) -> int:
    """主动探测各平台协议是否仍可用（max_tokens=1，消耗极小）。

    验证三件事：登录态可读、签名/请求头仍被接受、模型 key 仍有效。
    返回 0=全部通过，1=有平台失败（可用于计划任务告警）。
    """
    status = svc.status()
    logged = {p["platform"] for p in status["platforms"] if p["ok"]}
    targets = [platform] if platform else sorted(logged)
    if not targets:
        print("没有已登录的平台可探测")
        return 0
    failures: list[str] = []
    for pid in targets:
        adapter = svc.adapters.get(pid)
        if not adapter:
            print(f"  [FAIL] {pid}: 未知平台")
            failures.append(pid)
            continue
        if pid not in logged and platform is None:
            print(f"  [SKIP] {pid}: 未登录")
            continue
        # 用第一个声明模型做极小探测（本项目只有 WorkBuddy）
        model = adapter.declared_models[0] if adapter.declared_models else "deepseek-v4.1-flash"
        try:
            r = svc.chat(pid, model, {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 1})
            choices = r.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices and isinstance(choices[0], dict) else {}
            ok = "error" not in r and bool(msg.get("content") or msg.get("tool_calls"))
            detail = "OK" if ok else str(r.get("error", {}).get("message", "内容为空"))[:80]
        except Exception as e:
            ok, detail = False, str(e)[:80]
        print(f"  [{'PASS' if ok else 'FAIL'}] {pid:14s} model={model:28s} {detail}")
        if not ok:
            failures.append(pid)
    print(f"\n探测结果：{'全部通过' if not failures else '失败 ' + ', '.join(failures)}")
    return 0 if not failures else 1


def cmd_sync(svc: HubService) -> None:
    """扫描并纳管 WorkBuddy 账号：写网关池 + bind 签到快照。"""
    from core.sync import sync_all, sync_client_session
    # 先纳管已发现账号，再把客户端当前登录的新令牌同步到网关池+快照。
    # 顺序很重要：sync_all 会用旧快照写池，若放在后面会覆盖刚同步的新令牌。
    report = sync_all(svc)
    session = sync_client_session()
    for item in session.get("synced", []):
        print(f"  [会话同步] {item}")
    wb = report.get("workbuddy", {})
    print(f"WorkBuddy：发现 {wb.get('found', 0)} 个账号，网关池写入 {len(wb.get('pool_written', []))} 个")
    for item in wb.get("bind_added", []):
        if item.get("error"):
            print(f"  [跳过] {item['name']} ({item['uid']})：{item['error']}")
        else:
            print(f"  [新增签到] {item['name']} ({item['uid']})")
    skipped = wb.get("bind_skipped", [])
    if skipped:
        print(f"  已纳管 {len(skipped)} 个：{', '.join(skipped)}")


def cmd_session_sync() -> int:
    """把客户端当前登录态的新令牌同步到网关池 + 签到快照。"""
    from core.sync import sync_client_session
    report = sync_client_session()
    for item in report.get("synced", []):
        print(f"  [已同步] {item}")
    for item in report.get("skipped", []):
        print(f"  [跳过] {item}")
    for item in report.get("errors", []):
        print(f"  [错误] {item}")
    if not report.get("synced"):
        print("  无变更")
    return 1 if report.get("errors") else 0


def cmd_checkin(svc: HubService, platform: str | None) -> None:
    results = svc.run_checkin(platform)
    if not results:
        print("没有可签到的账号（协议待补或平台未登录）")
        return
    for r in results:
        print(f"[{r['status']:12s}] {r['platform']}/{r['label']} +{r['gained']:.2f} {r['message']}")


def cmd_config_check() -> int:
    """校验所有配置/状态文件的 JSON 结构与关键字段，明确指出错误。"""
    errors: list[str] = []
    required = [ROOT / "config" / "workbuddy-gateway.json"]
    jsons = required + [ROOT / "config" / "auto-route.json",
                        ROOT / "data" / "aliases.json",
                        ROOT / "data" / "limits.json"]
    for p in jsons:
        if not p.exists():
            if p in required:
                errors.append(f"{p.name}: 缺少必需配置（请从 *.example.json 复制并填写）")
            continue
        try:
            json.loads(p.read_text(encoding="utf-8-sig"))
        except ValueError as e:
            errors.append(f"{p.name}: JSON 损坏 {e}")
    # auto-route 平台名校验（直接从磁盘读，不依赖进程当前热加载状态）
    known = {"workbuddy"}
    ar_cfg = ROOT / "config" / "auto-route.json"
    if ar_cfg.exists():
        try:
            cfg = json.loads(ar_cfg.read_text(encoding="utf-8-sig"))
        except ValueError:
            cfg = {}
        if isinstance(cfg, dict):
            for field in ("toolCapable", "plainCapable"):
                caps = cfg.get(field)
                if caps is not None and not isinstance(caps, list):
                    errors.append(f"auto-route.json {field}: 必须是数组")
                    continue
                for x in caps or []:
                    if str(x) not in known:
                        errors.append(f"auto-route.json {field}: 未知平台 {x}")
    # 必需配置关键字段校验（JSON 能解析但字段缺失时网关仍无法工作）
    wb_cfg = ROOT / "config" / "workbuddy-gateway.json"
    if wb_cfg.exists():
        try:
            wd = json.loads(wb_cfg.read_text(encoding="utf-8-sig"))
        except ValueError:
            wd = None
        if isinstance(wd, dict):
            models_cfg = wd.get("models")
            mp = models_cfg.get("map") if isinstance(models_cfg, dict) else None
            if not isinstance(mp, dict) or not mp:
                errors.append("workbuddy-gateway.json models.map: 缺失或为空")
            up = wd.get("upstream")
            if not isinstance(up, dict) or not str(up.get("baseUrl") or "").strip():
                errors.append("workbuddy-gateway.json upstream.baseUrl: 缺失或为空")
            acct = wd.get("accounts")
            if not isinstance(acct, dict) or not acct.get("dirs"):
                errors.append("workbuddy-gateway.json accounts.dirs: 缺失或为空")
    # 模型映射校验
    for alias, routes in ALIAS_ROUTES.items():
        if not routes:
            errors.append(f"ALIAS_ROUTES[{alias}]: 空路由表")
        for pid, mid in routes:
            if not mid:
                errors.append(f"ALIAS_ROUTES[{alias}]: {pid} 模型名为空")
    if errors:
        print("配置检查失败：")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("配置检查通过：JSON 可解析，平台名/模型映射有效")
    return 0


def cmd_selftest(svc: HubService, offline: bool = False, as_json: bool = False) -> int:
    failures: list[str] = []
    results: list[dict[str, Any]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        if not as_json:
            print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        results.append({"name": name, "ok": bool(cond), "detail": detail})
        if not cond:
            failures.append(name)

    check("加载全部平台适配器", len(svc.adapters) >= 1, str(list(svc.adapters)))
    status = svc.status()
    check("status.json 可写入", STATUS_FILE.exists())
    logged = [p for p in status["platforms"] if p["ok"]]
    check("至少一家平台已登录", len(logged) >= 1,
          ", ".join(f"{p['platform']}={'OK' if p['ok'] else 'NO'}" for p in status["platforms"]))
    check("各家声明 deepseek/glm", all(
        any("deepseek" in m.lower() for m in p["declaredModels"])
        and any("glm" in m.lower() for m in p["declaredModels"])
        for p in status["platforms"]
    ))
    check("各家均声明 kimi", all(
        any("kimi" in m.lower() for m in p["declaredModels"])
        for p in status["platforms"]
    ))
    limits = svc.refresh_limits()
    check("limits.json 可写入", LIMITS_FILE.exists() and isinstance(limits["limits"], list),
          f"共 {len(limits['limits'])} 条（含 WorkBuddy 网关限流）")
    accts = svc.accounts()
    check("发现平台账号（数量因本机登录情况而异）", len(accts) >= 1,
          f"共 {len(accts)} 个：" + ", ".join(a.key for a in accts[:12]))
    # chat 冒烟：联网验证网关链路（会消耗极少额度）；--offline 可跳过。
    # 只对实际已登录的平台做冒烟，且必须拿到真实内容才算 PASS（避免 error 假阳性）。
    skipped: list[str] = []
    if offline:
        skipped.append("网关 chat 冒烟（--offline，不联网、不消耗额度）")
        if not as_json:
            print(f"  [SKIP] {skipped[-1]}")
    else:
        if not any(p["platform"] == "workbuddy" and p["ok"] for p in status["platforms"]):
            skipped.append("网关 chat 冒烟（WorkBuddy 未登录）")
            if not as_json:
                print(f"  [SKIP] {skipped[-1]}")
        else:
            smoke_platform = "workbuddy"
            model = "claude-sonnet-1"
            chat = svc.chat(smoke_platform, model,
                            {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 8})
            choices = chat.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices and isinstance(choices[0], dict) else {}
            has_content = bool(msg.get("content") or msg.get("tool_calls"))
            check(f"网关 chat 返回真实内容（{smoke_platform}）", has_content,
                  "OK" if has_content else str(chat.get("error", {}).get("message", "内容为空"))[:80])
    # 治理层：冷却标记能落盘且 preflight 能识别（不实际发请求）
    from core.governance import Governance
    g = Governance()
    g.mark_model("__selftest__", "u1", "m1", ms=60_000)
    check("模型冷却 preflight 生效", bool(g.wait_reason("__selftest__", "u1", "m1")),
          g.wait_reason("__selftest__", "u1", "m1"))
    g.clear("__selftest__", "u1", "m1")
    check("冷却清除后恢复", not g.wait_reason("__selftest__", "u1", "m1"))
    import core.workbuddy_native as wn
    wn.POOL._scan(force=True)
    check("8899 Anthropic 原生网关可用", len(wn.POOL.credentials) >= 1 and WB_GATEWAY_CONFIG.exists(),
          f"原生协议层加载 {len(wn.POOL.credentials)} 个 WorkBuddy 账号")
    # sync 纳管：只验证扫描能发现全部 WorkBuddy 账号（不写盘）
    from core.sync import _load_sessions, _signin_module, _pool_payload
    sg = _signin_module()
    uids = set()
    for _label, sess in _load_sessions():
        got = _pool_payload(sg, sess)
        if got:
            uids.add(got[0])
    check("账号纳管扫描可发现 WorkBuddy 号", len(uids) >= 1, f"发现 {len(uids)} 个唯一 uid")
    if as_json:
        print(json.dumps({"ok": not failures, "results": results,
                          "failed": failures, "skipped": skipped}, ensure_ascii=False, indent=2))
    else:
        print(f"\n自检结果：{'全部通过' if not failures else '失败 ' + ', '.join(failures)}")
    return 0 if not failures else 1


# ---------------------------------------------------------------- 面板 HTML
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>积分中心</title>
<style>
    :root { color-scheme: light;
    --bg:#f5f7fb; --bg2:#eef2f8; --card:#ffffff; --card-solid:#ffffff;
    --border:#e3e8f0; --border-strong:#cbd5e1;
    --text:#1e293b; --heading:#0f172a; --muted:#475569; --subtle:#64748b;
    --brand:#4f46e5; --brand2:#0891b2; --ok:#059669; --warn:#d97706; --hot:#dc2626;
    --shadow:0 6px 20px rgba(15,23,42,.07); --glow:0 0 0 2px rgba(79,70,229,.15); }
* { box-sizing: border-box; }
  body { margin:0; padding:28px 32px 48px;
    font-family:"Inter","Segoe UI","Microsoft YaHei",sans-serif;
    background:var(--bg); color:var(--text); }
  .app { max-width:1500px; margin:0 auto; }
  header { display:flex; align-items:center; gap:12px; margin-bottom:22px; flex-wrap:wrap;
           padding-bottom:18px; border-bottom:1px solid var(--border); }
  h1 { font-size:21px; font-weight:700; letter-spacing:-.4px; margin:0;
       color:var(--heading,#1e293b); }
  .meta { color:var(--muted); font-size:12px; margin-right:auto; padding-left:6px;
          border-left:2px solid var(--brand2); }
  .layout { display:flex; flex-direction:column; gap:18px; }
  .col { display:flex; flex-direction:column; gap:16px; min-width:0; }
  /* 额度总览压成顶部紧凑横条：kpis + usage 拼成同一行小格，不再用大卡片 */
  .summary-row { display:flex; flex-wrap:wrap; align-items:stretch; gap:8px; padding:10px 14px 12px; }
  .kpis, .usage { display:contents; }
  .summary-row .kpi, .summary-row .usage-card { min-width:0; }
  .kpi { background:var(--bg2);
         border:1px solid var(--border); border-radius:9px; padding:7px 12px;
         display:flex; align-items:baseline; gap:7px; white-space:nowrap; }
  .kpi-label { font-size:13px; color:var(--muted); letter-spacing:.3px; }
  .kpi-value { font-size:17px; font-weight:700; letter-spacing:-.3px;
               font-variant-numeric:tabular-nums; color:#1e293b; }
  .accounts { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:10px; padding:12px 14px 14px; }
  .acct { background:var(--card-solid,#fff); border:1px solid var(--border); border-radius:11px;
          padding:10px 12px; min-width:0; }
  .acct.priority-card { border-left:3px solid var(--brand); }
  .acct.paused-row { opacity:.6; }
  /* 状态筛选标签 + toast 提示 */
  .filters { display:flex; gap:6px; flex-wrap:wrap; margin-left:auto; }
  .filter-btn { cursor:pointer; font-size:11px; line-height:1; padding:5px 10px;
                border:1px solid var(--border-strong); border-radius:7px; background:#fff; color:var(--muted); }
  .filter-btn:hover { border-color:var(--brand); color:var(--brand); }
  .filter-btn.on { background:var(--brand); border-color:var(--brand); color:#fff; }
  #toast { position:fixed; bottom:24px; left:50%; transform:translateX(-50%);
           background:#1e293b; color:#fff; padding:10px 18px; border-radius:9px; font-size:13px;
           box-shadow:0 8px 30px rgba(0,0,0,.25); z-index:200; opacity:0; pointer-events:none;
           transition:opacity .2s; }
  #toast.show { opacity:1; }
  .acct-head { display:flex; align-items:center; gap:6px; flex-wrap:nowrap; }
  .acct-name { font-size:14px; font-weight:700; color:var(--heading,#1f2937);
               overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .acct-uin { font-size:12px; color:var(--subtle); font-variant-numeric:tabular-nums;
              overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .edit { cursor:pointer; color:var(--subtle); font-size:12px; line-height:1; padding:2px 4px; border-radius:5px; margin-left:auto; }
  .edit:hover { color:var(--brand); background:rgba(79,70,229,.10); }
  .pause-btn { cursor:pointer; font-size:11px; line-height:1; padding:3px 6px;
               border:1px solid var(--border-strong); border-radius:6px; background:rgba(148,163,184,.08); color:var(--muted);
               white-space:nowrap; flex-shrink:0; }
  .pause-btn:hover { color:var(--hot); border-color:var(--hot); }
  .priority-btn.on { color:var(--brand); border-color:var(--brand); background:rgba(79,70,229,.08); }
  .acct-refresh { cursor:pointer; font-size:12px; line-height:1; padding:3px 6px;
                  border:1px solid var(--border-strong); border-radius:6px; background:rgba(79,70,229,.06); color:var(--brand);
                  white-space:nowrap; flex-shrink:0; }
  .acct-refresh:hover { background:var(--brand); color:#fff; }
  .acct-refresh:disabled { opacity:.5; cursor:default; }
  .acct-delete { cursor:pointer; font-size:12px; line-height:1; padding:3px 6px;
                 border:1px solid var(--border-strong); border-radius:6px; background:transparent; color:var(--muted);
                 white-space:nowrap; flex-shrink:0; }
  .acct-delete:hover { color:var(--hot); border-color:var(--hot); background:rgba(239,68,68,.08); }
  .acct-mid { display:flex; align-items:baseline; justify-content:space-between; gap:6px; margin-top:7px; }
  .acct-value { font-size:19px; font-weight:700; font-variant-numeric:tabular-nums; color:#1e293b; }
  .acct-value small { font-size:10px; color:var(--muted); font-weight:400; }
  .acct-flow { font-size:12px; white-space:nowrap; font-variant-numeric:tabular-nums; }
  .acct-flow b { font-size:12px; }
  .usage-card { background:var(--bg2);
                border:1px solid var(--border); border-radius:9px; padding:7px 12px;
                display:flex; align-items:baseline; gap:7px; white-space:nowrap; }
  .usage-label { font-size:13px; color:var(--muted); letter-spacing:.3px; }
  .usage-value { font-size:17px; font-weight:700; letter-spacing:-.3px;
                 font-variant-numeric:tabular-nums; color:#1e293b; }
  /* 账号卡片里的限流模型小字，过长省略但 hover 可看全名 */
  .acct-limited { font-size:12px; color:var(--hot); margin-top:6px;
                  overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .panel { background:var(--card); border:1px solid var(--border); border-radius:16px; overflow:hidden;
           box-shadow:var(--shadow); backdrop-filter:blur(14px); }
  .panel-head { padding:14px 18px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between;
                align-items:center; gap:10px; flex-wrap:wrap;
                background:var(--th-bg); }
  .panel-title { font-size:14px; font-weight:700; color:var(--heading,#1f2937); letter-spacing:.2px; }
  .panel-note { font-size:12px; color:var(--subtle); }
  .table-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th { text-align:left; font-weight:600; color:var(--muted); background:rgba(148,163,184,.06); padding:10px 14px;
       border-bottom:1px solid var(--border); white-space:nowrap; font-size:11px; text-transform:uppercase; letter-spacing:.4px; }
  td { padding:11px 14px; border-bottom:1px solid var(--border); white-space:nowrap; color:var(--text); }
  tr:hover td { background:rgba(79,70,229,.05); }
  tr.paused-row td { opacity:.55; }
  tr:last-child td { border-bottom:0; }
  .num { text-align:right; font-variant-numeric:tabular-nums; }
  .badge { display:inline-flex; align-items:center; gap:6px; padding:4px 10px; border-radius:7px; font-size:11px; font-weight:600; }
  .badge.ok { background:rgba(52,211,153,.12); color:var(--ok); }
  .badge.warn { background:rgba(251,191,36,.12); color:var(--warn); }
  .badge.hot { background:rgba(248,113,113,.12); color:var(--hot); }
  .acct-badge { display:inline-flex; align-items:center; gap:4px; padding:2px 6px; border-radius:5px; font-size:10px; font-weight:600; margin-left:6px; vertical-align:middle; white-space:nowrap; }
  .acct-badge.ok { background:rgba(52,211,153,.12); color:var(--ok); }
  .acct-badge.warn { background:rgba(251,191,36,.12); color:var(--warn); }
  .acct-badge.hot { background:rgba(248,113,113,.12); color:var(--hot); }
  .acct-value.low { color:var(--warn); }
  .acct-value.critical { color:var(--hot); }
  .dot { width:6px; height:6px; border-radius:50%; background:currentColor; flex-shrink:0; box-shadow:0 0 8px currentColor; }
  .recover { color:var(--hot); font-size:11px; margin-left:7px; font-variant-numeric:tabular-nums; }
  .err { color:var(--hot); font-size:12px; }
  .dim { color:var(--subtle); font-size:12px; }
  .empty { padding:28px 14px; text-align:center; color:var(--subtle); font-size:12px; }
  header button { padding:8px 15px; border-radius:9px; border:1px solid var(--border-strong);
                  background:var(--brand); color:#fff; cursor:pointer; font-size:12px; font-weight:600;
                  transition:background .15s,transform .12s,box-shadow .15s; }
  header button:hover { background:#4338ca; transform:translateY(-1px); box-shadow:var(--glow); }
  header button:disabled { opacity:.45; cursor:default; transform:none; }
  .modal-mask { position:fixed; inset:0; background:rgba(15,23,42,.35); backdrop-filter:blur(4px);
                display:flex; align-items:center; justify-content:center; z-index:100; }
  .modal { background:var(--card); border:1px solid var(--border-strong);
           border-radius:18px; padding:22px; width:min(500px,92vw); box-shadow:0 28px 80px rgba(0,0,0,.55); }
  .modal textarea { background:#fff; color:var(--text); border:1px solid var(--border-strong); border-radius:10px; resize:vertical; }
  .modal textarea:focus { outline:none; border-color:var(--brand); box-shadow:var(--glow); }
  .modal-x { cursor:pointer; font-size:18px; color:var(--muted); }
  .modal-x:hover { color:var(--hot); }
  .modal button { padding:10px 18px; border-radius:9px; border:0; background:var(--brand);
                  color:#fff; cursor:pointer; font-size:13px; font-weight:600; }
  .modal button:hover { filter:brightness(1.1); }
  .modal button:disabled { opacity:.5; cursor:default; }
  @media (min-width:1700px){ .accounts{grid-template-columns:repeat(4,minmax(0,1fr))} }
  @media (max-width:1100px){ .accounts{grid-template-columns:repeat(2,minmax(0,1fr))} }
  @media (max-width:640px){ .accounts{grid-template-columns:1fr} .summary-row{gap:6px} }

</style>
</head>
<body>
<div class="app">
<header>
  <h1>积分中心</h1>
  <div class="meta" id="meta">加载中…</div>
  <button id="refresh-btn" onclick="manualRefresh()">↻ 刷新余额</button>
  <button id="checkin-btn" onclick="manualCheckin()">✓ 手动签到</button>
  <button id="login-btn" onclick="loginStart()">＋ 登录新号</button>
  <button id="import-btn" onclick="openImport()">⇩ 导入账号 JSON</button>
</header>
<div id="login-modal" class="modal-mask" style="display:none">
  <div class="modal">
    <div class="panel-head"><span class="panel-title">登录新号（不影响已登录账号）</span>
      <span class="modal-x" onclick="closeLogin()">×</span></div>
    <div class="panel-note" style="margin:12px 0">官方登录页会自动打开，扫码或输入验证码完成登录；本页会自动检测并加入账号池。若页面没有弹出，点下方备用链接。要连续登录多个号，再点顶部「＋ 登录新号」。</div>
    <button id="login-open" onclick="loginStart()" disabled>正在获取登录链接…</button>
    <a id="login-fallback" href="#" target="_blank" rel="noopener" style="display:none;margin-top:10px;color:var(--brand2)">登录页未弹出？点这里打开</a>
    <div id="login-status" class="panel-note" style="margin-top:14px">准备中…</div>
  </div>
</div>
<div id="import-modal" class="modal-mask" style="display:none">
  <div class="modal">
    <div class="panel-head"><span class="panel-title">导入账号 JSON</span>
      <span class="modal-x" onclick="closeImport()">×</span></div>
    <div class="panel-note" style="margin:12px 0">粘贴令牌 JSON（单个对象或数组皆可，支持 access_token/accessToken、expires_at 秒时间戳）。提交后自动加入反代池、面板、签到和保活。凭据只存本机，不会提交到仓库。</div>
    <textarea id="import-json" rows="8" style="width:100%;box-sizing:border-box;font-family:monospace;font-size:12px" placeholder='[{"uid":"...","access_token":"...","refresh_token":"...","expires_at":...,"nickname":"...","domain":"..."}]'></textarea>
    <div style="margin-top:12px;display:flex;gap:8px;align-items:center">
      <button id="import-submit" onclick="submitImport()">导入并启用</button>
      <span id="import-status" class="panel-note"></span>
    </div>
  </div>
</div>
<div class="panel" style="margin-bottom:18px">
  <div class="panel-head"><span class="panel-title">额度总览</span><span class="panel-note" id="meta-inline"></span></div>
  <div class="summary-row">
    <div class="kpis" id="kpis"></div>
    <div class="usage" id="usage"></div>
  </div>
</div>
<div id="toast"></div>
<div class="layout">
  <div class="col">
    <div class="panel">
      <div class="panel-head">
        <span class="panel-title">账号列表</span>
        <span class="panel-note" id="accounts-meta"></span>
        <span class="filters" id="filters">
          <button class="filter-btn on" data-filter="all" onclick="setFilter('all')">全部</button>
          <button class="filter-btn" data-filter="usable" onclick="setFilter('usable')">可用</button>
          <button class="filter-btn" data-filter="limited" onclick="setFilter('limited')">限流</button>
          <button class="filter-btn" data-filter="paused" onclick="setFilter('paused')">暂停</button>
        </span>
      </div>
      <div class="accounts" id="accounts"><div class="dim">加载中…</div></div>
    </div>
  </div>
</div>
<script>
const fmt = (n) => (n===null||n===undefined||!isFinite(n)) ? '—' : Number(n).toFixed(2);
const PALETTE = ['#4f46e5','#0891b2','#c026d3','#ea580c','#059669','#2563eb'];
// 备注存服务端 data/aliases.json（不再用 localStorage —— 它按端口隔离，8799 的备注在 8798 读不到）
let aliases = {};
fetch('/api/aliases',{cache:'no-store'}).then(r=>r.json()).then(d=>{ aliases=d||{}; renderAll(); }).catch(()=>{});
function aliasOf(key, fallback) {
  if (aliases[key]) return aliases[key];
  const uid = String(key).split(':').slice(1).join(':');
  return aliases[uid] || fallback || key;
}
async function editAlias(key, current) {
  const v = window.prompt('给这个账号起个备注名（留空恢复默认）：', aliasOf(key, current));
  if (v === null) return;
  try {
    aliases = await (await fetch('/api/aliases',{method:'POST',headers:{'content-type':'application/json'},
      body: JSON.stringify({key, value: v.trim()})})).json();
    renderAll();
  } catch(e) { alert('保存备注失败: '+e); }
}
// 刷新进行中时，SSE 推来的 row / 完成事件的 accounts 都早于用户的本地切换；
// 渲染前叠加上 localFlags，避免刚点的暂停/优先被旧数据覆盖。
function applyLocalFlags(row) {
  const f = (CACHE.localFlags || {})[String(row && row.uid)];
  if (!f) return row;
  if ('paused' in f) row.paused = f.paused;
  if ('priority' in f) row.priority = f.priority;
  return row;
}
// 暂停名单变化会改变消耗统计与限流矩阵的过滤口径；后台补拉，不阻塞按钮反馈。
async function refreshStatsAfterToggle() {
  try {
    const [usage, models] = await Promise.all([
      fetch('/api/usage',{cache:'no-store'}).then(r=>r.json()),
      fetch('/api/models',{cache:'no-store'}).then(r=>r.json()),
    ]);
    CACHE.usage = usage;
    CACHE.models = models.modelStatus || [];
    if (CACHE.overview) renderCredits(CACHE.overview);
  } catch(e) { /* 统计刷新失败不影响已保存的开关状态 */ }
}
async function togglePause(uid, paused) {
  try {
    const r = await (await fetch('/api/pause', {method:'POST', headers:{'content-type':'application/json'},
      body: JSON.stringify({uid, paused})})).json();
    if (!r.ok) throw new Error(r.error || '保存失败');
    CACHE.localFlags = CACHE.localFlags || {};
    CACHE.localFlags[String(uid)] = {...(CACHE.localFlags[String(uid)] || {}), paused};
    const row = CACHE.overview && (CACHE.overview.accounts || []).find(x => String(x.uid) === String(uid));
    if (row) { row.paused = paused; }
    renderCredits(CACHE.overview);
    toast(paused ? '已暂停反代' : '已恢复反代');
    refreshStatsAfterToggle();  // 消耗/限流按新暂停名单重算（后台）
  } catch(e) { alert('暂停反代设置失败: '+e); }
}
async function togglePriority(uid, priority) {
  try {
    const r = await (await fetch('/api/priority', {method:'POST', headers:{'content-type':'application/json'},
      body: JSON.stringify({uid, priority})})).json();
    if (!r.ok) throw new Error(r.error || '保存失败');
    CACHE.localFlags = CACHE.localFlags || {};
    CACHE.localFlags[String(uid)] = {...(CACHE.localFlags[String(uid)] || {}), priority};
    const row = CACHE.overview && (CACHE.overview.accounts || []).find(x => String(x.uid) === String(uid));
    if (row) { row.priority = priority; }
    renderCredits(CACHE.overview);
    toast(priority ? '已设为优先账号' : '已取消优先');
  } catch(e) { alert('优先使用设置失败: '+e); }
}
async function deleteAccount(uid, name) {
  const label = name || String(uid).slice(0, 8);
  if (!window.confirm('确定删除账号「' + label + '」？\n\n将解绑签到、删除本地凭据与网关池文件，并从优先/暂停名单中移除。此操作不可撤销。')) return;
  try {
    const r = await (await fetch('/api/delete-account', {method:'POST', headers:{'content-type':'application/json'},
      body: JSON.stringify({uid})})).json();
    if (!r.ok) throw new Error(r.error || '删除失败');
    DELETED_UIDS.add(String(uid));
    toast('已删除账号「' + label + '」' + (r.warnings && r.warnings.length ? '（部分清理有警告）' : ''));
    // 立即从本地列表移除该行，不依赖后续 load()/SSE 是否成功——否则删除后账号会
    // 因为旧缓存或刷新竞态重新出现在列表末尾。清掉 localFlags 防止再被叠加回来。
    if (CACHE.localFlags) delete CACHE.localFlags[String(uid)];
    if (CACHE.overview && Array.isArray(CACHE.overview.accounts)) {
      CACHE.overview.accounts = CACHE.overview.accounts.filter(x => String(x.uid) !== String(uid));
      renderCredits(CACHE.overview);
    }
    // 再拉一次最终快照（含余额/限流）确认；失败也不影响上面已移除的本地行。
    try { await load(); } catch(e) { /* 本地已移除，统计刷新失败不影响删除结果 */ }
  } catch(e) { alert('删除账号失败: ' + e); }
}
async function refreshAccount(uid, btn) {
  if (btn.disabled) return;
  // 只禁用被点中的按钮：单账号刷新虽然会重建列表，但新按钮是全新 DOM、
  // onclick 会传入自身，其它账号仍可继续刷新，不必一起灰掉。
  btn.disabled = true;
  btn.textContent = '…';
  try {
    const row = await (await fetch('/api/account/refresh', {
      method:'POST', headers:{'content-type':'application/json'},
      body: JSON.stringify({uid})})).json();
    if (row.error) throw new Error(row.error);
    // 只替换 CACHE 里这一行，再重渲染列表（保证排序正确）；按钮随 DOM 重建自然恢复。
    if (CACHE.overview && Array.isArray(CACHE.overview.accounts)) {
      const i = CACHE.overview.accounts.findIndex(r => String(r.uid) === String(uid));
      if (i >= 0) CACHE.overview.accounts[i] = row;
    }
    renderCredits(CACHE.overview || {accounts:[row]});
  } catch(e) {
    alert('单账号刷新失败: ' + e);
    // DOM 未重建（失败路径）：只恢复被点中的按钮。
    btn.disabled = false;
    btn.textContent = '⟳';
  }
}
// 删除账号期间可能有旧 SSE / 缓存快照在途，记录已删 uid 以便渲染前剔除，
// 防止刚删的号被迟到的刷新结果重新放回列表。
const DELETED_UIDS = new Set();
let CACHE = {localFlags: {}};  // localFlags: uid -> {paused?,priority?}，刷新期间本地切换的标记
let FILTER = 'all';
let toastTimer = null;
function toast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg; el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2200);
}
function setFilter(f) {
  FILTER = f;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.toggle('on', b.dataset.filter === f));
  if (CACHE.overview) renderCredits(CACHE.overview);
}
// 筛选按钮带计数，不增加行高。口径严格与 matchFilter 一致（usable 需 r.ok）。
function updateFilterCounts(rows) {
  const counts = {all: rows.length, paused: 0, limited: 0, usable: 0};
  rows.forEach(r => {
    if (r.paused) { counts.paused++; return; }
    const lim = limitedModelsOf(r).length > 0;
    if (lim) counts.limited++;
    else if (r.ok) counts.usable++;
  });
  const labels = {all:'全部', usable:'可用', limited:'限流', paused:'暂停'};
  document.querySelectorAll('.filter-btn').forEach(b => {
    const k = b.dataset.filter;
    if (k && k in counts) b.textContent = labels[k] + ' ' + counts[k];
  });
}
// 账号在当前筛选下是否显示。usable=未暂停且无限流；limited=有模型限流；paused=已暂停。
function matchFilter(r) {
  if (FILTER === 'all') return true;
  if (FILTER === 'paused') return !!r.paused;
  if (FILTER === 'limited') return !r.paused && limitedModelsOf(r).length > 0;
  if (FILTER === 'usable') return !r.paused && r.ok && limitedModelsOf(r).length === 0;
  return true;
}
// 账号状态徽章：一眼区分 可用/限流/暂停/吊销/失败。优先级 吊销>暂停>限流>失败>可用。
function stateBadge(r, limited) {
  let cls = 'ok', text = '可用';
  if (r.health === 'revoked') { cls = 'hot'; text = '吊销'; }
  else if (r.paused) { cls = 'warn'; text = '暂停'; }
  else if (limited.length) { cls = 'hot'; text = '限流'; }
  else if (!r.ok) { cls = 'hot'; text = '失败'; }
  return `<span class="acct-badge ${cls}"><i class="dot"></i>${text}</span>`;
}
// 余额阈值配色：低于 100 提醒，低于 50 告警；无数值/未返回积分不着色。
function valueClass(r) {
  if (r.state === 'no_packages' || typeof r.remain !== 'number' || !isFinite(r.remain)) return '';
  if (r.remain < 50) return ' critical';
  if (r.remain < 100) return ' low';
  return '';
}
function sortAccounts(rows) {
  // 顺序：未暂停优先 → 优先号排最前 → 余额从高到低
  return [...(rows || [])].sort((a,b) => {
    if (!!a.paused !== !!b.paused) return a.paused ? 1 : -1;
    if (!!a.priority !== !!b.priority) return a.priority ? -1 : 1;
    const ar = typeof a.remain === 'number' ? a.remain : -1;
    const br = typeof b.remain === 'number' ? b.remain : -1;
    return br - ar;
  });
}
// 从 /api/models 的限流矩阵映射出「账号 -> [{model, recovery, whole}]」。
// account 字段可能是 uin，也可能是 uid 前 8 位（设备/新授权号没有 uin），两种都匹配。
function limitedModelsOf(r) {
  const uin = String(r.uin ?? '');
  const uid8 = String(r.uid ?? '').slice(0, 8);
  if (!uin && !uid8) return [];
  const out = [];
  let wholeShown = false;
  for (const s of (CACHE.models || [])) {
    for (const c of (s.cells || [])) {
      if (c.state !== 'limited') continue;
      const a = String(c.account ?? '');
      if (!((uin && a === uin) || (uid8 && a.slice(0, 8) === uid8))) continue;
      // 账号级冷却（整号停用）对所有模型都一样，只在第一条显示，避免卡片限流行刷屏。
      if (c.reason === 'account' && wholeShown) continue;
      if (c.reason === 'account') wholeShown = true;
      out.push({model: s.model, recovery: c.recovery || '', whole: c.reason === 'account'});
    }
  }
  return out;
}
function renderAccountRows(rows, meta) {
  const shown = sortAccounts(rows.filter(matchFilter));
  if (!shown.length) {
    document.getElementById('accounts').innerHTML = '<div class="empty">当前筛选下没有账号</div>';
    if (meta !== undefined) document.getElementById('accounts-meta').textContent = '0 个账号（已筛选）';
    return;
  }
  document.getElementById('accounts').innerHTML = shown.map(r => {
    const key = r.key || r.platform + ':' + r.uid;
    const pauseBtn = `<button class="pause-btn" title="${r.paused?'恢复反代':'暂停反代（积分不计入总剩余）'}" onclick="togglePause('${r.uid}', ${r.paused?'false':'true'})">${r.paused?'▶ 恢复':'⏸ 暂停'}</button>`;
    const prioBtn = `<button class="pause-btn priority-btn ${r.priority?'on':''}" title="优先使用：打开后优先消耗该账号额度，低于阈值时自动换其他账号" onclick="togglePriority('${r.uid}', ${r.priority?'false':'true'})">${r.priority?'★ 优先':'☆ 优先'}</button>`;
    const name = aliasOf(key, r.label || r.uid);
    const refreshBtn = `<button class="acct-refresh" title="只刷新这个账号的余额" onclick="refreshAccount('${r.uid}', this)">⟳</button>`;
    const delBtn = `<button class="acct-delete" title="删除账号（解绑并清除凭据）" onclick="deleteAccount('${r.uid}', '${(r.label||r.uid||'').replace(/'/g,"")}')">✕</button>`;
    const toolbar = `<span class="edit" title="备注名" onclick="editAlias('${key}', '${(r.label||'').replace(/'/g,"")}')">✎</span>${refreshBtn}${prioBtn}${pauseBtn}${delBtn}`;
    const limited = limitedModelsOf(r);
    const limitedText = limited.map(x => x.model + (x.recovery ? ' · ' + x.recovery : '') + (x.whole ? '（整号停用）' : '')).join(', ');
    const limitedLine = limited.length
      ? `<div class="acct-limited" title="限流：${limitedText}">限流：${limitedText}</div>` : '';
    const pcard = r.priority ? ' priority-card' : '';
    if (r.health === 'revoked') return `<div class="acct${pcard} paused-row"><div class="acct-head"><div style="min-width:0"><div class="acct-name" title="${name}">${name}${stateBadge(r, limited)}</div></div>${toolbar}</div><div class="err" style="margin-top:8px">登录态已吊销，请重新登录</div>${limitedLine}</div>`;
    if (!r.ok) return `<div class="acct${pcard} paused-row"><div class="acct-head"><div style="min-width:0"><div class="acct-name" title="${name}">${name}${stateBadge(r, limited)}</div></div>${toolbar}</div><div class="err" style="margin-top:8px">${r.error||'查询失败'}</div>${limitedLine}</div>`;
    const hasRemain = typeof r.remain === 'number' && isFinite(r.remain);
    const hasTotal = typeof r.total === 'number' && isFinite(r.total) && r.total > 0;
    const g = Number(r.gained_today || 0), s = Number(r.spent_today || 0);
    const flow = (g || s) ? `<div class="acct-flow">今日 <b style="color:var(--ok)">+${fmt(g)}</b> <b style="color:var(--hot)">-${fmt(s)}</b></div>` : '';
    let value;
    if (r.state === 'no_packages') value = '<span class="acct-value" style="font-size:13px;color:var(--muted)">— 上游未返回积分</span>';
    else if (!hasRemain) value = '<span class="acct-value" style="font-size:13px;color:var(--muted)">— 无数值接口</span>';
    else value = `<span class="acct-value${valueClass(r)}">${fmt(r.remain)}</span>${hasTotal?`<small>/${fmt(r.total)}</small>`:''}`;
    return `<div class="acct${pcard} ${r.paused?'paused-row':''}" title="${r.uin||r.uid||''}">
      <div class="acct-head"><div style="min-width:0"><div class="acct-name" title="${name}${r.priority?' · 优先':''}">${name}${r.priority?' <span style="color:var(--brand)">★</span>':''}${stateBadge(r, limited)}</div><div class="acct-uin">${r.uin||r.uid||''}</div></div>${toolbar}</div>
      <div class="acct-mid">${value}${flow}</div>
      ${r.paused?'<div class="panel-note" style="color:var(--warn);margin-top:5px">已暂停反代</div>':''}
      ${limitedLine}
    </div>`;
  }).join('');
  if (meta !== undefined) document.getElementById('accounts-meta').textContent = meta;
}
function renderCredits(data) {
  CACHE.overview = data;
  const rows = sortAccounts(data.accounts);
  // 四态：ok=真实积分、no_packages=上游未返回积分包（不等于 0）、
  // error=查询失败、unknown=本地没有数值。汇总只对 ok 求和，避免把未知当 0。
  const ok = rows.filter(r => !r.paused && r.ok && r.state === 'ok' && typeof r.remain === 'number' && isFinite(r.remain));
  const remain = ok.reduce((s,r)=>s+r.remain,0);
  const u = data.usage || {};
  const metaText = '更新于 ' + data.at + ' · 手动刷新';
  document.getElementById('meta').textContent = metaText;
  const metaInline = document.getElementById('meta-inline');
  if (metaInline) metaInline.textContent = metaText;
  document.getElementById('kpis').innerHTML = [
    ['总剩余', ok.length ? fmt(remain) : '—'],
  ].map(([label,value]) => `<div class="kpi"><div class="kpi-label">${label}</div><div class="kpi-value">${value}</div></div>`).join('');
  const us = CACHE.usage || u;
  document.getElementById('usage').innerHTML = [
    ['今日', us.today, us.gains_today],
    ['近 7 天', us.last7, us.gains_last7],
    ['近 30 天', us.last30, us.gains_last30],
  ].map(([label,spent,gain]) => `<div class="usage-card"><div class="usage-label">${label}</div><div class="usage-value">-${fmt(spent)} <span style="font-size:13px;color:var(--ok)">+${fmt(gain)}</span></div></div>`).join('');
  updateFilterCounts(rows);
  const filtered = rows.filter(matchFilter);
  renderAccountRows(rows, FILTER === 'all' ? rows.length + ' 个账号' : filtered.length + ' / ' + rows.length + ' 个账号');
}
function renderAll() {
  if (CACHE.overview) renderCredits(CACHE.overview);
}
// 手动签到：调用真实签到脚本（全账号、幂等），轮询 /api/checkin/status 显示真实结果
async function manualCheckin() {
  const btn = document.getElementById('checkin-btn');
  const old = btn.textContent;
  btn.disabled = true; btn.textContent = '签到中…';
  const meta = document.getElementById('meta');
  try {
    const d = await (await fetch('/api/checkin', {method:'POST'})).json();
    if (!d.ok) throw new Error(d.error || '触发失败');
    meta.textContent = '签到已开始，正在等待脚本完成…';
    // 2s × 最多 30 次（60s），真实结果由后台线程写入状态文件
    for (let i = 0; i < 30; i++) {
      await new Promise(r => setTimeout(r, 2000));
      const s = await (await fetch('/api/checkin/status', {cache:'no-store'})).json();
      // RUNNING/NONE 是未完成态，继续等
      if (!s.at || s.result === 'NONE' || s.result === 'RUNNING') continue;
      btn.textContent = s.ok ? '签到完成 ✓' : '签到异常';
      meta.textContent = (s.report || s.result) + ' · ' + (s.status && s.status.today_checked_in ? '今日已签' : '');
      btn.disabled = false;
      return;
    }
    btn.textContent = old;
    meta.textContent = '签到仍在进行中，请稍后查看签到日志';
  } catch(e) {
    btn.textContent = old;
    meta.textContent = '签到请求失败：' + e;
  }
  btn.disabled = false;
}
// --- 设备授权登录：不退出桌面客户端，扫码/验证码新增账号 ---
// 用户看到的是单窗口；内部可为每次点击生成独立会话，连续登录多号互不覆盖。
let loginSessions = [];  // {state, url, timer, done, installed}
let pendingLogin = null; // 最近一次还没打开官方页的会话
function loginStatus(text) {
  const el = document.getElementById('login-status');
  if (el) el.textContent = text;
}
async function loginStart() {
  document.getElementById('login-modal').style.display = 'flex';
  const btn = document.getElementById('login-open');
  const fallback = document.getElementById('login-fallback');
  btn.disabled = true; btn.textContent = '正在获取登录链接…';
  fallback.style.display = 'none';
  loginStatus('正在向 WorkBuddy 申请授权…');
  // 在用户手势同步栈里先开一个空白窗口；异步接口返回后再写 location。
  // 若在 await 之后才 window.open()，慢接口超过浏览器的弹窗激活窗口就会被拦截。
  // 注意：window.open 带 noopener 时按规范返回 null，拿不到句柄；
  // 用 noreferrer 保留句柄，同时隐藏来源并让新窗口 opener 为 null（浏览器支持时）。
  let win = null;
  try { win = window.open('', '_blank', 'noreferrer'); if (win) win.opener = null; } catch(e) { /* 会被下面的备用链接兜住 */ }
  try {
    const d = await (await fetch('/api/login/start',{method:'POST'})).json();
    if (d.error) { if (win) win.close(); btn.disabled = false; btn.textContent = '重试获取登录链接'; loginStatus(d.error); return; }
    const s = {state:d.state, url:d.url, timer:null, done:false, installed:false};
    loginSessions.push(s);
    pendingLogin = s;
    btn.disabled = false; btn.textContent = '再登一个号（顶部「＋ 登录新号」）';
    loginStatus('已打开官方登录页，请扫码或输入验证码；完成后会自动加入账号池。');
    fallback.href = d.url; fallback.style.display = 'inline-block';
    if (win) { try { win.location.href = d.url; } catch(e) { fallback.click(); } }
    else window.open(d.url, '_blank', 'noopener,noreferrer');
    s.timer = setInterval(() => loginPoll(s), 3000);
  } catch(e) { if (win) win.close(); btn.disabled = false; btn.textContent = '重试获取登录链接'; loginStatus('获取登录链接失败：' + e); }
}
async function loginPoll(s) {
  if (s.done || !s.state) return;
  try {
    const d = await (await fetch('/api/login/poll?state=' + encodeURIComponent(s.state))).json();
    if (d.status === 'pending') return;
    if (d.status === 'error') {
      // 旧会话过期/失败不再打扰用户：只停自己，不显示错误（用户可能已开新的登录页）
      s.done = true;
      if (s.timer) clearInterval(s.timer); s.timer = null;
      if (pendingLogin === s) { pendingLogin = null; loginStatus('这次登录未完成，可点上方备用链接或顶部「＋ 登录新号」重试。'); }
      return;
    }
    if (d.status === 'ok') {
      s.done = true;
      if (s.timer) clearInterval(s.timer); s.timer = null;
      loginStatus('登录成功，正在加入账号池…');
      const ins = await (await fetch('/api/login/install',{method:'POST',headers:{'content-type':'application/json'},
        body:JSON.stringify({uid:d.uid, uin:d.uin, accessToken:d.accessToken, refreshToken:d.refreshToken,
          expiresIn:d.expiresIn, refreshExpiresIn:d.refreshExpiresIn, nickname:d.nickname})})).json();
      s.installed = true;
      if (ins.error) {
        if (pendingLogin === s) loginStatus('加入账号池失败：' + ins.error);
      } else {
        if (pendingLogin === s) loginStatus('已加入账号池：' + (ins.name || ins.short));
        load();
      }
    }
  } catch(e) { /* 轮询瞬断不打扰用户，下一轮再说 */ }
}
function closeLogin() {
  document.getElementById('login-modal').style.display = 'none';
  // 后台轮询继续，不打断正在进行的登录。
}
// --- 粘贴 JSON 导入账号：反代 + 面板 + 签到 + 保活一次完成 ---
function openImport() {
  document.getElementById('import-modal').style.display = 'flex';
  document.getElementById('import-status').textContent = '';
}
function closeImport() {
  document.getElementById('import-modal').style.display = 'none';
}
async function submitImport() {
  const btn = document.getElementById('import-submit');
  const st = document.getElementById('import-status');
  const raw = document.getElementById('import-json').value.trim();
  if (!raw) { st.textContent = '请先粘贴 JSON'; return; }
  let payload;
  try { payload = JSON.parse(raw); }
  catch(e) { st.textContent = 'JSON 解析失败：' + e.message; return; }
  btn.disabled = true; st.textContent = '正在导入…';
  try {
    const r = await (await fetch('/api/import-credential', {method:'POST',
      headers:{'content-type':'application/json'},
      body: JSON.stringify({payload})})).json();
    if (r.ok) {
      const n = (r.imported||[]).length;
      st.textContent = `已导入 ${n} 个账号${r.errors&&r.errors.length?('，'+r.errors.length+' 个失败'):''}`;
      document.getElementById('import-json').value = '';
      await load(true);
    } else {
      st.textContent = r.error || ('导入失败：' + (r.errors||[]).join('；'));
    }
  } catch(e) { st.textContent = '导入失败：' + e; }
  finally { btn.disabled = false; }
}
async function load(force) {
  const overviewUrl = force ? '/api/overview?force=1' : '/api/overview';
  const [overview, models] = await Promise.all([
    fetch(overviewUrl,{cache:'no-store'}).then(r=>r.json()),
    fetch('/api/models',{cache:'no-store'}).then(r=>r.json()),
  ]);
  // 刚删除的账号可能仍留在服务端旧快照里，渲染前剔除。
  if (Array.isArray(overview.accounts)) {
    overview.accounts = overview.accounts.filter(r => !DELETED_UIDS.has(String(r.uid)));
  }
  // overview 已包含 usage（snapshot_credits 内复用 gains 算过一次），不再单独请求 /api/usage。
  CACHE.usage = overview.usage || CACHE.usage;
  CACHE.models = models.modelStatus || [];
  renderCredits(overview);
}
async function manualRefresh() {
  const btn = document.getElementById('refresh-btn');
  const meta = document.getElementById('meta');
  if (btn.disabled) return;
  btn.disabled = true; btn.textContent = '↻ 刷新中…';
  meta.textContent = '正在查询各账号余额…';
  let finished = false;
  try {
    // SSE：后端逐账号查余额，每查完一个就推送，前端只更新那张卡，其余保持原样。
    const resp = await fetch('/api/refresh/stream', {cache:'no-store'});
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    const base = [...(CACHE.overview?.accounts || [])];
    const byKey = new Map(base.map((r, i) => [String(r.key || r.uid || r.platform + ':' + i), i]));
    const rows = base.map(r => ({...r}));
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      buf += decoder.decode(value, {stream:true});
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const chunk = buf.slice(0, idx); buf = buf.slice(idx + 2);
        const line = chunk.split('\n').find(l => l.startsWith('data: '));
        if (!line) continue;
        let ev; try { ev = JSON.parse(line.slice(6)); } catch(e) { continue; }
        if (ev.error) throw new Error(ev.error);
        if (ev.row) {
          if (DELETED_UIDS.has(String(ev.row.uid))) continue;
          const k = String(ev.row.key || ev.row.uid || ev.row.platform);
          const pos = byKey.get(k);
          const row = applyLocalFlags(ev.row);
          if (pos !== undefined) rows[pos] = row;
          else { byKey.set(k, rows.length); rows.push(row); }
          renderAccountRows(rows, `已更新 ${ev.done}/${ev.total} · 刷新中…`);
          meta.textContent = `正在查询各账号余额… ${ev.done}/${ev.total}`;
        }
        if (ev.done === true) {
          // 余额已逐行收齐，完成事件也带了 usage/at：本地合成快照，
          // 不再拉 /api/overview（那会触发第二次全量余额查询，多等约 2-3 秒）。
          // 只拉 models 更新限流状态。
          const models = await (await fetch('/api/models',{cache:'no-store'})).json();
          // 用完成事件里的最终账号（含健康探测修正），没有才回退逐行收齐的 rows；
          // 再叠加 localFlags，防止刷新期间切换的暂停/优先被旧快照覆盖。
          const accounts = (ev.accounts || rows).filter(r => !DELETED_UIDS.has(String(r.uid))).map(applyLocalFlags);
          CACHE.localFlags = {};
          const overview = {at: ev.at, accounts,
                            usage: ev.usage || CACHE.overview?.usage,
                            gains: ev.gains};
          CACHE.usage = overview.usage || CACHE.usage;
          CACHE.models = models.modelStatus || [];
          renderCredits(overview);
          meta.textContent = '✓ 已刷新 · ' + (overview.at || '') + ' · 手动刷新';
          finished = true;
        }
      }
    }
    // 流读完但没收到完成事件：兜底拉一次快照，不能让用户停在「刷新中」。
    if (!finished) {
      const [overview, models] = await Promise.all([
        fetch('/api/overview', {cache:'no-store'}).then(r=>r.json()),
        fetch('/api/models', {cache:'no-store'}).then(r=>r.json()),
      ]);
      overview.accounts = (overview.accounts || []).map(applyLocalFlags);
      CACHE.localFlags = {};
      CACHE.usage = overview.usage || CACHE.usage;
      CACHE.models = models.modelStatus || [];
      renderCredits(overview);
      meta.textContent = '✓ 已刷新 · ' + (overview.at || '') + ' · 手动刷新';
    }
  } catch(e) {
    meta.textContent = '刷新失败: ' + e;
  } finally {
    // 只有全部数据接收并处理完（含汇总更新）才恢复按钮。
    btn.disabled = false; btn.textContent = '↻ 刷新余额';
  }
}
load().catch(e => { document.getElementById('meta').textContent = '加载失败: ' + e; });
</script>
</body>
</html>
"""


# 请求体上限：Claude Code 的完整对话历史（含图片 base64）可轻松超过 4MB，
# 过小会让大上下文对话被 413 拒绝、客户端在发送途中看到 ECONNRESET。
# 64MB 远大于 1M token 上下文的可能体积，同时仍防止恶意超大 body 打满内存。
MAX_BODY_BYTES = 64 * 1024 * 1024


class LocalOnlyMixin:
    """本地服务的基础防护：Host 白名单 + Origin 校验 + 请求体大小/类型限制。

    阻止任意网页用 no-cors POST 静默烧额度/改备注，以及 DNS rebinding 读取面板。
    """

    def _reject_foreign_request(self) -> bool:  # type: ignore[no-untyped-def]
        host = (self.headers.get("host") or "").split(":")[0].lower()  # type: ignore[attr-defined]
        if host not in ("127.0.0.1", "localhost", "::1"):
            self._json({"error": "forbidden host"}, 403)  # type: ignore[attr-defined]
            return True
        origin = (self.headers.get("origin") or "").strip()
        if origin:
            o = urlparse(origin)
            if o.hostname not in ("127.0.0.1", "localhost", "::1"):
                self._json({"error": "forbidden origin"}, 403)  # type: ignore[attr-defined]
                return True
        return False

    def _req_id(self) -> str:  # type: ignore[no-untyped-def]
        """请求关联 ID：优先客户端 x-request-id，否则网关生成；用于日志串联。"""
        import secrets
        rid = (self.headers.get("x-request-id") or "").strip()  # type: ignore[attr-defined]
        if not rid:
            rid = secrets.token_hex(8)
        self._request_id = rid[:32]  # type: ignore[attr-defined]
        return rid[:32]

    def _read_body(self) -> dict[str, Any] | None:  # type: ignore[no-untyped-def]
        """读取并校验 JSON body；失败时已写出 400/413，返回 None。"""
        try:
            n = int(self.headers.get("content-length") or 0)  # type: ignore[attr-defined]
        except ValueError:
            self._json({"error": "invalid content-length"}, 400)  # type: ignore[attr-defined]
            return None
        if n < 0 or n > MAX_BODY_BYTES:
            self._json({"error": "body too large"}, 413)  # type: ignore[attr-defined]
            return None
        try:
            data = json.loads(self.rfile.read(n) or b"{}")  # type: ignore[attr-defined]
        except (ValueError, json.JSONDecodeError):
            self._json({"error": "invalid json"}, 400)  # type: ignore[attr-defined]
            return None
        if not isinstance(data, dict):
            self._json({"error": "body must be an object"}, 400)  # type: ignore[attr-defined]
            return None
        return data


_REFRESH_LAST_AT = 0.0  # 全量余额刷新的最小间隔节流（30s）
_REFRESH_THROTTLE_LOCK = threading.Lock()


class PanelHandler(LocalOnlyMixin, BaseHTTPRequestHandler):
    svc: HubService

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        if getattr(self, "_request_id", ""):
            self.send_header("x-request-id", self._request_id)
        self.end_headers()
        # 客户端（浏览器/超时测试）可能在响应写完前断开，write 会抛
        # ConnectionAbortedError/BrokenPipeError。这是正常现象，静默忽略，
        # 否则线程抛异常并留下 ConnectionAbortedError 堆栈。
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass

    def _stream_refresh(self) -> None:
        """SSE：逐账号查余额，每查完一个立即推送 row，前端逐条渲染。"""
        # 节流：连续刷新会重复打 24 个余额接口（共用出口风控风险），30s 内只放行一次。
        global _REFRESH_LAST_AT
        _now = time.monotonic()
        # check-and-set 必须原子：并发双击/多标签页同时刷新时只能放行一个。
        with _REFRESH_THROTTLE_LOCK:
            throttled = _REFRESH_LAST_AT and _now - _REFRESH_LAST_AT < 30
            if not throttled:
                _REFRESH_LAST_AT = _now
        if throttled:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream; charset=utf-8")
            self.send_header("cache-control", "no-cache")
            self.end_headers()
            try:
                self.wfile.write(("data: " + json.dumps(
                    {"error": "刷新太频繁，请 30 秒后再试"}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            except OSError:
                pass
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream; charset=utf-8")
        self.send_header("cache-control", "no-cache")
        self.send_header("x-accel-buffering", "no")
        self.end_headers()

        def push(obj: dict) -> None:
            try:
                self.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                pass

        def on_row(row: dict, done: int, total: int) -> None:
            push({"row": row, "done": done, "total": total})

        try:
            snap = self.svc.snapshot_credits(force=True, on_row=on_row)
            # 逐行 row 在健康探测之前推送；完成事件补发修正后的最终账号，
            # 前端据此渲染，避免吊销账号刷新后丢失 health/ok 标记。
            push({"done": True, "at": snap.get("at", ""),
                  "usage": snap.get("usage"), "gains": snap.get("gains"),
                  "accounts": snap.get("accounts")})
        except Exception as exc:
            push({"error": str(exc)[:200]})

    def do_GET(self) -> None:  # noqa: N802
        self._req_id()
        if self._reject_foreign_request():
            return
        path = urlparse(self.path).path
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("content-length", "0")
            self.end_headers()
        elif path == "/":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                pass
        elif path == "/api/overview":
            force = "force=1" in urlparse(self.path).query
            self._json(self.svc.snapshot_credits(force=force))
        elif path == "/api/refresh/stream":
            self._stream_refresh()
        elif path == "/api/status":
            self._json(self.svc.status())
        elif path == "/api/usage":
            self._json(self.svc.usage())
        elif path == "/api/models":
            self._json(self.svc.model_status())
        elif path == "/api/limits":
            self._json(read_json(LIMITS_FILE, {"limits": []}))
        elif path == "/api/health":
            from core.governance import GOVERNANCE, read_gate_state
            snap = GOVERNANCE.snapshot()
            snap["rate_gate"] = read_gate_state()  # 读网关进程写入的共享文件
            self._json(snap)
        elif path in ("/api/metrics", "/metrics"):
            self._metrics()
        elif path == "/api/checkin/status":
            from core.adapter import DATA_DIR
            self._json(read_json(DATA_DIR / "checkin-manual-status.json",
                                 {"ok": False, "result": "NONE", "at": 0}))
        elif path == "/api/aliases":
            self._json(self.svc.get_aliases())
        elif path == "/api/login/poll":
            from core import device_login
            state = urlparse(self.path).query
            params = parse_qs(state)
            st = (params.get("state") or [""])[0]
            self._json(device_login.poll(st) if st else {"status": "error", "msg": "缺少 state"})
        else:
            self._json({"error": "not found"}, 404)

    def _metrics(self) -> None:
        """Prometheus 文本格式监控端点：路由量/成功率、并发、熔断、配置快照。"""
        from core.auto_route import counters_snapshot
        from core.governance import GOVERNANCE, read_gate_state
        state = counters_snapshot()
        counters = state.get("counters") or {}
        lines = [
            "# HELP multihub_requests_total 按平台/结果累计的路由请求数（不随日志轮转回退）",
            "# TYPE multihub_requests_total counter",
        ]
        for plat, v in sorted(counters.items()):
            lines.append(f'multihub_requests_total{{platform="{plat}",result="ok"}} {v.get("ok", 0)}')
            lines.append(f'multihub_requests_total{{platform="{plat}",result="fail"}} {v.get("fail", 0)}')
        lines += ["# HELP multihub_in_flight 当前占用槽位的请求数",
                  "# TYPE multihub_in_flight gauge",
                  "# HELP multihub_waiting 当前等待槽位的请求数",
                  "# TYPE multihub_waiting gauge"]
        for plat, v in sorted(read_gate_state().items()):
            lines.append(f'multihub_in_flight{{platform="{plat}"}} {v.get("in_flight", 0)}')
            lines.append(f'multihub_waiting{{platform="{plat}"}} {v.get("waiting", 0)}')
        snap = GOVERNANCE.snapshot()
        lines += ["# HELP multihub_platform_down 平台级熔断是否生效",
                  "# TYPE multihub_platform_down gauge",
                  "# HELP multihub_platform_fails 平台连续失败计数",
                  "# TYPE multihub_platform_fails gauge"]
        for plat, v in sorted(snap.get("platforms", {}).items()):
            lines.append(f'multihub_platform_down{{platform="{plat}"}} {1 if v.get("disabled") else 0}')
            lines.append(f'multihub_platform_fails{{platform="{plat}"}} {v.get("fails", 0)}')
        # 共享状态里 enabled 可能缺失（旧网关进程写的状态文件），回退到本地快照。
        from core.auto_route import config_snapshot
        enabled_flag = state.get("enabled")
        if enabled_flag is None:
            enabled_flag = config_snapshot().get("enabled", True)
        lines += ["# HELP multihub_auto_route_enabled 自动路由开关（网关共享状态）",
                  "# TYPE multihub_auto_route_enabled gauge",
                  f'multihub_auto_route_enabled {1 if enabled_flag else 0}',
                  "# HELP multihub_config_loaded_at 网关最近一次配置热加载时间戳（秒）",
                  "# TYPE multihub_config_loaded_at gauge",
                  f'multihub_config_loaded_at {float(state.get("config_loaded_at") or config_snapshot().get("__loaded", 0)):.0f}']
        body = (chr(10).join(lines) + chr(10)).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass

    def do_POST(self) -> None:  # noqa: N802
        self._req_id()
        path = urlparse(self.path).path
        if self._reject_foreign_request():
            return
        if path == "/api/refresh/stream":
            # SSE：同步逐账号查余额，每查完一个立即推送，前端逐条渲染。
            self._stream_refresh()
            return
        elif path == "/api/account/refresh":
            data = self._read_body()
            if data is None:
                return
            self._json(self.svc.refresh_account(str(data.get("uid", ""))))
        elif path == "/api/aliases":
            data = self._read_body()
            if data is None:
                return
            self._json(self.svc.set_alias(str(data.get("key", "")), str(data.get("value", ""))))
        elif path == "/api/pause":
            data = self._read_body()
            if data is None:
                return
            from core.service import set_account_paused
            self._json(set_account_paused(str(data.get("uid", "")), bool(data.get("paused"))))
        elif path == "/api/priority":
            data = self._read_body()
            if data is None:
                return
            from core.service import set_account_priority
            self._json(set_account_priority(str(data.get("uid", "")), bool(data.get("priority"))))
        elif path == "/api/delete-account":
            data = self._read_body()
            if data is None:
                return
            from core.service import delete_account
            self._json(delete_account(str(data.get("uid", ""))))
        elif path == "/api/login/start":
            from core import device_login
            self._json(device_login.start())
        elif path == "/api/login/install":
            data = self._read_body()
            if data is None:
                return
            from core import device_pool
            self._json(device_pool.install(data, str(data.get("label") or "")))
        elif path == "/api/import-credential":
            # 粘贴令牌 JSON → 反代池 + 面板 + 签到 + 保活，一次完成。
            # 前端把用户原文解析后包成 {"payload": ...}，这里不碰原始字符串。
            data = self._read_body()
            if data is None:
                return
            from core import credential_import
            self._json(credential_import.import_accounts(data.get("payload")))
        elif path == "/api/checkin":
            # 真签到：调用 signin.py（全账号、幂等），不是 HubService.checkin 的只读状态。
            # 后台线程执行，避免签到脚本的长网络等待阻塞面板响应。
            import subprocess
            import threading
            import time as _t
            script = ROOT / "signin" / "signin.py"
            from core.adapter import DATA_DIR, write_json
            status_file = DATA_DIR / "checkin-manual-status.json"
            signin_log = ROOT / "signin" / "signin.log"
            started = int(_t.time() * 1000)
            # 立即写 RUNNING 覆盖上次残留；silent 模式报告只落 signin.log，不写 stdout
            write_json(status_file, {"ok": False, "result": "RUNNING",
                                     "report": "签到进行中", "at": started}, backup=False)
            try:
                offset = signin_log.stat().st_size if signin_log.exists() else 0
            except OSError:
                offset = 0

            def _run_checkin():
                status = {"ok": False, "result": "ERROR", "report": "未执行", "at": int(_t.time() * 1000)}
                try:
                    # 面板手动签到必须立即执行：显式关闭计划任务的随机启动抖动。
                    import os as _os
                    env = {**_os.environ, "WB_SIGNIN_JITTER_S": "0"}
                    p = subprocess.run([sys.executable, str(script), "silent"],
                                       cwd=str(ROOT), timeout=600, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       check=False)
                    # silent 报告格式：[YYYY-MM-DD HH:MM:SS] {json}，只取本次新增部分
                    new = ""
                    try:
                        with signin_log.open("rb") as f:
                            f.seek(offset)
                            new = f.read().decode("utf-8", "replace")
                    except OSError:
                        pass
                    # 只认汇总汇报：step / config_warning 也会写 JSON 行，末行未必是汇总。
                    summary_results = ("ALL", "CLAIMED", "ALREADY", "INACTIVE", "NO_CAMPAIGN",
                                       "ERROR", "UNKNOWN", "NETWORK", "TIMEOUT", "NEED_AUTH",
                                       "NO_AUTH", "NO_SESSION", "AUTH_REJECTED", "NO_ACCOUNTS")
                    d = None
                    for ln in new.splitlines():
                        if "] {" not in ln:
                            continue
                        try:
                            row = json.loads(ln.split("] ", 1)[1])
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("result") in summary_results \
                                and "report" in row:
                            d = row  # 取最后一个汇总行
                    if d:
                        status.update({"ok": bool(d.get("result") not in
                                                  ("ERROR", "NO_AUTH", "NO_SESSION")),
                                       "result": d.get("result"), "report": d.get("report"),
                                       "status": d.get("status")})
                    else:
                        status["report"] = "签到完成但未找到汇总汇报（exit %s）" % p.returncode
                except Exception as e:
                    status["report"] = "签到执行异常：%s" % str(e)[:100]
                status["at"] = int(_t.time() * 1000)
                try:
                    write_json(status_file, status, backup=False)
                except Exception:
                    pass

            threading.Thread(target=_run_checkin, daemon=True, name="manual-checkin").start()
            self._json({"ok": True, "started_at": started, "message": "签到已开始，正在后台执行"})
        else:
            self._json({"error": "not found"}, 404)


class GatewayHandler(LocalOnlyMixin, BaseHTTPRequestHandler):
    svc: HubService

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _reject_foreign_request(self) -> bool:  # type: ignore[no-untyped-def]
        """网关在隧道模式下放行非本地 Host；面板仍用父类本地限制。

        放行仅由 HUB_ALLOW_TUNNEL_HOST=1 开启，且端口级生效：面板进程不设此变量。
        安全边界由 API key 白名单承担。
        """
        from core import gateway_keys as gk
        if not gk.ALLOW_TUNNEL_HOST:
            return super()._reject_foreign_request()
        # 隧道模式仍拒绝带外部 Origin 的浏览器请求（api key 客户端通常不发 Origin）
        origin = (self.headers.get("origin") or "").strip()  # type: ignore[attr-defined]
        if origin:
            o = urlparse(origin)
            if o.hostname not in ("127.0.0.1", "localhost", "::1", "localhost.run"):
                self._json({"error": "forbidden origin"}, 403)  # type: ignore[attr-defined]
                return True
        return False

    def _authorize(self) -> dict[str, Any] | None:
        """校验 API key 白名单；失败时已回 401，返回 None。"""
        from core import gateway_keys as gk
        info = gk.authenticate(self.headers)
        if info is None:
            self._json({"error": {"message": "invalid api key", "type": "authentication_error"}}, 401)
            return None
        self._key_info = info  # type: ignore[attr-defined]
        return info

    def _check_model(self, model: str) -> bool:
        """校验当前 key 是否允许指定模型；失败时已回 403，返回 False。"""
        from core import gateway_keys as gk
        info = getattr(self, "_key_info", {})
        if gk.model_allowed(info, model):
            return True
        self._json({"error": {"message": f"model '{model}' not allowed for this api key",
                              "type": "permission_error"}}, 403)
        return False

    def _json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        if getattr(self, "_request_id", ""):
            self.send_header("x-request-id", self._request_id)
        self.end_headers()
        # 客户端（浏览器/超时测试）可能在响应写完前断开，write 会抛
        # ConnectionAbortedError/BrokenPipeError。这是正常现象，静默忽略，
        # 否则线程抛异常并留下 ConnectionAbortedError 堆栈。
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        self._req_id()
        if self._reject_foreign_request():
            return
        if self._authorize() is None:
            return
        path = urlparse(self.path).path
        if path == "/v1/models":
            # 默认只列统一别名：客户端不必关心平台，后台自动代理 + 失败换平台。
            # 需要绑定具体平台时仍可手填 "平台/模型"（见 ALIAS_ROUTES / declared_models）。
            # capabilities 反映「网关能否处理该请求」而非某一家上游：tools/图片请求会被
            # 自动路由到 toolCapable 池，所以只要别名在该池有可用路由就声明 tools/vision；
            # 池随配置热加载变化，这里也用同一份快照计算，避免硬编码导致的误导。
            from core.auto_route import current_config
            tool_pool = current_config().tool_capable
            models: list[dict[str, Any]] = [
                {"id": a, "object": "model",
                 "owned_by": "workbuddy" if a == "hy4flash-free" else "multi-ai-hub",
                 "capabilities": ["tools", "vision"] if any(
                     p in tool_pool for p, _ in ALIAS_ROUTES[a]) else ["text"]}
                for a in ALIAS_ROUTES
            ]
            # 按 key 的模型白名单过滤：客户端只看到自己能用的模型
            from core import gateway_keys as gk
            info = getattr(self, "_key_info", {})
            if info.get("models") is not None:
                models = [m for m in models if gk.model_allowed(info, m["id"])]
            self._json({"object": "list", "data": models})
        elif path in ANTHROPIC_PATHS:
            self._proxy_anthropic(path, b"")
        else:
            self._json({"error": {"message": "not found", "type": "invalid_request"}}, 404)

    def _proxy_anthropic(self, path: str, body: bytes) -> None:
        """原生处理 Anthropic /v1/messages（不再透传 8789）。"""
        import core.workbuddy_native as wn
        if path == "/v1/messages/count_tokens":
            # count_tokens 轻量本地估算，避免依赖 8789
            try:
                payload = json.loads(body or b"{}")
                txt = json.dumps(payload.get("messages") or [], ensure_ascii=False)
                self._json({"type": "count_tokens", "count": wn.estimate_tokens(txt)})
            except ValueError:
                self._json({"type": "error", "error": {"type": "invalid_request", "message": "invalid json"}}, 400)
            return
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            self._json({"type": "error", "error": {"type": "invalid_request", "message": "invalid json"}}, 400)
            return
        # workbuddy/模型 前缀：剥掉后走原生协议（上游不认识带前缀的模型名，直接传会 11102）
        model_name = payload.get("model") if isinstance(payload.get("model"), str) else ""
        # API key 模型白名单：按客户端传入的原始模型名（含 Claude 别名）校验
        if not self._check_model(model_name):
            return
        forced_wb = False
        if model_name.startswith("workbuddy/"):
            # 显式 workbuddy/ 前缀：剥掉给上游，但强制 WorkBuddy，不进自动路由池。
            forced_wb = True
            payload = {**payload, "model": model_name[len("workbuddy/"):]}
            model_name = payload["model"]
        elif "/" in model_name:
            handled, resp = _dispatch_platform_model(self.svc, model_name, payload)
            if handled:
                self._json(resp, 200 if resp.get("type") != "error" else 400)
                return
        preferred = self.headers.get("x-wb-account")
        # 统一别名 → 按能力分级 + 会话 sticky 选平台。
        # 显式前缀（workbuddy/xxx 或 平台/xxx）已在上面处理，这里只处理别名。
        model_name = payload.get("model") if isinstance(payload.get("model"), str) else ""
        from core.auto_route import (affinity_keys, current_config, filter_routes,
                                     request_features, route_log, session_hash, should_migrate)
        from core.route_policy import get_sticky_router
        shash = session_hash(payload, self.headers.get("x-hub-session"))
        feature = request_features(payload)
        picked: tuple[str, str] | None = None
        if model_name == "deepseek-intl":
            # 国际版别名：原样透传给原生层（它按别名强制 realm='intl'），
            # 不进能力池/sticky，避免被改写回国内模型或混选国内号。
            picked = ("workbuddy", "deepseek-intl")
        elif forced_wb:
            # 显式 workbuddy/ 前缀：直接绑定 WorkBuddy，跳过能力池与 sticky。
            picked = ("workbuddy", model_name)
        else:
            base_routes = alias_routes(model_name)
            cfg = current_config()
            if not cfg.enabled:
                base_routes = [(p, m) for p, m in base_routes if p == "workbuddy"] or base_routes
            from core.governance import GOVERNANCE
            logged = self._logged_platforms()
            excluded = {p for p in logged if GOVERNANCE.is_platform_down(p)}
            routes = filter_routes(base_routes, feature, logged, config=cfg, exclude=excluded)
            if routes:
                aff = affinity_keys(payload, self.headers.get("x-hub-session"))
                router = get_sticky_router(routes)
                picked = router.pick(aff, logged, model=normalize_alias(model_name))
        if picked and picked[0] == "workbuddy":
            payload = {**payload, "model": picked[1]}
        elif model_name in ALIAS_ROUTES:
            # 兜底：该特征下无可用池，仍走 WorkBuddy（保持旧行为）
            wb_model = next((mid for pid, mid in ALIAS_ROUTES[model_name] if pid == "workbuddy"), None)
            if wb_model:
                payload = {**payload, "model": wb_model}
        try:
            status, result, is_stream, meta = wn.handle_messages(payload, preferred)
        except Exception as e:
            self._json({"type": "error", "error": {"type": "api_error",
                        "message": f"网关内部错误：{str(e)[:150]}"}}, 500)
            return
        # WorkBuddy 原生路径也记一条路由日志，保持面板统计口径统一。
        # 流式时 usage 要等生成器消费完才有值，所以推迟到流结束后再记，
        # 否则 in/out 恒为空，面板 token 统计对 WB 完全失效。
        def _wb_route_log(ok_flag: bool | None = None) -> None:
            if ok_flag is None:
                ok_flag = status < 400  # 运行时读取，不在定义时绑定
            try:
                route_log(endpoint="anthropic", session_hash=shash,
                          platform=picked[0] if picked else "workbuddy",
                          model=str(payload.get("model") or model_name), reason=feature,
                          ok=ok_flag,
                          error_type=(str((result.get("error") or {}).get("type") or "")
                                      if isinstance(result, dict) else ""),
                          usage=meta.get("usage") if isinstance(meta, dict) else None,
                          request_id=getattr(self, "_request_id", ""))
            except Exception:
                pass
        if not is_stream:
            _wb_route_log()
        if is_stream:
            self.send_response(status)
            self.send_header("content-type", "text/event-stream; charset=utf-8")
            self.send_header("cache-control", "no-cache")
            self.send_header("connection", "close")
            self.send_header("x-accel-buffering", "no")
            self.send_header("x-wb-model-used", str(meta.get("used_model", "")))
            self.end_headers()
            try:
                for chunk in result:
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()  # 立即送出，避免客户端长时间等不到字节而读超时
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                # 上游/翻译器异常必须在流内告知客户端，否则半截流会让客户端报 ECONNRESET。
                from core.workbuddy_native import format_sse, safe_error
                try:
                    self.wfile.write(format_sse("error", {
                        "type": "error",
                        "error": {"type": "api_error", "message": safe_error(e)},
                    }).encode("utf-8"))
                    self.wfile.write(format_sse("message_stop", {"type": "message_stop"}).encode("utf-8"))
                except (BrokenPipeError, ConnectionResetError):
                    pass
            finally:
                _wb_route_log()
        else:
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("x-wb-model-used", str(meta.get("used_model", "")))
            data = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    _LOGGED_CACHE_TTL = 300.0  # WorkBuddy discover_accounts 解密 6 账号约 3s，不能每请求调用
    _logged_cache: tuple[float, frozenset[str]] | None = None  # 类级：handler 每请求新建实例
    _logged_cache_lock = threading.Lock()

    def _logged_platforms(self) -> set[str]:
        now = time.monotonic()
        cached = GatewayHandler._logged_cache
        if cached and now - cached[0] < self._LOGGED_CACHE_TTL:
            return set(cached[1])
        with GatewayHandler._logged_cache_lock:
            cached = GatewayHandler._logged_cache
            if cached and now - cached[0] < self._LOGGED_CACHE_TTL:
                return set(cached[1])
            out: set[str] = set()
            for pid, adapter in self.svc.adapters.items():
                try:
                    if adapter.discover_accounts():
                        out.add(pid)
                except Exception:
                    pass
            GatewayHandler._logged_cache = (now, frozenset(out))
            return out



    def _auto_chat(self, payload: dict[str, Any], model: str, preferred: str | None,
                   shash: str, endpoint: str, *, first_route: tuple[str, str] | None = None,
                   aff_keys: list[str] | None = None, request_id: str = ""
                   ) -> dict[str, Any]:
        """按能力分级 + 会话 sticky 路由（OpenAI 端点）。

        first_route 用于 Anthropic 端点已选好平台的场景（避免二次选择）。
        aff_keys 由调用方算好，保证 pick/advance 全程用同一套亲和键。
        """
        from core.auto_route import (ErrorClass, affinity_keys, classify_error, current_config,
                                     filter_routes, has_large_image, request_features,
                                     route_log, should_migrate)
        from core.route_policy import get_sticky_router

        feature = request_features(payload)
        routes = alias_routes(model)
        if not routes:  # 具体平台模型名或未知别名：至少提供 WorkBuddy 回退
            routes = [(p, m) for p, m in alias_routes(normalize_alias(model))] or \
                     [("workbuddy", workbuddy_model_map().get(model, model))]
        cfg = current_config()
        if not cfg.enabled:
            routes = [(p, m) for p, m in routes if p == "workbuddy"] or [("workbuddy", model)]
        from core.governance import GOVERNANCE
        logged = self._logged_platforms()
        # 平台级熔断：连续失败的渠道显式排除（显式 pinned 不受影响）。
        excluded = {p for p in logged if GOVERNANCE.is_platform_down(p)}
        routes = filter_routes(routes, feature, logged, config=cfg, exclude=excluded)
        if not routes:
            # 所有渠道都被平台级熔断/能力池排除时，明确报错，别返回空 {} 让客户端误判成功。
            return {"error": {"message": "所有可用渠道暂时不可用（熔断中），请稍后重试",
                              "type": "all_routes_unavailable", "request_id": request_id}}
        router = get_sticky_router(routes)

        result: dict[str, Any] = {}
        keys = aff_keys or affinity_keys(payload)
        pid, mid = first_route or router.pick(keys, logged, model=normalize_alias(model))
        reason = feature if not first_route else "pinned-by-anthropic"
        tried: list[str] = []
        for _ in range(len(routes) + 1):
            if not pid:
                break
            tried.append(pid)
            result = self.svc.chat(pid, mid, payload, preferred, session_key=shash)
            err = result.get("error") or {}
            empty = "error" not in result and not _has_answer_content(_openai_to_anthropic(result, mid))
            ok = "error" not in result and not empty
            err_cls = classify_error(result) if "error" in result or empty else ""
            transient = err_cls == ErrorClass.EDGE if "error" in result else empty
            if ok:
                GOVERNANCE.note_platform_success(pid)
            elif transient:
                GOVERNANCE.note_platform_failure(pid, str(err.get("message") or err.get("type") or "empty"))
            route_log(endpoint=endpoint, session_hash=shash, platform=pid, model=mid,
                      reason=reason, ok=ok,
                      error_type="" if ok else (err_cls or str(err.get("type") or "empty_content")),
                      usage=result.get("usage") if isinstance(result.get("usage"), dict) else None,
                      request_id=request_id)
            if ok:
                if isinstance(result.get("usage"), dict):
                    result["usage"]["routed_platform"] = pid
                break
            if "error" in result and not should_migrate(result):
                break  # 参数/认证错误，换平台无意义
            if has_large_image(payload):
                break  # 大图片重试会重复传输，且容易再次超限；直接把错误返回给客户端
            pid, mid = router.advance(keys, logged, model=normalize_alias(model))
            reason = "fallback"  # 之后的尝试记为失败迁移，便于观测
        if "error" in result and isinstance(result.get("error"), dict):
            result["error"].setdefault("tried_platforms", tried)
            result["error"].setdefault("reason", reason)
            if request_id:
                result["error"].setdefault("request_id", request_id)
        return result

    def _send_openai_sse(self, result: dict[str, Any]) -> None:
        """把聚合好的 chat.completion 作为 OpenAI SSE 流发出去。

        WorkBuddy 等客户端以 stream=true 请求并期待 SSE；上游虽是流式的，但
        _auto_chat 聚合成了完整结果，这里按 chat.completion.chunk 规范拆块补回。
        """
        rid = getattr(self, "_request_id", "") or uuid.uuid4().hex
        created = int(result.get("created") or time.time())
        model = str(result.get("model") or "")
        choices = result.get("choices") or []
        first = choices[0] if choices and isinstance(choices[0], dict) else {}
        msg = first.get("message") or {}
        finish = first.get("finish_reason") or "stop"

        def chunk(delta: dict[str, Any], fr: Any = None) -> str:
            obj = {"id": rid, "object": "chat.completion.chunk", "created": created,
                   "model": model, "choices": [{"index": 0, "delta": delta,
                                                 "finish_reason": fr}]}
            return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"

        self.send_response(200)
        self.send_header("content-type", "text/event-stream; charset=utf-8")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "close")
        self.send_header("x-accel-buffering", "no")
        self.end_headers()
        try:
            self.wfile.write(chunk({"role": "assistant", "content": ""}).encode("utf-8"))
            content = msg.get("content")
            if content:
                # 按较小块切分，保证客户端能持续收到字节（也避免单块过大被代理缓冲）
                text = str(content)
                step = 512
                for i in range(0, len(text), step):
                    self.wfile.write(chunk({"content": text[i:i + step]}).encode("utf-8"))
                    self.wfile.flush()
            tools = msg.get("tool_calls") or []
            for idx, tc in enumerate(tools):
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                self.wfile.write(chunk({"tool_calls": [{
                    "index": idx, "id": tc.get("id"), "type": "function",
                    "function": {"name": fn.get("name"), "arguments": ""},
                }]}).encode("utf-8"))
                args = str(fn.get("arguments") or "")
                for i in range(0, len(args), 512):
                    self.wfile.write(chunk({"tool_calls": [{
                        "index": idx, "function": {"arguments": args[i:i + 512]},
                    }]}).encode("utf-8"))
            self.wfile.write(chunk({}, finish).encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_POST(self) -> None:  # noqa: N802
        self._req_id()
        from core.auto_route import reload_config
        reload_config()  # 每个请求热加载：改配置无需重启网关
        if self._reject_foreign_request():
            return
        if self._authorize() is None:
            return
        path = urlparse(self.path).path
        if path in ANTHROPIC_PATHS:
            n = 0
            try:
                n = int(self.headers.get("content-length") or 0)
            except ValueError:
                self._json({"error": {"message": "invalid content-length", "type": "invalid_request"}}, 400)
                return
            if n < 0 or n > MAX_BODY_BYTES:
                self._json({"error": {"message": "body too large", "type": "invalid_request"}}, 413)
                return
            # 大请求削峰告警：社区实测 58万-70万 token 连发会触发 11140 账号级风控。
            # 不阻断请求（不影响使用），但留下告警供排查；建议拆分超大上下文。
            if n > 2 * 1024 * 1024:
                try:
                    import core.workbuddy_native as _wn
                    _wn.LOG_MANAGER.append(f"[large-request] Anthropic 请求体 {n} 字节，建议拆分上下文以降低 11140 风险")
                except Exception:
                    pass
            self._proxy_anthropic(path, self.rfile.read(n))
            return
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._json({"error": {"message": "not found", "type": "invalid_request"}}, 404)
            return
        _cl = 0
        try:
            _cl = int(self.headers.get("content-length") or 0)
        except ValueError:
            pass
        if _cl > 2 * 1024 * 1024:
            try:
                import core.workbuddy_native as _wn
                _wn.LOG_MANAGER.append(f"[large-request] OpenAI 请求体 {_cl} 字节，建议拆分上下文以降低 11140 风险")
            except Exception:
                pass
        payload = self._read_body()
        if payload is None:
            return
        model = str(payload.get("model") or "")
        if not self._check_model(model):
            return
        stream = bool(payload.get("stream"))
        explicit = "/" in model
        preferred = self.headers.get("x-hub-account")
        from core.auto_route import session_hash, route_log, request_features
        shash = session_hash(payload, self.headers.get("x-hub-session"))

        if explicit:
            platform, _, real_model = model.partition("/")
            result = self.svc.chat(platform, real_model, payload, preferred, session_key=shash)
            route_log(endpoint="openai", session_hash=shash, platform=platform, model=real_model,
                      reason="pinned", ok="error" not in result,
                      request_id=getattr(self, "_request_id", ""),
                      error_type=str((result.get("error") or {}).get("type") or ""))
        else:
            result = self._auto_chat(payload, model, preferred, shash, "openai")
        if not result or (isinstance(result, dict) and "error" not in result
                          and not result.get("choices") and not result.get("content")):
            result = {"error": {"message": "网关未返回可用结果，请稍后重试",
                                "type": "empty_response", "request_id": getattr(self, "_request_id", "")}}
        status = openai_error_status(result)
        if stream and status == 200:
            self._send_openai_sse(result)
        else:
            self._json(result, status)


def main(argv: list[str] | None = None) -> int:
    utf8_stdout()
    parser = argparse.ArgumentParser(description="多平台签到/反代/面板统一框架")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("status")
    p.add_argument("--service", action="store_true", help="同时检查面板/网关服务是否存活")
    sub.add_parser("config-check")  # 校验配置/状态文件结构
    p = sub.add_parser("selftest")
    p.add_argument("--json", action="store_true", help="结构化 JSON 输出，便于监控接入")
    p.add_argument("--offline", action="store_true", help="跳过联网 chat 冒烟（不消耗额度）")
    p = sub.add_parser("probe")
    p.add_argument("--platform", help="只探测指定平台（默认探测所有已登录平台）")
    sub.add_parser("sync")  # 自动识别并纳管所有平台账号到签到/网关/面板
    sub.add_parser("session-sync")  # 客户端重登后：把新令牌同步到网关池+签到快照
    p = sub.add_parser("checkin")
    p.add_argument("--platform")
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=8798)
    p = sub.add_parser("gateway")
    p.add_argument("--port", type=int, default=8899)
    args = parser.parse_args(argv)

    svc = build_service()
    if args.cmd == "status":
        cmd_status(svc, service=args.service)
    elif args.cmd == "config-check":
        return cmd_config_check()
    elif args.cmd == "selftest":
        return cmd_selftest(svc, offline=args.offline, as_json=args.json)
    elif args.cmd == "probe":
        return cmd_probe(svc, platform=args.platform)
    elif args.cmd == "sync":
        cmd_sync(svc)
    elif args.cmd == "session-sync":
        return cmd_session_sync()
    elif args.cmd == "checkin":
        cmd_checkin(svc, args.platform)
    elif args.cmd == "serve":
        ensure_port_free(args.port, "面板")
        handler = type("BoundPanelHandler", (PanelHandler,), {"svc": svc})
        print(f"面板 http://127.0.0.1:{args.port}/")
        ThreadingHTTPServer(("127.0.0.1", args.port), handler).serve_forever()
    elif args.cmd == "gateway":
        ensure_port_free(args.port, "网关")
        import core.workbuddy_native as wn
        wn.LOG_MANAGER.start()  # 日志定时清理守护线程（1h 检查 / 14 天过期）
        handler = type("BoundGatewayHandler", (GatewayHandler,), {"svc": svc})
        print(f"网关 http://127.0.0.1:{args.port}/v1")
        ThreadingHTTPServer(("127.0.0.1", args.port), handler).serve_forever()
    return 0


def ensure_port_free(port: int, name: str) -> None:
    """启动前检查端口，占用时给出可操作的提示而不是抛 WinError 10048。"""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
    except OSError as e:
        pid = netstat_listening_pid(port)
        hint = f" PID {pid}" if pid else ""
        raise SystemExit(
            f"端口 {port} 已被占用{hint}（{name}可能已在运行）。\n"
            f"  查看服务：python hub.py status --service\n"
            f"  或换端口：--port {port + 1}（原错误：{str(e)[:80]}）"
        )


if __name__ == "__main__":
    raise SystemExit(main())
