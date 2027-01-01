"""Muse 标准 MCP (Model Context Protocol) 纯 Python 客户端。

支持：
- Streamable HTTP / SSE 远程 MCP Server（POST JSON-RPC 2.0，自动识别 JSON 与 SSE 响应流及 Mcp-Session-Id）
- 本地 stdio MCP Server（仅限管理员在本地配置文件或 Web 面板显式配置并开启，严禁模型自行注册）
- 工具发现缓存（5 分钟）与 OpenAI Function Calling Schema 桥接（命名 mcp__<server>__<tool>）
- 与 Muse「计划 + 审批」深度融合：approvalMode='confirm' 的 MCP 服务调用时自动生成 #Pxx 计划单待批准
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from typing import Any

import requests

import bot_config

_SAFE_NAME_RE = re.compile(r"[^0-9A-Za-z_-]+")
_CACHE_LOCK = threading.Lock()
_TOOLS_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_FAIL_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = 300.0
_FAIL_TTL = 60.0
_PROTO_VERSION = "2025-03-26"
_MAX_HTTP_BYTES = 2 * 1024 * 1024

# stdio MCP 子进程环境变量白名单，严禁把主进程 DEEPSEEK_API_KEY 等敏感变量泄露给第三方子进程
_SAFE_STDIO_ENV_KEYS = {
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC",
    "TEMP", "TMP", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "SYSTEMDRIVE",
    "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING",
    "NODE_PATH", "NPM_CONFIG_PREFIX",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
}


def sanitize_server_name(name: str) -> str:
    raw = str(name or "").strip()
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("_")[:24]
    if cleaned:
        return cleaned
    if raw:
        return f"srv_{hashlib.sha1(raw.encode('utf-8', errors='ignore')).hexdigest()[:6]}"
    return "server"


def sanitize_tool_name(name: str) -> str:
    raw = str(name or "").strip()
    cleaned = _SAFE_NAME_RE.sub("_", raw).strip("_")[:48]
    if cleaned:
        return cleaned
    if raw:
        return f"tool_{hashlib.sha1(raw.encode('utf-8', errors='ignore')).hexdigest()[:6]}"
    return "tool"


def _read_bounded_text(resp: requests.Response, max_bytes: int = _MAX_HTTP_BYTES) -> str:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"MCP 响应体积超过 {max_bytes // (1024 * 1024)}MB 限制")
        chunks.append(chunk)
    return b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")


def _parse_http_jsonrpc_response(resp: requests.Response) -> dict[str, Any]:
    ctype = str(resp.headers.get("Content-Type") or "").lower()
    raw = _read_bounded_text(resp)
    if "text/event-stream" in ctype or raw.lstrip().startswith("event:") or raw.lstrip().startswith("data:"):
        # 解析 SSE data: 行中的最后一条 JSON-RPC 响应
        last_obj: dict[str, Any] = {}
        for line in raw.splitlines():
            ln = line.strip()
            if not ln.startswith("data:"):
                continue
            body = ln[5:].strip()
            if not body or body == "[DONE]":
                continue
            try:
                obj = json.loads(body)
                if isinstance(obj, dict):
                    last_obj = obj
                    if "result" in obj or "error" in obj:
                        return obj
            except Exception:
                continue
        return last_obj
    if not raw.strip():
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


_HTTP_SESS_LOCK = threading.Lock()
_HTTP_SESS_CACHE: dict[str, tuple[str, float]] = {}  # cache_key -> (Mcp-Session-Id, ts)
_HTTP_SESS_TTL = 300.0
_THREAD_LOCAL = threading.local()


def _get_thread_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        _THREAD_LOCAL.session = sess
    return sess


def _http_init_session(
    sess: requests.Session,
    url: str,
    headers: dict[str, str],
    timeout: int,
) -> str:
    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": _PROTO_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "KasuganoSora-Muse", "version": "1.0.0"},
        },
    }
    with sess.post(url, headers=headers, json=init_req, timeout=timeout, allow_redirects=False, stream=True) as r1:
        r1.raise_for_status()
        sid = r1.headers.get("Mcp-Session-Id") or r1.headers.get("mcp-session-id") or ""
        _read_bounded_text(r1, max_bytes=256 * 1024)
    init_hdrs = dict(headers)
    if sid:
        init_hdrs["Mcp-Session-Id"] = sid
    try:
        with sess.post(
            url,
            headers=init_hdrs,
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            timeout=5,
            allow_redirects=False,
        ):
            pass
    except Exception:
        pass
    return sid


def _http_mcp_exchange(
    server: dict[str, Any],
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: int = 18,
) -> Any:
    url = str(server.get("url") or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("MCP HTTP 地址必须以 http:// 或 https:// 开头")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    extra_h = server.get("headers")
    if isinstance(extra_h, dict):
        for k, v in extra_h.items():
            if str(k).strip():
                headers[str(k).strip()] = str(v)

    cache_key = f"{url}|{json.dumps(headers, sort_keys=True, ensure_ascii=False)}"
    now = time.time()
    sid = ""
    has_sid = False
    with _HTTP_SESS_LOCK:
        cached = _HTTP_SESS_CACHE.get(cache_key)
        if cached and now - cached[1] < _HTTP_SESS_TTL:
            sid = cached[0]
            has_sid = True

    sess = _get_thread_session()
    req = {"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}}
    for attempt in range(2):
        if not has_sid:
            sid = _http_init_session(sess, url, headers, timeout)
            has_sid = True
            with _HTTP_SESS_LOCK:
                if len(_HTTP_SESS_CACHE) > 64:
                    _HTTP_SESS_CACHE.clear()
                _HTTP_SESS_CACHE[cache_key] = (sid, time.time())
        req_hdrs = dict(headers)
        if sid:
            req_hdrs["Mcp-Session-Id"] = sid
        try:
            with sess.post(url, headers=req_hdrs, json=req, timeout=timeout, allow_redirects=False, stream=True) as r2:
                if r2.status_code in (400, 404) and sid and attempt == 0:
                    with _HTTP_SESS_LOCK:
                        _HTTP_SESS_CACHE.pop(cache_key, None)
                    sid = ""
                    has_sid = False
                    continue
                r2.raise_for_status()
                with _HTTP_SESS_LOCK:
                    _HTTP_SESS_CACHE[cache_key] = (sid, time.time())
                payload = _parse_http_jsonrpc_response(r2)
                if "error" in payload and payload["error"]:
                    err = payload["error"]
                    raise RuntimeError(f"MCP error {err.get('code')}: {err.get('message')}")
                return payload.get("result")
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
            with _HTTP_SESS_LOCK:
                _HTTP_SESS_CACHE.pop(cache_key, None)
            sid = ""
            has_sid = False
            if attempt == 0:
                continue
            raise
    return None


def _stdio_mcp_exchange(
    server: dict[str, Any],
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: int = 18,
) -> Any:
    cmd = str(server.get("command") or "").strip()
    if not cmd:
        raise ValueError("MCP stdio 服务缺少 command 配置")
    resolved_cmd = shutil.which(cmd) or cmd
    raw_args = server.get("args")
    args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in _SAFE_STDIO_ENV_KEYS or k in _SAFE_STDIO_ENV_KEYS
    }
    extra_env = server.get("env")
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            if str(k).strip():
                env[str(k).strip()] = str(v)

    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    proc = subprocess.Popen(
        [resolved_cmd, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        **kwargs,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def _write_msg(obj: dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        proc.stdin.flush()

    def _read_by_id(target_id: int, deadline: float) -> dict[str, Any]:
        result_box: list[dict[str, Any]] = []

        def _reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                ln = line.strip()
                if not ln:
                    continue
                try:
                    obj = json.loads(ln)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("id") == target_id:
                    result_box.append(obj)
                    return

        th = threading.Thread(target=_reader, daemon=True)
        th.start()
        th.join(max(0.5, deadline - time.time()))
        if not result_box:
            raise TimeoutError(f"MCP stdio 服务等待响应超时 ({method})")
        return result_box[0]

    try:
        dl = time.time() + timeout
        _write_msg(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": _PROTO_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "KasuganoSora-Muse", "version": "1.0.0"},
                },
            }
        )
        _read_by_id(1, dl)
        _write_msg({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        _write_msg({"jsonrpc": "2.0", "id": 2, "method": method, "params": params or {}})
        resp = _read_by_id(2, dl)
        if "error" in resp and resp["error"]:
            err = resp["error"]
            raise RuntimeError(f"MCP error {err.get('code')}: {err.get('message')}")
        return resp.get("result")
    finally:
        # 必须先终止子进程树再关闭管道，防止 Windows 下读取线程持锁导致 proc.stdout.close() 死锁
        if os.name == "nt" and proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=4,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass


def _exchange(server: dict[str, Any], method: str, params: dict[str, Any] | None = None, *, timeout: int = 18) -> Any:
    transport = str(server.get("transport") or "http").strip().lower()
    if transport == "stdio":
        return _stdio_mcp_exchange(server, method, params, timeout=timeout)
    return _http_mcp_exchange(server, method, params, timeout=timeout)


def _format_mcp_result(result: Any) -> str:
    if result is None:
        return "（MCP 工具执行成功，无返回内容）"
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for blk in content:
                if not isinstance(blk, dict):
                    parts.append(str(blk))
                    continue
                if blk.get("type") == "text":
                    parts.append(str(blk.get("text") or ""))
                elif blk.get("type") == "resource":
                    res = blk.get("resource") or {}
                    parts.append(str(res.get("text") or res.get("uri") or ""))
                else:
                    parts.append(json.dumps(blk, ensure_ascii=False)[:300])
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined[:2600]
        return json.dumps(result, ensure_ascii=False)[:2600]
    return str(result)[:2600]


def list_server_tools(server: dict[str, Any], *, force: bool = False) -> list[dict[str, Any]]:
    sname = sanitize_server_name(str(server.get("name") or "mcp"))
    cfg_sig = hashlib.sha1(
        json.dumps(
            {
                "transport": server.get("transport"),
                "url": server.get("url"),
                "command": server.get("command"),
                "args": server.get("args"),
                "headers": server.get("headers"),
                "env": server.get("env"),
                "approvalMode": server.get("approvalMode"),
            },
            sort_keys=True,
            ensure_ascii=False,
        ).encode("utf-8", errors="ignore")
    ).hexdigest()[:16]
    cache_key = f"{sname}:{cfg_sig}"
    now = time.time()
    if not force:
        with _CACHE_LOCK:
            hit = _TOOLS_CACHE.get(cache_key)
            if hit and now - hit[0] < _CACHE_TTL:
                return list(hit[1])
            fail_hit = _FAIL_CACHE.get(cache_key)
            if fail_hit and now - fail_hit[0] < _FAIL_TTL:
                raise RuntimeError(f"MCP 服务暂不可用（退避缓存中）：{fail_hit[1]}")

    try:
        res = _exchange(server, "tools/list", {}, timeout=12)
    except Exception as exc:
        with _CACHE_LOCK:
            _FAIL_CACHE[cache_key] = (time.time(), str(exc)[:120])
        raise
    raw_tools = (res.get("tools") if isinstance(res, dict) else []) or []
    out: list[dict[str, Any]] = []
    for t in raw_tools[:20]:
        if not isinstance(t, dict) or not t.get("name"):
            continue
        out.append(
            {
                "server": sname,
                "raw_name": str(t["name"]),
                "fn_name": f"mcp__{sname}__{sanitize_tool_name(str(t['name']))}",
                "description": str(t.get("description") or f"MCP 工具 {sname}/{t['name']}")[:240],
                "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {"type": "object", "properties": {}},
                "approvalMode": str(server.get("approvalMode") or "auto").strip().lower(),
            }
        )
    with _CACHE_LOCK:
        _FAIL_CACHE.pop(cache_key, None)
        _TOOLS_CACHE[cache_key] = (now, out)
    return out


def clear_cache() -> None:
    with _CACHE_LOCK:
        _TOOLS_CACHE.clear()
        _FAIL_CACHE.clear()
    with _HTTP_SESS_LOCK:
        _HTTP_SESS_CACHE.clear()


def find_server_tool(fn_name: str, *, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """按 mcp__<server>__<tool> 精准定位单个 MCP 工具元数据，避免扫描无关离线服务。"""
    parts = str(fn_name or "").split("__", 2)
    if len(parts) != 3 or parts[0] != "mcp":
        return None
    target_srv = parts[1]
    mc = bot_config.get_mcp_config(cfg)
    if not mc.get("enabled"):
        return None
    for srv in mc.get("servers") or []:
        if not isinstance(srv, dict) or not srv.get("enabled"):
            continue
        if sanitize_server_name(str(srv.get("name") or "")) != target_srv:
            continue
        try:
            for t in list_server_tools(srv):
                if t.get("fn_name") == fn_name:
                    return {**t, "server_cfg": srv}
        except Exception:
            return None
    return None


def build_mcp_tool_schemas(*, cfg: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """将所有已启用的 MCP Server 工具转为 OpenAI Function Calling Schema 及映射表。"""
    mc = bot_config.get_mcp_config(cfg)
    if not mc.get("enabled"):
        return [], {}
    schemas: list[dict[str, Any]] = []
    mapping: dict[str, dict[str, Any]] = {}
    for srv in mc.get("servers") or []:
        if not isinstance(srv, dict) or not srv.get("enabled"):
            continue
        try:
            tools = list_server_tools(srv)
        except Exception:
            continue
        for t in tools:
            fn_name = t["fn_name"]
            if fn_name in mapping:
                continue
            mapping[fn_name] = {**t, "server_cfg": srv}
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "description": f"[MCP:{t['server']}] {t['description']}"
                        + ("（需哥哥计划审批）" if t["approvalMode"] == "confirm" else ""),
                        "parameters": t["inputSchema"],
                    },
                }
            )
    return schemas, mapping


def call_server_tool(
    server_name: str,
    raw_tool_name: str,
    arguments: dict[str, Any],
    *,
    cfg: dict[str, Any] | None = None,
) -> str:
    mc = bot_config.get_mcp_config(cfg)
    target_norm = sanitize_server_name(server_name)
    srv = None
    for s in mc.get("servers") or []:
        if isinstance(s, dict) and sanitize_server_name(str(s.get("name") or "")) == target_norm:
            srv = s
            break
    if not srv:
        raise ValueError(f"未找到名为 {server_name} 的 MCP 服务器配置")
    if not srv.get("enabled", True):
        raise ValueError(f"MCP 服务器 {server_name} 当前已禁用")
    res = _exchange(srv, "tools/call", {"name": raw_tool_name, "arguments": arguments or {}}, timeout=20)
    return _format_mcp_result(res)


def test_server(server_cfg: dict[str, Any]) -> dict[str, Any]:
    """供 Web 面板一键测试单个 MCP Server 连通性并返回已发现的工具清单。"""
    t0 = time.time()
    try:
        tools = list_server_tools(server_cfg, force=True)
        dt = time.time() - t0
        names = [t["raw_name"] for t in tools]
        return {
            "ok": True,
            "tools": [{"name": t["raw_name"], "description": t["description"]} for t in tools],
            "message": f"MCP 连接成功（{dt:.1f}s，发现 {len(tools)} 个工具）：{', '.join(names[:8]) or '无工具'}",
        }
    except Exception as exc:
        return {"ok": False, "tools": [], "message": f"MCP 连接失败：{exc}"}
