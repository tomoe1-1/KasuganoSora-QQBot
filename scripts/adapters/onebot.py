"""OneBot v11 协议适配器（兼容 NapCatQQ / LLOneBot / Lagrange.OneBot）。

支持：
- 正向 WebSocket 接收事件（ws://127.0.0.1:3001）
- HTTP API 调用（http://127.0.0.1:3000），若未配置 httpUrl 则自动走 WS echo RPC
- 同时解析 OneBot 数组消息段与 CQ 码字符串
- 支持引用消息回查（get_msg 获取引用文字与图片）、本地图片/GIF base64 直发、
  群成员禁言、消息撤回、以及 QQ 头像 URL 获取（可直接 /Q弹 @某人）
"""

from __future__ import annotations

import base64
import html
import json
import re
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Iterator

import requests
import websocket

from .base import (
    AdapterCaps,
    BotAdapter,
    BotEvent,
    BotJoinGroupEvent,
    GroupFileUploadEvent,
    GroupJoinRequestEvent,
    GroupState,
    MemberJoinEvent,
    RecallEvent,
    Mention,
    MessageEvent,
    NotSupportedError,
    SendResult,
)

CQ_CODE_RE = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,([^\]]*))?\]")
FACE_TAG_RE = re.compile(r"\[face:(\d{1,4})\]")


def _text_to_segments(text: str) -> list[dict[str, Any]]:
    """将含 [face:ID] 标记的文本拆分为 OneBot v11 text + face 消息段。"""
    segs: list[dict[str, Any]] = []
    pos = 0
    for m in FACE_TAG_RE.finditer(text or ""):
        if m.start() > pos:
            chunk = text[pos : m.start()]
            if chunk:
                segs.append({"type": "text", "data": {"text": chunk}})
        segs.append({"type": "face", "data": {"id": m.group(1)}})
        pos = m.end()
    if pos < len(text or ""):
        tail = text[pos:]
        if tail:
            segs.append({"type": "text", "data": {"text": tail}})
    return segs or [{"type": "text", "data": {"text": text}}]


def _unescape_cq(text: str) -> str:
    return (
        text.replace("&#91;", "[")
        .replace("&#93;", "]")
        .replace("&#44;", ",")
        .replace("&amp;", "&")
    )


def parse_cq_segments(raw: str) -> list[dict[str, Any]]:
    """将 CQ 码字符串解析为标准 OneBot v11 segment 列表。"""
    segments: list[dict[str, Any]] = []
    pos = 0
    for match in CQ_CODE_RE.finditer(raw):
        if match.start() > pos:
            plain = _unescape_cq(raw[pos : match.start()])
            if plain:
                segments.append({"type": "text", "data": {"text": plain}})
        seg_type = match.group(1).strip().lower()
        params_str = match.group(2) or ""
        data: dict[str, str] = {}
        if params_str:
            for item in params_str.split(","):
                if "=" in item:
                    k, v = item.split("=", 1)
                    data[k.strip()] = _unescape_cq(v.strip())
        segments.append({"type": seg_type, "data": data})
        pos = match.end()
    if pos < len(raw):
        tail = _unescape_cq(raw[pos:])
        if tail:
            segments.append({"type": "text", "data": {"text": tail}})
    return segments


def normalize_segments(message: Any, raw_message: str = "") -> list[dict[str, Any]]:
    if isinstance(message, list):
        return [s for s in message if isinstance(s, dict)]
    if isinstance(message, str) and message:
        return parse_cq_segments(message)
    if raw_message:
        return parse_cq_segments(raw_message)
    return []


class OneBotV11Adapter(BotAdapter):
    protocol = "onebot"
    caps = AdapterCaps(
        markdown=False,
        keyboard=False,
        avatars=True,
        forum=False,
        passive_seq=False,
        all_group_msgs=True,
    )

    def __init__(
        self,
        ws_url: str = "ws://127.0.0.1:3001",
        http_url: str = "",
        access_token: str = "",
        self_id: str = "",
    ) -> None:
        super().__init__()
        self.ws_url = ws_url.strip()
        self.http_url = http_url.strip().rstrip("/")
        self.access_token = access_token.strip()
        self.self_id = self_id.strip()
        self._session = requests.Session()
        self._ws: websocket.WebSocket | None = None
        self._ws_lock = threading.Lock()
        self._echo_lock = threading.Lock()
        self._pending_echo: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._http_down_until = 0.0
        self._stop = False
        self._group_names: dict[str, str] = {}

    def _headers(self) -> dict[str, str]:
        if self.access_token:
            return {"Authorization": f"Bearer {self.access_token}"}
        return {}

    def _ws_endpoint(self) -> str:
        if not self.access_token or "access_token=" in self.ws_url:
            return self.ws_url
        sep = "&" if "?" in self.ws_url else "?"
        return f"{self.ws_url}{sep}access_token={urllib.parse.quote(self.access_token, safe='')}"

    def _abort_pending_echoes(self, reason: str) -> None:
        with self._echo_lock:
            pending = list(self._pending_echo.items())
            self._pending_echo.clear()
        for _, (ev, box) in pending:
            box["error"] = reason
            ev.set()

    def call_action(self, action: str, params: dict[str, Any] | None = None, timeout: int = 20) -> dict[str, Any]:
        params = params or {}
        if self.http_url and (time.time() >= self._http_down_until or self._ws is None):
            url = f"{self.http_url}/{action.lstrip('/')}"
            try:
                resp = self._session.post(
                    url,
                    headers=self._headers(),
                    json=params,
                    timeout=timeout,
                )
                resp.raise_for_status()
                payload = resp.json()
                self._http_down_until = 0.0
                if isinstance(payload, dict) and payload.get("status") == "failed":
                    raise RuntimeError(f"OneBot action {action} failed: {payload}")
                return payload if isinstance(payload, dict) else {}
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                if self._ws is None:
                    raise
                # HTTP 端短暂不可达时熔断 30 秒，直接切 WS echo RPC 避免每次都干等超时
                self._http_down_until = time.time() + 30.0

        # WS echo RPC fallback when httpUrl is blank or HTTP endpoint is unreachable while WS is live
        ws = self._ws
        if ws is None:
            raise RuntimeError(f"OneBot WS not connected and httpUrl not configured for {action}")
        echo = uuid.uuid4().hex
        ev = threading.Event()
        box: dict[str, Any] = {}
        with self._echo_lock:
            self._pending_echo[echo] = (ev, box)
        try:
            with self._ws_lock:
                ws.send(json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False))
            if not ev.wait(timeout):
                raise TimeoutError(f"OneBot WS action {action} timed out")
            if box.get("error"):
                raise ConnectionError(f"OneBot WS action {action} aborted: {box['error']}")
            payload = box.get("response") or {}
            if isinstance(payload, dict) and payload.get("status") == "failed":
                raise RuntimeError(f"OneBot action {action} failed: {payload}")
            return payload if isinstance(payload, dict) else {}
        finally:
            with self._echo_lock:
                self._pending_echo.pop(echo, None)

    def iter_events(self) -> Iterator[BotEvent]:
        if not self.ws_url:
            raise ValueError("OneBot 模式需要配置 onebot.wsUrl（例如 ws://127.0.0.1:3001）")
        while not self._stop:
            ws = None
            try:
                headers = [f"{k}: {v}" for k, v in self._headers().items()]
                ws = websocket.create_connection(
                    self._ws_endpoint(),
                    header=headers or None,
                    timeout=10,
                )
                ws.settimeout(1.0)
                self._ws = ws
                last_rx = time.time()
                last_ping = last_rx
                print(f"[adapter:onebot] 已连接到 OneBot v11 WebSocket: {self.ws_url}", flush=True)

                while not self._stop:
                    try:
                        opcode, raw_data = ws.recv_data(control_frame=True)
                    except TimeoutError:
                        now_t = time.time()
                        if now_t - last_rx > 150:
                            raise ConnectionError("OneBot WS heartbeat silent >150s, reconnecting")
                        if now_t - last_rx > 90 and now_t - last_ping > 30:
                            try:
                                with self._ws_lock:
                                    ws.ping()
                                last_ping = now_t
                            except Exception:
                                raise ConnectionError("OneBot WS ping failed, reconnecting")
                        continue
                    except Exception as exc:
                        if "timed out" in str(exc).lower():
                            now_t = time.time()
                            if now_t - last_rx > 150:
                                raise ConnectionError("OneBot WS heartbeat silent >150s, reconnecting")
                            if now_t - last_rx > 90 and now_t - last_ping > 30:
                                try:
                                    with self._ws_lock:
                                        ws.ping()
                                    last_ping = now_t
                                except Exception:
                                    raise ConnectionError("OneBot WS ping failed, reconnecting")
                            continue
                        raise
                    if opcode == websocket.ABNF.OPCODE_CLOSE:
                        raise ConnectionError("OneBot WS closed by peer, reconnecting")
                    if opcode == websocket.ABNF.OPCODE_PONG:
                        last_rx = time.time()
                        continue
                    if opcode == websocket.ABNF.OPCODE_PING:
                        last_rx = time.time()
                        try:
                            with self._ws_lock:
                                ws.pong(raw_data)
                        except Exception:
                            pass
                        continue
                    raw_msg = raw_data.decode("utf-8", errors="replace") if isinstance(raw_data, (bytes, bytearray)) else str(raw_data or "")
                    if not raw_msg:
                        raise ConnectionError("OneBot WS received empty EOF frame, reconnecting")
                    last_rx = time.time()
                    try:
                        payload = json.loads(raw_msg)
                    except Exception:
                        continue
                    if not isinstance(payload, dict):
                        continue

                    # Handle WS action responses
                    echo = payload.get("echo")
                    if echo:
                        with self._echo_lock:
                            pending_item = self._pending_echo.get(str(echo))
                        if pending_item is not None:
                            ev_flag, box = pending_item
                            box["response"] = payload
                            ev_flag.set()
                            continue

                    if payload.get("self_id") and not self.self_id:
                        self.self_id = str(payload["self_id"])

                    event = self.parse_payload(payload)
                    if event is not None:
                        if isinstance(event, MessageEvent):
                            print(
                                f"[adapter:onebot] group={event.group_id} user={event.user_id}({event.sender_name}) "
                                f"at={event.is_at_bot} text={event.clean_text[:40]!r}",
                                flush=True,
                            )
                        elif isinstance(event, MemberJoinEvent):
                            print(f"[adapter:onebot] member_join group={event.group_id} user={event.user_id}", flush=True)
                        elif isinstance(event, GroupJoinRequestEvent):
                            print(
                                f"[adapter:onebot] join_request group={event.group_id} user={event.user_id} "
                                f"flag={event.flag} comment={event.comment[:30]!r}",
                                flush=True,
                            )
                        yield event
            except Exception as exc:
                if self._stop:
                    break
                msg = str(exc)
                if "10061" in msg or "积极拒绝" in msg or "Connection refused" in msg:
                    print(f"[adapter:onebot] 等待 OneBot v11 协议端上线 ({self.ws_url})，5 秒后自动重试...", flush=True)
                else:
                    print(f"[adapter:onebot] WS error: {exc}; retry in 5s", flush=True)
                time.sleep(5)
            finally:
                self._ws = None
                self._abort_pending_echoes("WebSocket disconnected")
                if ws is not None:
                    try:
                        with self._ws_lock:
                            ws.close()
                    except Exception:
                        pass

    def parse_payload(self, payload: dict[str, Any]) -> BotEvent | None:
        post_type = str(payload.get("post_type") or "")
        self_id = str(payload.get("self_id") or self.self_id or "").strip()

        if post_type == "notice":
            notice_type = str(payload.get("notice_type") or "")
            if notice_type == "group_recall":
                gid = str(payload.get("group_id") or "").strip()
                mid = str(payload.get("message_id") or "").strip()
                return RecallEvent(gid, mid) if gid and mid else None
            if notice_type == "group_increase":
                gid = str(payload.get("group_id") or "").strip()
                uid = str(payload.get("user_id") or "").strip()
                if not gid or not uid:
                    return None
                if self_id and uid == self_id:
                    return BotJoinGroupEvent(protocol=self.protocol, group_id=gid, raw=payload)
                return MemberJoinEvent(
                    protocol=self.protocol,
                    group_id=gid,
                    user_id=uid,
                    sender_name="",
                    raw=payload,
                )
            if notice_type == "group_upload":
                gid = str(payload.get("group_id") or "").strip()
                uid = str(payload.get("user_id") or "").strip()
                fobj = payload.get("file") if isinstance(payload.get("file"), dict) else {}
                fname = str(fobj.get("name") or fobj.get("file") or "").strip()
                fid = str(fobj.get("id") or fobj.get("file_id") or "").strip()
                if gid and (fname or fid):
                    return GroupFileUploadEvent(
                        protocol=self.protocol,
                        group_id=gid,
                        user_id=uid,
                        file_id=fid,
                        file_name=fname,
                        file_size=int(fobj.get("size") or 0),
                        busid=int(fobj.get("busid") or 0),
                        url=str(fobj.get("url") or "").strip(),
                        raw=payload,
                    )
            return None

        if post_type == "request":
            req_type = str(payload.get("request_type") or "")
            if req_type == "group":
                gid = str(payload.get("group_id") or "").strip()
                uid = str(payload.get("user_id") or "").strip()
                flag = str(payload.get("flag") or "").strip()
                sub_type = str(payload.get("sub_type") or "add").strip()
                comment = str(payload.get("comment") or "").strip()
                if gid and uid and flag:
                    return GroupJoinRequestEvent(
                        protocol=self.protocol,
                        group_id=gid,
                        user_id=uid,
                        comment=comment,
                        flag=flag,
                        sub_type=sub_type,
                        raw=payload,
                    )
            return None

        if post_type != "message":
            return None

        msg_type = str(payload.get("message_type") or "")
        if msg_type not in ("group", "private"):
            return None

        gid = str(payload.get("group_id") or "").strip() if msg_type == "group" else ""
        uid = str(payload.get("user_id") or "").strip()
        if not uid or (self_id and uid == self_id):
            return None
        if msg_type == "group" and not gid:
            return None

        msg_id = str(payload.get("message_id") or "").strip()
        sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
        sender_name = str(sender.get("card") or sender.get("nickname") or "").strip()
        sender_role = str(sender.get("role") or "member").lower()
        if sender_role not in ("owner", "admin", "member"):
            sender_role = "member"

        segments = normalize_segments(payload.get("message"), str(payload.get("raw_message") or ""))
        text_parts: list[str] = []
        mentions: list[Mention] = []
        image_urls: list[str] = []
        file_info: dict[str, Any] = {}
        audio_info: dict[str, Any] = {}
        reply_id: str | None = None
        is_at_bot = False

        for seg in segments:
            stype = str(seg.get("type") or "").lower()
            sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if stype == "text":
                t = str(sdata.get("text") or "")
                if t:
                    text_parts.append(t)
            elif stype == "at":
                qq = str(sdata.get("qq") or "").strip()
                if qq and qq.lower() != "all":
                    is_bot = bool(self_id) and qq == self_id
                    if is_bot:
                        is_at_bot = True
                    mname = str(sdata.get("name") or "").strip()
                    mentions.append(Mention(user_id=qq, name=mname, is_bot=is_bot))
            elif stype == "image":
                url = str(sdata.get("url") or sdata.get("file") or "").strip()
                if url and (url.startswith("http://") or url.startswith("https://") or url.startswith("file://")):
                    if url not in image_urls:
                        image_urls.append(url)
            elif stype == "file":
                fname = str(sdata.get("file") or sdata.get("name") or "").strip()
                fid = str(sdata.get("file_id") or sdata.get("id") or "").strip()
                furl = str(sdata.get("url") or "").strip()
                fsize = int(sdata.get("file_size") or sdata.get("size") or 0)
                if fname or fid or furl:
                    file_info = {
                        "name": fname,
                        "file_id": fid,
                        "url": furl,
                        "size": fsize,
                        "busid": int(sdata.get("busid") or 0),
                    }
            elif stype == "record":
                rfile = str(sdata.get("file") or "").strip()
                rurl = str(sdata.get("url") or "").strip()
                rpath = str(sdata.get("path") or "").strip()
                if rfile or rurl or rpath:
                    audio_info = {"file": rfile, "url": rurl, "path": rpath}
            elif stype == "reply":
                rid = str(sdata.get("id") or "").strip()
                if rid:
                    reply_id = rid

        raw_text = str(payload.get("raw_message") or "".join(text_parts))
        clean_text = "".join(text_parts).strip()

        return MessageEvent(
            protocol=self.protocol,
            scene=msg_type,
            group_id=gid,
            user_id=uid,
            bot_id=self_id,
            message_id=msg_id,
            raw_text=raw_text,
            clean_text=clean_text,
            is_at_bot=is_at_bot,
            is_direct_at_event=is_at_bot,
            mentions=mentions,
            sender_name=sender_name,
            sender_role=sender_role,
            image_urls=image_urls,
            reply_id=reply_id,
            reply_text="",
            reply_image_urls=[],
            file_info=file_info,
            reply_file_info={},
            audio_info=audio_info,
            raw=payload,
        )

    def resolve_reply(self, event: MessageEvent) -> MessageEvent:
        if not event.reply_id or (event.reply_text or event.reply_image_urls or event.reply_file_info):
            return event
        try:
            msg_id_val: Any = int(event.reply_id) if event.reply_id.lstrip("-").isdigit() else event.reply_id
            res = self.call_action("get_msg", {"message_id": msg_id_val}, timeout=10)
            data = res.get("data") if isinstance(res, dict) else None
            if not isinstance(data, dict):
                return event
            segs = normalize_segments(data.get("message"), str(data.get("raw_message") or ""))
            texts: list[str] = []
            imgs: list[str] = []
            rfile: dict[str, Any] = {}
            for seg in segs:
                stype = str(seg.get("type") or "").lower()
                sdata = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if stype == "text":
                    t = str(sdata.get("text") or "").strip()
                    if t:
                        texts.append(t)
                elif stype == "image":
                    u = str(sdata.get("url") or sdata.get("file") or "").strip()
                    if u and (u.startswith("http://") or u.startswith("https://")) and u not in imgs:
                        imgs.append(u)
                elif stype == "file":
                    fname = str(sdata.get("file") or sdata.get("name") or "").strip()
                    fid = str(sdata.get("file_id") or sdata.get("id") or "").strip()
                    furl = str(sdata.get("url") or "").strip()
                    fsize = int(sdata.get("file_size") or sdata.get("size") or 0)
                    if fname or fid or furl:
                        rfile = {
                            "name": fname,
                            "file_id": fid,
                            "url": furl,
                            "size": fsize,
                            "busid": int(sdata.get("busid") or 0),
                        }
            event.reply_text = " ".join(texts)[:600]
            event.reply_image_urls = imgs
            event.reply_file_info = rfile
        except Exception as exc:
            print(f"[adapter:onebot] resolve_reply warn: {exc}", flush=True)
        return event

    def _to_id(self, value: str) -> int | str:
        s = str(value).strip()
        if s and s.lstrip("-").isdigit() and s != "-":
            return int(s)
        return s

    @staticmethod
    def _private_uid(target_id: str) -> str | None:
        s = str(target_id or "").strip()
        if s.startswith("private:") and len(s) > 8:
            return s[8:].strip()
        return None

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
        p_uid = self._private_uid(group_id)
        if p_uid:
            segs_p: list[dict[str, Any]] = []
            if reply_to:
                segs_p.append({"type": "reply", "data": {"id": str(reply_to)}})
            segs_p.extend(_text_to_segments(text))
            res = self.call_action(
                "send_private_msg",
                {"user_id": self._to_id(p_uid), "message": segs_p},
            )
            mid = str(((res.get("data") or {}).get("message_id")) or "")
            self.record_last_sent(group_id, mid)
            return SendResult(message_id=mid, raw=res)

        segs: list[dict[str, Any]] = []
        if reply_to:
            segs.append({"type": "reply", "data": {"id": str(reply_to)}})
        targets: list[str] = []
        if at_users:
            targets.extend(str(u).strip() for u in at_users if str(u).strip())
        elif at_user:
            targets.append(str(at_user).strip())
        if targets:
            for u in targets:
                segs.append({"type": "at", "data": {"qq": u}})
                segs.append({"type": "text", "data": {"text": " "}})
            segs.extend(_text_to_segments(text))
        else:
            segs.extend(_text_to_segments(text))
        res = self.call_action(
            "send_group_msg",
            {"group_id": self._to_id(group_id), "message": segs},
        )
        mid = str(((res.get("data") or {}).get("message_id")) or "")
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw=res)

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
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        segs: list[dict[str, Any]] = []
        if reply_to:
            segs.append({"type": "reply", "data": {"id": str(reply_to)}})
        segs.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        p_uid = self._private_uid(group_id)
        if p_uid:
            res = self.call_action(
                "send_private_msg",
                {"user_id": self._to_id(p_uid), "message": segs},
                timeout=35,
            )
        else:
            res = self.call_action(
                "send_group_msg",
                {"group_id": self._to_id(group_id), "message": segs},
                timeout=35,
            )
        mid = str(((res.get("data") or {}).get("message_id")) or "")
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw=res)

    def send_group_voice(
        self,
        group_id: str,
        path: Path,
        *,
        reply_to: str | None = None,
    ) -> SendResult:
        b64 = base64.b64encode(path.read_bytes()).decode("ascii")
        segs: list[dict[str, Any]] = [{"type": "record", "data": {"file": f"base64://{b64}"}}]
        p_uid = self._private_uid(group_id)
        if p_uid:
            res = self.call_action(
                "send_private_msg",
                {"user_id": self._to_id(p_uid), "message": segs},
                timeout=35,
            )
        else:
            res = self.call_action(
                "send_group_msg",
                {"group_id": self._to_id(group_id), "message": segs},
                timeout=35,
            )
        mid = str(((res.get("data") or {}).get("message_id")) or "")
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw=res)

    def get_record(self, file_id: str, out_format: str = "mp3") -> dict[str, Any]:
        res = self.call_action(
            "get_record",
            {"file": str(file_id), "out_format": str(out_format or "mp3")},
            timeout=20,
        )
        data = res.get("data") if isinstance(res, dict) else None
        return data if isinstance(data, dict) else {}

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
        if fallback_text is not None:
            return self.send_group_text(
                group_id,
                fallback_text,
                reply_to=reply_to,
                at_user=at_user,
                event_id=event_id,
                seq=seq,
            )
        raise NotSupportedError("OneBot v11 does not support QQ Official markdown")

    def send_group_file(
        self,
        group_id: str,
        path: Path,
        file_name: str | None = None,
    ) -> SendResult:
        abs_path = str(path.resolve())
        p_uid = self._private_uid(group_id)
        if p_uid:
            res = self.call_action(
                "upload_private_file",
                {
                    "user_id": self._to_id(p_uid),
                    "file": abs_path,
                    "name": str(file_name or path.name),
                },
                timeout=60,
            )
            return SendResult(message_id="", raw=res)
        res = self.call_action(
            "upload_group_file",
            {
                "group_id": self._to_id(group_id),
                "file": abs_path,
                "name": str(file_name or path.name),
            },
            timeout=60,
        )
        return SendResult(message_id="", raw=res)

    def get_group_files(self, group_id: str) -> list[dict[str, Any]]:
        res = self.call_action(
            "get_group_root_files",
            {"group_id": self._to_id(group_id)},
            timeout=15,
        )
        data = res.get("data") if isinstance(res, dict) else {}
        files = data.get("files") if isinstance(data, dict) else []
        if not isinstance(files, list):
            return []
        out: list[dict[str, Any]] = []
        for f in files:
            if not isinstance(f, dict):
                continue
            out.append(
                {
                    "name": str(f.get("file_name") or f.get("name") or "").strip(),
                    "file_id": str(f.get("file_id") or f.get("id") or "").strip(),
                    "busid": int(f.get("busid") or 0),
                    "size": int(f.get("file_size") or f.get("size") or 0),
                    "upload_time": int(f.get("upload_time") or f.get("modify_time") or 0),
                }
            )
        out.sort(key=lambda x: x["upload_time"], reverse=True)
        return out

    def get_group_file_url(self, group_id: str, file_id: str, busid: int = 0) -> str:
        params: dict[str, Any] = {
            "group_id": self._to_id(group_id),
            "file_id": str(file_id),
        }
        if busid:
            params["busid"] = int(busid)
        try:
            res = self.call_action("get_group_file_url", params, timeout=15)
            data = res.get("data") if isinstance(res, dict) else {}
            url = str((data.get("url") if isinstance(data, dict) else "") or "").strip()
            if url:
                return url
        except Exception as exc:
            print(f"[adapter:onebot] get_group_file_url fallback to get_file: {exc}", flush=True)

        # NapCat 无 PacketApi 时自动降级到原生 get_file 接口获取本地缓存路径/URL/base64
        try:
            res2 = self.call_action("get_file", {"file_id": str(file_id)}, timeout=25)
            data2 = res2.get("data") if isinstance(res2, dict) else {}
            if isinstance(data2, dict):
                if data2.get("url"):
                    return str(data2["url"]).strip()
                if data2.get("file"):
                    return str(data2["file"]).strip()
                if data2.get("base64"):
                    return "base64://" + str(data2["base64"]).strip()
        except Exception:
            pass
        return ""

    def send_private_text(
        self,
        user_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> SendResult:
        segs: list[dict[str, Any]] = []
        if reply_to:
            segs.append({"type": "reply", "data": {"id": str(reply_to)}})
        segs.append({"type": "text", "data": {"text": text}})
        res = self.call_action(
            "send_private_msg",
            {"user_id": self._to_id(user_id), "message": segs},
        )
        mid = str(((res.get("data") or {}).get("message_id")) or "")
        return SendResult(message_id=mid, raw=res)

    def recall_message(self, group_id: str, message_id: str) -> dict[str, Any]:
        return self.call_action("delete_msg", {"message_id": self._to_id(message_id)})

    def mute_member(self, group_id: str, user_id: str, minutes: int = 10) -> dict[str, Any]:
        dur = 0 if int(minutes) <= 0 else max(60, int(minutes) * 60)
        return self.call_action(
            "set_group_ban",
            {
                "group_id": self._to_id(group_id),
                "user_id": self._to_id(user_id),
                "duration": dur,
            },
        )

    def get_group_member_list(self, group_id: str, no_cache: bool = True) -> list[dict[str, Any]]:
        res = self.call_action(
            "get_group_member_list",
            {"group_id": self._to_id(group_id), "no_cache": bool(no_cache)},
            timeout=15,
        )
        data = res.get("data")
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

    def get_group_member_info(self, group_id: str, user_id: str, no_cache: bool = False) -> dict[str, Any]:
        res = self.call_action(
            "get_group_member_info",
            {
                "group_id": self._to_id(group_id),
                "user_id": self._to_id(user_id),
                "no_cache": bool(no_cache),
            },
            timeout=8,
        )
        data = res.get("data")
        return data if isinstance(data, dict) else {}

    def kick_member(self, group_id: str, user_id: str, reject_add_request: bool = False) -> dict[str, Any]:
        return self.call_action(
            "set_group_kick",
            {
                "group_id": self._to_id(group_id),
                "user_id": self._to_id(user_id),
                "reject_add_request": bool(reject_add_request),
            },
        )

    def set_whole_ban(self, group_id: str, enable: bool = True) -> dict[str, Any]:
        return self.call_action(
            "set_group_whole_ban",
            {
                "group_id": self._to_id(group_id),
                "enable": bool(enable),
            },
        )

    def set_member_card(self, group_id: str, user_id: str, card: str) -> dict[str, Any]:
        return self.call_action(
            "set_group_card",
            {
                "group_id": self._to_id(group_id),
                "user_id": self._to_id(user_id),
                "card": str(card or "")[:60],
            },
        )

    def get_group_join_requests(self, group_id: str) -> list[dict[str, Any]]:
        res = self.call_action("get_group_system_msg", {"count": 50}, timeout=12)
        data = res.get("data") if isinstance(res, dict) else {}
        reqs = (data.get("join_requests") or []) if isinstance(data, dict) else []
        gid = str(group_id).strip()
        out: list[dict[str, Any]] = []
        for item in reqs:
            if not isinstance(item, dict):
                continue
            if gid and str(item.get("group_id") or "") != gid:
                continue
            out.append(
                {
                    "flag": str(item.get("request_id") or item.get("flag") or ""),
                    "group_id": str(item.get("group_id") or ""),
                    "user_id": str(item.get("requester_uin") or item.get("invitor_uin") or ""),
                    "nick": str(item.get("requester_nick") or item.get("invitor_nick") or ""),
                    "comment": str(item.get("message") or "").strip(),
                    "checked": bool(item.get("checked")),
                    "sub_type": "add",
                }
            )
        return out

    def handle_group_join_request(
        self,
        flag: str,
        approve: bool = True,
        sub_type: str = "add",
        reason: str = "",
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "flag": str(flag),
            "sub_type": str(sub_type or "add"),
            "approve": bool(approve),
        }
        if not approve and reason:
            params["reason"] = str(reason)[:100]
        return self.call_action("set_group_add_request", params, timeout=12)

    def get_stranger_info(self, user_id: str, no_cache: bool = True) -> dict[str, Any]:
        res = self.call_action(
            "get_stranger_info",
            {"user_id": self._to_id(user_id), "no_cache": bool(no_cache)},
            timeout=10,
        )
        data = res.get("data")
        return data if isinstance(data, dict) else {}

    def get_group_name(self, group_id: str) -> str:
        if group_id in self._group_names:
            return self._group_names[group_id]
        try:
            res = self.call_action("get_group_info", {"group_id": self._to_id(group_id)}, timeout=10)
            name = str(((res.get("data") or {}).get("group_name")) or "").strip()
            if name:
                self._group_names[group_id] = name
                return name
        except Exception:
            pass
        return ""

    def get_group_state(self, group_id: str) -> GroupState:
        return GroupState(bot_id=self.self_id, recv_all=True, allow_proactive=True)

    def get_user_avatar_url(self, user_id: str) -> str | None:
        uid = str(user_id).strip()
        if uid.isdigit():
            return f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640"
        return None

    def close(self) -> None:
        self._stop = True
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
