"""PR-F: call-free runtime telemetry and narrow Writer/Editorial contracts."""
import json
import os
import sys
import tempfile
import threading
import unittest
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core import agentic
from core.agentic import _script_writer_calistir, _segment_butcesi_olustur
from core.altyazi import konusma_araliklari
from core.pipeline import _editorial_calistir, _editorial_oncelik_denetimi
from core.production_metrics import (
    USAGE_RECORD_LIMIT, attach_tts_history, diagnostic_context, editorial_trace, empty_tts, production_metrics,
    record_router_usage, remember_silence, router_identity, router_usage_snapshot, tts_invocation,
    tts_measurement, tts_result, wav_silence,
)
from core.prompts import durumu_metne_donustur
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


def _audio_response(usage=None, audio=b"pcm"):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=audio))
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

    def test_enriched_audit_is_not_sent_to_downstream_models(self):
        state = {"story_options": [_option("Fiyat", "fiyat", 9), _option("Kullanım", "kullanim", 7)],
                 "selected_story_index": 8, "selection_rationale": "Kullanıcı notu öncelikli."}
        audited = _editorial_oncelik_denetimi(state, lambda *_: None)
        baseline = {**state, "_runtime_priority_audit": {
            "status": "review", "top_index": 0, "top_name": "Fiyat", "top_category": "fiyat",
            "top_score": 9.0, "selected_index": 8, "score_gap": 9.0,
        }}
        self.assertEqual(durumu_metne_donustur("EDITORIAL", baseline), durumu_metne_donustur("EDITORIAL", audited))
        self.assertIn("diagnostic_details", audited["_runtime_priority_audit"])
        self.assertIn("invalid_index", audited["_runtime_priority_audit"]["diagnostics"])
        self.assertEqual(8, audited["selected_story_index"])
        self.assertEqual("Kullanıcı notu öncelikli.", audited["selection_rationale"])

    def test_trace_preserves_model_state_and_filter_never_leaks_even_when_it_fails(self):
        state = {"story_options": [_option("Fiyat", "fiyat", 9), _option("Kullanım", "kullanim", 7),
                                   _option("Tasarım", "tasarim", 5)],
                 "selected_story_index": 1, "selection_rationale": "Kullanıcı notu öncelikli."}
        original = deepcopy(state)
        trace = editorial_trace(state)
        self.assertEqual(1, trace["selected_index"])
        self.assertEqual(original, state)
        audited = _editorial_oncelik_denetimi(state, lambda *_: None)
        self.assertEqual(original, {k: v for k, v in audited.items() if k != "_runtime_priority_audit"})
        self.assertEqual(["Fiyat", "Kullanım", "Tasarım"], [item["isim"] for item in audited["story_options"]])
        self.assertEqual(1, audited["selected_story_index"])
        self.assertEqual(7, audited["story_options"][audited["selected_story_index"]]["toplam_oncelik"])
        audited["_runtime_priority_audit"]["diagnostics"] = ["private-diagnostic"]
        self.assertNotIn("private-diagnostic", durumu_metne_donustur("EDITORIAL", audited))
        self.assertIn("selected_story_index", durumu_metne_donustur("EDITORIAL", audited))
        legacy_with_extra = {"selected_story_index": 1, "_runtime_priority_audit": {
            "status": "review", "selected_index": 1, "diagnostics": ["private-diagnostic"],
        }}
        self.assertNotIn("private-diagnostic", durumu_metne_donustur("EDITORIAL", legacy_with_extra))
        with patch("core.prompts.editorial_model_state", side_effect=RuntimeError("observer failed")):
            prompt = durumu_metne_donustur("EDITORIAL", audited)
        self.assertNotIn("private-diagnostic", prompt)
        self.assertNotIn("_runtime_priority_audit", prompt)
        self.assertIn("Kullanıcı notu öncelikli.", prompt)
        self.assertIn("private-diagnostic", audited["_runtime_priority_audit"]["diagnostics"])

    def test_malformed_audit_is_fail_open_and_keeps_exact_model_index(self):
        state = {"story_options": [None, {}, _option("A", "a", "bad"), _option("B", "b", 7)],
                 "selected_story_index": "3", "selection_rationale": []}
        trace = editorial_trace(state)
        self.assertEqual(3, trace["selected_index"])
        self.assertEqual("B", trace["selected_name"])
        self.assertEqual([0, 1], trace["diagnostic_details"]["invalid_candidate_indices"])
        self.assertEqual([2], trace["diagnostic_details"]["invalid_score_indices"])
        self.assertIn("invalid_candidate", trace["diagnostics"])
        self.assertIn("invalid_score", trace["diagnostics"])
        self.assertIn("empty_rationale", trace["diagnostics"])
        self.assertEqual("3", state["selected_story_index"])
        with patch("core.pipeline.editorial_trace", side_effect=RuntimeError("observer failed")):
            audited = _editorial_oncelik_denetimi(state, lambda *_: None)
        self.assertEqual("aligned", audited["_runtime_priority_audit"]["status"])
        self.assertEqual(3, audited["_runtime_priority_audit"]["selected_index"])
        with patch("telegram.telegram_pipeline_worker.editorial_trace", side_effect=RuntimeError("observer failed")):
            document = _pipeline_result_document("video.mp4", "dengeli", result={"editorial_brief": audited})
            self.assertIsNone(document["editorial_selection"])
            self.assertEqual("aligned", document["priority_audit"]["status"])
            self.assertIn("PIPELINE RAPORU", _final_report({}, [], [], {"editorial_brief": audited}, "dengeli"))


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
            cached = wav_silence(path)
            self.assertEqual("wav_silencedetect", cached["source"])
            cached["internal"].clear()
            self.assertEqual(1, len(wav_silence(path)["internal"]))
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
            self.assertIn("Üretim: 5.00s | toplam duvar: 6.00s", report)
            self.assertIn("maliyet: unknown", report)
            self.assertIn("WAV sessizlik: ?", report)

    def test_metric_observer_failure_does_not_erase_other_report_fields(self):
        with patch("core.production_metrics.wav_silence", side_effect=RuntimeError("observer")):
            metrics = production_metrics({"contract": {"mode": "SOLO_FEMALE"}}, timing={"production_seconds": 5})
        self.assertEqual("SOLO_FEMALE", metrics["selected_format"])
        self.assertEqual(5, metrics["timing"]["production_seconds"])
        self.assertIsNone(metrics["wav_silence"])
        self.assertEqual("unknown", metrics["cost"]["status"])

    def test_usage_is_bounded_and_equal_tokens_do_not_hide_distinct_attempts(self):
        router = SimpleNamespace()
        usage = {"usage_metadata": {"total_token_count": 15}}
        for index in range(USAGE_RECORD_LIMIT + 3):
            record_router_usage(router, index + 1, 1, "KEY_A", "model", "tts", usage)
        record_router_usage(router, USAGE_RECORD_LIMIT + 3, 1, "KEY_A", "model", "tts", usage)
        record_router_usage(router, USAGE_RECORD_LIMIT + 3, 1, "KEY_A", "model", "tts",
                            {"usage_metadata": {"prompt_token_count": 10}})
        snapshot = router_usage_snapshot(router)
        self.assertEqual(USAGE_RECORD_LIMIT, len(snapshot["records"]))
        self.assertEqual(3, snapshot["dropped"])
        self.assertEqual(4, snapshot["records"][0]["request_id"])
        self.assertEqual(USAGE_RECORD_LIMIT + 3, snapshot["records"][-1]["request_id"])
        self.assertEqual(router_identity(router), snapshot["router_id"])
        self.assertTrue(all(item["usage"].get("total_token_count") == 15 for item in snapshot["records"]))
        self.assertEqual(10, snapshot["records"][-1]["usage"]["prompt_token_count"])

        one, two = SimpleNamespace(), SimpleNamespace()
        record_router_usage(one, 1, 1, "KEY_A", "model", "tts", usage)
        record_router_usage(two, 1, 1, "KEY_A", "model", "tts", usage)
        second_id = router_identity(two)
        history = [{**empty_tts(), "agentic_invocation": 1, "router_visible_attempts": [
            {"request_id": 1, "router_attempt": 1, "router_id": second_id, "key_label": "KEY_A", "model": "model",
             "usage": {"total_token_count": 15}},
            {"request_id": 1, "router_attempt": 2, "router_id": second_id, "key_label": "KEY_A", "model": "model",
             "usage": {"total_token_count": 15}},
        ]}]
        metrics = production_metrics({"tts_measurements": history}, usage=router_usage_snapshot(one))
        self.assertEqual(3, len(metrics["usage"]["records"]))
        self.assertEqual([router_identity(one), second_id, second_id], [item["router_id"] for item in metrics["usage"]["records"]])
        self.assertEqual([1, 1, 2], [item["router_attempt"] for item in metrics["usage"]["records"]])

    def test_router_cap_recovers_old_tts_attempt_without_deduping_equal_tokens(self):
        router = SimpleNamespace()
        usage = {"usage_metadata": {"total_token_count": 15}}
        for index in range(USAGE_RECORD_LIMIT + 3):
            record_router_usage(router, index + 1, 1, "KEY_A", "model", "tts", usage)
        snapshot = router_usage_snapshot(router)
        self.assertEqual(USAGE_RECORD_LIMIT, len(snapshot["records"]))
        self.assertEqual(3, snapshot["dropped"])
        attempts = [{"request_id": index, "router_attempt": 1, "router_id": snapshot["router_id"],
                     "model": "model", "key_label": "KEY_A", "usage": {"total_token_count": 15}} for index in (1, 4)]
        metrics = production_metrics({"tts_measurements": [{**empty_tts(), "router_visible_attempts": attempts}]}, usage=snapshot)
        records = metrics["usage"]["records"]
        self.assertEqual(USAGE_RECORD_LIMIT + 1, len(records))
        self.assertEqual(3, metrics["usage"]["dropped"])
        self.assertEqual([4, 1], [item["request_id"] for item in records if item["request_id"] in (1, 4)])
        self.assertEqual(1, records[-1]["request_id"])
        self.assertEqual(1, sum(item["request_id"] == 4 for item in records))

    def test_usage_snapshots_are_detached_from_later_router_writes_and_mutation(self):
        router = SimpleNamespace()
        details = [{"modality": "AUDIO", "token_count": 7}]
        record_router_usage(router, 1, 1, "KEY_A", "model", "tts", {"usage_metadata": {
            "total_token_count": 15, "prompt_tokens_details": details,
        }})
        snapshot = router_usage_snapshot(router)
        snapshot["records"][0]["usage"]["prompt_tokens_details"][0]["token_count"] = 99
        fresh = router_usage_snapshot(router)
        self.assertEqual(7, fresh["records"][0]["usage"]["prompt_tokens_details"][0]["token_count"])
        record_router_usage(router, 1, 1, "KEY_A", "model", "tts", {"usage_metadata": {"prompt_token_count": 10}})
        record_router_usage(router, 2, 1, "KEY_A", "model", "tts", {"usage_metadata": {"total_token_count": 20}})
        self.assertEqual(1, len(fresh["records"]))
        self.assertNotIn("prompt_token_count", fresh["records"][0]["usage"])
        latest = router_usage_snapshot(router)
        self.assertEqual(2, len(latest["records"]))
        self.assertEqual(10, latest["records"][0]["usage"]["prompt_token_count"])
        latest["records"][0]["usage"]["prompt_tokens_details"].clear()
        self.assertEqual(1, len(router_usage_snapshot(router)["records"][0]["usage"]["prompt_tokens_details"]))

    def test_production_snapshots_detach_timing_counters_and_usage(self):
        timing = {"production_seconds": 5, "stages": [{"name": "one", "seconds": 1}]}
        counters = {"writer_calls": {"DUO": 3}}
        usage = {"status": "partial", "records": [{"usage": {"prompt_tokens_details": [{"modality": "TEXT", "token_count": 5}]}}]}
        script = {"selection": {"metrics": counters}, "tts_measurements": [{**empty_tts(), "usage": {"total_token_count": 8}}]}
        metrics = production_metrics(script, timing=timing, usage=usage)
        timing["stages"][0]["seconds"] = 99
        counters["writer_calls"]["DUO"] = 99
        usage["records"][0]["usage"]["prompt_tokens_details"][0]["token_count"] = 99
        script["tts_measurements"][0]["usage"]["total_token_count"] = 99
        self.assertEqual(1, metrics["timing"]["stages"][0]["seconds"])
        self.assertEqual(3, metrics["logical_counters"]["writer_calls"]["DUO"])
        self.assertEqual(5, metrics["usage"]["records"][0]["usage"]["prompt_tokens_details"][0]["token_count"])
        self.assertEqual(8, metrics["usage"]["records"][1]["usage"]["total_token_count"])

    def test_equal_tokens_are_only_linked_to_the_same_observed_attempt(self):
        usage = {"total_token_count": 15}
        attempt = {"request_id": 1, "router_attempt": 1, "router_id": "router", "model": "model", "usage": usage}
        history = [{**empty_tts(), "usage": usage, "router_visible_attempts": [attempt]}]
        self.assertEqual(1, len(production_metrics({"tts_measurements": history})["usage"]["records"]))
        history[0]["usage"] = dict(usage)
        self.assertEqual(2, len(production_metrics({"tts_measurements": history})["usage"]["records"]))
        history[0]["router_visible_attempts"].append({**attempt, "router_attempt": 2, "usage": dict(usage)})
        self.assertEqual(3, len(production_metrics({"tts_measurements": history})["usage"]["records"]))

    def test_tts_contexts_are_isolated_across_concurrent_requests(self):
        router = SmartRouter()
        router._ordered_api_items = lambda: [("KEY_A", "fake")]
        barrier = threading.Barrier(3)

        class Models:
            def generate_content(self, model, contents, config):
                if model != "nested":
                    barrier.wait(timeout=5)
                tokens = {"tts-a": 11, "tts-b": 22, "other": 33, "nested": 44}[model]
                return SimpleNamespace(text="ok", usage_metadata={"total_token_count": tokens})

        router.clients = {"KEY_A": SimpleNamespace(models=Models())}
        records = {"a": tts_measurement("SOLO_FEMALE", [], 1), "b": tts_measurement("DUO", [], 2)}

        def call_tts(name):
            with tts_invocation(records[name]):
                result = router._make_request([f"tts-{name}"], name, None, lambda *_: None, profil="tts")
                if name == "a":
                    router._make_request(["nested"], "nested", None, lambda *_: None, profil="metin")
                return result

        with ThreadPoolExecutor(max_workers=3) as executor:
            a = executor.submit(call_tts, "a")
            b = executor.submit(call_tts, "b")
            other = executor.submit(router._make_request, ["other"], "other", None, lambda *_: None, profil="metin")
            self.assertEqual("KEY_A+tts-a", a.result(timeout=10)[1])
            self.assertEqual("KEY_A+tts-b", b.result(timeout=10)[1])
            self.assertEqual("KEY_A+other", other.result(timeout=10)[1])
        self.assertEqual(["tts-a"], [item["model"] for item in records["a"]["router_visible_attempts"]])
        self.assertEqual(["tts-b"], [item["model"] for item in records["b"]["router_visible_attempts"]])
        self.assertEqual(11, records["a"]["usage"]["total_token_count"])
        self.assertEqual(22, records["b"]["usage"]["total_token_count"])
        snapshot = router.usage_snapshot()
        self.assertEqual(4, len(snapshot["records"]))
        self.assertEqual(4, len({item["request_id"] for item in snapshot["records"]}))
        self.assertEqual({"tts-a": 1, "tts-b": 2}, {item["model"]: item["agentic_invocation"] for item in snapshot["records"] if item["profile"] == "tts"})
        self.assertTrue(all("agentic_invocation" not in item for item in snapshot["records"] if item["profile"] == "metin"))
        self.assertEqual({snapshot["router_id"]}, {item["router_id"] for item in snapshot["records"]})

    def test_observer_exceptions_do_not_change_tts_success_fallback_or_failure(self):
        router = SmartRouter.__new__(SmartRouter)
        router.istek_profili = lambda *_: _Noop()
        router._tts_kaydet = lambda *_: True
        calls = []

        def request(models, *_args):
            calls.append(models[0])
            if models[0] == "modern-fail":
                raise RuntimeError("real API failure")
            return _audio_response(), f"KEY_A+{models[0]}"

        router._make_request = request
        with patch("core.router.tts_response", side_effect=RuntimeError("observer response")), \
             patch("core.router.tts_wav_result", side_effect=RuntimeError("observer wav")), \
             patch("core.router.tts_failure", side_effect=RuntimeError("observer failure")), \
             patch("core.router.tts_api_phase", side_effect=RuntimeError("observer phase")), \
             patch("core.router.tts_wav_phase", side_effect=RuntimeError("observer wav phase")), \
             patch("core.router.SES_MODELLERI", ["modern-fail"]), patch("core.router.SES_LEGACY_MODELLERI", ["legacy"]):
            self.assertEqual((True, "KEY_A+legacy"), router.ses_uret(
                "Bir.", "Autonoe", "/tmp/not-written.wav", lambda *_: None,
                segments=[{"speaker": "female", "text": "Bir."}], single_part=True))
            self.assertEqual(["modern-fail", "legacy"], calls)
            calls.clear()
            self.assertEqual((True, "KEY_A+legacy"), router.coklu_ses_uret(
                "Bir.", [("Autonoe", "Autonoe"), ("Charon", "Charon")], "/tmp/not-written.wav", lambda *_: None,
                segments=[{"speaker": "Autonoe", "text": "Bir."}, {"speaker": "Charon", "text": "İki."}]))
            self.assertEqual(["modern-fail", "legacy"], calls)
            calls.clear()
            logs = []
            with patch("core.router.SES_LEGACY_MODELLERI", []):
                self.assertEqual((False, None), router.ses_uret("Bir.", "Autonoe", "/tmp/not-written.wav", logs.append,
                                                                segments=[{"speaker": "female", "text": "Bir."}], single_part=True))
            self.assertEqual(["modern-fail"], calls)
            self.assertTrue(any("real API failure" in item for item in logs))
            self.assertFalse(any("observer" in item for item in logs))

    def test_wav_bytes_and_real_wav_errors_survive_measurement_failures(self):
        router = SmartRouter.__new__(SmartRouter)
        router.istek_profili = lambda *_: _Noop()
        calls = []
        pcm = b"\x00\x01\x02\x03"

        def request(models, *_args):
            calls.append(models[0])
            if models[0] == "modern-fail":
                raise RuntimeError("real API failure")
            return _audio_response(audio=pcm), f"KEY_A+{models[0]}"

        router._make_request = request
        with tempfile.TemporaryDirectory() as directory:
            output = str(Path(directory) / "voice.wav")
            with patch("core.router.tts_api_phase", side_effect=RuntimeError("observer phase")), \
                 patch("core.router.tts_response", side_effect=RuntimeError("observer response")), \
                 patch("core.router.tts_wav_phase", side_effect=RuntimeError("observer wav phase")), \
                 patch("core.router.tts_wav_result", side_effect=RuntimeError("observer wav result")), \
                 patch("core.router.tts_failure", side_effect=RuntimeError("observer failure")), \
                 patch("core.router.SES_MODELLERI", ["modern-fail"]), patch("core.router.SES_LEGACY_MODELLERI", ["legacy"]):
                logs = []
                self.assertEqual((True, "KEY_A+legacy"), router.ses_uret(
                    "Bir.", "Autonoe", output, logs.append, segments=[{"speaker": "female", "text": "Bir."}], single_part=True))
            self.assertEqual(["modern-fail", "legacy"], calls)
            self.assertFalse(any("observer" in item for item in logs))
            with wave.open(output, "rb") as wav:
                self.assertEqual(1, wav.getnchannels())
                self.assertEqual(2, wav.getsampwidth())
                self.assertEqual(pcm, wav.readframes(wav.getnframes()))
            calls.clear()
            with patch("core.router.tts_wav_phase", side_effect=RuntimeError("observer wav phase")), \
                 patch("core.router.tts_wav_result", side_effect=RuntimeError("observer wav result")), \
                 patch("core.router.tts_failure", side_effect=RuntimeError("observer failure")), \
                 patch("core.router.wav_yaz", side_effect=OSError("real WAV failure")), \
                 patch("core.router.SES_MODELLERI", ["modern"]), patch("core.router.SES_LEGACY_MODELLERI", ["legacy"]):
                logs = []
                self.assertEqual((False, None), router.ses_uret(
                    "Bir.", "Autonoe", output, logs.append, segments=[{"speaker": "female", "text": "Bir."}], single_part=True))
            self.assertEqual(["modern"], calls)
            self.assertTrue(any("real WAV failure" in item for item in logs))
            self.assertFalse(any("observer" in item for item in logs))

    def test_router_observer_failures_do_not_replace_api_error_or_success(self):
        router = SmartRouter()
        router._ordered_api_items = lambda: [("KEY_A", "fake")]

        class Models:
            def generate_content(self, model, contents, config):
                if model == "fail":
                    raise RuntimeError("real API failure")
                return _audio_response({"total_token_count": 15})

        router.clients = {"KEY_A": SimpleNamespace(models=Models())}
        with patch("core.router.tts_router_attempt", side_effect=RuntimeError("observer attempt")), \
             patch("core.router.tts_router_result", side_effect=RuntimeError("observer result")), \
             patch("core.router.tts_router_usage", side_effect=RuntimeError("observer usage")), \
             patch("core.router.record_router_usage", side_effect=RuntimeError("observer global usage")), \
             patch("core.router.OVERLOAD_RETRY_ROUNDS", 0):
            with self.assertRaisesRegex(RuntimeError, "real API failure"):
                router._make_request(["fail"], "x", None, lambda *_: None, profil="tts")
            response, info = router._make_request(["ok"], "x", None, lambda *_: None, profil="tts")
            self.assertEqual("KEY_A+ok", info)
            self.assertEqual(15, response.usage_metadata["total_token_count"])

    def test_observer_context_exit_cannot_mask_production_exception(self):
        @contextmanager
        def broken_exit():
            yield
            raise RuntimeError("observer exit")

        with self.assertRaisesRegex(ValueError, "production body"):
            with diagnostic_context(broken_exit):
                raise ValueError("production body")
        with diagnostic_context(broken_exit):
            self.assertTrue(True)

    def test_agentic_measurement_failures_do_not_block_selected_tts(self):
        chosen = {"segments": [{"speaker": "female", "text": "Bir kısa cümle.", "tts_tag": ""}],
                  "yorum_tetikleyici_soru": "Sizce?"}
        critic = {"status": "approved", "approved": True, "score": 8, "evaluations": 1}
        picked = {"status": "approved", "selected": {"id": "SOLO-1-1", "mode": "SOLO_FEMALE", "script": chosen,
                  "writer_model": "fake", "critic": critic, "rhythm_check": {"passed": True}},
                  "decision": {"reason": "iyi"}, "candidates": [], "metrics": {}}
        with tempfile.TemporaryDirectory() as directory:
            output = str(Path(directory) / "voice.wav")

            def tts(_router, _script, _text, _voice, _log, path):
                Path(path).write_bytes(b"wav")
                return True, "KEY_A+tts", "SOLO_FEMALE"

            with patch("core.candidate_selection.select_candidates", return_value=picked), \
                 patch("core.agentic._istege_bagli_ajan", return_value=({}, "atlandi")), \
                 patch("core.agentic._hook_uret", return_value=({"kapak_basliklari": []}, [], True)), \
                 patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(4, 1, 999, 2.5, 5)), \
                 patch("core.agentic.gecici_ses_yolu", return_value=output), \
                 patch("core.agentic._duo_ses_veya_legacy_uret", side_effect=tts), \
                 patch("core.agentic._ses_sure_uyumlu_mu", return_value=(True, 30, 1)), \
                 patch("core.agentic._metadata_arka_planda_baslat", return_value=None), \
                 patch("core.agentic._metadata_sonucu_al", return_value={}), \
                 patch("core.agentic.tts_measurement", side_effect=RuntimeError("observer measurement")), \
                 patch("core.agentic.tts_invocation", side_effect=RuntimeError("observer context")), \
                 patch("core.agentic.tts_result", side_effect=RuntimeError("observer result")), \
                 patch("core.agentic.wav_duration", side_effect=RuntimeError("observer duration")):
                result = agentic.agentic_icerik_uretimi(object(), {}, {}, {}, 30, "dengeli", "Autonoe",
                                                        lambda *_: None, baglam={"dual_format_selection": True})
            self.assertTrue(result[4])
            self.assertEqual("KEY_A+tts", result[5])
            self.assertEqual(output, result[7])
            self.assertEqual(1, len(result[3]["tts_measurements"]))
            self.assertEqual(0, result[3]["tts_selected_index"])
            self.assertEqual("unknown", result[3]["tts_measurements"][0]["status"])

    def test_subtitle_observer_failure_keeps_measured_speech(self):
        with patch("core.altyazi._wav_tepe_db", return_value=-3), \
             patch("core.altyazi._ffmpeg_stderr", return_value="silence_start: 0.2\nsilence_end: 0.4"), \
             patch("core.altyazi.remember_silence", side_effect=RuntimeError("observer")):
            speech, silence = konusma_araliklari("/tmp/not-written.wav", 1.0)
        self.assertEqual([(0.0, 0.2), (0.4, 1.0)], speech)
        self.assertEqual([(0.2, 0.4)], silence)

    def test_explicit_unselected_tts_is_not_replaced_by_matching_model(self):
        first = {**empty_tts(), "status": "succeeded", "model_key": "KEY_A+model"}
        script = {"tts_measurements": [first], "tts_selected_index": None}
        metrics = production_metrics(script, tts_model="KEY_A+model", tts_success=True)
        self.assertIsNone(metrics["tts_selected_index"])
        self.assertEqual("not_selected", metrics["tts"]["selection_status"])
        script["tts_selected_index"] = 99
        metrics = production_metrics(script, tts_model="KEY_A+model", tts_success=True)
        self.assertIsNone(metrics["tts_selected_index"])
        self.assertEqual("invalid_index", metrics["tts"]["selection_status"])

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
