"""群内自动防广告与反引流风控（违禁词 / 低等级外链 / 二维码图片检测 + 撤回禁言 + 审计）。"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from PIL import Image

import input_guard
import web_research
from adapters.base import BotAdapter, MessageEvent, NotSupportedError

ROOT = Path(__file__).resolve().parent.parent
GUARD_CFG_PATH = ROOT / "logs" / "group-guard-config.json"
_LOCK = threading.RLock()
_LEVEL_CACHE: dict[tuple[str, str], tuple[int, float]] = {}

DEFAULT_BANNED_KEYWORDS = [
    "兼职刷单",
    "日赚",
    "扫码领红包",
    "免费领皮肤",
    "代充返利",
    "买号卖号",
    "低价出号",
    "加微详聊",
    "加我vx",
    "博彩棋牌",
    "开挂辅助",
    "招打字员",
    "有偿刷单",
]

DEFAULT_SAFE_DOMAINS = [
    "bilibili.com",
    "b23.tv",
    "yys.163.com",
    "ds.163.com",
    "163.com",
    "nga.cn",
    "ngabbs.com",
    "github.com",
    "qq.com",
]

_URL_RE = re.compile(r"(?:https?://[^\s<>\"'\]）)]+|www\.[^\s<>\"'\]）)]+)", re.I)
_AD_CONTACT_RE = re.compile(
    r"(?:(?:加|联系|私聊|详聊|领福利|买号|卖号|代练|代肝|接单).{0,6}(?:vx|v信|微信号?|威信|扣扣|q群|企鹅|\+?v(?![a-z]))|"
    r"(?:vx|v信|微信号?)\s*[:：=]?\s*[A-Za-z0-9_\-]{5,24}|"
    r"jq\.qq\.com|qm\.qq\.com|t\.cn/|dwz\.cn/|url\.cn/)",
    re.I,
)


_CFG_CACHE: tuple[float, dict[str, Any]] = (-1.0, {})


def _load_all() -> dict[str, Any]:
    global _CFG_CACHE
    with _LOCK:
        if not GUARD_CFG_PATH.exists():
            _CFG_CACHE = (-1.0, {})
            return {}
        try:
            mtime = GUARD_CFG_PATH.stat().st_mtime
            if _CFG_CACHE[0] == mtime:
                return copy.deepcopy(_CFG_CACHE[1])
            data = json.loads(GUARD_CFG_PATH.read_text(encoding="utf-8-sig"))
            parsed = data if isinstance(data, dict) else {}
            _CFG_CACHE = (mtime, parsed)
            return copy.deepcopy(parsed)
        except Exception:
            return {}


def _save_all(data: dict[str, Any]) -> None:
    global _CFG_CACHE
    GUARD_CFG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = GUARD_CFG_PATH.with_name(f"{GUARD_CFG_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(GUARD_CFG_PATH)
    try:
        _CFG_CACHE = (GUARD_CFG_PATH.stat().st_mtime, copy.deepcopy(data))
    except Exception:
        _CFG_CACHE = (-1.0, {})


def default_guard_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "autoRecall": True,
        "muteMinutes": 10,
        "blockLinksMaxLevel": 2,
        "blockQrCodeImage": True,
        "notifyOwner": True,
        "bannedKeywords": list(DEFAULT_BANNED_KEYWORDS),
        "safeDomains": list(DEFAULT_SAFE_DOMAINS),
    }


def get_guard_config(group_id: str) -> dict[str, Any]:
    base = default_guard_config()
    raw = _load_all().get(str(group_id))
    if not isinstance(raw, dict):
        return base
    out = dict(base)
    if "enabled" in raw:
        out["enabled"] = bool(raw["enabled"])
    if "autoRecall" in raw:
        out["autoRecall"] = bool(raw["autoRecall"])
    if "muteMinutes" in raw:
        out["muteMinutes"] = max(0, min(43200, int(raw["muteMinutes"] or 0)))
    if "blockLinksMaxLevel" in raw:
        out["blockLinksMaxLevel"] = max(-1, min(100, int(raw["blockLinksMaxLevel"])))
    if "blockQrCodeImage" in raw:
        out["blockQrCodeImage"] = bool(raw["blockQrCodeImage"])
    if "notifyOwner" in raw:
        out["notifyOwner"] = bool(raw["notifyOwner"])
    if isinstance(raw.get("bannedKeywords"), list):
        out["bannedKeywords"] = [str(x).strip() for x in raw["bannedKeywords"] if str(x).strip()]
    if isinstance(raw.get("safeDomains"), list):
        out["safeDomains"] = [str(x).strip().lower() for x in raw["safeDomains"] if str(x).strip()]
    return out


def save_guard_config(group_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    gid = str(group_id or "").strip()
    if not gid:
        return default_guard_config()
    with _LOCK:
        all_cfg = _load_all()
        cur = get_guard_config(gid)
        for key in ("enabled", "autoRecall", "blockQrCodeImage", "notifyOwner"):
            if key in patch:
                cur[key] = bool(patch[key])
        if "muteMinutes" in patch:
            cur["muteMinutes"] = max(0, min(43200, int(patch["muteMinutes"] or 0)))
        if "blockLinksMaxLevel" in patch:
            cur["blockLinksMaxLevel"] = max(-1, min(100, int(patch["blockLinksMaxLevel"])))
        if "bannedKeywords" in patch:
            kws = patch["bannedKeywords"]
            if isinstance(kws, str):
                kws = [k.strip() for k in re.split(r"[\n,，、]+", kws) if k.strip()]
            if isinstance(kws, list):
                cur["bannedKeywords"] = [str(k).strip() for k in kws if str(k).strip()][:120]
        if "safeDomains" in patch:
            doms = patch["safeDomains"]
            if isinstance(doms, str):
                doms = [d.strip().lower() for d in re.split(r"[\n,，、\s]+", doms) if d.strip()]
            if isinstance(doms, list):
                cur["safeDomains"] = [str(d).strip().lower() for d in doms if str(d).strip()][:80]
        all_cfg[gid] = cur
        _save_all(all_cfg)
        return cur


def _is_safe_url(domain: str, path: str, safe_domains: list[str]) -> bool:
    dom = domain.lower().strip(".")
    # qq.com 中显式排除加群推广短链 jq.qq.com / qm.qq.com
    if dom in ("jq.qq.com", "qm.qq.com"):
        return False
    for sd in safe_domains:
        s = sd.lower().strip(".")
        if not s:
            continue
        if dom == s or dom.endswith("." + s):
            return True
    return False


def _match_finder_ratio(counts: list[int]) -> bool:
    """检查 5 段连续游程长度是否符合二维码定位框 1:1:3:1:1 比例。"""
    total = sum(counts)
    if total < 7:
        return False
    unit = total / 7.0
    if unit < 1.0:
        return False
    tol = unit * 0.52
    return (
        abs(counts[0] - unit) <= tol
        and abs(counts[1] - unit) <= tol
        and abs(counts[2] - 3.0 * unit) <= tol * 1.65
        and abs(counts[3] - unit) <= tol
        and abs(counts[4] - unit) <= tol
    )


def _vertical_cross_check(bw: list[list[int]], cx: int, cy: int, expected_unit: float) -> bool:
    h = len(bw)
    if cy < 0 or cy >= h or bw[cy][cx] != 1:
        return False
    # 向上统计中心黑、白、外黑
    i = cy
    c_mid = 0
    while i >= 0 and bw[i][cx] == 1:
        c_mid += 1
        i -= 1
    c_up_w = 0
    while i >= 0 and bw[i][cx] == 0:
        c_up_w += 1
        i -= 1
    c_up_b = 0
    while i >= 0 and bw[i][cx] == 1:
        c_up_b += 1
        i -= 1
    # 向下统计中心黑、白、外黑
    j = cy + 1
    while j < h and bw[j][cx] == 1:
        c_mid += 1
        j += 1
    c_dn_w = 0
    while j < h and bw[j][cx] == 0:
        c_dn_w += 1
        j += 1
    c_dn_b = 0
    while j < h and bw[j][cx] == 1:
        c_dn_b += 1
        j += 1
    counts = [c_up_b, c_up_w, c_mid, c_dn_w, c_dn_b]
    if min(counts) <= 0:
        return False
    if not _match_finder_ratio(counts):
        return False
    v_unit = sum(counts) / 7.0
    return abs(v_unit - expected_unit) <= max(1.5, expected_unit * 0.45)


def detect_qr_in_image(source: Path | bytes) -> bool:
    """纯 Pillow 轻量二维码定位框（1:1:3:1:1 三个回字标）检测器。"""
    try:
        if isinstance(source, Path):
            im = Image.open(source)
        else:
            im = Image.open(io.BytesIO(source))
        with im:
            gray = im.convert("L")
            w, h = gray.size
            if w < 36 or h < 36:
                return False
            # 缩放到适合扫描的尺寸，保持速度 < 25ms
            max_dim = 320
            if max(w, h) > max_dim:
                scale = max_dim / float(max(w, h))
                gray = gray.resize((max(36, int(w * scale)), max(36, int(h * scale))), Image.Resampling.BILINEAR)
            w, h = gray.size
            px = gray.tobytes()
    except Exception:
        return False

    # 自适应全局亮度均值阈值（二维码高对比度场景稳定）
    avg = sum(px) / float(len(px))
    thresh = max(70, min(185, int(avg * 0.88)))
    bw = [[1 if px[y * w + x] < thresh else 0 for x in range(w)] for y in range(h)]

    hits: list[tuple[float, float, float]] = []
    step = 2 if h > 140 else 1
    for y in range(0, h, step):
        row = bw[y]
        runs: list[tuple[int, int, int]] = []  # (val, start, length)
        cur = row[0]
        start = 0
        for x in range(1, w):
            if row[x] != cur:
                runs.append((cur, start, x - start))
                cur = row[x]
                start = x
        runs.append((cur, start, w - start))

        for k in range(len(runs) - 4):
            if runs[k][0] != 1:
                continue
            counts = [runs[k + t][2] for t in range(5)]
            if _match_finder_ratio(counts):
                cx = runs[k + 2][1] + counts[2] // 2
                unit = sum(counts) / 7.0
                if _vertical_cross_check(bw, cx, y, unit):
                    hits.append((float(cx), float(y), unit))

    if len(hits) < 3:
        return False

    # 按位置聚类成独立定位框中心
    clusters: list[list[tuple[float, float, float]]] = []
    for cx, cy, u in hits:
        merged = False
        for cl in clusters:
            mx = sum(p[0] for p in cl) / len(cl)
            my = sum(p[1] for p in cl) / len(cl)
            mu = sum(p[2] for p in cl) / len(cl)
            if abs(cx - mx) <= max(6.0, mu * 3.5) and abs(cy - my) <= max(6.0, mu * 3.5):
                cl.append((cx, cy, u))
                merged = True
                break
        if not merged:
            clusters.append([(cx, cy, u)])

    # 筛选有效定位框（尺寸相近的 3 个及以上构成二维码三角顶点）
    centers = [
        (sum(p[0] for p in cl) / len(cl), sum(p[1] for p in cl) / len(cl), sum(p[2] for p in cl) / len(cl), len(cl))
        for cl in clusters
        if len(cl) >= 2
    ]
    if len(centers) < 3:
        return False

    # 校验至少存在 3 个模块宽度相近、彼此有合理间距的定位框
    for i in range(len(centers)):
        x1, y1, u1, _ = centers[i]
        compatible = 1
        for j in range(len(centers)):
            if i == j:
                continue
            x2, y2, u2, _ = centers[j]
            dist = ((x1 - x2) ** 2 + (y1 - y2) ** 2) ** 0.5
            if dist >= max(14.0, u1 * 7.0) and abs(u1 - u2) <= max(1.8, max(u1, u2) * 0.4):
                compatible += 1
        if compatible >= 3:
            return True
    return False


def _query_member_level(adapter: BotAdapter | None, group_id: str, user_id: str) -> int | None:
    if adapter is None or not group_id or not user_id:
        return None
    key = (str(group_id), str(user_id))
    now = time.time()
    with _LOCK:
        cached = _LEVEL_CACHE.get(key)
    if cached and now - cached[1] < 300:
        return cached[0]
    try:
        info = adapter.get_group_member_info(group_id, user_id, no_cache=False)
        if isinstance(info, dict) and info.get("level") is not None:
            m_num = re.search(r"\d+", str(info.get("level") or ""))
            lv = int(m_num.group(0)) if m_num else 0
            with _LOCK:
                if len(_LEVEL_CACHE) > 4000:
                    _LEVEL_CACHE.clear()
                _LEVEL_CACHE[key] = (lv, now)
            return lv
    except (NotSupportedError, Exception):
        pass
    return None


def inspect_text(
    group_id: str,
    text: str,
    *,
    member_level: int | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str, str]:
    """检查消息文本是否命中防广告规则；返回 (是否命中, 规则类型, 说明)。"""
    gcfg = cfg if cfg is not None else get_guard_config(group_id)
    if not gcfg.get("enabled"):
        return False, "", ""

    body = input_guard.normalize(str(text or ""))
    if not body:
        return False, "", ""
    low = body.lower()

    # 1. 违禁广告关键词（所有普通成员均拦截）
    for kw in gcfg.get("bannedKeywords") or []:
        k = str(kw).strip().lower()
        if k and k in low:
            return True, "banned_keyword", f"命中违禁广告词「{kw}」"

    # 2. 低等级成员外链与引流联系方式拦截
    max_lv = int(gcfg.get("blockLinksMaxLevel", 2))
    is_low_lv = max_lv >= 0 and (member_level is not None and member_level <= max_lv)
    if is_low_lv:
        safe_doms = gcfg["safeDomains"] if isinstance(gcfg.get("safeDomains"), list) else DEFAULT_SAFE_DOMAINS
        for m in _URL_RE.finditer(body):
            raw_u = m.group(0).rstrip(".,，。!！?？")
            parse_target = raw_u if raw_u.lower().startswith(("http://", "https://")) else f"http://{raw_u}"
            parsed_u = urllib.parse.urlparse(parse_target)
            dom = (parsed_u.hostname or "").strip().lower()
            path = parsed_u.path or ""
            if dom and not _is_safe_url(dom, path, safe_doms):
                return True, "low_level_link", f"低等级(LV{member_level})发送未白名单外链({dom})"
        if _AD_CONTACT_RE.search(body):
            return True, "low_level_contact", f"低等级(LV{member_level})发送引流联系方式/群链接"

    return False, "", ""


def check_and_enforce(
    adapter: BotAdapter,
    event: MessageEvent,
    *,
    is_authorized: bool,
    owner_id: str = "",
) -> dict[str, Any] | None:
    """对普通群成员的消息执行实时防广告检测、撤回、禁言、审计与通知。

    特权身份（哥哥/群主/管理员/机器人自身）100% 豁免。
    返回 None 表示放行；返回 dict 表示已拦截并处置。
    """
    if event.scene != "group" or not event.group_id:
        return None
    if is_authorized:
        return None
    if str(event.sender_role or "").lower() in ("owner", "admin"):
        return None
    if event.user_id and (event.user_id == event.bot_id or (owner_id and event.user_id == owner_id)):
        return None

    gid = event.group_id
    gcfg = get_guard_config(gid)
    if not gcfg.get("enabled"):
        return None

    text = event.clean_text or event.raw_text or ""
    if event.raw_text and event.raw_text != text:
        combined_text = f"{text}\n{event.raw_text}"
    else:
        combined_text = text

    # 先查不依赖成员等级的违禁广告词，避免白打一次网络 RPC
    hit, rule_type, reason = inspect_text(gid, combined_text, member_level=None, cfg=gcfg)

    max_lv = int(gcfg.get("blockLinksMaxLevel", 2))
    member_lv: int | None = None
    if not hit and max_lv >= 0:
        norm_text = input_guard.normalize(combined_text)
        need_level = (
            bool(_URL_RE.search(norm_text))
            or bool(_AD_CONTACT_RE.search(norm_text))
            or (bool(event.image_urls) and bool(gcfg.get("blockQrCodeImage")))
        )
        if need_level:
            member_lv = _query_member_level(adapter, gid, event.user_id)
            hit, rule_type, reason = inspect_text(gid, combined_text, member_level=member_lv, cfg=gcfg)

    # 2. 低等级成员二维码图片检测
    if not hit and event.image_urls and gcfg.get("blockQrCodeImage") and max_lv >= 0:
        if member_lv is not None and member_lv <= max_lv:
            allowed_roots = [(ROOT / "logs").resolve(), (ROOT / "runtime" / "napcat").resolve()]
            for url in event.image_urls[:2]:
                try:
                    if url.startswith(("http://", "https://")):
                        _, status, _, img_bytes, err = web_research._safe_http_get(
                            url, timeout=6, max_bytes=5 * 1024 * 1024, fail_on_truncate=True
                        )
                        if not err and status < 400 and img_bytes and detect_qr_in_image(img_bytes):
                            hit = True
                            rule_type = "low_level_qrcode"
                            reason = f"低等级(LV{member_lv})发送疑似推广二维码图片"
                            break
                    elif url.lower().startswith("file://"):
                        parsed_f = urllib.parse.urlparse(url)
                        if parsed_f.netloc and parsed_f.netloc.lower() != "localhost":
                            continue
                        fpath = urllib.parse.unquote(parsed_f.path or "")
                        if re.match(r"^/[A-Za-z]:", fpath):
                            fpath = fpath[1:]
                        local_p = Path(fpath).resolve()
                        in_sandbox = False
                        for base in allowed_roots:
                            try:
                                local_p.relative_to(base)
                                in_sandbox = True
                                break
                            except ValueError:
                                continue
                        if in_sandbox and local_p.exists() and local_p.is_file() and detect_qr_in_image(local_p):
                            hit = True
                            rule_type = "low_level_qrcode"
                            reason = f"低等级(LV{member_lv})发送疑似推广二维码图片"
                            break
                except Exception:
                    continue

    if not hit:
        return None

    recalled = False
    muted = False
    if gcfg.get("autoRecall", True) and event.message_id:
        try:
            adapter.recall_message(gid, event.message_id)
            recalled = True
        except Exception:
            pass

    mute_min = int(gcfg.get("muteMinutes") or 0)
    if mute_min > 0 and event.user_id:
        try:
            adapter.mute_member(gid, event.user_id, mute_min)
            muted = True
        except Exception:
            pass

    who = event.sender_name or event.user_id or "某成员"
    actions: list[str] = []
    if recalled:
        actions.append("已撤回消息")
    if muted:
        actions.append(f"已禁言 {mute_min} 分钟")
    act_txt = "、".join(actions) if actions else "已记录预警"

    try:
        import tool_registry

        tool_registry.record_audit(
            gid,
            f"guard:{who}({event.user_id})",
            f"anti_ad:{rule_type}",
            f"{reason} -> {act_txt}",
            ok=True,
        )
    except Exception:
        pass

    notice = f"哥哥，穹拦截了一条疑似广告消息：{who}({event.user_id}) — {reason}（{act_txt}）。"
    if gcfg.get("notifyOwner", True):
        try:
            adapter.send_group_text(gid, notice, at_user=owner_id or None)
        except Exception:
            pass

    return {
        "rule": rule_type,
        "reason": reason,
        "recalled": recalled,
        "muted": muted,
        "notice": notice,
    }
