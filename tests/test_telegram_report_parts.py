import os
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from telegram import telegram_pipeline_worker as worker


def test_final_report_parts_are_numbered_lossless_and_within_limit():
    text = ("Türkçe 😀 içerik\n" * 1200) + "son satır"
    sent = []
    with patch.object(worker, "edit_message", side_effect=lambda _, part: sent.append(part)), \
         patch.object(worker, "send_message", side_effect=lambda part: sent.append(part)):
        worker._send_final_report(42, text)
    assert len(sent) > 3
    assert all(len(part.encode("utf-16-le")) // 2 <= 4096 for part in sent)
    bodies = []
    for index, part in enumerate(sent, 1):
        header, body = part.split("\n", 1)
        assert header == f"{index}/{len(sent)}"
        bodies.append(body)
    assert "".join(bodies) == text


def test_report_send_failure_is_propagated():
    with patch.object(worker, "edit_message"), \
         patch.object(worker, "send_message", side_effect=RuntimeError("send failed")):
        with pytest.raises(RuntimeError, match="send failed"):
            worker._send_final_report(42, "a" * 10000)


def test_report_does_not_discard_warnings():
    warnings = [f"uyarı {i}" for i in range(20)]
    assert all(item in worker._final_report({}, warnings, [], {}, "dengeli") for item in warnings)
    assert all(item in worker._text_final_report({}, warnings, [], {}, "dengeli", {}) for item in warnings)


def test_oversized_message_is_rejected_instead_of_truncated():
    with patch.object(worker.requests, "post") as post:
        with pytest.raises(ValueError):
            worker.send_message("😀" * 2049)
        post.assert_not_called()


@pytest.mark.parametrize("asset", ["caption", "threads"])
@pytest.mark.parametrize("flags,expected", [
    ({"truncated": False, "incomplete": False}, "Kısaltma yok"),
    ({"truncated": True, "incomplete": False}, "Cümle sınırında kısaltıldı"),
    ({"truncated": True, "incomplete": True}, "Metin tamamlanmadan kesildi"),
])
def test_social_truncation_reports_real_diagnostics(asset, flags, expected):
    result = {"social_output_diagnostics": {asset: flags}}
    assert expected in "\n".join(worker._social_provenance_lines(result))


def test_missing_social_diagnostics_are_not_claimed_intact():
    assert "Kısaltma yok" not in "\n".join(worker._social_provenance_lines({
        "social_output_diagnostics": {"threads": {}}
    }))


def test_text_report_build_error_does_not_abort_completed_pipeline():
    class Log:
        def __call__(self, _message):
            pass

        def close_stage(self):
            pass

        def flush_progress(self):
            pass

        def finish_timing(self, _status):
            pass

    documents = []
    log = Log()
    result = {"qa_pass": True, "qa_result": {"overall": "PASS"}}
    with patch.object(worker, "send_message", return_value={"result": {"message_id": 1}}), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "tone", log, lambda *args: None)), \
         patch.object(worker, "metin_pipeline_calistir", return_value=result), \
         patch.object(worker, "_text_final_report", side_effect=ValueError("report error")), \
         patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *_: documents.append(doc)):
        worker.process_text("Örnek")
    assert documents[0]["qa_pass"] is True
    assert documents[0]["telegram_delivery_status"]["final_report"] == "failed"

def test_report_pages_keep_headings_and_sections_together():
    text = "📊 RAPOR\n📌 ÖZET\nözet\n\n📚 KALİTE\n" + ("kalite satırı\n" * 300) + "\n🎬 MEDYA\nmedya"
    pages = worker._telegram_report_parts(text, limit=700)
    assert len(pages) >= 2
    reconstructed = []
    for header, body in pages:
        assert len((header + body).encode("utf-16-le")) // 2 <= 700
        reconstructed.append(body)
    joined = "\n\n".join(reconstructed)
    assert "📌 ÖZET" in joined
    assert "📚 KALİTE" in joined
    assert "🎬 MEDYA" in joined
    assert "kalite satırı" in joined


def test_production_health_report_includes_stage_time_and_observed_usage():
    lines = worker._production_metric_lines({
        "production_metrics": {
            "timing": {"production_seconds": 12, "wall_time_seconds": 15,
                       "stages": [{"name": "Forensic", "seconds": 3.5}]},
            "selected_format": "SOLO_FEMALE", "segment_count": 2,
            "tts": {"status": "succeeded", "model": "model-x", "api_seconds": 4,
                    "wav_preparation_seconds": 1, "wav_duration_seconds": 8,
                    "tts_part_count": 1, "fallback": {"status": "not_attempted"}},
            "wav_silence": {}, "usage": {"status": "partial", "sdk_internal_retries": None,
                "records": [{"profile": "research", "model": "model-y",
                             "usage": {"total_token_count": 123}}]},
            "cost": {"status": "unknown"}
        }
    })
    joined = "\n".join(lines)
    assert "Forensic: 3.50s" in joined
    assert "Model çağrıları: 1 gözlenen" in joined
    assert "token: 123" in joined
    assert "SDK içi otomatik tekrarlar: bilinmiyor" in joined

def test_duplicate_diagnostics_are_counted_not_silently_dropped():
    lines = worker._deduplicate_report_lines(["timeout", "timeout", "429", "timeout"])
    assert lines == ["timeout (tekrar: 3)", "429"]

def test_stage_progress_edits_existing_message_without_sending_new_messages():
    with patch.object(worker, "edit_message") as edit, patch.object(worker, "send_message") as send:
        _, _, _, _, _, log, _ = worker._setup_env(worker.PIPELINE_STEPS, 77)
        log.stage("writer", "done")
        log.flush_progress()
        edit.assert_called_once()
        assert edit.call_args.args[0] == 77
        send.assert_not_called()

def test_delivery_report_refresh_never_creates_pages_after_assets():
    logs = []
    with patch.object(worker, "_telegram_report_parts", return_value=[("1/2\n", "first"), ("2/2\n", "second")]), \
         patch.object(worker, "edit_message") as edit, \
         patch.object(worker, "send_message") as send:
        worker._update_final_report([42], "updated", log=logs.append)
    edit.assert_called_once_with(42, "1/2\nfirst")
    send.assert_not_called()
    assert any("yeni sayfa gönderilmedi" in line for line in logs)


def test_report_warning_count_excludes_media_diagnostics_and_counts_unique_warnings():
    report = worker._final_report(
        {}, ["📐 ölçüm teşhisi", "⚠️ gerçek uyarı", "⚠️ gerçek uyarı"], [],
        {"sync_note": "📐 ölçüm teşhisi"}, "dengeli",
    )
    assert "⚠️ Uyarı: 1" in report
    assert "gerçek uyarı (tekrar: 2)" in report
    assert report.count("ölçüm teşhisi") == 1  # sync summary remains; duplicate media section is removed
    assert "🎥 MEDYA TEŞHİSİ" not in report


def test_numbered_pipeline_steps_follow_actual_stage_results():
    status = {}
    worker._sync_pipeline_step_status(status, {
        "candidates": {"status": "done"},
        "writer": {"status": "done"},
        "critic": {"status": "done"},
        "caption": {"status": "done"},
        "threads": {"status": "warning"},
        "qa": {"status": "failed"},
        "tts": {"status": "skipped"},
        "wav": {"status": "skipped"},
        "cover": {"status": "done"},
        "render": {"status": "done"},
        "media": {"status": "done"},
    })
    assert status[3] == "🟢"
    assert status[4] == "🟢"
    assert status[5] == "⚠️"
    assert status[6] == "🔴"
    assert status[7] == "⏭️"
    assert status[8] == "🟢"


def test_report_section_splitter_does_not_split_detail_rows_by_emoji():
    sections = worker._report_sections([
        "🎬 MEDYA VE TESLİMAT",
        "📦 Final video: 20 MB",
        "⏱️ Üretim: 12s",
        "⚠️ UYARILAR",
        "• gerçek uyarı",
    ])
    assert len(sections) == 2
    assert "📦 Final video: 20 MB" in sections[0]
    assert "⏱️ Üretim: 12s" in sections[0]


def test_content_report_does_not_repeat_full_caption_or_threads_text():
    report = "\n".join(worker._content_report_lines({
        "qa_pass": True,
        "reels_aciklamasi": "uzun caption metni",
        "threads_aciklamasi": "uzun threads metni",
    }))
    assert "uzun caption metni" not in report
    assert "uzun threads metni" not in report
    assert "Caption: üretildi" in report
    assert "Threads: üretildi" in report


def test_compact_report_lines_truncate_at_word_boundary():
    result = worker._compact_report_lines(["Başlangıç çok uzun kelime devam"], max_chars=20)
    assert result == ["Başlangıç çok uzun…"]


def test_qa_fail_overrides_successful_stage_execution_in_numbered_steps():
    status = {}
    worker._sync_pipeline_step_status(
        status, {"qa": {"status": "done"}}, qa_pass=False,
    )
    assert status[6] == "🔴"


def test_telegram_delivery_failure_is_not_duplicated_as_general_warning():
    report = worker._final_report(
        {}, ["⚠️ Telegram teslimat başarısız (Telegram video): RuntimeError: 413"],
        ["Telegram video: RuntimeError: 413"], {}, "dengeli",
    )
    assert "⚠️ Uyarı: 0" in report
    assert "❌ Hata: 1" in report
    assert report.count("RuntimeError: 413") == 1


def test_send_final_report_keeps_partial_page_ids_when_a_later_page_fails():
    captured_ids = []

    def fail_second_page(_text):
        raise RuntimeError("Telegram second page failed")

    with patch.object(worker, "_telegram_report_parts", return_value=[
        ("1/2\\n", "first page"),
        ("2/2\\n", "second page"),
    ]), patch.object(worker, "edit_message") as edit, patch.object(
        worker, "send_message", side_effect=fail_second_page,
    ):
        with pytest.raises(RuntimeError, match="second page failed"):
            worker._send_final_report(
                42, "report",
                on_page_sent=captured_ids.append,
            )

    edit.assert_called_once_with(42, "1/2\\nfirst page")
    assert captured_ids == [42]
