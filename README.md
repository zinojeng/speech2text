---
title: 音訊轉文字與優化系統
emoji: 🎙️
colorFrom: blue
colorTo: purple
sdk: gradio
sdk_version: 4.19.2
app_file: app.py
pinned: false
---

# Speech2Text 應用程式

將錄音轉成逐字稿、Markdown 或字幕，也可以搭配投影片和文件整理研究筆記。

## 快速啟動

以 Python 3.11 建立環境，然後啟動 Streamlit：

```bash
python3.11 -m venv venv_app
source venv_app/bin/activate
python -m pip install -r requirements.txt
./start_app.sh
```

在「語音轉文字」選擇服務並輸入該服務的 API 金鑰。從命令列執行時，請先設定對應的環境變數。

| 服務與模型 | 金鑰 | 適用輸出 |
| --- | --- | --- |
| OpenAI `gpt-transcribe` | `OPENAI_API_KEY` | 原文逐字稿、Markdown |
| Google `gemini-transcribe-1` | `GOOGLE_API_KEY` 或 `GEMINI_API_KEY` | 原文逐字稿、Markdown、依詞級時間戳產生的 SRT |

```bash
python gpt4o_transcribe.py lecture.mp3 --model gpt-transcribe --language zh --format text --output lecture.txt
python gpt4o_transcribe.py lecture.mp3 --model gemini-transcribe-1 --language zh --format srt --output lecture.srt
```

既有指令的 `gpt-4o-transcribe` 和 `gpt-4o-mini-transcribe` 會使用 `gpt-transcribe`，`gemini-3.5-transcribe` 會使用 `gemini-transcribe-1`。Streamlit 另提供 OpenAI 估算時間軸的 SRT，下載前會顯示提示。

OpenAI 檔案轉錄的單次上傳上限為 25 MB。Gemini 的詞級時間戳最多支援 8 小時錄音。若需要可回到原音核對的字幕，請選 Gemini。[OpenAI 檔案轉錄指南](https://developers.openai.com/zh-Hant/api/docs/guides/speech-to-text) · [Gemini 轉錄指南](https://aistudio.google.com/docs/transcribe?generate-content=true)

## 用 Claude Code 進行學術研究

在專案目錄啟動研究。每個角色有獨立的 Claude Code session，共用同一個研究問題，可以互傳發現並視需要委派 subagent。

```bash
python3 scripts/research_launch.py launch "中英混合訪談的逐字稿，研究者如何評估人名辨識與字幕對齊？"
claude agents --cwd "$PWD"
```

啟動器會印出本次研究的目錄。整合完成後，在該目錄的 `HANDOFF.md` 可讀到結論、來源及審查意見。[角色選擇、模型與進度查詢](docs/research-workflow.md)

## 故障排除

### 修復 magika 套件問題

如果遇到 PDF 轉換失敗，錯誤信息包含 "JSONDecodeError"，請執行：

```bash
python fix_magika.py
```

### 音訊處理問題

如果遇到音訊處理問題，請確保已安裝 ffmpeg：

```bash
# macOS
brew install ffmpeg

# Ubuntu/Debian
sudo apt-get install ffmpeg

# Windows (使用 Chocolatey)
choco install ffmpeg
```

## 系統需求

- Python 3.11（Docker 映像使用的版本）
- 網絡連接（用於 API 調用）
- ffmpeg（用於音訊處理，可選但推薦）

## 主要功能

1. **文件轉換與關鍵詞**：將各種格式文件轉為 Markdown
2. **語音轉文字**：將音訊檔案轉換為文字
3. **文字優化**：優化轉錄文字，製作會議記錄或講稿

## API 設定

應用程式使用以下 API 服務：
- OpenAI API（用於語音轉錄和文字優化）
- Google Gemini API（用於語音轉錄、字幕與文字優化）
- ElevenLabs API（用於高級語音轉錄，可選）

請在應用程式側邊欄設定相應的 API 金鑰。

## 作者

**Tseng Yao Hsien**  
Endocrinologist  
Tungs' Taichung MetroHarbor Hospital
