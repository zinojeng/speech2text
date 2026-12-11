"""transcription.py

兩家雲端轉錄服務的共用入口。CLI、批次工具與 Streamlit 都只呼叫這一個函式：

    from transcription import transcribe_file, TranscriptionError

    text = transcribe_file("talk.mp3", model="gpt-transcribe", language="zh")
    srt = transcribe_file("talk.mp3", model="gemini-transcribe-1",
                          output_format="srt")

契約
----
- 回傳值一律是 ``str``：``output_format="text"`` 是純文字逐字稿，
  ``output_format="srt"`` 是可直接寫檔的 SRT。
- 失敗一律 raise ``TranscriptionError``（``RuntimeError`` 的子類別），
  不會回傳 None、空字串或「錯誤訊息字串」。
- 不寫 stdout。進度與警告走 ``logging.getLogger("transcription")``。
- ``model`` 會先經過 ``model_config.upgrade_legacy_model``，舊名稱可以直接傳。
- ``api_key`` 必須是該模型所屬供應商的金鑰；None 時讀環境變數
  （OpenAI: ``OPENAI_API_KEY``；Gemini: ``GOOGLE_API_KEY`` 或 ``GEMINI_API_KEY``）。

各家實際行為（2026-12-12 對照官方文件與 SDK 型別/實際送出的請求確認）
----------------------------------------------------------------------
OpenAI ``gpt-transcribe``  — POST /v1/audio/transcriptions (multipart)
  https://developers.openai.com/api/docs/guides/speech-to-text
  - 單一請求上限 25 MB；格式 flac/mp3/mp4/mpeg/mpga/m4a/ogg/wav/webm。
    超過或格式不合時，這裡用 ffmpeg 轉成單聲道 mp3 並切段，再把文字接起來。
  - 語言用 ``languages[]``（取代單數 ``language``，兩者不可同時送）。
  - 詞彙提示用 ``keywords[]``；不可含 ``<`` ``>`` 或換行，否則整個請求被拒。
  - 不回傳時間戳（``timestamp_granularities`` 僅 whisper-1 支援），
    所以 ``output_format="srt"`` 直接報錯，不會偷偷估算時間軸。

Gemini ``gemini-transcribe-1``  — generateContent + Files API
  https://aistudio.google.com/docs/transcribe?generate-content=true
  - 設定放在 ``GenerateContentConfig.audio_transcription_config``
    （``AudioTranscriptionConfig``：language_codes / custom_vocabulary /
    word_timestamp / diarization / mode）。
  - 每個回應 Part 帶 ``audio_transcription``（text、words[]），
    詞級時間是 ``"0.100s"`` 這種以秒為單位的字串。SRT 完全由這些真實
    時間戳組出來；API 沒給時間戳就報錯。
  - 單一請求最長 8 小時（含詞級時間戳）。自訂詞彙最多 1,000 筆，
    在這個模型上可與時間戳並用（舊的 gemini-3.5-transcribe 不行）。
  - 檔案經 Files API 上傳（單檔 2 GB、保存 48 小時），等狀態變成 ACTIVE
    才送轉錄，結束後不論成敗都會刪除。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence, Tuple, Union

from model_config import (
    GEMINI_TRANSCRIBE,
    OPENAI_TRANSCRIBE,
    transcription_provider,
    upgrade_legacy_model,
)

logger = logging.getLogger("transcription")

__all__ = [
    "SUPPORTED_OUTPUT_FORMATS",
    "TranscriptionError",
    "UnsupportedOutputFormatError",
    "transcribe_file",
]

SUPPORTED_OUTPUT_FORMATS = ("text", "srt")

# --------------------------------------------------------------------------
# 供應商限制（來源見模組說明）
# --------------------------------------------------------------------------
OPENAI_MAX_UPLOAD_BYTES = 25 * 1024 * 1024
OPENAI_EXTENSIONS = frozenset(
    {".flac", ".mp3", ".mp4", ".mpeg", ".mpga", ".m4a", ".ogg", ".wav", ".webm"}
)
# 切段長度。48 kbps 單聲道 mp3 十分鐘約 3.6 MB，遠低於 25 MB。
OPENAI_CHUNK_SECONDS = 600
OPENAI_MAX_RETRIES = 3

GEMINI_MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # Files API 單檔上限
GEMINI_MAX_VOCABULARY = 1000
GEMINI_MIME_TYPES = {
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".mpga": "audio/mpeg",
    ".aiff": "audio/aiff",
    ".aif": "audio/aiff",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/m4a",
    ".opus": "audio/opus",
    ".webm": "audio/webm",
}
GEMINI_API_VERSION = "v1beta"
GEMINI_RETRY_ATTEMPTS = 3
# Files API 上傳後的處理等待
GEMINI_FILE_POLL_SECONDS = 2.0
GEMINI_FILE_READY_TIMEOUT = 600.0

# SRT 分段規則（只決定「哪些詞放同一條字幕」，時間一律來自 API）
SRT_MAX_CUE_SECONDS = 6.0
SRT_MAX_CUE_WIDTH = 42  # 半形字元寬度；全形字算 2
SRT_GAP_SECONDS = 0.8
_SENTENCE_END = "。！？!?…"


class TranscriptionError(RuntimeError):
    """轉錄失敗。訊息可以直接顯示給使用者。

    Attributes:
        provider: "openai" / "gemini"，參數錯誤等與供應商無關時為 None。
        status_code: 供應商回的 HTTP 狀態碼（沒有就是 None）。
        retryable: 原樣再試一次是否可能成功（429、5xx、連線/逾時）。
    """

    def __init__(
        self,
        message: str,
        *,
        provider: Optional[str] = None,
        status_code: Optional[int] = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable


class UnsupportedOutputFormatError(TranscriptionError):
    """該模型給不出這種輸出格式（例如 OpenAI 模型要求 SRT）。"""


# ==========================================================================
# 公開入口
# ==========================================================================
def transcribe_file(
    path: Union[str, "os.PathLike[str]"],
    *,
    model: str,
    language: Optional[str] = None,
    output_format: str = "text",
    api_key: Optional[str] = None,
    keywords: Union[None, str, Iterable[str]] = None,
) -> str:
    """轉錄一個音訊檔，回傳逐字稿字串。

    Args:
        path: 音訊（或含音軌的影片）檔路徑。
        model: ``gpt-transcribe`` 或 ``gemini-transcribe-1``；舊名稱會自動對應。
        language: 語言代碼（如 ``"zh"``、``"en"``、``"zh-tw"``）；None 為自動偵測。
        output_format: ``"text"`` 或 ``"srt"``。SRT 只有 Gemini 支援。
        api_key: 該供應商的 API 金鑰；None 時讀環境變數。
        keywords: 專有名詞提示，list 或以逗號/換行分隔的字串。

    Raises:
        TranscriptionError: 任何失敗。
    """
    fmt = (output_format or "text").strip().lower()
    if fmt not in SUPPORTED_OUTPUT_FORMATS:
        raise UnsupportedOutputFormatError(
            f"不支援的輸出格式 {output_format!r}；可用：{', '.join(SUPPORTED_OUTPUT_FORMATS)}"
        )

    resolved, provider = _resolve_model(model)

    if provider == "openai" and fmt == "srt":
        # 在讀檔、檢查金鑰之前就擋下：這是呼叫端選錯模型，不是環境問題。
        raise UnsupportedOutputFormatError(
            f"{resolved} 不回傳時間戳，無法產生真實時間軸的 SRT。"
            f"請改用 {GEMINI_TRANSCRIBE}（詞級時間戳），"
            "或用 output_format=\"text\" 取得純文字。",
            provider="openai",
        )

    audio_path = Path(os.fspath(path)).expanduser()
    if not audio_path.is_file():
        raise TranscriptionError(f"找不到音訊檔：{audio_path}")
    if audio_path.stat().st_size == 0:
        raise TranscriptionError(f"音訊檔是空的：{audio_path}")

    terms = _normalize_keywords(keywords)
    lang = _normalize_language(language)
    key = _resolve_api_key(provider, api_key)

    if provider == "openai":
        return _transcribe_openai(audio_path, resolved, lang, key, terms)
    return _transcribe_gemini(audio_path, resolved, lang, key, terms, fmt)


# ==========================================================================
# 參數整理
# ==========================================================================
def _resolve_model(model: Optional[str]) -> Tuple[str, str]:
    if not model or not str(model).strip():
        raise TranscriptionError("必須指定轉錄模型（model）。")
    name = str(model).strip()
    if name.startswith("models/"):
        name = name[len("models/"):]
    resolved = upgrade_legacy_model(name) or name
    provider = transcription_provider(resolved)
    if provider is None:
        raise TranscriptionError(
            f"{model!r} 不是支援的轉錄模型；可用：{OPENAI_TRANSCRIBE}、{GEMINI_TRANSCRIBE}"
        )
    if resolved != name:
        logger.info("轉錄模型 %s 已對應到 %s", name, resolved)
    return resolved, provider


def _normalize_language(language: Optional[str]) -> Optional[str]:
    if language is None:
        return None
    lang = str(language).strip()
    if not lang or lang.lower() in ("auto", "none"):
        return None
    if not re.fullmatch(r"[A-Za-z]{2,3}([-_][A-Za-z0-9]{2,8})*", lang):
        raise TranscriptionError(
            f"語言代碼格式不正確：{language!r}（例：zh、en、zh-tw）"
        )
    return lang.replace("_", "-")


def _normalize_keywords(keywords: Union[None, str, Iterable[str]]) -> List[str]:
    if keywords is None:
        return []
    if isinstance(keywords, str):
        items: Iterable[Any] = re.split(r"[,，、;；\r\n]+", keywords)
    else:
        items = keywords
    seen = set()
    result: List[str] = []
    for item in items:
        if item is None:
            continue
        term = str(item).strip()
        if not term or term in seen:
            continue
        seen.add(term)
        result.append(term)
    return result


def _resolve_api_key(provider: str, api_key: Optional[str]) -> str:
    key = (api_key or "").strip()
    if not key:
        if provider == "openai":
            key = (os.getenv("OPENAI_API_KEY") or "").strip()
        else:
            key = (
                os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or ""
            ).strip()
    if not key:
        hint = (
            "OPENAI_API_KEY"
            if provider == "openai"
            else "GOOGLE_API_KEY（或 GEMINI_API_KEY）"
        )
        raise TranscriptionError(
            f"缺少 API 金鑰：請傳入 api_key 或設定環境變數 {hint}。",
            provider=provider,
        )
    # 兩家金鑰前綴不同，拿錯時直接講清楚，比等供應商回 401 好懂。
    if provider == "openai" and key.startswith("AIza"):
        raise TranscriptionError(
            "這是 Google 的 API 金鑰，OpenAI 轉錄模型需要 OpenAI 金鑰。",
            provider=provider,
        )
    if provider == "gemini" and key.startswith("sk-"):
        raise TranscriptionError(
            "這是 OpenAI 的 API 金鑰，Gemini 轉錄模型需要 Google 金鑰。",
            provider=provider,
        )
    return key


# ==========================================================================
# 文字拼接
# ==========================================================================
def _is_wide(ch: str) -> bool:
    """CJK 文字與全形標點：相鄰時不需要空白。"""
    code = ord(ch)
    return (
        0x2E80 <= code <= 0x9FFF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
        or 0xFE30 <= code <= 0xFE4F
        or 0xFF00 <= code <= 0xFFEF
        or 0x20000 <= code <= 0x3FFFF
    )


def _join_pieces(pieces: Iterable[str]) -> str:
    """把片段接成一段文字：中日韓文字之間不加空白，其餘以單一空白分隔。"""
    out = ""
    for piece in pieces:
        if not piece:
            continue
        chunk = piece.strip()
        if not chunk:
            continue
        if not out:
            out = chunk
        elif piece[0].isspace() or out[-1].isspace():
            out = out.rstrip() + " " + chunk
        elif _is_wide(out[-1]) or _is_wide(chunk[0]):
            out += chunk
        elif chunk[0] in ",.!?;:%)]}'’”":
            out += chunk
        else:
            out += " " + chunk
    return out


def _display_width(text: str) -> int:
    return sum(2 if _is_wide(ch) else 1 for ch in text)


# ==========================================================================
# ffmpeg：格式不合或超過上限時才用
# ==========================================================================
def _require_ffmpeg(reason: str) -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise TranscriptionError(f"{reason}，需要 ffmpeg，但系統找不到 ffmpeg。")
    return exe


def _run_ffmpeg(args: Sequence[str], reason: str) -> None:
    exe = _require_ffmpeg(reason)
    cmd = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    except OSError as exc:
        raise TranscriptionError(f"無法執行 ffmpeg：{exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()[-3:]
        raise TranscriptionError(
            "ffmpeg 處理音訊失敗：" + (" / ".join(detail) or f"exit {proc.returncode}")
        )


def _extract_audio(source: Path, dest: Path) -> None:
    """抽出音軌成單一 mp3（時間軸不變）。"""
    _run_ffmpeg(
        ["-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "64k", str(dest)],
        f"{source.suffix or '此'} 格式需要先轉檔",
    )


def _split_audio(source: Path, out_dir: Path, seconds: int) -> List[Path]:
    """轉成單聲道 mp3 並依固定秒數切段，回傳依序排列的片段。"""
    pattern = out_dir / "chunk_%05d.mp3"
    _run_ffmpeg(
        ["-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "48k",
         "-f", "segment", "-segment_time", str(int(seconds)),
         "-reset_timestamps", "1", str(pattern)],
        "檔案超過單一請求上限或格式不支援，需要切段",
    )
    chunks = sorted(p for p in out_dir.glob("chunk_*.mp3") if p.stat().st_size > 0)
    if not chunks:
        raise TranscriptionError("ffmpeg 沒有產生任何音訊片段（檔案可能沒有音軌）。")
    return chunks


# ==========================================================================
# OpenAI
# ==========================================================================
def _openai_client(api_key: str):
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise TranscriptionError(
            "需要 OpenAI SDK：pip install -U openai", provider="openai"
        ) from exc
    return OpenAI(api_key=api_key, max_retries=OPENAI_MAX_RETRIES)


def _transcribe_openai(
    path: Path, model: str, language: Optional[str], api_key: str, keywords: List[str]
) -> str:
    # OpenAI 文件：關鍵詞含這些字元時整個請求會被拒絕，先在本機講清楚。
    for term in keywords:
        if any(ch in term for ch in "<>\r\n"):
            raise TranscriptionError(
                f"OpenAI 的關鍵詞不可包含 <、> 或換行：{term!r}", provider="openai"
            )
    client = _openai_client(api_key)
    try:
        return _openai_transcribe_with(client, path, model, language, keywords)
    finally:
        _close(client)


def _close(client: Any) -> None:
    """釋放 SDK 的連線池；批次連續呼叫時才不會累積未關閉的連線。"""
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # pragma: no cover - 關不掉不影響結果
            logger.debug("關閉 SDK client 失敗", exc_info=True)


def _openai_transcribe_with(
    client: Any, path: Path, model: str, language: Optional[str], keywords: List[str]
) -> str:
    size = path.stat().st_size
    direct = path.suffix.lower() in OPENAI_EXTENSIONS and size <= OPENAI_MAX_UPLOAD_BYTES
    if direct:
        text = _openai_request(client, path, model, language, keywords)
    else:
        with tempfile.TemporaryDirectory(prefix="transcribe_openai_") as tmp:
            chunks = _split_audio(path, Path(tmp), OPENAI_CHUNK_SECONDS)
            logger.info("%s 切成 %d 段送出", path.name, len(chunks))
            pieces = []
            for index, chunk in enumerate(chunks, 1):
                if chunk.stat().st_size > OPENAI_MAX_UPLOAD_BYTES:
                    raise TranscriptionError(
                        f"切段後第 {index} 段仍超過 25 MB，無法送出。", provider="openai"
                    )
                logger.info("OpenAI 轉錄第 %d/%d 段", index, len(chunks))
                pieces.append(_openai_request(client, chunk, model, language, keywords))
            text = _join_pieces(pieces)
    text = text.strip()
    if not text:
        raise TranscriptionError(
            f"{model} 沒有回傳任何文字（音訊可能沒有語音）。", provider="openai"
        )
    return text


def _openai_request(
    client: Any, path: Path, model: str, language: Optional[str], keywords: List[str]
) -> str:
    # keywords / languages 照官方範例放在 extra_body：SDK 新舊版本都會把它們
    # 併進 multipart 表單（keywords[]、languages[]）。gpt-transcribe 用
    # languages 取代 language，兩個不可同時送。
    extra: dict = {}
    if keywords:
        extra["keywords"] = list(keywords)
    if language:
        extra["languages"] = [language.lower()]
    try:
        with open(path, "rb") as handle:
            # 檔名只留副檔名：API 靠它判斷格式，也避開非 ASCII 檔名的編碼問題。
            upload = ("audio" + path.suffix.lower(), handle)
            response = client.audio.transcriptions.create(
                model=model,
                file=upload,
                response_format="json",
                extra_body=extra or None,
            )
    except TranscriptionError:
        raise
    except Exception as exc:
        raise _wrap_openai_error(exc, model) from exc
    if isinstance(response, str):
        return response
    return getattr(response, "text", None) or ""


def _wrap_openai_error(exc: Exception, model: str) -> TranscriptionError:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    detail = getattr(exc, "message", None) or str(exc)
    retryable = False
    if name == "APITimeoutError":
        reason, retryable = "請求逾時", True
    elif name == "APIConnectionError":
        reason, retryable = "無法連線到 OpenAI", True
    elif status == 401:
        reason = "API 金鑰無效或已失效"
    elif status == 403:
        reason = "這把金鑰沒有使用此模型的權限"
    elif status == 404:
        reason = f"找不到模型 {model}（帳號可能尚未開通）"
    elif status == 413:
        reason = "檔案超過 25 MB 上限"
    elif status == 429:
        if "insufficient_quota" in detail or getattr(exc, "code", None) == "insufficient_quota":
            reason = "額度已用完"
        else:
            reason, retryable = "超過速率限制", True
    elif status in (400, 422):
        reason = "請求被拒絕（檔案格式、語言代碼或關鍵詞有問題）"
    elif isinstance(status, int) and status >= 500:
        reason, retryable = "OpenAI 伺服器錯誤", True
    else:
        reason = "轉錄失敗"
    code = f" [HTTP {status}]" if status else ""
    return TranscriptionError(
        f"OpenAI {reason}{code}：{detail}",
        provider="openai",
        status_code=status if isinstance(status, int) else None,
        retryable=retryable,
    )


# ==========================================================================
# Gemini
# ==========================================================================
def _gemini_sdk():
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise TranscriptionError(
            "需要 Gemini SDK：pip install -U google-genai", provider="gemini"
        ) from exc
    config_cls = getattr(types, "AudioTranscriptionConfig", None)
    fields = getattr(config_cls, "model_fields", {})
    if (
        "word_timestamp" not in fields
        or "audio_transcription_config"
        not in getattr(types.GenerateContentConfig, "model_fields", {})
    ):
        raise TranscriptionError(
            "安裝的 google-genai 版本太舊，不支援 audio_transcription_config；"
            "請執行 pip install -U 'google-genai>=2.34.0'。",
            provider="gemini",
        )
    return genai, types


def _gemini_client(api_key: str):
    genai, types = _gemini_sdk()
    options: dict = {"api_version": GEMINI_API_VERSION}
    retry_cls = getattr(types, "HttpRetryOptions", None)
    if retry_cls is not None:
        options["retry_options"] = retry_cls(attempts=GEMINI_RETRY_ATTEMPTS)
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(**options)), types


def _transcribe_gemini(
    path: Path,
    model: str,
    language: Optional[str],
    api_key: str,
    keywords: List[str],
    output_format: str,
) -> str:
    if len(keywords) > GEMINI_MAX_VOCABULARY:
        raise TranscriptionError(
            f"{model} 的自訂詞彙上限是 {GEMINI_MAX_VOCABULARY} 筆，目前有 {len(keywords)} 筆。",
            provider="gemini",
        )
    client, types = _gemini_client(api_key)
    try:
        response = _gemini_run(client, types, path, model, language, keywords, output_format)
    finally:
        _close(client)

    segments = _gemini_segments(response, model)
    if output_format == "srt":
        return _segments_to_srt(segments, model)
    text = _join_pieces(seg["text"] for seg in segments).strip()
    if not text:
        raise TranscriptionError(
            f"{model} 沒有回傳任何文字（音訊可能沒有語音）。", provider="gemini"
        )
    return text


def _gemini_run(
    client: Any,
    types: Any,
    path: Path,
    model: str,
    language: Optional[str],
    keywords: List[str],
    output_format: str,
) -> Any:
    """上傳 → 等待 ACTIVE → 轉錄 → 刪除上傳檔，回傳原始回應。"""
    with tempfile.TemporaryDirectory(prefix="transcribe_gemini_") as tmp:
        upload_path = path
        mime_type = GEMINI_MIME_TYPES.get(path.suffix.lower())
        if mime_type is None:
            # 影片容器或不在支援清單的格式：抽成 mp3。只轉檔不切段，
            # 時間軸與原始檔一致。
            upload_path = Path(tmp) / "audio.mp3"
            _extract_audio(path, upload_path)
            mime_type = GEMINI_MIME_TYPES[".mp3"]
        if upload_path.stat().st_size > GEMINI_MAX_UPLOAD_BYTES:
            raise TranscriptionError(
                "檔案超過 Gemini Files API 的 2 GB 單檔上限。", provider="gemini"
            )

        uploaded = None
        try:
            uploaded = _gemini_upload(client, upload_path, mime_type)
            uploaded = _gemini_wait_until_active(client, uploaded)
            return _gemini_generate(
                client, types, model, uploaded, language, keywords,
                word_timestamp=(output_format == "srt"),
            )
        finally:
            if uploaded is not None:
                _gemini_delete(client, uploaded)


def _gemini_upload(client: Any, path: Path, mime_type: str) -> Any:
    logger.info("上傳 %s 到 Gemini Files API（%s）", path.name, mime_type)
    try:
        # 傳檔案物件而不是路徑：SDK 就不會把（可能含中文的）檔名放進標頭。
        with open(path, "rb") as handle:
            return client.files.upload(file=handle, config={"mime_type": mime_type})
    except Exception as exc:
        raise _wrap_gemini_error(exc, "上傳音訊") from exc


def _state_name(file_obj: Any) -> str:
    state = getattr(file_obj, "state", None)
    return str(getattr(state, "name", state) or "").upper()


def _gemini_wait_until_active(client: Any, file_obj: Any) -> Any:
    deadline = time.monotonic() + GEMINI_FILE_READY_TIMEOUT
    while True:
        state = _state_name(file_obj)
        if state == "FAILED":
            error = getattr(file_obj, "error", None)
            detail = getattr(error, "message", None) or "未提供原因"
            raise TranscriptionError(
                f"Gemini 無法處理上傳的音訊檔：{detail}", provider="gemini"
            )
        if state != "PROCESSING":
            # ACTIVE，或 API 沒回狀態（視為可用）
            return file_obj
        if time.monotonic() >= deadline:
            raise TranscriptionError(
                f"Gemini 處理上傳檔案超過 {int(GEMINI_FILE_READY_TIMEOUT)} 秒仍未完成。",
                provider="gemini",
                retryable=True,
            )
        time.sleep(GEMINI_FILE_POLL_SECONDS)
        try:
            refreshed = client.files.get(name=file_obj.name)
        except Exception as exc:
            raise _wrap_gemini_error(exc, "查詢上傳狀態") from exc
        if not getattr(refreshed, "name", None):
            # 保留 name，確保之後刪得掉
            try:
                refreshed.name = file_obj.name
            except Exception:  # pragma: no cover - 防禦
                refreshed = file_obj
        file_obj = refreshed


def _gemini_delete(client: Any, file_obj: Any) -> None:
    name = getattr(file_obj, "name", None)
    if not name:
        return
    try:
        client.files.delete(name=name)
    except Exception as exc:  # 清不掉不影響結果；檔案 48 小時後自動過期
        logger.warning("刪除 Gemini 暫存檔 %s 失敗（48 小時後會自動過期）：%s", name, exc)


def _gemini_generate(
    client: Any,
    types: Any,
    model: str,
    file_obj: Any,
    language: Optional[str],
    keywords: List[str],
    *,
    word_timestamp: bool,
) -> Any:
    # 逐字轉錄。時間戳必須搭配 VERBATIM；SMART 模式會改寫內容，不用。
    params: dict = {"mode": "VERBATIM"}
    if language:
        params["language_codes"] = [language]
    if keywords:
        params["custom_vocabulary"] = list(keywords)
    if word_timestamp:
        params["word_timestamp"] = True
    config = types.GenerateContentConfig(
        audio_transcription_config=types.AudioTranscriptionConfig(**params)
    )
    logger.info("送出 Gemini 轉錄（%s，詞級時間戳=%s）", model, word_timestamp)
    try:
        return client.models.generate_content(
            model=model, contents=[file_obj], config=config
        )
    except Exception as exc:
        raise _wrap_gemini_error(exc, "轉錄") from exc


def _wrap_gemini_error(exc: Exception, action: str) -> TranscriptionError:
    if isinstance(exc, TranscriptionError):
        return exc
    status = getattr(exc, "code", None)
    if not isinstance(status, int):
        status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = None
    api_status = str(getattr(exc, "status", "") or "")
    detail = getattr(exc, "message", None) or str(exc)
    name = type(exc).__name__
    retryable = False
    if status is None and ("Timeout" in name or "Connect" in name or "Network" in name):
        reason, retryable = "連線失敗或逾時", True
    elif status == 400 and "API key" in detail:
        reason = "API 金鑰無效"
    elif status == 400:
        reason = "請求被拒絕（音訊格式、長度、語言代碼或設定組合有問題）"
    elif status in (401, 403):
        reason = "API 金鑰無效或沒有使用此模型的權限"
    elif status == 404:
        reason = "找不到模型或檔案（帳號可能尚未開通此模型）"
    elif status == 413:
        reason = "檔案太大"
    elif status == 429:
        reason, retryable = "超過速率限制或額度已用完", True
    elif status is not None and status >= 500:
        reason, retryable = "Gemini 伺服器錯誤", True
    else:
        reason = "失敗"
    tag = " ".join(x for x in (f"HTTP {status}" if status else "", api_status) if x)
    tag = f" [{tag}]" if tag else ""
    return TranscriptionError(
        f"Gemini {action}{reason}{tag}：{detail}"
        if reason != "失敗"
        else f"Gemini {action}失敗{tag}：{detail}",
        provider="gemini",
        status_code=status,
        retryable=retryable,
    )


# --------------------------------------------------------------------------
# Gemini 回應解析
# --------------------------------------------------------------------------
_OFFSET_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*s?\s*$")


def _parse_offset(value: Any) -> Optional[float]:
    """``"1.250s"`` → 1.25。也接受數字與 timedelta；無法解析回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    total_seconds = getattr(value, "total_seconds", None)
    if callable(total_seconds):
        return float(total_seconds())
    match = _OFFSET_RE.match(str(value))
    if not match:
        return None
    return float(match.group(1))


def _enum_name(value: Any) -> str:
    return str(getattr(value, "name", value) or "").upper()


def _gemini_segments(response: Any, model: str) -> List[dict]:
    """把回應攤平成 [{text, start, end, words:[(word, start, end)]}]。"""
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        feedback = getattr(response, "prompt_feedback", None)
        block = _enum_name(getattr(feedback, "block_reason", None))
        raise TranscriptionError(
            f"{model} 沒有回傳結果" + (f"（被擋下：{block}）" if block else "") + "。",
            provider="gemini",
        )
    candidate = candidates[0]
    finish = _enum_name(getattr(candidate, "finish_reason", None))
    if finish == "MAX_TOKENS":
        # 寧可失敗也不要交出被截斷的逐字稿
        raise TranscriptionError(
            f"{model} 的輸出達到長度上限而被截斷，請把音訊分成較短的檔案再轉錄。",
            provider="gemini",
        )
    parts = getattr(getattr(candidate, "content", None), "parts", None) or []
    segments: List[dict] = []
    for part in parts:
        transcription = getattr(part, "audio_transcription", None)
        text = getattr(transcription, "text", None)
        if text is None:
            text = getattr(part, "text", None)
        words = []
        for word in getattr(transcription, "words", None) or []:
            token = getattr(word, "word", None)
            if not token:
                continue
            words.append(
                (
                    token,
                    _parse_offset(getattr(word, "start_offset", None)),
                    _parse_offset(getattr(word, "end_offset", None)),
                )
            )
        if not (text and text.strip()) and not words:
            continue
        segments.append(
            {
                "text": text or _join_pieces(w[0] for w in words),
                "start": _parse_offset(getattr(transcription, "start_offset", None)),
                "end": _parse_offset(getattr(transcription, "end_offset", None)),
                "words": words,
            }
        )
    if not segments and finish not in ("", "STOP", "FINISH_REASON_UNSPECIFIED"):
        raise TranscriptionError(
            f"{model} 沒有產生逐字稿（結束原因：{finish}）。", provider="gemini"
        )
    return segments


# --------------------------------------------------------------------------
# SRT
# --------------------------------------------------------------------------
def _format_srt_time(seconds: float) -> str:
    millis = int(round(max(0.0, seconds) * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _segments_to_srt(segments: List[dict], model: str) -> str:
    """只用 API 回傳的時間戳組 SRT；沒有時間戳就報錯，不做任何估算。"""
    cues: List[Tuple[float, float, str]] = []

    for segment in segments:
        timed = [w for w in segment["words"] if w[1] is not None]
        if timed:
            cues.extend(_words_to_cues(segment["words"]))
        elif segment["start"] is not None and segment["end"] is not None:
            # 沒有詞級資料但有整段的起訖時間
            cues.append((segment["start"], segment["end"], segment["text"].strip()))
        elif segment["text"].strip():
            raise TranscriptionError(
                f"{model} 的回應缺少時間戳，無法產生 SRT（不會以估算時間代替）。"
                "請改用 output_format=\"text\"，或稍後重試。",
                provider="gemini",
            )

    cues = [c for c in cues if c[2]]
    if not cues:
        raise TranscriptionError(
            f"{model} 沒有回傳任何帶時間戳的文字（音訊可能沒有語音）。",
            provider="gemini",
        )

    blocks = []
    for index, (start, end, text) in enumerate(cues, 1):
        if end <= start:
            end = start + 0.001  # SRT 的結束時間必須晚於開始
        blocks.append(
            f"{index}\n{_format_srt_time(start)} --> {_format_srt_time(end)}\n{text}\n"
        )
    return "\n".join(blocks)


def _words_to_cues(
    words: List[Tuple[str, Optional[float], Optional[float]]]
) -> List[Tuple[float, float, str]]:
    cues: List[Tuple[float, float, str]] = []
    current: List[str] = []
    cue_start: Optional[float] = None
    cue_end: Optional[float] = None

    def flush() -> None:
        nonlocal current, cue_start, cue_end
        if current and cue_start is not None:
            cues.append(
                (cue_start, cue_end if cue_end is not None else cue_start,
                 _join_pieces(current))
            )
        current, cue_start, cue_end = [], None, None

    for token, start, end in words:
        if start is None:
            # 個別詞缺時間：併入目前這條字幕，不影響時間軸
            if current:
                current.append(token)
            continue
        if end is None or end < start:
            end = start
        if current and cue_start is not None and cue_end is not None:
            candidate = _join_pieces(current + [token])
            if (
                start - cue_end > SRT_GAP_SECONDS
                or end - cue_start > SRT_MAX_CUE_SECONDS
                or _display_width(candidate) > SRT_MAX_CUE_WIDTH
            ):
                flush()
        if cue_start is None:
            cue_start = start
        current.append(token)
        cue_end = end if cue_end is None else max(cue_end, end)
        if token.strip()[-1:] in _SENTENCE_END or (
            token.strip().endswith(".") and len(token.strip()) > 1
        ):
            flush()
    flush()
    return cues
