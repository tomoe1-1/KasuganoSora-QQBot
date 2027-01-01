#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""QQ 群机器人可视化 Web 设置面板（仅监听本机 127.0.0.1）。

提供：
- 双协议配置（OneBot v11 / QQ 官方开放平台）
- OpenAI 兼容大模型配置与一键连通性测试
- 功能开关、自动任务、群/特权用户管理
- 外置人设模板（persona/profile.json、persona.txt、lore.txt）在线编辑
- 机器人进程启停与实时日志查看

核心业务已模块化拆分至 `scripts/panel/`（process_mgr / diagnostics / admin_api / muse_api）。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import shutil
import sys
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config
import mcp_client
import muse_store
import storage_utils
import voice_engine
import web_research
from panel import admin_api, muse_api
from panel.diagnostics import (
    ALLOWED_LLM_ENV_KEYS as _ALLOWED_LLM_ENV_KEYS,
    diagnose_official_group,
    onebot_http_endpoint as _onebot_http_endpoint,
    onebot_panel_adapter as _onebot_panel_adapter,
    send_offline_alert as _send_offline_alert_impl,
    start_offline_watchdog as _start_offline_watchdog_impl,
    summarize_token_usage,
    test_llm_connection,
    test_onebot_connection,
)
from panel.process_mgr import (
    BOT_PID_PATH as _BOT_PID_PATH,
    BOT_SCRIPT,
    BotProcessManager,
    NAPCAT_DIR,
    NAPCAT_WEBUI_PORT,
    ProtocolEngineManager,
    pid_alive as _pid_alive,
    tcp_open as _tcp_open,
)

WEB_DIR = ROOT / "web"
STICKER_DIR = ROOT / "表情包"
PERSONA_ROOT = ROOT / "persona"
EXAMPLE_CONFIG_PATH = HERE / "qq-channel.config.example.json"
GROUPS_PATH = ROOT / "logs" / "groups.json"
NAMES_PATH = ROOT / "logs" / "names.json"
CONTROL_PATH = ROOT / "logs" / "bot-control.json"
PANEL_SETTINGS_PATH = ROOT / "logs" / "panel-settings.json"
_ALLOWED_VOICE_EXTS = {".mp3", ".wav", ".ogg", ".silk", ".m4a"}
_ALLOWED_STICKER_EXTS = admin_api.ALLOWED_STICKER_EXTS

_read_json = storage_utils.read_json
_write_json = storage_utils.atomic_write_json
_write_text_atomic = storage_utils.atomic_write_text


def _safe_persona_dir(raw_dir: str | None) -> Path:
    """限制人设目录必须在 persona/ 目录下（防写入 scripts/web/runtime 等代码目录）。"""
    raw = str(raw_dir or "persona").strip() or "persona"
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = (ROOT / candidate).resolve()
    else:
        candidate = candidate.resolve()
    base_resolved = PERSONA_ROOT.resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError("人设目录必须位于 persona/ 目录内") from exc
    return candidate


def list_persona_dirs() -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    base = ROOT / "persona"
    if base.exists():
        candidates = [base] + sorted(p for p in base.iterdir() if p.is_dir())
        for p in candidates:
            prof_file = p / "profile.json"
            if prof_file.exists():
                prof = _read_json(prof_file, {})
                rel = p.relative_to(ROOT).as_posix()
                name = str(prof.get("fullName") or prof.get("botName") or p.name)
                found.append({"dir": rel, "label": f"{name} ({rel})"})
    return found


def load_editable_config(config_file: Path | None = None) -> dict[str, Any]:
    target = config_file or bot_config.config_path()
    base = _read_json(EXAMPLE_CONFIG_PATH, {})
    if not isinstance(base, dict):
        base = {}
    current = _read_json(target, {}) if target.exists() else {}
    if not isinstance(current, dict):
        current = {}
    merged = bot_config._deep_merge(base, current)

    if current.get("appId") and merged.get("official", {}).get("appId", "").startswith("YOUR_"):
        merged.setdefault("official", {})["appId"] = current["appId"]
    if current.get("clientSecret") and merged.get("official", {}).get("clientSecret", "").startswith("YOUR_"):
        merged.setdefault("official", {})["clientSecret"] = current["clientSecret"]
    if current.get("deepseekApiKey") and not merged.get("llm", {}).get("apiKey"):
        merged.setdefault("llm", {})["apiKey"] = current["deepseekApiKey"]
    if current.get("groupOpenid") and (not merged.get("groupId") or str(merged.get("groupId")).startswith("YOUR_")):
        merged["groupId"] = current["groupOpenid"]
    if current.get("sisterOpenid") and (not merged.get("ownerUserId") or str(merged.get("ownerUserId")).startswith("YOUR_")):
        merged["ownerUserId"] = current["sisterOpenid"]

    return merged


def load_panel_settings() -> dict[str, Any]:
    raw = _read_json(PANEL_SETTINGS_PATH, {})
    if not isinstance(raw, dict):
        raw = {}
    return {
        "autoStartAll": bool(raw.get("autoStartAll", True)),
        "offlineDesktopAlert": bool(raw.get("offlineDesktopAlert", True)),
        "offlineWebhookUrl": str(raw.get("offlineWebhookUrl") or "").strip(),
    }


def save_panel_settings(patch: dict[str, Any]) -> dict[str, Any]:
    cur = load_panel_settings()
    if "autoStartAll" in patch:
        cur["autoStartAll"] = bool(patch["autoStartAll"])
    if "offlineDesktopAlert" in patch:
        cur["offlineDesktopAlert"] = bool(patch["offlineDesktopAlert"])
    if "offlineWebhookUrl" in patch:
        cur["offlineWebhookUrl"] = str(patch["offlineWebhookUrl"] or "").strip()[:300]
    _write_json(PANEL_SETTINGS_PATH, cur)
    return cur


def send_offline_alert(title: str, message: str, *, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    ps = settings if settings is not None else load_panel_settings()
    return _send_offline_alert_impl(title, message, settings=ps)


def _start_offline_watchdog(
    proto_mgr: ProtocolEngineManager,
    stop_ev: threading.Event,
    panel_url: str = "http://127.0.0.1:8765/",
) -> None:
    _start_offline_watchdog_impl(proto_mgr, stop_ev, panel_url, alert_fn=send_offline_alert)


class _LocalThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    *,
    config_file: Path | None = None,
    manager: BotProcessManager | None = None,
    protocol_manager: ProtocolEngineManager | None = None,
) -> ThreadingHTTPServer:
    target_cfg = config_file or bot_config.config_path()
    proc_mgr = manager or BotProcessManager(load_cfg_fn=load_editable_config)
    proto_mgr = protocol_manager or ProtocolEngineManager(load_cfg_fn=load_editable_config)

    class PanelHandler(BaseHTTPRequestHandler):
        timeout = 15

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(raw)

        def _send_file(self, path: Path) -> None:
            if not path.exists() or not path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Not Found")
                return
            ext = path.suffix.lower()
            if ext in (".js", ".mjs"):
                mime = "application/javascript"
            elif ext == ".css":
                mime = "text/css"
            elif ext == ".html":
                mime = "text/html"
            elif ext == ".json":
                mime = "application/json"
            else:
                mime, _ = mimetypes.guess_type(str(path))
            if not mime:
                mime = "application/octet-stream"
            if mime.startswith("text/") or mime in ("application/javascript", "application/json"):
                mime = f"{mime}; charset=utf-8"
            fsize = path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(fsize))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            with path.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile, length=65536)

        def _send_media_under(self, raw_fname: str, base_dir: Path, allowed_exts: set[str]) -> None:
            fname = urllib.parse.unquote(raw_fname).strip()
            if not fname or "/" in fname or "\\" in fname or ".." in fname:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if Path(fname).suffix.lower() not in allowed_exts:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            root_resolved = base_dir.resolve()
            target = (root_resolved / fname).resolve()
            try:
                target.relative_to(root_resolved)
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            self._send_file(target)

        def _read_body_json(self) -> dict[str, Any]:
            raw_len = str(self.headers.get("Content-Length") or "0").strip()
            length = int(raw_len) if raw_len.isdigit() else 0
            if length > 8 * 1024 * 1024:
                raise OverflowError("请求体超过 8MB 上限")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _drain_small_body(self) -> None:
            """提前返回 403/415 时排空小请求体，防止 Windows 关闭含未读缓冲套接字发送 TCP RST。"""
            try:
                raw_len = str(self.headers.get("Content-Length") or "0").strip()
                length = int(raw_len) if raw_len.isdigit() else 0
                if 0 < length <= 65536:
                    self.rfile.read(length)
            except Exception:
                pass

        def _check_local_origin(self, *, is_post: bool = False) -> bool:
            """防御 DNS 重绑定、跨站/跨端口窃密（SSRF/Headless Edge）与表单 CSRF。"""
            def _reject(msg: str, status: int = 403) -> bool:
                if is_post:
                    self._drain_small_body()
                self._send_json({"ok": False, "message": msg}, status=status)
                return False

            local_hosts = {"127.0.0.1", "localhost", "::1"}
            bound_port = int(getattr(self.server, "server_port", 0) or 0)
            host_hdr = str(self.headers.get("Host") or "").strip()
            if host_hdr:
                try:
                    parsed_h = urllib.parse.urlparse(f"http://{host_hdr}")
                    h_only = (parsed_h.hostname or "").lower()
                    h_port = parsed_h.port
                except ValueError:
                    return _reject("Invalid Host header", 403)
                if h_only not in local_hosts or (bound_port and h_port and h_port != bound_port):
                    return _reject("Forbidden Host", 403)
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                return _reject("Forbidden cross-site API access", 403)
            origin = str(self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    return _reject("Forbidden Null Origin", 403)
                try:
                    parsed_o = urllib.parse.urlparse(origin)
                    o_host = (parsed_o.hostname or "").lower()
                    o_port = parsed_o.port or (443 if parsed_o.scheme == "https" else 80)
                except ValueError:
                    return _reject("Invalid Origin", 403)
                if o_host not in local_hosts or (bound_port and o_port != bound_port):
                    return _reject("Forbidden Origin", 403)
            if is_post:
                ctype = str(self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype in ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain"):
                    return _reject("Unsupported Content-Type", 415)
            return True

        # ---- GET 子处理 ----

        def _get_static(self, path: str) -> bool:
            if path in ("/", "/index.html"):
                self._send_file(WEB_DIR / "index.html")
                return True
            if path == "/assets/avatar-sora.jpg":
                p_avatar = PERSONA_ROOT / "avatar-sora.jpg"
                self._send_file(p_avatar if p_avatar.exists() else (WEB_DIR / "avatar-sora.jpg"))
                return True
            if path.startswith("/assets/"):
                rel = path[len("/assets/") :].lstrip("/")
                target = (WEB_DIR / rel).resolve()
                try:
                    target.relative_to(WEB_DIR.resolve())
                except ValueError:
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return True
                self._send_file(target)
                return True
            return False

        def _get_config(self) -> None:
            cfg = load_editable_config(target_cfg)
            ctrl = _read_json(CONTROL_PATH, {})
            groups = _read_json(GROUPS_PATH, {})
            names = _read_json(NAMES_PATH, {})
            self._send_json(
                {
                    "config": cfg,
                    "configExists": target_cfg.exists(),
                    "configPath": str(target_cfg),
                    "pause": bool(ctrl.get("pause", False)) if isinstance(ctrl, dict) else False,
                    "discoveredGroups": groups if isinstance(groups, dict) else {},
                    "discoveredUsers": names if isinstance(names, dict) else {},
                    "personaDirs": list_persona_dirs(),
                    "botStatus": proc_mgr.status(),
                }
            )

        def _get_persona(self, qs: dict[str, list[str]]) -> None:
            raw_dir = (qs.get("dir") or [load_editable_config(target_cfg).get("personaDir", "persona")])[0]
            try:
                pdir = _safe_persona_dir(raw_dir)
            except ValueError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=400)
                return
            profile = _read_json(pdir / "profile.json", {})
            merged_profile = bot_config._deep_merge(
                bot_config.DEFAULT_PROFILE, profile if isinstance(profile, dict) else {}
            )
            persona_txt = (pdir / "persona.txt").read_text(encoding="utf-8-sig") if (pdir / "persona.txt").exists() else ""
            lore_txt = (pdir / "lore.txt").read_text(encoding="utf-8-sig") if (pdir / "lore.txt").exists() else ""
            self._send_json(
                {
                    "ok": True,
                    "dir": pdir.relative_to(ROOT).as_posix(),
                    "profile": merged_profile,
                    "personaTxt": persona_txt,
                    "loreTxt": lore_txt,
                }
            )

        def _get_muse_artifact(self, raw_tail: str) -> None:
            status_code, matched_path, fname = muse_api.resolve_artifact(raw_tail)
            if status_code != 200 or matched_path is None:
                self.send_error(HTTPStatus(status_code))
                return
            ctype, _ = mimetypes.guess_type(str(matched_path))
            fsize = matched_path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{urllib.parse.quote(fname)}")
            self.send_header("Content-Length", str(fsize))
            self._send_security_headers()
            self.end_headers()
            with matched_path.open("rb") as fh:
                shutil.copyfileobj(fh, self.wfile, length=65536)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            if path.startswith("/api/") and not self._check_local_origin():
                return
            if self._get_static(path):
                return

            if path == "/api/config":
                self._get_config()
            elif path == "/api/persona":
                self._get_persona(qs)
            elif path == "/api/bot/status":
                st = proc_mgr.status()
                try:
                    st["musePendingApprovals"] = muse_store.overview_counts().get("pendingApprovals", 0)
                except Exception:
                    st["musePendingApprovals"] = 0
                self._send_json(st)
            elif path == "/api/bot/logs":
                self._send_json({"logs": proc_mgr.logs(), "status": proc_mgr.status()})
            elif path == "/api/protocol-engine/status":
                self._send_json(proto_mgr.status())
            elif path == "/api/protocol-engine/qrcode":
                self._send_json(proto_mgr.get_qrcode(refresh=(qs.get("refresh") or ["0"])[0] == "1"))
            elif path == "/api/admin/overview":
                st_code, payload = admin_api.get_overview(
                    load_editable_config(target_cfg),
                    qs,
                    sticker_dir=STICKER_DIR,
                    load_settings_fn=load_panel_settings,
                )
                self._send_json(payload, status=st_code)
            elif path == "/api/admin/members/summary":
                st_code, payload = admin_api.get_members_summary(load_editable_config(target_cfg), qs)
                self._send_json(payload, status=st_code)
            elif path == "/api/admin/backup":
                st_code, payload = admin_api.get_backup(
                    load_editable_config(target_cfg), qs, load_settings_fn=load_panel_settings
                )
                self._send_json(payload, status=st_code)
            elif path == "/api/muse/overview":
                st_code, payload = muse_api.get_overview(load_editable_config(target_cfg), qs)
                self._send_json(payload, status=st_code)
            elif path == "/api/muse/brief":
                st_code, payload = muse_api.get_brief(load_editable_config(target_cfg))
                self._send_json(payload, status=st_code)
            elif path.startswith("/api/muse/artifacts/"):
                self._get_muse_artifact(path[len("/api/muse/artifacts/") :])
            elif path.startswith("/api/voice/"):
                self._send_media_under(path[len("/api/voice/") :], voice_engine.VOICE_DIR, _ALLOWED_VOICE_EXTS)
            elif path.startswith("/api/stickers/"):
                self._send_media_under(path[len("/api/stickers/") :], STICKER_DIR, _ALLOWED_STICKER_EXTS)
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        # ---- POST 子处理 ----

        def _post_config(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            cfg = body.get("config")
            if not isinstance(cfg, dict):
                return 400, {"ok": False, "message": "缺少 config 对象"}
            proto = str(cfg.get("protocol") or "onebot").strip().lower()
            if proto not in ("onebot", "official"):
                return 400, {"ok": False, "message": "protocol 必须是 onebot 或 official"}
            _safe_persona_dir(cfg.get("personaDir"))

            cleaned_cfg = dict(cfg)
            for legacy_key in ("deepseekApiKey", "clientSecret", "appId", "sisterOpenid", "groupOpenid"):
                cleaned_cfg.pop(legacy_key, None)

            _write_json(target_cfg, cleaned_cfg)
            bot_config.load_config(target_cfg, force=True)
            mcp_client.clear_cache()

            if "pause" in body:
                ctrl = _read_json(CONTROL_PATH, {})
                if not isinstance(ctrl, dict):
                    ctrl = {}
                ctrl["pause"] = bool(body["pause"])
                _write_json(CONTROL_PATH, ctrl)

            return 200, {"ok": True, "message": f"配置已保存到 {target_cfg.name}", "configPath": str(target_cfg)}

        def _post_persona(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            pdir = _safe_persona_dir(str(body.get("dir") or "persona"))
            pdir.mkdir(parents=True, exist_ok=True)
            profile = body.get("profile")
            if isinstance(profile, dict):
                _write_json(pdir / "profile.json", profile)
            if "personaTxt" in body:
                _write_text_atomic(pdir / "persona.txt", str(body["personaTxt"]))
            if "loreTxt" in body:
                _write_text_atomic(pdir / "lore.txt", str(body["loreTxt"]))
            bot_config.invalidate_caches()
            try:
                rel_disp = pdir.relative_to(ROOT).as_posix()
            except ValueError:
                rel_disp = pdir.name
            return 200, {"ok": True, "message": f"角色模板已保存到 {rel_disp}/"}

        def _dispatch_post(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path == "/api/config":
                return self._post_config(body)
            if path == "/api/persona":
                return self._post_persona(body)

            # 连通性测试与诊断
            if path == "/api/test/llm":
                llm_cfg = body.get("llm") if isinstance(body.get("llm"), dict) else {}
                return 200, test_llm_connection(llm_cfg, saved_cfg=load_editable_config(target_cfg))
            if path == "/api/test/search":
                search_cfg = body.get("search") if isinstance(body.get("search"), dict) else {}
                test_q = str(body.get("query") or "阴阳师 最新式神").strip() or "阴阳师 最新式神"
                return 200, web_research.test_search_engine(search_cfg, query=test_q)
            if path == "/api/test/voice":
                voice_cfg = body.get("voice") if isinstance(body.get("voice"), dict) else {}
                return 200, voice_engine.test_voice_engine(voice_cfg, full_cfg=load_editable_config(target_cfg))
            if path == "/api/test/mcp":
                srv_cfg = body.get("server") if isinstance(body.get("server"), dict) else {}
                return 200, mcp_client.test_server(srv_cfg)
            if path == "/api/test/onebot":
                ob_cfg = body.get("onebot") if isinstance(body.get("onebot"), dict) else {}
                return 200, test_onebot_connection(ob_cfg)
            if path == "/api/official/diagnose":
                cfg = body.get("config") if isinstance(body.get("config"), dict) else load_editable_config(target_cfg)
                return 200, diagnose_official_group(cfg)

            # 机器人与协议引擎进程控制
            if path == "/api/bot/start":
                proto = body.get("protocol")
                return 200, proc_mgr.start(protocol=str(proto) if proto else None, config_file=target_cfg)
            if path == "/api/bot/stop":
                return 200, proc_mgr.stop()
            if path == "/api/protocol-engine/start":
                return 200, proto_mgr.start(load_editable_config(target_cfg))
            if path == "/api/protocol-engine/stop":
                return 200, proto_mgr.stop()
            if path == "/api/protocol-engine/auth-token":
                return 200, proto_mgr.set_auth_token(str(body.get("token") or ""))
            if path == "/api/protocol-engine/launch-qq":
                return 200, proto_mgr.launch_native_qq()
            if path == "/api/protocol-engine/logout":
                return 200, proto_mgr.logout()

            # Muse 工作台路由
            if path.startswith("/api/muse/"):
                cfg = load_editable_config(target_cfg)
                muse_routes = {
                    "/api/muse/approvals/decide": lambda: muse_api.post_approval_decide(cfg, body),
                    "/api/muse/tasks/submit": lambda: muse_api.post_task_submit(cfg, body),
                    "/api/muse/tasks/cancel": lambda: muse_api.post_task_cancel(body),
                    "/api/muse/watchers/create": lambda: muse_api.post_watcher_create(cfg, body),
                    "/api/muse/watchers/toggle": lambda: muse_api.post_watcher_toggle(body),
                    "/api/muse/watchers/delete": lambda: muse_api.post_watcher_delete(body),
                    "/api/muse/watchers/check": lambda: muse_api.post_watcher_check(body),
                    "/api/muse/memory/save": lambda: muse_api.post_memory_save(cfg, body),
                    "/api/muse/memory/delete": lambda: muse_api.post_memory_delete(body),
                    "/api/muse/threads/delete": lambda: muse_api.post_thread_delete(body),
                }
                fn = muse_routes.get(path)
                return fn() if fn else None

            # 群管、风控、FAQ、定时任务、备份与表情包路由
            if path.startswith("/api/admin/") or path.startswith("/api/stickers/"):
                cfg = load_editable_config(target_cfg)
                admin_routes = {
                    "/api/admin/rules": lambda: admin_api.post_rules(
                        cfg, body, load_settings_fn=load_panel_settings, save_settings_fn=save_panel_settings
                    ),
                    "/api/admin/join-requests/decide": lambda: admin_api.post_join_decide(cfg, body),
                    "/api/admin/tasks/create": lambda: admin_api.post_task_create(cfg, body),
                    "/api/admin/tasks/delete": lambda: admin_api.post_task_delete(body),
                    "/api/admin/tasks/preview": lambda: admin_api.post_task_preview(cfg, body),
                    "/api/admin/test-alert": lambda: admin_api.post_test_alert(
                        body, load_settings_fn=load_panel_settings, send_alert_fn=send_offline_alert
                    ),
                    "/api/admin/guard/save": lambda: admin_api.post_guard_save(cfg, body),
                    "/api/admin/guard/test": lambda: admin_api.post_guard_test(cfg, body),
                    "/api/admin/faq/save": lambda: admin_api.post_faq_save(body),
                    "/api/admin/faq/delete": lambda: admin_api.post_faq_delete(body),
                    "/api/admin/faq/search": lambda: admin_api.post_faq_search(body),
                    "/api/admin/restore": lambda: admin_api.post_restore(
                        cfg, body, load_settings_fn=load_panel_settings, save_settings_fn=save_panel_settings
                    ),
                    "/api/stickers/upload": lambda: admin_api.post_sticker_upload(body, sticker_dir=STICKER_DIR),
                    "/api/stickers/delete": lambda: admin_api.post_sticker_delete(body, sticker_dir=STICKER_DIR),
                }
                fn = admin_routes.get(path)
                return fn() if fn else None

            return None

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path.startswith("/api/") and not self._check_local_origin(is_post=True):
                return

            try:
                body = self._read_body_json()
            except OverflowError as exc:
                self._send_json({"ok": False, "message": str(exc)}, status=413)
                return
            except Exception as exc:
                self._send_json({"ok": False, "message": f"JSON 格式错误: {exc}"}, status=400)
                return

            try:
                res = self._dispatch_post(path, body)
            except ValueError as exc:
                self._send_json({"ok": False, "message": f"参数格式错误: {exc}"}, status=400)
                return
            if res is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            status_code, payload = res
            self._send_json(payload, status=status_code)

    return _LocalThreadingHTTPServer((host, port), PanelHandler)


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is None or sys.stderr is None:
        try:
            log_file = ROOT / "logs" / "web-panel.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            if log_file.exists() and log_file.stat().st_size > 5 * 1024 * 1024:
                bak = log_file.with_suffix(".log.1")
                bak.unlink(missing_ok=True)
                log_file.replace(bak)
            fh = open(log_file, "a", encoding="utf-8", buffering=1)
            if sys.stdout is None:
                sys.stdout = fh  # type: ignore[assignment]
            if sys.stderr is None:
                sys.stderr = fh  # type: ignore[assignment]
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="QQ 群机器人可视化 Web 设置面板")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="启动后自动打开默认浏览器")
    parser.add_argument("--autostart", action="store_true", help="启动面板时自动联启内置 NapCat 与机器人")
    parser.add_argument("--install-autostart", action="store_true", help="注册 Windows 开机静默后台自启")
    parser.add_argument("--uninstall-autostart", action="store_true", help="取消 Windows 开机静默后台自启")
    args = parser.parse_args(argv)

    if args.install_autostart or args.uninstall_autostart:
        appdata = os.environ.get("APPDATA") or ""
        if not appdata:
            print("[autostart] 未找到 APPDATA 环境变量", flush=True)
            return 1
        vbs = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "KasuganoSoraQQBot.vbs"
        if args.uninstall_autostart:
            if vbs.exists():
                vbs.unlink(missing_ok=True)
                print(f"[autostart] 已取消开机自启：{vbs}", flush=True)
            else:
                print("[autostart] 当前未注册开机自启项", flush=True)
            return 0
        py_cur = Path(sys.executable).resolve()
        pyw = py_cur.parent / "pythonw.exe"
        if not pyw.exists():
            pyw = py_cur
        script_path = Path(__file__).resolve()
        content = (
            'Set WshShell = CreateObject("WScript.Shell")\r\n'
            'Set env = WshShell.Environment("Process")\r\n'
            'env("PYTHONUTF8") = "1"\r\n'
            'env("PYTHONIOENCODING") = "utf-8"\r\n'
            f'WshShell.CurrentDirectory = "{ROOT.resolve()}"\r\n'
            f'WshShell.Run """{pyw}"" ""{script_path}"" --autostart", 0, False\r\n'
        )
        vbs.parent.mkdir(parents=True, exist_ok=True)
        with vbs.open("w", encoding="utf-16", newline="") as fh:
            fh.write(content)
        print(f"[autostart] 已写入开机自启脚本：{vbs}", flush=True)
        print(f"[autostart] 运行时：{pyw}", flush=True)
        return 0

    probe_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    for cand_port in range(args.port, args.port + 11):
        if _tcp_open(cand_port, host=probe_host):
            cand_url = f"http://{probe_host}:{cand_port}"
            try:
                probe = requests.get(f"{cand_url}/api/bot/status", timeout=1.5)
                if probe.ok and "running" in (probe.json() or {}):
                    print(f"[panel] 设置面板已在后台运行：{cand_url}", flush=True)
                    if args.open_browser:
                        webbrowser.open(cand_url)
                    return 0
            except Exception:
                pass

    proc_mgr = BotProcessManager(load_cfg_fn=load_editable_config)
    proto_mgr = ProtocolEngineManager(load_cfg_fn=load_editable_config)
    server = None
    bound_port = args.port
    last_err: Exception | None = None
    for cand_port in range(args.port, args.port + 11):
        try:
            server = create_server(host=args.host, port=cand_port, manager=proc_mgr, protocol_manager=proto_mgr)
            bound_port = cand_port
            break
        except OSError as exc:
            last_err = exc
            continue
    if server is None:
        print(f"[panel] 无法监听端口 {args.port}~{args.port + 10}：{last_err}", flush=True)
        return 1
    url = f"http://{args.host}:{bound_port}"
    if bound_port != args.port:
        print(f"[panel] 默认端口 {args.port} 已被其他程序占用，已自动改用端口 {bound_port}", flush=True)
    print(f"[panel] 设置面板已启动：{url}", flush=True)

    stop_ev = threading.Event()
    threading.Thread(target=_start_offline_watchdog, args=(proto_mgr, stop_ev, f"{url}/"), daemon=True).start()

    ps = load_panel_settings()
    should_autostart = bool(ps.get("autoStartAll", True)) if (args.autostart or "autoStartAll" in ps) else False
    if should_autostart:
        def _auto_boot() -> None:
            try:
                cfg_file = bot_config.config_path()
                if not cfg_file.exists():
                    print("[panel] 首次部署运行：请在浏览器面板中填写配置并点击启动内置 NapCat 与机器人。", flush=True)
                    return
                cfg = load_editable_config(cfg_file)
                if bot_config.get_protocol(cfg) == "onebot" and proto_mgr.is_installed():
                    st = proto_mgr.status()
                    if not st.get("running"):
                        proto_mgr.start(cfg)
                        time.sleep(3.5)
                if not proc_mgr.status().get("running"):
                    proc_mgr.start(config_file=cfg_file)
            except Exception as exc:
                print(f"[panel] 自动联启异常: {exc}", flush=True)

        threading.Thread(target=_auto_boot, daemon=True).start()

    if args.open_browser and not os.environ.get("SORA_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[panel] 正在关闭设置面板...", flush=True)
    finally:
        stop_ev.set()
        try:
            proc_mgr.stop()
        except Exception:
            pass
        try:
            proto_mgr.stop()
        except Exception:
            pass
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
