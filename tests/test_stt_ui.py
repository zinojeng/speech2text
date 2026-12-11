"""Offline tests for stt_ui (the Streamlit transcription glue). No network, no SDKs."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import stt_ui  # noqa: E402
from model_config import GEMINI_TRANSCRIBE, OPENAI_TRANSCRIBE  # noqa: E402


class FakeTranscribe:
    """Stands in for transcription.transcribe_file and records every call."""

    def __init__(self, replies=None, fail_times=0):
        self.calls = []
        self.replies = list(replies or [])
        self.fail_times = fail_times

    def __call__(self, path, **kwargs):
        self.calls.append((path, kwargs))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("boom")
        if self.replies:
            return self.replies.pop(0)
        return f"text:{os.path.basename(path)}"


def patched(fake):
    return mock.patch.object(stt_ui, "_transcribe_file", fake)


class ProviderAndKeys(unittest.TestCase):
    def test_provider_of_current_and_legacy_models(self):
        self.assertEqual(stt_ui.provider_of(OPENAI_TRANSCRIBE), stt_ui.PROVIDER_OPENAI)
        self.assertEqual(stt_ui.provider_of(GEMINI_TRANSCRIBE), stt_ui.PROVIDER_GEMINI)
        # legacy ids are upgraded through model_config before the provider is chosen
        self.assertEqual(stt_ui.provider_of("gpt-4o-transcribe"), stt_ui.PROVIDER_OPENAI)
        self.assertEqual(stt_ui.provider_of("whisper-1"), stt_ui.PROVIDER_GEMINI)

    def test_models_offered_are_the_config_constants(self):
        self.assertEqual(stt_ui.TRANSCRIBE_MODELS, (OPENAI_TRANSCRIBE, GEMINI_TRANSCRIBE))

    def test_resolve_key_never_crosses_providers(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                stt_ui.resolve_api_key(OPENAI_TRANSCRIBE, openai_key=" sk-o ", google_key="g"),
                "sk-o",
            )
            self.assertEqual(
                stt_ui.resolve_api_key(GEMINI_TRANSCRIBE, openai_key="sk-o", google_key="g"),
                "g",
            )
            # only the other provider's key is present -> no key, not the wrong key
            self.assertIsNone(stt_ui.resolve_api_key(GEMINI_TRANSCRIBE, openai_key="sk-o"))
            self.assertIsNone(stt_ui.resolve_api_key(OPENAI_TRANSCRIBE, google_key="g"))

    def test_env_fallback_per_provider(self):
        env = {"OPENAI_API_KEY": "env-o", "GEMINI_API_KEY": "env-g"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(stt_ui.resolve_api_key(OPENAI_TRANSCRIBE), "env-o")
            self.assertEqual(stt_ui.resolve_api_key(GEMINI_TRANSCRIBE), "env-g")
        with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": "goog", "GEMINI_API_KEY": "gem"}, clear=True):
            self.assertEqual(stt_ui.env_api_key(GEMINI_TRANSCRIBE), "goog")
            self.assertIsNone(stt_ui.env_api_key(OPENAI_TRANSCRIBE))


class Keywords(unittest.TestCase):
    def test_parse_keywords_chinese_and_multiline(self):
        text = "高血壓、糖尿病，心肌梗塞\nSGLT2 inhibitor; GLP-1；高血壓\n\n"
        self.assertEqual(
            stt_ui.parse_keywords(text),
            ["高血壓", "糖尿病", "心肌梗塞", "SGLT2 inhibitor", "GLP-1"],
        )
        self.assertIsNone(stt_ui.parse_keywords("  \n "))
        self.assertIsNone(stt_ui.parse_keywords(None))

    def test_keywords_passed_for_gemini_srt(self):
        fake = FakeTranscribe(replies=["1\n00:00:00,000 --> 00:00:01,000\n你好\n"])
        with patched(fake):
            stt_ui.transcribe_spans(
                [("a.mp3", 0.0, 60.0)],
                model=GEMINI_TRANSCRIBE,
                output_format="srt",
                keywords="胰島素、二甲雙胍",
            )
        self.assertEqual(fake.calls[0][1]["keywords"], ["胰島素", "二甲雙胍"])


class Chunking(unittest.TestCase):
    def test_plan_chunks_overlap(self):
        self.assertEqual(stt_ui.plan_chunks(300, 600, 30), [(0.0, 300.0)])
        self.assertEqual(
            stt_ui.plan_chunks(1500, 600, 30),
            [(0.0, 600.0), (570.0, 1200.0), (1170.0, 1500.0)],
        )

    def test_chunk_settings(self):
        self.assertEqual(stt_ui.chunk_settings(OPENAI_TRANSCRIBE), (600, 0))
        self.assertEqual(stt_ui.chunk_settings(GEMINI_TRANSCRIBE), (None, 0))

    def test_split_audio_unreadable_file_falls_back_to_whole_file(self):
        self.assertEqual(
            stt_ui.split_audio("/nonexistent/x.mp3", "/tmp", 600, 30),
            [("/nonexistent/x.mp3", 0.0, None)],
        )


class EstimatedSrt(unittest.TestCase):
    def test_chinese_sentences_get_proportional_cues(self):
        # 7 + 6 + 3 = 16 characters over 16 seconds
        srt = stt_ui.estimate_srt([("今天天氣很好。我們去散步！好嗎？", 0.0, 16.0)])
        self.assertEqual(
            srt,
            "1\n00:00:00,000 --> 00:00:07,000\n今天天氣很好。\n\n"
            "2\n00:00:07,000 --> 00:00:13,000\n我們去散步！\n\n"
            "3\n00:00:13,000 --> 00:00:16,000\n好嗎？\n",
        )

    def test_segments_are_offset_and_numbered_continuously(self):
        srt = stt_ui.estimate_srt([("One. Two.", 0.0, 10.0), ("", 10.0, 20.0), ("三。", 570.0, 600.0)])
        self.assertIn("3\n00:09:30,000 --> 00:10:00,000\n三。", srt)
        self.assertNotIn("\n4\n", srt)

    def test_multiline_text_and_unknown_duration(self):
        srt = stt_ui.estimate_srt([("第一行\n第二行", 0.0, None)])
        self.assertIn("1\n00:00:00,000 --> ", srt)
        self.assertIn("\n第一行\n", srt)
        self.assertIn("2\n", srt)
        self.assertIn("\n第二行\n", srt)

    def test_format_srt_time(self):
        self.assertEqual(stt_ui.format_srt_time(3661.5), "01:01:01,500")
        self.assertEqual(stt_ui.format_srt_time(0.9996), "00:00:01,000")


class TranscribeSpans(unittest.TestCase):
    def test_openai_text_calls_shared_contract(self):
        fake = FakeTranscribe(replies=["第一段", "第二段"])
        with patched(fake):
            text, estimated = stt_ui.transcribe_spans(
                [("a.mp3", 0.0, 600.0), ("b.mp3", 570.0, 900.0)],
                model=OPENAI_TRANSCRIBE,
                language="zh",
                api_key="sk-o",
                keywords="胰島素",
            )
        self.assertEqual((text, estimated), ("第一段 第二段", False))
        path, kwargs = fake.calls[0]
        self.assertEqual(path, "a.mp3")
        self.assertEqual(
            kwargs,
            {
                "model": OPENAI_TRANSCRIBE,
                "language": "zh",
                "output_format": "text",
                "api_key": "sk-o",
                "keywords": ["胰島素"],
            },
        )

    def test_single_segment_text_keeps_newlines(self):
        fake = FakeTranscribe(replies=["講者一：你好\n講者二：早安"])
        with patched(fake):
            text, _ = stt_ui.transcribe_spans([("a.mp3", 0.0, 10.0)], model=GEMINI_TRANSCRIBE)
        self.assertEqual(text, "講者一：你好\n講者二：早安")

    def test_markdown_wraps_text(self):
        with patched(FakeTranscribe(replies=["內容"])):
            text, _ = stt_ui.transcribe_spans(
                [("a.mp3", 0.0, 10.0)], model=OPENAI_TRANSCRIBE, output_format="markdown"
            )
        self.assertEqual(text, "# 語音轉錄結果\n\n內容\n")

    def test_openai_srt_is_estimated_and_never_asks_adapter_for_srt(self):
        fake = FakeTranscribe(replies=["你好。再見。"])
        with patched(fake):
            srt, estimated = stt_ui.transcribe_spans(
                [("a.mp3", 0.0, 10.0)], model=OPENAI_TRANSCRIBE, output_format="srt"
            )
        self.assertTrue(estimated)
        self.assertEqual(fake.calls[0][1]["output_format"], "text")
        self.assertTrue(srt.startswith("1\n00:00:00,000 --> 00:00:05,000\n你好。"))

    def test_gemini_srt_is_returned_untouched(self):
        real = "1\n00:00:01,240 --> 00:00:02,900\n講者一：你好\n第二行\n\n2\n00:00:03,000 --> 00:00:04,000\n再見\n"
        fake = FakeTranscribe(replies=[real])
        with patched(fake):
            srt, estimated = stt_ui.transcribe_spans(
                [("a.mp3", 0.0, None)], model=GEMINI_TRANSCRIBE, output_format="srt", api_key="g"
            )
        self.assertEqual((srt, estimated), (real, False))
        self.assertEqual(fake.calls[0][1]["output_format"], "srt")
        self.assertEqual(fake.calls[0][1]["api_key"], "g")

    def test_gemini_srt_refuses_chunked_input(self):
        with patched(FakeTranscribe()):
            with self.assertRaises(ValueError):
                stt_ui.transcribe_spans(
                    [("a.mp3", 0.0, 10.0), ("b.mp3", 10.0, 20.0)],
                    model=GEMINI_TRANSCRIBE,
                    output_format="srt",
                )

    def test_legacy_model_is_upgraded_before_the_call(self):
        fake = FakeTranscribe()
        with patched(fake):
            stt_ui.transcribe_spans([("a.mp3", 0.0, 1.0)], model="gpt-4o-transcribe")
        self.assertEqual(fake.calls[0][1]["model"], OPENAI_TRANSCRIBE)

    def test_failed_segment_is_reported_and_others_kept(self):
        fake = FakeTranscribe(fail_times=1)
        errors, progress = [], []
        with patched(fake):
            text, _ = stt_ui.transcribe_spans(
                [("a.mp3", 0.0, 1.0), ("b.mp3", 1.0, 2.0)],
                model=OPENAI_TRANSCRIBE,
                on_error=lambda i, e: errors.append((i, str(e))),
                on_progress=lambda d, t: progress.append((d, t)),
            )
        self.assertEqual(text, "text:b.mp3")
        self.assertEqual(errors, [(0, "boom")])
        self.assertEqual(progress, [(1, 2), (2, 2)])

    def test_all_segments_failing_raises_the_provider_error(self):
        with patched(FakeTranscribe(fail_times=5)):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                stt_ui.transcribe_spans([("a.mp3", 0.0, 1.0)], model=OPENAI_TRANSCRIBE)


class TranscribeForUi(unittest.TestCase):
    def test_whole_file_is_sent_for_both_providers(self):
        for model in (OPENAI_TRANSCRIBE, GEMINI_TRANSCRIBE):
            fake = FakeTranscribe()
            with patched(fake), mock.patch.object(stt_ui, "audio_duration_seconds") as duration:
                text, estimated = stt_ui.transcribe_for_ui("long.mp3", model=model, api_key="k")
            duration.assert_not_called()
            self.assertEqual((text, estimated), ("text:long.mp3", False))
            self.assertEqual([c[0] for c in fake.calls], ["long.mp3"])
            self.assertEqual(fake.calls[0][1]["api_key"], "k")

    def test_openai_srt_measures_duration_for_the_estimate(self):
        fake = FakeTranscribe(replies=["一。二。"])
        with patched(fake), mock.patch.object(stt_ui, "audio_duration_seconds", return_value=8.0):
            srt, estimated = stt_ui.transcribe_for_ui("a.mp3", model=OPENAI_TRANSCRIBE, output_format="srt")
        self.assertTrue(estimated)
        self.assertIn("2\n00:00:04,000 --> 00:00:08,000\n二。", srt)


if __name__ == "__main__":
    unittest.main()
