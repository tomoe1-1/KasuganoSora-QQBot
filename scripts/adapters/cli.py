"""本地 CLI 交互模拟适配器。

不依赖 QQ 账号或协议端，即可在终端里完整体验并调试：
群聊对话、身份切换（普通群友 / 哥哥 / 群主）、/找图、/Q弹 本地图片、
/聊天总结、/天气、/帮助、提醒、长期记忆、输入检测与玩家身份卡。
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path
from typing import Any, Iterator

from .base import (
    AdapterCaps,
    BotAdapter,
    BotEvent,
    GroupState,
    Mention,
    MessageEvent,
    SendResult,
)

IMG_TAG_RE = re.compile(r"--img\s+(\"[^\"]+\"|'[^']+'|\S+)")


class CLIAdapter(BotAdapter):
    protocol = "cli"
    caps = AdapterCaps(
        markdown=False,
        keyboard=False,
        avatars=False,
        forum=False,
        passive_seq=False,
        all_group_msgs=True,
    )

    def __init__(
        self,
        group_id: str = "cli_group",
        user_id: str = "10001",
        user_name: str = "测试群友",
        owner_user_id: str = "10000",
    ) -> None:
        super().__init__()
        self.group_id = group_id
        self.user_id = user_id
        self.user_name = user_name
        self.owner_user_id = owner_user_id or "10000"
        self.sender_role = "member"
        self.bot_id = "bot_cli"
        self._seq = itertools.count(1)
        self.outputs: list[dict[str, Any]] = []

    def iter_events(self) -> Iterator[BotEvent]:
        print("======================================================", flush=True)
        print("  本地 CLI 模拟群聊已启动（无需 QQ 凭证即可测试全部功能）", flush=True)
        print("  快捷切换：", flush=True)
        print("    :brother  切换为「哥哥」（特权身份）", flush=True)
        print("    :owner    切换为「群主」", flush=True)
        print("    :member   切换为普通群友", flush=True)
        print("    :at <话>  模拟 @机器人 发言", flush=True)
        print("    消息末尾附 --img <本地路径或URL> 可模拟发图（如 /Q弹 --img 表情包/sticker-1.jpg）", flush=True)
        print("    :quit     退出模拟器", flush=True)
        print("======================================================", flush=True)

        while True:
            try:
                line = input(f"\n[{self.user_name}({self.user_id})]> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line in (":quit", ":exit", "exit", "quit"):
                break
            if line == ":brother":
                self.user_id = self.owner_user_id
                self.user_name = "春日野悠"
                self.sender_role = "member"
                print(f"[CLI] 已切换身份 -> 哥哥 ({self.user_id})", flush=True)
                continue
            if line == ":owner":
                self.user_id = "10002"
                self.user_name = "群主"
                self.sender_role = "owner"
                print(f"[CLI] 已切换身份 -> 群主 ({self.user_id})", flush=True)
                continue
            if line == ":member":
                self.user_id = "10001"
                self.user_name = "测试群友"
                self.sender_role = "member"
                print(f"[CLI] 已切换身份 -> 普通群友 ({self.user_id})", flush=True)
                continue

            is_at = False
            if line.startswith(":at "):
                is_at = True
                line = line[4:].strip()

            images: list[str] = []
            def _grab(m: re.Match[str]) -> str:
                raw_path = m.group(1).strip("\"'")
                if raw_path.startswith(("http://", "https://")):
                    images.append(raw_path)
                else:
                    p = Path(raw_path).resolve()
                    images.append(str(p))
                return ""

            cleaned = IMG_TAG_RE.sub(_grab, line).strip()
            mid = f"cli-{next(self._seq)}"
            mentions = [Mention(user_id=self.bot_id, name="bot", is_bot=True)] if is_at else []

            yield MessageEvent(
                protocol=self.protocol,
                scene="group",
                group_id=self.group_id,
                user_id=self.user_id,
                bot_id=self.bot_id,
                message_id=mid,
                raw_text=cleaned,
                clean_text=cleaned,
                is_at_bot=is_at,
                is_direct_at_event=is_at,
                mentions=mentions,
                sender_name=self.user_name,
                sender_role=self.sender_role,
                image_urls=images,
                raw={"cli": True},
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
        mid = f"bot-{next(self._seq)}"
        targets = [u for u in (at_users or []) if u] or ([at_user] if at_user else [])
        prefix = (" ".join(f"@{u}" for u in targets) + " ") if targets else ""
        print(f"\n[Bot -> {group_id}] {prefix}{text}", flush=True)
        self.outputs.append({"type": "text", "group_id": group_id, "text": text, "at_user": at_user})
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw={"id": mid})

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
        mid = f"bot-{next(self._seq)}"
        print(f"\n[Bot -> {group_id}] [图片: {path}]", flush=True)
        self.outputs.append({"type": "image", "group_id": group_id, "path": str(path)})
        self.record_last_sent(group_id, mid)
        return SendResult(message_id=mid, raw={"id": mid})

    def recall_message(self, group_id: str, message_id: str) -> dict[str, Any]:
        print(f"\n[Bot -> {group_id}] [已撤回消息 {message_id}]", flush=True)
        self.outputs.append({"type": "recall", "group_id": group_id, "message_id": message_id})
        return {"ok": True}

    def mute_member(self, group_id: str, user_id: str, minutes: int = 10) -> dict[str, Any]:
        print(f"\n[Bot -> {group_id}] [已禁言 {user_id} {minutes} 分钟]", flush=True)
        self.outputs.append({"type": "mute", "group_id": group_id, "user_id": user_id, "minutes": minutes})
        return {"ok": True}

    def get_group_name(self, group_id: str) -> str:
        return "本地模拟测试群"

    def get_group_state(self, group_id: str) -> GroupState:
        return GroupState(bot_id=self.bot_id, recv_all=True, allow_proactive=True)
