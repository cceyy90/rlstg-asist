"""Failure diagnostics are written atomically without changing pipeline results."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from telegram.telegram_pipeline_worker import (
    _duo_quality_lines,
    _extract_media_lines,
    _final_report,
    _production_metric_lines,
    _pipeline_result_document,
    _qa_final_label,
    _telegram_text_chunks,
    _text_final_report,
    _write_pipeline_result,
    process_text,
)


class _TestWorkerLog:
    def __init__(self):
        self.messages = []

    def __call__(self, message):
        self.messages.append(str(message))

    def close_stage(self):
        pass

    def flush_progress(self):
        pass

    def finish_timing(self, _status="SUCCESS"):
        pass


class PipelineResultDiagnosticsTests(unittest.TestCase):
    def test_audio_tts_media_diagnostic_does_not_claim_video_fps(self):
        lines = _extract_media_lines([
            "📐 INPUT: 1080x1920 | 30.000 FPS | 32.03s | 🎧 44100 Hz / 2ch / aac",
            "📐 TTS 1.30x SONRASI: ? | ? FPS | 38.13s | 🎧 48000 Hz / 1ch / pcm_s16le",
        ])
        self.assertIn("📐 INPUT: 1080x1920 | 30.000 FPS", lines[0])
        self.assertIn("TTS 1.30x SONRASI: N/A (ses dosyası) | 38.13s", lines[1])
        self.assertNotIn("? FPS", lines[1])

    def test_tts_part_metric_is_labeled_as_speech_blocks(self):
        result = {
            "production_metrics": {
                "timing": {}, "selected_format": "DUO", "segment_count": 6,
                "tts": {"tts_part_count": 6}, "wav_silence": {},
                "usage": {}, "cost": {},
            },
        }
        lines = _production_metric_lines(result)
        self.assertIn("konuşma bloğu: 6", lines[0])
        self.assertNotIn("TTS Part:", lines[0])

    def test_unverified_qa_and_critic_reasons_are_visible_in_reports(self):
        unavailable = {
            "overall": "PASS", "qa_pass": True,
            "qa_result": {
                "overall": "FAIL", "qa_unavailable": True,
                "qa_error_type": "parse_error", "reason": "JSONDecodeError",
            },
        }
        self.assertEqual("FAIL (QA doğrulanamadı: parse_error)", _qa_final_label(unavailable))
        video_report = _final_report({}, [], [], unavailable, "dengeli")
        text_report = _text_final_report({}, [], [], unavailable, "dengeli", {})
        for report in (video_report, text_report):
            self.assertIn("QA final: FAIL (QA doğrulanamadı: parse_error)", report)
            self.assertIn("Final QA doğrulanamadı (parse_error): JSONDecodeError", report)

        critic_failed = {
            "qa_pass": False,
            "qa_result": {
                "overall": "FAIL", "critic_status": "rejected",
                "critic_check": "FAIL: Critic kalite onayı yok (rejected:rejected_after_revision).",
            },
        }
        self.assertIn("rejected_after_revision", _final_report({}, [], [], critic_failed, "dengeli"))
        self.assertIn("rejected_after_revision", _text_final_report({}, [], [], critic_failed, "dengeli", {}))

    def test_duo_candidate_diagnostics_are_in_json_and_readable_final_report(self):
        duo_script = {
            "status": "quality_failed",
            "contract": {"mode": "DUO"},
            "candidate_diagnostics": [{
                "candidate_number": 3,
                "writer_result": "received",
                "revision_feedback": "Önceki eleştiriyi düzelt.",
                "rhythm_check": {"passed": True, "turn_count": 8,
                                 "single_sentence_ratio": 0.5, "alternation_ratio": 0.4},
                "critic_called": True,
                "critic": {
                    "status": "rejected", "reason": "critical_dimension_failed", "score": 6,
                    "dimensions": {"payoff": {"score": 3, "reason": "Final vaat karşılanmadı."}},
                    "dimension_failures": [{"dimension": "payoff", "score": 3,
                                             "reason": "Final vaat karşılanmadı."}],
                    "feedback": "Final vaadi doğrulanmış içerikle tamamla.",
                },
                "decision": "rejected", "rejection_reason": "rejected_after_revision",
            }],
            "critic": {"status": "rejected", "reason": "rejected_after_revision", "score": 6,
                       "feedback": "Final vaadi doğrulanmış içerikle tamamla."},
            "quality_failure": {"reason": "rejected_after_revision", "target": "DUO_SCRIPT_FAIL"},
        }
        result = {"duo_script": duo_script, "pipeline_state": {"duo_script": duo_script}}
        document = _pipeline_result_document("video.mp4", "teknik", result=result)
        self.assertEqual(3, document["duo_quality_diagnostics"]["candidates"][0]["candidate_number"])
        self.assertEqual("rejected_after_revision", document["duo_quality_diagnostics"]["final_critic"]["reason"])
        self.assertIn("rejected_after_revision", _final_report({}, [], [], result, "dengeli"))
        self.assertIn("Final vaat karşılanmadı", "\n".join(_duo_quality_lines(result)))
        solo_document = _pipeline_result_document(
            "video.mp4", "teknik",
            result={"duo_script": {"contract": {"mode": "SOLO_FEMALE"}, "critic": {"score": 4}}},
        )
        self.assertNotIn("duo_quality_diagnostics", solo_document)

    def test_failure_document_keeps_useful_context_and_status(self):
        result = {
            "final_video": "",
            "editorial_brief": {
                "selected_story_category": "fiyat_deger",
                "_runtime_priority_audit": {"status": "aligned"},
            },
            "pipeline_state": {"reels_state": {"turkiye_ilgi_kancasi": "Doğrulanmış sinyal."}},
            "seslendirme_metni": "Örnek metin.",
            "qa_result": {"overall": "FAIL"},
            "qa_pass": False,
        }
        document = _pipeline_result_document(
            "video.mp4", "teknik", result=result,
            warnings=["uyarı"], errors=["render başarısız"],
            run_status="no_final_video", video_note="analiz notu",
        )

        self.assertEqual(document["run_status"], "no_final_video")
        self.assertEqual(document["selected_story_category"], "fiyat_deger")
        self.assertEqual(document["turkiye_ilgi_kancasi"], "Doğrulanmış sinyal.")
        self.assertEqual(document["qa"]["overall"], "FAIL")
        self.assertEqual(document["errors"], ["render başarısız"])
        self.assertEqual(document["video_note"], "analiz notu")

    def test_result_json_is_written_atomically_and_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline_result.json"
            logs = []
            document = {"run_status": "pipeline_error", "errors": ["örnek"], "unicode": "ş"}

            self.assertTrue(_write_pipeline_result(document, logs.append, path=path))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), document)
            self.assertEqual(logs, [])
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_write_failure_does_not_leave_a_partial_document_or_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline_result.json"
            path.write_text("previous result", encoding="utf-8")
            logs = []

            with patch("telegram.telegram_pipeline_worker.os.replace", side_effect=OSError("disk error")):
                self.assertFalse(_write_pipeline_result({"new": True}, logs.append, path=path))

            self.assertEqual(path.read_text(encoding="utf-8"), "previous result")
            self.assertEqual(list(Path(directory).iterdir()), [path])
            self.assertEqual(len(logs), 1)
            self.assertIn("tanı dosyası yazılamadı", logs[0])

    def test_text_document_keeps_existing_social_fields(self):
        document = _pipeline_result_document(
            "text", "dengeli", result={"kapak_basliklari": [{"ust": "BAŞLIK"}]},
            caption="Caption", threads="Threads", run_status="success",
        )
        self.assertEqual(document["source"], "text")
        self.assertEqual(document["caption"], "Caption")
        self.assertEqual(document["threads"], "Threads")
        self.assertEqual(document["title_options"][0]["ust"], "BAŞLIK")
        self.assertEqual(document["run_status"], "success")

    def test_telegram_update_id_is_safely_recorded_for_traceability(self):
        document = _pipeline_result_document(
            "text", "dengeli", result={}, telegram_update_id=987654321,
        )
        self.assertEqual(document["telegram_update_id"], "987654321")

        invalid = _pipeline_result_document("text", "dengeli", result={}, telegram_update_id="not-an-id")
        self.assertNotIn("telegram_update_id", invalid)

    def test_long_telegram_text_is_split_without_loss_or_oversize_parts(self):
        text = ("Birinci satır uzun içerik.\n" * 250) + ("son " * 500)

        chunks = _telegram_text_chunks(text, limit=256)

        self.assertTrue(chunks)
        self.assertTrue(all(len(chunk) <= 256 for chunk in chunks))
        self.assertEqual("".join(chunks), text)

    def test_text_mode_delivers_outputs_independently_and_records_status(self):
        with tempfile.TemporaryDirectory() as directory:
            wav_path = Path(directory) / "tts.wav"
            wav_path.write_bytes(b"RIFF-test-wave")
            result = {
                "reels_aciklamasi": "Instagram caption metni.",
                "reels_hashtagleri": ["#otomobil", "#otoXtra"],
                "threads_aciklamasi": "Threads fikri.",
                "kapak_basliklari": [{"ust": "FİYAT ŞOKU", "alt": "Gerçek kullanım hesabı"}],
                "seslendirme_metni": "Bu örnek seslendirme metnidir.",
                "ses_modu": "SOLO_FEMALE",
                "ses_modu_sesi": "Autonoe",
                "ses_basarili": True,
                "ses_dosyasi": str(wav_path),
                "qa_result": {"overall": "PASS"},
                "qa_pass": True,
            }
            sent_messages = []
            edited_reports = []
            written_documents = []
            worker_log = _TestWorkerLog()

            def fake_send_message(text):
                text = str(text)
                if "Metin alındı, text-only pipeline" in text:
                    return {"result": {"message_id": 123}}
                sent_messages.append(text)
                if "Threads fikri." in text:
                    raise RuntimeError("Threads teslimatı başarısız")
                return {"ok": True}

            with patch("telegram.telegram_pipeline_worker.SmartRouter", return_value=object()), \
                 patch("telegram.telegram_pipeline_worker._setup_env", return_value=(
                     {}, [], [], "dengeli", "balanced", worker_log, lambda *_args, **_kwargs: None,
                 )), \
                 patch("telegram.telegram_pipeline_worker.metin_pipeline_calistir", return_value=result), \
                 patch("telegram.telegram_pipeline_worker.send_message", side_effect=fake_send_message), \
                 patch("telegram.telegram_pipeline_worker.send_document", return_value={"ok": True}) as send_document, \
                 patch("telegram.telegram_pipeline_worker.edit_message", side_effect=lambda _id, text: edited_reports.append(text)), \
                 patch("telegram.telegram_pipeline_worker._write_pipeline_result", side_effect=lambda document, *_a, **_kw: written_documents.append(document)):
                process_text("BYD örnek metin")

            self.assertTrue(any("Instagram caption metni." in item and "#otoXtra" in item for item in sent_messages))
            self.assertTrue(any("KAPAK BAŞLIĞI ALTERNATİFLERİ" in item for item in sent_messages))
            self.assertTrue(any("Bu örnek seslendirme metnidir." in item for item in sent_messages))
            self.assertEqual(send_document.call_count, 1)
            self.assertEqual(len(edited_reports), 2)
            self.assertIn("TEXT-ONLY PIPELINE RAPORU", edited_reports[-1])
            self.assertIn("8/8", edited_reports[-1])

            document = written_documents[0]
            self.assertEqual(document["run_status"], "telegram_delivery_error")
            self.assertEqual(document["telegram_delivery_status"]["caption"], "delivered")
            self.assertEqual(document["telegram_delivery_status"]["title_options"], "delivered")
            self.assertEqual(document["telegram_delivery_status"]["threads"], "failed")
            self.assertEqual(document["telegram_delivery_status"]["voiceover"], "delivered")
            self.assertEqual(document["telegram_delivery_status"]["tts_wave"], "delivered")
            self.assertIn("Bu örnek seslendirme metnidir.", document["voiceover"])
            self.assertTrue(document["tts_wave_ready"])
            self.assertNotIn(str(wav_path), json.dumps(document, ensure_ascii=False))


    def test_selected_content_mode_is_first_report_detail_for_video_and_text(self):
        labels = {
            "eglence": "🎭 Eğlence Ağırlıklı",
            "dengeli": "⚖️ Dengeli",
            "bilgi": "🧠 Bilgi Ağırlıklı",
            "teknik": "📊 Teknik / Detaylı",
        }
        for tone_key, label in labels.items():
            video = _final_report({}, [], [], {}, tone_key)
            text = _text_final_report({}, [], [], {}, tone_key, {})
            expected = f"🎯 Seçilen içerik modu: {label}"
            for report in (video, text):
                lines = report.splitlines()
                self.assertEqual(lines[1], expected)
                self.assertLess(lines.index(expected), lines.index("📌 ÜRETİM ÖZETİ"))
            self.assertEqual(text.count(expected), 1)
            self.assertNotIn("🎯 İçerik tonu:", text)


if __name__ == "__main__":
    unittest.main()
