"""数据驱动的群聊身份系统。

从 persona/roles.default.json 读取默认身份定义，与 logs/roles.json（兼容旧 logs/luna-roles.json）
中的自定义角色及分群/全局绑定合并，彻底解耦原有的 sisterOpenid / alpha 硬编码。
"""

from __future__ import annotations

import copy
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config

ROOT = SCRIPTS_DIR.parent
CUSTOM_PATH = ROOT / "logs" / "roles.json"
LEGACY_CUSTOM_PATH = ROOT / "logs" / "luna-roles.json"
_LOCK = threading.RLock()
_cache: tuple[str, float, float, dict[str, Any]] = ("", 0.0, 0.0, {})
_custom_cache: tuple[str, float, dict[str, Any]] = ("", -1.0, {})


def _default_path() -> Path:
    return bot_config.persona_dir() / "roles.default.json"


def _custom_path() -> Path:
    if CUSTOM_PATH.exists():
        return CUSTOM_PATH
    if LEGACY_CUSTOM_PATH.exists():
        return LEGACY_CUSTOM_PATH
    return CUSTOM_PATH


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_custom() -> dict[str, Any]:
    global _custom_cache
    cpath = _custom_path()
    key = str(cpath)
    with _LOCK:
        mt = cpath.stat().st_mtime if cpath.exists() else -1.0
        if _custom_cache[0] == key and _custom_cache[1] == mt:
            return copy.deepcopy(_custom_cache[2])
        data = _read_json(cpath)
        if not isinstance(data.get("roles"), dict):
            data["roles"] = {}
        if not isinstance(data.get("assign"), dict):
            data["assign"] = {}
        if not isinstance(data.get("global_assign"), dict):
            data["global_assign"] = {}
        _custom_cache = (key, mt, copy.deepcopy(data))
        return data


def _save_custom(data: dict[str, Any]) -> None:
    global _custom_cache
    with _LOCK:
        CUSTOM_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CUSTOM_PATH.with_name(f"{CUSTOM_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CUSTOM_PATH)
        mt = CUSTOM_PATH.stat().st_mtime if CUSTOM_PATH.exists() else -1.0
        _custom_cache = (str(CUSTOM_PATH), mt, copy.deepcopy(data))


def all_roles() -> dict[str, dict[str, Any]]:
    global _cache
    dpath = _default_path()
    cpath = _custom_path()
    with _LOCK:
        dm = dpath.stat().st_mtime if dpath.exists() else 0.0
        cm = cpath.stat().st_mtime if cpath.exists() else 0.0
        key = f"{dpath}|{cpath}"
        if _cache[0] == key and _cache[1] == dm and _cache[2] == cm:
            return copy.deepcopy(_cache[3])

        merged: dict[str, dict[str, Any]] = {}
        default_data = _read_json(dpath)
        for rid, item in (default_data.get("roles") or {}).items():
            if isinstance(item, dict):
                role = dict(item)
                role.setdefault("id", rid)
                merged[rid] = role

        custom_data = _read_json(cpath)
        for rid, item in (custom_data.get("roles") or {}).items():
            if isinstance(item, dict):
                role = dict(merged.get(rid, {}))
                role.update(item)
                role.setdefault("id", rid)
                merged[rid] = role

        _cache = (key, dm, cm, merged)
        return copy.deepcopy(merged)


def special_role_id() -> str:
    return str(bot_config.load_profile().get("specialRoleId") or "brother").strip()


def special_role() -> dict[str, Any]:
    roles = all_roles()
    srid = special_role_id()
    if srid in roles:
        return dict(roles[srid])
    prof = bot_config.load_profile()
    label = str(prof.get("specialRoleLabel") or "哥哥")
    return {
        "id": srid,
        "name": label,
        "addressAs": str(prof.get("specialAddress") or label),
        "tier": "special",
        "privileged": True,
        "exclusiveGlobal": True,
    }


def resolve(group_id: str, user_id: str, owner_id: str = "") -> dict[str, Any]:
    """解析用户在指定群的身份卡（支持全局特权绑定与分群登记）。"""
    uid = str(user_id or "").strip()
    gid = str(group_id or "").strip()
    if not uid:
        return {}

    owner = str(owner_id or bot_config.get_owner_user_id() or "").strip()
    if owner and uid == owner:
        return special_role()

    roles = all_roles()
    custom = _load_custom()

    # 1. 全局绑定
    g_role_id = str((custom.get("global_assign") or {}).get(uid) or "").strip()
    if g_role_id and g_role_id in roles:
        role = dict(roles[g_role_id])
        if role.get("exclusiveGlobal") and owner and uid != owner:
            return {}
        return role

    # 2. 分群绑定
    gmap = (custom.get("assign") or {}).get(gid) or {}
    if isinstance(gmap, dict):
        entry = gmap.get(uid)
        role_id = ""
        if isinstance(entry, dict):
            role_id = str(entry.get("role") or "").strip()
        elif isinstance(entry, str):
            role_id = entry.strip()
        if role_id and role_id in roles:
            role = dict(roles[role_id])
            if role.get("exclusiveGlobal") and owner and uid != owner:
                return {}
            return role

    return {}


def is_special(role: dict[str, Any] | None) -> bool:
    if not isinstance(role, dict) or not role:
        return False
    return str(role.get("tier") or "").lower() in ("special", "sister") or bool(role.get("privileged"))


# 兼容旧调用名称
is_sister = is_special


def is_privileged(role: dict[str, Any] | None) -> bool:
    if not isinstance(role, dict) or not role:
        return False
    return bool(role.get("privileged"))


def address_as(role: dict[str, Any] | None, fallback: str = "") -> str:
    if isinstance(role, dict) and role:
        return str(role.get("addressAs") or role.get("name") or fallback).strip()
    return fallback


def card_text(role: dict[str, Any] | None) -> str:
    if not isinstance(role, dict) or not role:
        return ""
    prompt = str(role.get("speakerPrompt") or role.get("prompt") or "").strip()
    if prompt:
        return prompt
    name = str(role.get("name") or role.get("addressAs") or "").strip()
    return f"【对方身份】\n对方登记的身份是「{name}」。" if name else ""


def target_card_text(role: dict[str, Any] | None) -> str:
    if not isinstance(role, dict) or not role:
        return ""
    prompt = str(role.get("targetPrompt") or "").strip()
    if prompt:
        return prompt
    name = str(role.get("name") or role.get("addressAs") or "").strip()
    return f"【被 @ 的对象】\n被提到的人身份是「{name}」。" if name else ""


def identity_line(role: dict[str, Any] | None) -> str:
    if not isinstance(role, dict) or not role:
        return ""
    lines = role.get("identityConfirmLines")
    if isinstance(lines, list) and lines:
        return str(lines[0]).strip()
    addr = address_as(role)
    if addr:
        return f"……{addr}，我认得你。"
    return ""


def roster(group_id: str, owner_id: str = "", limit: int = 12) -> str:
    custom = _load_custom()
    roles = all_roles()
    gmap = (custom.get("assign") or {}).get(str(group_id)) or {}
    lines: list[str] = []
    if isinstance(gmap, dict):
        for uid, entry in list(gmap.items())[:limit]:
            rid = entry.get("role") if isinstance(entry, dict) else str(entry or "")
            r = roles.get(str(rid))
            if r:
                lines.append(f"- {r.get('name') or rid}（称呼：{r.get('addressAs') or r.get('name') or rid}）")
    return "\n".join(lines)


def assign_user(group_id: str, user_id: str, role_id: str) -> None:
    if not group_id or not user_id or not role_id:
        return
    with _LOCK:
        data = _load_custom()
        gmap = data.setdefault("assign", {}).setdefault(str(group_id), {})
        gmap[str(user_id)] = {"role": str(role_id), "at": int(time.time())}
        _save_custom(data)


def seed(owner_id: str, groups: list[str] | None = None) -> None:
    """将配置中的特权用户登记到全局与已知群（非侵入式）。"""
    uid = str(owner_id or "").strip()
    if not uid or uid.startswith("YOUR_"):
        return
    srid = special_role_id()
    with _LOCK:
        data = _load_custom()
        changed = False
        if data.setdefault("global_assign", {}).get(uid) != srid:
            data["global_assign"][uid] = srid
            changed = True
        for gid in groups or []:
            if not gid:
                continue
            gmap = data.setdefault("assign", {}).setdefault(str(gid), {})
            if uid not in gmap:
                gmap[uid] = {"role": srid, "at": int(time.time())}
                changed = True
        if changed:
            _save_custom(data)
