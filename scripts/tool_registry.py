"""原生 LLM Function Calling 工具注册表、权限硬隔离与群管操作审计日志。"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import requests

import bot_config
import group_admin
import knowledge_base
import luna_kb
import office_studio
import reminders
import scheduled_tasks
import agent_run
import luna_bili
import storage_utils
import tools
import web_research
from adapters.base import BotAdapter, MessageEvent, NotSupportedError

ROOT = Path(__file__).resolve().parent.parent
AUDIT_PATH = ROOT / "logs" / "admin-audit.jsonl"
RECENT_FILES_PATH = ROOT / "logs" / "recent-files.json"
AUDIT_MAX_BYTES = 2 * 1024 * 1024
AUDIT_KEEP_LINES = 4000
_AUDIT_LOCK = threading.Lock()
_AUDIT_WRITES = 0
_FILES_LOCK = threading.Lock()

ADMIN_ONLY_TOOLS = {
    "get_join_approval_rules",
    "update_join_approval_rules",
    "list_pending_join_requests",
    "decide_join_request",
    "moderate_member",
    "batch_cleanup_members",
    "manage_scheduled_tasks",
    "manage_bili_push",
}


def _shrink_audit() -> None:
    try:
        if not AUDIT_PATH.exists() or AUDIT_PATH.stat().st_size <= AUDIT_MAX_BYTES:
            return
        lines = AUDIT_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
        keep = lines[-AUDIT_KEEP_LINES:] if len(lines) > AUDIT_KEEP_LINES else lines[-(len(lines) // 2 or 1) :]
        tmp = AUDIT_PATH.with_name(f"{AUDIT_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text("\n".join(keep) + "\n", encoding="utf-8")
        tmp.replace(AUDIT_PATH)
    except Exception:
        pass


def record_audit(
    group_id: str,
    operator: str,
    action: str,
    detail: str,
    *,
    ok: bool = True,
) -> None:
    global _AUDIT_WRITES
    entry = {
        "ts": int(time.time()),
        "group": str(group_id or ""),
        "operator": str(operator or "")[:40],
        "action": str(action or "")[:40],
        "detail": str(detail or "")[:240],
        "ok": bool(ok),
    }
    with _AUDIT_LOCK:
        try:
            AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
            with AUDIT_PATH.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            _AUDIT_WRITES += 1
            if _AUDIT_WRITES % 50 == 0:
                _shrink_audit()
        except Exception:
            pass


def recent_audit(limit: int = 40) -> list[dict[str, Any]]:
    read_cap = max(32768, min(1024 * 1024, int(limit) * 1024))
    return storage_utils.tail_jsonl(AUDIT_PATH, limit=limit, max_read_bytes=read_cap)


def record_recent_group_file(group_id: str, info: dict[str, Any]) -> None:
    gid = str(group_id or "").strip()
    if not gid or not isinstance(info, dict):
        return
    name = str(info.get("name") or info.get("file_name") or "").strip()
    fid = str(info.get("file_id") or info.get("id") or "").strip()
    url = str(info.get("url") or "").strip()
    if not (name or fid or url):
        return
    entry = {
        "name": name,
        "file_id": fid,
        "url": url,
        "busid": int(info.get("busid") or 0),
        "size": int(info.get("size") or 0),
        "ts": int(time.time()),
    }
    with _FILES_LOCK:
        data: dict[str, list[dict[str, Any]]] = {}
        if RECENT_FILES_PATH.exists():
            try:
                raw = json.loads(RECENT_FILES_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    data = raw
            except Exception:
                data = {}
        arr = [x for x in (data.get(gid) or []) if isinstance(x, dict) and (x.get("file_id") != fid or not fid)]
        arr.insert(0, entry)
        data[gid] = arr[:12]
        try:
            RECENT_FILES_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = RECENT_FILES_PATH.with_name(f"{RECENT_FILES_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(RECENT_FILES_PATH)
        except Exception:
            pass


def _recent_group_files(group_id: str) -> list[dict[str, Any]]:
    gid = str(group_id or "").strip()
    if not gid or not RECENT_FILES_PATH.exists():
        return []
    with _FILES_LOCK:
        try:
            raw = json.loads(RECENT_FILES_PATH.read_text(encoding="utf-8-sig"))
            arr = raw.get(gid) if isinstance(raw, dict) else []
            return [x for x in arr if isinstance(x, dict)] if isinstance(arr, list) else []
        except Exception:
            return []


def _safe_group_subdir(base_dir: Path, group_id: str) -> Path:
    gid = re.sub(r"[^0-9A-Za-z._-]+", "_", str(group_id or "").strip()).strip("_")[:60]
    return (base_dir / gid) if gid else base_dir


def _decode_file_uri(uri: str) -> Path:
    raw = str(uri or "").strip()
    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        fpath = urllib.parse.unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:", fpath):
            fpath = fpath[1:]
        return Path(fpath)
    return Path(urllib.parse.unquote(raw))


def _resolve_and_download_group_file(
    adapter: BotAdapter | None,
    event: MessageEvent | None,
    group_id: str,
    filename_hint: str = "",
) -> tuple[Path | None, str]:
    hint = str(filename_hint or "").strip().lower()
    grp_gen_dir = _safe_group_subdir(office_studio.GENERATED_DIR, group_id)
    grp_file_dir = _safe_group_subdir(office_studio.FILES_DIR, group_id)

    # 0. 仅搜索本群隔离目录中的本地文件，严禁跨群读取其他群的缓存或生成文件
    if hint:
        search_dirs = [grp_gen_dir, grp_file_dir]
        if not group_id:
            search_dirs = [office_studio.GENERATED_DIR, office_studio.FILES_DIR]
        for local_dir in search_dirs:
            if local_dir.exists():
                for p in sorted(local_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                    if p.is_file() and hint in p.name.lower():
                        return p, ""

    candidates: list[dict[str, Any]] = []
    if event:
        if isinstance(event.file_info, dict) and event.file_info:
            candidates.append(event.file_info)
        if isinstance(event.reply_file_info, dict) and event.reply_file_info:
            candidates.append(event.reply_file_info)
    candidates.extend(_recent_group_files(group_id))
    if adapter is not None and group_id:
        try:
            candidates.extend(adapter.get_group_files(group_id))
        except Exception:
            pass

    if not candidates:
        return None, "本群最近没有可读取的群文件，请先上传文件到群里，或引用该文件消息再叫我分析哦。"

    picked: dict[str, Any] | None = None
    if hint:
        for c in candidates:
            if hint in str(c.get("name") or "").lower():
                picked = c
                break
        if picked is None:
            names = [str(c.get("name") or "") for c in candidates if c.get("name")][:6]
            avail = "、".join(names) if names else "无"
            return None, f"本群近期文件里没找到包含「{filename_hint}」的文件（最近可见：{avail}）。"
    else:
        picked = candidates[0]

    fname = str(picked.get("name") or "group_file.bin").strip()
    fsize = int(picked.get("size") or 0)
    if fsize > 25 * 1024 * 1024:
        return None, f"文件「{fname}」超过 25MB 大小限制，无法自动下载分析。"

    url = str(picked.get("url") or "").strip()
    fid = str(picked.get("file_id") or "").strip()
    busid = int(picked.get("busid") or 0)

    # 本地路径仅允许位于安全沙箱目录内（logs/files、logs/generated、runtime/napcat 缓存与临时目录），严禁读取配置或系统文件
    def _safe_local_file(cand: Path) -> Path | None:
        try:
            rp = cand.resolve()
        except Exception:
            return None
        if not rp.exists() or not rp.is_file():
            return None
        allowed_roots = [
            office_studio.FILES_DIR.resolve(),
            office_studio.GENERATED_DIR.resolve(),
            (ROOT / "runtime" / "napcat" / "napcat" / "cache").resolve(),
            (ROOT / "runtime" / "napcat" / "napcat" / "temp").resolve(),
        ]
        for ar in allowed_roots:
            try:
                rp.relative_to(ar)
                return rp
            except ValueError:
                continue
        return None

    from_adapter = False
    if not url and adapter is not None and fid and group_id:
        try:
            url = adapter.get_group_file_url(group_id, fid, busid=busid)
            from_adapter = True
        except Exception as exc:
            return None, f"获取群文件「{fname}」下载链接失败：{exc}"

    if url.startswith("base64://"):
        try:
            dl_bytes = base64.b64decode(url[len("base64://") :])
            if len(dl_bytes) > 25 * 1024 * 1024:
                return None, f"文件「{fname}」超过 25MB 大小限制。"
            grp_file_dir.mkdir(parents=True, exist_ok=True)
            safe_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(fname).name).strip(" .") or "group_file.bin"
            dest = grp_file_dir / f"{int(time.time())}_{safe_base}"
            dest.write_bytes(dl_bytes)
            return dest, ""
        except Exception as exc:
            return None, f"解码群文件「{fname}」失败：{exc}"

    if url.lower().startswith("file://"):
        lp = _safe_local_file(_decode_file_uri(url))
        if lp is not None:
            return lp, ""
        return None, "出于安全限制，不允许读取项目沙箱目录之外的本地文件。"
    if url and not url.startswith(("http://", "https://")):
        lp = _safe_local_file(Path(url))
        if lp is not None:
            return lp, ""
        return None, "出于安全限制，不允许读取项目沙箱目录之外的本地文件。"

    if not url or not url.startswith(("http://", "https://")):
        return None, f"暂时拿不到群文件「{fname}」的下载地址（请确认 NapCat 已在线且有群文件读取权限）。"

    # 若下载地址直接来自可信 OneBot 适配器且指向本机配置好的 NapCat 服务，允许安全流式拉取；其余一律走公网 SSRF 校验
    trusted_local_napcat = False
    if from_adapter:
        ob_http = bot_config.get_onebot_config().get("httpUrl") or ""
        ob_host = (urllib.parse.urlparse(ob_http).hostname or "").lower()
        u_host = (urllib.parse.urlparse(url).hostname or "").lower()
        if u_host and u_host in {h for h in (ob_host, "127.0.0.1", "localhost") if h}:
            trusted_local_napcat = True

    if trusted_local_napcat:
        try:
            with requests.get(url, headers=web_research.BROWSER_HEADERS, timeout=25, stream=True) as resp:
                dl_status = resp.status_code
                if dl_status >= 400:
                    return None, f"下载群文件「{fname}」失败（HTTP {dl_status}）。"
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > 25 * 1024 * 1024:
                        return None, f"文件「{fname}」超过 25MB 大小限制。"
                    chunks.append(chunk)
                dl_bytes = b"".join(chunks)
        except Exception as exc:
            return None, f"下载群文件「{fname}」失败：{exc}"
    else:
        _, dl_status, _, dl_bytes, dl_err = web_research._safe_http_get(
            url,
            headers=web_research.BROWSER_HEADERS,
            timeout=25,
            max_bytes=25 * 1024 * 1024,
            fail_on_truncate=True,
        )
        if dl_err:
            return None, f"下载群文件「{fname}」被拦截或失败：{dl_err}"
        if dl_status >= 400:
            return None, f"下载群文件「{fname}」失败（HTTP {dl_status}）。"
    try:
        grp_file_dir.mkdir(parents=True, exist_ok=True)
        safe_base = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", Path(fname).name).strip(" .") or "group_file.bin"
        dest = grp_file_dir / f"{int(time.time())}_{safe_base}"
        dest.write_bytes(dl_bytes)
        return dest, ""
    except Exception as exc:
        return None, f"保存群文件「{fname}」失败：{exc}"


def build_tool_schemas(
    *,
    is_authorized: bool,
    has_group_api: bool = True,
    include_muse: bool = True,
    include_mcp: bool = True,
) -> list[dict[str, Any]]:
    """按说话人权限动态生成 OpenAI tools 定义（普通群友完全看不到群管写操作工具）。"""
    schemas: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "get_weather_forecast",
                "description": "查询指定城市今天、明天、后天或大后天的实时天气与预报（含气温、降水概率、风速），用于回答天气及钓鱼/出行/穿衣等所有依赖天气的问题。切勿凭空猜测温度。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "city": {"type": "string", "description": "中文城市名，如 成都、南充、北京"},
                        "day_offset": {
                            "type": "integer",
                            "description": "0=今天实时，1=明天，2=后天，3=大后天",
                            "default": 0,
                        },
                    },
                    "required": ["city"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_current_time",
                "description": "获取当前准确的年月日、星期和时间。",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "calculate_math",
                "description": "精确计算四则运算、乘方、括号等数学表达式。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "expression": {"type": "string", "description": "数学算式，如 (3+5)*2"}
                    },
                    "required": ["expression"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "fetch_webpage",
                "description": "打开并读取指定 http(s) 网页的真实正文内容（自动兼容静态页面、JSON 以及网易大神图鉴等前端动态 SPA 页面；B 站视频链接也会自动解析简介与热评）。用户发送或引用任何网址时必须优先调用！",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "完整的 http:// 或 https:// 网页链接"}
                    },
                    "required": ["url"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": "实时联网搜索中文网页资料、B站近7-14天官方/高播实测动态、游戏式神技能攻略与新闻事实（自动按真实发布日期重排并过滤陈年旧文）。查最新资讯/新角色/新版本时务必设置 freshness='week' 或 'month'！",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "精确的中文搜索关键词，如「阴阳师 新式神 前瞻」或「石长姬 技能 御魂 测评」"},
                        "freshness": {
                            "type": "string",
                            "enum": ["auto", "week", "month", "any"],
                            "description": "时效范围：查最新/刚官宣/近期动态用 week 或 month；查经典常驻攻略用 any 或 auto",
                        },
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "analyze_video",
                "description": "深度分析网上视频内容（支持 B 站 BV/av/b23.tv/链接及常见视频页），真实读取视频标题、UP主、播放数据、完整简介、分P目录、公开 CC 字幕、UP主置顶评论、高赞课代表总结与弹幕。绝不可只看标题脑补！",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url_or_id": {"type": "string", "description": "视频链接或 B 站 BV 号（如 https://www.bilibili.com/video/BV1... 或 BV1...）"}
                    },
                    "required": ["url_or_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "analyze_group_file",
                "description": "读取并深度分析群里上传或引用的文档与表格文件（支持 Excel .xlsx/.csv、Word .docx、PDF .pdf、PPT .pptx、TXT/MD/JSON），自动计算数值列统计（合计/均值/最大最小）并提取核心内容。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename_hint": {
                            "type": "string",
                            "description": "可选：指定文件名关键词；留空则自动读取本消息附带、引用或群里最新上传的文件",
                        }
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "create_excel_table",
                "description": "制作并生成排版精美的 Excel 表格文件（.xlsx，带样式表头、自适应列宽、斑马纹、冻结首行与可选原生 SUM 汇总公式），生成后会自动上传发送到群里！",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "输出文件名，如「石长姬配队表.xlsx」"},
                        "title": {"type": "string", "description": "表格顶部大标题（可选）"},
                        "headers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "单表模式：列名列表",
                        },
                        "rows": {
                            "type": "array",
                            "items": {"type": "array", "items": {}},
                            "description": "单表模式：二维数据行列表（支持文字或数字）",
                        },
                        "sheets": {
                            "type": "array",
                            "description": "多工作表模式（可选）：每项含 name, title, headers, rows, add_summary",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "title": {"type": "string"},
                                    "headers": {"type": "array", "items": {"type": "string"}},
                                    "rows": {"type": "array", "items": {"type": "array", "items": {}}},
                                    "add_summary": {"type": "boolean"},
                                },
                            },
                        },
                        "add_summary": {"type": "boolean", "description": "是否为数值列自动追加原生 Excel SUM 合计行"},
                    },
                    "required": ["filename"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "create_ppt_presentation",
                "description": "制作并生成 16:9 现代排版的高质量 PowerPoint 演示文稿（.pptx，含封面、要点/双栏/指标卡/表格内容页与结尾页），生成后会自动上传发送到群里！",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string", "description": "输出文件名，如「石长姬攻略汇报.pptx」"},
                        "title": {"type": "string", "description": "PPT 封面主标题"},
                        "subtitle": {"type": "string", "description": "PPT 封面副标题"},
                        "theme": {
                            "type": "string",
                            "enum": ["sora_sky", "business_blue", "dark_tech", "warm_cream"],
                            "description": "配色主题：sora_sky(清新蓝白)/business_blue(商务深蓝)/dark_tech(暗黑科技)/warm_cream(暖米色)",
                        },
                        "ending_text": {"type": "string", "description": "结尾页主文字，默认「感谢观看」"},
                        "slides": {
                            "type": "array",
                            "description": "内容幻灯片列表（不含封面与结尾页，自动生成封面与结尾）",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "subtitle": {"type": "string"},
                                    "layout": {"type": "string", "enum": ["bullets", "two_column", "table", "metrics"]},
                                    "bullets": {"type": "array", "items": {"type": "string"}},
                                    "left_title": {"type": "string"},
                                    "right_title": {"type": "string"},
                                    "right_bullets": {"type": "array", "items": {"type": "string"}},
                                    "metrics": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {
                                                "label": {"type": "string"},
                                                "value": {"type": "string"},
                                                "note": {"type": "string"},
                                            },
                                        },
                                    },
                                    "table_headers": {"type": "array", "items": {"type": "string"}},
                                    "table_rows": {"type": "array", "items": {"type": "array", "items": {}}},
                                    "notes": {"type": "string"},
                                },
                                "required": ["title"],
                            },
                        },
                    },
                    "required": ["filename", "title", "slides"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_bilibili",
                "description": "仅当用户明确要求搜 B 站视频列表或找某 UP 主视频时使用。严禁用它代替 fetch_webpage 读网页或代替 web_search 查文字资料；若需分析某 B 站视频内容请调 analyze_video。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "keyword": {"type": "string", "description": "B 站搜索关键词"}
                    },
                    "required": ["keyword"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "manage_personal_reminders",
                "description": "查看本会话本人未执行的一次性提醒，或按明确编号取消。取消时只使用用户指定的R编号。",
                "parameters": {"type": "object", "required": ["action"], "properties": {
                    "action": {"type": "string", "enum": ["list", "cancel"]},
                    "reminder_id": {"type": "string", "description": "取消时填写，如 R1234ABCD"}
                }},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "create_reminder",
                "description": "为当前说话人创建一个一次性定时提醒（例如明天下午三点提醒交表、10分钟后提醒喝水）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "request_text": {
                            "type": "string",
                            "description": "包含时间与提醒内容的完整中文短句，如「明天下午三点提醒我交表」",
                        }
                    },
                    "required": ["request_text"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_group_knowledge",
                "description": "检索本群可编辑知识库与《阴阳师》萌新开荒指南 FAQ（群规、新手必练式神、御魂副本/魂土/魂王、勾玉蓝票规划、日常清单、阴阳师术语黑话等）。遇到阴阳师攻略或群规问题时优先调用。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "检索问题或关键词，如 御魂怎么刷、新手练什么式神、群规、黑话出头",
                        }
                    },
                    "required": ["query"],
                },
            },
        },
    ]

    if has_group_api:
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": "query_group_levels",
                    "description": "查询本 QQ 群的真实成员等级分布、某等级人数/名单、长期未发言(潜水)人数或某位成员的群聊等级。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "mode": {
                                "type": "string",
                                "enum": ["overview", "exact", "le", "ge", "inactive", "member"],
                                "description": "overview=全群等级分布总览；exact=等于某LV；le=某LV及以下；ge=某LV及以上；inactive=超过N天未发言；member=查单人等级",
                            },
                            "level": {"type": "integer", "description": "群聊等级 LV 数值（如 0、1、10）"},
                            "days": {"type": "integer", "description": "未发言天数阈值（inactive 模式，默认 30）"},
                            "target_qq": {"type": "string", "description": "目标成员 QQ 号（member 模式）"},
                        },
                        "required": ["mode"],
                    },
                },
            }
        )

    if is_authorized and has_group_api:
        schemas.extend(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "get_join_approval_rules",
                        "description": "查看本群当前生效的加群审批规则（QQ账号等级门槛、自动通过关键词等）。",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "update_join_approval_rules",
                        "description": "修改本群的入群自动审批规则（例如设置低于45级QQ号自动拒绝、开启或关闭关键词自动通过）。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "min_qq_level": {
                                    "type": "integer",
                                    "description": "最低入群 QQ 账号等级（0 表示取消等级限制，例如 45 表示低于45级自动拒绝）",
                                },
                                "auto_approve": {
                                    "type": "boolean",
                                    "description": "是否开启自动同意入群",
                                },
                                "keywords": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "自动同意所需的验证信息关键词列表（空数组表示不限关键词）",
                                },
                            },
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "list_pending_join_requests",
                        "description": "查看本群当前所有未处理的入群申请（包含申请人昵称、QQ号、QQ等级与验证信息）。",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "decide_join_request",
                        "description": "真正执行同意或拒绝待处理的加群申请。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "approve": {"type": "boolean", "description": "true=同意进群，false=拒绝进群"},
                                "target_qq": {"type": "string", "description": "指定申请人 QQ 号；留空则处理全部待审批申请"},
                                "reason": {"type": "string", "description": "拒绝理由（仅拒绝时可选）"},
                            },
                            "required": ["approve"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "moderate_member",
                        "description": "执行真实群管操作：单人禁言、解除禁言、移出群聊、修改群名片、开启/关闭全员禁言（自动保护群主/管理员/机器人）。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": ["mute", "unmute", "kick", "set_card", "whole_ban_on", "whole_ban_off"],
                                },
                                "target_qq": {"type": "string", "description": "目标成员 QQ 号"},
                                "minutes": {"type": "integer", "description": "禁言分钟数（默认 10）"},
                                "card": {"type": "string", "description": "新的群名片（set_card 模式）"},
                            },
                            "required": ["action"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "batch_cleanup_members",
                        "description": "按群聊等级或未发言天数批量清理成员；必须先调用 mode=preview 给哥哥看名单，确认后再调用 mode=confirm 执行。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "mode": {"type": "string", "enum": ["preview", "confirm", "cancel"]},
                                "exact_level": {"type": "integer", "description": "精确匹配某群聊等级（如 0）"},
                                "max_level": {"type": "integer", "description": "匹配某群聊等级及以下（如 1）"},
                                "min_days": {"type": "integer", "description": "至少多少天未发言（如 30）"},
                            },
                            "required": ["mode"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "manage_bili_push",
                        "description": "本群B站自动视频分享。get查看，preview按本群规则预览下条视频且不改设置，set替换关键词，stop停止。设置时仅提供标题必须同时含有的关键词，用空格分隔。仅按当前用户明确指令修改，单次搜视频用search_bilibili。",
                        "parameters": {"type": "object", "required": ["action"], "properties": {
                            "action": {"type": "string", "enum": ["get", "preview", "set", "stop"]},
                            "topic": {"type": "string", "description": "set必填，如 阴阳师 攻略。最新指按发布时间排序，无需写入关键词。"}
                        }},
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "manage_scheduled_tasks",
                        "description": "查看、创建、暂停、恢复、改期或删除本群周期任务。修改已有任务用reschedule，保留未指定字段，禁止重建（如每月15号推送指定文字、每周日自动清理0级号、每天定时汇报等级、定时群公告提醒）。",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": ["list", "create_cleanup", "create_level_report", "create_announce", "pause", "resume", "reschedule", "delete"],
                                },
                                "freq": {"type": "string", "enum": ["weekly", "daily", "monthly"], "description": "周期频率"},
                                "monthday": {"type": "integer", "minimum": 0, "maximum": 31, "description": "monthly 必填，1～31号，0表示月底，缺少日期先询问"},
                                "weekday": {"type": "integer", "description": "0=周一 ... 5=周六, 6=周日"},
                                "hour": {"type": "integer", "description": "小时 0~23，默认 21"},
                                "minute": {"type": "integer", "description": "分钟 0~59，默认 0"},
                                "exact_level": {"type": "integer", "description": "周期清理精确群聊等级（如 0）"},
                                "max_level": {"type": "integer", "description": "周期清理最高群聊等级（如 1）"},
                                "min_days": {"type": "integer", "description": "周期清理最少未发言天数"},
                                "text": {"type": "string", "description": "定时播报内容（create_announce）"},
                                "task_id": {"type": "integer", "description": "修改、暂停、恢复或删除时填写的任务编号"},
                            },
                            "required": ["action"],
                        },
                    },
                },
            ]
        )

    if include_muse:
        if is_authorized:
            schemas.extend(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "submit_background_task",
                            "description": "将耗时多步骤复杂目标（例如跨多源深度调研并制作PPT/Excel报告）提交到 Muse 后台异步执行队列，不阻塞当前群聊，做好后自动发回群里。",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "goal": {"type": "string", "description": "清晰完整的后台任务目标描述"},
                                },
                                "required": ["goal"],
                            },
                        },
                    },
                    {
                        "type": "function",
                        "function": {
                            "name": "create_watch_monitor",
                            "description": "创建一个 Muse 持续盯梢哨兵（长期后台定时巡检某关键词最新动态或某网页变更，只在发现真正新变化时主动在群里通知对方）。",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "target": {"type": "string", "description": "要持续盯梢的搜索关键词或网址 URL"},
                                    "label": {"type": "string", "description": "简短标题备注"},
                                    "interval_min": {"type": "integer", "description": "巡检间隔分钟数（15~1440，默认 120）"},
                                },
                                "required": ["target"],
                            },
                        },
                    },
                ]
            )
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": "remember_user_fact",
                    "description": "将当前说话人明确提及且值得跨天长期记住的个人偏好、习惯、属性或约定写入 Muse 人物档案。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "category": {"type": "string", "enum": ["preference", "fact", "commitment", "note"]},
                            "content": {"type": "string", "description": "10~60 字简洁陈述"},
                        },
                        "required": ["content"],
                    },
                },
            }
        )

    if include_mcp and is_authorized:
        try:
            import mcp_client

            mcp_schemas, _ = mcp_client.build_mcp_tool_schemas()
            schemas.extend(mcp_schemas)
        except Exception:
            pass

    return schemas


_RE_MUSE = re.compile(
    r"(?:后台|异步|深度调研|调研报告|完整报告|盯梢|盯着|持续关注|一直关注|监控|追踪|有新消息通知|有更新告诉|降价通知|出来叫我|上线告诉我|"
    r"记住我|偏好|别忘了我|习惯|我住在|我平时|我最喜欢|mcp|插件|外部工具)",
    re.I,
)


_RE_RESEARCH = re.compile(
    r"(?:https?://|b23\.tv/|BV1[0-9A-Za-z]{9}|查一下|查下|查找|查资料|搜一下|搜索|攻略|教程|培养|怎么养|怎么玩|怎么配|"
    r"技能|御魂|测评|评测|介绍|总结|分析|看看|看这个|看下|结论|对比|推荐|排行|最新|新闻|百科|视频|什么意思|是什么|谁是|怎么回事)",
    re.I,
)
_RE_OFFICE = re.compile(
    r"(?:文件|表格|excel|xlsx|csv|docx|word|pdf|ppt|幻灯片|演示文稿|做表|制表|做个表|做份表|导出|统计表|汇报)",
    re.I,
)
_RE_ADMIN = re.compile(
    r"(?:等级|lv\d*|潜水|不发言|未发言|活跃|群成员|群员|入群|加群|进群|申请|审批|同意|拒绝|驳回|"
    r"禁言|解禁|踢|清理|清人|名片|改名|全员禁言|定时|周期|每周|每天|每个?月|任务)",
    re.I,
)
_RE_UTILITY = re.compile(
    r"(?:天气|气温|温度|下雨|冷不冷|热不热|带伞|钓鱼|户外|几点|时间|日期|星期|周几|算一下|计算|[0-9]\s*[+\-*/×÷^%]\s*[0-9]|提醒|闹钟|b站|哔哩)",
    re.I,
)


def plugin_loader(is_authorized: bool):
    if not is_authorized:
        return None
    config = bot_config.get_mcp_config()
    if not config.get("enabled") or not any(isinstance(s, dict) and s.get("enabled") for s in config.get("servers") or []):
        return None

    def load_plugins():
        import mcp_client
        return mcp_client.build_mcp_tool_schemas()[0]

    return load_plugins


def select_tool_schemas(
    text: str,
    quote: str = "",
    *,
    is_authorized: bool,
    has_group_api: bool = True,
    has_file: bool = False,
    allow_reminder: bool = True,
    is_followup: bool = False,
    has_kb_context: bool = False,
    discover: bool = False,
) -> list[dict[str, Any]]:
    """按对话意图精准按需装配工具子集，避免把 20 个工具全量塞进每次闲聊触发 TPM 限流。"""
    combined = f"{text or ''}\n{quote or ''}".strip()
    if not combined and not has_file:
        return []

    wanted: set[str] = set()
    if has_group_api and is_authorized:
        if agent_run.VIDEO.search(text) or agent_run.CHANGE.search(text):
            wanted.add(agent_run.BILI)
        if agent_run.PERIOD.search(text) or agent_run.CHANGE.search(text):
            wanted.add(agent_run.SCHEDULE)
    if _RE_RESEARCH.search(combined):
        wanted.update({"web_search", "fetch_webpage", "analyze_video", "search_group_knowledge"})
    if has_file or _RE_OFFICE.search(combined):
        wanted.update({"analyze_group_file", "create_excel_table", "create_ppt_presentation"})
        if _RE_RESEARCH.search(combined):
            wanted.update({"web_search", "fetch_webpage", "submit_background_task"})
    if has_group_api and _RE_ADMIN.search(combined):
        wanted.add("query_group_levels")
        if is_authorized:
            wanted.update(ADMIN_ONLY_TOOLS)
    if "提醒" in combined:
        wanted.add("manage_personal_reminders")
    if _RE_UTILITY.search(combined):
        wanted.update({"get_weather_forecast", "get_current_time", "calculate_math", "search_bilibili"})
        if allow_reminder:
            wanted.add("create_reminder")
    if _RE_MUSE.search(combined):
        wanted.update({"submit_background_task", "create_watch_monitor", "remember_user_fact"})
    if is_followup and not wanted:
        wanted.update({"web_search", "fetch_webpage", "analyze_video", "search_group_knowledge", "create_excel_table", "create_ppt_presentation"})
    if not allow_reminder:
        wanted.discard("create_reminder")
    if has_kb_context:
        # 已高置信度预注入群 FAQ 时省略重复检索工具，减少无谓二次往返
        wanted.discard("search_group_knowledge")

    need_mcp = bool(
        is_authorized
        and (wanted or re.search(r"(?:帮我|查一下|查询|执行|调用|工具|mcp|插件)", combined, re.I))
    )
    if discover:
        need_mcp = is_authorized and bool(re.search(r"mcp|插件|外部工具", text, re.I))
    if not wanted and not need_mcp and not discover:
        return []

    all_schemas = build_tool_schemas(
        is_authorized=is_authorized,
        has_group_api=has_group_api,
        include_mcp=need_mcp,
    )
    if need_mcp:
        mcp_names = {
            str((s.get("function") or {}).get("name") or "")
            for s in all_schemas
            if str((s.get("function") or {}).get("name") or "").startswith("mcp__")
        }
        wanted.update(mcp_names)

    selected = [s for s in all_schemas if s["function"]["name"] in wanted]
    if not discover:
        return selected
    available = [s for s in all_schemas if allow_reminder or s["function"]["name"] != "create_reminder"]
    if not selected:
        selected = [s for s in available if s["function"]["name"] in ("get_current_time", "search_group_knowledge")]
    return agent_run.Catalog(selected, available, None if need_mcp else plugin_loader(is_authorized))


def execute_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    adapter: BotAdapter | None,
    event: MessageEvent | None,
    group_id: str,
    user_id: str,
    speaker: str,
    is_authorized: bool,
    is_special: bool,
    owner_id: str,
    side_effects: dict[str, Any],
    allow_reminder: bool = True,
    via_ai: bool = False,
) -> str:
    """带硬权限校验与审计日志的工具执行器。"""
    args = arguments if isinstance(arguments, dict) else {}
    op_label = f"{speaker or user_id}({user_id})"

    def pending_card(plan):
        import muse_approval
        side_effects["approval_code"] = plan["code"]
        return agent_run.ApprovalCard(muse_approval.format_plan_card(plan, is_special=is_special))

    # 硬权限防线：即使模型被诱导调用群管工具，代码层也绝对拦截
    if name in ADMIN_ONLY_TOOLS and not is_authorized:
        record_audit(group_id, op_label, f"deny:{name}", "非特权用户尝试调用群管工具", ok=False)
        return "权限不足：只有哥哥和群主才能执行群管操作。"

    if name == "get_weather_forecast":
        city = tools.clean_city(str(args.get("city") or ""))
        offset = max(0, min(4, int(args.get("day_offset") or 0)))
        res = tools.weather(city, offset == 1, day_offset=offset)
        if city and "没找到" not in res and "没说是哪个城市" not in res:
            side_effects["weather_card_city"] = city
        return res

    if name == "get_current_time":
        return tools.clock("现在几点")

    if name == "calculate_math":
        expr = str(args.get("expression") or "")
        return tools.calc(expr) or f"无法计算表达式：{expr}"

    if name == "fetch_webpage":
        return web_research.fetch_webpage(str(args.get("url") or ""))

    if name == "web_search":
        return web_research.web_search(
            str(args.get("query") or ""),
            freshness=str(args.get("freshness") or "auto"),
        )

    if name == "analyze_video":
        return web_research.analyze_video(str(args.get("url_or_id") or ""))

    if name == "analyze_group_file":
        local_path, err = _resolve_and_download_group_file(
            adapter, event, group_id, str(args.get("filename_hint") or "")
        )
        if err or local_path is None:
            return err or "未找到可分析的群文件。"
        return office_studio.analyze_file(local_path)

    if name == "create_excel_table":
        try:
            out_path, msg = office_studio.create_excel_workbook(
                filename=str(args.get("filename") or "数据表格.xlsx"),
                title=str(args.get("title") or ""),
                headers=args.get("headers"),
                rows=args.get("rows"),
                sheets=args.get("sheets"),
                add_summary=bool(args.get("add_summary", False)),
                out_dir=_safe_group_subdir(office_studio.GENERATED_DIR, group_id),
            )
            if not out_path.is_file() or not out_path.stat().st_size:
                return "生成文件未通过核验，请重新生成。"
            side_effects.setdefault("generated_files", []).append(out_path)
            return f"{msg}（系统会自动将文件上传到群里，请直接告诉对方表格已完成并简述包含的栏目与亮点。）"
        except Exception as exc:
            return f"制作 Excel 表格失败：{exc}"

    if name == "create_ppt_presentation":
        try:
            out_path, msg = office_studio.create_pptx_presentation(
                filename=str(args.get("filename") or "演示文稿.pptx"),
                title=str(args.get("title") or "演示文稿"),
                subtitle=str(args.get("subtitle") or ""),
                slides=args.get("slides") or [],
                theme=str(args.get("theme") or "sora_sky"),
                ending_text=str(args.get("ending_text") or "感谢观看"),
                out_dir=_safe_group_subdir(office_studio.GENERATED_DIR, group_id),
            )
            if not out_path.is_file() or not out_path.stat().st_size:
                return "生成文件未通过核验，请重新生成。"
            side_effects.setdefault("generated_files", []).append(out_path)
            return f"{msg}（系统会自动将 PPT 文件上传到群里，请直接告诉对方 PPT 已做好并列出每页大纲。）"
        except Exception as exc:
            return f"制作 PPT 失败：{exc}"

    if name == "search_bilibili":
        return tools.bili_search(str(args.get("keyword") or ""))

    if name == "manage_personal_reminders":
        return reminders.manage_personal(group_id, user_id, args.get("action"), str(args.get("reminder_id") or ""))

    if name == "create_reminder":
        if not allow_reminder and not is_authorized and not is_special:
            return "当前群设置仅允许哥哥/群主创建定时提醒哦。"
        req_text = str(args.get("request_text") or "")
        rem = reminders.maybe_create(group_id, user_id, speaker, req_text, allow_implicit_intent=True)
        if not rem:
            return "未解析出明确的提醒时间，请提醒对方给出具体时间（如「10分钟后」或「明天下午3点」）。"
        if rem.get("save_failed"):
            return "提醒保存失败，请检查存储。"
        if rem.get("too_short"):
            return "时间不到一分钟，无需创建定时提醒。"
        when = reminders.format_due(int(rem["due"]))
        return f"已创建提醒 #{rem['id']}：{when} 提醒「{rem['text']}」。"

    if name == "search_group_knowledge":
        q = str(args.get("query") or "").strip()
        hits = knowledge_base.search_entries(q, limit=3, min_score=2.2)
        parts = [
            f"【{h.get('category') or '群知识'} · {h.get('title')}】\n{h.get('answer')}"
            for h in hits
        ]
        # 联合检索角色设定库（persona/kb.json / kb.md），避免双库割裂
        persona_hit = luna_kb.lookup(q, max_chars=700)
        if persona_hit and len(parts) < 3:
            parts.append(f"【角色设定知识库】\n{persona_hit}")
        if not parts:
            return "群知识库与角色设定库中暂无与该关键词直接匹配的条目，可结合通用常识简要回答并提醒群友如有新变化以最新公告为准。"
        return "\n\n".join(parts)

    if name == "submit_background_task":
        if not is_authorized:
            record_audit(group_id, op_label, "deny:submit_background_task", "非特权用户尝试提交后台长任务", ok=False)
            return "权限不足：后台多步自主长任务仅对哥哥和群主/管理员开放哦。"
        import muse_agent

        goal = str(args.get("goal") or "").strip()
        if not goal:
            return "请提供具体的后台任务目标。"
        task = muse_agent.submit_task(
            adapter=adapter,
            event=event,
            group_id=group_id,
            user_id=user_id,
            user_name=speaker or user_id,
            goal=goal,
            is_authorized=is_authorized,
            is_special=is_special,
            owner_id=owner_id,
        )
        record_audit(group_id, op_label, "muse_submit_task", f"#{task['code']} {goal[:80]}")
        return f"已成功立项后台任务 #{task['code']}（{goal[:60]}）。请温柔告知对方任务已在后台异步推进，不会卡住当前聊天，做好后会主动发回群里。"

    if name == "create_watch_monitor":
        if not is_authorized:
            record_audit(group_id, op_label, "deny:create_watch_monitor", "非特权用户尝试创建持续盯梢", ok=False)
            return "权限不足：持续盯梢哨兵仅对哥哥和群主/管理员开放哦。"
        import muse_agent

        target = str(args.get("target") or "").strip()
        if not target:
            return "请提供要持续盯梢的关键词或网址。"
        label = str(args.get("label") or target)[:48]
        ival = max(15, min(1440, int(args.get("interval_min") or 120)))
        mcfg = bot_config.get_muse_config()
        w = muse_agent.create_watcher(
            group_id=group_id,
            user_id=user_id,
            user_name=speaker or user_id,
            target=target,
            label=label,
            interval_min=ival,
            quiet_start=str(mcfg.get("watcherQuietStart") or "23:00"),
            quiet_end=str(mcfg.get("watcherQuietEnd") or "08:00"),
        )
        muse_agent._EXECUTOR.submit(muse_agent.check_watcher_now, w["code"], adapter=None, notify_on_change=False)
        record_audit(group_id, op_label, "muse_create_watcher", f"#{w['code']} {label}")
        return f"已创建持续盯梢哨兵 #{w['code']}（每 {w['interval_min']} 分钟巡检「{w['label']}」，有新动态主动播报，可回复「取消盯梢 #{w['code']}」撤回）。"

    if name == "remember_user_fact":
        import muse_memory

        content = str(args.get("content") or "").strip()
        cat = str(args.get("category") or "fact").strip()
        saved = muse_memory.upsert_fact(
            user_id,
            content,
            category=cat,
            group_id=group_id,
            user_name=speaker or user_id,
            confidence=0.95,
            source="explicit",
        )
        if not saved:
            return "未能保存该条记忆（内容过短）。"
        return f"已写入 Muse 人物档案（#{saved['id']}）：{saved['content']}"

    if name.startswith("mcp__"):
        if not is_authorized:
            record_audit(group_id, op_label, f"deny:{name}", "非特权用户尝试调用外部 MCP 工具", ok=False)
            return "权限不足：外部 MCP 工具涉及本机或主人账号授权，仅对哥哥和群主/管理员开放哦。"
        import mcp_client
        import muse_approval

        meta = mcp_client.find_server_tool(name)
        if not meta:
            return f"未找到已启用的 MCP 工具：{name}"
        if meta.get("approvalMode") == "confirm":
            plan = muse_approval.create_plan(
                group_id=group_id,
                requester_id=user_id,
                requester_name=speaker or user_id,
                action_type="mcp_tool",
                title=f"调用外部 MCP 工具 {meta['server']}/{meta['raw_name']}",
                summary=f"参数：{json.dumps(args, ensure_ascii=False)[:220]}",
                payload={"server": meta["server"], "tool": meta["raw_name"], "arguments": args},
            )
            return pending_card(plan)
        try:
            out = mcp_client.call_server_tool(meta["server"], meta["raw_name"], args)
            record_audit(group_id, op_label, f"mcp:{meta['server']}/{meta['raw_name']}", str(args)[:120])
            return out
        except Exception as exc:
            record_audit(group_id, op_label, f"mcp_err:{meta['server']}/{meta['raw_name']}", str(exc)[:120], ok=False)
            return f"调用 MCP 工具 {meta['server']}/{meta['raw_name']} 失败：{exc}"

    if adapter is None:
        return "当前环境未连接到 QQ 适配器，无法执行群接口。"

    need_plan_approval = bool(via_ai and bot_config.get_muse_config().get("planApprovalForAiHighRisk", True))
    bot_id = str((event.bot_id if event else "") or getattr(adapter, "self_id", "") or "")

    if name == "query_group_levels":
        mode = str(args.get("mode") or "overview")
        try:
            members = adapter.get_group_member_list(group_id, no_cache=True)
        except NotSupportedError:
            return "当前协议不支持查询群成员等级（需要 OneBot v11 协议）。"
        except Exception as exc:
            return f"查询群成员列表失败：{exc}"
        if mode == "overview":
            return group_admin._query_overview(members, is_special)
        if mode == "member":
            target = str(args.get("target_qq") or "").strip() or user_id
            return group_admin._query_single_member(members, target, is_special)
        if mode == "inactive":
            days = max(1, int(args.get("days") or 30))
            lv = int(args["level"]) if args.get("level") is not None else None
            return group_admin._query_inactive(
                members, days, max_level=lv, bot_id=bot_id, owner_id=owner_id,
                is_special=is_special, show_list=is_authorized,
            )
        lv_val = int(args.get("level") if args.get("level") is not None else 1)
        op = mode if mode in ("le", "ge", "lt") else "eq"
        return group_admin._query_level_filter(
            members, lv_val, op, is_special=is_special, show_list=True, show_qq=is_authorized
        )

    if name == "get_join_approval_rules":
        return group_admin.format_approval_rules(group_id, is_special)

    if name == "update_join_approval_rules":
        if need_plan_approval:
            import muse_approval

            plan = muse_approval.create_plan(
                group_id=group_id,
                requester_id=user_id,
                requester_name=speaker or user_id,
                action_type="update_join_rules",
                title="修改本群入群审批规则",
                summary=f"变更参数：{json.dumps(args, ensure_ascii=False)[:220]}",
                payload=args,
            )
            return pending_card(plan)
        changes: list[str] = []
        if args.get("min_qq_level") is not None:
            lv = max(0, int(args["min_qq_level"]))
            group_admin.set_min_qq_level(group_id, lv)
            changes.append(f"QQ等级门槛={lv}级" if lv > 0 else "取消QQ等级门槛")
        if args.get("auto_approve") is not None or args.get("keywords") is not None:
            cur = group_admin.get_auto_approve(group_id)
            en = bool(args["auto_approve"]) if args.get("auto_approve") is not None else cur["enabled"]
            kws = args["keywords"] if isinstance(args.get("keywords"), list) else cur["keywords"]
            group_admin.set_auto_approve(group_id, en, kws)
            changes.append(f"自动审批={'开' if en else '关'} 关键词={kws}")
        detail = "；".join(changes) or "无变更"
        record_audit(group_id, op_label, "update_join_rules", detail)
        return group_admin.format_approval_rules(group_id, is_special)

    if name == "list_pending_join_requests":
        pending = group_admin.fetch_pending_join_requests(adapter, group_id)
        if not pending:
            return "当前没有待审批的加群申请。"
        lines = [f"当前有 {len(pending)} 条待审批申请："]
        for p in pending[:10]:
            p_uid = str(p.get("user_id") or "")
            qq_lv, hidden, nick = group_admin._query_qq_level(adapter, p_uid) if p_uid else (None, False, "")
            who = p.get("nick") or nick or "新朋友"
            lv_s = f"QQ{qq_lv}级" if qq_lv is not None else ("隐藏等级" if hidden else "等级未知")
            lines.append(f"• {who}({p_uid}, {lv_s}) — 验证：{p.get('comment') or '无'}")
        return "\n".join(lines)

    if name == "decide_join_request":
        approve = bool(args.get("approve"))
        target_qq = str(args.get("target_qq") or "").strip()
        reason = str(args.get("reason") or "").strip()
        pending = group_admin.fetch_pending_join_requests(adapter, group_id)
        targets = [p for p in pending if not target_qq or str(p.get("user_id")) == target_qq]
        if not targets:
            return f"未找到待处理的加群申请（target={target_qq or '全部'}）。"
        ok_list, fail = [], 0
        for p in targets:
            try:
                adapter.handle_group_join_request(
                    str(p["flag"]), approve=approve, sub_type=str(p.get("sub_type") or "add"), reason=reason
                )
                group_admin._mark_live_request_handled(group_id, str(p["flag"]))
                ok_list.append(f"{p.get('nick') or p.get('user_id')}({p.get('user_id')})")
            except Exception:
                fail += 1
        act = "approve_join" if approve else "reject_join"
        detail = f"{'同意' if approve else '拒绝'} {len(ok_list)} 条：{'、'.join(ok_list)}" + (f" 失败{fail}" if fail else "")
        record_audit(group_id, op_label, act, detail, ok=bool(ok_list))
        return detail

    if name == "moderate_member":
        act = str(args.get("action") or "")
        target_qq = str(args.get("target_qq") or "").strip()
        if act == "whole_ban_on":
            if need_plan_approval:
                import muse_approval

                plan = muse_approval.create_plan(
                    group_id=group_id,
                    requester_id=user_id,
                    requester_name=speaker or user_id,
                    action_type="whole_ban",
                    title="开启本群全员禁言",
                    summary="将影响本群全部普通成员的发言权限",
                    payload={"enable": True},
                )
                return pending_card(plan)
            adapter.set_whole_ban(group_id, enable=True)
            record_audit(group_id, op_label, "whole_ban", "开启全员禁言")
            return "已开启全员禁言。"
        if act == "whole_ban_off":
            if need_plan_approval:
                import muse_approval

                plan = muse_approval.create_plan(
                    group_id=group_id,
                    requester_id=user_id,
                    requester_name=speaker or user_id,
                    action_type="whole_ban",
                    title="解除本群全员禁言",
                    summary="恢复本群全部普通成员的发言权限",
                    payload={"enable": False},
                )
                return pending_card(plan)
            adapter.set_whole_ban(group_id, enable=False)
            record_audit(group_id, op_label, "whole_ban", "关闭全员禁言")
            return "已关闭全员禁言。"
        if not target_qq:
            return "缺少目标成员的 QQ 号，请让对方 @某人 或提供 QQ 号。"
        if act == "mute":
            if target_qq in (bot_id, owner_id):
                return "受保护账号不能禁言。"
            mins = max(1, min(43200, int(args.get("minutes") or 10)))
            adapter.mute_member(group_id, target_qq, minutes=mins)
            record_audit(group_id, op_label, "mute", f"禁言 {target_qq} {mins}分钟")
            return f"已将 {target_qq} 禁言 {mins} 分钟。"
        if act == "unmute":
            adapter.mute_member(group_id, target_qq, minutes=0)
            record_audit(group_id, op_label, "unmute", f"解除禁言 {target_qq}")
            return f"已为 {target_qq} 解除禁言。"
        if act == "set_card":
            card = str(args.get("card") or "").strip()[:60]
            adapter.set_member_card(group_id, target_qq, card)
            record_audit(group_id, op_label, "set_card", f"修改 {target_qq} 名片为「{card}」")
            return f"已将 {target_qq} 的群名片修改为「{card}」。"
        if act == "kick":
            members = adapter.get_group_member_list(group_id, no_cache=True)
            target_name = target_qq
            for m in members:
                if str(m.get("user_id") or "") == target_qq:
                    if group_admin._is_protected(m, bot_id, owner_id):
                        return "对方是群主/管理员或受保护账号，无法移出。"
                    target_name = group_admin._member_name(m)
            if need_plan_approval:
                import muse_approval

                plan = muse_approval.create_plan(
                    group_id=group_id,
                    requester_id=user_id,
                    requester_name=speaker or user_id,
                    action_type="kick_member",
                    title=f"将成员 {target_name} ({target_qq}) 移出本群",
                    summary=f"目标：{target_name} ({target_qq})，移出后将立即离开本群",
                    payload={"user_id": target_qq, "name": target_name, "reject_add": False},
                )
                return pending_card(plan)
            adapter.kick_member(group_id, target_qq, reject_add_request=False)
            record_audit(group_id, op_label, "kick", f"移出成员 {target_qq}")
            return f"已将 {target_qq} 移出本群。"
        return f"不支持的操作：{act}"

    if name == "batch_cleanup_members":
        mode = str(args.get("mode") or "preview")
        if mode == "cancel":
            with group_admin._LOCK:
                popped = group_admin._PENDING_CLEANUPS.pop((group_id, user_id), None)
            if popped and popped.get("plan_code"):
                try:
                    import muse_approval

                    muse_approval.decide_plan(
                        str(popped["plan_code"]),
                        approve=False,
                        operator=op_label,
                        reason="取消待确认批量清理",
                    )
                except Exception:
                    pass
            return "已取消待确认的批量清理任务。"
        if need_plan_approval and mode in ("preview", "confirm"):
            import muse_approval

            exact_lv = int(args["exact_level"]) if args.get("exact_level") is not None else None
            max_lv = int(args["max_level"]) if args.get("max_level") is not None else None
            min_days = int(args["min_days"]) if args.get("min_days") is not None else None
            if exact_lv is None and max_lv is None and min_days is None:
                return "拒绝无筛选条件的全员清理，请明确指定等级或未发言天数。"
            members = adapter.get_group_member_list(group_id, no_cache=True)
            now_t = time.time()
            matched_names: list[str] = []
            for m in members:
                if group_admin._is_protected(m, bot_id, owner_id):
                    continue
                lv = group_admin._member_level(m)
                days = group_admin._days_inactive(m, now_t)
                if exact_lv is not None and lv != exact_lv:
                    continue
                if max_lv is not None and lv > max_lv:
                    continue
                if min_days is not None and days < min_days:
                    continue
                matched_names.append(f"{group_admin._member_name(m)}({m.get('user_id')})")
            if not matched_names:
                return "按当前条件预览命中 0 位普通成员，无需清理。"
            sample = "、".join(matched_names[:6]) + (f" 等共 {len(matched_names)} 人" if len(matched_names) > 6 else f"（共 {len(matched_names)} 人）")
            plan = muse_approval.create_plan(
                group_id=group_id,
                requester_id=user_id,
                requester_name=speaker or user_id,
                action_type="batch_cleanup",
                title=f"批量清理群成员（命中 {len(matched_names)} 人）",
                summary=f"条件：exact={exact_lv}, max={max_lv}, min_days={min_days}；命中：{sample}",
                payload={"exact_level": exact_lv, "max_level": max_lv, "min_days": min_days, "protect_new_hours": 24},
            )
            return pending_card(plan)
        if mode == "confirm":
            res = group_admin._execute_pending_cleanup(adapter, group_id, user_id, is_special)
            record_audit(group_id, op_label, "batch_cleanup", res)
            return res
        members = adapter.get_group_member_list(group_id, no_cache=True)
        return group_admin._prepare_batch_cleanup(
            members,
            group_id=group_id,
            operator_id=user_id,
            bot_id=bot_id,
            owner_id=owner_id,
            max_level=int(args["max_level"]) if args.get("max_level") is not None else None,
            exact_level=int(args["exact_level"]) if args.get("exact_level") is not None else None,
            min_days=int(args["min_days"]) if args.get("min_days") is not None else None,
            is_special=is_special,
        )

    if name in (agent_run.BILI, agent_run.SCHEDULE) and (not group_id or group_id.startswith("private:")):
        return "请在目标群内执行这项操作。"
    if name == agent_run.BILI:
        action = str(args.get("action") or "get")
        if action == "preview":
            return luna_bili.preview(group_id)
        result = luna_bili.manage_topic(group_id, action, str(args.get("topic") or ""))
        if action != "get":
            record_audit(group_id, op_label, "bili_" + action, result, ok=result.startswith("本群"))
        if action != "stop" and result.startswith("本群"):
            config = bot_config.load_config()
            groups = side_effects.get("bili_groups", config.get("biliGroups") or [])
            if not side_effects.get("bili_enabled", config.get("bili", False)):
                result += "（B站分享总开关关闭，尚不会自动发送。）"
            elif groups and group_id not in {str(g).strip() for g in groups}:
                result += "（本群未列入分享范围，尚不会自动发送。）"
        return result

    if name == "manage_scheduled_tasks":
        act = str(args.get("action") or "list")
        if act == "list":
            return scheduled_tasks.format_task_list(group_id, is_special)
        if act in ("pause", "resume", "reschedule"):
            result = scheduled_tasks.change_schedule(group_id, args, requester=user_id, speaker=speaker,
                                                      approve=need_plan_approval)
            if isinstance(result, dict):
                return pending_card(result)
            record_audit(group_id, op_label, act, result, ok=result.startswith("已"))
            return result
        if act == "delete":
            tid = args.get("task_id")
            if tid is None:
                return "请指定要删除的定时任务编号。"
            with scheduled_tasks._LOCK:
                all_t = scheduled_tasks.load_tasks()
                kept = [t for t in all_t if not (str(t.get("group_id")) == str(group_id) and int(t.get("id", -1)) == int(tid))]
                if len(kept) == len(all_t):
                    return f"未找到编号 #{tid} 的定时任务。"
                scheduled_tasks.save_tasks(kept)
            record_audit(group_id, op_label, "delete_task", f"删除周期任务 #{tid}")
            return f"已删除周期定时任务 #{tid}。"
        if via_ai and "freq" not in args:
            return "请明确任务频率，不能默认按周执行。"
        freq = args.get("freq", "weekly")
        for field, maximum in (("hour", 23), ("minute", 59), ("weekday", 6)):
            if field in args and (type(args[field]) is not int or not 0 <= args[field] <= maximum):
                return f"请提供有效的 {field}（0～{maximum}）。"
        if freq not in ("daily", "weekly", "monthly"):
            return "请选择每天、每周或每月。"
        if freq == "monthly" and not scheduled_tasks.valid_monthday(args.get("monthday")):
            return "请提供每月日期（1～31，0代表月底）。"
        sched = {
            "freq": freq,
            "monthday": args.get("monthday"),
            "weekdays": [int(args.get("weekday") if args.get("weekday") is not None else 6)]
            if freq == "weekly"
            else [],
            "hour": max(0, min(23, int(args.get("hour") if args.get("hour") is not None else 21))),
            "minute": max(0, min(59, int(args.get("minute") or 0))),
        }
        if act == "create_cleanup":
            params = {
                "exact_level": int(args["exact_level"]) if args.get("exact_level") is not None else None,
                "max_level": int(args["max_level"]) if args.get("max_level") is not None else None,
                "min_days": int(args["min_days"]) if args.get("min_days") is not None else None,
                "protect_new_hours": 24,
            }
            if params["exact_level"] is None and params["max_level"] is None and params["min_days"] is None:
                return "拒绝创建无条件定时清理任务：请至少指定 exact_level、max_level 或 min_days 之一。"
            if need_plan_approval:
                import muse_approval

                plan = muse_approval.create_plan(
                    group_id=group_id,
                    requester_id=user_id,
                    requester_name=speaker or user_id,
                    action_type="create_scheduled_task",
                    title="创建定时自动清理群员任务",
                    summary=f"排程：{sched}；筛选条件：{params}",
                    payload={"sched": sched, "action": "cleanup", "params": params},
                )
                return pending_card(plan)
            task = scheduled_tasks._add_task(group_id=group_id, creator_id=user_id, sched=sched, action="cleanup", params=params)
        elif act == "create_level_report":
            task = scheduled_tasks._add_task(group_id=group_id, creator_id=user_id, sched=sched, action="level_report", params={})
        elif act == "create_announce":
            body = str(args.get("text") or "").strip()[:160]
            if not body:
                return "请提供定时播报内容。"
            if need_plan_approval:
                import muse_approval

                plan = muse_approval.create_plan(
                    group_id=group_id,
                    requester_id=user_id,
                    requester_name=speaker or user_id,
                    action_type="create_scheduled_task",
                    title="创建定时全群播报任务",
                    summary=f"排程：{sched}；内容：{body}",
                    payload={"sched": sched, "action": "announce", "params": {"text": body}},
                )
                return pending_card(plan)
            task = scheduled_tasks._add_task(group_id=group_id, creator_id=user_id, sched=sched, action="announce", params={"text": body})
        else:
            return f"未知任务类型：{act}"
        desc = f"#{task['id']} [{scheduled_tasks._schedule_label(task)}] {scheduled_tasks._task_desc(task)}"
        record_audit(group_id, op_label, "create_task", desc)
        return f"已创建周期定时任务：{desc}"

    return f"未知工具：{name}"
