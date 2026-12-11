"""
gpt4o_transcribe.py

單檔語音轉文字命令列工具。檔名是歷史遺留；實際依 --model 分派到 OpenAI 或
Gemini（經共用 API transcription.transcribe_file）。

使用方法:
  python gpt4o_transcribe.py <音訊檔案路徑> [--model <模型名稱>]
         [--language <語言代碼>] [--format text|markdown|srt]
         [--keywords 詞1,詞2] [--output <輸出檔案>]

輸出約定（audio_auto.sh 等腳本依賴這個約定）:
  - stdout 只有轉錄結果本身（或用 --output 直接寫檔）
  - 進度與錯誤訊息一律寫到 stderr
  - 失敗時結束碼非 0，且不會留下輸出檔

金鑰: OpenAI 模型讀 OPENAI_API_KEY；Gemini 模型讀 GOOGLE_API_KEY
（或 GEMINI_API_KEY）。只需要設定所選模型那一家的金鑰。

SRT 需要真實時間戳，只有 Gemini 轉錄模型給得出來；OpenAI 模型搭配
--format srt 會直接報錯。
"""

import argparse
import os
import stat
import sys
import tempfile
from pathlib import Path

import cli_transcribe
from cli_transcribe import DEFAULT_MODEL, OUTPUT_FORMATS


def build_parser():
    parser = argparse.ArgumentParser(description="語音轉文字（OpenAI / Gemini）")
    parser.add_argument("audio_file", type=str, help="音訊檔案路徑")
    parser.add_argument(
        "--model",
        type=cli_transcribe.model_argument,
        default=DEFAULT_MODEL,
        help=cli_transcribe.model_help(),
    )
    parser.add_argument(
        "--language",
        type=str,
        default="zh",
        help="指定語言代碼 (預設: zh)",
    )
    parser.add_argument(
        "--format",
        type=str,
        default="text",
        choices=list(OUTPUT_FORMATS),
        help="輸出格式: text, markdown, srt (預設: text)",
    )
    parser.add_argument(
        "--keywords",
        type=str,
        default=None,
        help="專有名詞提示，以逗號分隔",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=str,
        default=None,
        help="把結果寫到這個檔案（預設寫到 stdout）",
    )
    return parser


def _write_output(path, content):
    """先寫暫存檔再改名，失敗或中斷時不會留下半個輸出檔。

    暫存檔用 mkstemp 建在目的資料夾，每次執行檔名都不同，同時跑多個
    轉錄也不會互相刪除或覆寫對方的暫存檔。
    """
    target = Path(path)
    fd, temp_name = tempfile.mkstemp(
        dir=str(target.parent), prefix=f".{target.name}.", suffix=".part"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        # 覆寫既有輸出檔時沿用它原本的權限；新檔維持 mkstemp 的權限
        if target.exists():
            os.chmod(temp_name, stat.S_IMODE(target.stat().st_mode))
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def main(argv=None):
    args = build_parser().parse_args(argv)
    cli_transcribe.load_env()

    if not os.path.isfile(args.audio_file):
        print(f"轉錄失敗: 找不到音訊檔案 {args.audio_file}", file=sys.stderr)
        return 1

    problem = cli_transcribe.format_error(args.model, args.format)
    if problem:
        print(f"錯誤：{problem}", file=sys.stderr)
        return 1

    try:
        print(f"開始轉錄（{args.model}）...", file=sys.stderr)
        result = cli_transcribe.transcribe(
            args.audio_file,
            model=args.model,
            language=args.language,
            output_format=args.format,
            keywords=args.keywords,
        )
    except KeyboardInterrupt:
        print("轉錄已中斷", file=sys.stderr)
        return 130
    except Exception as exc:  # TranscriptionError、金鑰缺失、格式不支援……
        print(f"轉錄失敗: {exc}", file=sys.stderr)
        return 1

    if args.format == "markdown":
        result = cli_transcribe.as_markdown(result)
    elif not result.endswith("\n"):
        result += "\n"

    try:
        if args.output:
            _write_output(args.output, result)
            print(f"已寫入: {args.output}", file=sys.stderr)
        else:
            sys.stdout.write(result)
            sys.stdout.flush()
    except OSError as exc:
        print(f"寫入失敗: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
