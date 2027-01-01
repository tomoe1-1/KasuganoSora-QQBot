"""双协议适配器工厂。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config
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
from .cli import CLIAdapter
from .official import OfficialQQAdapter
from .onebot import OneBotV11Adapter

__all__ = [
    "AdapterCaps",
    "BotAdapter",
    "BotEvent",
    "BotJoinGroupEvent",
    "GroupFileUploadEvent",
    "GroupJoinRequestEvent",
    "GroupState",
    "MemberJoinEvent",
    "RecallEvent",
    "Mention",
    "MessageEvent",
    "NotSupportedError",
    "SendResult",
    "CLIAdapter",
    "OfficialQQAdapter",
    "OneBotV11Adapter",
    "create_adapter",
]


def create_adapter(cfg: dict[str, Any] | None = None, protocol: str | None = None) -> BotAdapter:
    cfg = cfg if cfg is not None else bot_config.load_config()
    proto = (protocol or bot_config.get_protocol(cfg)).strip().lower()
    if proto == "cli":
        return CLIAdapter(
            group_id=bot_config.get_primary_group(cfg) or "cli_group",
            owner_user_id=bot_config.get_owner_user_id(cfg) or "10000",
        )
    if proto == "official":
        app_id, secret = bot_config.get_official_credentials(cfg)
        return OfficialQQAdapter(app_id=app_id, client_secret=secret)
    if proto == "onebot":
        ob = bot_config.get_onebot_config(cfg)
        return OneBotV11Adapter(
            ws_url=ob["wsUrl"],
            http_url=ob["httpUrl"],
            access_token=ob["accessToken"],
            self_id=ob["selfId"],
        )
    raise ValueError(f"Unsupported protocol: {proto!r} (expected 'onebot', 'official', or 'cli')")
