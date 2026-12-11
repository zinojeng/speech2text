"""
增強版轉錄程式
Enhanced Transcription Script

依 --model 分派到 OpenAI 或 Gemini（經共用 API transcription.transcribe_file）。
SRT 需要真實時間戳，只有 Gemini 轉錄模型給得出來。

支援功能：
- 大檔案自動切割（超過 20 分鐘自動分段）
- MP4 影片檔案音軌提取
- 多種音訊格式支援
- 自動合併轉錄結果
- 進度顯示
"""

import os
import sys
import argparse
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime

import cli_transcribe
from cli_transcribe import DEFAULT_MODEL

# 支援的音訊格式
AUDIO_EXTENSIONS = {'.mp3', '.wav', '.m4a', '.aac', '.flac', '.ogg', '.wma'}
VIDEO_EXTENSIONS = {'.mp4', '.mov', '.avi', '.mkv', '.webm'}

def check_ffmpeg():
    """檢查 ffmpeg 是否可用"""
    try:
        subprocess.run(['ffmpeg', '-version'], capture_output=True, check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False

def get_audio_duration(file_path):
    """獲取音訊檔案長度（秒）"""
    try:
        cmd = [
            'ffprobe', '-v', 'quiet', '-show_entries', 'format=duration',
            '-of', 'csv=p=0', str(file_path)
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return float(result.stdout.strip())
    except (subprocess.CalledProcessError, ValueError):
        return None

def extract_audio_from_video(video_path, output_path):
    """從影片檔案提取音軌"""
    try:
        cmd = [
            'ffmpeg', '-i', str(video_path), '-vn', '-acodec', 'mp3',
            '-ab', '128k', '-ar', '44100', '-y', str(output_path)
        ]
        subprocess.run(cmd, capture_output=True, check=True)
        return True
    except subprocess.CalledProcessError:
        return False

def split_audio_file(input_path, output_dir, segment_duration=1200):
    """
    切割音訊檔案
    
    Args:
        input_path: 輸入檔案路徑
        output_dir: 輸出目錄
        segment_duration: 每段長度（秒），預設 20 分鐘
        
    Returns:
        切割後的檔案路徑列表
    """
    try:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        
        # 使用 ffmpeg 切割檔案
        output_pattern = output_dir / "segment_%03d.mp3"
        
        # 來源已是 mp3 才能直接複製串流；其他格式要重新編碼成 mp3
        if Path(input_path).suffix.lower() == '.mp3':
            codec_args = ['-c', 'copy']
        else:
            codec_args = ['-vn', '-acodec', 'libmp3lame', '-ab', '128k']

        cmd = [
            'ffmpeg', '-i', str(input_path), '-f', 'segment',
            '-segment_time', str(segment_duration), *codec_args,
            '-reset_timestamps', '1', '-y', str(output_pattern)
        ]
        
        subprocess.run(cmd, capture_output=True, check=True)
        
        # 找到所有生成的片段
        segments = sorted(output_dir.glob("segment_*.mp3"))
        return segments
        
    except subprocess.CalledProcessError as e:
        print(f"檔案切割失敗: {e}", file=sys.stderr)
        return []

def transcribe_audio_file(file_path, model, language, output_format="text", keywords=None):
    """轉錄單一音訊檔案；失敗時印出原因並回傳 None"""
    try:
        return cli_transcribe.transcribe(
            file_path,
            model=model,
            language=language,
            output_format=output_format,
            keywords=keywords,
        )
    except Exception as e:
        print(f"轉錄失敗: {e}", file=sys.stderr)
        return None

def process_audio_file(input_path, model=DEFAULT_MODEL, language="zh", max_duration=1200,
                       output_format="text", keywords=None):
    """
    處理音訊檔案（包括切割和轉錄）

    Args:
        input_path: 輸入檔案路徑
        model: 轉錄模型
        language: 語言代碼
        max_duration: 最大片段長度（秒）
        output_format: text / markdown / srt
        keywords: 專有名詞提示

    Returns:
        (轉錄內容, 失敗的片段數)；完全失敗時內容為 None
    """
    input_path = Path(input_path)
    api_format = "srt" if output_format == "srt" else "text"

    # 檢查檔案是否存在
    if not input_path.exists():
        print(f"檔案不存在: {input_path}", file=sys.stderr)
        return None, 0

    # 檢查模型、格式與金鑰（只要求所選模型那一家的金鑰）
    try:
        model = cli_transcribe.resolve_model(model)
        problem = cli_transcribe.format_error(model, api_format)
        if problem:
            raise ValueError(problem)
        cli_transcribe.require_api_key(model)
    except ValueError as e:
        print(f"錯誤: {e}", file=sys.stderr)
        return None, 0

    # 處理影片檔案
    if input_path.suffix.lower() in VIDEO_EXTENSIONS:
        if not check_ffmpeg():
            print("處理影片檔案需要 ffmpeg，請先安裝", file=sys.stderr)
            return None, 0

        print("偵測到影片檔案，正在提取音軌...")

        with tempfile.TemporaryDirectory() as temp_dir:
            audio_path = Path(temp_dir) / f"{input_path.stem}.mp3"

            if not extract_audio_from_video(input_path, audio_path):
                print("音軌提取失敗", file=sys.stderr)
                return None, 0

            print("音軌提取成功")
            return process_audio_file(audio_path, model, language, max_duration,
                                      output_format, keywords)

    # 檢查檔案長度
    duration = get_audio_duration(input_path)
    if duration is None:
        print("無法獲取音訊檔案長度", file=sys.stderr)
        return None, 0

    print(f"音訊檔案長度: {duration:.1f} 秒 ({duration/60:.1f} 分鐘)")

    # 如果檔案不需要切割
    if duration <= max_duration:
        print("檔案長度在限制內，直接轉錄...")
        return transcribe_audio_file(input_path, model, language, api_format, keywords), 0

    # 需要切割檔案
    print(f"檔案超過 {max_duration/60:.1f} 分鐘限制，開始切割...")

    if not check_ffmpeg():
        print("檔案切割需要 ffmpeg，請先安裝", file=sys.stderr)
        return None, 0

    with tempfile.TemporaryDirectory() as temp_dir:
        # 切割檔案
        segments = split_audio_file(input_path, temp_dir, max_duration)

        if not segments:
            print("檔案切割失敗", file=sys.stderr)
            return None, 0

        print(f"檔案已切割為 {len(segments)} 個片段")

        # 轉錄每個片段
        all_transcripts = []
        srt_parts = []
        failed = 0

        for i, segment in enumerate(segments, 1):
            print(f"正在轉錄片段 {i}/{len(segments)}: {segment.name}")

            transcript = transcribe_audio_file(segment, model, language, api_format, keywords)

            if transcript:
                all_transcripts.append(transcript)
                print(f"片段 {i} 轉錄成功 ({len(transcript)} 字符)")
            else:
                failed += 1
                print(f"片段 {i} 轉錄失敗", file=sys.stderr)
                all_transcripts.append(f"[片段 {i} 轉錄失敗]")

            # SRT：失敗的片段沒有字幕，但時間軸仍要往後推
            srt_parts.append((transcript or "", get_audio_duration(segment) or max_duration))

        if failed == len(segments):
            print("所有片段轉錄都失敗", file=sys.stderr)
            return None, failed

        # 合併所有轉錄結果
        if api_format == "srt":
            combined_transcript = cli_transcribe.merge_srt(srt_parts)
        else:
            combined_transcript = "\n\n".join(all_transcripts)
        print(f"所有片段轉錄完成，總長度: {len(combined_transcript)} 字符")

        return combined_transcript, failed

def save_transcript(transcript, input_path, output_format="text", model=DEFAULT_MODEL):
    """保存轉錄結果"""
    input_path = Path(input_path)
    
    # 生成輸出檔案名稱
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base_name = input_path.stem
    
    if output_format == "markdown":
        output_file = input_path.parent / f"{base_name}_轉錄_{timestamp}.md"
        content = f"# {base_name} - 轉錄結果\n\n"
        content += f"**檔案名稱**: {input_path.name}\n"
        content += f"**轉錄時間**: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        content += f"**轉錄模型**: {model}\n\n"
        content += "## 轉錄內容\n\n"
        content += transcript
    elif output_format == "srt":
        # SRT 必須是純字幕內容，不能加檔頭
        output_file = input_path.parent / f"{base_name}_轉錄_{timestamp}.srt"
        content = transcript
    else:
        output_file = input_path.parent / f"{base_name}_轉錄_{timestamp}.txt"
        content = f"檔案名稱: {input_path.name}\n"
        content += f"轉錄時間: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        content += f"轉錄模型: {model}\n"
        file_duration = get_audio_duration(input_path)
        if file_duration is not None:
            content += f"檔案長度: {file_duration:.1f} 秒\n"
        content += "\n" + "="*50 + "\n"
        content += "轉錄內容:\n\n"
        content += transcript
    
    try:
        with open(output_file, 'w', encoding='utf-8') as f:
            f.write(content)
        
        print(f"轉錄結果已保存: {output_file}")
        return str(output_file)
        
    except Exception as e:
        print(f"保存檔案失敗: {e}", file=sys.stderr)
        return None

def main():
    parser = argparse.ArgumentParser(
        description="增強版語音轉文字工具（OpenAI / Gemini），支援大檔案切割和影片處理"
    )
    parser.add_argument(
        "audio_file",
        type=str,
        help="音訊或影片檔案路徑"
    )
    parser.add_argument(
        "--model",
        type=cli_transcribe.model_argument,
        default=DEFAULT_MODEL,
        help=cli_transcribe.model_help()
    )
    parser.add_argument(
        "--language",
        type=str,
        default="zh",
        help="指定語言代碼 (預設: zh)"
    )
    parser.add_argument(
        "--format",
        type=str,
        default="text",
        choices=["text", "srt", "markdown"],
        help="輸出格式: text, srt, markdown (預設: text)"
    )
    parser.add_argument(
        "--max-duration",
        type=int,
        default=1200,
        help="最大片段長度（秒），預設 1200 秒（20分鐘）"
    )
    parser.add_argument(
        "--keywords",
        type=str,
        default=None,
        help="專有名詞提示，以逗號分隔"
    )
    
    args = parser.parse_args()
    cli_transcribe.load_env()

    problem = cli_transcribe.format_error(args.model, args.format)
    if problem:
        print(f"錯誤: {problem}", file=sys.stderr)
        sys.exit(1)
    
    print("=== 增強版轉錄工具 ===")
    print(f"輸入檔案: {args.audio_file}")
    print(f"轉錄模型: {args.model}")
    print(f"語言設定: {args.language}")
    print(f"輸出格式: {args.format}")
    print(f"最大片段: {args.max_duration} 秒")
    print()
    
    # 檢查是否已存在轉錄檔案
    input_path = Path(args.audio_file)
    existing_ext = cli_transcribe.output_extension(args.format)
    existing_files = list(input_path.parent.glob(f"{input_path.stem}_轉錄_*{existing_ext}"))
    
    if existing_files:
        latest_file = max(existing_files, key=lambda x: x.stat().st_mtime)
        print(f"⚠️  發現已存在的轉錄檔案: {latest_file.name}")
        
        try:
            choice = input("是否要重新轉錄？(y/N): ").strip().lower()
        except EOFError:
            # 非互動執行（例如被其他程式呼叫）時沿用既有檔案
            choice = ""
        if choice not in ['y', 'yes']:
            print("使用已存在的轉錄檔案")
            print(f"📄 檔案位置: {latest_file}")
            sys.exit(0)
        else:
            print("將重新轉錄...")
    
    # 開始轉錄
    transcript, failed_segments = process_audio_file(
        args.audio_file,
        args.model,
        args.language,
        args.max_duration,
        args.format,
        args.keywords
    )
    
    if transcript:
        # 保存結果
        output_file = save_transcript(transcript, args.audio_file, args.format, args.model)
        
        if not output_file:
            print("\n❌ 保存檔案失敗", file=sys.stderr)
            sys.exit(1)

        print(f"📄 輸出檔案: {output_file}")
        print(f"📊 內容長度: {len(transcript)} 字符")
        if failed_segments:
            # 已轉好的片段照樣保存，但整體視為失敗，讓呼叫端知道內容不完整
            print(f"\n❌ 有 {failed_segments} 個片段轉錄失敗，輸出檔案內容不完整", file=sys.stderr)
            sys.exit(1)
        print("\n=== 轉錄完成 ===")
        print("✅ 轉錄成功")
    else:
        print("\n❌ 轉錄失敗", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()