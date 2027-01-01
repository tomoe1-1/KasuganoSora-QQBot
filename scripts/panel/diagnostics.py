"""Web 面板连通性测试、掉线告警、Token 统计与 OneBot 适配器工具。"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime
from typing import Any, Callable

import requests
import websocket

import bot_config
import token_usage

ALLOWED_LLM_ENV_KEYS = {
    "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "LLM_API_KEY", "SILICONFLOW_API_KEY",
    "GEMINI_API_KEY", "MOONSHOT_API_KEY", "DASHSCOPE_API_KEY", "ZHIPU_API_KEY",
    "ANTHROPIC_API_KEY", "VOLCENGINE_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
}


def test_llm_connection(llm_cfg: dict[str, Any], *, saved_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    api_url = str(llm_cfg.get("apiUrl") or "").strip()
    api_key = str(llm_cfg.get("apiKey") or "").strip()
    api_key_env = str(llm_cfg.get("apiKeyEnv") or "DEEPSEEK_API_KEY").strip()
    saved_env = ""
    if isinstance(saved_cfg, dict) and isinstance(saved_cfg.get("llm"), dict):
        saved_env = str(saved_cfg["llm"].get("apiKeyEnv") or "").strip()
    if not api_key:
        cand_envs: list[str] = []
        if api_key_env and (api_key_env in ALLOWED_LLM_ENV_KEYS or (saved_env and api_key_env == saved_env)):
            cand_envs.append(api_key_env)
        for k in ("LLM_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
            if k not in cand_envs:
                cand_envs.append(k)
        for env_name in cand_envs:
            val = str(os.environ.get(env_name) or "").strip()
            if val:
                api_key = val
                break
    model = str(llm_cfg.get("model") or "deepseek-chat").strip()
    if not api_url or not api_url.lower().startswith(("http://", "https://")):
        return {"ok": False, "message": "请先填写有效的 API 地址（http:// 或 https://）"}
    if not api_key:
        return {"ok": False, "message": f"请填写 API Key（或设置环境变量 {api_key_env}）"}

    try:
        req_timeout = max(5, min(20, int(llm_cfg.get("timeout") or 20)))
    except Exception:
        req_timeout = 20
    t0 = time.time()
    try:
        resp = requests.post(
            api_url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": "请仅回复：连接成功"}],
                "max_tokens": 20,
                "temperature": 0,
            },
            timeout=req_timeout,
        )
        ms = int((time.time() - t0) * 1000)
        if not resp.ok:
            return {"ok": False, "message": f"HTTP {resp.status_code}: {resp.text[:220]}", "latencyMs": ms}
        data = resp.json()
        reply = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        return {"ok": True, "message": f"连接成功 ({ms} ms)：{reply[:80]}", "latencyMs": ms}
    except Exception as exc:
        return {"ok": False, "message": f"请求失败：{exc}"}


def _friendly_conn_err(exc: Exception, url: str) -> str:
    msg = str(exc)
    if "10061" in msg or "Connection refused" in msg or "积极拒绝" in msg:
        return f"端口未开放 ({url}) —— 请先启动 NapCatQQ / LLOneBot 并在网络配置中开启对应服务"
    if "timed out" in msg.lower() or "timeout" in msg.lower():
        return f"连接超时 ({url}) —— 请检查地址、端口或本机防火墙"
    if "401" in msg or "403" in msg:
        return f"鉴权失败 ({url}) —— 请检查 Access Token 是否与协议端一致"
    return f"{exc}"


def test_onebot_connection(ob_cfg: dict[str, Any]) -> dict[str, Any]:
    http_url = str(ob_cfg.get("httpUrl") or "").strip().rstrip("/")
    ws_url = str(ob_cfg.get("wsUrl") or "").strip()
    token = str(ob_cfg.get("accessToken") or "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    results: list[str] = []
    http_ok = True
    ws_ok = True
    tested_any = False

    if http_url:
        tested_any = True
        try:
            resp = requests.post(f"{http_url}/get_login_info", headers=headers, json={}, timeout=6)
            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("status") == "failed":
                raise RuntimeError(str(payload.get("message") or payload.get("wording") or "status=failed"))
            data = (payload.get("data") if isinstance(payload, dict) else None) or {}
            nick = data.get("nickname") or "未知"
            uid = data.get("user_id") or "?"
            results.append(f"HTTP 正常（账号：{nick} / {uid}）")
        except Exception as exc:
            http_ok = False
            results.append(f"HTTP 未连通：{_friendly_conn_err(exc, http_url)}")

    if ws_url:
        tested_any = True
        try:
            ws_endpoint = ws_url
            if token and "access_token=" not in ws_endpoint:
                sep = "&" if "?" in ws_endpoint else "?"
                ws_endpoint = f"{ws_endpoint}{sep}access_token={urllib.parse.quote(token, safe='')}"
            hdr_list = [f"{k}: {v}" for k, v in headers.items()]
            ws = websocket.create_connection(ws_endpoint, header=hdr_list or None, timeout=5)
            ws.close()
            results.append("WebSocket 握手成功")
        except Exception as exc:
            ws_ok = False
            results.append(f"WebSocket 未连通：{_friendly_conn_err(exc, ws_url)}")

    if not tested_any:
        return {"ok": False, "message": "请至少填写 wsUrl 或 httpUrl"}
    overall_ok = (ws_ok if ws_url else True) and (http_ok if http_url else True)
    return {"ok": overall_ok, "message": "；".join(results)}


def diagnose_official_group(cfg: dict[str, Any]) -> dict[str, Any]:
    """查询 QQ 官方机器人当前主群权限状态，直观指出哪些功能因群权限受限。"""
    app_id, secret = bot_config.get_official_credentials(cfg)
    gid = bot_config.get_primary_group(cfg)
    if not app_id or not secret or app_id.startswith("YOUR_"):
        return {"ok": False, "message": "未配置有效的 QQ 官方 AppID / AppSecret"}
    if not gid or gid.isdigit():
        return {
            "ok": False,
            "message": "主群 ID 不是 32 位 QQ 官方群 openid（请在协议页点击「已自动发现的群」一键填入）",
        }
    try:
        from adapters.official import OfficialQQAdapter

        ad = OfficialQQAdapter(app_id, secret)
        st = ad.get_group_state(gid)
        raw = st.raw or {}
        if not raw:
            return {
                "ok": False,
                "message": "调用 QQ 官方群状态接口失败（返回空数据），请核对 AppID / AppSecret 及主群 openid 是否有效。",
            }
        allow_proactive = bool(raw.get("allow_proactive_msg", st.allow_proactive))
        recv_setting = str(raw.get("recv_msg_setting") or "").strip()
        recv_all = recv_setting.lower() in ("all", "receive_all", "1", "true")

        items: list[str] = []
        if allow_proactive:
            items.append("✅ 允许主动发言：已开启（晚安 / 定时提醒 / 节日祝福 / 主动插话 / B站分享 均可发送）")
        else:
            items.append(
                "❌ 允许主动发言：未开启（allow_proactive_msg=false）→ 导致 晚安、定时提醒、节日祝福、主动插话、B站分享 全部被腾讯拒绝！请群主在 手机QQ → 群设置 → 群机器人 中开启「允许主动发言」"
            )
        if recv_all:
            items.append(f"✅ 接收全部消息：已开启 ({recv_setting})")
        else:
            items.append(
                "⚠️ 接收全部消息：未开启 → QQ 只推送 @机器人 的消息，会导致 /聊天总结、主动插话、长期记忆与玩家身份卡 只能统计被 @ 的消息"
            )
        owner_id = bot_config.get_owner_user_id(cfg)
        if owner_id and owner_id.isdigit():
            items.append("⚠️ 特权用户「哥哥」ID 当前是数字 QQ 号，官方模式下请点击「已自动发现的成员」换成 32 位 openid")
        elif owner_id:
            items.append(f"✅ 特权用户「哥哥」已绑定官方 openid ({owner_id[:10]}...)")
        items.append("ℹ️ 若其他群友 @机器人 无回复，请检查 QQ 开放平台（q.qq.com）→ 沙箱配置白名单，或提交机器人正式发布上线。")
        return {
            "ok": allow_proactive and recv_all,
            "allowProactive": allow_proactive,
            "recvAll": recv_all,
            "message": "\n".join(items),
            "raw": raw,
        }
    except Exception as exc:
        return {"ok": False, "message": f"查询群权限失败：{exc}"}


def send_offline_alert(title: str, message: str, *, settings: dict[str, Any]) -> dict[str, Any]:
    """发送 Windows 桌面气泡提醒与可选自定义 Webhook 掉线告警（通过环境变量防注入）。"""
    desktop_ok = False
    webhook_ok = False
    errors: list[str] = []

    if settings.get("offlineDesktopAlert", True) and os.name == "nt":
        try:
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
                "$n.BalloonTipTitle = $env:SORA_ALERT_TITLE; "
                "$n.BalloonTipText = $env:SORA_ALERT_MSG; "
                "$n.Visible = $true; $n.ShowBalloonTip(8000); "
                "Start-Sleep -Seconds 6; $n.Dispose()"
            )
            env = os.environ.copy()
            env["SORA_ALERT_TITLE"] = str(title or "")[:80]
            env["SORA_ALERT_MSG"] = str(message or "")[:220]
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            desktop_ok = True
        except Exception as exc:
            errors.append(f"desktop: {exc}")

    hook_url = str(settings.get("offlineWebhookUrl") or "").strip()
    if hook_url.startswith(("http://", "https://")):
        try:
            payload = {
                "title": title,
                "content": message,
                "msgtype": "text",
                "text": {"content": f"{title}\n{message}"},
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            resp = requests.post(hook_url, json=payload, timeout=8)
            webhook_ok = resp.ok
            if not resp.ok:
                errors.append(f"webhook HTTP {resp.status_code}")
        except Exception as exc:
            errors.append(f"webhook: {exc}")

    return {"ok": desktop_ok or webhook_ok, "desktop": desktop_ok, "webhook": webhook_ok, "errors": errors}


def summarize_token_usage() -> dict[str, Any]:
    path = token_usage.LOG_PATH
    today_str = datetime.now().strftime("%Y-%m-%d")
    week_cutoff = time.time() - 7 * 86400
    today_calls = today_in = today_out = today_total = 0
    week_calls = week_total = 0
    if path.exists():
        try:
            with path.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                start = max(0, size - 1024 * 1024)
                fh.seek(start)
                raw = fh.read()
            lines = raw.decode("utf-8", errors="ignore").splitlines()
            if start > 0 and lines:
                lines = lines[1:]
        except Exception:
            lines = []
        for ln in lines[-5000:]:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if not isinstance(obj, dict):
                    continue
                ts = float(obj.get("ts") or 0)
                tot = int(obj.get("total_tokens") or 0)
                if ts >= week_cutoff:
                    week_calls += 1
                    week_total += tot
                if ts > 0 and datetime.fromtimestamp(ts).strftime("%Y-%m-%d") == today_str:
                    today_calls += 1
                    today_in += int(obj.get("prompt_tokens") or 0)
                    today_out += int(obj.get("completion_tokens") or 0)
                    today_total += tot
            except Exception:
                continue
    return {
        "todayCalls": today_calls,
        "todayPromptTokens": today_in,
        "todayCompletionTokens": today_out,
        "todayTotalTokens": today_total,
        "weekCalls": week_calls,
        "weekTotalTokens": week_total,
    }


def onebot_http_endpoint(cfg: dict[str, Any]) -> tuple[str, int, str]:
    ob = bot_config.get_onebot_config(cfg)
    raw = ob.get("httpUrl") or "http://127.0.0.1:3000"
    p = urllib.parse.urlparse(raw)
    host = p.hostname or "127.0.0.1"
    port = p.port or (443 if p.scheme == "https" else 80)
    return host, port, raw


def onebot_panel_adapter(cfg: dict[str, Any]):
    from adapters.onebot import OneBotV11Adapter

    ob = bot_config.get_onebot_config(cfg)
    http_url = ob.get("httpUrl") or "http://127.0.0.1:3000"
    ad = OneBotV11Adapter(
        ws_url=ob.get("wsUrl") or "",
        http_url=http_url,
        access_token=ob.get("accessToken") or "",
        self_id=ob.get("selfId") or "",
    )
    if not ad.self_id:
        try:
            info = ad.call_action("get_login_info", {}, timeout=2)
            uid = str(((info.get("data") if isinstance(info, dict) else None) or {}).get("user_id") or "").strip()
            if uid:
                ad.self_id = uid
        except Exception:
            pass
    return ad


def start_offline_watchdog(
    proto_mgr: Any,
    stop_ev: threading.Event,
    panel_url: str,
    *,
    alert_fn: Callable[[str, str], dict[str, Any]],
) -> None:
    """后台监测 QQ 小号是否意外掉线，掉线超过 90 秒自动触发桌面通知/Webhook 提醒。"""
    was_online = False
    offline_since: float | None = None
    last_alert_ts = 0.0
    while not stop_ev.is_set():
        try:
            st = proto_mgr.status()
            online = bool((st.get("loginInfo") or {}).get("online"))
            if online:
                was_online = True
                offline_since = None
            elif was_online and st.get("running"):
                now_t = time.time()
                if offline_since is None:
                    offline_since = now_t
                elif now_t - offline_since >= 90 and now_t - last_alert_ts >= 1800:
                    last_alert_ts = now_t
                    alert_fn(
                        "春日野穹 · QQ 小号已掉线",
                        f"内置 NapCat 登录态已失效，请打开 {panel_url} 重新扫码即可恢复。",
                    )
                    print("[panel] 检测到 QQ 小号掉线，已发送桌面/Webhook 告警", flush=True)
        except Exception:
            pass
        if stop_ev.wait(30):
            break
