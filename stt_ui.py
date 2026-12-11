"""stt_ui.py

Streamlit 介面共用的轉錄膠水層（main_app / multi_file_processor /
streamlit_app 都走這裡）。

實際呼叫 API 的是 ``transcription.transcribe_file``；這個模組只處理
「介面才需要」的事：

- 模型 → 供應商 → 該用哪一把金鑰（OpenAI 金鑰不會被送去 Gemini，反之亦然）
- 介面上的語言／關鍵詞輸入整理成 transcribe_file 要的形狀
- OpenAI 長音檔分段（Gemini 整檔送出）
- OpenAI 沒有時間戳時的「估算」SRT（明確標示為估算，不冒充真實時間軸）

本模組刻意不 import streamlit，也不在 import 時載入 pydub / SDK，
所以可以離線測試。
"""

from __future__ import annotations

import os
import re
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from model_config import (
    GEMINI_TRANSCRIBE,
    OPENAI_TRANSCRIBE,
    TRANSCRIBE_MODELS,
    transcription_provider,
    upgrade_legacy_model,
)

PROVIDER_OPENAI = "openai"
PROVIDER_GEMINI = "gemini"

MODEL_LABELS = {
    OPENAI_TRANSCRIBE: f"OpenAI {OPENAI_TRANSCRIBE}（不回傳時間戳）",
    GEMINI_TRANSCRIBE: f"Gemini {GEMINI_TRANSCRIBE}（詞級時間戳）",
}

PROVIDER_KEY_LABEL = {
    PROVIDER_OPENAI: "OpenAI API Key",
    PROVIDER_GEMINI: "Google (Gemini) API Key",
}

_ENV_KEYS = {
    PROVIDER_OPENAI: ("OPENAI_API_KEY",),
    PROVIDER_GEMINI: ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
}

# 主要介面每段 10 分鐘，只有 Whisper 與 ElevenLabs 使用重疊音訊。
OPENAI_CHUNK_SECONDS = 600
OPENAI_OVERLAP_SECONDS = 30

ESTIMATED_SRT_NOTICE = (
    f"{OPENAI_TRANSCRIBE} 不回傳時間戳，這份 SRT 的時間軸是依文字長度估算的，"
    f"不能用來對齊影片。需要真實時間戳請改用 {GEMINI_TRANSCRIBE}。"
)

Span = Tuple[str, float, Optional[float]]  # (path, start_seconds, end_seconds)


# --------------------------------------------------------------------------
# 模型 / 金鑰
# --------------------------------------------------------------------------
def normalize_model(model: Optional[str]) -> str:
    """舊模型名稱（whisper-1、gpt-4o-transcribe…）換成現行模型。"""
    return upgrade_legacy_model(model) or OPENAI_TRANSCRIBE


def provider_of(model: Optional[str]) -> str:
    provider = transcription_provider(normalize_model(model))
    if provider is None:
        raise ValueError(f"不支援的轉錄模型：{model}")
    return provider


def model_label(model: str) -> str:
    return MODEL_LABELS.get(model, model)


def key_label(model: Optional[str]) -> str:
    return PROVIDER_KEY_LABEL[provider_of(model)]


def env_api_key(model: Optional[str]) -> Optional[str]:
    """該模型供應商在環境變數裡的金鑰；沒有則 None。"""
    for name in _ENV_KEYS[provider_of(model)]:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return None


def resolve_api_key(
    model: Optional[str],
    *,
    openai_key: Optional[str] = None,
    google_key: Optional[str] = None,
) -> Optional[str]:
    """挑出該模型真正要用的金鑰：介面輸入優先，其次環境變數。

    只回傳對應供應商的金鑰，絕不把另一家的金鑰拿來頂替。
    """
    typed = openai_key if provider_of(model) == PROVIDER_OPENAI else google_key
    typed = (typed or "").strip()
    return typed or env_api_key(model)


def parse_keywords(text: Optional[str]) -> Optional[List[str]]:
    """把介面的提示文字整理成關鍵詞清單。

    以逗號、頓號、分號（全形半形皆可）或換行分隔；詞內的空白與中文原樣保留。
    """
    if not text:
        return None
    seen, out = set(), []
    for part in re.split(r"[,，、;；\n\r]+", text):
        term = part.strip()
        if term and term.lower() not in seen:
            seen.add(term.lower())
            out.append(term)
    return out or None


# --------------------------------------------------------------------------
# SRT 工具
# --------------------------------------------------------------------------
def format_srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def build_srt(cues: Iterable[Tuple[float, float, str]]) -> str:
    out = []
    for index, (start, end, text) in enumerate(cues, start=1):
        out.append(f"{index}\n{format_srt_time(start)} --> {format_srt_time(end)}\n{text}\n")
    return "\n".join(out)


# 句子邊界：中英文句末標點或換行；標點留在句尾。
_SENTENCE = re.compile(r"[^。！？!?\.\n]+[。！？!?\.]*")
# 不知道音檔長度時的粗估語速（字元／秒）
_CHARS_PER_SECOND = 5.0


def split_sentences(text: str) -> List[str]:
    return [s.strip() for s in _SENTENCE.findall(text or "") if s.strip()]


def estimate_srt(parts: Sequence[Tuple[str, float, Optional[float]]]) -> str:
    """沒有時間戳時的估算 SRT。

    parts: [(text, start_seconds, end_seconds 或 None), ...]
    每段的時間依句子字數比例分配；end 未知時用語速粗估。
    產生的時間軸只是近似值，呼叫端必須向使用者標示（見 ESTIMATED_SRT_NOTICE）。
    """
    cues = []
    for text, start, end in parts:
        sentences = split_sentences(text)
        if not sentences:
            continue
        total_chars = sum(len(s) for s in sentences)
        if end is None or end <= start:
            end = start + total_chars / _CHARS_PER_SECOND
        span = end - start
        cursor = float(start)
        for sentence in sentences:
            length = span * len(sentence) / total_chars
            cues.append((cursor, cursor + length, sentence))
            cursor += length
    return build_srt(cues)


# --------------------------------------------------------------------------
# 音檔長度與分段
# --------------------------------------------------------------------------
def audio_duration_seconds(path: str) -> Optional[float]:
    """音檔長度（秒）；缺 pydub / ffmpeg 或讀不了時回 None。"""
    try:
        from pydub import AudioSegment

        return len(AudioSegment.from_file(path)) / 1000.0
    except Exception:
        return None


def chunk_settings(model: Optional[str]) -> Tuple[Optional[int], int]:
    """(分段秒數或 None 表示不分段, 重疊秒數)"""
    if provider_of(model) == PROVIDER_GEMINI:
        return None, 0
    return OPENAI_CHUNK_SECONDS, 0


def plan_chunks(duration: float, chunk_seconds: int, overlap_seconds: int = 0) -> List[Tuple[float, float]]:
    """把 [0, duration] 切成 [(start, end)]；第二段起往前重疊 overlap 秒。"""
    if duration <= chunk_seconds:
        return [(0.0, float(duration))]
    spans, start = [], 0.0
    while start < duration:
        end = min(start + chunk_seconds, duration)
        spans.append((max(0.0, start - overlap_seconds) if start > 0 else 0.0, float(end)))
        start = end
    return spans


def split_audio(path: str, out_dir: str, chunk_seconds: int, overlap_seconds: int = 0) -> List[Span]:
    """依時間把音檔切成 mp3 片段寫進 out_dir。

    回傳 [(片段路徑, 起點秒, 終點秒)]。不需分段時回傳原檔一筆；
    讀不了音檔（例如缺 ffmpeg）時回傳 [(path, 0.0, None)] 交給 API 整檔處理。
    """
    try:
        from pydub import AudioSegment

        audio = AudioSegment.from_file(path)
    except Exception:
        return [(path, 0.0, None)]  # type: ignore[list-item]

    duration = len(audio) / 1000.0
    spans = plan_chunks(duration, chunk_seconds, overlap_seconds)
    if len(spans) == 1:
        return [(path, 0.0, duration)]

    stem = os.path.splitext(os.path.basename(path))[0]
    out: List[Span] = []
    for idx, (start, end) in enumerate(spans):
        seg_path = os.path.join(out_dir, f"{stem}_part{idx:03d}.mp3")
        audio[int(start * 1000):int(end * 1000)].export(seg_path, format="mp3")
        out.append((seg_path, start, end))
    return out


# --------------------------------------------------------------------------
# 轉錄
# --------------------------------------------------------------------------
def _transcribe_file(*args, **kwargs) -> str:
    # 延後 import：介面檔在缺 SDK 的環境也能載入，測試也能替換。
    from transcription import transcribe_file

    return transcribe_file(*args, **kwargs)


def call_transcribe(
    path: str,
    *,
    model: str,
    language: Optional[str] = None,
    output_format: str = "text",
    api_key: Optional[str] = None,
    keywords=None,
) -> str:
    """呼叫共用的 transcribe_file，套用介面層的模型別名與關鍵詞規則。"""
    model = normalize_model(model)
    return _transcribe_file(
        path,
        model=model,
        language=(language or None),
        output_format=output_format,
        api_key=(api_key or None),
        keywords=parse_keywords(keywords) if isinstance(keywords, str) else (list(keywords) if keywords else None),
    )


def transcribe_spans(
    spans: Sequence[Span],
    *,
    model: str,
    output_format: str = "text",
    language: Optional[str] = None,
    api_key: Optional[str] = None,
    keywords=None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    on_error: Optional[Callable[[int, Exception], None]] = None,
) -> Tuple[str, bool]:
    """轉錄一串片段並合併成單一結果。

    暫時性錯誤的重試由 transcribe_file 負責，這裡不重試。

    output_format: "text" | "markdown" | "srt"
    回傳 (結果文字, 時間軸是否為估算)。

    - Gemini + srt：整檔一次取得真實時間戳的 SRT，原樣回傳（只接受單一片段）。
    - OpenAI + srt：共用層不提供（沒有時間戳），這裡取純文字再估算時間軸，
      回傳的第二個值為 True，介面必須標示。
    - 某段失敗時呼叫 on_error 並跳過該段；全部失敗則丟出最後一個例外。
    """
    model = normalize_model(model)
    want_srt = output_format == "srt"
    real_srt = want_srt and provider_of(model) == PROVIDER_GEMINI
    api_format = "srt" if real_srt else "text"
    if real_srt and len(spans) != 1:
        raise ValueError("真實時間戳的 SRT 必須整檔送出，不能分段")

    results: List[Tuple[str, float, Optional[float]]] = []
    last_error: Optional[Exception] = None
    total = len(spans)
    for idx, (seg_path, start, end) in enumerate(spans):
        text = ""
        try:
            text = call_transcribe(
                seg_path,
                model=model,
                language=language,
                output_format=api_format,
                api_key=api_key,
                keywords=keywords,
            ) or ""
        except Exception as exc:  # TranscriptionError 等
            last_error = exc
            if on_error:
                on_error(idx, exc)
        results.append((text, start, end))
        if on_progress:
            on_progress(idx + 1, total)

    if last_error is not None and not any(text.strip() for text, _, _ in results):
        raise last_error

    if real_srt:
        return results[0][0], False
    if want_srt:
        return estimate_srt(results), True

    # 單一片段原樣保留（含換行）；多段才以空白相接，與原本介面一致。
    body = " ".join(text.strip() for text, _, _ in results if text.strip())
    if output_format == "markdown":
        return f"# 語音轉錄結果\n\n{body}\n", False
    return body, False


def transcribe_for_ui(
    path: str,
    *,
    model: str,
    output_format: str = "text",
    language: Optional[str] = None,
    api_key: Optional[str] = None,
    keywords=None,
) -> Tuple[str, bool]:
    """單一音檔整檔送出（大檔由 transcribe_file 自行處理）。

    回傳 (結果, 時間軸是否為估算)。只有 OpenAI + SRT 需要量音檔長度來估算時間軸。
    """
    model = normalize_model(model)
    needs_duration = output_format == "srt" and provider_of(model) == PROVIDER_OPENAI
    spans = [(path, 0.0, audio_duration_seconds(path) if needs_duration else None)]
    return transcribe_spans(
        spans,
        model=model,
        output_format=output_format,
        language=language,
        api_key=api_key,
        keywords=keywords,
    )
