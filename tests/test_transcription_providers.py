"""transcription.transcribe_file 的離線回歸測試。

不需要 API 金鑰、不連外網。供應商測試把「真的 SDK」指到本機的假伺服器，
所以驗的是實際送出去的 HTTP 請求（路徑、multipart 欄位、JSON 設定）與
SDK 對回應的解析，而不是我們自己對 SDK 的想像。

    python -m pytest tests/test_transcription_providers.py -q
"""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import model_config  # noqa: E402
import transcription  # noqa: E402
from transcription import (  # noqa: E402
    TranscriptionError,
    UnsupportedOutputFormatError,
    transcribe_file,
)

OPENAI_KEY = "sk-test-openai"
GOOGLE_KEY = "AIza-test-google"


# ==========================================================================
# 本機假伺服器
# ==========================================================================
class FakeProvider:
    """同時扮演 OpenAI 與 Gemini 的端點，記錄每個請求。"""

    def __init__(self):
        self.requests = []
        self.openai_replies = []  # [(status, dict)]，用完後回預設
        self.generate_reply = (200, gemini_body([part("hello world")]))
        self.file_states = ["ACTIVE"]  # 依序回給 files.get，最後一個重複
        self.upload_state = "PROCESSING"
        self.upload_status = 200
        self.deleted = []

        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 測試輸出保持乾淨
                pass

            def _send(self, status, payload, headers=None):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                record = SimpleNamespace(
                    method=self.command,
                    path=self.path.split("?")[0],
                    headers={k.lower(): v for k, v in self.headers.items()},
                    body=body,
                )
                provider.requests.append(record)
                path, method = record.path, record.method
                base = f"http://127.0.0.1:{self.server.server_port}"

                if path == "/v1/audio/transcriptions":
                    status, payload = (
                        provider.openai_replies.pop(0)
                        if provider.openai_replies
                        else (200, {"text": "hello world"})
                    )
                    return self._send(status, payload)

                if path == "/upload/v1beta/files" and method == "POST":
                    if provider.upload_status != 200:
                        return self._send(
                            provider.upload_status,
                            google_error(provider.upload_status, "upload refused"),
                        )
                    return self._send(
                        200, {},
                        {"X-Goog-Upload-URL": base + "/upload-session/1",
                         "X-Goog-Upload-Status": "active"},
                    )
                if path == "/upload-session/1":
                    return self._send(
                        200,
                        {"file": file_resource(provider.upload_state)},
                        {"X-Goog-Upload-Status": "final"},
                    )
                if path == "/v1beta/files/abc123" and method == "GET":
                    state = (
                        provider.file_states.pop(0)
                        if len(provider.file_states) > 1
                        else provider.file_states[0]
                    )
                    return self._send(200, file_resource(state))
                if path == "/v1beta/files/abc123" and method == "DELETE":
                    provider.deleted.append(path)
                    return self._send(200, {})
                if path.endswith(":generateContent"):
                    return self._send(*provider.generate_reply)
                return self._send(404, {"error": {"message": f"unexpected {path}"}})

            do_GET = do_POST = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def find(self, suffix, method=None):
        return [
            r for r in self.requests
            if r.path.endswith(suffix) and (method is None or r.method == method)
        ]


def file_resource(state):
    resource = {
        "name": "files/abc123",
        "uri": "https://generativelanguage.googleapis.com/v1beta/files/abc123",
        "mimeType": "audio/mp3",
        "state": state,
    }
    if state == "FAILED":
        resource["error"] = {"code": 3, "message": "unsupported codec"}
    return resource


def google_error(code, message, status="INVALID_ARGUMENT"):
    return {"error": {"code": code, "message": message, "status": status}}


def word(text, start, end):
    return {"word": text, "startOffset": start, "endOffset": end}


def part(text, words=None):
    transcription_obj = {"text": text, "languageCode": "en"}
    if words is not None:
        transcription_obj["words"] = words
    # 文件：每個 Part 同時帶 text 與 audioTranscription.text
    return {"text": text, "audioTranscription": transcription_obj}


def gemini_body(parts, finish="STOP"):
    return {
        "candidates": [
            {"content": {"parts": parts, "role": "model"}, "finishReason": finish}
        ]
    }


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    # 兩家 SDK 自己就會讀這兩個環境變數，不需要在 adapter 裡開後門
    monkeypatch.setenv("OPENAI_BASE_URL", fake.url + "/v1")
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", fake.url)
    monkeypatch.setattr(transcription, "OPENAI_MAX_RETRIES", 0)
    monkeypatch.setattr(transcription, "GEMINI_RETRY_ATTEMPTS", 1)
    monkeypatch.setattr(transcription, "GEMINI_FILE_POLL_SECONDS", 0.01)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    yield fake
    fake.close()


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "會議 錄音.mp3"  # 非 ASCII 檔名也要能送
    path.write_bytes(b"ID3-not-really-audio" * 10)
    return path


@pytest.fixture
def no_keys(monkeypatch):
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


# ==========================================================================
# model_config
# ==========================================================================
def test_model_ids_and_aliases():
    assert model_config.OPENAI_TRANSCRIBE == "gpt-transcribe"
    assert model_config.GEMINI_TRANSCRIBE == "gemini-transcribe-1"
    assert model_config.TIMESTAMP_TRANSCRIBE == "gemini-transcribe-1"
    upgrade = model_config.upgrade_legacy_model
    assert upgrade("gemini-3.5-transcribe") == "gemini-transcribe-1"
    assert upgrade("gpt-4o-transcribe") == "gpt-transcribe"
    assert upgrade("gpt-4o-mini-transcribe") == "gpt-transcribe"
    assert upgrade("whisper-1") == "gemini-transcribe-1"
    assert upgrade("gemini-3.5-transcribe", allow_legacy=True) == "gemini-3.5-transcribe"
    for name in model_config.TRANSCRIBE_MODELS:
        assert name in model_config.TRANSCRIBE_PRICING_PER_MINUTE


def test_transcription_provider():
    provider_of = model_config.transcription_provider
    assert provider_of("gpt-transcribe") == "openai"
    assert provider_of("gemini-transcribe-1") == "gemini"
    assert provider_of("models/gemini-transcribe-1") == "gemini"
    assert provider_of("gemini-3.5-transcribe") == "gemini"
    assert provider_of("gpt-4o-transcribe") == "openai"
    # 文字模型不是轉錄模型
    assert provider_of(model_config.OPENAI_REFINE) is None
    assert provider_of(model_config.GEMINI_REFINE) is None
    assert provider_of(None) is None


# ==========================================================================
# 參數檢查（不碰網路）
# ==========================================================================
def test_openai_srt_is_a_clear_error_before_anything_else(no_keys):
    # 檔案不存在、沒金鑰都不該蓋過這個訊息
    with pytest.raises(UnsupportedOutputFormatError) as info:
        transcribe_file("/nope.mp3", model="gpt-transcribe", output_format="srt")
    assert "gemini-transcribe-1" in str(info.value)
    assert info.value.provider == "openai"
    assert isinstance(info.value, TranscriptionError)
    assert isinstance(info.value, RuntimeError)


def test_legacy_openai_alias_also_refuses_srt(no_keys):
    with pytest.raises(UnsupportedOutputFormatError):
        transcribe_file("/nope.mp3", model="gpt-4o-transcribe", output_format="srt")


@pytest.mark.parametrize("fmt", ["vtt", "markdown", "json"])
def test_unknown_output_format(fmt, audio):
    with pytest.raises(UnsupportedOutputFormatError):
        transcribe_file(audio, model="gpt-transcribe", output_format=fmt, api_key=OPENAI_KEY)


@pytest.mark.parametrize("model", ["gpt-5.6-terra", "gemini-3.7-flash", "", None, "nonsense"])
def test_non_transcription_model_rejected(model, audio):
    with pytest.raises(TranscriptionError):
        transcribe_file(audio, model=model, api_key=OPENAI_KEY)


def test_missing_and_empty_file(tmp_path):
    with pytest.raises(TranscriptionError, match="找不到"):
        transcribe_file(tmp_path / "missing.mp3", model="gpt-transcribe", api_key=OPENAI_KEY)
    empty = tmp_path / "empty.mp3"
    empty.write_bytes(b"")
    with pytest.raises(TranscriptionError, match="空的"):
        transcribe_file(empty, model="gpt-transcribe", api_key=OPENAI_KEY)


def test_missing_key_names_the_right_env_var(audio, no_keys):
    with pytest.raises(TranscriptionError, match="OPENAI_API_KEY"):
        transcribe_file(audio, model="gpt-transcribe")
    with pytest.raises(TranscriptionError, match="GOOGLE_API_KEY"):
        transcribe_file(audio, model="gemini-transcribe-1")


def test_other_providers_key_is_rejected(audio, no_keys):
    with pytest.raises(TranscriptionError, match="OpenAI 金鑰"):
        transcribe_file(audio, model="gpt-transcribe", api_key=GOOGLE_KEY)
    with pytest.raises(TranscriptionError, match="Google 金鑰"):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=OPENAI_KEY)


def test_keyword_normalisation():
    norm = transcription._normalize_keywords
    assert norm(None) == []
    assert norm("") == []
    assert norm("GLP-1, SGLT2\n胰島素，GLP-1") == ["GLP-1", "SGLT2", "胰島素"]
    assert norm([" a ", "", None, "a", "b"]) == ["a", "b"]


@pytest.mark.parametrize("bad", ["<b>", "x > y", "line\nbreak"])
def test_openai_keyword_characters_are_an_openai_only_limit(provider, gemini, audio, bad):
    with pytest.raises(TranscriptionError, match="關鍵詞") as info:
        transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY, keywords=[bad])
    assert info.value.provider == "openai"
    assert provider.find("/v1/audio/transcriptions") == []
    # Gemini 沒有這條限制，原樣送出
    transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY, keywords=[bad])
    _, payload = _generate_request(gemini)
    assert payload["generationConfig"]["audioTranscriptionConfig"]["customVocabulary"] == [bad]


def test_openai_accepts_more_than_gemini_vocabulary_limit(provider, audio):
    pytest.importorskip("openai")
    terms = [f"term{i}" for i in range(transcription.GEMINI_MAX_VOCABULARY + 1)]
    transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY, keywords=terms)
    assert provider.find("/v1/audio/transcriptions")[0].body.count(b'name="keywords[]"') == len(terms)


def test_clients_are_closed_after_each_call(provider, gemini, audio, monkeypatch):
    closed = []
    real_openai, real_gemini = transcription._openai_client, transcription._gemini_client

    def track(client):
        original = client.close
        client.close = lambda: (closed.append(type(client).__name__), original())[1]
        return client

    monkeypatch.setattr(transcription, "_openai_client", lambda key: track(real_openai(key)))

    def gemini_client(key):
        client, types = real_gemini(key)
        return track(client), types

    monkeypatch.setattr(transcription, "_gemini_client", gemini_client)

    transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)
    transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    provider.openai_replies.append((401, {"error": {"message": "bad key"}}))
    with pytest.raises(TranscriptionError):
        transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)
    gemini.generate_reply = (500, google_error(500, "boom", "INTERNAL"))
    with pytest.raises(TranscriptionError):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    # 成功與失敗各一次，兩家都要關（genai 的 close 可能被 SDK 自己再呼叫一次）
    assert closed.count("OpenAI") == 2
    assert closed.count("Client") >= 2


def test_language_normalisation():
    norm = transcription._normalize_language
    assert norm(None) is None
    assert norm("") is None
    assert norm("auto") is None
    assert norm("zh") == "zh"
    assert norm("zh_TW") == "zh-TW"
    assert norm("cmn") == "cmn"
    with pytest.raises(TranscriptionError):
        norm("中文")


# ==========================================================================
# 文字拼接與 SRT
# ==========================================================================
def test_join_pieces_cjk_and_latin():
    join = transcription._join_pieces
    assert join(["hello", "world"]) == "hello world"
    assert join(["今天", "天氣", "很好。"]) == "今天天氣很好。"
    assert join(["使用", "GLP-1", "治療"]) == "使用GLP-1治療"
    assert join(["Hello", ",", " world", "!"]) == "Hello, world!"
    assert join(["", "  ", "a"]) == "a"


def test_parse_offset():
    parse = transcription._parse_offset
    assert parse("0.100s") == pytest.approx(0.1)
    assert parse("3723.5s") == pytest.approx(3723.5)
    assert parse("12") == 12.0
    assert parse(1.5) == 1.5
    assert parse(None) is None
    assert parse("1:02") is None


def test_srt_time_format():
    fmt = transcription._format_srt_time
    assert fmt(0) == "00:00:00,000"
    assert fmt(0.1) == "00:00:00,100"
    assert fmt(3723.456) == "01:02:03,456"
    assert fmt(59.9996) == "00:01:00,000"  # 進位不能出現 ,1000
    assert fmt(8 * 3600) == "08:00:00,000"


def _segment(words, text=""):
    return {"text": text, "start": None, "end": None, "words": words}


def test_srt_uses_real_word_times_and_splits_on_gap_and_sentence():
    srt = transcription._segments_to_srt(
        [_segment([
            ("Hello", 0.1, 0.4), ("world.", 0.5, 0.9),
            ("Next", 1.0, 1.2), ("bit", 1.3, 1.5),
            ("later", 5.0, 5.4),  # 與前一個詞相隔 > 0.8 秒
        ])],
        "gemini-transcribe-1",
    )
    assert srt == (
        "1\n00:00:00,100 --> 00:00:00,900\nHello world.\n\n"
        "2\n00:00:01,000 --> 00:00:01,500\nNext bit\n\n"
        "3\n00:00:05,000 --> 00:00:05,400\nlater\n"
    )


def test_srt_splits_long_runs_by_duration_and_width():
    words = [(f"w{i}", float(i), i + 0.9) for i in range(14)]
    cues = transcription._words_to_cues(words)
    assert len(cues) > 1
    for start, end, text in cues:
        assert end - start <= transcription.SRT_MAX_CUE_SECONDS
        assert transcription._display_width(text) <= transcription.SRT_MAX_CUE_WIDTH
    assert " ".join(c[2] for c in cues) == " ".join(w[0] for w in words)

    cjk = [(ch, i * 0.1, i * 0.1 + 0.1) for i, ch in enumerate("字" * 50)]
    for _, _, text in transcription._words_to_cues(cjk):
        assert len(text) <= transcription.SRT_MAX_CUE_WIDTH // 2


def test_srt_never_estimates_missing_timestamps():
    with pytest.raises(TranscriptionError, match="時間戳"):
        transcription._segments_to_srt(
            [_segment([], text="有文字但沒有時間")], "gemini-transcribe-1"
        )
    with pytest.raises(TranscriptionError, match="時間戳"):
        transcription._segments_to_srt(
            [_segment([("a", None, None)], text="a")], "gemini-transcribe-1"
        )
    with pytest.raises(TranscriptionError):
        transcription._segments_to_srt([], "gemini-transcribe-1")


def test_srt_falls_back_to_segment_level_offsets_and_fixes_zero_length():
    srt = transcription._segments_to_srt(
        [{"text": "整段", "start": 2.0, "end": 4.0, "words": []},
         _segment([("點", 5.0, 5.0)])],
        "gemini-transcribe-1",
    )
    assert "00:00:02,000 --> 00:00:04,000\n整段" in srt
    assert "00:00:05,000 --> 00:00:05,001\n點" in srt


# ==========================================================================
# OpenAI：真 SDK → 本機端點
# ==========================================================================
pytest_openai = pytest.importorskip  # 別名，讓下面的 skip 讀起來清楚


def test_openai_text_wire_format(provider, audio):
    pytest_openai("openai")
    provider.openai_replies.append(
        (200, {"text": "  你好，世界  ", "languages": [{"code": "zh"}],
               "usage": {"type": "tokens", "input_tokens": 1, "output_tokens": 1,
                         "total_tokens": 2}})
    )
    text = transcribe_file(
        audio, model="gpt-transcribe", language="ZH", api_key=OPENAI_KEY,
        keywords=["GLP-1", "胰島素"],
    )
    assert text == "你好，世界"

    (request,) = provider.find("/v1/audio/transcriptions")
    assert request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {OPENAI_KEY}"
    assert request.headers["content-type"].startswith("multipart/form-data")
    body = request.body
    assert b'name="model"\r\n\r\ngpt-transcribe' in body
    assert b'name="response_format"\r\n\r\njson' in body
    # languages[] 取代 language；兩者不可同時送
    assert b'name="languages[]"\r\n\r\nzh' in body
    assert b'name="language"' not in body
    assert b'name="keywords[]"\r\n\r\nGLP-1' in body
    assert 'name="keywords[]"\r\n\r\n胰島素'.encode() in body
    # gpt-transcribe 不支援時間戳
    assert b"timestamp_granularities" not in body
    # 檔名只留副檔名，內容原樣送出
    assert b'name="file"; filename="audio.mp3"' in body
    assert audio.read_bytes() in body


def test_openai_minimal_request_has_no_optional_fields(provider, audio):
    pytest_openai("openai")
    assert transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY) == "hello world"
    body = provider.find("/v1/audio/transcriptions")[0].body
    assert b"languages" not in body
    assert b"keywords" not in body
    assert b'name="prompt"' not in body


def test_openai_legacy_alias_and_env_key(provider, audio, monkeypatch):
    pytest_openai("openai")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
    transcribe_file(audio, model="gpt-4o-mini-transcribe")
    request = provider.find("/v1/audio/transcriptions")[0]
    assert b'name="model"\r\n\r\ngpt-transcribe' in request.body
    assert request.headers["authorization"] == "Bearer sk-from-env"


@pytest.mark.parametrize(
    "status, body, retryable, needle",
    [
        (401, {"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}},
         False, "金鑰"),
        (400, {"error": {"message": "Unsupported language code", "type": "invalid_request_error"}},
         False, "Unsupported language code"),
        (404, {"error": {"message": "The model does not exist"}}, False, "gpt-transcribe"),
        (413, {"error": {"message": "Maximum content size limit exceeded"}}, False, "25 MB"),
        (429, {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
         True, "速率"),
        (429, {"error": {"message": "You exceeded your current quota",
                         "code": "insufficient_quota"}}, False, "額度"),
        (503, {"error": {"message": "overloaded", "code": "server_is_overloaded"}},
         True, "伺服器"),
    ],
)
def test_openai_errors_are_wrapped(provider, audio, status, body, retryable, needle):
    pytest_openai("openai")
    provider.openai_replies.append((status, body))
    with pytest.raises(TranscriptionError) as info:
        transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)
    error = info.value
    assert error.provider == "openai"
    assert error.status_code == status
    assert error.retryable is retryable
    assert needle in str(error)
    assert OPENAI_KEY not in str(error)


def test_openai_connection_error_is_retryable(provider, audio, monkeypatch):
    pytest_openai("openai")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    with pytest.raises(TranscriptionError) as info:
        transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)
    assert info.value.retryable is True
    assert info.value.status_code is None


def test_openai_empty_transcript_is_an_error(provider, audio):
    pytest_openai("openai")
    provider.openai_replies.append((200, {"text": "   "}))
    with pytest.raises(TranscriptionError, match="沒有回傳任何文字"):
        transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)


def _fake_split(chunk_bytes=b"chunk"):
    calls = []

    def split(source, out_dir, seconds):
        calls.append((source, seconds))
        paths = []
        for index in range(3):
            chunk = out_dir / f"chunk_{index:05d}.mp3"
            chunk.write_bytes(chunk_bytes + str(index).encode())
            paths.append(chunk)
        return paths

    return split, calls


def test_openai_oversize_file_is_split_and_joined(provider, audio, monkeypatch):
    pytest_openai("openai")
    monkeypatch.setattr(transcription, "OPENAI_MAX_UPLOAD_BYTES", 50)  # audio 是 200 bytes
    split, calls = _fake_split()
    monkeypatch.setattr(transcription, "_split_audio", split)
    provider.openai_replies.extend(
        [(200, {"text": "第一段，"}), (200, {"text": "第二段。"}), (200, {"text": "third part"})]
    )
    text = transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY, keywords="詞")
    assert text == "第一段，第二段。third part"
    assert calls == [(audio, transcription.OPENAI_CHUNK_SECONDS)]
    requests = provider.find("/v1/audio/transcriptions")
    assert [b"chunk%d" % i in r.body for i, r in enumerate(requests)] == [True] * 3
    assert all('name="keywords[]"'.encode() in r.body for r in requests)


def test_openai_unsupported_container_goes_through_ffmpeg(provider, tmp_path, monkeypatch):
    pytest_openai("openai")
    movie = tmp_path / "talk.mkv"
    movie.write_bytes(b"matroska")
    split, calls = _fake_split()
    monkeypatch.setattr(transcription, "_split_audio", split)
    transcribe_file(movie, model="gpt-transcribe", api_key=OPENAI_KEY)
    assert len(calls) == 1
    assert b'filename="audio.mp3"' in provider.find("/v1/audio/transcriptions")[0].body


def test_openai_chunk_still_too_large(provider, audio, monkeypatch):
    pytest_openai("openai")
    monkeypatch.setattr(transcription, "OPENAI_MAX_UPLOAD_BYTES", 3)
    split, _ = _fake_split()
    monkeypatch.setattr(transcription, "_split_audio", split)
    with pytest.raises(TranscriptionError, match="25 MB"):
        transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)
    assert provider.find("/v1/audio/transcriptions") == []


def test_split_without_ffmpeg_is_a_clear_error(audio, tmp_path, monkeypatch):
    monkeypatch.setattr(transcription.shutil, "which", lambda name: None)
    with pytest.raises(TranscriptionError, match="ffmpeg"):
        transcription._split_audio(audio, tmp_path, 600)


# ==========================================================================
# Gemini：真 SDK → 本機端點
# ==========================================================================
@pytest.fixture
def gemini(provider):
    pytest.importorskip("google.genai")
    try:
        transcription._gemini_sdk()
    except TranscriptionError as exc:
        pytest.skip(str(exc))
    return provider


def _camel(value):
    """google-genai 送出的 JSON 鍵名大小寫混用（fileData 裡是 file_uri、
    audioTranscriptionConfig 裡是 word_timestamp）；proto3 JSON 兩種都收。
    統一轉成 camelCase 再比對，測的是欄位與值，不是 SDK 的命名習慣。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            head, *rest = key.split("_")
            out[head + "".join(w[:1].upper() + w[1:] for w in rest)] = _camel(item)
        return out
    if isinstance(value, list):
        return [_camel(item) for item in value]
    return value


def _generate_request(provider):
    request = provider.find(":generateContent")[-1]
    return request, _camel(json.loads(request.body))


def test_gemini_text_wire_format_and_upload_lifecycle(gemini, audio):
    gemini.file_states = ["PROCESSING", "ACTIVE"]
    gemini.generate_reply = (200, gemini_body([part("今天討論"), part("GLP-1"), part("的療效。")]))
    text = transcribe_file(
        audio, model="gemini-transcribe-1", language="zh", api_key=GOOGLE_KEY,
        keywords=["GLP-1"],
    )
    assert text == "今天討論GLP-1的療效。"

    order = [(r.method, r.path) for r in gemini.requests]
    assert order == [
        ("POST", "/upload/v1beta/files"),
        ("POST", "/upload-session/1"),
        ("GET", "/v1beta/files/abc123"),   # PROCESSING
        ("GET", "/v1beta/files/abc123"),   # ACTIVE
        ("POST", "/v1beta/models/gemini-transcribe-1:generateContent"),
        ("DELETE", "/v1beta/files/abc123"),
    ]

    start, upload = gemini.requests[0], gemini.requests[1]
    assert start.headers["x-goog-api-key"] == GOOGLE_KEY
    assert start.headers["x-goog-upload-header-content-type"] == "audio/mp3"
    assert upload.body == audio.read_bytes()
    # 檔名（含中文）不該出現在任何標頭
    for request in gemini.requests:
        for value in request.headers.values():
            value.encode("ascii")

    request, payload = _generate_request(gemini)
    assert request.headers["x-goog-api-key"] == GOOGLE_KEY
    file_data = payload["contents"][0]["parts"][0]["fileData"]
    assert file_data["fileUri"].endswith("/files/abc123")
    assert file_data["mimeType"] == "audio/mp3"
    # 只送音訊，不夾文字 prompt
    assert all("text" not in p for c in payload["contents"] for p in c["parts"])
    config = payload["generationConfig"]["audioTranscriptionConfig"]
    assert config == {
        "mode": "VERBATIM",
        "languageCodes": ["zh"],
        "customVocabulary": ["GLP-1"],
    }
    # Gemini 3.x / 轉錄模型不接受取樣參數
    for banned in ("temperature", "topP", "topK"):
        assert banned not in payload["generationConfig"]


def test_gemini_srt_requests_word_timestamps_and_uses_them(gemini, audio):
    gemini.generate_reply = (200, gemini_body([
        part("Hello world.", [word("Hello", "0.100s", "0.400s"),
                              word("world.", "0.500s", "0.900s")]),
        part("第二句", [word("第二", "3725.000s", "3725.400s"),
                       word("句", "3725.400s", "3725.650s")]),
    ]))
    srt = transcribe_file(
        audio, model="gemini-transcribe-1", output_format="srt", api_key=GOOGLE_KEY,
        keywords=["world"],
    )
    assert srt == (
        "1\n00:00:00,100 --> 00:00:00,900\nHello world.\n\n"
        "2\n01:02:05,000 --> 01:02:05,650\n第二句\n"
    )
    _, payload = _generate_request(gemini)
    config = payload["generationConfig"]["audioTranscriptionConfig"]
    # gemini-transcribe-1：自訂詞彙可與詞級時間戳並用
    assert config == {
        "mode": "VERBATIM",
        "wordTimestamp": True,
        "customVocabulary": ["world"],
    }
    assert "diarization" not in config
    assert len(gemini.deleted) == 1


def test_gemini_text_does_not_request_timestamps(gemini, audio):
    transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    _, payload = _generate_request(gemini)
    assert payload["generationConfig"]["audioTranscriptionConfig"] == {"mode": "VERBATIM"}


def test_gemini_srt_without_timestamps_in_response_is_an_error(gemini, audio):
    gemini.generate_reply = (200, gemini_body([part("沒有時間戳的文字")]))
    with pytest.raises(TranscriptionError, match="時間戳"):
        transcribe_file(audio, model="gemini-transcribe-1", output_format="srt",
                        api_key=GOOGLE_KEY)
    assert len(gemini.deleted) == 1


def test_gemini_legacy_alias_and_env_keys(gemini, audio, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-env-key")
    transcribe_file(audio, model="models/gemini-3.5-transcribe")
    request, _ = _generate_request(gemini)
    assert request.path == "/v1beta/models/gemini-transcribe-1:generateContent"
    assert request.headers["x-goog-api-key"] == "gemini-env-key"

    gemini.requests.clear()
    monkeypatch.setenv("GOOGLE_API_KEY", "google-env-key")  # 兩個都有時 GOOGLE 優先
    transcribe_file(audio, model="gemini-transcribe-1")
    assert _generate_request(gemini)[0].headers["x-goog-api-key"] == "google-env-key"


def test_gemini_wav_mime_type(gemini, tmp_path):
    wav = tmp_path / "a.WAV"
    wav.write_bytes(b"RIFF....WAVE")
    transcribe_file(wav, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    assert gemini.requests[0].headers["x-goog-upload-header-content-type"] == "audio/wav"


def test_gemini_video_container_is_extracted_first(gemini, tmp_path, monkeypatch):
    movie = tmp_path / "talk.mp4"
    movie.write_bytes(b"ftypisom")
    calls = []

    def extract(source, dest):
        calls.append(source)
        dest.write_bytes(b"extracted-mp3")

    monkeypatch.setattr(transcription, "_extract_audio", extract)
    transcribe_file(movie, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    assert calls == [movie]
    assert gemini.requests[1].body == b"extracted-mp3"
    assert gemini.requests[0].headers["x-goog-upload-header-content-type"] == "audio/mp3"


def test_gemini_file_processing_failed(gemini, audio):
    gemini.file_states = ["FAILED"]
    with pytest.raises(TranscriptionError, match="unsupported codec"):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    assert gemini.find(":generateContent") == []
    assert len(gemini.deleted) == 1  # 失敗也要清掉


def test_gemini_file_processing_timeout(gemini, audio, monkeypatch):
    gemini.file_states = ["PROCESSING"]
    monkeypatch.setattr(transcription, "GEMINI_FILE_READY_TIMEOUT", 0.05)
    with pytest.raises(TranscriptionError) as info:
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    assert info.value.retryable is True
    assert gemini.find(":generateContent") == []
    assert len(gemini.deleted) == 1


def test_gemini_upload_already_active_skips_polling(gemini, audio):
    gemini.upload_state = "ACTIVE"
    transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    assert gemini.find("/v1beta/files/abc123", "GET") == []


@pytest.mark.parametrize(
    "status, api_status, retryable",
    [
        (400, "INVALID_ARGUMENT", False),
        (403, "PERMISSION_DENIED", False),
        (404, "NOT_FOUND", False),
        (429, "RESOURCE_EXHAUSTED", True),
        (500, "INTERNAL", True),
        (503, "UNAVAILABLE", True),
    ],
)
def test_gemini_generate_errors_are_wrapped_and_file_deleted(
    gemini, audio, status, api_status, retryable
):
    gemini.generate_reply = (status, google_error(status, "provider said no", api_status))
    with pytest.raises(TranscriptionError) as info:
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    error = info.value
    assert error.provider == "gemini"
    assert error.status_code == status
    assert error.retryable is retryable
    assert "provider said no" in str(error)
    assert api_status in str(error)
    assert GOOGLE_KEY not in str(error)
    assert len(gemini.deleted) == 1


def test_gemini_upload_error_is_wrapped(gemini, audio):
    gemini.upload_status = 403
    with pytest.raises(TranscriptionError) as info:
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    assert info.value.provider == "gemini"
    assert "上傳" in str(info.value)
    assert gemini.find(":generateContent") == []


def test_gemini_truncated_output_is_an_error(gemini, audio):
    gemini.generate_reply = (200, gemini_body([part("被截斷的")], finish="MAX_TOKENS"))
    with pytest.raises(TranscriptionError, match="截斷"):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)


def test_gemini_empty_and_blocked_responses(gemini, audio):
    gemini.generate_reply = (200, gemini_body([]))
    with pytest.raises(TranscriptionError, match="沒有回傳任何文字"):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    gemini.generate_reply = (200, {"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(TranscriptionError, match="SAFETY"):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)


def test_gemini_vocabulary_limit(audio):
    terms = [f"term{i}" for i in range(transcription.GEMINI_MAX_VOCABULARY + 1)]
    with pytest.raises(TranscriptionError, match="1000"):
        transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY, keywords=terms)


def test_nothing_is_written_to_stdout(gemini, audio, capsys):
    transcribe_file(audio, model="gemini-transcribe-1", api_key=GOOGLE_KEY)
    transcribe_file(audio, model="gpt-transcribe", api_key=OPENAI_KEY)
    assert capsys.readouterr().out == ""
