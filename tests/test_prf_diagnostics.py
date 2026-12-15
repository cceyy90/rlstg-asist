"""PR-F: call-free runtime telemetry and narrow Writer/Editorial contracts."""
import json
import os
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.agentic import _script_writer_calistir, _segment_butcesi_olustur
from core.pipeline import _editorial_calistir, _editorial_oncelik_denetimi
from core.production_metrics import (
    attach_tts_history, empty_tts, production_metrics, remember_silence, tts_invocation,
    tts_measurement, tts_result, wav_silence,
)
from core.router import SmartRouter
from core.schemas import SCRIPT_WRITER_SCHEMA
from telegram.telegram_pipeline_worker import _final_report, _pipeline_result_document, _setup_env, _text_final_report


class _Router:
    def __init__(self, payload=None):
        self.payload = payload or {}
        self.prompts = []

    def metin_uret(self, _content, prompt, _schema, _log, **_kwargs):
        self.prompts.append(prompt)
        return self.payload, "fake+model"


def _option(name, category, score):
    return {"isim": name, "kategori": category, "toplam_oncelik": score}


def _audio_response(usage=None):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=b"pcm"))
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))], usage_metadata=usage)


def _wav(path, sections, rate=8000, channels=1):
    samples = array("h")
    for seconds, amplitude in sections:
        frame = amplitude if isinstance(amplitude, (tuple, list)) else (amplitude,) * channels
        for _ in range(round(seconds * rate)):
            samples.extend(frame)
    if sys.byteorder != "little":
        samples.byteswap()
    with wave.open(str(path), "wb") as output:
        output.setnchannels(channels)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(samples.tobytes())


class WriterContractTests(unittest.TestCase):
    def _prompt(self, mode, **kwargs):
        router = _Router({"segments": [], "yorum_tetikleyici_soru": ""})
        budget = _segment_butcesi_olustur(120, 108, 132, mode)
        _script_writer_calistir(router, {}, {}, {}, {}, {}, 30, lambda *_: None,
                                mod=mode, hedef_kelime=120, segment_butcesi=budget, **kwargs)
        return router.prompts[0]

    def test_solo_prompt_is_single_narrator_and_tags_are_not_tts_prosody(self):
        for mode in ("SOLO_FEMALE", "SOLO_MALE"):
            with self.subTest(mode=mode):
                prompt = self._prompt(mode)
                self.assertIn("Tek kişilik monolog", prompt)
                self.assertIn("Tek anlatıcı aynı sesle kesintisiz devam eder", prompt)
                self.assertIn("segment etiketleri TTS prosodisine gönderilmez", prompt)
                self.assertIn("Etiketleri ASLA kelime olarak okuma", prompt)
                self.assertNotIn("Tur sahibi değişken olsun", prompt)
                self.assertNotIn("kadın-erkek-kadın-erkek", prompt)
                self.assertIn("kanıtla desteklenen somut sonuçla bitir", prompt)
                self.assertIn("YALNIZCA yorum_tetikleyici_soru alanına yaz", prompt)
        description = SCRIPT_WRITER_SCHEMA["properties"]["segments"]["items"]["properties"]["tts_tag"]["description"]
        self.assertIn("SOLO tek Part", description)
        self.assertIn("segment etiketleri TTS prosodisine gönderilmez", description)

    def test_duo_rhythm_and_tags_remain_and_extension_keeps_separate_question(self):
        duo = self._prompt("DUO")
        self.assertIn("DÜŞÜNCE BLOKLARI", duo)
        self.assertIn("ASİMETRİK RİTİM", duo)
        self.assertIn("DUO'da prosodiye çevirir", duo)
        self.assertNotIn("segment etiketleri TTS prosodisine gönderilmez", duo)
        extension = self._prompt("SOLO_FEMALE", mevcut_script={
            "segments": [{"speaker": "female", "text": "Mevcut cümle.", "tts_tag": "[vurgulu]"}],
            "yorum_tetikleyici_soru": "Siz ne düşünüyorsunuz?",
        }, mevcut_kelime=10, eksik_kelime=20)
        self.assertIn("kanıtla desteklenen somut sonucu ayrı yorum sorusundan önce ver", extension)
        self.assertIn("Kapanış sorusu REPLİK DEĞİLDİR", extension)
        self.assertIn("segment etiketleri TTS prosodisine gönderilmez", extension)


class EditorialTraceTests(unittest.TestCase):
    def test_tie_keeps_selection_and_reports_trace_without_all_candidates(self):
        options = [_option("Fiyat", "fiyat", 9), _option("Kullanım", "kullanim", 9), _option("Gizli", "tasarim", 4)]
        state = {"story_options": options, "selected_story_index": 1,
                 "selected_story_category": "model-category", "selection_rationale": "Kanıtla desteklenen kullanım."}
        audited = _editorial_oncelik_denetimi(state, lambda *_: None)
        audit = audited["_runtime_priority_audit"]
        self.assertEqual(1, audited["selected_story_index"])
        self.assertEqual(options, audited["story_options"])
        self.assertEqual("review", audit["status"])
        self.assertEqual("Kullanım", audit["selected_name"])
        self.assertEqual("kullanim", audit["selected_category"])
        self.assertEqual(9, audit["selected_score"])
        self.assertEqual(9, audit["highest_score"])
        self.assertEqual(0, audit["score_gap"])
        self.assertEqual([0, 1], audit["tied_highest_indices"])
        self.assertIn("tied_highest", audit["diagnostics"])
        self.assertIn("no publication history supplied", audit["repetition_risk_basis"])
        document = _pipeline_result_document("video.mp4", "dengeli", result={"editorial_brief": audited})
        self.assertEqual("kullanim", document["selected_candidate_category"])
        self.assertEqual("model-category", document["selected_story_category"])
        self.assertNotIn("story_options", document)
        self.assertNotIn("Gizli", json.dumps(document, ensure_ascii=False))
        for report in (_final_report({}, [], [], {"editorial_brief": audited}, "dengeli"),
                       _text_final_report({}, [], [], {"editorial_brief": audited}, "dengeli", {})):
            self.assertIn("Kullanım", report)
            self.assertIn("Kanıtla desteklenen kullanım.", report)
            self.assertIn("tied_highest", report)
            self.assertIn("yayın geçmişi verilmedi", report)
            self.assertNotIn("Gizli", report)

    def test_invalid_index_empty_rationale_and_missing_or_few_candidates_are_separate(self):
        state = {"story_options": [_option("A", "a", 8), _option("B", "b", 7)],
                 "selected_story_index": 8, "selection_rationale": "   "}
        audit = _editorial_oncelik_denetimi(state, lambda *_: None)["_runtime_priority_audit"]
        self.assertEqual(8, state["selected_story_index"])
        self.assertEqual("   ", state["selection_rationale"])
        self.assertEqual("review", audit["status"])
        self.assertIsNone(audit["score_gap"])
        for code in ("invalid_index", "empty_rationale", "few_candidates"):
            self.assertIn(code, audit["diagnostics"])
        empty = _editorial_oncelik_denetimi({"story_options": []}, lambda *_: None)["_runtime_priority_audit"]
        self.assertEqual("no_scored_options", empty["status"])
        self.assertIn("missing_candidates", empty["diagnostics"])
        self.assertIsNone(empty["highest_score"])
        few = _editorial_oncelik_denetimi({"story_options": state["story_options"], "selected_story_index": 0,
                                           "selection_rationale": "Aday A kanıtlı."}, lambda *_: None)["_runtime_priority_audit"]
        self.assertEqual("aligned", few["status"])
        self.assertEqual(["few_candidates"], few["diagnostics"])

    def test_lower_scored_user_note_exception_is_preserved(self):
        state = {"story_options": [_option("Fiyat", "fiyat", 9), _option("Kullanım", "kullanim", 7),
                                   _option("Tasarım", "tasarim", 5)],
                 "selected_story_index": 1, "selection_rationale": "Kullanıcı notu fiyatı istemedi; kullanım kanıtlı."}
        audit = _editorial_oncelik_denetimi(state, lambda *_: None)["_runtime_priority_audit"]
        self.assertEqual(1, state["selected_story_index"])
        self.assertEqual("review", audit["status"])
        self.assertEqual(2, audit["score_gap"])
        self.assertEqual(state["selection_rationale"], audit["selection_rationale"])
        self.assertEqual([], audit["diagnostics"])

    def test_invalid_scores_are_reported_without_replacing_model_selection(self):
        state = {"story_options": [_option("A", "a", 99), _option("B", "b", 8), _option("C", "c", "bad")],
                 "selected_story_index": 0, "selection_rationale": "Kullanıcı notu önceliklidir."}
        audit = _editorial_oncelik_denetimi(state, lambda *_: None)["_runtime_priority_audit"]
        self.assertEqual(0, state["selected_story_index"])
        self.assertEqual("aligned", audit["status"])
        self.assertEqual(99, audit["highest_score"])
        self.assertEqual(8, audit["highest_valid_score"])
        self.assertEqual([0, 2], audit["diagnostic_details"]["invalid_score_indices"])
        self.assertIn("invalid_score", audit["diagnostics"])
        self.assertIn("invalid_selected_score", audit["diagnostics"])

    def test_editorial_audit_adds_no_model_call(self):
        router = _Router({"story_options": [_option("A", "a", 8)], "selected_story_index": 0,
                          "selection_rationale": "Kanıtlı."})
        audited, model = _editorial_calistir(router, {}, {}, "", lambda *_: None)
        self.assertEqual(1, len(router.prompts))
        self.assertEqual("fake+model", model)
        self.assertIn("few_candidates", audited["_runtime_priority_audit"]["diagnostics"])


class TelemetryTests(unittest.TestCase):
    def test_fixed_solo_and_duo_delivery_part_counts(self):
        router = SmartRouter.__new__(SmartRouter)
        solo = [{"speaker": "female", "text": "Bir.", "tts_tag": "[vurgulu]"},
                {"speaker": "female", "text": "İki.", "tts_tag": "[meraklı]"},
                {"speaker": "female", "text": "Siz ne düşünüyorsunuz?"}]
        solo_parts = router._tts_structured_contents("", segments=solo, single_part=True)[0].parts
        self.assertEqual(1, len(solo_parts))
        self.assertEqual("Bir. İki. Siz ne düşünüyorsunuz?", solo_parts[0].text)
        self.assertNotIn("vurgulu", solo_parts[0].speech_metadata.style)
        self.assertEqual(1, tts_measurement("SOLO_FEMALE", solo, 1)["tts_part_count"])
        duo = [{"speaker": "Autonoe", "text": "Bir. İki.", "style": "vurgulu"},
               {"speaker": "Charon", "text": "Üç?", "style": "meraklı"}]
        duo_parts = router._tts_structured_contents("", segments=duo, multi_speaker=True,
                                                      speaker_names=("Autonoe", "Charon"))[0].parts
        self.assertEqual(2, len(duo_parts))
        self.assertEqual("vurgulu", duo_parts[0].speech_metadata.style.split()[-1])
        self.assertEqual(2, tts_measurement("DUO", [{"speaker": "female", "text": "Bir."},
                                                     {"speaker": "female", "text": "İki."},
                                                     {"speaker": "male", "text": "Üç?"}], 1)["tts_part_count"])

    def test_real_router_fallback_timing_usage_and_visible_attempts(self):
        router = SmartRouter()
        router._ordered_api_items = lambda: [("KEY_A", "fake")]
        calls = []

        class Models:
            def generate_content(self, model, contents, config):
                calls.append(model)
                if model == "modern":
                    raise RuntimeError("modern unavailable")
                return _audio_response(SimpleNamespace(prompt_token_count=12, candidates_token_count=3,
                                                       total_token_count=15, thoughts_token_count=2))

        router.clients = {"KEY_A": SimpleNamespace(models=Models())}
        router._tts_kaydet = lambda *_: True
        record = tts_measurement("SOLO_FEMALE", [{"speaker": "female", "text": "Bir."},
                                                   {"speaker": "female", "text": "İki."}], 1)
        with patch("core.router.SES_MODELLERI", ["modern"]), patch("core.router.SES_LEGACY_MODELLERI", ["legacy"]), \
             patch("core.router.OVERLOAD_RETRY_ROUNDS", 0), \
             patch("core.production_metrics.perf_counter", side_effect=[10, 11, 13, 14, 18, 19, 22, 23]):
            with tts_invocation(record):
                ok, info = router.ses_uret("Bir. İki.", "Autonoe", "/tmp/not-written.wav", lambda *_: None,
                                           segments=[{"speaker": "female", "text": "Bir."},
                                                     {"speaker": "female", "text": "İki."}], single_part=True)
            tts_result(record, ok, info)
        self.assertTrue(ok)
        self.assertEqual(["modern", "legacy"], calls)
        self.assertEqual("KEY_A+legacy", record["model_key"])
        self.assertEqual({"attempted": True, "status": "succeeded", "model_key": "KEY_A+legacy",
                          "model": "legacy", "key_label": "KEY_A", "error_type": None}, record["fallback"])
        self.assertEqual(6, record["api_seconds"])
        self.assertEqual(3, record["wav_preparation_seconds"])
        self.assertEqual(13, record["elapsed_seconds"])
        self.assertLessEqual(record["api_seconds"] + record["wav_preparation_seconds"], record["elapsed_seconds"])
        self.assertEqual(["modern", "legacy_fallback"], [item["route"] for item in record["router_visible_attempts"]])
        self.assertEqual(["exception", "response"], [item["status"] for item in record["router_visible_attempts"]])
        metrics = production_metrics({"contract": {"mode": "SOLO_FEMALE"}, "segments": [{"text": "Bir."}, {"text": "İki."}],
                                      "tts_measurements": [record], "tts_selected_index": 0}, usage=router.usage_snapshot())
        self.assertEqual(1, metrics["tts"]["tts_part_count"])
        self.assertEqual(2, metrics["segment_count"])
        self.assertEqual(1, len(metrics["usage"]["records"]))
        self.assertEqual(15, metrics["usage"]["records"][0]["usage"]["total_token_count"])
        self.assertIsNone(metrics["usage"]["sdk_internal_retries"])
        self.assertIsNone(metrics["segment_timestamps"])

    def test_empty_modern_audio_does_not_invent_fallback_or_wav_time(self):
        router = SmartRouter.__new__(SmartRouter)
        router.istek_profili = lambda *_: _Noop()
        calls = []

        def request(models, *_args):
            calls.append(models)
            return SimpleNamespace(candidates=[]), "KEY_A+modern"

        router._make_request = request
        record = tts_measurement("SOLO_MALE", [{"speaker": "male", "text": "Bir."}], 1)
        with patch("core.router.SES_MODELLERI", ["modern"]), patch("core.router.SES_LEGACY_MODELLERI", ["legacy"]):
            with tts_invocation(record):
                ok, info = router.ses_uret("Bir.", "Charon", "/tmp/not-written.wav", lambda *_: None,
                                           segments=[{"speaker": "male", "text": "Bir."}], single_part=True)
            tts_result(record, ok, info)
        self.assertFalse(ok)
        self.assertEqual([["modern"]], calls)
        self.assertFalse(record["fallback"]["attempted"])
        self.assertEqual("not_attempted", record["fallback"]["status"])
        self.assertEqual("KEY_A+modern", record["model_key"])
        self.assertEqual("ValueError", record["error_type"])
        self.assertIsNone(record["wav_preparation_seconds"])

    def test_failed_later_attempt_does_not_replace_selected_success(self):
        first = {**empty_tts(), "status": "succeeded", "model_key": "KEY_A+model", "format": "DUO"}
        second = {**empty_tts(), "status": "failed", "model_key": "KEY_B+model", "format": "DUO"}
        script = attach_tts_history({"contract": {"mode": "DUO"}, "tts_selected_index": 0}, [first, second])
        metrics = production_metrics(script)
        self.assertEqual("KEY_A+model", metrics["tts"]["model_key"])
        self.assertEqual(0, metrics["tts_selected_index"])
        self.assertEqual("selected", metrics["tts"]["selection_status"])
        self.assertEqual("KEY_B+model", metrics["tts"]["subsequent_attempts"][0]["model_key"])
        self.assertEqual("unknown", metrics["usage"]["status"])
        unselected = production_metrics({"tts_measurements": [first], "tts_selected_index": None,
                                         "production_metrics": {"tts_attempts": 0}})
        self.assertIsNone(unselected["tts_selected_index"])
        self.assertEqual("not_selected", unselected["tts"]["selection_status"])
        self.assertEqual(1, unselected["logical_counters"]["tts_attempts"])

    def test_logical_selection_counters_are_visible_without_raw_scripts(self):
        script = {"contract": {"mode": "DUO"}, "production_metrics": {"writer_calls": 0, "tts_attempts": 2},
                  "selection": {"status": "approved", "metrics": {"writer_calls": {"DUO": 3, "SOLO": 3},
                                 "critic_calls": {"DUO": 3, "SOLO": 3}, "sdk_internal_retries": None},
                                "candidates": [{"id": "DUO-1-1", "script": {"text": "private"}}]}}
        metrics = production_metrics(script)
        self.assertEqual("approved", metrics["selection_status"])
        self.assertEqual({"DUO": 3, "SOLO": 3}, metrics["logical_counters"]["writer_calls"])
        self.assertEqual(2, metrics["logical_counters"]["tts_attempts"])
        self.assertIsNone(metrics["logical_counters"]["sdk_internal_retries"])
        self.assertNotIn("private", json.dumps(metrics))
        document = _pipeline_result_document("video.mp4", "dengeli", result={"duo_script": script})
        self.assertEqual("logical agent invocations; not network/API call counts or SDK-internal retries",
                         document["candidate_selection"]["counter_scope"])
        self.assertNotIn("private", json.dumps(document))

    def test_wav_silence_is_measured_without_ffmpeg_and_unknowns_stay_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "voice.wav"
            _wav(path, [(0.2, 0), (0.3, 10000), (0.15, 0), (0.3, 10000), (0.2, 0)])
            with patch("core.altyazi.konusma_araliklari", side_effect=AssertionError("no extra FFmpeg call")):
                silence = wav_silence(path)
            self.assertEqual("wav_pcm", silence["source"])
            self.assertAlmostEqual(0.2, silence["leading_seconds"], places=2)
            self.assertAlmostEqual(0.2, silence["trailing_seconds"], places=2)
            self.assertEqual(1, silence["internal_count"])
            self.assertAlmostEqual(0.15, silence["internal_total_seconds"], places=2)
            self.assertAlmostEqual(0.55, silence["silence_total_seconds"], places=2)
            self.assertAlmostEqual(0.6, silence["speech_seconds"], places=2)
            remember_silence(path, 1.15, [(0.2, 0.5), (0.65, 0.95)], [(0, 0.2), (0.5, 0.65), (0.95, 1.15)])
            self.assertEqual("wav_silencedetect", wav_silence(path)["source"])
            bad = Path(directory) / "bad.wav"
            bad.write_bytes(b"not a WAV")
            self.assertIsNone(wav_silence(bad))

    def test_stereo_pcm_silence_keeps_non_silent_channel_and_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "stereo.wav"
            _wav(path, [(0.2, (0, 0)), (0.3, (12000, -12000)), (0.15, (0, 0)),
                        (0.3, (0, 12000)), (0.2, (0, 0))], channels=2)
            silence = wav_silence(path)
            self.assertEqual("wav_pcm", silence["source"])
            self.assertEqual(1, silence["internal_count"])
            self.assertAlmostEqual(0.15, silence["internal_total_seconds"], places=2)
            self.assertAlmostEqual(0.6, silence["speech_seconds"], places=2)
            stamp = path.stat()
            _wav(path, [(0.2, (0, 0)), (0.3, (0, 0)), (0.15, (0, 0)),
                        (0.3, (0, 0)), (0.2, (0, 0))], channels=2)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
            silence = wav_silence(path)
            self.assertEqual("no_speech", silence["status"])
            self.assertAlmostEqual(1.15, silence["silence_total_seconds"], places=2)

    def test_worker_failure_document_keeps_unknowns_and_timing(self):
        document = _pipeline_result_document("video.mp4", "dengeli", run_status="pipeline_error",
                                             timing={"production_seconds": 5, "wall_time_seconds": 6, "stages": []})
        metrics = document["production_metrics"]
        self.assertEqual(5, metrics["timing"]["production_seconds"])
        self.assertEqual(6, metrics["timing"]["wall_time_seconds"])
        self.assertIsNone(metrics["tts"]["model_key"])
        self.assertIsNone(metrics["tts"]["api_seconds"])
        self.assertIsNone(metrics["tts"]["wav_preparation_seconds"])
        self.assertEqual("unknown", metrics["tts"]["fallback"]["status"])
        self.assertIsNone(metrics["tts"]["fallback"]["attempted"])
        self.assertIsNone(metrics["wav_silence"])
        self.assertIsNone(metrics["segment_timestamps"])
        self.assertEqual("unknown", metrics["usage"]["status"])
        self.assertEqual("unknown", metrics["cost"]["status"])
        self.assertIsNone(metrics["cost"]["amount"])
        self.assertIsNone(document["editorial_selection"])
        partial = _pipeline_result_document("video.mp4", "dengeli", result={"production_metrics": {"selected_format": "DUO"}},
                                            timing={"production_seconds": 5})
        self.assertEqual("DUO", partial["production_metrics"]["selected_format"])
        self.assertEqual("unknown", partial["production_metrics"]["cost"]["status"])
        for report in (_final_report({}, [], [], {}, "dengeli", timing={"production_seconds": 5, "wall_time_seconds": 6}),
                       _text_final_report({}, [], [], {}, "dengeli", {}, timing={"production_seconds": 5, "wall_time_seconds": 6})):
            self.assertIn("Üretim: 5.00s | duvar: 6.00s", report)
            self.assertIn("maliyet: unknown", report)
            self.assertIn("WAV sessizlik: ?", report)

    def test_worker_timing_separates_delivery_and_does_not_double_count_stages(self):
        clock = [100.0]

        class Editor:
            def __init__(self, *_args, **_kwargs):
                pass

            def submit(self, _text):
                pass

            def flush(self):
                pass

        with patch("telegram.telegram_pipeline_worker._LoadingEditor", Editor), \
             patch("telegram.telegram_pipeline_worker.time.perf_counter", side_effect=lambda: clock[0]):
            _, _, _, _, _, log, progress = _setup_env(["one", "two"], 1)
            clock[0] = 102
            progress(1, 2, "one")
            clock[0] = 105
            progress(2, 2, "two")
            clock[0] = 108
            log.mark_production_end()
            log.close_stage()
            clock[0] = 110
            snapshot = log.timing_snapshot()
        self.assertEqual(8, snapshot["production_seconds"])
        self.assertEqual(10, snapshot["wall_time_seconds"])
        self.assertEqual([3, 3], [stage["seconds"] for stage in snapshot["stages"]])


class _Noop:
    def __enter__(self):
        return None

    def __exit__(self, *_args):
        return False


if __name__ == "__main__":
    unittest.main()
