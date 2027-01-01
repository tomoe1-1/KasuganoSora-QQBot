#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""构建 Windows 64 位绿色便携部署包（安全脱敏通用版）。

产物特点：
- 内置官方 Windows 嵌入式 Python 3.13 + 运行依赖（无需目标电脑安装 Python）
- 内置独立版 NapCatQQ Windows Node 引擎（免 QQNT 注入、免第三方注册/Auth Token）
- 严格剔除个人 API Key、QQ 号/登录态、群号、聊天记录、记忆数据库与缓存
- 打包后自动执行文件完整性校验与隐私密钥零泄露扫描，并生成 SHA256 校验文件
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"
TOP_DIR = "KasuganoSora-QQBot"

NAPCAT_EXCLUDED_ROOT_FILES = {
    "guild1.db",
    "guild1.db-shm",
    "guild1.db-wal",
    "beacon_report.log",
}

NAPCAT_ACCOUNT_CFG_RE = re.compile(r"^(?:napcat|onebot11|napcat_protocol)_\d+\.json$", re.I)
NAPCAT_NON_WIN64_RE = re.compile(r"(?:^|[._/\\-])(?:darwin|linux|arm64)(?:[._/\\-]|$)", re.I)
NAPCAT_UNUSED_INJECTOR_FILES = {
    "launcher.bat",
    "launcher-user.bat",
    "launcher-win10.bat",
    "launcher-win10-user.bat",
    "killqq.bat",
    "quickloginexample.bat",
    "launcher-elevate.ps1",
    "napcatwinboothook.dll",
    "napcatwinbootmain.exe",
}

DEPLOY_GUIDE_TEXT = """================================================================
  春日野穹 QQ 群机器人 · Windows 64 位绿色便携部署包
================================================================

本部署包已内置：
  1. 独立嵌入式 Python 3.13 运行时与全部依赖（目标电脑无需安装 Python）
  2. 独立版 NapCatQQ OneBot v11 协议引擎（无需安装 QQNT，免第三方注册）
  3. 可视化 Web 设置面板（http://127.0.0.1:8765）
  4. 春日野穹角色人设、专属表情包库与《阴阳师》萌新默认 FAQ 知识库
  5. 安全脱敏：不包含任何个人 API Key、QQ 号、群号或聊天记录

----------------------------------------------------------------
快速启动步骤（3 分钟完成）
----------------------------------------------------------------
第一步：解压
  将整个文件夹解压到不含特殊符号的路径，例如：D:\\KasuganoSora-QQBot\\
  （建议不要直接放在 C:\\Program Files 等需要管理员权限的受保护目录）

第二步：启动设置面板
  双击「启动设置面板.bat」，浏览器会自动打开：
  http://127.0.0.1:8765

第三步：填写基础配置并保存
  1. 在「AI 大模型」页填入你的 API Key（如 DeepSeek / OpenAI / 硅基流动等），
     点击「测试模型连接」确认联通；
  2. 在「协议与群配置」页填入「主群号」与「特权身份（哥哥）QQ 号」；
  3. 点击右上角「保存全部配置」。

第四步：扫码登录 QQ 小号并启动机器人
  1. 在「协议与群配置」页点击「启动内置 NapCat」；
  2. 等待 3~5 秒出现登录二维码，用作为机器人的 QQ 小号扫码登录；
  3. 确认状态显示「已在线」后，点击右上角「启动机器人」即可在群里 @穹 对话！

第五步（可选）：群管风控与开机后台自启
  - 点击左侧「群管与自动化」可可视化配置：
    入群 QQ 等级门槛、隐藏等级策略、群内防广告撤回禁言、周期定时清理、
    可编辑群知识库 FAQ、拖拽上传穹专属表情包、掉线桌面/Webhook 提醒与规则备份。
  - 如需电脑开机后静默后台挂机（无黑框窗口），双击「安装开机后台自启.bat」；
    取消自启请双击「取消开机后台自启.bat」。

----------------------------------------------------------------
常见问题排查
----------------------------------------------------------------
1. 杀毒软件误报拦截？
   由于内置了独立的 python.exe 与 NapCat node.exe，如被 Windows Defender 或
   第三方安全软件拦截，将本解压目录加入白名单/信任区即可。

2. 群内自动撤回 / 禁言 / 审批加群不生效？
   请先在 QQ 群里将机器人小号设为「群管理员」。

3. 换电脑或升级时如何迁移规则？
   在面板「群管与自动化」点击「导出规则备份」保存 JSON 文件（自动脱敏不含 API Key），
   在新机器上点击「导入恢复」即可还原所有群管规则、周期任务与 FAQ。
"""


def _read_json_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _collect_local_secrets() -> list[tuple[str, str]]:
    """收集本机不应出现在通用脱敏包里的个人敏感字符串，用于构建后零泄露核查。"""
    found: list[tuple[str, str]] = []
    candidates: list[tuple[str, Any]] = []
    for cfg_name in ("qq-channel.config.json", "bot.config.json"):
        cfg = _read_json_safe(ROOT / "scripts" / cfg_name)
        if not cfg:
            continue
        candidates.extend(
            [
                (f"{cfg_name}:llm.apiKey", ((cfg.get("llm") or {}).get("apiKey") if isinstance(cfg.get("llm"), dict) else "")),
                (f"{cfg_name}:search.apiKey", ((cfg.get("search") or {}).get("apiKey") if isinstance(cfg.get("search"), dict) else "")),
                (f"{cfg_name}:official.appId", ((cfg.get("official") or {}).get("appId") if isinstance(cfg.get("official"), dict) else "")),
                (f"{cfg_name}:official.clientSecret", ((cfg.get("official") or {}).get("clientSecret") if isinstance(cfg.get("official"), dict) else "")),
                (f"{cfg_name}:voice.ttsApiKey", ((cfg.get("voice") or {}).get("ttsApiKey") if isinstance(cfg.get("voice"), dict) else "")),
                (f"{cfg_name}:voice.asrApiKey", ((cfg.get("voice") or {}).get("asrApiKey") if isinstance(cfg.get("voice"), dict) else "")),
                (f"{cfg_name}:onebot.accessToken", ((cfg.get("onebot") or {}).get("accessToken") if isinstance(cfg.get("onebot"), dict) else "")),
                (f"{cfg_name}:onebot.selfId", ((cfg.get("onebot") or {}).get("selfId") if isinstance(cfg.get("onebot"), dict) else "")),
                (f"{cfg_name}:groupId", cfg.get("groupId")),
                (f"{cfg_name}:ownerUserId", cfg.get("ownerUserId")),
                (f"{cfg_name}:deepseekApiKey", cfg.get("deepseekApiKey")),
                (f"{cfg_name}:clientSecret", cfg.get("clientSecret")),
                (f"{cfg_name}:appId", cfg.get("appId")),
                (f"{cfg_name}:sisterOpenid", cfg.get("sisterOpenid")),
                (f"{cfg_name}:brotherUserId", cfg.get("brotherUserId")),
                (f"{cfg_name}:playwrightMcpToken", cfg.get("playwrightMcpToken")),
                (f"{cfg_name}:cloudbaseEnv", cfg.get("cloudbaseEnv")),
                (f"{cfg_name}:cloudbaseDomain", cfg.get("cloudbaseDomain")),
            ]
        )
        for list_k in ("testGroupIds", "dailyGroupIds", "extraGroupIds"):
            arr = cfg.get(list_k)
            if isinstance(arr, list):
                for idx_g, gval in enumerate(arr):
                    candidates.append((f"{cfg_name}:{list_k}[{idx_g}]", gval))
        mcp_srvs = (cfg.get("mcp") or {}).get("servers") if isinstance(cfg.get("mcp"), dict) else []
        if isinstance(mcp_srvs, list):
            for idx_s, srv in enumerate(mcp_srvs):
                if isinstance(srv, dict):
                    if isinstance(srv.get("headers"), dict):
                        for hk, hv in srv["headers"].items():
                            candidates.append((f"{cfg_name}:mcp[{idx_s}].headers.{hk}", hv))
                    if isinstance(srv.get("env"), dict):
                        for ek, ev in srv["env"].items():
                            candidates.append((f"{cfg_name}:mcp[{idx_s}].env.{ek}", ev))
    ps_cfg = _read_json_safe(ROOT / "logs" / "panel-settings.json")
    candidates.append(("panel-settings:offlineWebhookUrl", ps_cfg.get("offlineWebhookUrl")))
    wcfg = _read_json_safe(ROOT / "runtime" / "napcat" / "napcat" / "config" / "webui.json")
    candidates.extend(
        [
            ("napcat.autoLoginAccount", wcfg.get("autoLoginAccount")),
            ("napcat.webui.token", wcfg.get("token")),
        ]
    )

    seen: set[str] = set()
    for label, raw in candidates:
        val = str(raw or "").strip()
        if len(val) < 6 or val.startswith("YOUR_") or val in seen:
            continue
        seen.add(val)
        found.append((label, val))
    return found


def _should_skip_common(rel_parts: tuple[str, ...]) -> bool:
    if rel_parts and rel_parts[0].lower() in ("dist", ".venv", ".git", ".pytest_cache"):
        return True
    for part in rel_parts:
        low = part.lower()
        if low in ("__pycache__", ".pytest_cache", ".git", ".venv"):
            return True
        if low.endswith((".pyc", ".pyo", ".tmp")):
            return True
    return False


def _collect_release_files() -> list[tuple[Path, str]]:
    """收集 (本地路径, zip 内部相对路径) 列表，保证严格脱敏。"""
    items: list[tuple[Path, str]] = []

    # 1. 根目录文件
    for fname in (
        "启动设置面板.bat",
        "安装开机后台自启.bat",
        "取消开机后台自启.bat",
        "README.md",
        "LICENSE",
        "requirements.txt",
    ):
        p = ROOT / fname
        if p.exists():
            items.append((p, fname))

    # 2. scripts/（排除敏感配置与打包脚本）
    scripts_dir = ROOT / "scripts"
    for p in sorted(scripts_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if _should_skip_common(rel.parts):
            continue
        if p.name in ("qq-channel.config.json", "bot.config.json", "build_release.py", "lens_helper.py", "google_lens.py"):
            continue
        items.append((p, rel.as_posix()))

    # 3. web/、persona/、表情包/（web/avatar-sora.jpg 已统一复用 persona/avatar-sora.jpg，避免重复打包）
    for folder in ("web", "persona", "表情包"):
        base = ROOT / folder
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT)
            if _should_skip_common(rel.parts):
                continue
            if rel.as_posix().lower() == "web/avatar-sora.jpg" and (ROOT / "persona" / "avatar-sora.jpg").exists():
                continue
            items.append((p, rel.as_posix()))

    # 4. runtime/python/（官方 Windows 嵌入式 Python + 最小运行依赖）
    py_dir = ROOT / "runtime" / "python"
    if not (py_dir / "python.exe").exists():
        raise FileNotFoundError(f"缺少嵌入式 Python 运行时：{py_dir / 'python.exe'}")
    for p in sorted(py_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if _should_skip_common(rel.parts):
            continue
        items.append((p, rel.as_posix()))

    # 5. runtime/napcat/（独立版 NapCatQQ，严格剔除个人账号配置、登录缓存与日志）
    nc_dir = ROOT / "runtime" / "napcat"
    if not (nc_dir / "node.exe").exists() or not (nc_dir / "index.js").exists():
        raise FileNotFoundError(f"缺少内置 NapCat 运行时：{nc_dir}")
    for p in sorted(nc_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ROOT)
        if _should_skip_common(rel.parts):
            continue
        sub = p.relative_to(nc_dir)
        sub_parts = sub.parts
        low_name = p.name.lower()
        # 剔除任意运行态数据库与日志，以及未使用的 QQNT 注入器与非 Win64 原生二进制（立省 ~90MB 未压缩体积）
        if low_name.endswith((".db", ".db-wal", ".db-shm", ".log")):
            continue
        if len(sub_parts) == 1 and sub_parts[0].lower() in NAPCAT_EXCLUDED_ROOT_FILES:
            continue
        if len(sub_parts) >= 2 and sub_parts[0].lower() == "napcat":
            sub2 = sub_parts[1].lower()
            if sub2 in ("cache", "logs", "temp", "work"):
                continue
            if len(sub_parts) == 2 and low_name in NAPCAT_UNUSED_INJECTOR_FILES:
                continue
            if sub2 == "native" and NAPCAT_NON_WIN64_RE.search(sub.as_posix()):
                continue
            if sub2 == "config" and len(sub_parts) >= 3:
                cname = sub_parts[2]
                if cname.lower() == "webui.json" or NAPCAT_ACCOUNT_CFG_RE.match(cname):
                    continue
        items.append((p, rel.as_posix()))

    return items


def _clean_onebot11_json() -> str:
    """生成干净无 Token 的默认 OneBot 11 配置。"""
    clean_cfg = {
        "network": {
            "httpServers": [
                {
                    "name": "sora-http",
                    "enable": True,
                    "host": "127.0.0.1",
                    "port": 3000,
                    "enableCors": False,
                    "enableWebsocket": True,
                    "messagePostFormat": "array",
                    "token": "",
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
                    "port": 3001,
                    "messagePostFormat": "array",
                    "reportSelfMessage": False,
                    "token": "",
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
    return json.dumps(clean_cfg, ensure_ascii=False, indent=2) + "\n"


def _audit_zip(zip_path: Path, secrets: list[tuple[str, str]]) -> dict[str, Any]:
    required = [
        f"{TOP_DIR}/启动设置面板.bat",
        f"{TOP_DIR}/安装开机后台自启.bat",
        f"{TOP_DIR}/取消开机后台自启.bat",
        f"{TOP_DIR}/部署与使用说明.txt",
        f"{TOP_DIR}/runtime/python/python.exe",
        f"{TOP_DIR}/runtime/python/pythonw.exe",
        f"{TOP_DIR}/runtime/napcat/node.exe",
        f"{TOP_DIR}/runtime/napcat/index.js",
        f"{TOP_DIR}/runtime/napcat/vcruntime140.dll",
        f"{TOP_DIR}/runtime/napcat/vcruntime140_1.dll",
        f"{TOP_DIR}/runtime/napcat/msvcp140.dll",
        f"{TOP_DIR}/runtime/napcat/napcat/napcat.mjs",
        f"{TOP_DIR}/runtime/napcat/napcat/node_modules/content-type/dist/index.js",
        f"{TOP_DIR}/runtime/napcat/napcat/node_modules/path-to-regexp/dist/index.js",
        f"{TOP_DIR}/runtime/napcat/napcat/config/onebot11.json",
        f"{TOP_DIR}/scripts/web_panel.py",
        f"{TOP_DIR}/scripts/qq-sticker-bot.py",
        f"{TOP_DIR}/scripts/qq-channel.config.example.json",
        f"{TOP_DIR}/web/index.html",
        f"{TOP_DIR}/persona/persona.txt",
        f"{TOP_DIR}/表情包/sora-happy.jpg",
    ]
    forbidden_substrings = [
        "qq-channel.config.json",
        "bot.config.json",
        "webui.json",
        "guild1.db",
        "memory.db",
        "muse.db",
        "token-usage.jsonl",
        "admin-audit.jsonl",
        "lens_helper.py",
        "google_lens.py",
        "__pycache__",
        ".venv/",
    ]
    text_exts = {".py", ".json", ".js", ".mjs", ".html", ".css", ".bat", ".ps1", ".vbs", ".txt", ".md", ".yml", ".yaml", ".ini", "._pth"}

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        missing = [r for r in required if r not in names]
        if missing:
            raise RuntimeError(f"部署包缺少关键文件：{missing}")

        bad_files: list[str] = []
        for n in names:
            low = n.lower()
            if any(f in low for f in forbidden_substrings):
                bad_files.append(n)
            if NAPCAT_ACCOUNT_CFG_RE.match(Path(n).name):
                bad_files.append(n)
            if low.startswith(f"{TOP_DIR.lower()}/logs/") and not low.endswith("/"):
                bad_files.append(n)
        if bad_files:
            raise RuntimeError(f"部署包意外包含敏感或缓存文件：{bad_files}")

        # 强制校验所有 .bat 文件均为 Windows CRLF (\r\n)，杜绝 cmd.exe 在 UTF-8 + LF 下吞字符崩溃
        bad_bats: list[str] = []
        for n in names:
            if n.lower().endswith(".bat"):
                raw = zf.read(n)
                crlf = raw.count(b"\r\n")
                bare_lf = raw.count(b"\n") - crlf
                if bare_lf > 0 or crlf == 0 or raw.startswith(b"\xef\xbb\xbf"):
                    bad_bats.append(f"{n}(crlf={crlf},bare_lf={bare_lf},bom={raw.startswith(b'\\xef\\xbb\\xbf')})")
        if bad_bats:
            raise RuntimeError(f"批处理文件行尾/编码不合规：{bad_bats}")

        # 强制校验所有核心 JSON 文件（人设、配置示例、NapCat 协议配置、标签库等）均可合法解析
        bad_jsons: list[str] = []
        for n in names:
            if n.lower().endswith(".json") and "node_modules/" not in n.lower():
                try:
                    json.loads(zf.read(n).decode("utf-8-sig"))
                except Exception as exc:
                    bad_jsons.append(f"{n}: {exc}")
        if bad_jsons:
            raise RuntimeError(f"部署包包含语法错误的 JSON 文件：{bad_jsons}")

        leaks: list[str] = []
        if secrets:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > 2 * 1024 * 1024:
                    continue
                suf = Path(info.filename).suffix.lower()
                if suf not in text_exts:
                    continue
                txt = zf.read(info.filename).decode("utf-8", errors="ignore")
                for label, sec in secrets:
                    if sec in txt:
                        leaks.append(f"{info.filename} 命中 {label}")
        if leaks:
            raise RuntimeError(f"隐私脱敏扫描失败！发现泄露：{leaks}")

        return {"fileCount": len(names), "checkedSecrets": len(secrets)}


def build(output_path: Path | None = None) -> Path:
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d")
    zip_path = output_path or (DIST_DIR / f"KasuganoSora-QQBot-Win64-Portable-v{stamp}.zip")
    tmp_zip = zip_path.with_suffix(".zip.tmp")

    items = _collect_release_files()
    secrets = _collect_local_secrets()
    print(f"[build] 准备打包 {len(items)} 个文件 -> {zip_path.name}", flush=True)

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    emb_py = ROOT / "runtime" / "python" / "python.exe"
    if emb_py.exists():
        try:
            res_v = subprocess.run(
                [str(emb_py), "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res_v.returncode == 0 and res_v.stdout.strip():
                py_ver = res_v.stdout.strip()
        except Exception:
            pass
    build_info = {
        "product": "KasuganoSora-QQBot",
        "edition": "Win64-Portable-Sanitized",
        "builtAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "embeddedPython": py_ver,
        "napcatBundled": True,
        "sanitized": True,
    }

    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        # 显式创建空运行目录
        for empty_dir in (
            f"{TOP_DIR}/logs/",
            f"{TOP_DIR}/runtime/napcat/napcat/cache/",
            f"{TOP_DIR}/runtime/napcat/napcat/logs/",
        ):
            zf.writestr(empty_dir, "")

        # 写入部署说明与构建清单（部署说明带 UTF-8 BOM + CRLF 兼容所有 Windows 记事本）
        guide_crlf = DEPLOY_GUIDE_TEXT.replace("\r\n", "\n").replace("\n", "\r\n")
        zf.writestr(f"{TOP_DIR}/部署与使用说明.txt", ("\ufeff" + guide_crlf).encode("utf-8"))
        zf.writestr(f"{TOP_DIR}/BUILD_INFO.json", json.dumps(build_info, ensure_ascii=False, indent=2) + "\n")

        for src, rel in items:
            arcname = f"{TOP_DIR}/{rel}"
            if rel.lower() == "runtime/napcat/napcat/config/onebot11.json":
                zf.writestr(arcname, _clean_onebot11_json().encode("utf-8"))
                continue
            if rel.lower().endswith(".bat"):
                raw_txt = src.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
                zf.writestr(arcname, raw_txt.encode("utf-8"))
                continue
            zf.write(src, arcname)

    tmp_zip.replace(zip_path)

    audit = _audit_zip(zip_path, secrets)
    h = hashlib.sha256()
    with zip_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest()
    sha_path = zip_path.with_suffix(".zip.sha256")
    sha_path.write_text(f"{digest}  {zip_path.name}\n", encoding="utf-8")

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[build] 打包完成：{zip_path} ({size_mb:.2f} MB)", flush=True)
    print(f"[build] 文件总数：{audit['fileCount']} | 隐私项核查：{audit['checkedSecrets']} 项全部 0 泄露", flush=True)
    print(f"[build] SHA256：{digest}", flush=True)
    return zip_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建春日野穹 QQ 群机器人 Windows 绿色便携部署包")
    parser.add_argument("-o", "--output", default=None, help="自定义输出 zip 路径")
    args = parser.parse_args(argv)
    out = Path(args.output) if args.output else None
    build(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
