"""
web/backend/services/cloud_asr_transcriber.py
核心职责：封装标准 OpenAI 兼容云端语音转录接口（默认硅基流动 FunAudioLLM/SenseVoiceSmall，同时兼容 Groq 等 /v1/audio/transcriptions）。
主要功能：
1. clean_asr_text：剥离 SenseVoice 返回文本中附带的情绪 emoji 与多余空白。
2. transcribe_audio_openai_compat：纯标准库 multipart/form-data 上传轻量 MP3，返回干净逐字稿与耗时信息。
3. test_cloud_asr_connection：内存生成 0.6s 静音/提示 WAV 实测 API Key 连通性与延迟，不写本地垃圾文件。
"""

from __future__ import annotations

import io
import json
import math
import mimetypes
import os
import re
import struct
import time
import urllib.error
import urllib.request
import uuid
import wave
from typing import Any, Dict

DEFAULT_SF_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_SF_ASR_MODEL = "FunAudioLLM/SenseVoiceSmall"

# 常见情绪/装饰 emoji 范围（保留正常中文、数字、字母与中文/英文标点）
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\u200d"
    "\ufe0f"
    "]+",
    flags=re.UNICODE,
)


def clean_asr_text(text: str) -> str:
    """剥离 SenseVoice 等模型偶发附带的情绪 emoji 与首尾多余空白。"""
    cleaned = _EMOJI_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned.strip()


def _normalize_transcriptions_url(base_url: str) -> str:
    b = str(base_url or DEFAULT_SF_BASE_URL).strip().rstrip("/")
    if b.endswith("/audio/transcriptions"):
        return b
    return f"{b}/audio/transcriptions"


def _post_multipart_audio(
    audio_bytes: bytes,
    filename: str,
    mime_type: str,
    api_key: str,
    base_url: str,
    model: str,
    timeout_sec: int = 120,
) -> Dict[str, Any]:
    key = str(api_key or "").strip()
    if not key:
        raise RuntimeError("未配置云端 ASR API Key")
    target_url = _normalize_transcriptions_url(base_url)
    mdl = str(model or DEFAULT_SF_ASR_MODEL).strip() or DEFAULT_SF_ASR_MODEL

    boundary = f"----CloudASR{uuid.uuid4().hex}"
    body = b"".join([
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{mdl}\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{filename}\"\r\nContent-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8") + audio_bytes + b"\r\n",
        f"--{boundary}--\r\n".encode("utf-8"),
    ])
    req = urllib.request.Request(
        target_url,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
        },
        method="POST",
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=max(15, int(timeout_sec or 120))) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"云端 ASR 请求失败 (HTTP {exc.code}): {err_body}")
    except Exception as exc:
        raise RuntimeError(f"云端 ASR 连接异常: {exc}")

    elapsed = round(time.time() - t0, 2)
    try:
        data = json.loads(raw)
    except Exception:
        data = {"text": raw}

    raw_text = str(data.get("text") or "").strip()
    cleaned_text = clean_asr_text(raw_text)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return {
        "ok": True,
        "text": cleaned_text,
        "raw_text": raw_text,
        "language": str(data.get("language") or ""),
        "duration_sec": usage.get("seconds"),
        "elapsed_sec": elapsed,
        "model": mdl,
    }


def transcribe_audio_openai_compat(
    audio_path: str,
    api_key: str,
    base_url: str = DEFAULT_SF_BASE_URL,
    model: str = DEFAULT_SF_ASR_MODEL,
    timeout_sec: int = 120,
) -> Dict[str, Any]:
    """读取本地音频文件并调用 OpenAI 兼容 /audio/transcriptions 接口完成转录。"""
    if not audio_path or not os.path.isfile(audio_path):
        raise RuntimeError(f"音频文件不存在: {audio_path}")
    with open(audio_path, "rb") as f:
        audio_bytes = f.read()
    if len(audio_bytes) < 128:
        raise RuntimeError("提取的音频文件为空或过小")
    filename = os.path.basename(audio_path)
    mime_type = mimetypes.guess_type(filename)[0] or "audio/mpeg"
    return _post_multipart_audio(
        audio_bytes=audio_bytes,
        filename=filename,
        mime_type=mime_type,
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout_sec=timeout_sec,
    )


def test_cloud_asr_connection(
    api_key: str,
    base_url: str = DEFAULT_SF_BASE_URL,
    model: str = DEFAULT_SF_ASR_MODEL,
) -> Dict[str, Any]:
    """内存生成 0.6s 16kHz 测试 WAV 实测云端 ASR Key 与模型可用性。"""
    buf = io.BytesIO()
    sample_rate = 16000
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = b"".join(
            struct.pack("<h", int(4000 * math.sin(2 * math.pi * 440 * i / sample_rate)))
            for i in range(int(sample_rate * 0.6))
        )
        wf.writeframes(frames)
    res = _post_multipart_audio(
        audio_bytes=buf.getvalue(),
        filename="ping.wav",
        mime_type="audio/wav",
        api_key=api_key,
        base_url=base_url,
        model=model,
        timeout_sec=30,
    )
    return {
        "ok": True,
        "latency_ms": int(round(res["elapsed_sec"] * 1000)),
        "model": res["model"],
        "base_url": str(base_url or DEFAULT_SF_BASE_URL).strip().rstrip("/"),
    }
