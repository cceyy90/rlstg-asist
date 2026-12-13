"""SOLO TTS'nin segment bazlı yapıdan tek Part davranışına geçişini doğrular.

Bu testler DUO yolunu değiştirmez; yalnızca SOLO'nun tek Part kullanmasını,
segment sırasının/kapak sorusunun korunmasını ve segment stil notlarının
modelden gizlenmesini kontrol eder.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core.agentic import _duo_ses_veya_legacy_uret
from core.config import SES_LEGACY_MODELLERI, SES_MODELLERI
from core.router import SmartRouter
from core.tts_delivery import teslimat_blogu


def _audio_response(data=b"pcm"):
    part = type("Part", (), {"inline_data": type("Inline", (), {"data": data})()})()
    content = type("Content", (), {"parts": [part]})()
    candidate = type("Candidate", (), {"content": content})()
    return type("Response", (), {"candidates": [candidate]})()


class _noop:
    def __enter__(self):
        return None

    def __exit__(self, *args):
        return False


class SoloSinglePartTests(unittest.TestCase):
    SOLO_DEFAULT_STYLE = (
        "Natural, conversational Turkish narration; clear and grounded; speak verbatim."
    )

    def _router(self, captured):
        router = SmartRouter.__new__(SmartRouter)

        def fake_request(models, contents, config, log):
            captured["models"] = models
            captured["contents"] = contents
            return _audio_response(), "test-model"

        router._make_request = fake_request
        router._tts_kaydet = lambda audio, path, speed, log: True
        router.istek_profili = lambda *a, **k: _noop()
        return router

    def _single_part(self, router, captured):
        self.assertTrue(captured["contents"])
        self.assertEqual(len(captured["contents"]), 1)
        self.assertEqual(len(captured["contents"][0].parts), 1)
        return captured["contents"][0].parts[0]

    def test_multi_segment_solo_builds_one_ordered_part(self):
        captured = {}
        router = self._router(captured)
        segments = [
            {
                "speaker": "female",
                "text": "İstanbul’da çeyrek saat, hava güzel.",
                "tts_tag": "[duraksayarak]",
            },
            {
                "speaker": "female",
                "text": "Sonra yola çıktık.",
                "tts_tag": "[tepki]",
            },
            {
                "speaker": "female",
                "text": "Ne dersiniz?",
                "tts_tag": "[vurgulu]",
            },
        ]

        ok, _info = router.ses_uret(
            "Birleşik metin",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            segments=segments,
            single_part=True,
        )

        self.assertTrue(ok)
        self.assertEqual(captured["models"], SES_MODELLERI)
        part = self._single_part(router, captured)
        self.assertEqual(
            part.text,
            "İstanbul’da çeyrek saat, hava güzel. Sonra yola çıktık. Ne dersiniz?",
        )
        self.assertNotIn("[", part.text)
        self.assertNotIn("]", part.text)
        self.assertEqual(
            part.speech_metadata.style,
            self.SOLO_DEFAULT_STYLE,
        )
        self.assertIsNone(part.speech_metadata.speaker)
        self.assertNotIn("thoughtful beat", part.speech_metadata.style)
        self.assertNotIn("surprise", part.speech_metadata.style)
        self.assertNotIn("chuckle", part.speech_metadata.style)

    def test_solo_single_part_uses_one_consistent_style(self):
        captured = {}
        router = self._router(captured)
        segments = [
            {"speaker": "female", "text": "Bir.", "tts_tag": "[duraksayarak]"},
            {"speaker": "female", "text": "İki.", "tts_tag": "[tepki]"},
            {"speaker": "female", "text": "Üç.", "tts_tag": "[gülerek]"},
        ]

        ok, _info = router.ses_uret(
            "Birleşik metin",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            segments=segments,
            single_part=True,
        )

        self.assertTrue(ok)
        part = self._single_part(router, captured)
        self.assertEqual(part.text, "Bir. İki. Üç.")
        self.assertEqual(
            part.speech_metadata.model_dump(exclude_none=True),
            {"style": self.SOLO_DEFAULT_STYLE},
        )

    def test_empty_segments_are_skipped_without_losing_text(self):
        captured = {}
        router = self._router(captured)
        segments = [
            {"speaker": "female", "text": ""},
            {"speaker": "female", "text": "   "},
            {"speaker": "female", "text": "Geçerli cümle."},
        ]

        ok, _info = router.ses_uret(
            "Birleşik metin",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            segments=segments,
            single_part=True,
        )

        self.assertTrue(ok)
        part = self._single_part(router, captured)
        self.assertEqual(part.text, "Geçerli cümle.")

    def test_all_empty_segments_fall_back_to_original_text(self):
        captured = {}
        router = self._router(captured)
        segments = [{"speaker": "female", "text": ""}]

        ok, _info = router.ses_uret(
            "Yedek metin.",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            segments=segments,
            single_part=True,
        )

        self.assertTrue(ok)
        part = self._single_part(router, captured)
        self.assertEqual(part.text, "Yedek metin.")

    def test_empty_segment_list_keeps_single_part_contract(self):
        captured = {}
        router = self._router(captured)

        ok, _info = router.ses_uret(
            "Tek metin.",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            segments=[],
            single_part=True,
        )

        self.assertTrue(ok)
        part = self._single_part(router, captured)
        self.assertEqual(part.text, "Tek metin.")

    def test_default_multi_part_behavior_is_unchanged(self):
        captured = {}
        router = self._router(captured)
        segments = [
            {"speaker": "female", "text": "Bir.", "tts_tag": "[duraksayarak]"},
            {"speaker": "female", "text": "İki.", "tts_tag": "[tepki]"},
        ]

        ok, _info = router.ses_uret(
            "Birleşik metin",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            segments=segments,
        )

        self.assertTrue(ok)
        self.assertEqual(len(captured["contents"][0].parts), 2)

    def _fallback_router(self, captured):
        router = SmartRouter.__new__(SmartRouter)

        def fake_request(models, contents, config, log):
            captured.append((models, contents))
            if models == SES_MODELLERI:
                raise RuntimeError("modern TTS unavailable")
            return _audio_response(), "test-fallback"

        router._make_request = fake_request
        router._tts_kaydet = lambda audio, path, speed, log: True
        router.istek_profili = lambda *a, **k: _noop()
        return router

    def test_legacy_fallback_drops_segment_style_notes_for_single_part(self):
        captured = []
        router = self._fallback_router(captured)
        segments = [
            {"speaker": "female", "text": "Bir.", "tts_tag": "[duraksayarak]"},
            {"speaker": "female", "text": "İki.", "tts_tag": "[tepki]"},
            {"speaker": "female", "text": "Üç.", "tts_tag": "[gülerek]"},
        ]

        ok, _info = router.ses_uret(
            "Bir İki Üç",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            teslimat=teslimat_blogu(segments),
            segments=segments,
            single_part=True,
        )

        self.assertTrue(ok)
        self.assertEqual(len(captured), 2)
        fallback_models, fallback_prompt = captured[1]
        self.assertEqual(fallback_models, SES_LEGACY_MODELLERI)
        self.assertIsInstance(fallback_prompt, str)
        for note in ("[duraksayarak]", "[tepki]", "[gülerek]", "# LINE DELIVERY"):
            self.assertNotIn(note, fallback_prompt)
        # Genel SOLO anlatım karakteri ve transkript korunuyor.
        self.assertIn("Natural human delivery", fallback_prompt)
        self.assertIn("#### TRANSCRIPT", fallback_prompt)
        self.assertIn("Bir", fallback_prompt)

    def test_legacy_fallback_keeps_segment_style_notes_without_single_part(self):
        captured = []
        router = self._fallback_router(captured)
        segments = [
            {"speaker": "female", "text": "Bir.", "tts_tag": "[duraksayarak]"},
            {"speaker": "female", "text": "İki.", "tts_tag": "[tepki]"},
        ]

        ok, _info = router.ses_uret(
            "Bir İki",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
            teslimat="[duraksayarak]",
            segments=segments,
        )

        self.assertTrue(ok)
        fallback_models, fallback_prompt = captured[1]
        self.assertEqual(fallback_models, SES_LEGACY_MODELLERI)
        self.assertIn("# LINE DELIVERY", fallback_prompt)
        self.assertIn("[duraksayarak]", fallback_prompt)

    def test_solo_production_path_requests_single_part(self):
        captured = {}

        class FakeRouter:
            def ses_uret(self, *args, **kwargs):
                captured.update(kwargs)
                return True, "test-model"

        duo_script = {
            "status": "ready",
            "segments": [
                {"speaker": "female", "text": "Birinci cümle.", "tts_tag": "[vurgulu]"},
                {"speaker": "female", "text": "Son soru?", "tts_tag": "[vurgulu]"},
            ],
            "contract": {"mode": "SOLO_FEMALE"},
        }

        ok, _info, mode = _duo_ses_veya_legacy_uret(
            FakeRouter(),
            duo_script,
            "yedek metin",
            "Autonoe",
            lambda *_: None,
            "/tmp/not-written.wav",
        )

        self.assertTrue(ok)
        self.assertEqual(mode, "SOLO_FEMALE")
        self.assertTrue(captured["single_part"])
        self.assertEqual(
            captured["segments"],
            duo_script["segments"],
        )

    def test_none_segments_still_use_legacy_prompt_path(self):
        captured = {}
        router = self._router(captured)

        ok, _info = router.ses_uret(
            "Tek metin.",
            "Autonoe",
            "/tmp/not-written.wav",
            lambda *_: None,
        )

        self.assertTrue(ok)
        self.assertEqual(captured["models"], SES_LEGACY_MODELLERI)
        self.assertIsInstance(captured["contents"], str)
        self.assertIn("#### TRANSCRIPT\nTek metin.", captured["contents"])


if __name__ == "__main__":
    unittest.main()
