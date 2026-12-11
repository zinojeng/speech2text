import streamlit as st
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path
from shutil import copyfileobj
import time

import stt_ui

# 介面輸出格式 → stt_ui 的格式代碼
OUTPUT_FORMATS = {
    "純文字": "text",
    "Markdown": "markdown",
    "SRT (含時間戳)": "srt",
}


def transcribe_audio(audio_file, api_key, model, language, output_format):
    """轉錄檔案或二進位串流，回傳 (文字, 錯誤訊息)。"""
    try:
        with ExitStack() as stack:
            if hasattr(audio_file, "read"):
                folder = stack.enter_context(tempfile.TemporaryDirectory())
                suffix = Path(getattr(audio_file, "name", "audio.wav")).suffix
                path = Path(folder) / ("audio" + suffix)
                with path.open("wb") as handle:
                    copyfileobj(audio_file, handle)
            else:
                path = audio_file
            with st.spinner("正在轉錄音頻..."):
                result, _ = stt_ui.transcribe_for_ui(
                    path, model=model, api_key=api_key,
                    language=None if language == "自動偵測" else language,
                    output_format=OUTPUT_FORMATS.get(output_format, "text"),
                )
        return (result, None) if result.strip() else (None, "轉錄結果為空")
    except Exception as exc:
        return None, str(exc)


def main():
    st.set_page_config(
        page_title="語音轉文字",
        page_icon="🎤",
        layout="wide"
    )
    
    st.title("🎤 語音轉文字")
    st.markdown("使用 OpenAI 或 Google Gemini 的轉錄模型將音頻轉換為文字")
    
    # 側邊欄設定
    with st.sidebar:
        st.header("⚙️ 設定")
        
        # 模型選擇（先選模型，金鑰欄位才知道要哪一家的）
        model = st.selectbox(
            "選擇模型",
            options=list(stt_ui.TRANSCRIBE_MODELS),
            index=0,
            format_func=stt_ui.model_label,
            help="OpenAI 不回傳時間戳；Gemini 提供詞級時間戳，SRT 請選 Gemini"
        )
        provider = stt_ui.provider_of(model)
        key_name = stt_ui.key_label(model)

        # API Key 輸入：每家供應商各自的欄位，切換模型不會互相覆蓋
        typed_key = st.text_input(
            key_name,
            type="password",
            key=f"api_key_{provider}",
            help=f"請輸入您的 {key_name}；留空則使用環境變數"
        )
        api_key = stt_ui.resolve_api_key(
            model, openai_key=typed_key, google_key=typed_key
        )
        
        # 語言選擇
        language = st.selectbox(
            "語言設定",
            options=[
                "自動偵測",
                "zh (中文)",
                "en (英文)",
                "ja (日文)",
                "ko (韓文)",
                "es (西班牙文)",
                "fr (法文)",
                "de (德文)",
                "it (義大利文)",
                "pt (葡萄牙文)",
                "ru (俄文)"
            ],
            index=0,
            help="選擇音頻的語言，或使用自動偵測"
        )
        
        # 輸出格式選擇
        output_format = st.selectbox(
            "輸出格式",
            options=["純文字", "Markdown", "SRT (含時間戳)"],
            index=0,
            help="選擇轉錄結果的輸出格式"
        )
        if output_format == "SRT (含時間戳)" and provider == stt_ui.PROVIDER_OPENAI:
            st.warning(stt_ui.ESTIMATED_SRT_NOTICE)
        
        st.markdown("---")
        st.markdown("### 💡 使用說明")
        st.markdown("""
        1. 選擇模型，輸入該模型供應商的 API 金鑰
        2. 選擇語言與輸出格式
        3. 上傳音頻檔案
        4. 點擊「開始轉錄」
        """)
    
    # 主要內容區域
    col1, col2 = st.columns([1, 1])
    
    with col1:
        st.header("📁 音頻上傳")
        
        # 檔案上傳
        uploaded_file = st.file_uploader(
            "選擇音頻檔案",
            type=['mp3', 'wav', 'flac', 'm4a', 'ogg', 'webm'],
            help="支援格式: MP3, WAV, FLAC, M4A, OGG, WebM"
        )
        
        if uploaded_file is not None:
            st.success(f"已上傳檔案: {uploaded_file.name}")
            st.info(f"檔案大小: {uploaded_file.size / 1024 / 1024:.2f} MB")
            
            # 音頻播放器
            st.audio(uploaded_file, format=uploaded_file.type)
    
    with col2:
        st.header("📝 轉錄結果")
        
        # 轉錄按鈕
        if st.button("🚀 開始轉錄", type="primary", use_container_width=True):
            if not api_key:
                st.error(f"❌ 請先輸入 {key_name}")
            elif not uploaded_file:
                st.error("❌ 請先上傳音頻檔案")
            else:
                # 處理語言代碼
                lang_code = None if language == "自動偵測" else language.split(" ")[0]
                
                # 開始轉錄
                start_time = time.time()
                uploaded_file.seek(0)

                result, error = transcribe_audio(
                    uploaded_file, api_key, model, lang_code, output_format
                )
                
                end_time = time.time()

                if error:
                    st.error(f"❌ 轉錄失敗: {error}")
                else:
                    st.success(f"✅ 轉錄完成！耗時: {end_time - start_time:.2f} 秒")
                    
                    # 顯示結果
                    if output_format == "Markdown":
                        st.markdown(result)
                    elif output_format == "SRT (含時間戳)":
                        if provider == stt_ui.PROVIDER_OPENAI:
                            st.warning(f"⚠️ {stt_ui.ESTIMATED_SRT_NOTICE}")
                        st.code(result, language="srt")
                    else:
                        st.text_area("轉錄結果", result, height=400)
                    
                    # 下載按鈕
                    file_extension = {
                        "純文字": "txt",
                        "Markdown": "md",
                        "SRT (含時間戳)": "srt"
                    }[output_format]
                    
                    st.download_button(
                        label=f"📥 下載 {output_format} 檔案",
                        data=result,
                        file_name=f"transcript.{file_extension}",
                        mime="text/markdown" if file_extension == "md" else "text/plain"
                    )

    # 頁腳資訊
    st.markdown("---")
    st.markdown("""
    <div style='text-align: center; color: #666;'>
        <p>🤖 OpenAI / Gemini 轉錄模型 | 🔐 API 金鑰不會被儲存</p>
    </div>
    """, unsafe_allow_html=True)

if __name__ == "__main__":
    main()