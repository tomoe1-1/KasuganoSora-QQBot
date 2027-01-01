"""命中才查的小工具：天气、时间、算数、B 站搜索，不占普通聊天的 prompt。"""

from __future__ import annotations

import ast
import html
import operator
import re
import time
from datetime import datetime

import requests

WEATHER_WORDS = re.compile(
    r"(天气|气温|温度|下雨|有雨|下雪|降雪|刮风|风大|带伞|冷不冷|热不热|暖和吗|穿什么|天气预报|预报|空气质量)"
)
OUTDOOR_WEATHER_WORDS = re.compile(
    r"(户外|钓鱼|野钓|路亚|露营|野餐|爬山|徒步|骑行|郊游|出游|出门|外出|逛街|晒被子|晾衣服|洗车|打球|跑步|放风筝)"
)
DAY_WORDS = re.compile(r"(今日|明日|今天|明天|后天|大后天|现在|周末)")
CALC_WORDS = re.compile(r"(算一下|算算|计算|等于多少|等于几|[0-9]\s*[+\-*/×÷^%]\s*[0-9])")
TIME_WORDS = re.compile(
    r"(?:现在几点|几点了|几点钟|现在(?:什么)?时间|当前时间|今天几号|今天(?:是)?(?:星期几|周几|几月几号))"
)
NON_WEATHER_TEMP_RE = re.compile(r"(?:cpu|gpu|显卡|处理器|主板|硬盘|内存|体温|发烧|水温|油温|色温|熔点|沸点)", re.I)
DATE_EXPR_RE = re.compile(r"(?<!\d)20\d{2}[-/]\d{1,2}[-/]\d{1,2}(?!\d)")
SLOT_SLASH_RE = re.compile(r"\d+(?:/\d+)+\s*(?:号位|号|楼|层|章|节|期|级|件套)")
BILI_QUERY = re.compile(
    r"(?:b站|哔哩哔哩|哔哩|小破站)\s*(?:上)?\s*(?:搜|搜索|找|查|看看|有没有|推荐)\s*(?:一下|下)?\s*(.+)",
    re.I,
)
CITY_AFTER = re.compile(r"(?:天气|气温|温度|预报)[^\u4e00-\u9fa5]*([\u4e00-\u9fa5]{2,8})")
CITY_BEFORE = re.compile(
    r"([\u4e00-\u9fa5]{2,8})(?:今日|明日|今天|明天|后天|大后天|现在|目前|当前|最近|这几天)?(?:的|会|要|下不下)?(?:天气|气温|温度|下雨|有雨|下雪|刮风|带伞|冷不冷|热不热|预报)"
)
CITY_AFTER_DAY = re.compile(
    r"(?:今日|明日|今天|明天|后天|大后天|现在|周末)\s*(?:去|在|到)?([\u4e00-\u9fa5]{2,5}?)(?:可以|适合|能|能不能|好不好|行不行|会|要|的|天气|气温|下雨|户外|钓鱼|露营|爬山|徒步|骑行|郊游|出游|出门|洗车|晒被子)"
)
CITY_BEFORE_OUTDOOR = re.compile(
    r"([\u4e00-\u9fa5]{2,5}?)(?:今日|明日|今天|明天|后天|大后天|周末)?(?:可以|适合|能|能不能)?(?:去)?(?:户外|钓鱼|野钓|露营|野餐|爬山|徒步|骑行|郊游|出游|洗车|晒被子)"
)
SKIP_CITY = {
    "今日", "明日", "今天", "明天", "后天", "大后天", "现在", "目前", "当前", "实时", "周末",
    "外面", "这里", "那里", "天气", "气温", "温度", "预报", "多少", "怎么样", "请问", "查一下",
    "冷不冷", "热不热", "可以", "适合", "户外", "钓鱼", "出门", "我们", "大家", "哥哥",
}
CITY_PREFIX_NOISE = re.compile(r"^(?:请问|帮我|查一下|查下|看看|问一下|问下|今日|明日|今天|明天|后天|大后天|现在|目前|当前|实时|最近|周末|这儿|这里|去|在|到)+")
CITY_SUFFIX_NOISE = re.compile(r"(?:今日|明日|今天|明天|后天|大后天|现在|目前|当前|那边|这边|市|区|的|会|要|可以|适合|能|去|玩|旅游|出差|带天气卡片图|天气卡片图|天气卡片|卡片图|卡片|卡图)+$")
MATH_OP_RE = re.compile(r"[+\-*/%^()]")

WEATHER_CODES = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴", 45: "有雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 61: "小雨", 63: "中雨", 65: "大雨",
    71: "小雪", 73: "中雪", 75: "大雪", 80: "阵雨", 81: "强阵雨", 82: "暴雨",
    95: "雷暴", 96: "雷暴伴冰雹", 99: "强雷暴伴冰雹",
}

OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}

BILI_CACHE: dict[str, tuple[float, str]] = {}
BILI_TTL = 300
_GEO_CACHE: dict[str, tuple[float, dict]] = {}
_WEATHER_CACHE: dict[tuple[str, int], tuple[float, str]] = {}
_WEATHER_TTL = 600


def log(message: str) -> None:
    print(f"[tools] {message}", flush=True)


def _play(value) -> str:
    try:
        number = int(value)
    except Exception:
        return "?"
    if number >= 100_000_000:
        return f"{number / 100_000_000:.1f}亿"
    if number >= 10_000:
        return f"{number / 10_000:.1f}万"
    return str(number)


def bili_search(word: str) -> str:
    word = re.sub(r"(的)?(视频|相关)$", "", (word or "").strip()).strip()
    if not word or word in ("一下", "下", "分享", "视频", "直播", "更新"):
        return "没说要搜什么，问一下关键词。"
    cached = BILI_CACHE.get(word)
    if cached and time.time() - cached[0] < BILI_TTL:
        return cached[1]
    try:
        response = requests.get(
            "https://api.bilibili.com/x/web-interface/search/all/v2",
            params={"keyword": word, "page": 1},
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
                "Referer": "https://www.bilibili.com/",
            },
            timeout=15,
        )
        response.raise_for_status()
        data = response.json()
        if int(data.get("code", 0) or 0) != 0:
            log(f"bili search api code={data.get('code')} msg={data.get('message')}")
            return "B站搜索暂时触发风控限流，请稍后再试。"
        videos = []
        for block in (data.get("data") or {}).get("result") or []:
            if block.get("result_type") != "video":
                continue
            videos = block.get("data") or []
            break
        videos = [
            item for item in (videos or []) if item.get("bvid") and item.get("title")
        ][:3]
        if not videos:
            return f"B站没搜到「{word}」。"
        lines = [f"B站搜「{word}」："]
        for index, video in enumerate(videos, 1):
            title = html.unescape(re.sub(r"<[^>]+>", "", str(video.get("title") or ""))).strip()
            author = str(video.get("author") or "未知 UP")
            duration = str(video.get("duration") or "")
            lines.append(
                f"{index}. {title} — {author}，{_play(video.get('play'))}播放"
                + (f"，{duration}" if duration else "")
            )
            lines.append(f"   https://www.bilibili.com/video/{video.get('bvid')}")
        result = "\n".join(lines)
        BILI_CACHE[word] = (time.time(), result)
        if len(BILI_CACHE) > 100:
            for key in list(BILI_CACHE)[:50]:
                BILI_CACHE.pop(key, None)
        return result
    except Exception as exc:
        log(f"bili search failed: {exc}")
        return "B站搜索暂时失败，可能触发了风控限流。"


def clean_city(city: str) -> str:
    c = re.split(r"[（(【\[\s,，。!?！？]", (city or "").strip())[0].strip()
    c = CITY_PREFIX_NOISE.sub("", c)
    c = re.sub(r"^(今日|明日|今天|明天|后天|现在|目前|当前|实时)+", "", c).strip()
    c = CITY_SUFFIX_NOISE.sub("", c).strip()
    return c


def extract_city(text: str) -> str:
    """从自然语言天气/户外活动问句中准确提取城市名（兼容「今日南充天气」「今日天气 南充」「明天南充可以户外钓鱼吗」）。"""
    value = (text or "").strip()
    if not value:
        return ""
    for pat in (CITY_BEFORE, CITY_AFTER, CITY_AFTER_DAY, CITY_BEFORE_OUTDOOR):
        m = pat.search(value)
        if m:
            cand = clean_city(m.group(1))
            if cand and cand not in SKIP_CITY and len(cand) >= 2:
                return cand
    return ""


def weather(city: str, tomorrow: bool = False, day_offset: int = 0) -> str:
    city = clean_city(city)
    if not city or city in SKIP_CITY:
        return "没说是哪个城市，问一下对方在哪。"
    offset = max(day_offset, 1 if tomorrow else 0)
    now_ts = time.time()
    wkey = (city, offset)
    wcached = _WEATHER_CACHE.get(wkey)
    if wcached and now_ts - wcached[0] < _WEATHER_TTL:
        return wcached[1]
    try:
        gcached = _GEO_CACHE.get(city)
        if gcached and now_ts - gcached[0] < 86400:
            place = gcached[1]
        else:
            geo_resp = requests.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": city, "count": 1, "language": "zh", "format": "json"},
                timeout=8,
            )
            geo_resp.raise_for_status()
            results = (geo_resp.json().get("results") or [])
            if not results:
                return f"没找到「{city}」的天气。"
            place = results[0]
            _GEO_CACHE[city] = (now_ts, place)
            if len(_GEO_CACHE) > 200:
                for k in list(_GEO_CACHE)[:100]:
                    _GEO_CACHE.pop(k, None)
        fc_resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
                "timezone": "auto",
                "forecast_days": max(2, offset + 1),
            },
            timeout=8,
        )
        fc_resp.raise_for_status()
        data = fc_resp.json()
        current = data.get("current") or {}
        daily = data.get("daily") or {}
        highs = daily.get("temperature_2m_max") or []
        lows = daily.get("temperature_2m_min") or []
        dcodes = daily.get("weather_code") or []
        rain_probs = daily.get("precipitation_probability_max") or []
        wind_maxs = daily.get("wind_speed_10m_max") or []
        name = place.get("name") or city

        if offset > 0 and len(highs) > offset and len(lows) > offset:
            tcode = dcodes[offset] if len(dcodes) > offset else None
            tdesc = WEATHER_CODES.get(int(tcode), "多云") if tcode is not None else "未知"
            day_label = {1: "明天", 2: "后天", 3: "大后天"}.get(offset, f"{offset}天后")
            extras = []
            if len(rain_probs) > offset and rain_probs[offset] is not None:
                extras.append(f"降水概率 {rain_probs[offset]}%")
            if len(wind_maxs) > offset and wind_maxs[offset] is not None:
                extras.append(f"最大风速 {wind_maxs[offset]} km/h")
            tail = ("，" + "，".join(extras)) if extras else ""
            out_s = f"{name}{day_label}：{tdesc}，气温 {lows[offset]}~{highs[offset]}°C{tail}"
        else:
            code = current.get("weather_code")
            desc = WEATHER_CODES.get(int(code), "说不准") if code is not None else "说不准"
            high = highs[0] if highs else "?"
            low = lows[0] if lows else "?"
            rain_today = f"，降水概率 {rain_probs[0]}%" if rain_probs and rain_probs[0] is not None else ""
            out_s = (
                f"{name}：{desc}，现在 {current.get('temperature_2m', '?')}°C，"
                f"体感 {current.get('apparent_temperature', '?')}°C，"
                f"今天 {low}~{high}°C，湿度 {current.get('relative_humidity_2m', '?')}%，"
                f"风速 {current.get('wind_speed_10m', '?')} km/h{rain_today}"
            )
        _WEATHER_CACHE[wkey] = (now_ts, out_s)
        if len(_WEATHER_CACHE) > 200:
            for k in list(_WEATHER_CACHE)[:100]:
                _WEATHER_CACHE.pop(k, None)
        return out_s
    except Exception as exc:
        log(f"weather failed: {exc}")
        return "天气查不到，网络可能不通。"


def calc(text: str) -> str | None:
    raw = text or ""
    # 排除日期格式（如 2026-10-12）和游戏槽位/编号（如 1/2/3号位、2/4/6号位）
    if DATE_EXPR_RE.search(raw) or SLOT_SLASH_RE.search(raw):
        return None
    expr = raw.replace("×", "*").replace("÷", "/").replace("（", "(").replace("）", ")")
    expr = expr.replace("^", "**")
    expr = re.sub(r"(算一下|算算|计算|等于多少|等于几|多少|请|帮我|[？?，。,])", " ", expr)
    expr = re.sub(r"[^0-9+\-*/().%\s]", "", expr).strip()
    if not expr or len(expr) > 60:
        return None
    # 必须包含运算符，防止把「2026年还有多少天」误判成 2026 = 2026
    if not MATH_OP_RE.search(expr):
        return None
    try:
        node = ast.parse(expr, mode="eval").body
        if not isinstance(node, (ast.BinOp, ast.UnaryOp)):
            return None
        value = _eval(node)
        if isinstance(value, float):
            if value.is_integer():
                value = int(value)
            else:
                value = round(value, 6)
        return f"{expr} = {value}"
    except Exception:
        return None


def _eval(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        left, right = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 32 or abs(left) > 1e6):
            raise ValueError("too big")
        return OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.USub, ast.UAdd):
        return OPS[type(node.op)](_eval(node.operand))
    raise ValueError("bad expression")


def clock(text: str) -> str:
    now = datetime.now()
    weekday = "一二三四五六日"[now.weekday()]
    if "几点" in text or "时间" in text:
        return f"{now:%Y-%m-%d %H:%M}，周{weekday}"
    return f"{now:%Y-%m-%d}，周{weekday}"


def run(text: str) -> tuple[str, str] | None:
    value = (text or "").strip()
    if not value:
        return None
    matched_bili = BILI_QUERY.search(value)
    if matched_bili and not re.search(r"(?:https?://|b23\.tv|BV1[0-9A-Za-z]{9}|分析|总结|讲了啥|讲什么|结论)", value, re.I):
        word = re.sub(r"(的)?(视频|相关)$", "", matched_bili.group(1).strip()).strip()
        if word and word not in ("一下", "下", "分享", "视频", "直播", "更新"):
            return "bili", bili_search(word)
    is_explicit_weather = bool(WEATHER_WORDS.search(value)) and not bool(NON_WEATHER_TEMP_RE.search(value))
    is_outdoor_weather = bool(OUTDOOR_WEATHER_WORDS.search(value) and DAY_WORDS.search(value))
    if is_explicit_weather or is_outdoor_weather:
        city = extract_city(value)
        if is_explicit_weather or city:
            offset = (
                3 if "大后天" in value
                else (2 if "后天" in value else (1 if ("明天" in value or "明日" in value) else 0))
            )
            return "weather", weather(city, offset == 1, day_offset=offset)
    if CALC_WORDS.search(value) and re.search(r"\d", value):
        result = calc(value)
        if result:
            return "calc", result
    if TIME_WORDS.search(value):
        return "time", clock(value)
    return None
