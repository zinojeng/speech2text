"""Streamlit AppTest checks that the UIs route each provider to its own key.

Runs offline: transcription.transcribe_file is replaced with a recorder.
Skipped when streamlit (or an app's own dependencies) is not installed.
"""

import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:
    from streamlit.testing.v1 import AppTest
except Exception:  # pragma: no cover - streamlit missing
    AppTest = None

from model_config import GEMINI_TRANSCRIBE, OPENAI_TRANSCRIBE  # noqa: E402

REAL_SRT = "1\n00:00:01,240 --> 00:00:02,900\n講者一：你好\n\n2\n00:00:03,000 --> 00:00:04,000\n再見\n"
KEY_ENV = ("OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY")


class Recorder:
    def __init__(self):
        self.calls = []

    def transcribe_file(self, path, *, model, language=None, output_format="text",
                        api_key=None, keywords=None):
        self.calls.append(dict(model=model, language=language, output_format=output_format,
                               api_key=api_key, keywords=keywords))
        return REAL_SRT if output_format == "srt" else "你好。再見。"


@unittest.skipIf(AppTest is None, "streamlit not installed")
class UiTestCase(unittest.TestCase):
    def setUp(self):
        self.recorder = Recorder()
        fake = types.ModuleType("transcription")
        fake.transcribe_file = self.recorder.transcribe_file
        fake.TranscriptionError = RuntimeError
        # Swap only this one entry: patch.dict on sys.modules would also evict
        # everything the app imported (numpy cannot be imported twice).
        previous = sys.modules.get("transcription")
        sys.modules["transcription"] = fake

        def restore():
            if previous is None:
                sys.modules.pop("transcription", None)
            else:
                sys.modules["transcription"] = previous

        self.addCleanup(restore)
        patches = [
            mock.patch.dict(os.environ, {k: "" for k in KEY_ENV}),
            mock.patch("dotenv.load_dotenv", lambda *a, **k: False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        cwd = os.getcwd()
        os.chdir(ROOT)
        self.addCleanup(os.chdir, cwd)

    def app(self, script):
        try:
            at = AppTest.from_file(os.path.join(ROOT, script), default_timeout=120)
            at.run()
        except ImportError as exc:  # pragma: no cover
            self.skipTest(f"{script} dependency missing: {exc}")
        missing = [e for e in at.exception if "ModuleNotFoundError" in str(e.value) or "No module named" in str(e.value)]
        if missing:
            self.skipTest(f"{script} dependency missing: {missing[0].value}")
        self.assertFalse(at.exception, [e.value for e in at.exception])
        return at


class StreamlitAppTests(UiTestCase):
    def test_key_field_follows_selected_model(self):
        at = self.app("streamlit_app.py")
        self.assertEqual(list(at.sidebar.selectbox[0].options), [
            f"OpenAI {OPENAI_TRANSCRIBE}（不回傳時間戳）",
            f"Gemini {GEMINI_TRANSCRIBE}（詞級時間戳）",
        ])
        self.assertEqual(at.sidebar.text_input[0].label, "OpenAI API Key")
        at.sidebar.selectbox[0].set_value(GEMINI_TRANSCRIBE).run()
        self.assertEqual(at.sidebar.text_input[0].label, "Google (Gemini) API Key")

    def test_openai_srt_is_flagged_as_estimated_gemini_is_not(self):
        at = self.app("streamlit_app.py")
        at.sidebar.selectbox[2].set_value("SRT (含時間戳)").run()
        self.assertTrue(any("估算" in w.value for w in at.sidebar.warning))
        at.sidebar.selectbox[0].set_value(GEMINI_TRANSCRIBE).run()
        self.assertFalse(any("估算" in w.value for w in at.sidebar.warning))

    def test_missing_key_names_the_right_provider(self):
        at = self.app("streamlit_app.py")
        at.sidebar.selectbox[0].set_value(GEMINI_TRANSCRIBE).run()
        at.button[0].click().run()
        self.assertTrue(any("Google (Gemini) API Key" in e.value for e in at.error))
        self.assertEqual(self.recorder.calls, [])


class MainAppTests(UiTestCase):
    """Drives Step 3 of main_app using the 'audio converted in Step 1' path."""

    def start(self, service, fmt, **state):
        at = self.app("main_app.py")
        at.session_state["converted_audio_data"] = b"not-real-audio"
        at.session_state["converted_audio_name"] = "talk.mp3"
        at.session_state["transcription_prompt"] = "胰島素、二甲雙胍"
        for key, value in state.items():
            at.session_state[key] = value
        at.run()
        service_box = next(s for s in at.sidebar.selectbox if s.label == "選擇轉錄服務")
        service_box.set_value(service).run()
        fmt_radio = next(r for r in at.sidebar.radio if r.label == "輸出格式")
        fmt_radio.set_value(fmt).run()
        return at

    def click_transcribe(self, at):
        next(b for b in at.button if "轉錄音訊" in b.label).click().run()
        self.assertFalse(at.exception, [e.value for e in at.exception])
        return at

    def test_services_offer_both_hosted_providers(self):
        at = self.app("main_app.py")
        service_box = next(s for s in at.sidebar.selectbox if s.label == "選擇轉錄服務")
        self.assertEqual(list(service_box.options), ["OpenAI", "Gemini", "Whisper", "ElevenLabs"])

    def test_gemini_srt_uses_google_key_and_real_timestamps(self):
        at = self.start("Gemini", "SRT (含時間戳)",
                        openai_api_key="sk-openai", gemini_api_key="google-key")
        at = self.click_transcribe(at)
        self.assertEqual(self.recorder.calls, [dict(
            model=GEMINI_TRANSCRIBE, language=None, output_format="srt",
            api_key="google-key", keywords=["胰島素", "二甲雙胍"],
        )])
        self.assertEqual(at.session_state["transcribed_text"], REAL_SRT)
        self.assertFalse(at.session_state["srt_is_estimated"])

    def test_openai_text_uses_openai_key(self):
        at = self.start("OpenAI", "純文字",
                        openai_api_key="sk-openai", gemini_api_key="google-key")
        at = self.click_transcribe(at)
        self.assertEqual(self.recorder.calls, [dict(
            model=OPENAI_TRANSCRIBE, language=None, output_format="text",
            api_key="sk-openai", keywords=["胰島素", "二甲雙胍"],
        )])
        self.assertEqual(at.session_state["transcribed_text"], "你好。再見。")

    def test_openai_srt_is_estimated_and_labelled(self):
        at = self.start("OpenAI", "SRT (含時間戳)", openai_api_key="sk-openai")
        at = self.click_transcribe(at)
        self.assertEqual(self.recorder.calls[0]["output_format"], "text")
        self.assertTrue(at.session_state["srt_is_estimated"])
        self.assertIn("你好。", at.session_state["transcribed_text"])
        self.assertIn(" --> ", at.session_state["transcribed_text"])
        self.assertTrue(any("估算" in w.value for w in at.warning))

    def test_gemini_without_google_key_does_not_fall_back_to_openai_key(self):
        at = self.start("Gemini", "純文字", openai_api_key="sk-openai", gemini_api_key="")
        at = self.click_transcribe(at)
        self.assertEqual(self.recorder.calls, [])
        self.assertTrue(any("Google (Gemini) API 金鑰" in e.value for e in at.error))


class MultiFileProcessorTests(UiTestCase):
    def models(self, at):
        box = next(s for s in at.selectbox if s.label == "Select transcription model:")
        return list(box.options)

    def test_only_models_with_their_provider_key_are_offered(self):
        with mock.patch.dict(os.environ, {"GOOGLE_API_KEY": "google-key"}):
            at = self.app("multi_file_processor.py")
            self.assertEqual(self.models(at), [f"Gemini {GEMINI_TRANSCRIBE}（詞級時間戳）"])
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-openai", "GEMINI_API_KEY": "g"}):
            at = self.app("multi_file_processor.py")
            self.assertEqual(len(self.models(at)), 2)

    def test_no_keys_stops_with_an_error(self):
        at = self.app("multi_file_processor.py")
        self.assertTrue(any("No transcription API key" in e.value for e in at.error))
        self.assertEqual(len(at.selectbox), 0)

    def test_process_single_file_uses_the_selected_providers_env_key(self):
        import importlib.util

        env = {"OPENAI_API_KEY": "sk-openai", "GOOGLE_API_KEY": "google-key"}
        with mock.patch.dict(os.environ, env):
            spec = importlib.util.spec_from_file_location(
                "multi_file_processor_under_test", os.path.join(ROOT, "multi_file_processor.py")
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            result = module.process_single_file("/x/talk.mp3", GEMINI_TRANSCRIBE, has_gemini=False)
            module.process_single_file("/x/talk.mp3", OPENAI_TRANSCRIBE, has_gemini=False)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["transcription"], "你好。再見。")
        self.assertEqual(
            [(c["model"], c["api_key"], c["output_format"]) for c in self.recorder.calls],
            [(GEMINI_TRANSCRIBE, "google-key", "text"), (OPENAI_TRANSCRIBE, "sk-openai", "text")],
        )


if __name__ == "__main__":
    unittest.main()
