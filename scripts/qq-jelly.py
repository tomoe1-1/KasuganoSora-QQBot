"""把图片揉成果冻，导出 Q 弹 GIF。

优先使用内置纯 Pillow 引擎 scripts/qtan_engine.py（零额外依赖），
若用户自行放置了 Qtan/jelly.py 也可兼容调用。
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import qtan_engine
import web_research

OUT_DIR = ROOT / "logs" / "qtan"
MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024

TRIGGER_RE = re.compile(r"[qQ]\s*弹")
BEAT_RE = re.compile(r"版本\s*(?:二|2|ii)|v\s*2|弹跳", re.I)
IMAGE_URL_RE = re.compile(r"^https?://", re.I)


def wanted(text: str) -> bool:
    return bool(TRIGGER_RE.search(text or ""))


def wants_beat(text: str) -> bool:
    return bool(BEAT_RE.search(text or ""))


def image_urls(attachments: Any) -> list[str]:
    urls: list[str] = []
    if not isinstance(attachments, list):
        return urls
    for att in attachments:
        if not isinstance(att, dict):
            continue
        url = str(att.get("url") or "").strip()
        ctype = str(att.get("content_type") or "").lower()
        if url.startswith("//"):
            url = "https:" + url
        if url and (not ctype or "image" in ctype) and url not in urls:
            urls.append(url)
    return urls


def deep_image_urls(payload: Any) -> list[str]:
    found: list[str] = []

    def add(u: str) -> None:
        u = u.strip()
        if u.startswith("//"):
            u = "https:" + u
        if IMAGE_URL_RE.match(u) and u not in found:
            found.append(u)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("url", "orig_url", "thumb_url", "image_url"):
                val = node.get(key)
                if isinstance(val, str):
                    add(val)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    if isinstance(payload, dict):
        for u in image_urls(payload.get("attachments")):
            add(u)
        if payload.get("msg_elements"):
            walk(payload["msg_elements"])
    return found


def dump_event(data: dict[str, Any]) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "last-event.json"
    safe = {
        "id": data.get("id"),
        "content": str(data.get("content", ""))[:300],
        "attachments": data.get("attachments"),
        "msg_elements_count": len(data.get("msg_elements") or []),
    }
    path.write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _safe_local_image(cand: Path) -> Path | None:
    try:
        rp = cand.resolve()
    except Exception:
        return None
    if not rp.exists() or not rp.is_file():
        return None
    if rp.stat().st_size > MAX_DOWNLOAD_BYTES:
        return None
    allowed_roots = [
        (ROOT / "logs").resolve(),
        (ROOT / "picture").resolve(),
        (ROOT / "表情包").resolve(),
        (ROOT / "runtime" / "napcat").resolve(),
        OUT_DIR.resolve().parent,
    ]
    for base in allowed_roots:
        try:
            rp.relative_to(base)
            return rp
        except ValueError:
            continue
    return None


def _download(url_or_path: str, dest: Path) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    raw = str(url_or_path or "").strip()
    if raw.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(raw)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            raise ValueError("出于安全限制，不允许读取远程 UNC 或外部路径。")
        fpath = urllib.parse.unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:", fpath):
            fpath = fpath[1:]
        safe = _safe_local_image(Path(fpath))
        if safe is not None:
            return safe
        raise ValueError("出于安全限制，不允许读取项目沙箱目录之外的本地图片。")
    # 支持本地路径（CLI 模式或沙箱缓存图）
    if not IMAGE_URL_RE.match(raw):
        safe = _safe_local_image(Path(raw))
        if safe is not None:
            return safe
        raise ValueError("出于安全限制，不允许读取项目沙箱目录之外的本地图片。")

    _, status, _, body, err = web_research._safe_http_get(
        raw,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=25,
        max_bytes=MAX_DOWNLOAD_BYTES,
        fail_on_truncate=True,
    )
    if err:
        raise ValueError(f"下载图片失败或被拦截：{err}")
    if status >= 400 or not body:
        raise ValueError(f"下载图片失败（HTTP {status}）")
    dest.write_bytes(body)
    return dest


def render(source: Path, model: str = "classic") -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now_t = time.time()
    stamp = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now_t))}-{int((now_t % 1) * 1000):03d}"
    out = OUT_DIR / f"qtan-{stamp}.gif"
    return qtan_engine.render_jelly_gif(source, out, model=model)


def generate(url_or_path: str, model: str = "classic") -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    now_t = time.time()
    stamp = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now_t))}-{int((now_t % 1) * 1000):03d}"
    src = _download(url_or_path, OUT_DIR / f"src-{stamp}.img")
    try:
        gif = render(src, model=model)
    finally:
        if src.parent == OUT_DIR and src.name.startswith("src-"):
            try:
                src.unlink(missing_ok=True)
            except Exception:
                pass
    prune()
    return gif


def prune(keep: int = 60) -> None:
    if not OUT_DIR.exists():
        return
    files = sorted(OUT_DIR.glob("qtan-*.gif"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink(missing_ok=True)
        except Exception:
            pass
