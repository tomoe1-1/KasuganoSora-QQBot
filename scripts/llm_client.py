"""统一的 OpenAI 兼容 LLM 客户端。

所有模块（群聊对话、聊天总结、提醒时间解析、长期记忆滚动摘要、找图标签翻译、
主动插话、B 站挑选、迎新与频道发帖）统一走这里，支持 DeepSeek、OpenAI、
硅基流动、Gemini OpenAI 兼容端点、本地 Ollama 等任意兼容服务。
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config
import token_usage


def _make_session() -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


_session_local = threading.local()
SESSION = _make_session()  # 兼容外部直接引用，但并发请求走线程隔离 Session
_err_local = threading.local()


def _get_session() -> requests.Session:
    s = getattr(_session_local, "session", None)
    if s is None:
        s = _make_session()
        _session_local.session = s
    return s


def last_error() -> str:
    return str(getattr(_err_local, "msg", "") or "")


def _set_last_error(msg: str) -> None:
    _err_local.msg = str(msg or "")


def _friendly_llm_error(exc_or_msg: str) -> str:
    msg = str(exc_or_msg or "").strip()
    if "HTTP 401" in msg:
        return "API Key 无效或已失效 (HTTP 401)"
    if "HTTP 402" in msg:
        return "大模型账户余额不足 (HTTP 402)"
    if "HTTP 429" in msg:
        if "TPM" in msg or "50602" in msg:
            return "模型接口触发每分钟 Token 上限 (HTTP 429 TPM)，请稍等 10 秒再试，或切 DeepSeek 官方接口"
        return "模型接口触发限流/并发上限 (HTTP 429)，请稍等几秒再试"
    if "HTTP 404" in msg:
        return "API 地址或模型名不存在 (HTTP 404)"
    if "HTTP 400" in msg:
        return f"模型请求参数被拒 ({msg[:120]})"
    if "HTTP 5" in msg:
        return f"模型服务端暂时故障 ({msg[:80]})"
    low = msg.lower()
    if "timed out" in low or "timeout" in low:
        return "连接大模型超时（请检查网络/代理）"
    if "proxy" in low:
        return "系统代理配置异常，无法连接大模型"
    if "ssl" in low or "certificate" in low:
        return "HTTPS/SSL 握手失败（可能受代理或证书影响）"
    if "connection" in low or "name or service" in low or "getaddrinfo" in low:
        return "网络连接失败，无法访问大模型接口"
    return msg[:120]


def api_key(force: bool = False) -> str:
    cfg = bot_config.load_config(force=True) if force else None
    return bot_config.get_llm_config(cfg).get("apiKey", "")


def chat_completion_raw(
    messages: list[dict[str, Any]],
    *,
    source: str = "chat",
    model_role: str = "main",
    model: str | None = None,
    max_tokens: int = 300,
    temperature: float = 0.7,
    presence_penalty: float | None = None,
    response_format: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    timeout: int | None = None,
    images: int = 0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """调用 OpenAI 兼容 /chat/completions，返回完整 (message_dict, raw_payload)，原生支持 Function Calling。"""
    cfg = bot_config.get_llm_config()
    key = cfg.get("apiKey", "")
    if not key:
        return {}, {}

    if not model:
        if model_role == "fast":
            model = cfg["fastModel"]
        elif model_role == "vision":
            model = cfg["visionModel"]
        else:
            model = cfg["model"]

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if presence_penalty is not None:
        body["presence_penalty"] = presence_penalty
    if response_format is not None:
        body["response_format"] = response_format
    if tools:
        body["tools"] = tools
        body["tool_choice"] = tool_choice if tool_choice is not None else "auto"
    if cfg.get("extraBody"):
        for k, v in cfg["extraBody"].items():
            body.setdefault(k, v)

    fallback_models: list[str] = []
    raw_fb = cfg.get("fallbackModels")
    if isinstance(raw_fb, list):
        fallback_models = [str(m).strip() for m in raw_fb if str(m).strip() and str(m).strip() != model]
    elif cfg.get("fallbackModel"):
        fb_one = str(cfg.get("fallbackModel") or "").strip()
        if fb_one and fb_one != model:
            fallback_models = [fb_one]
    candidate_models = [model, *fallback_models]

    base_timeout = int(timeout if timeout is not None else (cfg.get("timeout") or 30))
    if timeout is not None:
        req_timeout = max(5, base_timeout)
    else:
        req_timeout = max(base_timeout, 60) if tools else max(base_timeout, 30)
    req_headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    sess = _get_session()
    resp = None
    used_model = model
    last_exc: Exception | None = None
    for m_idx, cand_model in enumerate(candidate_models):
        body["model"] = cand_model
        used_model = cand_model
        resp = None
        last_exc = None
        for attempt in range(2):
            try:
                hdrs = req_headers if attempt == 0 else {**req_headers, "Connection": "close"}
                resp = sess.post(
                    cfg["apiUrl"],
                    headers=hdrs,
                    json=body,
                    timeout=req_timeout,
                )
                if resp.status_code in (429, 502, 503, 504) and attempt == 0:
                    wait_s = 2.5 if resp.status_code == 429 else 0.8
                    ra = resp.headers.get("Retry-After")
                    if ra and str(ra).strip().isdigit():
                        wait_s = max(1.0, min(5.0, float(ra)))
                    time.sleep(wait_s)
                    continue
                break
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.6)
                    continue
                if m_idx + 1 < len(candidate_models):
                    break
                _set_last_error(_friendly_llm_error(str(exc)))
                raise
            except Exception as exc:
                _set_last_error(_friendly_llm_error(str(exc)))
                raise
        if resp is not None and resp.status_code in (429, 502, 503, 504) and m_idx + 1 < len(candidate_models):
            continue
        if resp is not None:
            break

    if resp is None:
        if last_exc is not None:
            _set_last_error(_friendly_llm_error(str(last_exc)))
            raise last_exc
        raise RuntimeError("LLM 请求未收到响应")
    model = used_model
    if not resp.ok:
        err_txt = f"LLM HTTP {resp.status_code}: {resp.text[:300]}"
        _set_last_error(_friendly_llm_error(err_txt))
        raise RuntimeError(err_txt)
    try:
        payload = resp.json()
    except Exception as exc:
        err_txt = f"LLM 响应非有效 JSON: {exc}"
        _set_last_error(_friendly_llm_error(err_txt))
        raise RuntimeError(err_txt) from exc
    _set_last_error("")
    try:
        token_usage.from_response(source, model, payload, images=images)
    except Exception:
        pass
    choices = payload.get("choices") or []
    if not choices:
        return {}, payload
    msg = choices[0].get("message") or {}
    return (msg if isinstance(msg, dict) else {}), payload


def chat_completion(
    messages: list[dict[str, Any]],
    *,
    source: str = "chat",
    model_role: str = "main",
    model: str | None = None,
    max_tokens: int = 300,
    temperature: float = 0.7,
    presence_penalty: float | None = None,
    response_format: dict[str, Any] | None = None,
    timeout: int | None = None,
    images: int = 0,
) -> tuple[str | None, dict[str, Any]]:
    """调用 OpenAI 兼容 /chat/completions，返回 (text, raw_payload)。"""
    msg, payload = chat_completion_raw(
        messages,
        source=source,
        model_role=model_role,
        model=model,
        max_tokens=max_tokens,
        temperature=temperature,
        presence_penalty=presence_penalty,
        response_format=response_format,
        timeout=timeout,
        images=images,
    )
    if not msg:
        return None, payload
    content = msg.get("content")
    if isinstance(content, list):
        parts = [str(p.get("text", "")) for p in content if isinstance(p, dict)]
        content = "".join(parts)
    text = str(content or "").strip()
    return (text or None), payload


def parse_json_text(content: str | None) -> dict[str, Any] | None:
    if not content:
        return None
    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except Exception:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(cleaned[start : end + 1])
                return data if isinstance(data, dict) else None
            except Exception:
                return None
    return None
