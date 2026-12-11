"""Regression checks for the documented ``batch_audio_processing`` entry point.

The package used to fail on import (the orchestrator pulled in a legacy
top-level ``batch_transcription_service`` module) and ``BatchProcessor`` called
the orchestrator with a signature it never had. These tests drive the public
API end to end with the hosted transcription adapter replaced by a fake, so no
network or real credentials are involved.

Run from the repository root:

    PYTHONDONTWRITEBYTECODE=1 python -m pytest tests/test_batch_package_entry.py
"""
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The batch service reaches the hosted APIs through these two shared modules.
import transcription

TRANSCRIPT = "這是假轉錄器回傳的逐字稿 mock-transcript-7f3a"


def _write_wav(path: Path) -> Path:
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(b"\x00\x00" * 8000)
    return path


@pytest.fixture
def adapter_calls(monkeypatch, tmp_path):
    """Replace the hosted adapter and keep the run inside tmp_path."""
    calls = []

    def fake_transcribe_file(path, **kwargs):
        calls.append({"path": str(path), **kwargs})
        return f"{TRANSCRIPT} [{Path(str(path)).stem}]"

    monkeypatch.setattr(transcription, "transcribe_file", fake_transcribe_file)
    for name in ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # LoggingSystem writes ./logs
    return calls


def test_public_names_import():
    import batch_audio_processing as pkg

    for name in (
        "BatchProcessor",
        "TranscriptionService",
        "ProcessingOrchestrator",
        "process_folder_simple",
        "process_file_simple",
    ):
        assert hasattr(pkg, name), name


def test_process_file_writes_into_requested_output_dir(adapter_calls, monkeypatch, tmp_path):
    from batch_audio_processing import BatchProcessor, ProcessingConfig
    from batch_audio_processing.core.models import TranscriptionModel

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    audio = _write_wav(audio_dir / "meeting.wav")
    out_dir = tmp_path / "requested" / "out"

    processor = BatchProcessor(
        config=ProcessingConfig(
            transcription_model=TranscriptionModel.OPENAI,
            api_rate_limit_delay=0,
        )
    )
    # Only the transcription provider's key is set: summarising is skipped,
    # transcription still runs.
    assert processor.orchestrator.summary_service is None

    report = processor.process_file(str(audio), output_dir=str(out_dir))

    assert len(adapter_calls) == 1
    call = adapter_calls[0]
    assert call["path"] == str(audio)
    assert call["model"] == TranscriptionModel.OPENAI.value
    assert call["api_key"] == "sk-test-openai"

    assert report["success"] is True
    assert report["processed_files"] == 1
    assert report["failed_files"] == 0
    assert report["output_dir"] == str(out_dir)

    documents = report["files_processed"][0]["documents"]
    markdown = Path(documents["markdown"])
    assert markdown.parent == out_dir
    assert TRANSCRIPT in markdown.read_text(encoding="utf-8")
    for path in documents.values():
        assert Path(path).parent == out_dir and Path(path).stat().st_size > 0
    # Nothing leaks next to the audio when an output directory was requested.
    assert sorted(p.name for p in audio_dir.iterdir()) == ["meeting.wav"]


def test_process_folder_defaults_to_output_subfolder(adapter_calls, monkeypatch, tmp_path):
    from batch_audio_processing import BatchProcessor, ProcessingConfig
    from batch_audio_processing.core.models import SummaryResult, TranscriptionModel
    from batch_audio_processing.services.summary_service import SummaryService

    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    monkeypatch.setattr(
        SummaryService,
        "generate_summary",
        lambda self, request: SummaryResult(
            success=True, content=f"假摘要 {request.file_name}", model_used="fake"
        ),
    )
    folder = tmp_path / "recordings"
    folder.mkdir()
    _write_wav(folder / "part_a.wav")
    _write_wav(folder / "part_b.wav")

    processor = BatchProcessor(
        config=ProcessingConfig(
            transcription_model=TranscriptionModel.GEMINI,
            api_rate_limit_delay=0,
        )
    )
    report = processor.process_folder(str(folder))

    out_dir = folder / "output"
    assert report["success"] is True
    assert report["total_files"] == 2
    assert report["processed_files"] == 2
    assert sorted(Path(c["path"]).name for c in adapter_calls) == ["part_a.wav", "part_b.wav"]
    assert {c["model"] for c in adapter_calls} == {TranscriptionModel.GEMINI.value}
    assert {c["api_key"] for c in adapter_calls} == {"test-google-key"}

    assert (out_dir / "processing_report.json").is_file()
    for entry in report["files_processed"]:
        markdown = Path(entry["documents"]["markdown"])
        assert markdown.parent == out_dir
        text = markdown.read_text(encoding="utf-8")
        assert f"{TRANSCRIPT} [{entry['file_name']}]" in text
        assert f"假摘要 {entry['file_name']}" in text


def test_failed_transcription_is_reported_not_hidden(adapter_calls, monkeypatch, tmp_path):
    from batch_audio_processing import BatchProcessor, ProcessingConfig
    from batch_audio_processing.core.models import TranscriptionModel

    def boom(path, **kwargs):
        raise transcription.TranscriptionError("假的供應商錯誤")

    monkeypatch.setattr(transcription, "transcribe_file", boom)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai")
    audio = _write_wav(tmp_path / "broken.wav")

    processor = BatchProcessor(
        config=ProcessingConfig(
            transcription_model=TranscriptionModel.OPENAI,
            api_rate_limit_delay=0,
            retry_attempts=1,
            retry_delay=0,
        )
    )
    report = processor.process_file(str(audio), output_dir=str(tmp_path / "out"))

    assert report["success"] is False
    assert report["processed_files"] == 0
    assert report["failed_files"] == 1
    assert "假的供應商錯誤" in report["files_processed"][0]["error"]


def test_combined_srt_keeps_word_timings_and_trailing_silence(tmp_path):
    from batch_audio_processing.core.models import FileInfo, TranscriptionResult
    from batch_audio_processing.services.processing_orchestrator import (
        FileProcessingResult, ProcessingOrchestrator,
    )

    results = []
    for name in ("b", "a"):
        audio = _write_wav(tmp_path / f"{name}.wav")
        result = FileProcessingResult(FileInfo(str(audio), name))
        result.transcription = TranscriptionResult(
            success=True, content=f"1\n00:00:00,125 --> 00:00:00,900\n{name}\n",
        )
        results.append(result)
    processor = ProcessingOrchestrator.__new__(ProcessingOrchestrator)
    output = processor._generate_combined_srt(results, str(tmp_path))
    assert Path(output).read_text().strip().split("\n\n") == [
        "1\n00:00:00,125 --> 00:00:00,900\na",
        "2\n00:00:01,125 --> 00:00:01,900\nb",
    ]
