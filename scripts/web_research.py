"""真实联网检索与网页正文读取（支持静态页面、JSON 接口与 Edge/Chrome 无头 SPA 渲染）。

安全防护：
- 严格 SSRF 拦截：拒绝访问本机回环、局域网私有网段及非 http(s) 协议。
- 严格反编造提示：遇到登录墙、人机验证或网络失败时明确报错，不伪造网页内容。
"""

from __future__ import annotations

import concurrent.futures
import html
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

import bot_config

MAX_WEB_BYTES = 2 * 1024 * 1024  # 2MB 网页抓取上限，防止超大文件耗尽内存
MAX_REDIRECTS = 5

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_CAPTCHA_OR_LOGIN_HINTS = (
    "人机验证",
    "安全验证",
    "请完成验证",
    "滑动拼图",
    "verify you are human",
    "checking your browser",
    "cloudflare",
    "captcha",
)

_SPA_SHELL_HINTS = (
    'id="root"',
    'id="app"',
    "id='root'",
    "id='app'",
    "umi.",
    "__next_data__",
    "enable javascript",
    "启用 javascript",
    "请开启javascript",
)


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _check_safe_public_url(url: str) -> tuple[bool, str]:
    raw = str(url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        return False, "仅支持 http:// 或 https:// 网址。"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "网址缺少有效域名。"
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local") or host.endswith(".localhost"):
        return False, "出于安全限制，不允许抓取本机或局域网地址。"
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except Exception:
        return False, f"无法解析域名：{host}"
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        # 解包 IPv4-mapped IPv6（如 ::ffff:100.64.0.1 / ::ffff:127.0.0.1），防止绕过 CGNAT 与私有网段拦截
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        is_cgnat = isinstance(ip, ipaddress.IPv4Address) and (ip in _CGNAT_NET)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
            or is_cgnat
        ):
            return False, "出于安全限制，不允许抓取内网或本机地址。"
    return True, raw


def _safe_http_get(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
    max_bytes: int = MAX_WEB_BYTES,
    fail_on_truncate: bool = False,
) -> tuple[str, int, dict[str, str], bytes, str]:
    """带逐跳 SSRF 校验与体积上限的安全 HTTP GET。

    返回 (final_url, status_code, headers_lower, body_bytes, error_msg)。
    """
    cur_url = str(url or "").strip()
    hdrs = headers if headers is not None else BROWSER_HEADERS
    for _hop in range(MAX_REDIRECTS + 1):
        ok, checked = _check_safe_public_url(cur_url)
        if not ok:
            return cur_url, 0, {}, b"", checked
        try:
            with requests.get(checked, headers=hdrs, timeout=timeout, allow_redirects=False, stream=True) as resp:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    loc = str(resp.headers.get("Location") or "").strip()
                    if not loc:
                        return checked, status, {}, b"", "重定向缺少目标地址。"
                    cur_url = urllib.parse.urljoin(checked, loc)
                    continue
                lower_hdrs = {k.lower(): v for k, v in resp.headers.items()}
                clen = lower_hdrs.get("content-length")
                if clen and clen.isdigit() and int(clen) > max_bytes:
                    return checked, status, lower_hdrs, b"", f"目标响应体积过大（超过 {max_bytes // (1024 * 1024)}MB 限制）。"
                chunks: list[bytes] = []
                total = 0
                truncated = False
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        truncated = True
                        if fail_on_truncate:
                            return checked, status, lower_hdrs, b"", f"目标响应体积过大（超过 {max_bytes // (1024 * 1024)}MB 限制）。"
                        chunks.append(chunk[: max(0, max_bytes - (total - len(chunk)))])
                        break
                    chunks.append(chunk)
                _ = truncated
                return checked, status, lower_hdrs, b"".join(chunks), ""
        except Exception as exc:
            return checked, 0, {}, b"", str(exc)
    return cur_url, 0, {}, b"", "网页重定向次数过多。"


def _html_to_lines(fragment: str) -> str:
    cleaned = re.sub(r"<!--.*?-->", " ", fragment, flags=re.S)
    cleaned = re.sub(r"<(script|style|noscript|svg|template|iframe)[^>]*>.*?</\1>", " ", cleaned, flags=re.I | re.S)
    cleaned = re.sub(r"</?(?:p|div|br|li|tr|h[1-6]|section|article|header|footer|td|th)[^>]*>", "\n", cleaned, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", cleaned))
    lines: list[str] = []
    prev = ""
    for ln in text.splitlines():
        s = re.sub(r"[ \t\r\f\v]+", " ", ln).strip()
        if not s:
            continue
        if s == prev and len(s) < 40:
            continue
        lines.append(s)
        prev = s
    return "\n".join(lines)


def _extract_article_lxml(raw_html: str) -> str:
    """用 lxml 基于段落文本密度与低链接占比提取正文主体，自动剥离老式门户站导航栏。"""
    try:
        from lxml import html as lhtml
    except Exception:
        return ""
    try:
        doc = lhtml.fromstring(raw_html)
    except Exception:
        return ""
    for bad in doc.xpath("//script|//style|//noscript|//svg|//template|//iframe|//nav|//header|//footer|//aside|//form"):
        try:
            bad.drop_tree()
        except Exception:
            pass

    _NOISE_CLS = (
        "nav", "menu", "topbar", "toolbar", "sidebar", "footer", "header",
        "crumb", "breadcrumb", "recommend", "related", "hotgame", "comment",
        "login", "popup", "modal", "banner", "advert", "share", "copyright",
    )
    _KEEP_CLS = ("content", "article", "detail", "main", "post", "body", "boxcont", "entry", "prose", "text")

    best_el = None
    best_score = 0.0
    for el in doc.xpath("//article|//main|//section|//div"):
        cls = ((el.get("class") or "") + " " + (el.get("id") or "")).lower()
        if any(k in cls for k in _NOISE_CLS) and not any(k in cls for k in _KEEP_CLS):
            continue
        all_text = re.sub(r"\s+", " ", el.text_content() or "").strip()
        total_len = len(all_text)
        if total_len < 80 or total_len > 60000:
            continue
        link_len = sum(len((a.text_content() or "").strip()) for a in el.xpath(".//a"))
        if link_len / max(1, total_len) > 0.42:
            continue
        p_nodes = el.xpath("./p|./div/p|./section/p")
        p_chars = sum(len(re.sub(r"\s+", " ", p.text_content() or "").strip()) for p in p_nodes if len((p.text_content() or "").strip()) >= 15)
        # 优先选择直接包含大量正文段落且紧凑的节点（避免选到整个 <body> 外壳）
        if p_chars < 60:
            continue
        bonus = 1.25 if (el.tag in ("article", "main") or any(k in cls for k in _KEEP_CLS)) else 1.0
        compact_ratio = min(1.0, p_chars / max(1, total_len))
        score = p_chars * (0.5 + 0.5 * compact_ratio) * bonus
        if score > best_score:
            best_score = score
            best_el = el

    if best_el is None or best_score < 70:
        return ""

    # 再清理选中正文块内部的推荐/分享/评论子块
    for sub in list(best_el.xpath(".//div|.//ul|.//section")):
        if sub is best_el:
            continue
        scls = ((sub.get("class") or "") + " " + (sub.get("id") or "")).lower()
        if any(k in scls for k in ("recommend", "related", "hotgame", "comment", "share", "nav", "menu", "footer")) and not any(
            k in scls for k in ("content", "article", "detail")
        ):
            try:
                sub.drop_tree()
            except Exception:
                pass

    lines: list[str] = []
    prev = ""
    for ln in (best_el.text_content() or "").splitlines():
        s = re.sub(r"[ \t\r\f\v]+", " ", ln).strip()
        if not s:
            continue
        if s == prev and len(s) < 40:
            continue
        lines.append(s)
        prev = s
    return "\n".join(lines)


def _extract_html_text(raw_html: str) -> tuple[str, str]:
    if not raw_html:
        return "", ""
    m_title = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.I | re.S)
    title = html.unescape(re.sub(r"\s+", " ", m_title.group(1))).strip() if m_title else ""

    # 1. 优先用 lxml 智能识别文章主体（自动剔除门户导航/热门游戏栏）
    lxml_body = _extract_article_lxml(raw_html)
    if len(lxml_body) >= 80:
        return title, lxml_body

    # 2. 回退提取 <article> 或 <main> 主体区域
    for tag in ("article", "main"):
        m_main = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", raw_html, re.I | re.S)
        if m_main:
            sub = re.sub(r"<(nav|aside|footer|form)[^>]*>.*?</\1>", " ", m_main.group(1), flags=re.I | re.S)
            extracted = _html_to_lines(sub)
            if len(extracted) >= 220:
                return title, extracted

    # 3. 否则剔除 nav/header/footer/aside 后提取正文，不足时回退全文
    stripped_chrome = re.sub(r"<(nav|header|footer|aside)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    body = _html_to_lines(stripped_chrome)
    if len(body) < 160:
        body = _html_to_lines(raw_html)
    return title, body


def _find_headless_browser() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        shutil.which("msedge") or "",
        shutil.which("chrome") or "",
        shutil.which("chromium") or "",
    ]
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


_SPA_HOST_BLOCK_RULES = ", ".join(
    [
        "MAP localhost ~NOTFOUND",
        "MAP *.localhost ~NOTFOUND",
        "MAP *.local ~NOTFOUND",
        "MAP *.nip.io ~NOTFOUND",
        "MAP *.sslip.io ~NOTFOUND",
        "MAP *.xip.io ~NOTFOUND",
        "MAP *.localtest.me ~NOTFOUND",
        "MAP 127.* ~NOTFOUND",
        "MAP 10.* ~NOTFOUND",
        "MAP 192.168.* ~NOTFOUND",
        "MAP 169.254.* ~NOTFOUND",
        "MAP 0.0.0.0 ~NOTFOUND",
        "MAP [::1] ~NOTFOUND",
        "MAP [fe80:*] ~NOTFOUND",
        *[f"MAP 172.{n}.* ~NOTFOUND" for n in range(16, 32)],
        *[f"MAP 100.{n}.* ~NOTFOUND" for n in range(64, 128)],
    ]
)
_LOCAL_TARGET_IN_HTML_RE = re.compile(
    r"(?:https?:)?//(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]|\[::ffff:[^\]]+\]|0x[0-9a-f]{6,8}|\d{8,10}|169\.254\.\d+\.\d+|10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+|[^/\s\"']+\.(?:nip\.io|sslip\.io|xip\.io|localtest\.me))(?::\d+)?/",
    re.I,
)


def _render_spa_with_browser(url: str, timeout: int = 22, *, raw_html_hint: str = "") -> tuple[str, str]:
    ok, checked = _check_safe_public_url(url)
    if not ok:
        return "", ""
    # 若静态壳页里直接试图跳转/访问本机回环地址，直接拒绝对该页面启用无头浏览器渲染（防 SSRF）
    if raw_html_hint and _LOCAL_TARGET_IN_HTML_RE.search(raw_html_hint):
        return "", ""
    browser = _find_headless_browser()
    if not browser:
        return "", ""
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    tmp_profile = Path(tempfile.mkdtemp(prefix="sora_edge_"))
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--disable-extensions",
                "--no-first-run",
                "--disable-background-networking",
                "--disable-logging",
                "--log-level=3",
                f"--host-resolver-rules={_SPA_HOST_BLOCK_RULES}",
                f"--user-data-dir={tmp_profile}",
                "--virtual-time-budget=8000",
                "--dump-dom",
                checked,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            **kwargs,
        )
        try:
            dom, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # 超时强杀整棵浏览器进程树，避免 renderer 残留锁住临时 profile 目录
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=4,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
            try:
                proc.kill()
                proc.communicate(timeout=2)
            except Exception:
                pass
            return "", ""
        if not (dom or "").strip():
            return "", ""
        return _extract_html_text(dom)
    except Exception:
        return "", ""
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp_profile, ignore_errors=True)


def _looks_blocked(text: str) -> bool:
    low = (text or "").lower()
    if len(low) > 1200:
        return False
    return any(h in low for h in _CAPTCHA_OR_LOGIN_HINTS)


def fetch_webpage(url: str, *, max_chars: int = 4200) -> str:
    """抓取指定网页真实正文（自动兼容静态网页、JSON 接口、B 站视频页及动态前端 SPA 页面）。"""
    ok, checked = _check_safe_public_url(url)
    if not ok:
        return f"无法打开网页：{checked}"

    # B 站视频或短链自动路由到专业视频分析器，获取简介、分P、CC字幕、UP置顶与热评
    if _is_bilibili_video_url(checked):
        return analyze_video(checked, max_chars=max_chars)

    title = ""
    body = ""
    raw_html = ""
    final_url, status, hdrs_l, raw_bytes, err = _safe_http_get(checked, timeout=12, max_bytes=MAX_WEB_BYTES)
    if err:
        return f"无法打开网页：{err}"
    if status >= 400:
        return f"网页访问失败（HTTP {status}），无法读取内容。"

    # 跳转后若落到 B 站视频页，自动交由视频分析器处理
    if _is_bilibili_video_url(final_url):
        return analyze_video(final_url, max_chars=max_chars)

    ctype = (hdrs_l.get("content-type") or "").lower()
    if "html" not in ctype and "xml" not in ctype and "json" not in ctype and "text/" not in ctype and ctype:
        return f"该链接是二进制文件（{ctype}），不是网页文本。"

    m_cs = re.search(r"charset=([A-Za-z0-9_\-]+)", ctype)
    if m_cs:
        dec_enc = m_cs.group(1)
    else:
        m_meta = re.search(rb'charset=["\']?([A-Za-z0-9_\-]+)', raw_bytes[:4096], re.I)
        dec_enc = m_meta.group(1).decode("ascii", errors="ignore") if m_meta else "utf-8"
    if dec_enc.lower() in ("gb2312", "gbk"):
        dec_enc = "gb18030"
    try:
        raw_text = raw_bytes.decode(dec_enc, errors="replace")
    except LookupError:
        raw_text = raw_bytes.decode("utf-8", errors="replace")

    if "application/json" in ctype:
        try:
            body = json.dumps(json.loads(raw_text), ensure_ascii=False, indent=2)
        except Exception:
            body = raw_text
        return f"【网页 JSON 内容】({final_url})\n{body[:max_chars]}"
    if "text/plain" in ctype or "text/markdown" in ctype:
        return f"【网页纯文本】({final_url})\n{raw_text.strip()[:max_chars]}"

    raw_html = raw_text
    title, body = _extract_html_text(raw_html)

    # 动态 SPA 页面（如网易大神图鉴、现代 React/Vue 站点）自动启用系统 Edge/Chrome 无头渲染
    raw_low = raw_html.lower()
    needs_js = len(body) < 260 or (len(body) < 550 and any(h in raw_low for h in _SPA_SHELL_HINTS))
    if needs_js:
        r_title, r_body = _render_spa_with_browser(final_url, raw_html_hint=raw_html)
        if len(r_body) > len(body):
            title = r_title or title
            body = r_body

    if not body or len(body.strip()) < 20:
        return f"网页（{title or final_url}）未能提取到有效正文，可能需要登录或依赖交互加载，请勿编造内容。"
    if _looks_blocked(body):
        return f"网页（{title or final_url}）触发了登录或人机安全验证，无法直接读取正文，请老实告知用户并勿编造。"

    header = f"【网页标题】{title}\n【链接】{final_url}\n" if title else f"【链接】{final_url}\n"
    return (header + "【网页正文】\n" + body.strip())[:max_chars]


_SPAM_DOMAINS = (
    "tv.360kan.com",
    "video.so.com",
    "image.so.com",
    "v.360kan.com",
    "zjkzj.com",
    "cmflqy.com",
)
_SPAM_TITLE_HINTS = ("短视频大全", "汇总一览图片", "壁纸图片大全")

_BILI_SESS_LOCK = threading.Lock()
_BILI_SESS: requests.Session | None = None
_BILI_SESS_TS = 0.0
_OFFICIAL_UP_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def _get_bili_session() -> requests.Session:
    """获取带官方 buvid3 Cookie 的复用 B 站会话（6 小时刷新一次），显著减少搜索空响应/风控。"""
    global _BILI_SESS, _BILI_SESS_TS
    now = time.time()
    with _BILI_SESS_LOCK:
        if _BILI_SESS is not None and now - _BILI_SESS_TS < 21600:
            return _BILI_SESS
        sess = requests.Session()
        sess.headers.update(
            {
                "User-Agent": BROWSER_HEADERS["User-Agent"],
                "Referer": "https://www.bilibili.com/",
                "Accept-Language": "zh-CN,zh;q=0.9",
            }
        )
        try:
            spi = sess.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=5)
            if spi.ok:
                b3 = ((spi.json().get("data") or {}).get("b_3") or "").strip()
                if b3:
                    sess.cookies.set("buvid3", b3, domain=".bilibili.com")
        except Exception:
            pass
        _BILI_SESS = sess
        _BILI_SESS_TS = now
        return sess


def _extract_pub_date(
    title: str,
    snippet: str,
    url: str = "",
    explicit_date: str = "",
    *,
    now_dt: datetime | None = None,
) -> tuple[str, int | None]:
    """从显式日期、摘要文本或 URL 路径中提取真实发布日期 (YYYY-MM-DD, age_days)。"""
    now = now_dt or datetime.now()
    today = now.date()

    def _check_dt(y: int, m: int, d: int) -> tuple[str, int] | None:
        try:
            dt = datetime(y, m, d).date()
        except ValueError:
            return None
        if dt.year < 2015 or dt > today + timedelta(days=3):
            return None
        age = max(0, (today - dt).days)
        return dt.strftime("%Y-%m-%d"), age

    # 1. 优先解析 API 显式返回的发布时间（如 ISO 8601 / YYYY-MM-DD / YYYY-MM-DD HH:MM）
    if explicit_date:
        m_iso = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", str(explicit_date))
        if m_iso:
            chk = _check_dt(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            if chk:
                return chk

    blob = f"{snippet or ''} {title or ''}"

    # 2. 强相对时间戳（N分钟前 / N小时前 / N天前 —— 搜索引擎摘要标准发布时间标记）
    if re.search(r"\d+\s*(?:分钟|小时)前", blob):
        return today.strftime("%Y-%m-%d"), 0
    m_ago = re.search(r"(\d{1,2})\s*天前", blob)
    if m_ago:
        days_ago = int(m_ago.group(1))
        da = today - timedelta(days=days_ago)
        return da.strftime("%Y-%m-%d"), days_ago

    # 3. 文本中的明确日期 YYYY年M月D日 / YYYY-MM-DD（优先于松散的「今天/昨天」，防旧文正文含「今天给大家带来…」误判为今日）
    cands: list[tuple[str, int]] = []
    for m_d in re.finditer(r"(20\d{2})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})", blob):
        chk = _check_dt(int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3)))
        if chk:
            cands.append(chk)
    if not cands:
        m_ym = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月", blob)
        if m_ym:
            chk = _check_dt(int(m_ym.group(1)), int(m_ym.group(2)), 15)
            if chk:
                cands.append(chk)
        else:
            m_short = re.search(r"(?<!\d)(2\d)年(\d{1,2})月", blob)
            if m_short:
                chk = _check_dt(2000 + int(m_short.group(1)), int(m_short.group(2)), 15)
                if chk:
                    cands.append(chk)

    # 4. URL 路径日期（如 /20261203A0... 或 /2026/12/16/）
    if url:
        m_u = re.search(r"/(20\d{2})[-_/]?([01]\d)[-_/]?([0-3]\d)(?:[^0-9]|$)", url)
        if m_u:
            chk = _check_dt(int(m_u.group(1)), int(m_u.group(2)), int(m_u.group(3)))
            if chk:
                cands.append(chk)

    if cands:
        # 优先取最新（age_days 最小）的合法日期，避免「2021年老式神2026年加强」被误判为 2021 旧文
        return min(cands, key=lambda x: x[1])

    # 5. 无明确年月日时，仅认带时间戳或位于摘要头部的「今天/昨天/前天/刚刚」
    head = (snippet or "").strip()[:24]
    if re.search(r"^(?:刚刚|今天\s*\d{1,2}:\d{2})", head):
        return today.strftime("%Y-%m-%d"), 0
    if re.search(r"^昨天(?:\s*\d{1,2}:\d{2})?", head):
        d1 = today - timedelta(days=1)
        return d1.strftime("%Y-%m-%d"), 1
    if re.search(r"^前天(?:\s*\d{1,2}:\d{2})?", head):
        d2 = today - timedelta(days=2)
        return d2.strftime("%Y-%m-%d"), 2
    return "", None


def _extract_so360_blocks(page_html: str) -> list[str]:
    """优先使用 lxml 解析 360 搜索结果卡片，避免嵌套 <li> 截断，失败时回退正则。"""
    try:
        from lxml import html as lhtml

        doc = lhtml.fromstring(page_html)
        nodes = doc.xpath("//li[contains(concat(' ', normalize-space(@class), ' '), ' res-list ')]")
        if nodes:
            return [lhtml.tostring(n, encoding="unicode") for n in nodes]
    except Exception:
        pass
    return re.findall(r'<li[^>]*class="[^"]*res-list[^"]*"[^>]*>(.*?)</li>', page_html, re.S)


def _search_so360(query: str, limit: int = 6, *, recency: str = "") -> list[dict[str, Any]]:
    try:
        params: dict[str, str] = {"q": query}
        if recency in ("d", "w", "m", "y"):
            params["adv_t"] = recency
        resp = requests.get(
            "https://www.so.com/s",
            params=params,
            headers=BROWSER_HEADERS,
            timeout=10,
        )
        if not resp.ok:
            return []
        page_html = resp.content.decode("utf-8", errors="replace")
        blocks = _extract_so360_blocks(page_html)
        results: list[dict[str, Any]] = []
        for blk in blocks:
            m_h3 = re.search(r"<h3[^>]*>(.*?)</h3>", blk, re.S)
            title = html.unescape(re.sub(r"<[^>]+>", "", m_h3.group(1))).strip() if m_h3 else ""
            if not title or any(h in title for h in _SPAM_TITLE_HINTS):
                continue
            m_href = re.search(r'data-mdurl="(https?://[^"]+)"', blk) or re.search(r'href="(https?://[^"]+)"', blk)
            href = html.unescape(m_href.group(1)) if m_href else ""
            if any(sd in href.lower() for sd in _SPAM_DOMAINS):
                continue
            # ai.so.com 聚合页依赖前端登录/JS，保留其高质量摘要但不暴露不可抓取的聚合链接，免得模型空抓
            if "ai.so.com/" in href.lower():
                href = ""
            cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", blk, flags=re.I | re.S)
            snippet = html.unescape(re.sub(r"<[^>]+>", " ", cleaned))
            snippet = re.sub(r"\s+", " ", snippet).strip()
            norm_t = re.sub(r"\s+", "", title)
            if norm_t and re.sub(r"\s+", "", snippet).startswith(norm_t):
                cut = 0
                acc = 0
                for ch_i, ch in enumerate(snippet):
                    if not ch.isspace():
                        acc += 1
                    if acc >= len(norm_t):
                        cut = ch_i + 1
                        break
                snippet = snippet[cut:].strip(" -_:：|")
            if "AI正在分析" in snippet and len(snippet) < 40:
                continue
            snippet = re.sub(r"(?:[a-z0-9.\-]+\.(?:com|cn|net|org)\s*)?(?:反馈|立即观看|快照)$", "", snippet, flags=re.I).strip()
            if len(snippet) < 12:
                continue
            pub_date, age_days = _extract_pub_date(title, snippet, href)
            results.append(
                {
                    "title": title[:95],
                    "snippet": snippet[:240],
                    "url": href,
                    "date": pub_date,
                    "age_days": age_days,
                    "source": "网页",
                }
            )
            if len(results) >= limit:
                break
        return results
    except Exception:
        return []


def _search_bili_fresh(query: str, *, days: int = 14, limit: int = 5) -> list[dict[str, Any]]:
    """直查 B 站近 N 天真实发布的最新高播资讯/前瞻/实测视频（自带精确发布时间戳，零陈年旧文）。"""
    q = str(query or "").strip()
    if not q:
        return []
    # 去掉容易命中陈年 SEO 标题的「最新/YYYY年MM月」，保留主题与实体关键词
    core = re.sub(r"20\d{2}年(?:\d{1,2}月)?", " ", q)
    core = re.sub(r"(?:最新|近期|最近|本月|目前|当前|现在|帮我查|查一下|一下)", " ", core)
    core = re.sub(r"\s+", " ", core).strip() or q
    # 查游戏新角色/新版本/新式神时补充「前瞻 官宣」引导 B 站优先召回爆料/前瞻/实测而非整活切片
    if re.search(r"(?:式神|角色|英雄|干员|版本|活动|联动|皮肤|卡池)", core) and not re.search(r"(?:前瞻|官宣|爆料|攻略|测评)", core):
        bili_q = f"{core} 前瞻 官宣"
    else:
        bili_q = core

    now_s = int(time.time())
    begin_s = now_s - max(3, int(days)) * 86400
    try:
        sess = _get_bili_session()
        resp = sess.get(
            "https://api.bilibili.com/x/web-interface/search/type",
            params={
                "search_type": "video",
                "keyword": bili_q,
                "order": "click",
                "pubtime_begin_s": begin_s,
                "pubtime_end_s": now_s,
                "page": 1,
            },
            timeout=8,
        )
        if not resp.ok or not resp.text.strip():
            return []
        data = resp.json()
        if int(data.get("code", 0) or 0) != 0:
            return []
        raw_items = (data.get("data") or {}).get("result") or []
        subject_toks = [t.lower() for t in re.split(r"[\s,，、/]+", core) if len(t) >= 2][:2]
        out: list[dict[str, Any]] = []
        today = datetime.now().date()
        for v in raw_items:
            if not isinstance(v, dict):
                continue
            title = html.unescape(re.sub(r"<[^>]+>", "", str(v.get("title") or ""))).strip()
            bvid = str(v.get("bvid") or "").strip()
            pub_ts = int(v.get("pubdate") or 0)
            if not title or not bvid or not pub_ts:
                continue
            # 过滤完全不相关的蹭热度切片（至少包含首个核心主体词）
            desc = html.unescape(re.sub(r"<[^>]+>", " ", str(v.get("description") or "")))
            desc = re.sub(r"\s+", " ", desc).strip()
            hay = (title + " " + desc).lower()
            if subject_toks and not any(tok in hay for tok in subject_toks):
                continue
            dt = datetime.fromtimestamp(pub_ts).date()
            date_s = dt.strftime("%Y-%m-%d")
            age = max(0, (today - dt).days)
            author = str(v.get("author") or "UP主")
            play = int(v.get("play") or 0)
            play_s = f"{play / 10000:.1f}万" if play >= 10000 else str(play)
            snippet = f"UP主：{author}（{play_s}播放）" + (f" · {desc[:160]}" if desc and desc != "-" else "")
            out.append(
                {
                    "title": title[:95],
                    "snippet": snippet[:240],
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "date": date_s,
                    "age_days": age,
                    "source": f"B站近{days}天动态",
                    "play": play,
                }
            )
            if len(out) >= limit:
                break
        return out
    except Exception:
        return []


_OFFICIAL_ACCOUNT_HINTS: dict[str, str] = {
    "阴阳师": "网易阴阳师手游",
    "原神": "原神",
    "崩坏星穹铁道": "崩坏星穹铁道",
    "星铁": "崩坏星穹铁道",
    "鸣潮": "鸣潮",
    "明日方舟": "明日方舟",
    "绝区零": "绝区零",
    "王者荣耀": "哔哩哔哩王者荣耀赛事",
    "第五人格": "网易第五人格",
    "永劫无间": "永劫无间官方",
    "黑神话": "黑神话之悟空",
}


def _search_bili_official(query: str, *, days: int = 21) -> list[dict[str, Any]]:
    """若提问涉及常见游戏/大厂主题，顺手拉取其 B 站官方号近 N 天最新投稿（30 分钟缓存）。"""
    q = str(query or "")
    matched_brand = ""
    target_official = ""
    for kw, official_name in _OFFICIAL_ACCOUNT_HINTS.items():
        if kw in q:
            matched_brand = kw
            target_official = official_name
            break
    if not target_official:
        return []

    now = time.time()
    cached = _OFFICIAL_UP_CACHE.get(target_official)
    if cached and now - cached[0] < 1800:
        all_items = list(cached[1])
    else:
        all_items = []
        try:
            sess = _get_bili_session()
            resp = sess.get(
                "https://api.bilibili.com/x/web-interface/search/type",
                params={"search_type": "bili_user", "keyword": target_official},
                timeout=7,
            )
            if not resp.ok or not resp.text.strip():
                return []
            users = ((resp.json().get("data") or {}).get("result") or [])
            today = datetime.now().date()
            for u in users[:2]:
                if int(u.get("fans") or 0) < 100_000:
                    continue
                uname = str(u.get("uname") or target_official)
                for rv in (u.get("res") or [])[:4]:
                    title = html.unescape(re.sub(r"<[^>]+>", "", str(rv.get("title") or ""))).strip()
                    bvid = str(rv.get("bvid") or "").strip()
                    pub_ts = int(rv.get("pubdate") or 0)
                    if not title or not bvid or not pub_ts:
                        continue
                    dt = datetime.fromtimestamp(pub_ts).date()
                    age = max(0, (today - dt).days)
                    if age > days:
                        continue
                    desc = re.sub(r"\s+", " ", str(rv.get("description") or "")).strip()
                    all_items.append(
                        {
                            "title": title[:95],
                            "snippet": f"官方号「{uname}」发布" + (f" · {desc[:150]}" if desc else ""),
                            "url": f"https://www.bilibili.com/video/{bvid}",
                            "date": dt.strftime("%Y-%m-%d"),
                            "age_days": age,
                            "source": f"B站官方号:{uname}",
                            "official": True,
                        }
                    )
                if all_items:
                    break
            _OFFICIAL_UP_CACHE[target_official] = (now, all_items)
        except Exception:
            return []

    # 若是在查某个具体角色/具体攻略（含具体实名或「技能/御魂/测评/攻略」且非泛查「最新式神」），只保留标题/简介命中的官方视频，防无关官方动态抢占前排
    is_specific_guide = bool(re.search(r"(?:技能|御魂|攻略|测评|配队|出装|强度|怎么玩|培养)", q)) and not re.search(
        r"(?:最新式神|新式神|最新角色|新角色|最新活动|最新更新|前瞻|官宣)", q
    )
    if is_specific_guide:
        # 提取除品牌/通用词外的核心实体词（例如「刻世命」「石长姬」）
        stripped = q.replace(matched_brand, " ")
        stripped = re.sub(
            r"(?:20\d{2}年?(?:\d{1,2}月)?|SSR|SP|SR|R|UR|技能|御魂|攻略|测评|配队|出装|强度|怎么玩|培养|最新|近期|最近)",
            " ",
            stripped,
            flags=re.I,
        )
        tokens = [t.strip() for t in re.split(r"[\s,，、/]+", stripped) if len(t.strip()) >= 2]
        if tokens:
            return [
                it
                for it in all_items
                if any(tok.lower() in (it["title"] + " " + it["snippet"]).lower() for tok in tokens)
            ]
        return []
    return all_items


def _search_bocha(query: str, api_key: str, *, limit: int = 6, recency: str = "") -> list[dict[str, Any]]:
    """博查 AI Web Search API（国内中文实时搜索首选，原生支持 oneWeek / oneMonth 时效过滤）。"""
    freshness = {"week": "oneWeek", "month": "oneMonth", "day": "oneDay"}.get(recency, "noLimit")
    resp = requests.post(
        "https://api.bochaai.com/v1/web-search",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={"query": query, "freshness": freshness, "summary": True, "count": max(1, min(10, limit))},
        timeout=12,
    )
    resp.raise_for_status()
    payload = resp.json()
    if isinstance(payload, dict) and payload.get("code") not in (None, 200, 0):
        raise RuntimeError(f"Bocha API error: {payload.get('msg') or payload.get('message') or payload.get('code')}")
    pages = (((payload.get("data") or {}).get("webPages") or {}).get("value") or []) if isinstance(payload, dict) else []
    out: list[dict[str, Any]] = []
    for p in pages[:limit]:
        if not isinstance(p, dict):
            continue
        title = str(p.get("name") or "").strip()
        url = str(p.get("url") or "").strip()
        snippet = str(p.get("summary") or p.get("snippet") or "").strip()
        explicit_d = str(p.get("datePublished") or p.get("dateLastCrawled") or "")
        pub_date, age_days = _extract_pub_date(title, snippet, url, explicit_date=explicit_d)
        site = str(p.get("siteName") or "博查").strip()
        if title and snippet:
            out.append(
                {
                    "title": title[:95],
                    "snippet": re.sub(r"\s+", " ", snippet)[:260],
                    "url": url,
                    "date": pub_date,
                    "age_days": age_days,
                    "source": site or "博查",
                }
            )
    return out


def _search_tavily(query: str, api_key: str, *, limit: int = 6, recency: str = "") -> tuple[list[dict[str, Any]], str]:
    """Tavily Search API（原生支持 news topic、time_range 与 published_date）。"""
    body: dict[str, Any] = {
        "query": query,
        "search_depth": "basic",
        "topic": "news" if recency in ("day", "week", "month") else "general",
        "max_results": max(1, min(10, limit)),
        "include_answer": True,
    }
    if recency in ("day", "week", "month", "year"):
        body["time_range"] = recency
    resp = requests.post(
        "https://api.tavily.com/search",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=body,
        timeout=14,
    )
    resp.raise_for_status()
    payload = resp.json()
    answer = str(payload.get("answer") or "").strip() if isinstance(payload, dict) else ""
    out: list[dict[str, Any]] = []
    for r in (payload.get("results") or [])[:limit]:
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        snippet = str(r.get("content") or "").strip()
        pub_date, age_days = _extract_pub_date(title, snippet, url, explicit_date=str(r.get("published_date") or ""))
        if title and snippet:
            out.append(
                {
                    "title": title[:95],
                    "snippet": re.sub(r"\s+", " ", snippet)[:260],
                    "url": url,
                    "date": pub_date,
                    "age_days": age_days,
                    "source": "Tavily",
                }
            )
    return out, answer


def _search_serper(query: str, api_key: str, *, limit: int = 6, recency: str = "") -> list[dict[str, Any]]:
    """Serper Google Search API（支持 Google 时间筛选 tbs=qdr:w / qdr:m）。"""
    body: dict[str, Any] = {"q": query, "hl": "zh-cn", "gl": "cn", "num": max(1, min(10, limit))}
    if recency == "day":
        body["tbs"] = "qdr:d"
    elif recency == "week":
        body["tbs"] = "qdr:w"
    elif recency == "month":
        body["tbs"] = "qdr:m"
    resp = requests.post(
        "https://google.serper.dev/search",
        headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
        json=body,
        timeout=12,
    )
    resp.raise_for_status()
    payload = resp.json()
    out: list[dict[str, Any]] = []
    for r in (payload.get("organic") or [])[:limit]:
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()
        url = str(r.get("link") or "").strip()
        snippet = str(r.get("snippet") or "").strip()
        pub_date, age_days = _extract_pub_date(title, snippet, url, explicit_date=str(r.get("date") or ""))
        if title and snippet:
            out.append(
                {
                    "title": title[:95],
                    "snippet": re.sub(r"\s+", " ", snippet)[:260],
                    "url": url,
                    "date": pub_date,
                    "age_days": age_days,
                    "source": "Google",
                }
            )
    return out


def _search_searxng(query: str, endpoint: str, *, limit: int = 6, recency: str = "") -> list[dict[str, Any]]:
    """自建 SearXNG JSON 搜索接口（支持 time_range=day/week/month）。"""
    ep = str(endpoint or "").strip().rstrip("/")
    if not ep or not ep.lower().startswith(("http://", "https://")):
        return []
    if not ep.endswith("/search"):
        ep = f"{ep}/search"
    params: dict[str, str] = {"q": query, "format": "json", "language": "zh-CN"}
    if recency in ("day", "week", "month", "year"):
        params["time_range"] = recency
    resp = requests.get(ep, params=params, headers=BROWSER_HEADERS, timeout=12)
    resp.raise_for_status()
    payload = resp.json()
    out: list[dict[str, Any]] = []
    for r in (payload.get("results") or [])[:limit]:
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or "").strip()
        url = str(r.get("url") or "").strip()
        snippet = str(r.get("content") or "").strip()
        pub_date, age_days = _extract_pub_date(title, snippet, url, explicit_date=str(r.get("publishedDate") or ""))
        if title and snippet:
            out.append(
                {
                    "title": title[:95],
                    "snippet": re.sub(r"\s+", " ", snippet)[:260],
                    "url": url,
                    "date": pub_date,
                    "age_days": age_days,
                    "source": str(r.get("engine") or "SearXNG"),
                }
            )
    return out


def _rank_and_filter_results(
    items: list[dict[str, Any]],
    *,
    wants_recent: bool,
    freshness_days: int = 14,
) -> list[dict[str, Any]]:
    """按真实发布日期去重、硬过滤陈年旧文，并在时效提问下严格按时间新鲜度重排。"""
    deduped: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for it in items:
        title = str(it.get("title") or "").strip()
        url = str(it.get("url") or "").strip()
        if not title:
            continue
        norm_t = re.sub(r"\s+", "", title).lower()
        if norm_t in seen_keys or (url and url in seen_keys):
            continue
        seen_keys.add(norm_t)
        if url:
            seen_keys.add(url)
        deduped.append(it)

    if not wants_recent:
        return deduped

    # 硬过滤：查「最新/近期/刚出」时，直接淘汰超过 180 天（半年以上）的陈年旧文（如 2020/2022/2023 SEO 旧攻略）
    fresh = [it for it in deduped if it.get("age_days") is None or int(it["age_days"]) <= 180]
    pool = fresh or deduped

    def _score(it: dict[str, Any]) -> float:
        age = it.get("age_days")
        bonus = 60.0 if it.get("official") else 0.0
        # 若标题明确含前瞻/官宣/新式神/上线/公告/爆料，略微加权，压低纯盘点/水视频
        t = str(it.get("title") or "")
        if re.search(r"(?:官宣|前瞻|上线|公告|爆料|实测|新式神|联动|维护更新|发布)", t):
            bonus += 45.0
        if re.search(r"(?:盘点|汇总|大全|排行榜|强度榜)", t):
            bonus -= 35.0
        if age is None:
            return 40.0 + bonus
        age_i = int(age)
        if age_i <= freshness_days:
            return 1000.0 - age_i * 15.0 + bonus
        if age_i <= 45:
            return 650.0 - age_i * 5.0 + bonus
        return max(0.0, 260.0 - age_i) + bonus

    pool.sort(key=_score, reverse=True)
    return pool


def _search_baidu_baike(query: str) -> dict[str, str] | None:
    # 仅在用户直接查单个词条名（短词、无空格、非通用词）时查询百度百科，防止查多词攻略时误召回「阵容」「2024铝材」等无关词条
    q = str(query or "").strip()
    if not q or len(q) > 10 or re.search(r"[\s,，、/]", q):
        return None
    if q.isdigit() or re.fullmatch(r"\d+[年月日级层]?", q):
        return None
    if q in ("阴阳师", "攻略", "技能", "御魂", "测评", "配队", "阵容", "最新式神", "新式神", "式神"):
        return None
    try:
        resp = requests.get(
            "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi",
            params={"scope": 103, "format": "json", "appid": 379020, "bk_key": q, "bk_length": 600},
            headers=BROWSER_HEADERS,
            timeout=6,
        )
        if not resp.ok:
            return None
        data = resp.json()
        if isinstance(data, dict) and data.get("abstract"):
            title = str(data.get("title") or q)
            desc = str(data.get("desc") or "")
            abstract = str(data.get("abstract") or "").strip()
            url = str(data.get("url") or "")
            return {
                "title": f"百度百科：{title}" + (f"（{desc}）" if desc else ""),
                "snippet": abstract[:380],
                "url": url,
            }
    except Exception:
        return None
    return None


_RE_RECENCY_QUERY = re.compile(
    r"(?:最新|近期|最近|刚出|新出|本月|本周|今天|刚刚|新上线|官宣|前瞻|爆料|体验服|体服|下期|新版本|20\d{2}年\d{1,2}月)"
)


def _resolve_active_search_provider(sc: dict[str, Any]) -> str:
    prov = str(sc.get("provider") or "auto").strip().lower()
    key = str(sc.get("apiKey") or "").strip()
    ep = str(sc.get("endpoint") or "").strip()
    if prov == "builtin":
        return "builtin"
    if prov in ("bocha", "tavily", "serper"):
        return prov if key else "builtin"
    if prov == "searxng":
        return "searxng" if ep else "builtin"
    # auto 自动识别
    if key.startswith("tvly-"):
        return "tavily"
    if ep:
        return "searxng"
    if key:
        return "bocha"
    return "builtin"


def web_search(
    query: str,
    *,
    limit: int = 6,
    freshness: str = "auto",
    search_cfg: dict[str, Any] | None = None,
) -> str:
    """多引擎实时联网搜索（支持博查/Tavily/Serper/SearXNG + 内置免费多源时效融合与发布日期硬过滤）。"""
    q = str(query or "").strip()
    if not q:
        return "请提供要搜索的关键词。"

    sc = search_cfg if search_cfg is not None else bot_config.get_search_config()
    freshness_days = int(sc.get("freshnessDays") or 14)
    lim = max(1, min(8, int(limit)))

    f_low = str(freshness or "auto").strip().lower()
    wants_recent = (f_low in ("day", "week", "month")) or (f_low == "auto" and bool(_RE_RECENCY_QUERY.search(q)))
    recency_tag = (
        f_low
        if f_low in ("day", "week", "month")
        else (("week" if freshness_days <= 7 else "month") if wants_recent else "")
    )

    active = _resolve_active_search_provider(sc)
    pro_items: list[dict[str, Any]] = []
    pro_answer = ""
    engine_label = "内置多源时效检索"

    if active == "bocha":
        try:
            pro_items = _search_bocha(q, sc["apiKey"], limit=lim, recency=recency_tag)
            engine_label = "博查 AI 实时搜索"
        except Exception as exc:
            print(f"[search] Bocha fallback to builtin: {exc}", flush=True)
    elif active == "tavily":
        try:
            pro_items, pro_answer = _search_tavily(q, sc["apiKey"], limit=lim, recency=recency_tag)
            engine_label = "Tavily 实时搜索"
        except Exception as exc:
            print(f"[search] Tavily fallback to builtin: {exc}", flush=True)
    elif active == "serper":
        try:
            pro_items = _search_serper(q, sc["apiKey"], limit=lim, recency=recency_tag)
            engine_label = "Google (Serper) 实时搜索"
        except Exception as exc:
            print(f"[search] Serper fallback to builtin: {exc}", flush=True)
    elif active == "searxng":
        try:
            pro_items = _search_searxng(q, sc["endpoint"], limit=lim, recency=recency_tag)
            engine_label = "SearXNG 实时搜索"
        except Exception as exc:
            print(f"[search] SearXNG fallback to builtin: {exc}", flush=True)

    raw_list: list[dict[str, Any]] = list(pro_items)

    # 若未配置专业搜索或专业源结果不足，启用内置免费多源（B 站官方号 + 近 N 天高播实时动态 + 360 网页 + 百科）
    if len(raw_list) < 3:
        baike = _search_baidu_baike(q)
        if baike and not wants_recent:
            baike["date"] = ""
            baike["age_days"] = None
            baike["source"] = "百度百科"
            raw_list.append(baike)

        if wants_recent:
            # 1. 并发拉取 B 站官方号 + 近 N 天一手实测 + 360 多变体网页检索，将最坏串行 45s 压到 ~10s
            bili_days = 2 if f_low == "day" else (min(freshness_days, 7) if f_low == "week" else freshness_days)
            so_recency = "w" if f_low in ("day", "week") else "m"
            alt_q = re.sub(r"20\d{2}年(\d{1,2}月)", r"\1", q)
            alt_q = re.sub(r"最新(?=[\u4e00-\u9fff])", "新", alt_q).strip()
            tasks_to_run: list[Any] = [
                lambda: _search_bili_official(q, days=max(21, bili_days)),
                lambda: _search_bili_fresh(q, days=bili_days, limit=5),
                lambda: _search_so360(q, limit=lim, recency=so_recency),
            ]
            if alt_q and alt_q != q:
                tasks_to_run.append(lambda aq=alt_q: _search_so360(aq, limit=lim, recency=so_recency))
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks_to_run), thread_name_prefix="web-srch") as pool:
                futs = [pool.submit(fn) for fn in tasks_to_run]
                for fut in futs:
                    try:
                        res_part = fut.result(timeout=14)
                        if isinstance(res_part, list):
                            raw_list.extend(res_part)
                    except Exception:
                        pass
            if len(raw_list) < 3:
                raw_list.extend(_search_so360(q, limit=lim))
        else:
            raw_list.extend(_search_so360(q, limit=lim))
            if baike is None and len(raw_list) < 2:
                raw_list.extend(_search_bili_fresh(q, days=90, limit=3))

    items = _rank_and_filter_results(raw_list, wants_recent=wants_recent, freshness_days=freshness_days)

    if not items and not pro_answer:
        return f"联网搜索「{q}」未找到有效结果，请老实告诉用户暂无查到确切资料，不要自行编造。"

    today_s = datetime.now().strftime("%Y-%m-%d")
    lines = [f"【实时联网搜索结果：{q}】（引擎：{engine_label}｜今天：{today_s}）"]
    if pro_answer:
        lines.append(f"【实时速览】{pro_answer[:400]}")
    for idx, it in enumerate(items[: min(lim, 6) + 1], 1):
        d_tag = it.get("date") or "日期未知"
        src_tag = it.get("source") or "网页"
        line = f"{idx}. [{d_tag} · {src_tag}] {it['title']}\n   摘要：{it['snippet'][:220]}"
        if it.get("url"):
            line += f"\n   链接：{it['url']}"
        lines.append(line)
    if wants_recent:
        lines.append(
            "（以上结果已按发布日期从新到旧重排并过滤陈年旧文；回复「最新」问题时若同时出现「刚官宣/前瞻即将上线」和「正式服当前已上线」两类内容，回复里两者都必须明确提到：先报刚官宣的新情报与日期，再给当前已上线最新内容的攻略。如需某条 B 站视频详情可调 analyze_video，网页正文可调 fetch_webpage。）"
        )
    else:
        lines.append("（如需某篇攻略完整正文可调 fetch_webpage，视频详情可调 analyze_video；已足够回答则直接总结结论，切勿脑补。）")
    return "\n".join(lines)[:2900]


def test_search_engine(search_cfg: dict[str, Any], query: str = "阴阳师 最新式神") -> dict[str, Any]:
    """供 Web 面板测试当前配置的实时搜索引擎连通性与返回时效。"""
    t0 = time.time()
    sc = bot_config.get_search_config({"search": search_cfg if isinstance(search_cfg, dict) else {}})
    req_prov = str(sc.get("provider") or "auto").strip().lower()
    if req_prov in ("bocha", "tavily", "serper") and not sc.get("apiKey"):
        return {
            "ok": False,
            "message": f"已选择 {req_prov}，但尚未填写 API Key（也未检测到对应环境变量）。请填写 Key 或切换为「自动/内置免费多源」。",
        }
    if req_prov == "searxng" and not sc.get("endpoint"):
        return {
            "ok": False,
            "message": "已选择 SearXNG，但尚未填写接口地址（例如 http://127.0.0.1:8080/search）。",
        }
    active = _resolve_active_search_provider(sc)
    try:
        q = str(query or "阴阳师 最新式神").strip() or "阴阳师 最新式神"
        if active == "bocha":
            items = _search_bocha(q, sc["apiKey"], limit=4, recency="month")
            label = "博查 AI Search"
        elif active == "tavily":
            items, _ = _search_tavily(q, sc["apiKey"], limit=4, recency="month")
            label = "Tavily Search"
        elif active == "serper":
            items = _search_serper(q, sc["apiKey"], limit=4, recency="month")
            label = "Google (Serper)"
        elif active == "searxng":
            items = _search_searxng(q, sc["endpoint"], limit=4, recency="month")
            label = "SearXNG"
        else:
            fd = int(sc.get("freshnessDays") or 14)
            raw = (
                _search_bili_official(q, days=max(21, fd))
                + _search_bili_fresh(q, days=fd, limit=4)
                + _search_so360(q, limit=4, recency="m")
            )
            items = _rank_and_filter_results(raw, wants_recent=True, freshness_days=fd)
            label = f"内置免费多源（B站官方+近{fd}天实测+360+日期硬过滤）"
        dt = time.time() - t0
        if not items:
            return {"ok": False, "message": f"{label} 连接完成但未返回结果（{dt:.1f}s），请检查网络或密钥。"}
        preview_lines = []
        for idx, it in enumerate(items[:3], 1):
            d_s = it.get("date") or "日期未知"
            src_s = it.get("source") or "网页"
            preview_lines.append(f"{idx}. [{d_s} · {src_s}] {it['title'][:58]}")
        return {
            "ok": True,
            "message": f"{label} 连通正常（{dt:.1f}s，命中 {len(items)} 条）\n" + "\n".join(preview_lines),
        }
    except Exception as exc:
        return {"ok": False, "message": f"搜索引擎测试失败（{active}）：{exc}"}


_BVID_RE = re.compile(r"(?<![0-9A-Za-z])(BV1[0-9A-Za-z]{9})(?![0-9A-Za-z])")
_AVID_RE = re.compile(r"(?<![0-9A-Za-z])av(\d{4,12})(?!\d)", re.I)


def _is_bilibili_video_url(url: str) -> bool:
    low = str(url or "").lower()
    if "b23.tv/" in low:
        return True
    if "bilibili.com/video/" in low or "m.bilibili.com/video/" in low:
        return True
    return False


def _format_duration(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _resolve_bili_ids(url_or_id: str) -> tuple[str, str, str]:
    """解析 BV 号 / av 号 / b23.tv 短链；返回 (bvid, aid, resolved_url)。"""
    raw = str(url_or_id or "").strip()
    m_bv = _BVID_RE.search(raw)
    if m_bv:
        bvid = m_bv.group(1)
        return bvid, "", f"https://www.bilibili.com/video/{bvid}"
    m_av = _AVID_RE.search(raw)
    if m_av:
        aid = m_av.group(1)
        return "", aid, f"https://www.bilibili.com/video/av{aid}"
    if raw.startswith(("http://", "https://")) and "b23.tv/" in raw.lower():
        final_u, _, _, _, err = _safe_http_get(raw, timeout=10, max_bytes=65536)
        if not err and final_u:
            m2 = _BVID_RE.search(final_u)
            if m2:
                return m2.group(1), "", final_u
            m3 = _AVID_RE.search(final_u)
            if m3:
                return "", m3.group(1), final_u
            return "", "", final_u
    return "", "", raw


def _analyze_bilibili_video(bvid: str, aid: str, *, max_chars: int = 4400) -> str:
    bili_headers = {**BROWSER_HEADERS, "Referer": "https://www.bilibili.com/"}
    sess = _get_bili_session()
    params = {"bvid": bvid} if bvid else {"aid": aid}
    try:
        rv = sess.get("https://api.bilibili.com/x/web-interface/view", params=params, headers=bili_headers, timeout=10).json()
    except Exception as exc:
        return f"读取 B 站视频信息失败：{exc}"
    if rv.get("code") != 0 or not isinstance(rv.get("data"), dict):
        return f"B 站接口返回异常（code={rv.get('code')}）：{rv.get('message') or '视频不存在或无法访问'}"

    d = rv["data"]
    bvid = str(d.get("bvid") or bvid)
    aid_num = d.get("aid")
    cid = d.get("cid")
    title = str(d.get("title") or "").strip()
    owner = str((d.get("owner") or {}).get("name") or "未知 UP 主")
    dur = _format_duration(int(d.get("duration") or 0))
    stat = d.get("stat") or {}
    desc = str(d.get("desc") or "").strip()
    pages = d.get("pages") or []

    sources: list[str] = ["视频元数据与简介"]
    lines = [
        f"【B 站视频分析】{title}",
        f"链接：https://www.bilibili.com/video/{bvid}",
        f"UP 主：{owner} | 时长：{dur} | 播放：{stat.get('view', 0):,} | 点赞：{stat.get('like', 0):,} | 收藏：{stat.get('favorite', 0):,} | 投币：{stat.get('coin', 0):,}",
    ]

    # 标签
    try:
        rt = sess.get("https://api.bilibili.com/x/tag/archive/tags", params={"bvid": bvid}, headers=bili_headers, timeout=6).json()
        tags = [str(t.get("tag_name") or "").strip() for t in (rt.get("data") or []) if t.get("tag_name")][:10]
        if tags:
            lines.append("标签：" + " / ".join(tags))
    except Exception:
        pass

    # 分 P 目录
    if isinstance(pages, list) and len(pages) > 1:
        sources.append("分P目录")
        p_titles = [f"P{i}. {p.get('part')}" for i, p in enumerate(pages[:12], 1) if p.get("part")]
        lines.append("【分 P 目录】" + "；".join(p_titles))

    if desc and desc != "-":
        lines.append("【UP 主视频简介】\n" + desc[:1200])

    # CC 字幕（若该视频公开了 CC 字幕则直接抓取完整口播文本）
    has_subtitle = False
    if cid:
        try:
            rp = sess.get(
                "https://api.bilibili.com/x/player/v2",
                params={"bvid": bvid, "cid": cid},
                headers=bili_headers,
                timeout=8,
            ).json()
            subs = (((rp.get("data") or {}).get("subtitle") or {}).get("subtitles") or [])
            for sub in subs:
                surl = str(sub.get("subtitle_url") or "").strip()
                if not surl:
                    continue
                if surl.startswith("//"):
                    surl = "https:" + surl
                _, s_st, _, s_raw, s_err = _safe_http_get(surl, headers=bili_headers, timeout=8, max_bytes=MAX_WEB_BYTES)
                if s_err or s_st >= 400:
                    continue
                sr = json.loads(s_raw.decode("utf-8", errors="replace"))
                body_items = sr.get("body") or []
                spoken = " ".join(str(x.get("content") or "").strip() for x in body_items if x.get("content"))
                if spoken.strip():
                    has_subtitle = True
                    sources.append(f"CC字幕({sub.get('lan_doc') or '字幕'})")
                    lines.append("【视频字幕口播内容】\n" + spoken[:2000])
                    break
        except Exception:
            pass

    # UP 主置顶评论 & 高赞热评（攻略类视频常含 UP 补充图文/课代表省流总结）
    if aid_num:
        try:
            rc = sess.get(
                "https://api.bilibili.com/x/v2/reply",
                params={"type": 1, "oid": aid_num, "sort": 2, "ps": 8},
                headers=bili_headers,
                timeout=8,
            ).json()
            cdata = rc.get("data") or {}
            top_up = ((cdata.get("upper") or {}).get("top") or {})
            top_msg = str(((top_up.get("content") or {}).get("message")) or "").strip() if isinstance(top_up, dict) else ""
            if top_msg:
                sources.append("UP主置顶评论")
                lines.append("【UP 主置顶评论】\n" + top_msg[:600])
            hot_lines: list[str] = []
            for rep in (cdata.get("replies") or [])[:5]:
                if not isinstance(rep, dict):
                    continue
                msg = str(((rep.get("content") or {}).get("message")) or "").strip()
                if not msg or msg == top_msg:
                    continue
                hot_lines.append(f"- ({rep.get('like', 0)}赞) {msg[:240]}")
            if hot_lines:
                sources.append("高赞热评")
                lines.append("【高赞热评 / 课代表总结】\n" + "\n".join(hot_lines))
        except Exception:
            pass

    # 弹幕摘要
    if cid:
        try:
            rd = sess.get(f"https://api.bilibili.com/x/v1/dm/list.so?oid={cid}", headers=bili_headers, timeout=6)
            if rd.ok:
                rd.encoding = "utf-8"
                dms = [html.unescape(x).strip() for x in re.findall(r"<d [^>]+>(.*?)</d>", rd.text) if len(x.strip()) >= 4]
                if dms:
                    sources.append(f"弹幕({len(dms)}条)")
                    seen_dm: list[str] = []
                    for d_txt in dms:
                        if d_txt not in seen_dm:
                            seen_dm.append(d_txt[:60])
                        if len(seen_dm) >= 12:
                            break
                    lines.append("【代表性弹幕】" + " | ".join(seen_dm))
        except Exception:
            pass

    note = (
        f"【信息来源说明】本次已真实读取：{'、'.join(sources)}。"
        + ("" if has_subtitle else "该视频未提供公开 CC 字幕，未直接解析画面与音频，请仅依据上述真实文本总结并坦诚说明，切勿编造画面内容。")
    )
    lines.append(note)
    return "\n".join(lines)[:max_chars]


def analyze_video(url_or_id: str, *, max_chars: int = 4400) -> str:
    """分析网上视频内容（优先深度解析 B 站 BV/av/b23.tv 简介、字幕、置顶与热评；其他平台抓网页正文/元信息）。"""
    raw = str(url_or_id or "").strip()
    if not raw:
        return "请提供视频链接或 B 站 BV 号。"

    bvid, aid, resolved = _resolve_bili_ids(raw)
    if bvid or aid:
        return _analyze_bilibili_video(bvid, aid, max_chars=max_chars)

    if resolved.startswith(("http://", "https://")):
        checked, st_code, _, raw_b, err = _safe_http_get(resolved, timeout=12, max_bytes=MAX_WEB_BYTES)
        if err:
            return f"无法分析视频链接：{err}"
        if st_code >= 400:
            return f"视频页面访问失败（HTTP {st_code}）。"
        try:
            raw_html = raw_b.decode("utf-8", errors="replace")
            # YouTube 公开字幕提取
            if "youtube.com" in checked.lower() or "youtu.be" in checked.lower():
                m_cap = re.search(r'"captionTracks"\s*:\s*\[', raw_html)
                title, body = _extract_html_text(raw_html)
                m_desc = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]+)"', raw_html, re.I)
                desc = html.unescape(m_desc.group(1)) if m_desc else ""
                out = [f"【在线视频分析】{title or checked}", f"链接：{checked}"]
                if desc:
                    out.append("【视频简介】" + desc[:600])
                if m_cap:
                    try:
                        tracks, _ = json.JSONDecoder().raw_decode(raw_html, m_cap.end() - 1)
                        if isinstance(tracks, list) and tracks and isinstance(tracks[0], dict) and tracks[0].get("baseUrl"):
                            _, c_st, _, c_raw, c_err = _safe_http_get(str(tracks[0]["baseUrl"]), timeout=10, max_bytes=MAX_WEB_BYTES)
                            if not c_err and c_st < 400:
                                cap_xml = c_raw.decode("utf-8", errors="replace")
                                cap_txt = " ".join(html.unescape(t) for t in re.findall(r"<text[^>]*>(.*?)</text>", cap_xml, re.S))
                                if cap_txt.strip():
                                    out.append("【视频字幕内容】\n" + cap_txt[:2400])
                    except Exception:
                        pass
                if len(out) <= 2 and body:
                    out.append("【页面提取信息】\n" + body[:1800])
                out.append("（如未获取到完整字幕，请仅依据已提取的标题与简介作答，切勿编造画面内容。）")
                return "\n".join(out)[:max_chars]

            title, body = _extract_html_text(raw_html)
            if len(body) < 260:
                rt, rb = _render_spa_with_browser(checked, raw_html_hint=raw_html)
                if len(rb) > len(body):
                    title, body = rt or title, rb
            if not body:
                return f"未能从视频页面（{checked}）读取到正文或简介，请勿编造内容。"
            return f"【在线视频页面分析】{title}\n链接：{checked}\n【提取内容】\n{body[:max_chars - 200]}\n（仅提取了网页可见简介与评论，未解析视频画面，请勿编造。）"[:max_chars]
        except Exception as exc:
            return f"分析在线视频失败：{exc}"

    return "未识别出有效的视频链接或 B 站 BV 号（如 BV1xxxxxxxxx / https://www.bilibili.com/video/...）。"

