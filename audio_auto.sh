#!/bin/bash

# ==============================================================================
# 批次音訊處理自動化腳本
# Batch Audio Processing Automation Script
# 
# 此腳本用於簡化批次音訊處理程式的使用
# ==============================================================================

# 顏色定義
RED='\033[0;31m'
GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# 腳本所在目錄
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 確保 temp 資料夾存在
TEMP_DIR="$SCRIPT_DIR/temp"
mkdir -p "$TEMP_DIR"

# 模型名稱以 model_config.py 為準，不在這裡寫死
OPENAI_MODEL="gpt-transcribe"
GEMINI_MODEL="gemini-transcribe-1"
FINAL_RESULT=0

load_model_names() {
    local NAMES
    if NAMES=$(python cli_transcribe.py models 2>/dev/null) && [ -n "$NAMES" ]; then
        OPENAI_MODEL=$(echo "$NAMES" | sed -n '1p')
        GEMINI_MODEL=$(echo "$NAMES" | sed -n '2p')
    fi
}

# 顯示標題
echo -e "${BLUE}===================================================${NC}"
echo -e "${BLUE}       批次音訊處理自動化腳本 v1.0${NC}"
echo -e "${BLUE}   Batch Audio Processing Automation Script${NC}"
echo -e "${BLUE}===================================================${NC}"
echo ""

# 檢查必要檔案
check_requirements() {
    echo -e "${BLUE}📋 檢查必要檔案...${NC}"

    # 檢查 Python 腳本
    for required in gpt4o_transcribe.py cli_transcribe.py; do
        if [ ! -f "$required" ]; then
            echo -e "${RED}❌ 找不到 $required${NC}" >&2
            exit 1
        fi
    done

    echo -e "${GREEN}✅ 所有必要檔案檢查通過${NC}"
}

# 檢查所選模型需要的 API 金鑰（只檢查該模型那一家，不顯示金鑰內容）
check_api_key() {
    echo -e "${BLUE}🔑 檢查 API 金鑰...${NC}"

    if ! python cli_transcribe.py check-key "$MODEL"; then
        echo -e "${YELLOW}💡 請在 .env 檔案或環境變數中設定上述金鑰${NC}" >&2
        if [ "$PROVIDER" = "gemini" ]; then
            echo -e "${YELLOW}💡 取得方式: https://aistudio.google.com/app/apikey${NC}" >&2
        fi
        exit 1
    fi

    echo -e "${GREEN}✅ API 金鑰已設定${NC}"
}

# 檢查虛擬環境
check_virtual_env() {
    echo -e "${BLUE}🐍 檢查 Python 環境...${NC}"
    
    # 檢查是否在虛擬環境中
    if [ "$VIRTUAL_ENV" != "" ]; then
        echo -e "${GREEN}✅ 虛擬環境已啟動: $VIRTUAL_ENV${NC}"
    else
        echo -e "${YELLOW}⚠️  未偵測到虛擬環境${NC}"
        
        # 檢查是否有虛擬環境資料夾（venv_app 是主要的應用程式環境）
        VENV_DIR=""
        if [ -d "venv_app" ]; then
            VENV_DIR="venv_app"
        elif [ -d "venv" ]; then
            VENV_DIR="venv"
        fi
        if [ -n "$VENV_DIR" ]; then
            echo -e "${BLUE}🔧 嘗試啟動虛擬環境 ($VENV_DIR)...${NC}"
            source "$VENV_DIR/bin/activate"
if [ "$?" -eq 0 ]; then
                echo -e "${GREEN}✅ 虛擬環境啟動成功${NC}"
            else
                echo -e "${RED}❌ 虛擬環境啟動失敗${NC}"
            fi
        else
            echo -e "${YELLOW}💡 建議使用虛擬環境運行程式${NC}"
        fi
    fi
}

# 檢查依賴項目（只檢查所選模型那一家的 SDK）
check_dependencies() {
    echo -e "${BLUE}📦 檢查依賴項目...${NC}"

    if [ "$PROVIDER" = "gemini" ]; then
        SDK_MODULE="google.genai"
        SDK_PACKAGE="google-genai"
    else
        SDK_MODULE="openai"
        SDK_PACKAGE="openai"
    fi

    echo -n "  - $SDK_MODULE: "
    if python -c "import $SDK_MODULE" 2>/dev/null; then
        echo -e "${GREEN}✅${NC}"
        echo -e "${GREEN}✅ 所有依賴項目已就緒${NC}"
        return 0
    fi
    echo -e "${RED}❌${NC}"

    echo -e "${YELLOW}⚠️  缺少必要的依賴項目: $SDK_PACKAGE${NC}"
    if [ ! -f "requirements.txt" ]; then
        echo -e "${RED}❌ 找不到 requirements.txt，請手動安裝: pip install $SDK_PACKAGE${NC}" >&2
        exit 1
    fi
    echo -e "${BLUE}🔧 正在安裝依賴項目...${NC}"
    if pip install -r requirements.txt; then
        echo -e "${GREEN}✅ 依賴項目安裝成功${NC}"
    else
        echo -e "${RED}❌ 依賴項目安裝失敗${NC}" >&2
        exit 1
    fi
}

# 顯示使用說明
show_usage() {
    echo -e "${BLUE}📖 使用方法:${NC}"
    echo "  ./audio_auto.sh [資料夾路徑] [模型] [輸出格式] [--combined]"
    echo ""
    echo -e "${BLUE}🤖 支援的轉錄模型:${NC}"
    echo "  $OPENAI_MODEL (預設，文字準確度最好；不支援 srt)"
    echo "  $GEMINI_MODEL (真實詞級時間戳；srt 請用這個)"
    echo "  舊模型名稱會自動對應到現行模型"
echo ""
    echo -e "${BLUE}📝 支援的輸出格式:${NC}"
    echo "  text (純文字 .txt)"
    echo "  markdown (Markdown .md)"
    echo "  srt (字幕檔 .srt)"
    echo ""
    echo -e "${BLUE}🎵 支援的音訊格式:${NC}"
    echo "  mp3, wav, m4a, aac, flac, ogg, wma"
    echo ""
    echo -e "${BLUE}💡 功能特色:${NC}"
    echo "  - 自動搜索多層目錄中的所有音訊檔案"
    echo "  - 依模型自動使用 OpenAI 或 Gemini"
echo "  - 支援多種輸出格式選擇"
    echo "  - 轉錄結果保存在與原檔案相同目錄"
    echo "  - 支援合併輸出模式 (--combined)"
    echo ""
    echo -e "${BLUE}🔄 合併輸出模式:${NC}"
    echo "  --combined: 將所有轉錄結果合併為單一檔案"
    echo "  - SRT 格式: 時間軸與編號接續成一份標準 SRT（不含檔名標題）"
    echo "  - 其他格式: 添加檔案標題分隔"
    echo ""
}

# 取得資料夾路徑和模型
get_folder_path() {
    if [ "$1" != "" ]; then
        FOLDER_PATH="$1"
    else
        echo -e "${BLUE}📁 請輸入要處理的資料夾路徑:${NC}"
        read -p "> " FOLDER_PATH
    fi
    
    # 移除引號
    FOLDER_PATH=$(echo "$FOLDER_PATH" | sed 's/^["'\'']\|["'\'']$//g')
    
    # 檢查路徑是否存在
    if [ ! -d "$FOLDER_PATH" ]; then
        echo -e "${RED}❌ 資料夾不存在: $FOLDER_PATH${NC}"
        exit 1
    fi
    
    echo -e "${GREEN}✅ 資料夾路徑: $FOLDER_PATH${NC}"
}

# 取得轉錄模型
get_transcribe_model() {
    if [ "$1" != "" ]; then
        # 接受現行模型與舊名稱；舊名稱會升級成現行模型
        if ! MODEL=$(python cli_transcribe.py resolve "$1"); then
            echo -e "${RED}❌ 無效的模型名稱: $1${NC}" >&2
            echo -e "${YELLOW}💡 可用模型: $OPENAI_MODEL, $GEMINI_MODEL${NC}" >&2
            exit 1
        fi
        if [ "$MODEL" != "$1" ]; then
            echo -e "${YELLOW}ℹ️  模型 $1 已改用 $MODEL${NC}"
        fi
    else
        echo -e "${BLUE}🤖 選擇轉錄模型:${NC}"
        echo "  1) $OPENAI_MODEL (預設，文字準確度最好)"
        echo "  2) $GEMINI_MODEL (真實詞級時間戳，可輸出 srt)"
        read -p "請選擇 (1-2，預設為1): " choice

        case $choice in
            2)
                MODEL="$GEMINI_MODEL"
                ;;
            *)
                MODEL="$OPENAI_MODEL"
                ;;
        esac
    fi

    PROVIDER=$(python cli_transcribe.py provider "$MODEL")
    echo -e "${GREEN}✅ 使用模型: $MODEL ($PROVIDER)${NC}"
}

# 確認所選模型給得出所選格式（SRT 需要真實時間戳）
check_format_support() {
    if ! python cli_transcribe.py check-format "$MODEL" "$OUTPUT_FORMAT"; then
        echo -e "${RED}❌ 模型 $MODEL 無法輸出 $OUTPUT_FORMAT 格式${NC}" >&2
        exit 1
    fi
}

# 取得輸出格式
get_output_format() {
    if [ "$2" != "" ]; then
        OUTPUT_FORMAT="$2"
        if [ "$OUTPUT_FORMAT" != "text" ] && [ "$OUTPUT_FORMAT" != "markdown" ] && [ "$OUTPUT_FORMAT" != "srt" ]; then
            echo -e "${YELLOW}⚠️  無效的輸出格式，使用預設格式: text${NC}"
            OUTPUT_FORMAT="text"
        fi
    else
        echo -e "${BLUE}📝 選擇輸出格式:${NC}"
        echo "  1) text (純文字 .txt)"
        echo "  2) markdown (Markdown .md)"
        echo "  3) srt (字幕檔 .srt)"
        read -p "請選擇 (1-3，預設為1): " choice
        
        case $choice in
            2)
                OUTPUT_FORMAT="markdown"
                ;;
            3)
                OUTPUT_FORMAT="srt"
                ;;
            *)
                OUTPUT_FORMAT="text"
                ;;
        esac
    fi
    
    echo -e "${GREEN}✅ 輸出格式: $OUTPUT_FORMAT${NC}"
}

# 檢查是否為合併模式
check_combined_mode() {
    COMBINED_MODE="false"
    for arg in "$@"; do
        if [ "$arg" = "--combined" ]; then
            COMBINED_MODE="true"
            echo -e "${GREEN}✅ 合併輸出模式: 已啟用${NC}"
            break
        fi
    done
    
    if [ "$COMBINED_MODE" = "false" ]; then
        echo -e "${BLUE}📝 合併輸出模式: 未啟用${NC}"
        echo -e "${BLUE}💡 提示: 添加 --combined 參數可將所有轉錄結果合併為單一檔案${NC}"
    fi
}

# 預覽要處理的檔案
preview_files() {
    echo -e "${BLUE}🔍 預覽要處理的檔案...${NC}"
    
    # 計算音訊檔案數量（排除 ._ 開頭的隱藏檔案，只處理純音訊格式）
    AUDIO_COUNT=$(find "$FOLDER_PATH" -type f \( -name "*.mp3" -o -name "*.wav" -o -name "*.m4a" -o -name "*.aac" -o -name "*.flac" -o -name "*.ogg" -o -name "*.wma" \) ! -name "._*" | wc -l)
    
    # 計算文字檔案數量
    TEXT_COUNT=$(find "$FOLDER_PATH" -type f \( -name "*.txt" -o -name "*.md" -o -name "*.rtf" -o -name "*.doc" -o -name "*.docx" -o -name "*.pdf" -o -name "*.html" -o -name "*.htm" -o -name "*.xml" -o -name "*.json" -o -name "*.csv" \) | wc -l)
    
    echo -e "${GREEN}📊 找到 $AUDIO_COUNT 個音訊檔案和 $TEXT_COUNT 個文字檔案${NC}"
    
    if [ "$AUDIO_COUNT" -eq 0 ]; then
        echo -e "${RED}❌ 未找到任何音訊檔案${NC}"
        exit 1
    fi
    
    # 顯示前 5 個音訊檔案（排除 ._ 開頭的隱藏檔案，只處理純音訊格式）
    echo -e "${BLUE}🎵 音訊檔案範例:${NC}"
    find "$FOLDER_PATH" -type f \( -name "*.mp3" -o -name "*.wav" -o -name "*.m4a" -o -name "*.aac" -o -name "*.flac" -o -name "*.ogg" -o -name "*.wma" \) ! -name "._*" | head -5 | while IFS= read -r file; do
        echo "  - $(basename "$file")"
    done
    
    if [ "$AUDIO_COUNT" -gt 5 ]; then
        echo "  ... 還有 $((AUDIO_COUNT - 5)) 個檔案"
    fi
}

# 確認執行
confirm_execution() {
    echo ""
    echo -e "${YELLOW}❓ 確定要開始處理嗎? (y/N)${NC}"
    read -p "> " CONFIRM
    
    if [ "$CONFIRM" != "y" ] && [ "$CONFIRM" != "Y" ]; then
        echo -e "${YELLOW}⏹️  使用者取消操作${NC}"
        exit 0
    fi
}

# 執行處理
run_processing() {
    echo -e "${BLUE}🚀 開始批次處理...${NC}"
    echo ""
    
    # 記錄開始時間
    START_TIME=$(date +%s)
    
    # 找到所有音訊檔案
    echo -e "${BLUE}🔍 搜索音訊檔案...${NC}"
    
    # 依檔名排序（find 的順序不固定，合併輸出的先後必須可預期）
    # 使用 while 迴圈正確處理包含空格的檔案名稱（排除 ._ 開頭的隱藏檔案，只處理純音訊格式）
    AUDIO_FILES=()
    while IFS= read -r -d '' file; do
        AUDIO_FILES+=("$file")
    done < <(find "$FOLDER_PATH" -type f \( -name "*.mp3" -o -name "*.wav" -o -name "*.m4a" -o -name "*.aac" -o -name "*.flac" -o -name "*.ogg" -o -name "*.wma" \) ! -name "._*" -print0 | LC_ALL=C sort -z)
    
    TOTAL_FILES=${#AUDIO_FILES[@]}
    
    if [ $TOTAL_FILES -eq 0 ]; then
        echo -e "${RED}❌ 未找到任何音訊檔案${NC}"
        return 1
    fi
    
    echo -e "${GREEN}✅ 找到 $TOTAL_FILES 個音訊檔案${NC}"
    
    # 設定輸出副檔名
    case $OUTPUT_FORMAT in
        "markdown")
            OUTPUT_EXT=".md"
            ;;
        "srt")
            OUTPUT_EXT=".srt"
            ;;
        *)
            OUTPUT_EXT=".txt"
            ;;
    esac
    
    if [ "$COMBINED_MODE" = "true" ]; then
        run_combined_processing
    else
        run_individual_processing
    fi
}

# 個別檔案處理
run_individual_processing() {
    # 處理每個檔案
    SUCCESS_COUNT=0
    FAILED_COUNT=0
    
    for i in "${!AUDIO_FILES[@]}"; do
        AUDIO_FILE="${AUDIO_FILES[$i]}"
        FILE_NUM=$((i + 1))
        
        echo -e "${BLUE}📁 處理檔案 $FILE_NUM/$TOTAL_FILES: $(basename "$AUDIO_FILE")${NC}"
        
        # 生成輸出檔案路徑
        DIR_PATH=$(dirname "$AUDIO_FILE")
        BASE_NAME=$(basename "$AUDIO_FILE" | sed 's/\.[^.]*$//')
        OUTPUT_FILE="$DIR_PATH/$BASE_NAME$OUTPUT_EXT"
        
        # 執行轉錄：結果由 --output 寫入檔案（失敗時不會留下檔案），
        # 進度與錯誤訊息走 stderr 直接顯示，不會混進輸出檔
        if python gpt4o_transcribe.py "$AUDIO_FILE" --model "$MODEL" --format "$OUTPUT_FORMAT" --output "$OUTPUT_FILE"; then
            echo -e "${GREEN}✅ 成功: $OUTPUT_FILE${NC}"
            SUCCESS_COUNT=$((SUCCESS_COUNT + 1))
        else
            echo -e "${RED}❌ 失敗: $(basename "$AUDIO_FILE")${NC}" >&2
            FAILED_COUNT=$((FAILED_COUNT + 1))
        fi

        # 顯示進度
        PROGRESS=$((FILE_NUM * 100 / TOTAL_FILES))
        echo -e "${BLUE}📊 進度: $PROGRESS% ($FILE_NUM/$TOTAL_FILES)${NC}"
        echo ""
        
        # 避免 API 限制，加入延遲
        if [ $FILE_NUM -lt $TOTAL_FILES ]; then
            sleep 2
        fi
    done
    
    show_final_results
}

# 合併處理
run_combined_processing() {
    echo -e "${BLUE}🔄 合併模式: 正在處理所有檔案...${NC}"
    
    # 每次執行獨立寫入，完成後再發布到目標目錄。
    TEMP_DIR=$(mktemp -d "$FOLDER_PATH/.speech2text.XXXXXXXX")
    trap 'rm -rf -- "$TEMP_DIR"' EXIT
    COMBINED_OUTPUT="$TEMP_DIR/combined$OUTPUT_EXT"

    # 處理每個檔案
    SUCCESS_COUNT=0
    FAILED_COUNT=0
    CURRENT_TIMESTAMP=0   # 目前累計的時間偏移（毫秒）
    SRT_INDEX=1           # 下一則字幕的序號

    # 重新產生合併檔，不沿用上一次執行留下的內容
    : > "$COMBINED_OUTPUT"

    # 初始化合併檔案
    if [ "$OUTPUT_FORMAT" = "markdown" ]; then
        echo "# 合併轉錄結果" > "$COMBINED_OUTPUT"
        echo "" >> "$COMBINED_OUTPUT"
        echo "生成時間: $(date)" >> "$COMBINED_OUTPUT"
        echo "" >> "$COMBINED_OUTPUT"
    elif [ "$OUTPUT_FORMAT" = "text" ]; then
        echo "合併轉錄結果" > "$COMBINED_OUTPUT"
        echo "===============" >> "$COMBINED_OUTPUT"
        echo "" >> "$COMBINED_OUTPUT"
        echo "生成時間: $(date)" >> "$COMBINED_OUTPUT"
        echo "" >> "$COMBINED_OUTPUT"
    fi
    
    for i in "${!AUDIO_FILES[@]}"; do
        AUDIO_FILE="${AUDIO_FILES[$i]}"
        FILE_NUM=$((i + 1))
        
        echo -e "${BLUE}📁 處理檔案 $FILE_NUM/$TOTAL_FILES: $(basename "$AUDIO_FILE")${NC}"
        
        # 生成暫存檔案路徑
        TEMP_FILE="$TEMP_DIR/temp_$i$OUTPUT_EXT"
        
        # 執行轉錄
        rm -f "$TEMP_FILE"
        if python gpt4o_transcribe.py "$AUDIO_FILE" --model "$MODEL" --format "$OUTPUT_FORMAT" --output "$TEMP_FILE"; then
            echo -e "${GREEN}✅ 成功: $(basename "$AUDIO_FILE")${NC}"
            SUCCESS_COUNT=$((SUCCESS_COUNT + 1))
            
            # 添加到合併檔案
            if [ "$OUTPUT_FORMAT" = "srt" ]; then
                add_srt_to_combined "$TEMP_FILE" "$AUDIO_FILE"
            else
                add_text_to_combined "$TEMP_FILE" "$AUDIO_FILE"
            fi
        else
            echo -e "${RED}❌ 失敗: $(basename "$AUDIO_FILE")${NC}" >&2
            FAILED_COUNT=$((FAILED_COUNT + 1))
            # SRT：失敗的檔案沒有字幕，但後面檔案的時間軸仍要往後推
            if [ "$OUTPUT_FORMAT" = "srt" ]; then
                advance_srt_offset "$AUDIO_FILE" ""
            fi
        fi

        # 顯示進度
        PROGRESS=$((FILE_NUM * 100 / TOTAL_FILES))
        echo -e "${BLUE}📊 進度: $PROGRESS% ($FILE_NUM/$TOTAL_FILES)${NC}"
        echo ""

        # 避免 API 限制，加入延遲
        if [ $FILE_NUM -lt $TOTAL_FILES ]; then
            sleep 2
        fi
    done

    if [ "$SUCCESS_COUNT" -gt 0 ]; then
        local target="$FOLDER_PATH/combined_transcription$OUTPUT_EXT"
        if [ "$FAILED_COUNT" -gt 0 ]; then
            target="$FOLDER_PATH/combined_transcription.partial$OUTPUT_EXT"
        fi
        mv -- "$COMBINED_OUTPUT" "$target"
        COMBINED_OUTPUT="$target"
        echo -e "${GREEN}📄 合併檔案: $COMBINED_OUTPUT${NC}"
    fi
    show_final_results
}

# 把時間偏移往後推一個音訊檔的長度
# $1: 音訊檔  $2: 該檔的 SRT（取不到音訊長度時用最後一則字幕的結束時間）
advance_srt_offset() {
    local AUDIO_FILE="$1"
    local SRT_FILE="$2"
    local DURATION_MS=""

    DURATION_MS=$(python cli_transcribe.py duration-ms "$AUDIO_FILE" 2>/dev/null) || DURATION_MS=""
    if [ -z "$DURATION_MS" ] && [ -n "$SRT_FILE" ] && [ -f "$SRT_FILE" ]; then
        DURATION_MS=$(python cli_transcribe.py srt-end-ms < "$SRT_FILE" 2>/dev/null) || DURATION_MS=""
    fi
    if [ -z "$DURATION_MS" ]; then
        echo -e "${YELLOW}⚠️  無法取得 $(basename "$AUDIO_FILE") 的長度，後續字幕時間軸可能不準${NC}" >&2
        DURATION_MS=0
    fi
    CURRENT_TIMESTAMP=$((CURRENT_TIMESTAMP + DURATION_MS))
}

# 添加 SRT 內容到合併檔案
add_srt_to_combined() {
    local TEMP_FILE="$1"
    local AUDIO_FILE="$2"
    local CUE_COUNT=0

    if [ -f "$TEMP_FILE" ] && [ -s "$TEMP_FILE" ]; then
        # 合併的 SRT 必須是標準格式：從第 1 則開始，只有「編號＋時間＋字幕」，
        # 不加檔名註解、檔頭或任何說明文字。字幕之間以一個空行分隔
        if [ -s "$COMBINED_OUTPUT" ]; then
            echo "" >> "$COMBINED_OUTPUT"
        fi

        # 平移時間軸並接續編號
        python cli_transcribe.py shift-srt --offset-ms "$CURRENT_TIMESTAMP" --start-index "$SRT_INDEX" < "$TEMP_FILE" >> "$COMBINED_OUTPUT"

        CUE_COUNT=$(grep -c -- '-->' "$TEMP_FILE" || true)
        SRT_INDEX=$((SRT_INDEX + CUE_COUNT))
    fi

    advance_srt_offset "$AUDIO_FILE" "$TEMP_FILE"
}

# 添加文字內容到合併檔案
add_text_to_combined() {
    local TEMP_FILE="$1"
    local AUDIO_FILE="$2"
    
    if [ -f "$TEMP_FILE" ] && [ -s "$TEMP_FILE" ]; then
        # 添加檔案分隔符
        if [ "$OUTPUT_FORMAT" = "markdown" ]; then
            echo "" >> "$COMBINED_OUTPUT"
            echo "## $(basename "$AUDIO_FILE")" >> "$COMBINED_OUTPUT"
            echo "" >> "$COMBINED_OUTPUT"
        else
            echo "" >> "$COMBINED_OUTPUT"
            echo "檔案: $(basename "$AUDIO_FILE")" >> "$COMBINED_OUTPUT"
            echo "=================" >> "$COMBINED_OUTPUT"
            echo "" >> "$COMBINED_OUTPUT"
        fi
        
        # 添加內容
        cat "$TEMP_FILE" >> "$COMBINED_OUTPUT"
        echo "" >> "$COMBINED_OUTPUT"
    fi
}

# 顯示最終結果
show_final_results() {
    RESULT=0
    if [ $FAILED_COUNT -gt 0 ]; then
        RESULT=1
    fi
    FINAL_RESULT=$RESULT

    # 記錄結束時間
    END_TIME=$(date +%s)
    DURATION=$((END_TIME - START_TIME))
    
    echo ""
    if [ $RESULT -eq 0 ]; then
        echo -e "${GREEN}✅ 批次處理完成！${NC}"
        echo -e "${BLUE}⏱️  總耗時: ${DURATION} 秒${NC}"
        echo -e "${GREEN}📊 成功處理: $SUCCESS_COUNT 個檔案${NC}"
        echo -e "${BLUE}📁 輸出格式: $OUTPUT_FORMAT${NC}"
        if [ "$COMBINED_MODE" = "true" ]; then
            echo -e "${BLUE}📂 輸出位置: 合併檔案在 $FOLDER_PATH${NC}"
        else
            echo -e "${BLUE}📂 輸出位置: 與原音訊檔案相同目錄${NC}"
        fi
    else
        echo -e "${YELLOW}⚠️  批次處理完成，但有部分失敗${NC}"
        echo -e "${BLUE}⏱️  總耗時: ${DURATION} 秒${NC}"
        echo -e "${GREEN}📊 成功處理: $SUCCESS_COUNT 個檔案${NC}"
        echo -e "${RED}📊 處理失敗: $FAILED_COUNT 個檔案${NC}" >&2
        echo -e "${BLUE}💡 建議檢查上方的錯誤訊息、API 配額或網路連接${NC}"
    fi
}

# 主程式
main() {
    # 檢查參數
    if [ "$1" = "-h" ] || [ "$1" = "--help" ]; then
        load_model_names
        show_usage
        exit 0
    fi

    # 位置參數（資料夾、模型、格式）與 --combined 可以任意順序
    POSITIONAL=()
    for arg in "$@"; do
        case "$arg" in
            --combined) ;;
            *) POSITIONAL+=("$arg") ;;
        esac
    done

    # 執行檢查
    check_requirements
    check_virtual_env
    load_model_names

    echo ""

    # 取得資料夾路徑、模型和輸出格式
    get_folder_path "${POSITIONAL[0]:-}"
    get_transcribe_model "${POSITIONAL[1]:-}"
    get_output_format "${POSITIONAL[1]:-}" "${POSITIONAL[2]:-}"
    check_combined_mode "$@"

    # 依所選模型檢查格式、金鑰與 SDK
    check_format_support
    check_api_key
    check_dependencies

    # 預覽檔案
    preview_files

    # 確認執行
    confirm_execution

    # 開始處理
    run_processing

    # 有任何檔案失敗時以非 0 結束
    exit "$FINAL_RESULT"
}

# 錯誤處理
set -e
trap 'echo -e "${RED}❌ 腳本執行中發生錯誤${NC}"; exit 1' ERR

# 執行主程式
main "$@"