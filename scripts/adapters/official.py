"""QQ 官方开放平台 Bot API 适配器。"""

from __future__ import annotations

import importlib.util
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .base import (
    AdapterCaps,
    BotAdapter,
    BotEvent,
    BotJoinGroupEvent,
    GroupState,
    MemberJoinEvent,
    Mention,
    MessageEvent,
    SendResult,
)

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
MENTION_TAG_RE = re.compile(r"<@!?([0-9A-Za-z_-]{5,})>")
STRIP_MENTION_RE = re.compile(r"<@!?[^>]+>")
AT_PREFIX_RE = re.compile(r"(?:^|\s)@\S+")
IMAGE_URL_RE = re.compile(r"^https?://", re.I)


def _load_qq_group_module():
    path = SCRIPTS_DIR / "qq-group.py"
    spec = importlib.util.spec_from_file_location("qq_group_transport", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _extract_quote_text(data: dict[str, Any], limit: int = 300) -> str:
    elements = data.get("msg_elements")
    if not isinstance(elements, list) or not elements:
        return ""
    current = STRIP_MENTION_RE.sub("", str(data.get("content") or "")).strip()
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            val = node.get("content")
            if isinstance(val, str):
                text = STRIP_MENTION_RE.sub("", val).strip()
                if text and text != current and text not in found:
                    found.append(text)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(elements)
    if not found:
        return ""
    return "\n".join(found)[:limit]


def _extract_image_urls(data: dict[str, Any]) -> tuple[list[str], list[str]]:
    inline: list[str] = []
    for att in data.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        url = str(att.get("url") or "").strip()
        ctype = str(att.get("content_type") or "").lower()
        if url and (not ctype or ctype.startswith("image") or "image" in ctype):
            if url.startswith("//"):
                url = "https:" + url
            if IMAGE_URL_RE.match(url) and url not in inline:
                inline.append(url)

    deep: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("url", "orig_url", "thumb_url", "image_url"):
                val = node.get(key)
                if isinstance(val, str):
                    u = val.strip()
                    if u.startswith("//"):
                        u = "https:" + u
                    if IMAGE_URL_RE.match(u) and u not in inline and u not in deep:
                        deep.append(u)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    if data.get("msg_elements"):
        walk(data.get("msg_elements"))
    return inline, deep


_TOKEN_ERR_RE = re.compile(r"(?:\bHTTP\s*401\b|\b11244\b|\b40011027\b|invalid[_\s]+token|token\s+expired|access[_\s]*token)", re.I)


def _is_token_error(exc: Exception) -> bool:
    return bool(_TOKEN_ERR_RE.search(str(exc)))


class OfficialQQAdapter(BotAdapter):
    protocol = "official"
    caps = AdapterCaps(
        markdown=True,
        keyboard=True,
        avatars=False,
        forum=True,
        passive_seq=True,
        all_group_msgs=False,
    )

    def __init__(self, app_id: str, client_secret: str) -> None:
        super().__init__()
        if not app_id or not client_secret or app_id.startswith("YOUR_"):
            raise ValueError("QQ 官方模式需要配置有效的 official.appId 与 official.clientSecret")
        self.app_id = app_id
        self.client_secret = client_secret
        self._mod = _load_qq_group_module()
        self._token_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._token = ""
        self._token_ts = 0.0
        self._state_cache: dict[str, tuple[float, float, GroupState]] = {}  # (ts, ttl, state)
        self._ws = None
        self._stop = False

    def get_token(self, force: bool = False) -> str:
        with self._token_lock:
            now = time.time()
            if not force and self._token and (now - self._token_ts) < 1500:
                return self._token
            self._token = self._mod.get_access_token(self.app_id, self.client_secret)
            self._token_ts = now
            return self._token

    def _call_with_retry(self, fn, *args, **kwargs):
        token = self.get_token()
        try:
            return fn(token, *args, **kwargs)
        except Exception as exc:
            if _is_token_error(exc):
                token = self.get_token(force=True)
                return fn(token, *args, **kwargs)
            raise

    def iter_events(self) -> Iterator[BotEvent]:
        while not self._stop:
            ws = None
            try:
                token = self.get_token(force=True)
                gateway_url, shards = self._mod.get_gateway(token)
                ws, interval, last_seq = self._mod.open_gateway(
                    gateway_url, token, shards, self._mod.GROUP_INTENTS
                )
                self._ws = ws
                ws.settimeout(1.0)
                last_hb = time.time()
                print("[adapter:official] QQ 官方网关已连接", flush=True)

                while not self._stop:
                    now = time.time()
                    if now - last_hb >= interval:
                        ws.send(json.dumps({"op": 1, "d": last_seq}))
                        last_hb = now
                    if now - self._token_ts >= 1500:
                        try:
                            self.get_token(force=True)
                        except Exception as exc:
                            print(f"[adapter:official] token refresh warn: {exc}", flush=True)

                    try:
                        raw_msg = ws.recv()
                    except TimeoutError:
                        continue
                    except Exception as exc:
                        if "timed out" in str(exc).lower():
                            continue
                        raise

                    if not raw_msg:
                        print("[adapter:official] gateway closed (EOF), reconnecting", flush=True)
                        break
                    payload = json.loads(raw_msg)
                    if payload.get("s") is not None:
                        last_seq = payload["s"]
                    op = payload.get("op")
                    if op in (7, 9):
                        print(f"[adapter:official] gateway op={op}, reconnecting", flush=True)
                        break
                    if op != 0:
                        continue

                    event_type = payload.get("t", "")
                    event_id = str(payload.get("id") or "").strip() or None
                    data = payload.get("d") or {}
                    if event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE", "GROUP_MEMBER_ADD", "GROUP_ADD_ROBOT"):
                        author = data.get("author") if isinstance(data.get("author"), dict) else {}
                        uid_short = str(author.get("member_openid") or data.get("member_openid") or "")[:10]
                        txt_preview = str(data.get("content") or "").replace("\n", " ")[:40]
                        print(f"[adapter:official] event={event_type} user={uid_short} text={txt_preview!r}", flush=True)
                    ev = self._parse_event(event_type, data, event_id=event_id)
                    if ev is not None:
                        yield ev
            except Exception as exc:
                if self._stop:
                    break
                print(f"[adapter:official] gateway error: {exc}; retry in 5s", flush=True)
                time.sleep(5)
            finally:
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                self._ws = None

    def _parse_event(self, event_type: str, data: dict[str, Any], event_id: str | None = None) -> BotEvent | None:
        if event_type == "GROUP_ADD_ROBOT":
            gid = str(data.get("group_openid") or "").strip()
            return BotJoinGroupEvent(protocol=self.protocol, group_id=gid, raw=data) if gid else None

        if event_type == "GROUP_MEMBER_ADD":
            gid = str(data.get("group_openid") or "").strip()
            uid = str(data.get("member_openid") or data.get("op_member_openid") or "").strip()
            if gid and uid:
                return MemberJoinEvent(
                    protocol=self.protocol,
                    group_id=gid,
                    user_id=uid,
                    sender_name="",
                    event_id=event_id,
                    raw=data,
                )
            return None

        if event_type not in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            return None

        gid = str(data.get("group_openid") or "").strip()
        if not gid:
            return None
        author = data.get("author") or {}
        uid = str(author.get("member_openid") or author.get("id") or "").strip()
        msg_id = str(data.get("id") or "").strip()
        raw_text = str(data.get("content") or "")
        state = self.get_group_state(gid)
        bot_id = state.bot_id

        mentions: list[Mention] = []
        seen_uids: set[str] = set()
        for item in data.get("mentions") or []:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("member_openid") or item.get("id") or "").strip()
            if not mid or mid in seen_uids:
                continue
            seen_uids.add(mid)
            mname = str(item.get("username") or item.get("card") or "").strip()
            mentions.append(Mention(user_id=mid, name=mname, is_bot=(bool(bot_id) and mid == bot_id)))

        for mid in MENTION_TAG_RE.findall(raw_text):
            if mid not in seen_uids:
                seen_uids.add(mid)
                mentions.append(Mention(user_id=mid, name="", is_bot=(bool(bot_id) and mid == bot_id)))

        is_direct = event_type == "GROUP_AT_MESSAGE_CREATE"
        is_at_bot = is_direct or any(m.is_bot for m in mentions)

        cleaned = STRIP_MENTION_RE.sub("", raw_text)
        cleaned = AT_PREFIX_RE.sub(" ", cleaned).strip()

        role = str(author.get("member_role") or "member").lower()
        if role not in ("owner", "admin", "member"):
            role = "member"

        inline_imgs, reply_imgs = _extract_image_urls(data)
        reply_text = _extract_quote_text(data)

        return MessageEvent(
            protocol=self.protocol,
            scene="group",
            group_id=gid,
            user_id=uid,
            bot_id=bot_id,
            message_id=msg_id,
            raw_text=raw_text,
            clean_text=cleaned,
            is_at_bot=is_at_bot,
            is_direct_at_event=is_direct,
            mentions=mentions,
            sender_name=str(author.get("username") or author.get("card") or "").strip(),
            sender_role=role,
            image_urls=inline_imgs,
            reply_id=None,
            reply_text=reply_text,
            reply_image_urls=reply_imgs,
            raw=data,
        )

    def send_group_text(
        self,
        group_id: str,
        text: str,
        *,
        reply_to: str | None = None,
        at_user: str | None = None,
        at_users: list[str] | None = None,
        event_id: str | None = None,
        seq: int = 1,
    ) -> SendResult:
        targets = [u for u in (at_users or []) if u] or ([at_user] if at_user else [])
        prefix = " ".join(f"<@{u}>" for u in targets)
        body = f"{prefix} {text}" if prefix else text
        res = self._call_with_retry(
            self._mod.send_group_message,
            group_id,
            body,
            msg_id=reply_to,
            msg_seq=seq,
            event_id=event_id,
        )
        mid = str((res or {}).get("id") or "")
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw=res or {})

    def send_group_image(
        self,
        group_id: str,
        path: Path,
        file_name: str | None = None,
        *,
        reply_to: str | None = None,
        keyboard: dict[str, Any] | None = None,
        seq: int = 1,
    ) -> SendResult:
        fname = file_name or path.name
        try:
            res = self._call_with_retry(
                self._mod.send_group_image,
                group_id,
                path,
                fname,
                msg_id=reply_to,
                msg_seq=seq,
                keyboard=keyboard,
            )
        except Exception as exc:
            if keyboard is not None:
                print(f"[adapter:official] image with keyboard failed ({exc}), retry without keyboard", flush=True)
                res = self._call_with_retry(
                    self._mod.send_group_image,
                    group_id,
                    path,
                    fname,
                    msg_id=reply_to,
                    msg_seq=seq,
                    keyboard=None,
                )
            else:
                raise
        mid = str((res or {}).get("id") or "")
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw=res or {})

    def send_group_file(
        self,
        group_id: str,
        path: Path,
        file_name: str | None = None,
    ) -> SendResult:
        fname = file_name or path.name
        res = self._call_with_retry(self._mod.send_group_file, group_id, path, fname)
        mid = str((res or {}).get("id") or "")
        return SendResult(message_id=mid, raw=res or {})

    def send_group_markdown(
        self,
        group_id: str,
        markdown: str,
        *,
        keyboard: dict[str, Any] | None = None,
        reply_to: str | None = None,
        at_user: str | None = None,
        event_id: str | None = None,
        fallback_text: str | None = None,
        seq: int = 1,
    ) -> SendResult:
        content = f"<qqbot-at-user id=\"{at_user}\" /> {markdown}" if at_user else markdown
        res = self._call_with_retry(
            self._mod.send_group_markdown,
            group_id,
            content,
            keyboard=keyboard,
            msg_id=reply_to,
            msg_seq=seq,
            event_id=event_id,
        )
        mid = str((res or {}).get("id") or "")
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw=res or {})

    def send_private_text(
        self,
        user_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> SendResult:
        res = self._call_with_retry(
            self._mod.send_user_message, user_id, text, msg_id=reply_to
        )
        mid = str((res or {}).get("id") or "")
        return SendResult(message_id=mid, raw=res or {})

    def recall_message(self, group_id: str, message_id: str) -> dict[str, Any]:
        return self._call_with_retry(self._mod.recall_group_message, group_id, message_id) or {}

    def mute_member(self, group_id: str, user_id: str, minutes: int = 10) -> dict[str, Any]:
        return self._call_with_retry(
            self._mod.mute_group_member, group_id, user_id, minutes=minutes
        ) or {}

    def get_group_name(self, group_id: str) -> str:
        try:
            res = self._call_with_retry(
                lambda tk: self._mod.group_request("GET", f"/v2/groups/{group_id}/info", tk)
            )
            if isinstance(res, dict):
                return str(res.get("group_name") or res.get("name") or "").strip()
        except Exception:
            pass
        return ""

    def get_group_state(self, group_id: str) -> GroupState:
        now = time.time()
        with self._state_lock:
            cached = self._state_cache.get(group_id)
            if cached:
                if len(cached) == 3:
                    ts, ttl, st_val = cached
                else:
                    ts, st_val = cached
                    ttl = 600.0
                if (now - ts) < ttl:
                    return st_val
        try:
            res = self._call_with_retry(
                lambda tk: self._mod.group_request("GET", f"/v2/groups/{group_id}/bot_state", tk)
            )
            if isinstance(res, dict):
                setting = str(res.get("recv_msg_setting") or "").lower()
                st = GroupState(
                    bot_id=str(res.get("member_openid") or "").strip(),
                    recv_all=(setting in ("all", "receive_all", "1", "true")),
                    allow_proactive=bool(res.get("allow_proactive_msg", res.get("allow_proactive", False))),
                    raw=res,
                )
                with self._state_lock:
                    if len(self._state_cache) > 500:
                        self._state_cache.clear()
                    self._state_cache[group_id] = (now, 600.0, st)
                return st
        except Exception:
            pass
        # 失败时做 60 秒负缓存，避免故障接口持续卡死网关心跳循环
        empty_st = GroupState()
        with self._state_lock:
            self._state_cache[group_id] = (now, 60.0, empty_st)
        return empty_st

    def close(self) -> None:
        self._stop = True
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
