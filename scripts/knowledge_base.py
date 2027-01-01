"""可编辑群知识库与《阴阳师》萌新专属 FAQ 检索（命中才注入上下文，不占普通闲聊 Token）。"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import storage_utils

ROOT = Path(__file__).resolve().parent.parent
FAQ_PATH = ROOT / "logs" / "group-faq.json"
_LOCK = threading.RLock()

DEFAULT_FAQ_ENTRIES: list[dict[str, Any]] = [
    {
        "id": 1,
        "category": "群规与入群",
        "title": "本群基本规矩与萌新求助方式",
        "keywords": ["群规", "规矩", "禁广告", "外链", "求助", "晒卡", "萌新交流"],
        "answer": (
            "1. 本群是《阴阳师》萌新交流群，禁止发广告、兼职刷单、买卖账号、代充引流、外挂及推广二维码（违者会自动撤回并禁言）；\n"
            "2. 问配队/御魂问题时尽量带上自己已有的式神截图、当前练度和想打的副本（探索/魂土/魂王/逢魔/道馆/斗技），群里大佬更好帮你配；\n"
            "3. 友善交流，不引战不刷屏，祝大家早日出头、满速招财！"
        ),
        "updatedAt": 0,
    },
    {
        "id": 2,
        "category": "新手开荒",
        "title": "阴阳师新手前期必练式神与开荒优先级",
        "keywords": ["开荒", "新手", "萌新", "练什么", "式神推荐", "六星", "升星", "黑蛋", "狗粮"],
        "answer": (
            "新手开荒先练「1个群体输出 + 1个打火机 + 1个拉条 + 1个增伤辅助」：\n"
            "• 核心群体输出（优先第一个 6 星）：阿修罗、天照、须佐之男、季、姑获鸟/麓铭大岳丸（前期过渡），优先喂黑蛋给版本 T0 泛用输出（如天照/须佐/阿修罗）；\n"
            "• 供火打火机：因幡辉夜姬（顶配爆伤火）、千姬、追月神、座敷童子（R卡零成本先用，觉醒满技能即可）；\n"
            "• 拉条/加速：山兔（R卡便宜好用，速度堆最高）、镰鼬、面灵气；\n"
            "• 增伤辅助：不见岳、食灵、绘世花鸟卷、丑时之女（草人打逢魔/BOSS必练 R 卡）、铁鼠（金币加成）。\n"
            "切记：前期黑蛋非常珍贵，别喂给 R/SR 卡和仓管 SSR，先集中养满 1~2 个主力 6 星推图！"
        ),
        "updatedAt": 0,
    },
    {
        "id": 3,
        "category": "御魂攻略",
        "title": "御魂副本刷取路线（魂十 / 魂土 / 魂王 / 业原火）与留胚原则",
        "keywords": ["御魂", "魂十", "魂土", "悲鸣", "魂王", "神罚", "业原火", "破势", "狂骨", "海月", "招财", "胚子", "强化"],
        "answer": (
            "• 刷取阶段：前期先组队蹭司机打八岐大蛇第 10 层（魂十）拿 6 星御魂；能稳定组队后主刷「巫女大蛇·悲鸣（魂土）」，周二招财、周四针女/心眼、周五破势/狂骨/日女最值得开加成刷；练度更高后再进「神罚（魂王）」；\n"
            "• 常用输出御魂：破势、狂骨、海月火玉、隐念、针女、心眼、歌伎（2件套）；\n"
            "• 常用辅助御魂：招财猫、火灵、遗念火、共潜、蚌精、涂佛；\n"
            "• 御魂留胚口诀：2/4/6 号位优先留主属性对的 6 星（2号速度/攻击、4号攻击/命中/抵抗、6号暴击/爆伤）；副属性带「速度」的 2/4 腿胚子一律先赌 +3/+6，歪了就及时止损当狗粮！"
        ),
        "updatedAt": 0,
    },
    {
        "id": 4,
        "category": "资源规划",
        "title": "勾玉、蓝票、体力与黑蛋怎么花最划算",
        "keywords": ["勾玉", "蓝票", "神秘的符咒", "体力", "黑蛋", "御行达摩", "抽卡", "永久勾玉卡", "百鬼夜行"],
        "answer": (
            "• 勾玉：新手存够 666 勾玉优先买「永久勾玉卡」（终身回本）；平时尽量别单抽，留着等新 SSR/SP 概率 UP 或大型周年/春节活动；\n"
            "• 蓝票：只在「未收录 / 概率 UP / 100 抽保底」活动期抽，非活动期忍住手！\n"
            "• 体力：每天领结界寄养、寮补给、花合战、地域鬼王、逢魔之时；前期体力别乱买商城礼包，活动爬塔（收益最高）时集中用体力刷；\n"
            "• 勋章/荣誉/魅力：每周商店必换黑蛋（御行达摩）和黑蛋碎片、蓝票、四星/五星白蛋！"
        ),
        "updatedAt": 0,
    },
    {
        "id": 5,
        "category": "日常玩法",
        "title": "每日必做日常清单（逢魔 / 结界突破 / 寮道馆 / 地域鬼王）",
        "keywords": ["日常", "每天做什么", "逢魔", "逢魔之时", "道馆", "突破", "结界", "地域鬼王", "阴界之门", "狩猎战"],
        "answer": (
            "每天花 15~30 分钟清完高收益日常即可，不用硬肝：\n"
            "1. 结界寄养：优先蹭好友的高星太鼓（勾玉）或斗鱼（体力）结界卡；\n"
            "2. 逢魔之时（每天 17:00~22:00）：点 4 次现世事件 + 打一次逢魔 BOSS（胧车/土蜘蛛/荒骷髅/地震鲶/蜃气楼等），白嫖大量勾玉、体力和首领御魂；\n"
            "3. 地域鬼王：每天至少打 1 次（鸟巢/华南鸟等热门简单本），轻松拿勾玉和声望；\n"
            "4. 阴阳寮任务：每天做寮 30 任务、蹭寮宴会、周一~周四 19:00 狩猎战（麒麟）、周五~周日 19:00 阴界之门（打到 50 层拿满黑蛋碎片）；\n"
            "5. 花合战：顺手清每日任务拿黑蛋碎片与插画皮肤。"
        ),
        "updatedAt": 0,
    },
    {
        "id": 6,
        "category": "术语速查",
        "title": "阴阳师群聊常见黑话与术语解释",
        "keywords": ["术语", "黑话", "什么意思", "出头", "招财猫", "一速", "爆伤", "满暴", "魂土", "司机", "打手", "真蛇", "契灵"],
        "answer": (
            "• 满暴 / 满爆：暴击率达到 100%（式神面板白字 + 御魂绿字 >= 100%），输出才稳定不白字；\n"
            "• 出头 / 招财头：指 1/3/4/5/6 号位副属性歪到极限（通常 >= +16~17 速度）的极品速度御魂；\n"
            "• 司机 / 打手：组队刷御魂时，出体力和火/辅助的人叫「司机」，出主力输出式神清怪的人叫「打手」；\n"
            "• 111 / 555：指式神的三个技能等级（例如 111=没喂黑蛋，555=三技能全满）；\n"
            "• 挖土：刷魂土（巫女大蛇·悲鸣）；爬塔：大型活动循环副本（新手赚御魂和资源最快途径）。"
        ),
        "updatedAt": 0,
    },
]

_STOP_WORDS = {
    "请问", "一下", "怎么", "什么", "哪个", "哪里", "为什么", "可以", "应该", "需要", "有没有",
    "告诉", "帮我", "帮忙", "问问", "了解", "一下下", "哥哥", "穹", "穹妹", "春日野穹",
    "今天", "明天", "现在", "大家", "你们", "我们", "这个", "那个", "啊", "呢", "吗", "呀", "哦",
}


_FAQ_CACHE: tuple[str, float, list[dict[str, Any]]] = ("", -1.0, [])


def _ensure_initialized() -> list[dict[str, Any]]:
    global _FAQ_CACHE
    path_key = str(FAQ_PATH)
    if FAQ_PATH.exists():
        try:
            mtime = FAQ_PATH.stat().st_mtime
            if _FAQ_CACHE[0] == path_key and _FAQ_CACHE[1] == mtime:
                return [dict(x) for x in _FAQ_CACHE[2]]
            data = json.loads(FAQ_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(data, list):
                parsed = [x for x in data if isinstance(x, dict)]
                _FAQ_CACHE = (path_key, mtime, parsed)
                return [dict(x) for x in parsed]
        except Exception:
            pass
    now = int(time.time())
    seeded = [{**item, "updatedAt": now} for item in DEFAULT_FAQ_ENTRIES]
    save_entries(seeded)
    return [dict(x) for x in seeded]


def load_entries() -> list[dict[str, Any]]:
    with _LOCK:
        return _ensure_initialized()


def save_entries(entries: list[dict[str, Any]]) -> None:
    global _FAQ_CACHE
    storage_utils.atomic_write_json(FAQ_PATH, entries, trailing_newline=False)
    try:
        _FAQ_CACHE = (str(FAQ_PATH), FAQ_PATH.stat().st_mtime, [dict(x) for x in entries])
    except Exception:
        _FAQ_CACHE = ("", -1.0, [])


def upsert_entry(payload: dict[str, Any]) -> dict[str, Any]:
    title = str(payload.get("title") or "").strip()[:80]
    answer = str(payload.get("answer") or "").strip()[:1600]
    category = str(payload.get("category") or "群知识").strip()[:30] or "群知识"
    raw_kws = payload.get("keywords")
    if isinstance(raw_kws, str):
        kws = [k.strip() for k in re.split(r"[,，、/\s]+", raw_kws) if k.strip()]
    elif isinstance(raw_kws, list):
        kws = []
        for item in raw_kws:
            kws.extend(k.strip() for k in re.split(r"[,，、/\s]+", str(item)) if k.strip())
    else:
        kws = []
    if not title or not answer:
        raise ValueError("标题和回答内容不能为空")

    with _LOCK:
        entries = _ensure_initialized()
        raw_id = payload.get("id")
        now = int(time.time())
        if raw_id is not None and str(raw_id).strip().isdigit():
            eid = int(raw_id)
            for idx, item in enumerate(entries):
                if int(item.get("id", -1)) == eid:
                    updated = {
                        "id": eid,
                        "category": category,
                        "title": title,
                        "keywords": kws[:25],
                        "answer": answer,
                        "updatedAt": now,
                    }
                    entries[idx] = updated
                    save_entries(entries)
                    return updated
        next_id = max((int(x.get("id") or 0) for x in entries), default=0) + 1
        created = {
            "id": next_id,
            "category": category,
            "title": title,
            "keywords": kws[:25],
            "answer": answer,
            "updatedAt": now,
        }
        entries.append(created)
        save_entries(entries)
        return created


def delete_entry(entry_id: int) -> bool:
    with _LOCK:
        entries = _ensure_initialized()
        kept = [x for x in entries if int(x.get("id", -1)) != int(entry_id)]
        if len(kept) == len(entries):
            return False
        save_entries(kept)
        return True


def _bigrams(text: str) -> set[str]:
    clean = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]+", "", text.lower())
    out: set[str] = set()
    for word in re.findall(r"[a-z0-9]{2,}", clean):
        out.add(word)
    cjk = "".join(re.findall(r"[\u4e00-\u9fa5]+", clean))
    for i in range(len(cjk) - 1):
        bg = cjk[i : i + 2]
        if bg not in _STOP_WORDS:
            out.add(bg)
    return out


def search_entries(query: str, *, limit: int = 3, min_score: float = 3.0) -> list[dict[str, Any]]:
    """按关键词精确命中 + 中文二元词重叠检索最相关的群 FAQ 条目。"""
    q = str(query or "").strip()
    if len(q) < 2:
        return []
    q_low = q.lower()
    q_bi = _bigrams(q)
    entries = load_entries()
    scored: list[tuple[float, dict[str, Any]]] = []

    for item in entries:
        score = 0.0
        title = str(item.get("title") or "")
        cat = str(item.get("category") or "")
        ans = str(item.get("answer") or "")
        kws = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]

        # 1. 关键词直接出现在问题中（最高置信度）
        for kw in kws:
            kl = kw.lower()
            if len(kl) >= 2 and kl in q_low:
                score += 4.5 + min(3.0, len(kl) * 0.4)
            elif len(q_low) >= 2 and q_low in kl:
                score += 3.5

        # 2. 标题与分类匹配
        tl = title.lower()
        if q_low in tl and len(q_low) >= 2:
            score += 5.0
        if cat and cat.lower() in q_low:
            score += 2.5

        # 3. 中文二元词重叠（用于口语化表达）
        if q_bi:
            t_bi = _bigrams(f"{title} {' '.join(kws)}")
            overlap_t = len(q_bi & t_bi)
            if overlap_t:
                score += overlap_t * 1.6
            a_bi = _bigrams(ans)
            overlap_a = len(q_bi & a_bi)
            if overlap_a >= 2:
                score += min(3.0, overlap_a * 0.55)

        if score >= min_score:
            scored.append((score, item))

    scored.sort(key=lambda x: (-x[0], int(x[1].get("id") or 0)))
    return [item for _, item in scored[: max(1, int(limit))]]


def build_prompt_context(query: str, *, limit: int = 2) -> str:
    """命中群知识库时生成精简注入块，未命中返回空字符串（零 Token 开销）。"""
    hits = search_entries(query, limit=limit, min_score=4.2)
    if not hits:
        return ""
    blocks: list[str] = []
    for item in hits:
        blocks.append(f"【{item.get('category') or '群知识'} · {item.get('title')}】\n{item.get('answer')}")
    return "\n\n".join(blocks)
