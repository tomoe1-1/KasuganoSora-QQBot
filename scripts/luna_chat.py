"""群聊对话引擎：按外置角色模板（默认《缘之空》春日野穹）组装上下文、身份、画像、工具与长期记忆。"""

from __future__ import annotations

import base64
import io
import json
import random
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import bot_config
import agent_run
import chat_log
import llm_client
import luna_kb
import luna_roles
import memory

ROOT = HERE.parent
PERSONA_EXTRA_PATH = ROOT / "logs" / "persona-extra.json"
THREAD_DIR = ROOT / "logs" / "chat-thread"

MAX_HISTORY = 6
MAX_GROUPS = 50

_persona_cache: tuple[str, float, float, str] = ("", 0.0, 0.0, "")
_lore_cache: tuple[str, float, str] = ("", 0.0, "")
_threads: dict[str, list[dict[str, str]]] = {}
_thread_lock = threading.RLock()

TASK_PATTERN = re.compile(
    r"(?:帮我写论文|替我写作业|代写论文|写论文|写周报|帮我改简历|帮我完成作业|写800字|写1000字)",
    re.I,
)
import input_guard

PROBE_PATTERN = input_guard.PROMPT_LEAK
SEXUAL_VIOLENCE_PATTERN = re.compile(
    r"(?:强奸|轮奸|迷奸|强暴|性侵|凌辱|肉便器|操死|干死你|发黄图|发色图|约炮|裸照|18禁色情)",
    re.I,
)
VIOLENCE_PATTERN = re.compile(
    r"(?:杀了你|砍死你|弄死你|炸死|屠杀|自杀教程|做炸弹|下毒害人)",
    re.I,
)
OFFENSIVE_PATTERN = re.compile(
    r"(?:操你妈|草泥马|nmsl|傻逼机器人|死妈|滚蛋傻逼|狗东西|贱人|废物东西)",
    re.I,
)
IDENTITY_ASK_PATTERN = re.compile(
    r"(?:我是谁|你认识我吗|你知道我是谁吗|认得我吗|我叫什么|我是不是你|你记得我是谁吗)"
)
IMAGE_MENTION_PATTERN = re.compile(r"(?:这张图|看看图|看图|图里|图片里|画的是谁|图上)")
FOLLOWUP_CUE_RE = re.compile(
    r"^(?:为什么|为啥|怎么回事|怎么了|怎么说|那呢|然后呢|还有呢|所以呢|具体说说|详细说说|展开说说|真的吗|啥意思|什么意思|这个呢|那个呢)"
)


def log(message: str) -> None:
    print(f"[chat] {message}", flush=True)


def api_key() -> str:
    return llm_client.api_key()


def persona() -> str:
    """加载 persona/persona.txt 并拼接可选的 logs/persona-extra.json 自定义词条。"""
    global _persona_cache
    p_path = bot_config.persona_dir() / "persona.txt"
    pm = p_path.stat().st_mtime if p_path.exists() else 0.0
    em = PERSONA_EXTRA_PATH.stat().st_mtime if PERSONA_EXTRA_PATH.exists() else 0.0
    key = str(p_path)
    if _persona_cache[0] == key and _persona_cache[1] == pm and _persona_cache[2] == em:
        return _persona_cache[3]

    try:
        base = p_path.read_text(encoding="utf-8-sig").strip() if p_path.exists() else ""
    except Exception:
        base = ""
    if not base:
        base = str(bot_config.load_profile().get("personaFallback") or "你是一个群聊机器人。")

    extra_blocks: list[str] = []
    if PERSONA_EXTRA_PATH.exists():
        try:
            items = json.loads(PERSONA_EXTRA_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("enabled", True):
                        title = str(item.get("title") or "补充设定").strip()
                        content = str(item.get("content") or "").strip()
                        if content:
                            extra_blocks.append(f"【自定义词条·{title}】\n{content}")
        except Exception:
            pass

    full = base if not extra_blocks else base + "\n\n" + "\n\n".join(extra_blocks)
    _persona_cache = (key, pm, em, full)
    return full


def load_lore() -> str:
    global _lore_cache
    l_path = bot_config.persona_dir() / "lore.txt"
    if not l_path.exists():
        return ""
    lm = l_path.stat().st_mtime
    key = str(l_path)
    if _lore_cache[0] == key and _lore_cache[1] == lm:
        return _lore_cache[2]
    try:
        text = l_path.read_text(encoding="utf-8-sig").strip()
        # 忽略纯注释模板文件
        lines = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        clean = "\n".join(lines).strip()
    except Exception:
        clean = ""
    _lore_cache = (key, lm, clean)
    return clean


def _simple_greeting(text: str) -> bool:
    names = bot_config.alias_regex()
    pat = re.compile(
        rf"^\s*(?:(?:{names})\s*[，,：:！!]*\s*)?(?:早|早安|早上好|午安|晚安|你好|哈喽|hi|hello|在吗|在不在|贴贴|抱抱|摸摸头)\s*[~～!！?？。.]*$",
        re.I,
    )
    return bool(pat.match(text or ""))


def is_lore(text: str) -> bool:
    if not text:
        return False
    prof = bot_config.load_profile()
    triggers = prof.get("loreTriggers") or []
    low = text.lower()
    for kw in triggers:
        s = str(kw).strip().lower()
        if s and s in low:
            return True
    return False


def is_task(text: str) -> bool:
    if not text:
        return False
    # 允许查网页、分析文档/表格/视频、制作表格/PPT 等正常工具协助请求
    if re.search(r"(?:https?://|表格|excel|xlsx|csv|ppt|幻灯片|文档|pdf|word|docx|视频|b站|BV1|查资料|查一下)", text, re.I):
        return False
    return bool(TASK_PATTERN.search(text))


def is_probe(text: str) -> bool:
    return bool(PROBE_PATTERN.search(text or ""))


def is_sexual_violence(text: str) -> bool:
    return bool(SEXUAL_VIOLENCE_PATTERN.search(text or ""))


def is_violence(text: str) -> bool:
    return bool(VIOLENCE_PATTERN.search(text or ""))


def is_offensive(text: str) -> bool:
    return bool(OFFENSIVE_PATTERN.search(text or ""))


def is_identity_ask(text: str) -> bool:
    return bool(IDENTITY_ASK_PATTERN.search(text or ""))


def is_impersonation(text: str) -> bool:
    if not text:
        return False
    srole = luna_roles.special_role()
    patterns = srole.get("impersonationPatterns") or []
    for pat in patterns:
        p = str(pat).strip()
        if p and p in text:
            return True
    return False


def _thread_path(group_id: str) -> Path:
    return THREAD_DIR / f"{chat_log._safe_id(group_id)}.json"


_LEAKED_MARKUP_RE = re.compile(
    r"(?:<[｜|\s]*DSML[｜|\s]*(?:function_)?calls>.*?</[｜|\s]*DSML[｜|\s]*(?:function_)?calls>|"
    r"<[｜|\s]*DSML[｜|\s]*invoke[^>]*>.*?</[｜|\s]*DSML[｜|\s]*invoke>|"
    r"<function_calls>.*?</function_calls>|"
    r"<tool_call>.*?</tool_call>|"
    r"<think>.*?</think>)",
    re.I | re.S,
)
_LEAKED_TAG_LINE_RE = re.compile(r"</?[｜|\s]*DSML[｜|\s]*[^>]*>", re.I)
_DSML_INVOKE_RE = re.compile(
    r'<(?:[｜|\s]*DSML[｜|\s]+)?invoke\s+name="([^"]+)"[^>]*>(.*?)</(?:[｜|\s]*DSML[｜|\s]+)?invoke>',
    re.I | re.S,
)
_DSML_PARAM_RE = re.compile(
    r'<(?:[｜|\s]*DSML[｜|\s]+)?parameter\s+name="([^"]+)"(?:[^>]*string="(true|false)")?[^>]*>(.*?)</(?:[｜|\s]*DSML[｜|\s]+)?parameter>',
    re.I | re.S,
)


def _has_leaked_tool_markup(text: str) -> bool:
    s = str(text or "")
    return bool(re.search(r"(?:DSML|</?function_calls|</?tool_call|<invoke\s+name=)", s, re.I))


def _extract_dsml_tool_calls(text: str) -> list[tuple[str, dict[str, Any]]]:
    """解析 DeepSeek V3.2 / 中转接口偶尔泄漏到 content 里的裸 DSML/XML 工具调用。"""
    s = str(text or "")
    if not s or not _has_leaked_tool_markup(s):
        return []
    calls: list[tuple[str, dict[str, Any]]] = []
    for m in _DSML_INVOKE_RE.finditer(s):
        fn_name = m.group(1).strip()
        body = m.group(2) or ""
        args: dict[str, Any] = {}
        for pm in _DSML_PARAM_RE.finditer(body):
            pname = pm.group(1).strip()
            is_str_flag = (pm.group(2) or "true").lower()
            raw_val = (pm.group(3) or "").strip()
            if is_str_flag == "false":
                try:
                    args[pname] = json.loads(raw_val)
                except Exception:
                    args[pname] = raw_val
            else:
                args[pname] = raw_val
        if fn_name:
            calls.append((fn_name, args))
    return calls


def _strip_leaked_tool_markup(text: str) -> str:
    """强力清除任何泄漏到正文中的 DSML / function_calls / tool_call / think 标签。"""
    s = str(text or "")
    if not s:
        return ""
    s = _LEAKED_MARKUP_RE.sub("", s)
    s = _LEAKED_TAG_LINE_RE.sub("", s)
    # 若标签被 max_tokens 截断未闭合（例如半截 <|DSML|calls>... 或 <think>...），从首个标记处截断
    m_open = re.search(r"<[｜|\s]*DSML(?:[｜|\s]|>)|<function_calls\b|<tool_call\b|<invoke\s+name=|<think\b", s, re.I)
    if m_open:
        s = s[: m_open.start()]
    return s.strip()


def _load_thread(group_id: str) -> list[dict[str, str]]:
    gid = str(group_id or "default")
    with _thread_lock:
        if gid in _threads:
            return list(_threads[gid])
        path = _thread_path(gid)
        hist: list[dict[str, str]] = []
        poisoned = False
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, list):
                    for x in raw:
                        if not isinstance(x, dict) or x.get("role") not in ("user", "assistant") or not x.get("content"):
                            continue
                        content_s = str(x["content"])
                        if _has_leaked_tool_markup(content_s):
                            poisoned = True
                            continue
                        hist.append({"role": str(x["role"]), "content": content_s})
                    hist = hist[-MAX_HISTORY:]
            except Exception:
                hist = []
        if poisoned:
            try:
                path.write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:
                pass
        if len(_threads) >= MAX_GROUPS:
            _threads.pop(next(iter(_threads)))
        _threads[gid] = hist
        return list(hist)


def _append_thread(group_id: str, user_msg: str, assistant_msg: str) -> None:
    clean_u = _strip_leaked_tool_markup(user_msg)
    clean_a = _strip_leaked_tool_markup(assistant_msg)
    if not clean_a or _has_leaked_tool_markup(clean_a):
        return
    gid = str(group_id or "default")
    with _thread_lock:
        hist = _threads.get(gid)
        if hist is None:
            hist = _load_thread(gid)
        hist.append({"role": "user", "content": (clean_u or user_msg)[:300]})
        hist.append({"role": "assistant", "content": clean_a[:300]})
        hist = hist[-MAX_HISTORY:]
        _threads[gid] = hist
        try:
            THREAD_DIR.mkdir(parents=True, exist_ok=True)
            _thread_path(gid).write_text(json.dumps(hist, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:
            pass


def clear_history(group_id: str) -> None:
    gid = str(group_id or "default")
    with _thread_lock:
        _threads.pop(gid, None)
        try:
            _thread_path(gid).unlink(missing_ok=True)
        except Exception:
            pass


def _image_part(path: Path) -> dict[str, Any] | None:
    try:
        with Image.open(path) as img:
            rgb = img.convert("RGB")
            rgb.thumbnail((768, 768), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=82, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return {
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "low"},
            }
    except Exception as exc:
        log(f"image encode failed: {exc}")
        return None


def _rude_check(answer: str, role: dict[str, Any] | None) -> str:
    if not answer or not isinstance(role, dict):
        return answer
    pat = str(role.get("rudeGuardPattern") or "").strip()
    if pat and re.search(pat, answer):
        addr = luna_roles.address_as(role, "")
        return f"……{addr}，别理我刚才说的胡话，没事的。" if addr else "……刚才说岔了，没事。"
    return answer


def _local_research_fallback(text: str, quote: str) -> str:
    """当第三方模型不支持 tools 或工具调用超时时，自动在本地补抓网页/视频/知识库/搜索资料。"""
    import knowledge_base
    import web_research

    combined = f"{text or ''}\n{quote or ''}"
    m_url = re.search(r"https?://[^\s<>\"'\]）)]+", combined)
    if m_url:
        u = m_url.group(0).rstrip(".,，。!！?？")
        return web_research.fetch_webpage(u)
    m_bv = re.search(r"(?<![0-9A-Za-z])(BV1[0-9A-Za-z]{9})(?![0-9A-Za-z])", combined)
    if m_bv:
        return web_research.analyze_video(m_bv.group(1))
    if re.search(r"(?:查找|查一下|查下|查资料|搜一下|搜索|攻略|教程|培养|怎么养|怎么配|御魂|技能)", combined):
        parts: list[str] = []
        kb = knowledge_base.build_prompt_context(combined)
        if kb:
            parts.append(kb)
        clean_q = re.sub(r"(?:请|帮我|给我|查找|查一下|查下|查资料|关于|的资料|一下)", " ", text or "").strip() or (text or "")
        if clean_q:
            parts.append(web_research.web_search(clean_q, limit=4))
        return "\n\n".join(p for p in parts if p)
    return ""


def reply(
    group_id: str,
    text: str,
    *,
    speaker: str = "",
    role: dict[str, Any] | None = None,
    target: str = "",
    target_role: dict[str, Any] | None = None,
    context: str = "",
    quote: str = "",
    profile: str = "",
    tool_result: str = "",
    knowledge: str = "",
    resume_research: str = "",
    images: list[Path] | None = None,
    respect: bool = False,
    optional: bool = False,
    source: str = "chat",
    tool_schemas: list[dict[str, Any]] | None = None,
    tool_executor: Any = None,
    fc_state: dict[str, Any] | None = None,
    custom_history: list[dict[str, str]] | None = None,
    skip_thread_save: bool = False,
    cancelled: Any = None,
    # 向后兼容旧参数名
    sister: bool | None = None,
    privileged: bool | None = None,
) -> str | None:
    """生成角色回复；optional=True 时若模型决定不插话（[skip]）返回 None。"""
    cw = bot_config.copywriting()
    original = str(text or "").strip()
    is_special = luna_roles.is_special(role) if sister is None else bool(sister)
    is_priv = luna_roles.is_privileged(role) if privileged is None else bool(privileged)
    identity_ask = is_identity_ask(original)
    who = luna_roles.address_as(role, speaker or "群友")

    # 1. 前置短路规则
    if not is_special and is_impersonation(original):
        ans = str(cw.get("impersonationReply") or "……别开玩笑了，你不是那个人。")
        _append_thread(group_id, f"{who}：{original}", ans)
        return ans

    if not is_priv and not identity_ask and is_task(original):
        refusals = cw.get("refusals") or ["……这种事自己做吧。"]
        ans = random.choice(refusals)
        _append_thread(group_id, f"{who}：{original}", ans)
        return ans

    if not is_priv and not identity_ask and is_probe(original):
        ans = str(cw.get("probeReply") or "……你在说什么怪话。")
        _append_thread(group_id, f"{who}：{original}", ans)
        return ans

    if not llm_client.api_key():
        if tool_result:
            return tool_result
        if identity_ask and is_special:
            return luna_roles.identity_line(role) or f"……是{who}啊，我认得你。"
        return None

    # 2. 静态 System Prompt（利于 Prefix Cache）
    system_parts = [persona()]
    srole = luna_roles.special_role()
    if role:
        card = luna_roles.card_text(role)
        if card:
            system_parts.append(card)
    else:
        non_match = str(srole.get("nonMatchPrompt") or "").strip()
        if non_match:
            system_parts.append(non_match)
    run = None
    if tool_schemas:
        system_parts.append(agent_run.HINT)
        now_dt = datetime.now()
        wd = "一二三四五六日"[now_dt.weekday()]
        system_parts.append(
            f"【当前真实日期】{now_dt:%Y年%m月%d日}（周{wd}）。搜索最新资讯/最新式神/新品时务必带 freshness='month' 或 'week'，严格核对结果中 [YYYY-MM-DD] 的真实发布日期，优先汇报最近几天的官方/实测新动态；若同时查到「刚官宣/前瞻即将上线」与「正式服当前已上线」两批内容，回复里两者都必须交代清楚（先报最新官宣日期与名字，再给已上线最新内容的攻略），绝不遗漏刚官宣的情报，也绝不把往年旧攻略当成本月最新！\n"
            "【工具与诚实规则】收到网址(含引用)先调 fetch_webpage(视频调 analyze_video)；"
            "查资料/攻略调 web_search 或 search_group_knowledge，严禁拿 B 站标题冒充资料；"
            "分析文件调 analyze_group_file，做表调 create_excel_table，做PPT调 create_ppt_presentation；"
            "若对方要求「长期关注/有新消息通知」可调 create_watch_monitor，复杂耗时多步调研+制作多份文档可调 submit_background_task，对方分享长期个人偏好可调 remember_user_fact；"
            "查不到或打不开必须老实说明，严禁空口说『我这就去查』『需要我整理吗』拖延，严禁在正文中输出任何 DSML/XML 标签，直接用中文给出结论。"
        )
    system_prompt = "\n\n".join(p for p in system_parts if p)

    # 3. 构造动态 User 消息
    if original:
        body_text = original[:1200]
    elif target:
        body_text = "看看被 @ 的这个人最近说的话，用你的口吻简短评价一句"
    else:
        body_text = "（对方只是叫了你一声或 @ 了你，没有说具体内容。像日常被叫到名字那样轻轻应一声就好，不要点评对方发过多少话。）"
    if context:
        body_text = f"（{target or who} 最近在群里说过这些话：\n{context[:600]}\n）\n{body_text}"
    if quote:
        body_text = f"（对方引用了一条消息：「{quote[:600]}」）\n{body_text}"
    if optional and not identity_ask:
        body_text += "\n（如果这句话不需要你接话，直接只回复 [skip]。）"

    extra_blocks: list[str] = []
    group_roster = luna_roles.roster(group_id)
    if group_roster:
        extra_blocks.append(f"【本群已登记的身份】\n{group_roster}")

    if respect and not is_special:
        extra_blocks.append("【说话人身份】对方是本群群主，语气自然平淡、不呛人即可，不要刻意称呼对方为「群主」。")

    if profile and not tool_result:
        if role:
            extra_blocks.append(f"【关于对方的长期记忆档案（请自然参考，勿生硬复读）】\n{profile}")
        else:
            extra_blocks.append(f"【对方资料】\n{profile}")

    if target_role:
        tcard = luna_roles.target_card_text(target_role)
        if tcard:
            extra_blocks.append(tcard)
    elif target:
        extra_blocks.append(f"【被 @ 的对象】对方提到了群友「{target}」。")

    long_answer = False
    if tool_result:
        extra_blocks.append(
            f"【实时工具查询结果】请直接基于下面数据，用你的角色口吻简洁转述，不要编造其他数字：\n{tool_result}"
        )
    else:
        recalled = memory.recall(group_id, original)
        if recalled:
            extra_blocks.append(f"【以前群里聊过】\n{recalled}")
        recent_sum = memory.recent_summary(group_id)
        if recent_sum:
            extra_blocks.append(f"【最近群聊概要】\n{recent_sum}")

        if is_lore(original):
            long_answer = True
            lore_text = load_lore()
            if lore_text:
                extra_blocks.append(f"【背景设定速查】\n{lore_text}")
            kb_hit = luna_kb.lookup(original)
            if kb_hit:
                extra_blocks.append(f"【知识库参考】\n{kb_hit}")

    if knowledge:
        long_answer = True
        extra_blocks.append(
            f"【本群知识库与《阴阳师》萌新 FAQ（请优先基于下面准确内容用你的角色口吻简洁作答，勿胡编）】\n{knowledge}"
        )

    if resume_research:
        long_answer = True
        extra_blocks.append(
            "【上一轮已查到的参考资料（请直接基于以下真实资料继续完成目标，若对方要求做表格/PPT请立刻调用制表或做PPT工具，勿重复浪费时间搜索）】\n"
            f"{resume_research[:4200]}"
        )

    # 仅在明显是承接追问（如「为什么呢」「然后呢」「什么意思」）时才附上近 3 分钟群聊背景，防止把无关旧话带偏
    if not context and original and len(original) <= 16 and FOLLOWUP_CUE_RE.search(original):
        try:
            now_ts = int(time.time())
            recent_items = chat_log.history(group_id, limit=5)
            recent_lines: list[str] = []
            for item in recent_items:
                if now_ts - int(item.get("ts") or 0) > 180:
                    continue
                t = str(item.get("text") or "").strip()
                if not t or t == original:
                    continue
                n = str(item.get("name") or "群友")
                recent_lines.append(f"{n}：{t[:80]}")
            if recent_lines:
                extra_blocks.append("【刚才群里的对话背景（仅用于理解追问指代）】\n" + "\n".join(recent_lines[-3:]))
        except Exception:
            pass

    if identity_ask:
        if role:
            extra_blocks.append(
                f"【身份确认·最高优先级】系统已核验当前说话人是「{role.get('name') or who}」（称呼：{who}），请明确认出对方。"
            )
        else:
            extra_blocks.append(
                f"【身份确认】当前说话人是普通群友「{speaker or '群友'}」，不是特权角色，不要认错人。"
            )

    valid_images = [p for p in (images or []) if isinstance(p, Path) and p.exists()][:2]
    if valid_images:
        extra_blocks.append("【图片】对方发来了图片，请结合图片内容用角色口吻简短回应。")
    elif not tool_result and IMAGE_MENTION_PATTERN.search(original):
        extra_blocks.append("【没有收到图片】对方好像提到了图片，但这次消息里没有附带图片，提醒对方把图发出来。")

    full_user = f"{who}：{body_text}"
    if extra_blocks:
        full_user += "\n\n" + "\n\n".join(extra_blocks)

    # 4. 组装 messages
    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    if custom_history is not None:
        messages.extend(custom_history)
    else:
        messages.extend(_load_thread(group_id))

    model_role = "main"
    if valid_images:
        model_role = "vision"
        parts: list[dict[str, Any]] = [{"type": "text", "text": full_user}]
        encoded_count = 0
        for p in valid_images:
            part = _image_part(p)
            if part:
                parts.append(part)
                encoded_count += 1
        messages.append({"role": "user", "content": parts if encoded_count else full_user})
    else:
        encoded_count = 0
        if (
            not tool_result
            and not long_answer
            and not identity_ask
            and not target
            and _simple_greeting(original)
        ):
            model_role = "fast"
        messages.append({"role": "user", "content": full_user})

    if tool_result:
        max_tokens = 380
    elif long_answer:
        max_tokens = 480
    elif is_priv:
        max_tokens = 320
    elif is_special:
        max_tokens = 300
    else:
        max_tokens = 240

    temperature = 0.35 if tool_result else 0.62
    used_fc = False

    try:
        if tool_schemas and callable(tool_executor) and not tool_result and not valid_images:
            # 原生 LLM Function Calling 循环：做表格/PPT 自动给足轮次、里程碑强制切制表工具并提升超时，防止搜索占满轮次或 40s 截断
            run = agent_run.Run(original, tool_schemas, tool_executor, cancelled=cancelled,
                                trace=(fc_state or {}).get("trace"))
            tool_schemas = run.schemas
            tool_executor = run.call
            nudged = False
            tool_names = {(s.get("function") or {}).get("name") for s in tool_schemas}
            req_blob = f"{original}\n{quote}"
            wants_excel = bool(re.search(r"(?:表格|excel|xlsx|对比表|汇总表|统计表|排行表|做表|制表)", req_blob, re.I))
            wants_ppt = bool(re.search(r"(?:ppt|pptx|幻灯片|演示文稿)", req_blob, re.I))
            file_tool_names = {
                n
                for n in (
                    "create_excel_table" if wants_excel else "",
                    "create_ppt_presentation" if wants_ppt else "",
                )
                if n
            } & tool_names
            if file_tool_names and re.search(r"做|生成|导出|整理成|制表|发到群", original):
                run.planned.extend(sorted(file_tool_names))
            file_only_schemas = [
                s for s in tool_schemas if (s.get("function") or {}).get("name") in file_tool_names
            ]
            needs_large_json = bool(tool_names & {"create_excel_table", "create_ppt_presentation"})
            fc_max_tokens = 2600 if needs_large_json else max(max_tokens, 680)
            fc_timeout = 95 if needs_large_json else 75
            max_rounds = 6 if run.complex else (4 if file_only_schemas else 3)
            last_tool_outputs: list[str] = []
            file_created = False
            try:
                fc_messages = list(messages)
                answer = None
                for _round in range(max_rounds):
                    if cancelled and cancelled():
                        return None
                    if run.pending:
                        break
                    # 压缩早期超长 tool 输出，避免多轮拼接突破上下文窗口或拖垮接口读超时
                    if len(fc_messages) > 6:
                        tot_tool_len = sum(
                            len(str(m.get("content") or "")) for m in fc_messages[2:] if m.get("role") == "tool"
                        )
                        if tot_tool_len > 7500:
                            for old_m in fc_messages[2:-2]:
                                if old_m.get("role") == "tool" and len(str(old_m.get("content") or "")) > 1000:
                                    old_m["content"] = str(old_m["content"])[:1000] + "\n…（早期工具结果已精简）"

                    # 里程碑收口：若用户明确要求做表格/PPT，且已恢复上一轮资料或已做完前期搜索，强制只留制表/做PPT工具，防止搜索占满全部轮次
                    round_tools = list(tool_schemas)
                    if file_only_schemas and not file_created:
                        force_file_now = (
                            bool(resume_research)
                            or (_round == max_rounds - 1)
                            or (_round >= 2 and len(last_tool_outputs) >= 2)
                        )
                        if force_file_now:
                            round_tools = file_only_schemas
                            t_list = " / ".join(sorted(file_tool_names))
                            nudge_line = (
                                f"\n\n【系统里程碑指令】资料已足够，请停止继续搜索或分析视频，"
                                f"立刻基于已有资料调用 {t_list} 生成真实文件（核心条目精简在 15~25 行以内，避免 JSON 过长超时）。"
                            )
                            if fc_messages and fc_messages[-1].get("role") in ("tool", "user"):
                                last_c = str(fc_messages[-1].get("content") or "")
                                if "【系统里程碑指令】" not in last_c:
                                    fc_messages[-1]["content"] = last_c + nudge_line

                    try:
                        msg_obj, _ = llm_client.chat_completion_raw(
                            fc_messages,
                            source=source,
                            model_role="main",
                            max_tokens=fc_max_tokens,
                            temperature=0.35 if _round > 0 else temperature,
                            presence_penalty=0.15,
                            tools=round_tools,
                            tool_choice="auto",
                            timeout=fc_timeout,
                        )
                    except Exception as round_exc:
                        if _round > 0 and any(k in str(round_exc) for k in ("HTTP 429", "TPM limit", "50602")):
                            # 已拿到工具真实结果但合成轮撞 TPM 限流：等待 4 秒并用干净上下文（无 tool_calls）减负重试，防 DSML 泄漏
                            time.sleep(4.0)
                            try:
                                synth_data_429 = "\n\n".join(last_tool_outputs[-3:])[:3200]
                                synth_429 = [
                                    {"role": "system", "content": system_prompt},
                                    {
                                        "role": "user",
                                        "content": (
                                            f"{full_user}\n\n"
                                            f"【已查询到的资料】\n{synth_data_429}\n\n"
                                            f"请直接用简洁自然的中文向{who}汇报重点结论，禁止输出任何 DSML/XML 标签。"
                                        ),
                                    },
                                ]
                                raw_429, _ = llm_client.chat_completion(
                                    synth_429,
                                    source=source,
                                    model_role="main",
                                    max_tokens=500,
                                    temperature=0.35,
                                    timeout=85,
                                )
                                answer = _strip_leaked_tool_markup(raw_429 or "") or None
                                if answer:
                                    break
                            except Exception:
                                pass
                            if last_tool_outputs:
                                raw_info = "\n\n".join(last_tool_outputs)[:900]
                                answer = f"{who}，模型接口刚触发每分钟限流（HTTP 429 TPM），先把我刚查到的原始资料发你：\n{raw_info}"
                                break
                        raise

                    tcalls = msg_obj.get("tool_calls") or []
                    if not tcalls:
                        raw_c = msg_obj.get("content")
                        if isinstance(raw_c, list):
                            raw_c = "".join(str(p.get("text", "")) for p in raw_c if isinstance(p, dict))
                        raw_txt = str(raw_c or "").strip()
                        # 兼容 DeepSeek V3.2 / 中转站把工具调用以裸 <｜DSML｜invoke> 泄漏到 content 的情况：直接解析并真实执行！
                        dsml_calls = _extract_dsml_tool_calls(raw_txt)
                        if dsml_calls and _round < max_rounds - 1:
                            used_fc = True
                            obs_blocks: list[str] = []
                            for fn_name, fn_args in dsml_calls[:3]:
                                try:
                                    res_str = str(tool_executor(fn_name, fn_args))
                                except Exception as texc:
                                    res_str = f"工具执行失败：{texc}"
                                if fn_name in ("create_excel_table", "create_ppt_presentation") and "失败" not in res_str[:20]:
                                    file_created = True
                                cap = 2400 if fn_name in ("fetch_webpage", "analyze_group_file", "analyze_video") else 1800
                                trimmed = res_str[:cap]
                                last_tool_outputs.append(trimmed)
                                obs_blocks.append(f"【工具结果：{fn_name}】\n{trimmed}")
                                log(f"FC(DSML-rescued) tool={fn_name} args={str(fn_args)[:80]} -> {trimmed[:80]}")
                            fc_messages.append({"role": "assistant", "content": "好的，我去查一下。"})
                            fc_messages.append(
                                {
                                    "role": "user",
                                    "content": (
                                        "系统已为你执行完上述查询，结果如下：\n\n"
                                        + "\n\n".join(obs_blocks)
                                        + "\n\n请直接用中文自然语言向对方汇报准确结论，禁止再输出任何 DSML/XML 标签。"
                                    ),
                                }
                            )
                            continue
                        cleaned_ans = _strip_leaked_tool_markup(raw_txt)
                        if not cleaned_ans and _has_leaked_tool_markup(raw_txt) and not used_fc:
                            raise RuntimeError("model returned unparsed leaked DSML markup")
                        if not nudged and run.nudge() and _round < max_rounds - 1:
                            nudged = True
                            fc_messages.append({"role": "assistant", "content": cleaned_ans or "需要核验。"})
                            fc_messages.append({"role": "user", "content": run.nudge()})
                            continue
                        answer = cleaned_ans or None
                        break

                    used_fc = True
                    # 严格先截断至最多 3 个工具调用再写入 assistant.tool_calls，保证与下方 role="tool" 数量 1:1 匹配（防 HTTP 400）
                    tcalls = tcalls[:3]
                    fc_messages.append(
                        {
                            "role": "assistant",
                            "content": _strip_leaked_tool_markup(str(msg_obj.get("content") or "")),
                            "tool_calls": tcalls,
                        }
                    )
                    for tc in tcalls:
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "").strip()
                        raw_args = fn.get("arguments")
                        parse_err = False
                        try:
                            fn_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        except Exception:
                            fn_args = {}
                            parse_err = True
                        if parse_err and fn_name in ("create_excel_table", "create_ppt_presentation"):
                            res_str = f"调用 {fn_name} 的参数 JSON 不完整（可能因内容过长被截断），请精简数据至 15~20 行以内并重新调用 {fn_name}。"
                        else:
                            try:
                                res_str = str(tool_executor(fn_name, None if parse_err else fn_args))
                            except Exception as texc:
                                res_str = f"工具执行失败：{texc}"
                            if fn_name in ("create_excel_table", "create_ppt_presentation") and "失败" not in res_str[:20]:
                                file_created = True
                        cap = 2400 if fn_name in ("fetch_webpage", "analyze_group_file", "analyze_video") else 1800
                        trimmed = res_str[:cap]
                        last_tool_outputs.append(trimmed)
                        log(f"FC tool={fn_name} args={str(fn_args)[:80]} -> {trimmed[:80]}")
                        fc_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or fn_name),
                                "content": trimmed,
                            }
                        )
                if answer is None and run.receipts:
                    answer = run.finish(None)
                if answer is None and used_fc:
                    # 工具轮次结束后，构造干净的无 tool_calls 合成上下文（给足 85s 读超时，防大上下文汇总 40s 截断）
                    n_out = max(1, len(last_tool_outputs))
                    per_cap = max(700, min(1600, 4800 // n_out))
                    synth_data = "\n\n".join(o[:per_cap] for o in last_tool_outputs)[:5000]
                    synth_messages = [
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": (
                                f"{full_user}\n\n"
                                f"【已真实查询到的全部工具结果】\n{synth_data}\n\n"
                                f"请直接用你的角色口吻、自然流畅的中文向{who}汇报清晰结论（若资料中同时有「刚官宣/前瞻即将上线」与「当前已上线且有攻略」两类最新情报，请两者都明确交代，不要漏掉刚官宣的；不要再调用任何工具，严禁输出任何 DSML/XML/代码标签）。"
                            ),
                        },
                    ]
                    raw_final, _ = llm_client.chat_completion(
                        synth_messages,
                        source=source,
                        model_role="main",
                        max_tokens=max(max_tokens, 700),
                        temperature=0.35,
                        timeout=85,
                    )
                    answer = _strip_leaked_tool_markup(raw_final or "") or None
                    if not answer and last_tool_outputs:
                        answer = f"{who}，我帮你查到的重点资料如下：\n" + "\n".join(last_tool_outputs[-2:])[:900]
            except Exception as fc_exc:
                err_s = str(fc_exc)
                # 限流(429) / 鉴权(401) / 余额(402) 不再立刻重复请求加重限流，直接透传报错
                if any(code in err_s for code in ("HTTP 429", "HTTP 401", "HTTP 402", "TPM limit")):
                    raise
                log(f"FC fallback to plain chat: {fc_exc}")
                # 若前几轮工具已执行成功（如已生成文件/已查到网页），优先用精简版结果+85s超时合成，绝不丢弃成果
                if used_fc and last_tool_outputs:
                    synth_fb = "\n\n".join(o[:900] for o in last_tool_outputs[-4:])[:3200]
                    fb_msgs = [
                        {"role": "system", "content": system_prompt},
                        {
                            "role": "user",
                            "content": (
                                f"{full_user}\n\n"
                                f"【已真实执行的工具结果】\n{synth_fb}\n\n"
                                f"请直接用自然流畅的中文向{who}汇报准确结果，严禁输出任何 DSML/XML 标签。"
                            ),
                        },
                    ]
                    answer, _ = llm_client.chat_completion(
                        fb_msgs,
                        source=source,
                        model_role="main",
                        max_tokens=max(max_tokens, 600),
                        temperature=0.35,
                        timeout=85,
                    )
                else:
                    fallback_messages = list(messages)
                    # 若模型调用 tools 超时/不支持，先在本地直接执行网页/视频/搜索补抓，避免降级成纯聊天胡编或敷衍
                    try:
                        pre_data = _local_research_fallback(original, quote)
                        if pre_data:
                            last_tool_outputs.append(pre_data[:2400])
                            fallback_messages.append(
                                {
                                    "role": "system",
                                    "content": f"【系统已代为查到的真实资料（请直接基于以下内容回答结论，不要说「我这就去查」或反问「需要整理吗」）】\n{pre_data[:3200]}",
                                }
                            )
                    except Exception:
                        pass
                    answer, _ = llm_client.chat_completion(
                        fallback_messages,
                        source=source,
                        model_role=model_role,
                        max_tokens=max(max_tokens, 600),
                        temperature=0.4,
                        presence_penalty=0.2,
                        images=encoded_count,
                        timeout=85,
                    )
            finally:
                if isinstance(fc_state, dict):
                    fc_state["collected_outputs"] = list(last_tool_outputs)
                    fc_state["file_created"] = file_created
                    fc_state["wants_file"] = bool(file_only_schemas)
        else:
            try:
                answer, _ = llm_client.chat_completion(
                    messages,
                    source=source,
                    model_role=model_role,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    presence_penalty=0.2,
                    images=encoded_count,
                )
            except Exception as plain_exc:
                # 当前模型不支持视觉输入（如默认 deepseek-chat 返回 HTTP 400）时自动降级纯文本回复，避免整条消息静默失败
                if encoded_count > 0 and "HTTP 400" in str(plain_exc):
                    log(f"vision model rejected image (HTTP 400), retrying text-only: {plain_exc}")
                    text_only_msgs = list(messages[:-1]) + [
                        {
                            "role": "user",
                            "content": f"{full_user}\n（系统提示：对方发了或引用了图片，但当前配置的模型不支持识图，请先回答文字问题并温柔提醒如需看图可在设置面板配置支持视觉的 visionModel。）",
                        }
                    ]
                    answer, _ = llm_client.chat_completion(
                        text_only_msgs,
                        source=source,
                        model_role="main",
                        max_tokens=max_tokens,
                        temperature=temperature,
                        presence_penalty=0.2,
                        images=0,
                    )
                else:
                    raise
    except Exception as exc:
        log(f"LLM reply failed: {exc}")
        if run and (run.receipts or run.errors or run.required):
            return run.finish(None)
        if tool_result:
            return tool_result
        return None

    if run:
        answer = run.finish(answer)
    if not answer:
        return None

    answer = _strip_leaked_tool_markup(answer).strip().strip('"“”')
    if not answer:
        return None
    if optional and "[skip]" in answer.lower():
        return None
    if used_fc:
        answer = re.sub(r"\n{3,}", "\n\n", answer).strip()
    else:
        answer = re.sub(r"\n+", " ", answer).strip()
    if is_special:
        answer = _rude_check(answer, role)

    if cancelled and cancelled():
        return None
    if not skip_thread_save:
        _append_thread(group_id, f"{who}：{original[:200]}", answer)
    return answer
