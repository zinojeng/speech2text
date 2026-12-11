"""cli_transcribe.py

命令列／批次工具共用的轉錄入口。

所有 CLI（gpt4o_transcribe.py、enhanced_gpt4o_transcribe.py、
batch_audio_processor.py、batch_audio_smart.py、batch_processor_cli.py、
batch_audio_processing 的 TranscriptionService、audio_auto.sh）都經由這裡
呼叫共用 API ``transcription.transcribe_file``，由它依模型分派到 OpenAI 或
Gemini。這個檔案本身不碰任何供應商 SDK，只負責 CLI 這一層的事：

- 模型名稱：接受現行模型與舊名稱（經 model_config.upgrade_legacy_model 升級）
- 金鑰：每個模型只要求「它自己那家」的金鑰
- 輸出格式：text / markdown / srt（markdown 是 text 加標題）
- SRT 合併：多段、多檔合併時平移時間軸並重新編號

給 shell 腳本用的子命令（結果寫 stdout，訊息寫 stderr，失敗回傳非 0）::

    python cli_transcribe.py models             # 列出現行模型，一行一個
    python cli_transcribe.py resolve <名稱>      # 印出升級後的模型名稱
    python cli_transcribe.py provider <名稱>     # 印出 openai 或 gemini
    python cli_transcribe.py check-key <名稱>    # 檢查該模型所需的金鑰
    python cli_transcribe.py check-format <名稱> <格式>
    python cli_transcribe.py shift-srt --offset-ms N --start-index K < in.srt
    python cli_transcribe.py duration-ms <音訊檔>
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple, Union

from model_config import (
    GEMINI_TRANSCRIBE,
    LEGACY_MODEL_ALIASES,
    OPENAI_TRANSCRIBE,
    is_openai_model,
    upgrade_legacy_model,
)

DEFAULT_MODEL = OPENAI_TRANSCRIBE
OUTPUT_FORMATS = ("text", "markdown", "srt")
OUTPUT_EXTENSIONS = {"text": ".txt", "markdown": ".md", "md": ".md", "srt": ".srt"}

_KEY_ENV = {
    "openai": ("OPENAI_API_KEY",),
    "gemini": ("GOOGLE_API_KEY", "GEMINI_API_KEY"),
}

_SRT_TIME = r"(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})"
_SRT_TIMING_RE = re.compile(rf"^\s*{_SRT_TIME}\s*-->\s*{_SRT_TIME}(.*)$")


class UnknownModelError(ValueError):
    """模型名稱不是任何一個可用的轉錄模型。"""


# --------------------------------------------------------------------------
# 模型
# --------------------------------------------------------------------------
def current_models() -> Tuple[str, ...]:
    """現行對外宣傳的轉錄模型。"""
    return (OPENAI_TRANSCRIBE, GEMINI_TRANSCRIBE)


def legacy_models() -> Tuple[str, ...]:
    """仍然接受、會自動升級的舊轉錄模型名稱。"""
    current = set(current_models())
    return tuple(
        sorted(
            name
            for name, target in LEGACY_MODEL_ALIASES.items()
            if target in current and name not in current
        )
    )


def resolve_model(name: Optional[str]) -> str:
    """把使用者給的名稱換成現行轉錄模型；不是轉錄模型就丟 UnknownModelError。"""
    cleaned = (name or "").strip()
    if not cleaned:
        return DEFAULT_MODEL
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/"):]
    resolved = upgrade_legacy_model(cleaned)
    if resolved not in current_models():
        raise UnknownModelError(
            f"不支援的轉錄模型: {name}（可用: {', '.join(current_models())}）"
        )
    return resolved


def provider_for(model: Optional[str]) -> str:
    """回傳 'openai' 或 'gemini'。"""
    return "openai" if is_openai_model(resolve_model(model)) else "gemini"


def model_argument(value: str) -> str:
    """argparse 的 type=：接受舊名稱並升級，升級時在 stderr 提示。"""
    try:
        resolved = resolve_model(value)
    except UnknownModelError as exc:
        raise argparse.ArgumentTypeError(str(exc))
    if resolved != value.strip():
        print(f"ℹ️  模型 {value} 已改用 {resolved}", file=sys.stderr)
    return resolved


def model_help() -> str:
    text = f"轉錄模型: {', '.join(current_models())} (預設: {DEFAULT_MODEL})"
    legacy = legacy_models()
    if legacy:
        text += f"；舊名稱 {', '.join(legacy)} 會自動對應到現行模型"
    return text


# --------------------------------------------------------------------------
# 金鑰
# --------------------------------------------------------------------------
def load_env() -> None:
    """載入 .env（沒裝 python-dotenv 就略過，直接用環境變數）。"""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()
    here = Path(__file__).resolve().parent / ".env"
    if here.exists():
        load_dotenv(here)


def key_env_names(model: Optional[str]) -> Tuple[str, ...]:
    return _KEY_ENV[provider_for(model)]


def api_key_for(model: Optional[str]) -> Optional[str]:
    """該模型所屬供應商的金鑰；沒設定回傳 None。絕不回傳別家的金鑰。"""
    for env_name in key_env_names(model):
        value = (os.getenv(env_name) or "").strip().strip("\"'")
        if value:
            return value
    return None


def require_api_key(model: Optional[str]) -> str:
    key = api_key_for(model)
    if not key:
        names = " 或 ".join(key_env_names(model))
        raise ValueError(
            f"模型 {resolve_model(model)} 需要 {names}，請在 .env 或環境變數中設定"
        )
    return key


# --------------------------------------------------------------------------
# 格式
# --------------------------------------------------------------------------
def output_extension(output_format: str) -> str:
    return OUTPUT_EXTENSIONS.get((output_format or "text").lower(), ".txt")


def format_error(model: Optional[str], output_format: str) -> Optional[str]:
    """這個模型給不出這個格式時回傳原因；可以就回傳 None。"""
    fmt = (output_format or "text").lower()
    if fmt not in OUTPUT_EXTENSIONS:
        return f"不支援的輸出格式: {output_format}（可用: {', '.join(OUTPUT_FORMATS)}）"
    if fmt == "srt" and provider_for(model) == "openai":
        return (
            f"{resolve_model(model)} 不回傳時間戳，無法產生 SRT。"
            f"請改用 {GEMINI_TRANSCRIBE}（真實詞級時間戳）。"
        )
    return None


def as_markdown(text: str, title: str = "語音轉錄結果") -> str:
    return f"# {title}\n\n{text.strip()}\n"


# --------------------------------------------------------------------------
# 轉錄
# --------------------------------------------------------------------------
def transcribe(
    path: Union[str, os.PathLike],
    *,
    model: Optional[str] = None,
    language: Optional[str] = None,
    output_format: str = "text",
    api_key: Optional[str] = None,
    keywords: Union[None, str, Sequence[str]] = None,
) -> str:
    """經共用 API 轉錄一個檔案，回傳純文字逐字稿或 SRT 字串。

    output_format 只接受 "text" 或 "srt"；markdown 由呼叫端用 as_markdown() 包裝。
    失敗一律丟例外（transcription.TranscriptionError 或 ValueError），不回傳
    錯誤字串、None 或空字串。
    """
    fmt = (output_format or "text").lower()
    if fmt in ("markdown", "md"):
        fmt = "text"
    resolved = resolve_model(model)
    problem = format_error(resolved, fmt)
    if problem:
        raise ValueError(problem)
    if api_key is None:
        api_key = require_api_key(resolved)

    from transcription import transcribe_file

    # 大檔切割、影片抽音軌都由 transcribe_file 自己處理，這裡不重複做。
    result = transcribe_file(
        str(path),
        model=resolved,
        language=language or None,
        output_format=fmt,
        api_key=api_key,
        keywords=keywords or None,
    )
    if not isinstance(result, str) or not result.strip():
        raise RuntimeError(f"{resolved} 沒有回傳任何轉錄內容: {Path(str(path)).name}")
    return result


# --------------------------------------------------------------------------
# SRT 合併
# --------------------------------------------------------------------------
def _to_ms(hours: str, minutes: str, seconds: str, millis: str) -> int:
    return (
        (int(hours) * 3600 + int(minutes) * 60 + int(seconds)) * 1000
        + int(millis.ljust(3, "0"))
    )


def _from_ms(total_ms: int) -> str:
    total_ms = max(0, int(total_ms))
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def parse_srt(srt_text: str) -> List[Tuple[int, int, str, List[str]]]:
    """解析成 [(start_ms, end_ms, 時間行尾端的附加設定, [文字行...])]。

    以時間行為準，不依賴序號是否連續，也不會把純數字的字幕內容當成序號。
    """
    lines = (srt_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: List[Tuple[int, int, str, List[str]]] = []
    current: Optional[List[str]] = None
    for index, line in enumerate(lines):
        match = _SRT_TIMING_RE.match(line)
        if match:
            # 前一則字幕的最後一行若是這一則的序號，要拿掉
            if current and current[-1].strip().isdigit():
                current.pop()
            groups = match.groups()
            start = _to_ms(*groups[0:4])
            end = _to_ms(*groups[4:8])
            current = []
            cues.append((start, end, groups[8].rstrip(), current))
        elif current is not None:
            current.append(line)
    cleaned = []
    for start, end, tail, text_lines in cues:
        while text_lines and not text_lines[-1].strip():
            text_lines.pop()
        while text_lines and not text_lines[0].strip():
            text_lines.pop(0)
        cleaned.append((start, end, tail, text_lines))
    return cleaned


def shift_srt(srt_text: str, offset_ms: int = 0, start_index: int = 1) -> Tuple[str, int]:
    """平移時間軸並從 start_index 重新編號。回傳 (SRT 文字, 字幕則數)。"""
    blocks = []
    count = 0
    for start, end, tail, text_lines in parse_srt(srt_text):
        number = start_index + count
        timing = f"{_from_ms(start + offset_ms)} --> {_from_ms(end + offset_ms)}{tail}"
        blocks.append("\n".join([str(number), timing] + text_lines))
        count += 1
    text = "\n\n".join(blocks)
    return (text + "\n" if text else ""), count


def srt_end_ms(srt_text: str) -> int:
    """最後一則字幕的結束時間（毫秒）；沒有字幕回傳 0。"""
    return max((end for _start, end, _tail, _lines in parse_srt(srt_text)), default=0)


def merge_srt(parts: Iterable[Tuple[str, Optional[float]]]) -> str:
    """把多段 SRT 接成一份連續時間軸。

    parts: [(SRT 文字, 該段音訊長度秒數或 None)]。長度未知時以該段最後一則
    字幕的結束時間當作長度。
    """
    merged = []
    offset_ms = 0
    next_index = 1
    for srt_text, duration_seconds in parts:
        shifted, count = shift_srt(srt_text, offset_ms, next_index)
        if shifted:
            merged.append(shifted)
        next_index += count
        if duration_seconds and duration_seconds > 0:
            offset_ms += int(round(duration_seconds * 1000))
        else:
            offset_ms += srt_end_ms(srt_text)
    return "\n".join(merged)


def audio_duration_seconds(path: Union[str, os.PathLike]) -> Optional[float]:
    """用 ffprobe 取得長度；取不到回傳 None。"""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                "-of", "csv=p=0", str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return float(result.stdout.strip())
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError):
        return None


# --------------------------------------------------------------------------
# 給 shell 腳本用的子命令
# --------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="轉錄 CLI 共用工具")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("models", help="列出現行轉錄模型")
    sub.add_parser("legacy-models", help="列出仍接受的舊模型名稱")
    for name in ("resolve", "provider", "check-key"):
        sub.add_parser(name).add_argument("model")
    check_format = sub.add_parser("check-format")
    check_format.add_argument("model")
    check_format.add_argument("format")
    shift = sub.add_parser("shift-srt", help="平移並重新編號 SRT（stdin → stdout）")
    shift.add_argument("--offset-ms", type=int, default=0)
    shift.add_argument("--start-index", type=int, default=1)
    sub.add_parser("srt-end-ms", help="最後一則字幕的結束時間（stdin）")
    sub.add_parser("duration-ms").add_argument("path")
    args = parser.parse_args(argv)

    try:
        if args.command == "models":
            print("\n".join(current_models()))
        elif args.command == "legacy-models":
            print("\n".join(legacy_models()))
        elif args.command == "resolve":
            print(resolve_model(args.model))
        elif args.command == "provider":
            print(provider_for(args.model))
        elif args.command == "check-key":
            load_env()
            require_api_key(args.model)
        elif args.command == "check-format":
            problem = format_error(args.model, args.format)
            if problem:
                print(problem, file=sys.stderr)
                return 1
        elif args.command == "shift-srt":
            text, _count = shift_srt(sys.stdin.read(), args.offset_ms, args.start_index)
            sys.stdout.write(text)
        elif args.command == "srt-end-ms":
            print(srt_end_ms(sys.stdin.read()))
        elif args.command == "duration-ms":
            seconds = audio_duration_seconds(args.path)
            if seconds is None:
                return 1
            print(int(round(seconds * 1000)))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
