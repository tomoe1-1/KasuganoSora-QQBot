"""QQ 官方 /帮助 的 Markdown 菜单与按钮构建（按角色模板动态生成，无硬编码外链）。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bot_config


def _cmd(text: str, show: str) -> str:
    return f'<qqbot-cmd-input text="{text}" show="{show}" reference="false" />'


def _button(btn_id: str, label: str, data: str, action_type: int = 2, enter: bool = False) -> dict[str, Any]:
    action: dict[str, Any] = {
        "type": action_type,
        "permission": {"type": 2},
        "data": data,
        "unsupport_tips": "请升级 QQ",
    }
    if action_type == 2:
        action["enter"] = enter
    return {
        "id": btn_id,
        "render_data": {
            "label": label,
            "visited_label": label,
            "style": 1,
        },
        "action": action,
    }


def build() -> tuple[str, dict[str, Any]]:
    bname = bot_config.bot_name()
    chat_cmd = bot_config.chat_command_display()
    meme_cmd = bot_config.meme_command_display()
    prof = bot_config.load_profile()
    help_url = str(prof.get("helpUrl") or bot_config.load_config().get("helpUrl") or "").strip()

    lines = [
        f"# 🐰 {bname}菜单",
        "",
        "### 对话",
        f"- {_cmd(f'{chat_cmd} ', f'{chat_cmd} 问题')} · 聊天（可带图）",
        f"- {_cmd(f'{chat_cmd} 明天下午三点提醒我 ', '定时提醒')} · 到点在群里提醒，发「我的提醒」查看编号",
        f"- {_cmd(f'{chat_cmd} 现在几点', '小工具')} · 天气 / 时间 / 算数 / 搜B站",
        "",
        "### 实用与娱乐",
        f"- {_cmd('/找图 ', '/找图 角色名')} · 图库搜图（最多 2 张）",
        f"- {_cmd('/Q弹', '/Q弹')} · 把图片揉成果冻动图",
        f"- {_cmd('/聊天总结', '/聊天总结')} · 把当天群聊压成卡片",
        f"- {_cmd('/天气 ', '/天气 城市')} · 渲染天气卡片",
        f"- {_cmd('/身份卡', '/身份卡')} · 查看本群发言统计与记忆档案",
        f"- {_cmd('/表情包', '/表情包')} · 随机表情包",
        f"- {_cmd(meme_cmd, meme_cmd)} · 趣味三段表情",
        "",
        "### Muse 智能体与群管",
        f"- {_cmd(f'{chat_cmd} 后台帮我', '后台长任务')} · 异步深度调研并生成 Excel / PPT",
        f"- {_cmd(f'{chat_cmd} 帮我盯着 ', '持续盯梢')} · 定时巡检新动态并主动播报",
        f"- {_cmd(f'{chat_cmd} 今日简报', '今日简报')} · 个人待办、天气与盯梢摘要",
        f"- {_cmd('/撤回', '/撤回')} · 撤回上一条消息（特权/群主）",
        "",
        f"> 提到「{bname}」或 @我 也能接话；问「还记得上次……」检索旧消息，「记住我…」存入个人档案。",
    ]
    markdown = "\n".join(lines)

    rows = [
        {
            "buttons": [
                _button("b1", f"和{bname}聊天", f"{chat_cmd} ", action_type=2, enter=False),
                _button("b2", "找图", "/找图 ", action_type=2, enter=False),
                _button("b3", "查天气", "/天气 ", action_type=2, enter=False),
            ]
        },
        {
            "buttons": [
                _button("b4", "今日总结", "/聊天总结", action_type=2, enter=True),
                _button("b5", "随机表情包", "/表情包", action_type=2, enter=True),
                _button("b6", "Q弹动图", "/Q弹", action_type=2, enter=False),
            ]
        },
    ]
    if help_url:
        rows.append({"buttons": [_button("b7", "在线说明", help_url, action_type=0)]})

    keyboard = {"content": {"rows": rows}}
    return markdown, keyboard
