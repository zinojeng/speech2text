"""CLI／批次轉錄路徑的離線測試。

不打任何網路：共用 API ``transcription.transcribe_file`` 以假模組取代，
假模組把每次呼叫記到檔案，測試檢查「送到哪個模型、用哪把金鑰、要什麼格式」。

    python -m pytest tests/test_cli_batch_transcription.py
"""

import importlib
import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import cli_transcribe  # noqa: E402
from model_config import GEMINI_TRANSCRIBE, OPENAI_TRANSCRIBE  # noqa: E402

OPENAI_KEY = "sk-test-openai"
GOOGLE_KEY = "AIza-test-google"

FAKE_TRANSCRIPTION = textwrap.dedent(
    '''
    """測試用的假 transcription 模組（契約與真的相同）。"""
    import json
    import os


    class TranscriptionError(RuntimeError):
        pass


    def transcribe_file(path, *, model, language=None, output_format="text",
                        api_key=None, keywords=None):
        log = os.environ.get("FAKE_CALL_LOG")
        if log:
            with open(log, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({
                    "path": os.path.basename(str(path)), "model": model,
                    "language": language, "output_format": output_format,
                    "api_key": api_key, "keywords": keywords,
                }, ensure_ascii=False) + "\\n")
        fail = os.environ.get("FAKE_FAIL_SUBSTR")
        if fail and fail in os.path.basename(str(path)):
            raise TranscriptionError("假的轉錄失敗: " + os.path.basename(str(path)))
        name = os.path.basename(str(path))
        if output_format == "srt":
            return (
                "1\\n00:00:00,000 --> 00:00:02,000\\n" + name + " 第一句\\n\\n"
                "2\\n00:00:08,000 --> 00:00:09,500\\n2025\\n"
            )
        return "逐字稿:" + name
    '''
)


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------
@pytest.fixture
def stub_dir(tmp_path):
    """放假 transcription 模組與假 SDK 的資料夾，供子行程的 PYTHONPATH 使用。"""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    # 子行程執行 repo 裡的腳本時，腳本所在資料夾（含真的 transcription.py）排在
    # PYTHONPATH 前面，所以不能只靠同名檔案蓋掉；用 sitecustomize 在直譯器啟動時
    # 就把假模組放進 sys.modules。
    (stubs / "_fake_transcription.py").write_text(FAKE_TRANSCRIPTION, encoding="utf-8")
    (stubs / "sitecustomize.py").write_text(
        "import sys\nimport _fake_transcription\n"
        "sys.modules['transcription'] = _fake_transcription\n",
        encoding="utf-8",
    )
    # audio_auto.sh 會檢查 SDK 是否裝了；給假的，避免測試觸發 pip install
    (stubs / "openai.py").write_text("", encoding="utf-8")
    (stubs / "google").mkdir()
    (stubs / "google" / "__init__.py").write_text("", encoding="utf-8")
    (stubs / "google" / "genai.py").write_text("", encoding="utf-8")
    # 腳本用的是 `python`；指到目前這個直譯器
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "python"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return stubs


@pytest.fixture
def call_log(tmp_path):
    return tmp_path / "calls.jsonl"


def read_calls(call_log):
    if not call_log.exists():
        return []
    return [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]


def make_env(stub_dir, call_log, *, openai=False, google=False, fail=None):
    """乾淨的子行程環境：只放指定的那一家金鑰。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY",
                       "VIRTUAL_ENV", "FAKE_FAIL_SUBSTR")
    }
    env["PYTHONPATH"] = os.pathsep.join([str(stub_dir), str(REPO)])
    env["PATH"] = os.pathsep.join([str(stub_dir.parent / "bin"), env.get("PATH", "")])
    env["FAKE_CALL_LOG"] = str(call_log)
    # 假裝已在虛擬環境裡，腳本就不會去啟動 repo 內的 venv
    env["VIRTUAL_ENV"] = str(stub_dir)
    if openai:
        env["OPENAI_API_KEY"] = OPENAI_KEY
    if google:
        env["GOOGLE_API_KEY"] = GOOGLE_KEY
    if fail:
        env["FAKE_FAIL_SUBSTR"] = fail
    return env


def run_cli(args, env, cwd, stdin=""):
    return subprocess.run(
        args, env=env, cwd=str(cwd), input=stdin,
        capture_output=True, text=True, timeout=120,
    )


@pytest.fixture
def fake_api(monkeypatch, tmp_path, call_log):
    """in-process 測試用：把假 transcription 模組放進 sys.modules。"""
    fake_path = tmp_path / "_fake_transcription_inproc.py"
    fake_path.write_text(FAKE_TRANSCRIPTION, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("transcription", str(fake_path))
    fake_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake_module)
    # 直接佔住 sys.modules，repo 根目錄有真的 transcription.py 也不會被載入
    monkeypatch.setitem(sys.modules, "transcription", fake_module)
    monkeypatch.setenv("FAKE_CALL_LOG", str(call_log))
    monkeypatch.delenv("FAKE_FAIL_SUBSTR", raising=False)
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    # 不讓 repo 裡的 .env 把金鑰偷偷補回來
    monkeypatch.setattr(cli_transcribe, "load_env", lambda: None)
    yield call_log


@pytest.fixture
def audio_folder(tmp_path):
    folder = tmp_path / "audio folder"
    folder.mkdir()
    for name in ("a one.mp3", "b two.mp3"):
        (folder / name).write_bytes(b"not really audio")
    return folder


# --------------------------------------------------------------------------
# cli_transcribe：模型、金鑰、格式
# --------------------------------------------------------------------------
def test_legacy_model_names_resolve_to_current_models():
    assert cli_transcribe.resolve_model(None) == OPENAI_TRANSCRIBE
    assert cli_transcribe.resolve_model(OPENAI_TRANSCRIBE) == OPENAI_TRANSCRIBE
    assert cli_transcribe.resolve_model(GEMINI_TRANSCRIBE) == GEMINI_TRANSCRIBE
    assert cli_transcribe.resolve_model("gpt-4o-transcribe") == OPENAI_TRANSCRIBE
    assert cli_transcribe.resolve_model("gpt-4o-mini-transcribe") == OPENAI_TRANSCRIBE
    assert cli_transcribe.resolve_model("whisper-1") == GEMINI_TRANSCRIBE
    assert cli_transcribe.resolve_model(f"models/{GEMINI_TRANSCRIBE}") == GEMINI_TRANSCRIBE
    for legacy in cli_transcribe.legacy_models():
        assert cli_transcribe.resolve_model(legacy) in cli_transcribe.current_models()


@pytest.mark.parametrize("name", ["gpt-5.6-terra", "gemini-3.7-flash", "gpt-4o", "nope"])
def test_non_transcription_models_are_rejected(name):
    with pytest.raises(cli_transcribe.UnknownModelError):
        cli_transcribe.resolve_model(name)


def test_each_model_only_needs_its_own_provider_key(monkeypatch):
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", GOOGLE_KEY)

    assert cli_transcribe.provider_for(GEMINI_TRANSCRIBE) == "gemini"
    assert cli_transcribe.provider_for("whisper-1") == "gemini"
    assert cli_transcribe.provider_for("gpt-4o-transcribe") == "openai"
    assert cli_transcribe.require_api_key(GEMINI_TRANSCRIBE) == GOOGLE_KEY
    # OpenAI 模型絕不能拿到 Google 的金鑰
    assert cli_transcribe.api_key_for(OPENAI_TRANSCRIBE) is None
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        cli_transcribe.require_api_key(OPENAI_TRANSCRIBE)

    monkeypatch.delenv("GOOGLE_API_KEY")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-alt")
    assert cli_transcribe.require_api_key(GEMINI_TRANSCRIBE) == "AIza-alt"


def test_srt_is_refused_for_openai_and_allowed_for_gemini():
    assert cli_transcribe.format_error(GEMINI_TRANSCRIBE, "srt") is None
    assert cli_transcribe.format_error(OPENAI_TRANSCRIBE, "text") is None
    assert cli_transcribe.format_error(OPENAI_TRANSCRIBE, "markdown") is None
    message = cli_transcribe.format_error(OPENAI_TRANSCRIBE, "srt")
    assert message and GEMINI_TRANSCRIBE in message
    assert cli_transcribe.format_error("gpt-4o-transcribe", "srt")
    assert cli_transcribe.format_error(GEMINI_TRANSCRIBE, "vtt")


def test_transcribe_routes_model_key_and_format(fake_api, monkeypatch, tmp_path):
    monkeypatch.setenv("GOOGLE_API_KEY", GOOGLE_KEY)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")

    assert cli_transcribe.transcribe(audio, model="whisper-1", output_format="srt").startswith("1\n")
    assert cli_transcribe.transcribe(
        audio, model="gpt-4o-transcribe", output_format="markdown", keywords="GLP-1"
    ) == "逐字稿:talk.mp3"

    gemini_call, openai_call = read_calls(fake_api)
    assert (gemini_call["model"], gemini_call["api_key"], gemini_call["output_format"]) == (
        GEMINI_TRANSCRIBE, GOOGLE_KEY, "srt")
    # markdown 是 CLI 自己包的，送給共用 API 的一定是 text
    assert (openai_call["model"], openai_call["api_key"], openai_call["output_format"]) == (
        OPENAI_TRANSCRIBE, OPENAI_KEY, "text")
    assert openai_call["keywords"] == "GLP-1"


def test_transcribe_refuses_openai_srt_without_calling_the_api(fake_api, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_KEY)
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    with pytest.raises(ValueError, match="SRT"):
        cli_transcribe.transcribe(audio, model=OPENAI_TRANSCRIBE, output_format="srt")
    assert read_calls(fake_api) == []


# --------------------------------------------------------------------------
# cli_transcribe：SRT 合併
# --------------------------------------------------------------------------
def test_shift_srt_offsets_and_renumbers_without_touching_numeric_text():
    srt = (
        "1\n00:00:00,000 --> 00:00:02,000\nhello\n\n"
        "2\n00:00:08,000 --> 00:00:09,500\n2025\n"
    )
    shifted, count = cli_transcribe.shift_srt(srt, offset_ms=3_600_000 + 61_250, start_index=7)
    assert count == 2
    assert shifted == (
        "7\n01:01:01,250 --> 01:01:03,250\nhello\n\n"
        "8\n01:01:09,250 --> 01:01:10,750\n2025\n"
    )


def test_merge_srt_is_continuous_and_uses_durations():
    part = "1\n00:00:01,000 --> 00:00:02,000\nA\n"
    merged = cli_transcribe.merge_srt([(part, 10.0), ("", 5.0), (part, None), (part, None)])
    assert merged == (
        "1\n00:00:01,000 --> 00:00:02,000\nA\n\n"
        # 第二段失敗（沒有字幕），時間軸仍往後推 5 秒
        "2\n00:00:16,000 --> 00:00:17,000\nA\n\n"
        # 第三段長度未知，用它最後一則字幕的結束時間（2 秒）
        "3\n00:00:18,000 --> 00:00:19,000\nA\n"
    )
    assert cli_transcribe.srt_end_ms(merged) == 19_000


# --------------------------------------------------------------------------
# gpt4o_transcribe.py：stdout 只有結果、stderr 是訊息、失敗非 0
# --------------------------------------------------------------------------
def test_single_file_cli_keeps_stdout_clean(stub_dir, call_log, tmp_path):
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    result = run_cli(
        [sys.executable, str(REPO / "gpt4o_transcribe.py"), str(audio)],
        make_env(stub_dir, call_log, openai=True), tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "逐字稿:talk.mp3\n"
    assert "開始轉錄" in result.stderr
    assert read_calls(call_log)[0]["api_key"] == OPENAI_KEY


def test_single_file_cli_gemini_srt_needs_only_google_key(stub_dir, call_log, tmp_path):
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    out = tmp_path / "talk.srt"
    result = run_cli(
        [sys.executable, str(REPO / "gpt4o_transcribe.py"), str(audio),
         "--model", "gemini-3.5-transcribe", "--format", "srt", "--output", str(out)],
        make_env(stub_dir, call_log, google=True), tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert out.read_text(encoding="utf-8").startswith("1\n00:00:00,000 --> 00:00:02,000\n")
    call = read_calls(call_log)[0]
    assert (call["model"], call["api_key"], call["output_format"]) == (
        GEMINI_TRANSCRIBE, GOOGLE_KEY, "srt")
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".part")] == []


def test_single_file_cli_markdown_wraps_text(stub_dir, call_log, tmp_path):
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    result = run_cli(
        [sys.executable, str(REPO / "gpt4o_transcribe.py"), str(audio), "--format", "markdown"],
        make_env(stub_dir, call_log, openai=True), tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "# 語音轉錄結果\n\n逐字稿:talk.mp3\n"


@pytest.mark.parametrize(
    "extra_args, env_kwargs, expected",
    [
        (["--format", "srt"], {"openai": True}, "SRT"),               # OpenAI 給不出 SRT
        ([], {"google": True}, "OPENAI_API_KEY"),                    # 只有別家的金鑰
        (["--model", GEMINI_TRANSCRIBE], {"openai": True}, "GOOGLE_API_KEY"),
        ([], {"openai": True, "fail": "talk"}, "假的轉錄失敗"),          # API 失敗
    ],
)
def test_single_file_cli_failures_are_nonzero_and_leave_no_output(
        stub_dir, call_log, tmp_path, extra_args, env_kwargs, expected):
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    out = tmp_path / "out.txt"
    result = run_cli(
        [sys.executable, str(REPO / "gpt4o_transcribe.py"), str(audio),
         "--output", str(out)] + extra_args,
        make_env(stub_dir, call_log, **env_kwargs), tmp_path,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert expected in result.stderr
    assert not out.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".part")] == []


def test_single_file_cli_rejects_unknown_model(stub_dir, call_log, tmp_path):
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    result = run_cli(
        [sys.executable, str(REPO / "gpt4o_transcribe.py"), str(audio), "--model", "gpt-4o"],
        make_env(stub_dir, call_log, openai=True), tmp_path,
    )
    assert result.returncode == 2
    assert "不支援的轉錄模型" in result.stderr
    assert read_calls(call_log) == []


# --------------------------------------------------------------------------
# audio_auto.sh
# --------------------------------------------------------------------------
def run_audio_auto(args, env):
    return run_cli(["bash", str(REPO / "audio_auto.sh")] + args, env, REPO, stdin="y\n")


def test_audio_auto_individual_outputs_contain_only_the_transcript(
        stub_dir, call_log, audio_folder):
    result = run_audio_auto(
        [str(audio_folder), "gpt-4o-transcribe", "text"],
        make_env(stub_dir, call_log, openai=True),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (audio_folder / "a one.txt").read_text(encoding="utf-8") == "逐字稿:a one.mp3\n"
    assert (audio_folder / "b two.txt").read_text(encoding="utf-8") == "逐字稿:b two.mp3\n"
    assert {call["model"] for call in read_calls(call_log)} == {OPENAI_TRANSCRIBE}
    # 金鑰不能出現在任何輸出裡
    assert OPENAI_KEY not in result.stdout + result.stderr


def test_audio_auto_gemini_srt_works_without_an_openai_key(stub_dir, call_log, audio_folder):
    result = run_audio_auto(
        [str(audio_folder), GEMINI_TRANSCRIBE, "srt"],
        make_env(stub_dir, call_log, google=True),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    srt = (audio_folder / "a one.srt").read_text(encoding="utf-8")
    assert srt.startswith("1\n00:00:00,000 --> 00:00:02,000\na one.mp3 第一句\n")
    assert "開始轉錄" not in srt
    assert {(c["model"], c["api_key"]) for c in read_calls(call_log)} == {
        (GEMINI_TRANSCRIBE, GOOGLE_KEY)}
    assert GOOGLE_KEY not in result.stdout + result.stderr


def test_audio_auto_combined_srt_has_continuous_timeline_and_numbering(
        stub_dir, call_log, audio_folder):
    result = run_audio_auto(
        [str(audio_folder), GEMINI_TRANSCRIBE, "srt", "--combined"],
        make_env(stub_dir, call_log, google=True),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    combined = (audio_folder / "combined_transcription.srt").read_text(encoding="utf-8")
    cues = cli_transcribe.parse_srt(combined)
    # 假音訊檔讀不到長度，所以第二個檔案接在第一個檔案最後一則字幕（9.5 秒）之後
    assert [(start, end) for start, end, _tail, _text in cues] == [
        (0, 2000), (8000, 9500), (9500, 11500), (17500, 19000)]
    numbers = [line for line in combined.splitlines() if line in {"1", "2", "3", "4"}]
    assert numbers == ["1", "2", "3", "4"]
    # 內容剛好是數字的字幕不能被當成序號改掉
    assert combined.count("\n2025\n") == 2
    # 標準 SRT：從第 1 則開始，沒有檔名註解、檔頭或結尾說明
    assert combined == (
        "1\n00:00:00,000 --> 00:00:02,000\na one.mp3 第一句\n\n"
        "2\n00:00:08,000 --> 00:00:09,500\n2025\n\n"
        "3\n00:00:09,500 --> 00:00:11,500\nb two.mp3 第一句\n\n"
        "4\n00:00:17,500 --> 00:00:19,000\n2025\n"
    )


def test_audio_auto_combined_text_keeps_headers(stub_dir, call_log, audio_folder):
    result = run_audio_auto(
        ["--combined", str(audio_folder), OPENAI_TRANSCRIBE, "markdown"],
        make_env(stub_dir, call_log, openai=True),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    combined = (audio_folder / "combined_transcription.md").read_text(encoding="utf-8")
    assert combined.startswith("# 合併轉錄結果\n")
    assert "## a one.mp3\n\n# 語音轉錄結果\n\n逐字稿:a one.mp3\n" in combined
    assert "## b two.mp3" in combined


def test_audio_auto_exits_nonzero_when_a_file_fails(stub_dir, call_log, audio_folder):
    result = run_audio_auto(
        [str(audio_folder), OPENAI_TRANSCRIBE, "text"],
        make_env(stub_dir, call_log, openai=True, fail="b two"),
    )
    assert result.returncode == 1
    assert (audio_folder / "a one.txt").exists()
    assert not (audio_folder / "b two.txt").exists()
    assert "假的轉錄失敗" in result.stderr


@pytest.mark.parametrize(
    "args, env_kwargs, expected",
    [
        (["gpt-transcribe", "srt"], {"openai": True}, "SRT"),
        (["gemini-3.5-transcribe", "text"], {"openai": True}, "GOOGLE_API_KEY"),
        (["gpt-transcribe", "text"], {"google": True}, "OPENAI_API_KEY"),
        (["not-a-model", "text"], {"openai": True}, "無效的模型名稱"),
    ],
)
def test_audio_auto_fails_fast_before_transcribing(
        stub_dir, call_log, audio_folder, args, env_kwargs, expected):
    result = run_audio_auto([str(audio_folder)] + args, make_env(stub_dir, call_log, **env_kwargs))
    assert result.returncode == 1
    assert expected in result.stderr
    assert read_calls(call_log) == []
    assert sorted(p.name for p in audio_folder.iterdir()) == ["a one.mp3", "b two.mp3"]


# --------------------------------------------------------------------------
# batch_audio_smart.py
# --------------------------------------------------------------------------
def test_batch_smart_gemini_srt_with_only_google_key(stub_dir, call_log, audio_folder, tmp_path):
    result = run_cli(
        [sys.executable, str(REPO / "batch_audio_smart.py"), str(audio_folder),
         "--model", "whisper-1", "--format", "srt", "--combined", "--force"],
        make_env(stub_dir, call_log, google=True), tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    combined = list(audio_folder.glob("combined_transcript_*.srt"))
    assert len(combined) == 1
    text = combined[0].read_text(encoding="utf-8")
    assert text.startswith("1\n00:00:00,000 --> 00:00:02,000\n") and "#" not in text
    cues = cli_transcribe.parse_srt(text)
    assert [start for start, _end, _tail, _text in cues] == [0, 8000, 9500, 17500]
    assert {(c["model"], c["api_key"], c["output_format"]) for c in read_calls(call_log)} == {
        (GEMINI_TRANSCRIBE, GOOGLE_KEY, "srt")}


def test_batch_smart_individual_markdown_and_failure_exit_code(
        stub_dir, call_log, audio_folder, tmp_path):
    result = run_cli(
        [sys.executable, str(REPO / "batch_audio_smart.py"), str(audio_folder),
         "--format", "markdown"],
        make_env(stub_dir, call_log, openai=True, fail="b two"), tmp_path,
    )
    assert result.returncode == 1
    assert (audio_folder / "a one.md").read_text(encoding="utf-8") == "# a one\n\n逐字稿:a one.mp3"
    assert not (audio_folder / "b two.md").exists()
    assert read_calls(call_log)[0]["model"] == OPENAI_TRANSCRIBE


@pytest.mark.parametrize(
    "args, env_kwargs, expected",
    [
        (["--format", "srt"], {"openai": True}, "SRT"),
        (["--model", GEMINI_TRANSCRIBE], {"openai": True}, "GOOGLE_API_KEY"),
    ],
)
def test_batch_smart_refuses_bad_combinations(
        stub_dir, call_log, audio_folder, tmp_path, args, env_kwargs, expected):
    result = run_cli(
        [sys.executable, str(REPO / "batch_audio_smart.py"), str(audio_folder)] + args,
        make_env(stub_dir, call_log, **env_kwargs), tmp_path,
    )
    assert result.returncode == 1
    assert expected in result.stderr
    assert read_calls(call_log) == []


# --------------------------------------------------------------------------
# batch_processor_cli.py
# --------------------------------------------------------------------------
def test_batch_processor_cli_routes_by_model(stub_dir, call_log, audio_folder, tmp_path):
    pytest.importorskip("tqdm")
    pytest.importorskip("dotenv")
    out = tmp_path / "out"
    result = run_cli(
        [sys.executable, str(REPO / "batch_processor_cli.py"), str(audio_folder),
         "--model", GEMINI_TRANSCRIBE, "--format", "srt", "--output", str(out)],
        make_env(stub_dir, call_log, google=True), tmp_path,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (out / "a one_transcription.srt").read_text(encoding="utf-8").startswith("1\n")
    assert {(c["model"], c["api_key"]) for c in read_calls(call_log)} == {
        (GEMINI_TRANSCRIBE, GOOGLE_KEY)}


def test_batch_processor_cli_failure_is_nonzero(stub_dir, call_log, audio_folder, tmp_path):
    pytest.importorskip("tqdm")
    pytest.importorskip("dotenv")
    result = run_cli(
        [sys.executable, str(REPO / "batch_processor_cli.py"), str(audio_folder),
         "--output", str(tmp_path / "out")],
        make_env(stub_dir, call_log, openai=True, fail="a one"), tmp_path,
    )
    assert result.returncode == 1
    assert (tmp_path / "out" / "b two_transcription.txt").read_text(
        encoding="utf-8") == "逐字稿:b two.mp3"


# --------------------------------------------------------------------------
# batch_audio_processor.py（轉錄 + Gemini 摘要）
# --------------------------------------------------------------------------
def test_batch_audio_processor_key_requirements_and_routing(fake_api, monkeypatch, tmp_path):
    pytest.importorskip("docx")
    pytest.importorskip("dotenv")
    monkeypatch.chdir(tmp_path)  # 模組載入時會在目前資料夾建立 log 檔
    module = importlib.import_module("batch_audio_processor")

    monkeypatch.setenv("GOOGLE_API_KEY", GOOGLE_KEY)
    # Gemini 轉錄 + Gemini 摘要：完全不需要 OpenAI 金鑰
    processor = module.BatchAudioProcessor(model="gemini-3.5-transcribe")
    assert processor.transcribe_model == GEMINI_TRANSCRIBE
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    assert processor.transcribe_audio(str(audio)) == "逐字稿:talk.mp3"
    call = read_calls(fake_api)[0]
    assert (call["model"], call["api_key"], call["language"]) == (
        GEMINI_TRANSCRIBE, GOOGLE_KEY, "zh")

    # OpenAI 轉錄就需要 OpenAI 金鑰
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        module.BatchAudioProcessor(model="gpt-transcribe")

    monkeypatch.setenv("FAKE_FAIL_SUBSTR", "talk")
    assert processor.transcribe_audio(str(audio)) is None


# --------------------------------------------------------------------------
# 舊模型名稱在 enum / argparse 驗證之前就先升級
# --------------------------------------------------------------------------
@pytest.mark.parametrize("module_name", ["batch_audio_models", "batch_audio_processing.core.models"])
def test_transcription_model_enum_accepts_legacy_ids(module_name, monkeypatch):
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:  # 套件的其他相依（pydub 等）沒裝
        pytest.skip(f"{module_name} 無法匯入: {exc}")
    enum = module.TranscriptionModel
    assert enum("gpt-4o-transcribe") is enum.OPENAI
    assert enum("gpt-4o-mini-transcribe") is enum.OPENAI
    assert enum("whisper-1") is enum.GEMINI
    assert enum("gemini-3.5-transcribe") is enum.GEMINI
    assert enum(OPENAI_TRANSCRIBE) is enum.OPENAI
    with pytest.raises(ValueError):
        enum("gpt-4o")

    monkeypatch.setenv("TRANSCRIPTION_MODEL", "gpt-4o-mini-transcribe")
    assert module.load_config_from_env().transcription_model is enum.OPENAI


@pytest.mark.parametrize("module_name", ["config_loader", "batch_audio_processing.utils.config_loader"])
def test_config_loader_accepts_legacy_ids(module_name):
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        pytest.skip(f"{module_name} 無法匯入: {exc}")
    loader = module.ConfigLoader()
    config = loader.create_config_from_dict({"transcription_model": "whisper-1"})
    assert config.transcription_model.value == GEMINI_TRANSCRIBE
    parsed = loader.load_from_args(["folder", "--model", "gpt-4o-transcribe"])
    assert parsed["transcription_model"] == OPENAI_TRANSCRIBE
    with pytest.raises(SystemExit):
        loader.load_from_args(["folder", "--model", "gpt-4o"])


def test_package_transcription_service_uses_only_the_provider_key(fake_api, monkeypatch, tmp_path):
    try:
        models = importlib.import_module("batch_audio_processing.core.models")
        service_module = importlib.import_module(
            "batch_audio_processing.services.transcription_service")
    except ImportError as exc:
        pytest.skip(f"batch_audio_processing 無法匯入: {exc}")
    monkeypatch.setenv("GOOGLE_API_KEY", GOOGLE_KEY)
    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")

    config = models.ProcessingConfig(transcription_model=models.TranscriptionModel("whisper-1"))
    service = service_module.TranscriptionService(config, models.APIConfig())
    result = service.transcribe_audio(models.FileInfo(audio_path=str(audio), audio_name="talk"))
    assert result.success and result.content == "逐字稿:talk.mp3"
    call = read_calls(fake_api)[0]
    assert (call["model"], call["api_key"]) == (GEMINI_TRANSCRIBE, GOOGLE_KEY)

    # OpenAI 模型、只有 Google 金鑰：直接拒絕，不會把 Google 金鑰送去 OpenAI
    openai_config = models.ProcessingConfig(transcription_model=models.TranscriptionModel.OPENAI)
    with pytest.raises(service_module.TranscriptionError):
        service_module.TranscriptionService(openai_config, models.APIConfig())


# --------------------------------------------------------------------------
# enhanced_srt_processor.py：high_precision（Gemini）不需要 OpenAI 金鑰
# --------------------------------------------------------------------------
def test_enhanced_srt_high_precision_does_not_need_openai(stub_dir, call_log, tmp_path, monkeypatch):
    pytest.importorskip("dotenv")
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", GOOGLE_KEY)
    monkeypatch.setattr(cli_transcribe, "load_env", lambda: None)
    for key, value in make_env(stub_dir, call_log, google=True).items():
        if key in ("PYTHONPATH", "FAKE_CALL_LOG"):
            monkeypatch.setenv(key, value)
    monkeypatch.chdir(REPO)  # 它用相對路徑呼叫 gpt4o_transcribe.py

    module = importlib.import_module("enhanced_srt_processor")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # 模組載入時 load_dotenv 可能補回來
    processor = module.EnhancedSRTProcessor()
    assert processor.models["high_precision"]["name"] == GEMINI_TRANSCRIBE

    audio = tmp_path / "talk.mp3"
    audio.write_bytes(b"x")
    assert processor.process_audio_to_srt_enhanced(audio, "high_precision") is True
    assert (tmp_path / "talk.srt").read_text(encoding="utf-8").startswith("1\n00:00:00,000")
    call = read_calls(call_log)[0]
    assert (call["model"], call["api_key"], call["output_format"]) == (
        GEMINI_TRANSCRIBE, GOOGLE_KEY, "srt")

    # fast 模式用 OpenAI，給不出 SRT，也沒有 OpenAI 金鑰：乾淨地回報失敗
    assert processor.process_audio_to_srt_enhanced(audio, "fast") is False
    assert len(read_calls(call_log)) == 1
