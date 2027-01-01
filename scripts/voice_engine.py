"""Muse 语音交互引擎（ASR 语音转文字 + TTS 文字转语音，零重型依赖）。

特点：
- 复用内置 NapCatQQ 原生 FFmpeg / SILK 编解码：收发 QQ 语音条只需标准 MP3/WAV
- TTS 三路无缝切换：
  1. OpenAI 兼容 /audio/speech（硅基流动 CosyVoice2 / GPT-SoVITS 穹声线 / OpenAI tts-1）
  2. 免费免 Key 微软 Edge 神经语音（默认 zh-CN-XiaoyiNeural 温柔少女声线）
  3. Windows 本地 SAPI5 离线保底（零网络零密钥也能稳定生成 WAV 语音）
- ASR 对接 OpenAI 兼容 /audio/transcriptions（兼容硅基流动免费 FunAudioLLM/SenseVoiceSmall、OpenAI Whisper）
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import subprocess
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import websocket

import bot_config

ROOT = Path(__file__).resolve().parent.parent
VOICE_DIR = ROOT / "logs" / "voice"

_EDGE_TRUSTED_CLIENT_TOKEN = "6A5AA1D4EAFF4E9FB37E23D68491D6F4"
_EDGE_WSS_BASE = "wss://speech.platform.bing.com/consumer/speech/synthesize/readaloud/edge/v1"
_WIN_EPOCH_OFFSET = 11644473600

_VOICE_WANT_RE = re.compile(
    r"(?:用语音(?:说|回复|发|念|读|告诉我)|语音回复|发(?:个|条|段)?语音|念给我听|读给我听|说给我听)"
)


def clean_text_for_speech(text: str, *, max_chars: int = 220) -> str:
    """清洗 Markdown、网址、CQ码、任务编号、表情标记与括号描写，得到自然口语朗读文本。"""
    s = str(text or "")
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"\[CQ:[^\]]+\]", "", s)
    s = re.sub(r"\[face:\d+\]", "", s)
    s = re.sub(r"#[MPW]\d{2,4}\b", "", s, flags=re.I)
    s = re.sub(r"[（(][^）)]{0,18}(?:叹气|轻笑|脸红|嘟嘴|点头|摇头|撇嘴|小声)[^）)]{0,18}[）)]", "", s)
    s = re.sub(r"[`*_#>~|]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        cut = s[:max_chars]
        for sep in ("。", "！", "？", "!", "?", "；", ";"):
            idx = cut.rfind(sep)
            if idx >= max_chars // 2:
                cut = cut[: idx + 1]
                break
        s = cut
    return s


def wants_voice_reply(
    user_text: str,
    *,
    has_incoming_audio: bool = False,
    voice_cfg: dict[str, Any] | None = None,
) -> bool:
    vc = voice_cfg if voice_cfg is not None else bot_config.get_voice_config()
    if not vc.get("ttsEnabled", True):
        return False
    mode = str(vc.get("replyMode") or "smart").strip().lower()
    if mode == "off":
        return False
    if mode == "always":
        return True
    # smart（默认）：收到语音消息，或用户明确要求语音回复/念出来
    if has_incoming_audio:
        return True
    return bool(_VOICE_WANT_RE.search(str(user_text or "")))


def _edge_sec_ms_gec() -> str:
    ticks = time.time() + _WIN_EPOCH_OFFSET
    ticks -= ticks % 300
    ticks_100ns = int(ticks * 1e7)
    raw = f"{ticks_100ns}{_EDGE_TRUSTED_CLIENT_TOKEN}"
    return hashlib.sha256(raw.encode("ascii")).hexdigest().upper()


def _synth_edge_tts(
    spoken: str,
    voice: str,
    out_path: Path,
    *,
    vc: dict[str, Any] | None = None,
) -> Path:
    """纯 Python 连接微软 Edge 神经语音合成 MP3（无需第三方库）。"""
    vc = vc if isinstance(vc, dict) else bot_config.get_voice_config()
    gec_ver = str(vc.get("edgeSecMsGecVersion") or "1-130.0.2849.68").strip()
    edge_origin = str(vc.get("edgeOrigin") or "chrome-extension://jdiccldimpdaibmpdkjnbmckianbfold").strip()
    edge_ua = str(
        vc.get("edgeUserAgent")
        or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"
    ).strip()
    conn_id = uuid.uuid4().hex
    req_id = uuid.uuid4().hex
    gec = _edge_sec_ms_gec()
    url = (
        f"{_EDGE_WSS_BASE}?TrustedClientToken={_EDGE_TRUSTED_CLIENT_TOKEN}"
        f"&Sec-MS-GEC={gec}&Sec-MS-GEC-Version={gec_ver}&ConnectionId={conn_id}"
    )
    headers = [
        f"Origin: {edge_origin}",
        f"User-Agent: {edge_ua}",
    ]
    ts_str = datetime.now(timezone.utc).strftime("%a %b %d %Y %H:%M:%S GMT+0000 (Coordinated Universal Time)")
    cfg_msg = (
        f"X-Timestamp:{ts_str}\r\n"
        "Content-Type:application/json; charset=utf-8\r\n"
        "Path:speech.config\r\n\r\n"
        '{"context":{"synthesis":{"audio":{"metadataoptions":{"sentenceBoundaryEnabled":"false","wordBoundaryEnabled":"false"},'
        '"outputFormat":"audio-24khz-48kbitrate-mono-mp3"}}}}\r\n'
    )
    def _xml_esc(val: str) -> str:
        return (
            str(val or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("'", "&apos;")
        )

    esc = _xml_esc(spoken)
    voice_esc = _xml_esc(voice)
    ssml = (
        f"<speak version='1.0' xmlns='http://www.w3.org/2001/10/synthesis' xml:lang='zh-CN'>"
        f"<voice name='{voice_esc}'><prosody pitch='+2Hz' rate='+0%' volume='+0%'>{esc}</prosody></voice></speak>"
    )
    ssml_msg = (
        f"X-RequestId:{req_id}\r\n"
        "Content-Type:application/ssml+xml\r\n"
        f"X-Timestamp:{ts_str}Z\r\n"
        "Path:ssml\r\n\r\n"
        f"{ssml}"
    )

    ws = websocket.create_connection(url, header=headers, timeout=12)
    chunks = bytearray()
    deadline = time.time() + 25.0
    max_audio_bytes = 15 * 1024 * 1024
    try:
        ws.settimeout(12)
        ws.send(cfg_msg)
        ws.send(ssml_msg)
        while True:
            if time.time() > deadline:
                raise TimeoutError("Edge TTS 接收总时长超时")
            opcode, data = ws.recv_data(control_frame=True)
            if opcode == websocket.ABNF.OPCODE_BINARY and isinstance(data, (bytes, bytearray)):
                if len(data) < 2:
                    continue
                hdr_len = int.from_bytes(data[:2], "big")
                if len(data) > 2 + hdr_len:
                    chunks.extend(data[2 + hdr_len :])
                    if len(chunks) > max_audio_bytes:
                        raise RuntimeError("Edge TTS 返回音频超过 15MB 限制")
            elif opcode == websocket.ABNF.OPCODE_TEXT:
                txt = data.decode("utf-8", errors="ignore") if isinstance(data, (bytes, bytearray)) else str(data)
                if "Path:turn.end" in txt:
                    break
            elif opcode == websocket.ABNF.OPCODE_CLOSE:
                break
    finally:
        try:
            ws.close()
        except Exception:
            pass

    if len(chunks) < 256:
        raise RuntimeError("Edge TTS 返回音频为空")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(bytes(chunks))
    return out_path


def _synth_openai_tts(spoken: str, vc: dict[str, Any], out_path: Path) -> Path:
    url = str(vc.get("ttsUrl") or "").strip()
    key = str(vc.get("ttsApiKey") or "").strip()
    model = str(vc.get("ttsModel") or "FunAudioLLM/CosyVoice2-0.5B").strip()
    voice = str(vc.get("ttsVoice") or "FunAudioLLM/CosyVoice2-0.5B:anna").strip()
    if not url or not url.lower().startswith(("http://", "https://")):
        raise ValueError("未配置有效的 OpenAI 兼容 TTS 地址（必须以 http:// 或 https:// 开头）")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    with requests.post(
        url,
        headers=headers,
        json={"model": model, "input": spoken, "voice": voice, "response_format": "mp3"},
        timeout=25,
        stream=True,
    ) as resp:
        resp.raise_for_status()
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > 15 * 1024 * 1024:
                raise RuntimeError("TTS 接口返回音频超过 15MB 限制")
            chunks.append(chunk)
        audio_bytes = b"".join(chunks)
    if len(audio_bytes) < 256:
        raise RuntimeError(f"TTS 接口返回音频过短 ({len(audio_bytes)}B)")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(audio_bytes)
    return out_path


def _synth_windows_sapi(spoken: str, out_path: Path) -> Path:
    """Windows 内置 System.Speech.Synthesis 离线 WAV 合成（零外部依赖保底）。"""
    if os.name != "nt":
        raise RuntimeError("SAPI5 仅支持 Windows")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ps_script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$zh = $s.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Culture.Name -like 'zh*' } | Select-Object -First 1; "
        "if ($zh) { $s.SelectVoice($zh.VoiceInfo.Name) }; "
        "$s.Rate = 0; "
        "$s.SetOutputToWaveFile($env:SORA_TTS_OUT); "
        "$s.Speak($env:SORA_TTS_TEXT); "
        "$s.Dispose();"
    )
    env = os.environ.copy()
    env["SORA_TTS_OUT"] = str(out_path.resolve())
    env["SORA_TTS_TEXT"] = spoken
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        env=env,
        capture_output=True,
        timeout=20,
        **kwargs,
    )
    if res.returncode != 0 or not out_path.exists() or out_path.stat().st_size < 512:
        raise RuntimeError(f"Windows SAPI 合成失败: {res.stderr.decode('utf-8', errors='ignore')[:160]}")
    return out_path


def synthesize(
    text: str,
    *,
    voice_cfg: dict[str, Any] | None = None,
) -> tuple[Path | None, str]:
    """将文本合成为可发送的音频文件（MP3 或 WAV），返回 (文件路径, 引擎标签或错误)。"""
    spoken = clean_text_for_speech(text)
    if not spoken:
        return None, "无可朗读文本"

    vc = voice_cfg if voice_cfg is not None else bot_config.get_voice_config()
    prov = str(vc.get("ttsProvider") or "auto").strip().lower()
    ts_id = f"sora_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    VOICE_DIR.mkdir(parents=True, exist_ok=True)

    # 1. OpenAI 兼容 API（若明确选 openai 或 auto 且已填 ttsUrl + ttsApiKey）
    if prov == "openai" or (prov == "auto" and vc.get("ttsUrl") and vc.get("ttsApiKey")):
        try:
            p = _synth_openai_tts(spoken, vc, VOICE_DIR / f"{ts_id}.mp3")
            return p, "OpenAI 兼容 TTS"
        except Exception as exc:
            if prov == "openai":
                return None, f"OpenAI TTS 失败：{exc}"

    # 2. 微软 Edge 免费神经语音
    if prov in ("auto", "edge"):
        voice_name = str(vc.get("edgeVoice") or "zh-CN-XiaoyiNeural").strip() or "zh-CN-XiaoyiNeural"
        try:
            p = _synth_edge_tts(spoken, voice_name, VOICE_DIR / f"{ts_id}.mp3", vc=vc)
            return p, f"Edge 神经语音 ({voice_name})"
        except Exception as exc:
            if prov == "edge":
                # 仅在 Edge 网络受限时自动兜底 SAPI，提示具体原因
                try:
                    p = _synth_windows_sapi(spoken, VOICE_DIR / f"{ts_id}.wav")
                    return p, f"Windows SAPI 离线兜底（Edge 暂不可达：{exc}）"
                except Exception:
                    return None, f"Edge TTS 失败：{exc}"

    # 3. Windows 本地 SAPI5 离线兜底
    try:
        p = _synth_windows_sapi(spoken, VOICE_DIR / f"{ts_id}.wav")
        return p, "Windows SAPI5 本地语音"
    except Exception as exc:
        return None, f"本地语音合成失败：{exc}"


def _safe_local_audio_path(raw_path: str) -> Path | None:
    """仅允许读取项目沙箱（logs/ 或 runtime/napcat/）内的本地语音缓存文件，拦截任意路径读取与 Windows UNC 路径。"""
    s = str(raw_path or "").strip()
    if not s or s.startswith(("\\\\", "//")):
        return None
    if s.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(s)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        s = urllib.parse.unquote(parsed.path or "")
        if re.match(r"^/[A-Za-z]:", s):
            s = s[1:]
    try:
        cand = Path(s).resolve()
    except Exception:
        return None
    if not cand.exists() or not cand.is_file() or cand.stat().st_size > 15 * 1024 * 1024:
        return None
    allowed_roots = [(ROOT / "logs").resolve(), (ROOT / "runtime" / "napcat").resolve()]
    for base in allowed_roots:
        try:
            cand.relative_to(base)
            return cand
        except ValueError:
            continue
    return None


def _fetch_audio_bytes(adapter: Any, audio_info: dict[str, Any]) -> tuple[bytes | None, str]:
    """通过 OneBot get_record 或公网 SSRF 校验后的远端 URL 获取语音原始字节。"""
    import web_research

    file_id = str(audio_info.get("file") or "").strip()
    url = str(audio_info.get("url") or "").strip()
    local_p = str(audio_info.get("path") or "").strip()

    if adapter is not None and file_id:
        try:
            rec = adapter.get_record(file_id, out_format="mp3")
            if isinstance(rec, dict):
                if rec.get("base64"):
                    b64_str = str(rec["base64"])
                    if len(b64_str) <= 21 * 1024 * 1024:
                        raw_b = base64.b64decode(b64_str)
                        if len(raw_b) <= 15 * 1024 * 1024:
                            return raw_b, "voice.mp3"
                rec_file = str(rec.get("file") or "").strip()
                if rec_file:
                    safe_p = _safe_local_audio_path(rec_file)
                    if safe_p is not None:
                        return safe_p.read_bytes(), safe_p.name
                if rec.get("url"):
                    url = str(rec["url"]).strip()
        except Exception:
            pass

    if local_p:
        safe_p = _safe_local_audio_path(local_p)
        if safe_p is not None:
            return safe_p.read_bytes(), safe_p.name

    if url and url.lower().startswith(("http://", "https://")):
        _, status, _, content, err = web_research._safe_http_get(url, timeout=15, max_bytes=15 * 1024 * 1024)
        if not err and status < 400 and content:
            return content, "voice.mp3"
    return None, ""


def transcribe_event_audio(
    adapter: Any,
    event: Any,
    *,
    voice_cfg: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """将 QQ 语音消息转写为中文文字，返回 (文字, 错误信息)。"""
    vc = voice_cfg if voice_cfg is not None else bot_config.get_voice_config()
    if not vc.get("asrEnabled", True):
        return "", "未启用语音识别"
    audio_info = getattr(event, "audio_info", None) or {}
    if not isinstance(audio_info, dict) or not audio_info:
        return "", "消息不含语音段"

    asr_url = str(vc.get("asrUrl") or "").strip()
    asr_key = str(vc.get("asrApiKey") or "").strip()
    asr_model = str(vc.get("asrModel") or "FunAudioLLM/SenseVoiceSmall").strip()
    if not asr_url or not asr_url.lower().startswith(("http://", "https://")) or not asr_key:
        return "", "未配置有效的语音识别（ASR）地址或 API Key，请在 Web 面板「Muse 工作台 → 语音」中填写（如硅基流动免费 SenseVoiceSmall）。"

    raw_bytes, fname = _fetch_audio_bytes(adapter, audio_info)
    if not raw_bytes:
        return "", "未能从 QQ 协议端获取该条语音音频数据"

    try:
        resp = requests.post(
            asr_url,
            headers={"Authorization": f"Bearer {asr_key}"},
            files={"file": (fname or "voice.mp3", raw_bytes, "audio/mpeg")},
            data={"model": asr_model},
            timeout=25,
        )
        resp.raise_for_status()
        payload = resp.json()
        text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
        if not text:
            return "", "语音转写结果为空（可能太安静或时长过短）"
        return text, ""
    except Exception as exc:
        return "", f"语音识别失败：{exc}"


def test_voice_engine(voice_cfg: dict[str, Any], *, full_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """供 Web 面板测试 TTS 合成与 ASR 配置状态（支持复用同主机大模型 API Key）。"""
    t0 = time.time()
    base = dict(full_cfg if isinstance(full_cfg, dict) else bot_config.load_config())
    base["voice"] = voice_cfg if isinstance(voice_cfg, dict) else {}
    vc = bot_config.get_voice_config(base)
    path, label = synthesize("哥哥，语音测试正常哦，春日野穹已经准备好陪你聊天啦。", voice_cfg=vc)
    dt = time.time() - t0
    asr_note = (
        f"ASR 已配置（{vc.get('asrModel')}）"
        if vc.get("asrEnabled") and vc.get("asrUrl") and vc.get("asrApiKey")
        else "ASR 暂未填写 Key（仅文字聊天与语音回复可用）"
    )
    if not path or not path.exists():
        return {"ok": False, "message": f"TTS 合成失败（{dt:.1f}s）：{label}\n{asr_note}"}
    size_kb = path.stat().st_size / 1024.0
    return {
        "ok": True,
        "audioFile": path.name,
        "message": f"TTS 合成成功（{dt:.1f}s，{size_kb:.1f} KB · {label}）\n{asr_note}",
    }
