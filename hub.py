#!/usr/bin/env python3
"""多平台统一入口：签到 / 网关 / 面板。

用法：
    python hub.py status              # 查看六家平台接入状态
    python hub.py checkin             # 跑所有平台签到，结果写 data/signin.jsonl
    python hub.py checkin --platform qwenwork
    python hub.py serve --port 8798   # 本地面板（与 WorkBuddy 8799 区分）
    python hub.py gateway --port 8899 # OpenAI 兼容反代网关 /v1/chat/completions
    python hub.py selftest            # 框架自检（联网冒烟，确认登录态与协议就绪）

设计：只依赖标准库；平台协议在 adapters/ 下逐个补；未实现的平台返回
UNSUPPORTED / 协议待补，不伪造额度或签到成功。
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


# 统一模型别名：cc-switch / Claude Desktop 里只显示这些名字，后台自动代理到
# 任一已登录平台的对应模型（按 alias_routes 顺序尝试，失败/限流自动换平台）。
# 若客户端显式写 "平台/模型"，仍可按前缀硬绑到指定平台。
ALIAS_ROUTES: dict[str, tuple[tuple[str, str], ...]] = {
    "deepseek-v4.1-flash": (
        ("workbuddy", "deepseek-v4.1-flash"),
        ("traework", "deepseek-v4.1-flash"),
        ("xiaohuanxiong", "sn-deepseek-v4-1-flash-1017"),
        ("qwenwork", "deepseek-flash"),
    ),
    # WorkBuddy 已升级到 glm-5.4（上游实测 5.4 可用、5.4-flash 不存在）；
    # 其它平台没有 5.4，仍用各自 5.3。统一别名保持 glm-5.3 兼容现有客户端配置。
    "glm-5.3": (
        ("workbuddy", "glm-5.4"),
        ("traework", "glm-5.3"),
        ("xiaohuanxiong", "sn-glm-5-3"),
        ("qwenwork", "glm-5.3"),
    ),
    "kimi-k3.1-pro": (
        ("workbuddy", "kimi-k3-1"),
        ("xiaohuanxiong", "sn-kimi-k3-1-pro"),
        ("qwenwork", "kimi-k3.1-pro"),
        ("traework", "kimi-k3"),
    ),
    # 免费档只在 WorkBuddy 有真实服务；自动路由表为空时回退到 WorkBuddy。
    "hy4flash-free": (
        ("workbuddy", "hy4flash-free"),
    ),
}

# Claude 系别名 → 统一别名（保留现有客户端配置，不改 base_url 就想切自动路由时）
CLAUDE_TO_ALIAS = {
    # 桌面端 inferenceModels 的 name 必须是一一对应的 claude-* 格式：
    # opus/sonnet/fable 三个名字分别映射到 kimi/glm/ds，供三模型 skill 使用。
    "claude-opus-1":   "kimi-k3.1-pro",
    "claude-sonnet-1": "glm-5.3",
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


def native_stream_enabled() -> bool:
    """真流式开关：和热加载共用同一份 RouteConfig 快照，避免双读源不一致。"""
    from core.auto_route import current_config
    return current_config().stream_mode.lower() == "native"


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
    """若 model 是 平台/模型 前缀且平台非 workbuddy，调适配器返回 Anthropic dict。
    返回 (handled, response)。"""
    platform, _, real_model = model.partition("/")
    if not real_model or platform == "workbuddy":
        return False, {}
    adapter = svc.adapters.get(platform)
    if not adapter:
        return True, {"type": "error", "error": {"type": "invalid_request",
                      "message": f"未知平台 {platform}"}}
    openai_req = {
        "model": real_model,
        "messages": _anthropic_to_openai_messages(req),
        "max_tokens": req.get("max_tokens") or 4096,
        "stream": False,  # 新平台统一走非流式聚合，避免两套流式翻译
    }
    # 工具定义：Anthropic input_schema → OpenAI function.parameters
    tools = [{"type": "function", "function": {
        "name": t["name"], "description": t.get("description") or "",
        "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
        for t in (req.get("tools") or []) if isinstance(t, dict) and isinstance(t.get("name"), str)]
    if tools:
        openai_req["tools"] = tools
        choice = (req.get("tool_choice") or {}).get("type") if isinstance(req.get("tool_choice"), dict) else None
        if choice == "any":
            openai_req["tool_choice"] = "required"
        elif choice == "tool":
            openai_req["tool_choice"] = {"type": "function", "function": {
                "name": (req.get("tool_choice") or {}).get("name")}}
        elif choice == "auto":
            openai_req["tool_choice"] = "auto"
    try:
        result = svc.chat(platform, real_model, openai_req)
    except Exception as e:
        return True, {"type": "error", "error": {"type": "api_error", "message": str(e)[:200]}}
    return True, _openai_to_anthropic(result, real_model)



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
        print("\n客户端版本（适配值 vs 本机实测；漂移建议跑 probe）")
        from core.versions import drift_report
        for r in drift_report(list(svc.adapters)):
            flag = "DRIFT" if r["drifted"] else "~" if r["note"] else "OK"
            cosy = f" cosy={r['cosy']}" if r["cosy"] else ""
            print(f"  [{flag:5s}] {r['platform']:14s} 适配 {r['expected']:8s} / 本机 {r['actual']:10s}{cosy}"
                  + (f"  ({r['note']})" if r["note"] else ""))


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
        # 选最便宜且最常用的 DS 模型
        from core.protocols import VERIFIED_MODELS
        models = VERIFIED_MODELS.get(pid, {})
        model = next((m for m in models if "deepseek" in m.lower()),
                     next(iter(models), adapter.declared_models[0] if adapter.declared_models else ""))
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
    """扫描并纳管所有平台账号：WorkBuddy 写网关池+bind 签到，其余平台报告当前账号。"""
    from core.sync import sync_all, sync_client_session
    # 先做全平台纳管，再把客户端当前登录的新令牌同步到网关池+快照。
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
    print("其它平台当前账号：")
    for platform, accts in (report.get("platforms") or {}).items():
        print(f"  {platform:14s}: {', '.join(accts) if accts else '未登录'}")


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
                        ROOT / "config" / "versions.json",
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
    known = {"workbuddy", "xiaohuanxiong", "traework", "qwenwork"}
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
        smoke_platform = None
        for pid in ("workbuddy", "qwenwork", "xiaohuanxiong", "traework"):
            if any(p["platform"] == pid and p["ok"] for p in status["platforms"]):
                smoke_platform = pid
                break
        if not smoke_platform:
            skipped.append("网关 chat 冒烟（无已登录平台）")
            if not as_json:
                print(f"  [SKIP] {skipped[-1]}")
        else:
            model = "claude-sonnet-1" if smoke_platform == "workbuddy" else \
                next(iter(svc.adapters[smoke_platform].declared_models), "")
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
<title>多平台积分中心</title>
<style>
  :root { color-scheme: light; --bg:#f5f6f8; --card:#fff; --border:#e8eaed; --text:#1a1d21;
          --muted:#6b7280; --subtle:#9ca3af; --brand:#4f46e5; --ok:#059669; --warn:#d97706; --hot:#dc2626; }
  * { box-sizing: border-box; }
  body { margin:0; padding:24px 28px 44px; font-family:"Inter","Segoe UI","Microsoft YaHei",sans-serif;
         background:var(--bg); color:var(--text); -webkit-font-smoothing:antialiased; }
  .app { max-width:1500px; margin:0 auto; }
  header { display:flex; align-items:baseline; justify-content:space-between; gap:12px; margin-bottom:16px; flex-wrap:wrap; }
  h1 { font-size:20px; font-weight:650; letter-spacing:-.3px; margin:0; }
  .meta { color:var(--muted); font-size:12px; }
  .layout { display:grid; grid-template-columns:minmax(0,1.15fr) minmax(0,1fr); gap:16px; align-items:start; }
  .col { display:flex; flex-direction:column; gap:14px; min-width:0; }
  .kpis { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; }
  .kpi { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 16px; }
  .kpi-label { font-size:11px; color:var(--muted); letter-spacing:.3px; }
  .kpi-value { font-size:23px; font-weight:650; letter-spacing:-.5px; margin-top:6px; font-variant-numeric:tabular-nums; }
  .kpi-sub { font-size:11px; color:var(--subtle); margin-top:4px; }
  .accounts { display:grid; grid-template-columns:repeat(2,1fr); gap:10px; }
  .acct { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 16px; }
  .acct-head { display:flex; align-items:center; gap:9px; }
  .avatar { width:30px; height:30px; border-radius:9px; display:grid; place-items:center; color:#fff;
            font-size:13px; font-weight:600; flex-shrink:0; }
  .acct-name { font-size:13px; font-weight:600; }
  .acct-uin { font-size:11px; color:var(--subtle); font-variant-numeric:tabular-nums; }
  .plat-tag { font-size:10px; color:var(--muted); background:#f1f3f5; border-radius:4px; padding:2px 6px; }
  .edit { margin-left:auto; cursor:pointer; color:var(--subtle); font-size:14px; line-height:1; padding:2px 4px; border-radius:4px; }
  .edit:hover { color:var(--brand); background:#eef2ff; }
  .acct-value { font-size:22px; font-weight:650; letter-spacing:-.4px; margin-top:13px; font-variant-numeric:tabular-nums; }
  .acct-value span { font-size:12px; color:var(--muted); font-weight:400; }
  .bar { height:5px; background:#eef0f3; border-radius:3px; margin-top:10px; overflow:hidden; }
  .bar>i { display:block; height:100%; border-radius:3px; }
  .acct-foot { display:flex; justify-content:space-between; font-size:11px; color:var(--muted); margin-top:7px; }
  .usage { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; }
  .usage-card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:12px 14px; }
  .usage-label { font-size:11px; color:var(--muted); }
  .usage-value { font-size:20px; font-weight:650; letter-spacing:-.4px; margin-top:5px; font-variant-numeric:tabular-nums; }
  .usage-note { font-size:11px; color:var(--subtle); margin-top:4px; }
  .panel { background:var(--card); border:1px solid var(--border); border-radius:12px; overflow:hidden; }
  .panel-head { padding:12px 14px; border-bottom:1px solid var(--border); display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; }
  .panel-title { font-size:14px; font-weight:600; }
  .panel-note { font-size:11px; color:var(--subtle); }
  .table-wrap { overflow-x:auto; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th { text-align:left; font-weight:500; color:var(--muted); background:#fafbfc; padding:9px 12px;
       border-bottom:1px solid var(--border); white-space:nowrap; }
  td { padding:10px 12px; border-bottom:1px solid #f1f2f4; white-space:nowrap; }
  tr:last-child td { border-bottom:0; }
  .num { text-align:right; font-variant-numeric:tabular-nums; }
  .badge { display:inline-flex; align-items:center; gap:6px; padding:3px 9px; border-radius:6px; font-size:11px; font-weight:500; }
  .badge.ok { background:#ecfdf5; color:var(--ok); }
  .badge.warn { background:#fffbeb; color:var(--warn); }
  .badge.hot { background:#fef2f2; color:var(--hot); }
  .dot { width:6px; height:6px; border-radius:50%; background:currentColor; flex-shrink:0; }
  .recover { color:var(--hot); font-size:11px; margin-left:7px; font-variant-numeric:tabular-nums; }
  .err { color:var(--hot); font-size:12px; }
  .dim { color:var(--subtle); font-size:12px; }
  .empty { padding:24px 14px; text-align:center; color:var(--subtle); font-size:12px; }
  header button { padding:7px 14px; border-radius:7px; border:1px solid var(--border); background:var(--brand); color:#fff; cursor:pointer; font-size:12px; }
  header button:disabled { opacity:.5; cursor:default; }
  .modal-mask { position:fixed; inset:0; background:rgba(15,23,42,.45); display:flex; align-items:center; justify-content:center; z-index:100; }
  .modal { background:#fff; border-radius:12px; padding:20px; width:min(460px,92vw); box-shadow:0 20px 60px rgba(0,0,0,.2); }
  .modal-x { cursor:pointer; font-size:18px; color:var(--muted); }
  .modal button { padding:10px 18px; border-radius:8px; border:0; background:var(--brand); color:#fff; cursor:pointer; font-size:13px; }
  .modal button:disabled { opacity:.5; cursor:default; }
  @media (max-width:1100px){ .layout{grid-template-columns:1fr} .kpis,.accounts{grid-template-columns:repeat(2,1fr)} }
</style>
</head>
<body>
<div class="app">
<header>
  <h1>多平台积分中心</h1>
  <div class="meta" id="meta">加载中…</div>
  <button id="checkin-btn" onclick="manualCheckin()" style="background:#059669;margin-right:8px">✓ 手动签到</button>
  <button id="login-btn" onclick="loginStart()">＋ 登录新号</button>
</header>
<div id="login-modal" class="modal-mask" style="display:none">
  <div class="modal">
    <div class="panel-head"><span class="panel-title">登录新号（不影响已登录账号）</span>
      <span class="modal-x" onclick="closeLogin()">×</span></div>
    <div class="panel-note" style="margin:12px 0">点击下方按钮打开官方登录页，用微信扫码或手机号验证码完成登录；本页会自动检测结果并加入账号池。</div>
    <button id="login-open" onclick="openLoginUrl()" disabled>正在获取登录链接…</button>
    <div id="login-status" class="panel-note" style="margin-top:14px">准备中…</div>
  </div>
</div>
<div class="layout">
  <div class="col">
    <div class="kpis" id="kpis"></div>
    <div class="usage" id="usage"></div>
    <div class="accounts" id="accounts"><div class="dim">加载中…</div></div>
  </div>
  <div class="col">
    <div class="panel">
      <div class="panel-head"><span class="panel-title">模型限流状态</span><span class="panel-note" id="status-meta"></span></div>
      <div id="model-status" class="dim" style="padding:14px">加载中…</div>
    </div>
    <div class="panel" style="margin-top:14px">
      <div class="panel-head"><span class="panel-title">平台用量统计（route-log）</span><span class="panel-note">route-log 统计；WorkBuddy 用量见上方“用量”卡片</span></div>
      <div id="platform-usage" class="dim" style="padding:14px">加载中…</div>
    </div>
    <div class="panel" style="margin-top:14px">
      <div class="panel-head"><span class="panel-title">路由观测</span><span class="panel-note" id="route-meta">成功率 / 最近50</span></div>
      <div style="padding:10px 14px 0">
        <input id="release-session" placeholder="session hash / 会话键" style="width:60%;padding:6px;background:#1f2937;color:#e5e7eb;border:1px solid #374151;border-radius:6px">
        <button onclick="releaseSession()" style="background:#b45309">释放会话绑定</button>
        <span id="release-result" class="panel-note" style="margin-left:8px"></span>
      </div>
      <div id="route-stats" class="dim" style="padding:14px">加载中…</div>
    </div>
    <div class="panel" style="margin-top:14px">
      <div class="panel-head"><span class="panel-title">并发状态</span><span class="panel-note">非 WorkBuddy 渠道；in_flight / waiting / limit</span></div>
      <div id="concurrency" class="dim" style="padding:14px">加载中…</div>
    </div>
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
function avatar(name, key) {
  const idx = [...String(key)].reduce((a,c)=>a+c.charCodeAt(0),0) % PALETTE.length;
  const text = (aliasOf(key,name) || '?').trim().slice(0,1).toUpperCase();
  return `<span class="avatar" style="background:${PALETTE[idx]}">${text}</span>`;
}
let CACHE = {};
function renderCredits(data) {
  CACHE.overview = data;
  // WorkBuddy 账号排在最前，其余平台随后；同平台内按余额高的在前
  const rows = [...(data.accounts || [])].sort((a,b) => {
    if (a.platform === 'workbuddy' && b.platform !== 'workbuddy') return -1;
    if (b.platform === 'workbuddy' && a.platform !== 'workbuddy') return 1;
    const ar = typeof a.remain === 'number' ? a.remain : -1;
    const br = typeof b.remain === 'number' ? b.remain : -1;
    return br - ar;
  });
  const ok = rows.filter(r => r.ok && typeof r.remain === 'number' && isFinite(r.remain));
  const remain = ok.reduce((s,r)=>s+r.remain,0);
  const withTotal = ok.filter(r=>typeof r.total==='number' && r.total>0);
  const total = withTotal.reduce((s,r)=>s+r.total,0);
  const used = total ? total - withTotal.reduce((s,r)=>s+r.remain,0) : 0;
  const u = data.usage || {}, g = data.gains || {};
  document.getElementById('meta').textContent = '更新于 ' + data.at + ' · 自动刷新';
  document.getElementById('kpis').innerHTML = [
    ['平台 / 账号', new Set(rows.map(r=>r.platform)).size + ' / ' + rows.length, '已接入 / 已发现'],
    ['总剩余', ok.length ? fmt(remain) : '—', '已提供余额的平台合计'],
    ['今日净变化', fmt((g.today||0)-(u.today||0)), '签到 +' + fmt(g.today||0) + ' · 消耗 -' + fmt(u.today||0)],
    ['今日签到', '+' + fmt(g.today||0), '积分入账'],
  ].map(([label,value,sub]) => `<div class="kpi"><div class="kpi-label">${label}</div><div class="kpi-value">${value}</div><div class="kpi-sub">${sub}</div></div>`).join('');
  document.getElementById('accounts').innerHTML = rows.map(r => {
    const key = r.key || r.platform + ':' + r.uid;
    const head = `<div class="acct-head">${avatar(r.label,key)}
        <div><div class="acct-name">${aliasOf(key,r.label||r.uid)}</div><div class="acct-uin">${r.uin||r.uid||''} <span class="plat-tag">${r.platform}</span></div></div>
        <span class="edit" title="备注名" onclick="editAlias('${key}', '${(r.label||'').replace(/'/g,"")}')">✎</span>
      </div>`;
    if (r.health === 'revoked') return `<div class="acct">${head}<div class="err" style="margin-top:12px">登录态已吊销，请重新登录</div><div class="panel-note">本地令牌未过期不代表上游会话有效，需客户端重新登录</div></div>`;
    if (!r.ok) return `<div class="acct">${head}<div class="err" style="margin-top:12px">${r.error||'查询失败'}</div></div>`;
    const hasRemain = typeof r.remain === 'number' && isFinite(r.remain);
    const hasTotal = typeof r.total === 'number' && isFinite(r.total) && r.total > 0;
    const hasUsed = typeof r.used === 'number' && isFinite(r.used);
    const pct = hasTotal && hasRemain ? r.remain/r.total*100 : 0;
    const color = pct>50 ? 'var(--brand)' : pct>20 ? 'var(--warn)' : 'var(--hot)';
    const value = hasRemain
      ? `${fmt(r.remain)}<span>${hasTotal ? ' / '+fmt(r.total) : ' 无总额度'}</span>`
      : `<span style="font-size:14px">— 该平台无数值余额接口</span>`;
    const foot = hasTotal
      ? `<span>剩余 ${pct.toFixed(1)}%</span><span>已用 ${hasUsed ? fmt(r.used) : '—'}</span>`
      : `<span>${hasUsed ? '已用 '+fmt(r.used) : (r.detail || '无已用数据')}</span>`;
    return `<div class="acct">${head}
      <div class="acct-value" style="${hasRemain?'':'font-size:14px;font-weight:500;color:var(--muted)'}">${value}</div>
      ${hasTotal ? `<div class="bar"><i style="width:${pct.toFixed(1)}%;background:${color}"></i></div>` : ''}
      <div class="acct-foot">${foot}</div>
    </div>`;
  }).join('');
  const us = CACHE.usage || u;
  const tt = us.token_today || {};
  const tokenNote = tt.calls ? `全平台 token ${fmt(tt.in||0)}/${fmt(tt.out||0)} · ${tt.calls} 次` : '无 token 记录';
  const xhxToday = us.xhx_today || 0;
  const xhxNote = xhxToday ? ` · 含小浣熊 ${fmt(xhxToday)}` : '';
  document.getElementById('usage').innerHTML = [
    ['今日', us.today, us.gains_today, 'WB+小浣熊 · ' + tokenNote + xhxNote],
    ['近 7 天', us.last7, us.gains_last7, 'WB+小浣熊反代消耗'],
    ['近 30 天', us.last30, us.gains_last30, 'WB+小浣熊反代消耗'],
  ].map(([label,spent,gain,note]) => `<div class="usage-card"><div class="usage-label">${label}</div><div class="usage-value">-${fmt(spent)} <span style="font-size:13px;color:var(--ok)">+${fmt(gain)}</span></div><div class="usage-note">净 ${fmt((gain||0)-(spent||0))} · ${note}</div></div>`).join('');
}
function renderModelStatus(d) {
  const el = document.getElementById('model-status');
  const items = d.modelStatus || [];
  const credits = (CACHE.overview?.accounts) || [];
  document.getElementById('status-meta').textContent = (d.note || '') + ' · 每 60 秒刷新';
  if (!items.length) { el.innerHTML = '<div class="empty">暂无限流数据（网关无 429 记录时为空）</div>'; return; }
  el.innerHTML = '<div class="table-wrap"><table><thead><tr><th>模型</th><th>账号</th><th>状态</th><th class="num">剩余</th><th class="num">消耗</th></tr></thead><tbody>' +
    items.flatMap(s => {
      const free = /hy4flash|free/i.test(s.model);
      return (s.cells || []).map((c, i) => {
        // 设备授权的新号可能没有 uin，矩阵的 account 就是 uid；两种都要匹配
        const bal = credits.find(b => String(b.uin) === String(c.account)) ||
                    credits.find(b => String(b.uid || '').slice(0, 8) === String(c.account).slice(0, 8));
        const remain = bal && typeof bal.remain === 'number' ? fmt(bal.remain) : '—';
        const used = free ? '<span style="color:var(--ok)">免费</span>'
                          : (bal && typeof bal.used === 'number' ? fmt(bal.used) : '—');
        const key = bal ? (bal.key || bal.platform+':'+bal.uid) : c.account;
        const displayName = bal ? aliasOf(key, c.name || c.account) : (c.name || c.account);
        const limited = c.state === 'limited';
        // 账号级冷却（登录态失效/整号限流）对该账号所有模型都成立，需要和模型级区分，
        // 否则用户会以为只有这一个模型不能用。
        const scopeTag = limited && c.reason === 'account'
          ? `<span class="recover" style="opacity:.75">整号停用</span>` : '';
        const badge = limited
          ? `<span class="badge hot"><span class="dot"></span>限流中</span>${scopeTag}<span class="recover">${c.recovery || ''} 恢复</span>`
          : `<span class="badge ok"><span class="dot"></span>正常</span>`;
        const model = i === 0 ? `<td rowspan="${(s.cells||[]).length}"><b>${s.model}</b><div class="panel-note" style="margin-top:4px">${free ? '免费模型 · ' : ''}429 ${s.rate429||0} 次</div></td>` : '';
        return `<tr>${model}<td>${displayName}</td><td>${badge}</td><td class="num">${remain}</td><td class="num">${used}</td></tr>`;
      });
    }).join('') + '</tbody></table></div>';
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
// 释放会话亲和绑定：切换话题/账号后主动清掉旧 sticky
async function releaseSession() {
  const input = document.getElementById('release-session');
  const result = document.getElementById('release-result');
  const session = (input.value || '').trim();
  if (!session) { result.textContent = '请先填会话键'; return; }
  try {
    const d = await (await fetch('/api/session/release', {
      method:'POST', headers:{'content-type':'application/json'},
      body: JSON.stringify({session})
    })).json();
    result.textContent = d.ok ? ('已释放 ' + d.removed + ' 条') : ('失败：' + (d.error || '未知'));
  } catch(e) {
    result.textContent = '请求失败：' + e;
  }
}
// --- 设备授权登录：不退出桌面客户端，扫码/验证码新增账号 ---
let loginState = '', loginTimer = null;
async function loginStart() {
  document.getElementById('login-modal').style.display = 'flex';
  const btn = document.getElementById('login-open');
  const st = document.getElementById('login-status');
  btn.disabled = true; btn.textContent = '正在获取登录链接…'; st.textContent = '正在向 WorkBuddy 申请授权…';
  try {
    const d = await (await fetch('/api/login/start',{method:'POST'})).json();
    if (d.error) { st.textContent = d.error; return; }
    loginState = d.state;
    btn.dataset.url = d.url; btn.disabled = false; btn.textContent = '打开官方登录页';
    st.textContent = '登录链接已就绪。打开后在页面里扫码或输入手机号验证码，完成后本页会自动检测。';
    if (loginTimer) clearInterval(loginTimer);
    loginTimer = setInterval(loginPoll, 3000);
  } catch(e) { st.textContent = '获取登录链接失败：' + e; }
}
function openLoginUrl() {
  const url = document.getElementById('login-open').dataset.url;
  if (url) window.open(url, '_blank', 'noopener');
}
async function loginPoll() {
  if (!loginState) return;
  const st = document.getElementById('login-status');
  try {
    const d = await (await fetch('/api/login/poll?state=' + encodeURIComponent(loginState))).json();
    if (d.status === 'pending') { st.textContent = '等待登录完成…（请在打开的页面里扫码或输入验证码）'; return; }
    if (d.status === 'error') { st.textContent = d.msg || '登录失败'; clearInterval(loginTimer); loginTimer = null; return; }
    if (d.status === 'ok') {
      st.textContent = '登录成功，正在加入账号池…';
      clearInterval(loginTimer); loginTimer = null;
      const ins = await (await fetch('/api/login/install',{method:'POST',headers:{'content-type':'application/json'},
        body:JSON.stringify({uid:d.uid, uin:d.uin, accessToken:d.accessToken, refreshToken:d.refreshToken,
          expiresIn:d.expiresIn, refreshExpiresIn:d.refreshExpiresIn, nickname:d.nickname})})).json();
      if (ins.error) { st.textContent = '加入账号池失败：' + ins.error; return; }
      st.textContent = '已加入账号池：' + (ins.name || ins.short) + '（' + ins.short + '）';
      load();
    }
  } catch(e) { st.textContent = '轮询失败：' + e; }
}
function closeLogin() {
  document.getElementById('login-modal').style.display = 'none';
  if (loginTimer) { clearInterval(loginTimer); loginTimer = null; }
  loginState = '';
}
function renderPlatformUsage(d) {
  const el = document.getElementById('platform-usage');
  const per = (d && d.platforms) || {};
  const keys = Object.keys(per);
  if (!keys.length) { el.innerHTML = '<div class="empty">暂无路由用量记录</div>'; return; }
  const w = d.window || {};
  const win = (label, days) => { const v = w[label] || {calls:0, in:0, out:0};
    return `<span style="margin-right:14px">${days}：${v.calls} 次 / 入 ${v.in} / 出 ${v.out}</span>`; };
  const summary = '<div class="panel-note" style="margin-bottom:8px">' +
    win('today','今日') + win('last7','7天') + win('last30','30天') + '</div>';
  el.innerHTML = summary + '<div class="table-wrap"><table><thead><tr><th>平台</th><th class="num">调用</th><th class="num">输入 tokens</th><th class="num">输出 tokens</th><th class="num">credit(若有)</th></tr></thead><tbody>' +
    keys.map(k => { const v = per[k]; return `<tr><td>${k}</td><td class="num">${v.calls}</td><td class="num">${v.in}</td><td class="num">${v.out}</td><td class="num">${fmt(v.credit)}</td></tr>`; }).join('') +
    '</tbody></table></div>';
}
function renderRouteStats(d) {
  const el = document.getElementById('route-stats');
  const per = (d && d.platforms) || {};
  const keys = Object.keys(per);
  if (!keys.length) { el.innerHTML = '<div class="empty">暂无路由记录</div>'; return; }
  const rows = keys.map(k => { const v = per[k]; return `<tr><td>${k}</td><td class="num">${v.calls}</td><td class="num">${v.rate}%</td><td class="num">${v.fail}</td></tr>`; }).join('');
  const recent = (d.recent || []).slice(-8).reverse().map(r =>
    `<tr><td>${(r.ts||'').slice(11,19)}</td><td>${r.platform}</td><td>${r.reason}</td><td>${r.ok ? 'OK' : (r.error_type||'FAIL')}</td></tr>`).join('');
  el.innerHTML = '<div class="table-wrap"><table><thead><tr><th>平台</th><th class="num">调用</th><th class="num">成功率</th><th class="num">失败</th></tr></thead><tbody>' + rows + '</tbody></table></div>' +
    '<div class="panel-note" style="margin-top:10px">最近路由</div><div class="table-wrap"><table><thead><tr><th>时间</th><th>平台</th><th>原因</th><th>结果</th></tr></thead><tbody>' + recent + '</tbody></table></div>';
}
async function load() {
  const [overview, models, usage, pusage, rstats, health] = await Promise.all([
    fetch('/api/overview',{cache:'no-store'}).then(r=>r.json()),
    fetch('/api/models',{cache:'no-store'}).then(r=>r.json()),
    fetch('/api/usage',{cache:'no-store'}).then(r=>r.json()),
    fetch('/api/platform-usage',{cache:'no-store'}).then(r=>r.json()),
    fetch('/api/route-stats',{cache:'no-store'}).then(r=>r.json()),
    fetch('/api/health',{cache:'no-store'}).then(r=>r.json()),
  ]);
  CACHE.usage = usage;
  renderCredits(overview);
  renderModelStatus(models);
  renderPlatformUsage(pusage);
  renderRouteStats(rstats);
  renderConcurrency(health);
}
function renderConcurrency(d) {
  const el = document.getElementById('concurrency');
  const per = (d && d.rate_gate) || {};
  const keys = Object.keys(per);
  if (!keys.length) { el.innerHTML = '<div class="empty">暂无并发记录（WorkBuddy 走原生路径不经过此闸门）</div>'; return; }
  el.innerHTML = '<div class="table-wrap"><table><thead><tr><th>平台</th><th class="num">in_flight</th><th class="num">waiting</th><th class="num">limit</th></tr></thead><tbody>' +
    keys.map(k => { const v = per[k]; return `<tr><td>${k}</td><td class="num">${v.in_flight}</td><td class="num">${v.waiting}</td><td class="num">${v.parallel_limit}</td></tr>`; }).join('') +
    '</tbody></table></div>';
}
load().catch(e => { document.getElementById('meta').textContent = '加载失败: ' + e; });
setInterval(load, 10000);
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
        self.wfile.write(body)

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
            self.wfile.write(body)
        elif path == "/api/overview":
            self._json(self.svc.snapshot_credits())
        elif path == "/api/status":
            self._json(self.svc.status())
        elif path == "/api/usage":
            self._json(self.svc.usage())
        elif path == "/api/platform-usage":
            self._json(self.svc.platform_usage())
        elif path == "/api/route-stats":
            from core.auto_route import route_stats
            self._json(route_stats())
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
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        self._req_id()
        path = urlparse(self.path).path
        if self._reject_foreign_request():
            return
        if path == "/api/aliases":
            data = self._read_body()
            if data is None:
                return
            self._json(self.svc.set_alias(str(data.get("key", "")), str(data.get("value", ""))))
        elif path == "/api/login/start":
            from core import device_login
            self._json(device_login.start())
        elif path == "/api/login/install":
            data = self._read_body()
            if data is None:
                return
            from core import device_pool
            self._json(device_pool.install(data, str(data.get("label") or "")))
        elif path == "/api/session/release":
            data = self._read_body()
            if data is None:
                return
            session = str(data.get("session") or "")
            model = str(data.get("model") or "") or None
            if not session:
                self._json({"ok": False, "error": "缺少 session"}, 400)
                return
            # 转发到网关进程：网关内存里的 sticky 绑定只能由它自己清，
            # 否则 30s 后 _save_loop 会把内存状态回写覆盖磁盘删除。
            from urllib.error import URLError
            from urllib.request import Request, urlopen
            body = json.dumps({"session": session, "model": model}).encode("utf-8")
            req = Request("http://127.0.0.1:8899/api/session/release", data=body,
                          headers={"content-type": "application/json",
                                   "host": "127.0.0.1:8899"}, method="POST")
            try:
                with urlopen(req, timeout=10) as resp:
                    self._json(json.loads(resp.read().decode("utf-8")))
            except (URLError, OSError, ValueError) as e:
                self._json({"ok": False, "error": "网关释放失败：%s" % str(e)[:120]}, 502)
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
                    p = subprocess.run([sys.executable, str(script), "silent"],
                                       cwd=str(ROOT), timeout=600,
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

    def _json(self, data: Any, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        if getattr(self, "_request_id", ""):
            self.send_header("x-request-id", self._request_id)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._req_id()
        if self._reject_foreign_request():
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
        # 平台前缀分发：
        #   workbuddy/模型 → 剥掉前缀，走原生协议（上游不认识带前缀的模型名，直接传会 11102）
        #   其它平台/模型   → 走对应适配器
        model_name = payload.get("model") if isinstance(payload.get("model"), str) else ""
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
        if forced_wb:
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
        if picked and picked[0] != "workbuddy":
            # 真流式：仅小浣熊 + 纯文本 + stream:true + 开关开启；失败自动回退聚合路径。
            if (payload.get("stream") is True and picked and picked[0] in ("xiaohuanxiong", "traework")
                    and feature == "plain" and native_stream_enabled()):
                if self._native_stream_anthropic(picked[0], picked[1], payload, shash):
                    return
            # 非 WorkBuddy：适配器只能非流式聚合 → 用 _auto_chat 走 svc.chat 并包装 SSE
            pid, mid = picked
            oa_payload = {
                "model": mid,
                "messages": _anthropic_to_openai_messages(payload),
                "max_tokens": payload.get("max_tokens") or 4096,
                "stream": False,
            }
            # tools 转成 OpenAI 格式（Anthropic input_schema → function.parameters）
            tools = [{"type": "function", "function": {
                "name": t["name"], "description": t.get("description") or "",
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
                for t in (payload.get("tools") or []) if isinstance(t, dict) and isinstance(t.get("name"), str)]
            if tools:
                oa_payload["tools"] = tools
            aff = affinity_keys(payload, self.headers.get("x-hub-session"))
            result = self._auto_chat(oa_payload, model_name, preferred, shash, "anthropic",
                                     first_route=picked, aff_keys=aff,
                                     request_id=getattr(self, "_request_id", ""))
            err = result.get("error") or {}
            if "error" in result:
                self._json({"type": "error", "error": {"type": "api_error",
                            "message": str(err.get("message") or err)[:300]}}, 400)
                return
            if not _has_answer_content(_openai_to_anthropic(result, mid)):
                self._json({"type": "error", "error": {"type": "api_error",
                            "message": "上游返回空内容（可能排队）"}}, 400)
                return
            if payload.get("stream") is True:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream; charset=utf-8")
                self.send_header("cache-control", "no-cache")
                self.send_header("x-accel-buffering", "no")
                self.send_header("x-wb-model-used", mid)
                self.end_headers()
                for chunk in anthropic_message_to_sse(result):
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
            else:
                # 非流式 Anthropic 客户端必须拿到 Anthropic message，而不是 OpenAI completion。
                self._json(_openai_to_anthropic(result, mid), 200)
            return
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
        # WorkBuddy 原生路径也记一条路由日志（与其它平台口径一致）。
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

    def _native_stream_anthropic(self, platform: str, mid: str, payload: dict[str, Any], shash: str) -> bool:
        """实验真流式 → Anthropic SSE。返回 False 表示失败，调用方回退聚合路径。"""
        import core.protocols as pr
        import core.workbuddy_native as wn
        from core.auto_route import route_log
        from core.governance import RATE_GATE
        oa_payload = {
            "model": mid,
            "messages": _anthropic_to_openai_messages(payload),
            "max_tokens": payload.get("max_tokens") or 4096,
        }
        started = False
        from contextlib import ExitStack
        try:
            with ExitStack() as stack:
                # 真流式也要占用账号槽位：用实际登录账号 uid，与聚合路径共享同一闸门。
                acct_uid = "default"
                try:
                    accts = self.svc.adapters[platform].discover_accounts()
                    if accts:
                        acct_uid = accts[0].uid
                except Exception:
                    pass
                stack.enter_context(RATE_GATE.slot(platform, acct_uid))
                if platform == "xiaohuanxiong":
                    chunks = pr.stream_chat_xiaohuanxiong(mid, oa_payload)
                elif platform == "traework":
                    chunks = pr.stream_chat_traework(mid, oa_payload)
                else:
                    return False
                first = next(chunks, None)
                if first is None:
                    return False
                self.send_response(200)
                self.send_header("content-type", "text/event-stream; charset=utf-8")
                self.send_header("cache-control", "no-cache")
                self.send_header("x-accel-buffering", "no")
                self.send_header("x-wb-model-used", mid)
                self.end_headers()
                started = True
                tr = wn.AnthropicTranslator(mid, 0)
                had_text = False
                for event, data in tr.push(first):
                    self.wfile.write(wn.format_sse(event, data).encode("utf-8"))
                    self.wfile.flush()
                    if event == "content_block_delta" and (data.get("delta") or {}).get("type") == "text_delta":
                        had_text = True
                for ch in chunks:
                    for event, data in tr.push(ch):
                        self.wfile.write(wn.format_sse(event, data).encode("utf-8"))
                        self.wfile.flush()
                        if event == "content_block_delta" and (data.get("delta") or {}).get("type") == "text_delta":
                            had_text = True
                for event, data in tr.finish():
                    self.wfile.write(wn.format_sse(event, data).encode("utf-8"))
                    self.wfile.flush()
                route_log(endpoint="anthropic", session_hash=shash, platform=platform,
                          model=mid, reason="native-stream", ok=had_text,
                          request_id=getattr(self, "_request_id", ""))
                return True
        except (BrokenPipeError, ConnectionResetError):
            return True
        except Exception as e:
            if started:
                try:
                    self.wfile.write(wn.format_sse("error", {"type": "error", "error": {
                        "type": "api_error", "message": str(e)[:150]}}).encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return True
            return False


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

    def do_POST(self) -> None:  # noqa: N802
        self._req_id()
        from core.auto_route import reload_config
        reload_config()  # 每个请求热加载：改配置无需重启网关
        if self._reject_foreign_request():
            return
        path = urlparse(self.path).path
        if path == "/api/session/release":
            # 在网关进程内清 sticky（内存 + 磁盘）：面板进程无法清另一个进程的内存，
            # 且网关 _save_loop 会把内存状态回写覆盖，必须从网关侧处理。
            data = self._read_body()
            if data is None:
                return
            from core.auto_route import release_session
            session = str(data.get("session") or "")
            model = str(data.get("model") or "") or None
            if not session:
                self._json({"ok": False, "error": "缺少 session"}, 400)
                return
            removed = release_session(session, model)
            self._json({"ok": True, "removed": removed})
            return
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
            self._proxy_anthropic(path, self.rfile.read(n))
            return
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._json({"error": {"message": "not found", "type": "invalid_request"}}, 404)
            return
        payload = self._read_body()
        if payload is None:
            return
        model = str(payload.get("model") or "")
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
        status = 503 if str((result.get("error") or {}).get("type")) in (
            "all_routes_unavailable", "empty_response") else (400 if "error" in result else 200)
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
