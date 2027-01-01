"""Web 面板子进程管理：机器人主进程与内置 NapCatQQ 协议引擎。"""

from __future__ import annotations

import base64
import collections
import hashlib
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests

import bot_config
import storage_utils

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
ROOT = SCRIPTS_DIR.parent
BOT_SCRIPT = SCRIPTS_DIR / "qq-sticker-bot.py"
NAPCAT_DIR = ROOT / "runtime" / "napcat"
NAPCAT_WEBUI_PORT = 6099
BOT_PID_PATH = ROOT / "logs" / "bot.pid"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 0.2) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


class BotProcessManager:
    """管理机器人子进程的启动、停止与环形日志缓冲。"""

    def __init__(
        self,
        max_lines: int = 300,
        *,
        load_cfg_fn: Callable[[Path | None], dict[str, Any]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._log_file_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._logs: collections.deque[str] = collections.deque(maxlen=max_lines)
        self._started_at: float | None = None
        self._protocol: str = ""
        self._log_file = ROOT / "logs" / "bot-runtime.log"
        self._load_cfg_fn = load_cfg_fn

    def _append_log_file(self, text: str) -> None:
        with self._log_file_lock:
            try:
                self._log_file.parent.mkdir(parents=True, exist_ok=True)
                if self._log_file.exists() and self._log_file.stat().st_size > 5 * 1024 * 1024:
                    backup = self._log_file.with_suffix(".log.bak")
                    if backup.exists():
                        backup.unlink(missing_ok=True)
                    self._log_file.replace(backup)
                with self._log_file.open("a", encoding="utf-8") as fh:
                    fh.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
            except Exception:
                pass

    def _reader(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                text = line.rstrip("\r\n")
                if text:
                    with self._lock:
                        self._logs.append(text)
                    self._append_log_file(text)
        except Exception:
            pass
        finally:
            rc = proc.poll()
            msg = f"[panel] 机器人进程已退出 (code={rc})"
            with self._lock:
                self._logs.append(msg)
            self._append_log_file(msg)

    def _external_bot_pid(self) -> int | None:
        try:
            if BOT_PID_PATH.exists():
                raw = BOT_PID_PATH.read_text(encoding="utf-8", errors="ignore").strip()
                if raw.isdigit():
                    pid = int(raw)
                    if pid_alive(pid):
                        return pid
        except Exception:
            pass
        return None

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            if running and self._proc:
                return {
                    "running": True,
                    "pid": self._proc.pid,
                    "protocol": self._protocol,
                    "startedAt": int(self._started_at) if self._started_at else None,
                }
        ext_pid = self._external_bot_pid()
        if ext_pid is not None:
            return {
                "running": True,
                "pid": ext_pid,
                "protocol": self._protocol or bot_config.get_protocol(),
                "startedAt": None,
                "external": True,
            }
        return {"running": False, "pid": None, "protocol": "", "startedAt": None}

    def logs(self) -> list[str]:
        with self._lock:
            return list(self._logs)

    def start(self, protocol: str | None = None, config_file: Path | None = None) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, "alreadyRunning": True, **self._status_unlocked()}
            py_exe = Path(sys.executable)
            if py_exe.name.lower() == "pythonw.exe" and (py_exe.parent / "python.exe").exists():
                py_exe = py_exe.parent / "python.exe"
            cmd = [str(py_exe), str(BOT_SCRIPT), "--no-log-redirect"]
            if protocol in ("onebot", "official"):
                cmd.extend(["--protocol", protocol])
            if config_file:
                cmd.extend(["--config", str(config_file)])
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
            self._logs.clear()
            start_msg = f"[panel] 启动命令: {' '.join(cmd)}"
            self._logs.append(start_msg)
            self._append_log_file(start_msg)
            self._proc = subprocess.Popen(
                cmd,
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **kwargs,
            )
            self._started_at = time.time()
            cfg_for_proto = self._load_cfg_fn(config_file) if self._load_cfg_fn else bot_config.load_config(config_file)
            self._protocol = protocol or bot_config.get_protocol(cfg_for_proto)
            threading.Thread(target=self._reader, args=(self._proc,), daemon=True).start()
            return {"ok": True, **self._status_unlocked()}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None or proc.poll() is not None:
            return {"ok": True, "running": False}
        try:
            proc.terminate()
            proc.wait(timeout=4)
        except Exception:
            pass
        if proc.poll() is None and os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        stop_msg = "[panel] 已手动停止机器人进程"
        with self._lock:
            self._logs.append(stop_msg)
        self._append_log_file(stop_msg)
        return {"ok": True, "running": False}

    def _status_unlocked(self) -> dict[str, Any]:
        running = self._proc is not None and self._proc.poll() is None
        return {
            "running": running,
            "pid": self._proc.pid if running and self._proc else None,
            "protocol": self._protocol if running else "",
            "startedAt": int(self._started_at) if running and self._started_at else None,
        }


class ProtocolEngineManager:
    """管理内置 NapCatQQ Windows Node 引擎（纯本地免注册、零 Auth Token、免注入本机 QQ）。"""

    def __init__(
        self,
        engine_dir: Path | None = None,
        webui_port: int = NAPCAT_WEBUI_PORT,
        *,
        load_cfg_fn: Callable[[Path | None], dict[str, Any]] | None = None,
    ) -> None:
        self.engine_dir = engine_dir or NAPCAT_DIR
        self.webui_port = webui_port
        self._lock = threading.Lock()
        self._cred_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._logs: collections.deque[str] = collections.deque(maxlen=250)
        self._sess_local = threading.local()
        self._credential: str = ""
        self._ob_http_port: int = 3000
        self._ob_token: str = ""
        self._status_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._load_cfg_fn = load_cfg_fn

    def _get_session(self) -> requests.Session:
        s = getattr(self._sess_local, "session", None)
        if s is None:
            s = requests.Session()
            self._sess_local.session = s
        return s

    def _core_dir(self) -> Path:
        nested = self.engine_dir / "napcat"
        if (nested / "napcat.mjs").exists():
            return nested
        return self.engine_dir

    def is_installed(self) -> bool:
        return (
            (self.engine_dir / "node.exe").exists()
            and (self.engine_dir / "index.js").exists()
            and (self._core_dir() / "napcat.mjs").exists()
        )

    def _config_dir(self) -> Path:
        return self._core_dir() / "config"

    def _cache_qr_path(self) -> Path:
        return self._core_dir() / "cache" / "qrcode.png"

    def _webui_cfg_path(self) -> Path:
        return self._config_dir() / "webui.json"

    def _ensure_bootstrap_files(self, ob_ws_port: int = 3001, ob_http_port: int = 3000, ob_token: str = "") -> str:
        cfg_dir = self._config_dir()
        cfg_dir.mkdir(parents=True, exist_ok=True)
        self._ob_http_port = int(ob_http_port)
        self._ob_token = ob_token

        webui_path = self._webui_cfg_path()
        existing_webui = storage_utils.read_json(webui_path, {}) if webui_path.exists() else {}
        if not isinstance(existing_webui, dict):
            existing_webui = {}
        token = str(existing_webui.get("token") or "").strip() or secrets.token_hex(8)
        webui_cfg = dict(existing_webui)
        webui_cfg.update(
            {
                "host": "127.0.0.1",
                "port": self.webui_port,
                "token": token,
                "loginRate": max(20, int(existing_webui.get("loginRate") or 20)),
                "autoLoginAccount": str(existing_webui.get("autoLoginAccount") or ""),
                "disableWebUI": False,
            }
        )
        storage_utils.atomic_write_json(webui_path, webui_cfg)

        ob11_cfg = {
            "network": {
                "httpServers": [
                    {
                        "name": "sora-http",
                        "enable": True,
                        "host": "127.0.0.1",
                        "port": int(ob_http_port),
                        "enableCors": False,
                        "enableWebsocket": True,
                        "messagePostFormat": "array",
                        "token": ob_token,
                        "debug": False,
                    }
                ],
                "httpSseServers": [],
                "httpClients": [],
                "websocketServers": [
                    {
                        "name": "sora-ws",
                        "enable": True,
                        "host": "127.0.0.1",
                        "port": int(ob_ws_port),
                        "messagePostFormat": "array",
                        "reportSelfMessage": False,
                        "token": ob_token,
                        "enableForcePushEvent": True,
                        "debug": False,
                        "heartInterval": 30000,
                    }
                ],
                "websocketClients": [],
                "plugins": [],
            },
            "musicSignUrl": "",
            "enableLocalFile2Url": False,
            "parseMultMsg": False,
        }
        storage_utils.atomic_write_json(cfg_dir / "onebot11.json", ob11_cfg)
        for acc_file in cfg_dir.glob("onebot11_*.json"):
            try:
                cur = storage_utils.read_json(acc_file, {})
                net = cur.get("network") if isinstance(cur, dict) else None
                if not isinstance(net, dict) or (
                    not any(s.get("enable") for s in (net.get("websocketServers") or []))
                    and not any(s.get("enable") for s in (net.get("httpServers") or []))
                ):
                    storage_utils.atomic_write_json(acc_file, ob11_cfg)
                else:
                    changed = False
                    for srv in net.get("httpServers") or []:
                        if isinstance(srv, dict) and srv.get("name") == "sora-http":
                            srv["port"] = int(ob_http_port)
                            srv["token"] = ob_token
                            srv["enableCors"] = False
                            changed = True
                    for srv in net.get("websocketServers") or []:
                        if isinstance(srv, dict) and srv.get("name") == "sora-ws":
                            srv["port"] = int(ob_ws_port)
                            srv["token"] = ob_token
                            changed = True
                    if changed:
                        storage_utils.atomic_write_json(acc_file, cur)
            except Exception:
                pass
        return token

    def _napcat_login_credential(self) -> str:
        with self._cred_lock:
            if self._credential:
                return self._credential
        wcfg = storage_utils.read_json(self._webui_cfg_path(), {})
        token = str(wcfg.get("token") or "").strip()
        if not token:
            return ""
        h = hashlib.sha256(f"{token}.napcat".encode("utf-8")).hexdigest()
        try:
            resp = self._get_session().post(
                f"http://127.0.0.1:{self.webui_port}/api/auth/login",
                json={"hash": h},
                timeout=4,
            )
            data = resp.json()
            cred = str(((data.get("data") or {}).get("Credential")) or "")
            if cred:
                with self._cred_lock:
                    self._credential = cred
                return cred
        except Exception:
            pass
        return ""

    def _napcat_api(self, path: str, body: dict[str, Any] | None = None, timeout: int = 6) -> dict[str, Any]:
        if not tcp_open(self.webui_port):
            raise ConnectionError(f"NapCat WebUI port {self.webui_port} not open")
        sess = self._get_session()
        cred = self._napcat_login_credential()
        headers = {"Authorization": f"Bearer {cred}"} if cred else {}
        resp = sess.post(
            f"http://127.0.0.1:{self.webui_port}/api/{path.lstrip('/')}",
            headers=headers,
            json=body or {},
            timeout=timeout,
        )
        data = resp.json()
        if isinstance(data, dict) and data.get("code") == -1 and "Unauthorized" in str(data.get("message", "")):
            with self._cred_lock:
                self._credential = ""
            cred = self._napcat_login_credential()
            headers = {"Authorization": f"Bearer {cred}"} if cred else {}
            resp = sess.post(
                f"http://127.0.0.1:{self.webui_port}/api/{path.lstrip('/')}",
                headers=headers,
                json=body or {},
                timeout=timeout,
            )
            data = resp.json()
        return data if isinstance(data, dict) else {}

    def _reader(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                text = _ANSI_RE.sub("", line).rstrip("\r\n")
                if not text:
                    continue
                if "▄" in text or "█" in text or "▀" in text:
                    continue
                with self._lock:
                    self._logs.append(text)
        except Exception:
            pass
        finally:
            rc = proc.poll()
            with self._lock:
                self._logs.append(f"[napcat] 内置 NapCat 进程已退出 (code={rc})")

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.is_installed():
            return {"ok": False, "message": "内置 NapCat Windows Node 引擎尚未安装（缺少 runtime/napcat）"}

        ob = bot_config.get_onebot_config(cfg)
        ws_port = 3001
        http_port = 3000
        try:
            p_ws = urllib.parse.urlparse(ob.get("wsUrl") or "")
            if p_ws.port:
                ws_port = p_ws.port
        except Exception:
            pass
        try:
            p_http = urllib.parse.urlparse(ob.get("httpUrl") or "")
            if p_http.port:
                http_port = p_http.port
        except Exception:
            pass

        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return {"ok": True, "alreadyRunning": True, "pid": self._proc.pid}
            self._status_cache = (0.0, {})
            with self._cred_lock:
                self._credential = ""
            self._ensure_bootstrap_files(ws_port, http_port, ob.get("accessToken") or "")
            try:
                self._cache_qr_path().unlink(missing_ok=True)
            except Exception:
                pass

            ed = str(self.engine_dir.resolve())
            env = os.environ.copy()
            env["NAPCAT_DISABLE_PIPE"] = "1"
            cmd = [str(self.engine_dir / "node.exe"), str(self.engine_dir / "index.js")]
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = (
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                )
            self._logs.clear()
            self._logs.append(
                f"[napcat] 启动内置 NapCatQQ（独立 Node 无头模式，免注册/零 Auth Token，WS:{ws_port} / HTTP:{http_port}）"
            )
            self._proc = subprocess.Popen(
                cmd,
                cwd=ed,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                **kwargs,
            )
            threading.Thread(target=self._reader, args=(self._proc,), daemon=True).start()
            return {"ok": True, "running": True, "pid": self._proc.pid}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._status_cache = (0.0, {})
        with self._cred_lock:
            self._credential = ""
        if proc is not None and proc.poll() is None:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self._lock:
                self._logs.append("[napcat] 已停止内置 NapCat 协议引擎")
            return {"ok": True, "running": False}
        if tcp_open(self._ob_http_port) or tcp_open(self.webui_port):
            return {
                "ok": False,
                "running": True,
                "message": "检测到 NapCat 由外部窗口或旧会话启动，面板无法直接强杀，请手动关闭对应进程或重启电脑。",
            }
        with self._lock:
            self._logs.append("[napcat] 已停止内置 NapCat 协议引擎")
        return {"ok": True, "running": False}

    def status(self, *, force: bool = False) -> dict[str, Any]:
        now_t = time.time()
        with self._lock:
            if not force and self._status_cache[1] and (now_t - self._status_cache[0]) < 1.5:
                cached = dict(self._status_cache[1])
                cached["logs"] = list(self._logs)[-80:]
                return cached
        installed = self.is_installed()
        with self._lock:
            proc_running = self._proc is not None and self._proc.poll() is None
            pid = self._proc.pid if proc_running and self._proc else None
            logs = list(self._logs)[-80:]

        try:
            cfg_obj = self._load_cfg_fn(bot_config.config_path()) if self._load_cfg_fn else bot_config.load_config()
            live_ob = bot_config.get_onebot_config(cfg_obj)
            ob_http = live_ob.get("httpUrl") or ""
            ob_tok = live_ob.get("accessToken") or ""
            if ob_http:
                p_ob = urllib.parse.urlparse(ob_http)
                ob_host = p_ob.hostname or "127.0.0.1"
                ob_port = p_ob.port or (443 if p_ob.scheme == "https" else 80)
            else:
                ob_host, ob_port = "127.0.0.1", self._ob_http_port
        except Exception:
            ob_host, ob_port, ob_tok = "127.0.0.1", self._ob_http_port, self._ob_token

        bridge_ready = False
        online = False
        login_info: dict[str, Any] = {"online": False, "uin": "", "nick": "", "mode": "napcat"}
        qr_ready = False

        if tcp_open(ob_port, host=ob_host):
            try:
                hdrs = {"Authorization": f"Bearer {ob_tok}"} if ob_tok else {}
                r = self._get_session().post(
                    f"http://{ob_host}:{ob_port}/get_login_info",
                    headers=hdrs,
                    json={},
                    timeout=1.5,
                )
                if r.ok:
                    d = (r.json() or {}).get("data") or {}
                    if d.get("user_id"):
                        online = True
                        bridge_ready = True
                        login_info["online"] = True
                        login_info["uin"] = str(d.get("user_id"))
                        login_info["nick"] = str(d.get("nickname") or "")
            except Exception:
                pass

        if not online and tcp_open(self.webui_port):
            try:
                chk = self._napcat_api("QQLogin/CheckLoginStatus", timeout=2)
                if chk.get("code") == 0:
                    bridge_ready = True
                    d = chk.get("data") or {}
                    if d.get("isLogin"):
                        online = True
                        login_info["online"] = True
                        info_res = self._napcat_api("QQLogin/GetQQLoginInfo", timeout=2)
                        id_data = info_res.get("data") or {}
                        login_info["uin"] = str(id_data.get("uin") or "")
                        login_info["nick"] = str(id_data.get("nick") or "")
                    elif d.get("qrcodeurl"):
                        qr_ready = True
            except Exception:
                pass

        running = proc_running or bridge_ready or online
        if running and not online and not qr_ready and self._cache_qr_path().exists():
            qr_ready = True
        wcfg = storage_utils.read_json(self._webui_cfg_path(), {})
        webui_token = str(wcfg.get("token") or "")
        result = {
            "installed": installed,
            "running": running,
            "pid": pid,
            "bridgeReady": bridge_ready,
            "qrReady": qr_ready,
            "loginInfo": login_info,
            "napcatWebUrl": f"http://127.0.0.1:{self.webui_port}/webui?token={webui_token}" if webui_token else "",
            "logs": logs,
        }
        with self._lock:
            self._status_cache = (time.time(), dict(result))
        return result

    def get_qrcode(self, refresh: bool = False) -> dict[str, Any]:
        qr_file = self._cache_qr_path()
        if refresh:
            with self._lock:
                self._status_cache = (0.0, {})
            try:
                old_mtime = qr_file.stat().st_mtime if qr_file.exists() else 0.0
                self._napcat_api("QQLogin/RefreshQRcode", timeout=5)
                for _ in range(15):
                    time.sleep(0.25)
                    if qr_file.exists() and qr_file.stat().st_mtime > old_mtime and qr_file.stat().st_size > 100:
                        break
            except Exception:
                pass

        if qr_file.exists() and qr_file.stat().st_size > 100:
            raw = qr_file.read_bytes()
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                b64 = base64.b64encode(raw).decode("ascii")
                return {"ok": True, "data": {"qrcode": f"data:image/png;base64,{b64}"}}

        try:
            res = self._napcat_api("QQLogin/GetQQLoginQrcode", timeout=5)
            d = res.get("data") or {}
            qr = str(d.get("qrcode") or "")
            if qr.startswith("data:image/"):
                return {"ok": True, "data": {"qrcode": qr}}
            if qr and not qr.startswith("http"):
                return {"ok": True, "data": {"qrcode": f"data:image/png;base64,{qr}"}}
        except Exception:
            pass

        return {"ok": False, "message": "二维码尚未生成：请先点击「启动内置 NapCat」，等待 3~5 秒后再点获取二维码"}

    def set_auth_token(self, token: str) -> dict[str, Any]:
        return {"ok": True, "message": "NapCat 纯本地模式无需任何 Auth Token！"}

    def launch_native_qq(self) -> dict[str, Any]:
        return self.start()

    def logout(self) -> dict[str, Any]:
        return self.stop()
