"""统一机器人协议适配层基类与标准化事件模型。"""

from __future__ import annotations

import json
import os
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent.parent.parent
LAST_SENT_PATH = ROOT / "logs" / "last-sent.json"


class NotSupportedError(RuntimeError):
    """当前协议不支持该能力（例如 OneBot 下的官方原生 Markdown/Keyboard）。"""


@dataclass
class AdapterCaps:
    markdown: bool = False
    keyboard: bool = False
    avatars: bool = False
    forum: bool = False
    passive_seq: bool = False
    all_group_msgs: bool = True


@dataclass
class Mention:
    user_id: str
    name: str = ""
    is_bot: bool = False


@dataclass
class MessageEvent:
    protocol: str
    scene: str  # "group" | "private"
    group_id: str
    user_id: str
    bot_id: str
    message_id: str
    raw_text: str
    clean_text: str
    is_at_bot: bool = False
    is_direct_at_event: bool = False
    mentions: list[Mention] = field(default_factory=list)
    sender_name: str = ""
    sender_role: str = "member"  # "owner" | "admin" | "member"
    image_urls: list[str] = field(default_factory=list)
    reply_id: str | None = None
    reply_text: str = ""
    reply_image_urls: list[str] = field(default_factory=list)
    file_info: dict[str, Any] = field(default_factory=dict)
    reply_file_info: dict[str, Any] = field(default_factory=dict)
    audio_info: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class MemberJoinEvent:
    protocol: str
    group_id: str
    user_id: str
    sender_name: str = ""
    event_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class BotJoinGroupEvent:
    protocol: str
    group_id: str
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class GroupJoinRequestEvent:
    protocol: str
    group_id: str
    user_id: str
    comment: str = ""
    flag: str = ""
    sub_type: str = "add"
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class GroupFileUploadEvent:
    protocol: str
    group_id: str
    user_id: str
    file_id: str = ""
    file_name: str = ""
    file_size: int = 0
    busid: int = 0
    url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecallEvent:
    group_id: str
    message_id: str


BotEvent = RecallEvent | MessageEvent | MemberJoinEvent | BotJoinGroupEvent | GroupJoinRequestEvent | GroupFileUploadEvent


@dataclass
class GroupState:
    bot_id: str = ""
    recv_all: bool = True
    allow_proactive: bool = True
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SendResult:
    message_id: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class BotAdapter(ABC):
    protocol: str = "base"
    caps: AdapterCaps = AdapterCaps()

    def __init__(self) -> None:
        self._sent_lock = threading.Lock()
        self._last_sent: dict[str, dict[str, Any]] = self._load_last_sent()

    def _load_last_sent(self) -> dict[str, dict[str, Any]]:
        if not LAST_SENT_PATH.exists():
            return {}
        try:
            data = json.loads(LAST_SENT_PATH.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_last_sent(self) -> None:
        try:
            LAST_SENT_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = LAST_SENT_PATH.with_name(f"{LAST_SENT_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(
                json.dumps(self._last_sent, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(LAST_SENT_PATH)
        except Exception:
            pass

    def record_last_sent(self, group_id: str, message_id: str) -> None:
        if not group_id or not message_id:
            return
        with self._sent_lock:
            self._last_sent[str(group_id)] = {"id": str(message_id), "ts": int(time.time())}
            self._save_last_sent()

    def get_last_sent(self, group_id: str) -> dict[str, Any] | None:
        with self._sent_lock:
            item = self._last_sent.get(str(group_id))
            return dict(item) if isinstance(item, dict) else None

    def clear_last_sent(self, group_id: str) -> None:
        with self._sent_lock:
            if str(group_id) in self._last_sent:
                self._last_sent.pop(str(group_id), None)
                self._save_last_sent()

    @abstractmethod
    def iter_events(self) -> Iterator[BotEvent]:
        """持续产出标准化事件流（内部负责断线重连和心跳）。"""

    @abstractmethod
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
        """发送群纯文本消息。"""

    @abstractmethod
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
        """发送本地图片/GIF 到群。"""

    def send_group_file(
        self,
        group_id: str,
        path: Path,
        file_name: str | None = None,
    ) -> SendResult:
        raise NotSupportedError(f"{self.protocol} does not support send_group_file")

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
        raise NotSupportedError(f"{self.protocol} does not support native markdown")

    def send_private_text(
        self,
        user_id: str,
        text: str,
        *,
        reply_to: str | None = None,
    ) -> SendResult:
        raise NotSupportedError(f"{self.protocol} does not support send_private_text")

    def recall_message(self, group_id: str, message_id: str) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support recall_message")

    def mute_member(self, group_id: str, user_id: str, minutes: int = 10) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support mute_member")

    def get_group_member_list(self, group_id: str, no_cache: bool = True) -> list[dict[str, Any]]:
        raise NotSupportedError(f"{self.protocol} does not support get_group_member_list")

    def get_group_member_info(self, group_id: str, user_id: str, no_cache: bool = False) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support get_group_member_info")

    def kick_member(self, group_id: str, user_id: str, reject_add_request: bool = False) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support kick_member")

    def set_whole_ban(self, group_id: str, enable: bool = True) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support set_whole_ban")

    def set_member_card(self, group_id: str, user_id: str, card: str) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support set_member_card")

    def get_group_join_requests(self, group_id: str) -> list[dict[str, Any]]:
        raise NotSupportedError(f"{self.protocol} does not support get_group_join_requests")

    def handle_group_join_request(
        self,
        flag: str,
        approve: bool = True,
        sub_type: str = "add",
        reason: str = "",
    ) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support handle_group_join_request")

    def get_stranger_info(self, user_id: str, no_cache: bool = True) -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support get_stranger_info")

    def get_group_files(self, group_id: str) -> list[dict[str, Any]]:
        raise NotSupportedError(f"{self.protocol} does not support get_group_files")

    def get_group_file_url(self, group_id: str, file_id: str, busid: int = 0) -> str:
        raise NotSupportedError(f"{self.protocol} does not support get_group_file_url")

    def send_group_voice(
        self,
        group_id: str,
        path: Path,
        *,
        reply_to: str | None = None,
    ) -> SendResult:
        raise NotSupportedError(f"{self.protocol} does not support send_group_voice")

    def get_record(self, file_id: str, out_format: str = "mp3") -> dict[str, Any]:
        raise NotSupportedError(f"{self.protocol} does not support get_record")

    def get_group_name(self, group_id: str) -> str:
        return ""

    def get_group_state(self, group_id: str) -> GroupState:
        return GroupState()

    def get_user_avatar_url(self, user_id: str) -> str | None:
        return None

    def resolve_reply(self, event: MessageEvent) -> MessageEvent:
        """按需补全被引用消息的文本与图片。"""
        return event

    def close(self) -> None:
        pass
