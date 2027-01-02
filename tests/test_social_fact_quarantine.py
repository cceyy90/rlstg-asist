"""Asset-level social QA quarantine, including the real Telegram delivery paths."""
import os
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import pipeline
from telegram import telegram_pipeline_worker as worker


class _Log:
    def __init__(self):
        self.messages = []

    def __call__(self, message):
        self.messages.append(str(message))

    def close_stage(self):
        pass

    def flush_progress(self):
        pass

    def finish_timing(self, *_args):
        pass


def _run_loop(tmp_path, qa_responses, *, caption_model="m-caption", thread_model="m-threads", real_qa=False):
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF-fake-wav")
    calls = []
    def agentic(*args, **kwargs):
        calls.append(kwargs)
        return (
            {"seslendirme_metni": "Güvenli seslendirme."}, "writer",
            {"mode": "SOLO_FEMALE"}, {"contract": {"mode": "SOLO_FEMALE"}, "critic": {}},
            True, "tts", "SOLO_FEMALE", str(wav),
            {"reels_aciklama": "Reddedilebilen caption", "reels_hashtag": ["oto"]},
        )
    logs = []
    responses = iter(qa_responses)
    class FakeRouter:
        def metin_uret(self, *_args, **_kwargs):
            return dict(next(responses)), "fake"
    qa_patch = (nullcontext() if real_qa else
                patch.object(pipeline, "_qa_calistir", side_effect=lambda *a, **k: (dict(next(responses)), "fake")))
    with patch.object(pipeline, "agentic_icerik_uretimi", side_effect=agentic), \
         patch.object(pipeline, "_critic_kayitli_onay_gecerli_mi", return_value=True), \
         qa_patch, \
         patch.object(pipeline, "_caption_calistir", return_value=(
             {"reels_aciklamasi": "Yenilenmiş caption", "reels_hashtagleri": ["oto"]}, caption_model)), \
         patch.object(pipeline, "_threads_calistir", return_value=(
             {"threads_aciklamasi": "Güvenli Threads"}, thread_model)):
        result = pipeline._qa_regeneration_loop(
            FakeRouter(), {}, {}, {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
        )
    return result, calls, logs


def _failure(check, reason, targets=None):
    return {"overall": "FAIL", "regeneration_targets": targets or ["FACT_FAIL"], check: f"FAIL: {reason}"}


def _quarantines(result):
    return result[10].get("social_asset_status", {})


@pytest.mark.parametrize("check,alias", [
    ("fact_check", "FACT_FAIL"), ("model_check", "MODEL_FAIL"),
    ("video_check", "VIDEO_FAIL"), ("current_data_check", "CURRENT_DATA_FAIL"),
])
@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_persistent_factual_rejection_quarantines_only_asset(tmp_path, check, alias, asset):
    fail = _failure(check, f"{asset} metninde doğrulanmamış fiyat var", [alias])
    result, calls, _ = _run_loop(tmp_path, [fail] * 3)
    assert result[14] is True  # valid core may render; not an overall QA PASS
    assert result[10]["overall"] == "FAIL"
    assert result[10]["overall_model"] == "FAIL"
    assert result[10]["quarantined_targets"] == [f"{asset.upper()}_FAIL"]
    assert not result[10].get("social_nonblocking_fallback")
    assert set(_quarantines(result)) == {asset}
    assert _quarantines(result)[asset]["status"] == "QUARANTINE_ASSET"
    assert _quarantines(result)[asset]["checks"] == [check]
    assert result[8]["reels_aciklamasi"] == ("" if asset == "caption" else "Reddedilebilen caption")
    assert result[9]["threads_aciklamasi"] == ("" if asset == "threads" else "Güvenli Threads")
    assert len(calls) == 1  # no extra TTS/agentic production
    assert result[11] == 2


def test_simultaneous_caption_and_threads_fact_rejections_quarantine_both_without_blocking_core(tmp_path):
    qa = _failure(
        "fact_check", "caption ve Threads içinde doğrulanmamış fiyat var", ["FACT_FAIL"],
    )
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)

    assert result[14] is True
    assert result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption", "threads"}
    assert result[8]["reels_aciklamasi"] == ""
    assert result[9]["threads_aciklamasi"] == ""
    assert len(calls) == 1


def test_mixed_caption_fact_and_threads_quality_only_quarantines_caption(tmp_path):
    qa = _failure("fact_check", "caption içinde yanlış fiyat var", ["FACT_FAIL", "THREADS_FAIL"])
    qa["threads_check"] = "FAIL: 280 karakter altında"
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and set(_quarantines(result)) == {"caption"}
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert len(calls) == 1


@pytest.mark.parametrize("qa", [
    {"overall": "FAIL", "regeneration_targets": ["CAPTION_FAIL"], "caption_check": "FAIL: 600 karakter altında"},
    {"overall": "FAIL", "regeneration_targets": ["CAPTION_FAIL"], "caption_check": "FAIL: caption üslup robotik"},
    {"overall": "FAIL", "regeneration_targets": ["TONE_FAIL"], "tone_check": "FAIL: caption üslubu robotik"},
])
def test_quality_only_keeps_warning_path_without_new_voice(tmp_path, qa):
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert not _quarantines(result)
    assert result[8]["reels_aciklamasi"] == "Yenilenmiş caption"
    assert len(calls) == 1


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_factual_reject_in_social_check_is_not_just_quality(tmp_path, asset):
    qa = _failure(f"{asset}_check", f"{asset} içinde yanlış bilgi var", [f"{asset.upper()}_FAIL"])
    result, _, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {asset}


def test_unverified_after_regen_does_not_clear_social_fact_rejection(tmp_path):
    fail = _failure("fact_check", "caption metninde doğrulanmamış fiyat var")
    # An overall PASS without the previously failing check is not evidence that
    # the rejected asset's new/fallback text was actually checked.
    result, calls, _ = _run_loop(tmp_path, [fail, {"overall": "PASS", "regeneration_targets": []}],
                                  caption_model="local-fallback")
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}
    assert result[8]["reels_aciklamasi"] == ""
    assert len(calls) == 1


def test_explicit_fact_pass_after_regen_releases_the_asset(tmp_path):
    fail = _failure("fact_check", "caption içinde doğrulanmamış fiyat var")
    passed = {"overall": "PASS", "regeneration_targets": [],
              "fact_check": "PASS: caption fiyatı Fact Lock ile uyumlu"}
    result, calls, _ = _run_loop(tmp_path, [fail, passed])
    assert result[14] and result[10]["overall"] == "PASS"
    assert not _quarantines(result)
    assert result[8]["reels_aciklamasi"] == "Yenilenmiş caption"
    assert len(calls) == 1


def test_ambiguous_social_scope_uses_hint_but_never_ignores_fact_code(tmp_path):
    fail = _failure("fact_check", "doğrulanmamış fiyat var", ["FACT_FAIL", "CAPTION_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [fail] * 3)
    assert result[14] and set(_quarantines(result)) == {"caption"}
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert len(calls) == 1


def test_ambiguous_social_check_is_quarantined_not_silently_passed(tmp_path):
    qa = _failure("caption_check", "açıklama yeniden yazılmalı", ["CAPTION_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and set(_quarantines(result)) == {"caption"}
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert len(calls) == 1


def test_qa_unavailable_after_social_only_regen_preserves_core_and_other_asset(tmp_path):
    qa = _failure("fact_check", "caption içinde doğrulanmamış fiyat var")
    unavailable = {"overall": "FAIL", "qa_unavailable": True, "qa_error_type": "api_error", "regeneration_targets": []}
    result, calls, _ = _run_loop(tmp_path, [qa, unavailable, unavailable])
    assert result[14] and result[10]["core_qa_from_previous_round"]
    assert result[10]["qa_unavailable"] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert len(calls) == 1


def test_core_and_social_factual_rejection_does_not_unblock_core(tmp_path):
    qa = _failure("fact_check", "seslendirme ve caption içinde uydurma fiyat var")
    result, _, _ = _run_loop(tmp_path, [qa, qa])
    assert result[14] is False
    assert result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}


@pytest.mark.parametrize("asset", ["caption", "threads"])
@pytest.mark.parametrize("value", ["", "REDDEDİLMİŞ METİN"])
def test_ensure_social_never_regenerates_quarantined_asset(asset, value):
    result = {"qa_pass": True, "reels_aciklamasi": "Güvenli caption", "reels_hashtagleri": ["oto"],
              "threads_aciklamasi": "Güvenli Threads", "qa_result": {"social_asset_status": {
                  asset: {"status": "QUARANTINE_ASSET", "checks": ["fact_check"]}}}}
    result["reels_aciklamasi" if asset == "caption" else "threads_aciklamasi"] = value
    warnings = []
    with patch("core.social_fallbacks.caption_fallback", side_effect=AssertionError("fallback forbidden")), \
         patch("core.social_fallbacks.threads_fallback", side_effect=AssertionError("fallback forbidden")):
        caption, hashtags, threads = worker._ensure_social_outputs(result, warnings)
    assert "gönderilmedi" in " ".join(warnings)
    if asset == "caption":
        assert (caption, hashtags, threads) == ("", [], "Güvenli Threads")
    else:
        assert (caption, hashtags, threads) == ("Güvenli caption", ["oto"], "")


def _delivery_result(asset, final_path=None):
    return {"final_video": str(final_path or ""), "reels_aciklamasi": "YASAK CAPTION",
            "reels_hashtagleri": ["oto"], "threads_aciklamasi": "YASAK THREADS" if asset == "threads" else "Güvenli Threads",
            "seslendirme_metni": "Güvenli senaryo", "ses_modu": "SOLO_FEMALE", "qa_pass": True,
            "qa_result": {"overall": "FAIL", "social_asset_status": {asset: {"status": "QUARANTINE_ASSET", "checks": ["fact_check"]}}}}


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_video_worker_really_sends_video_and_only_safe_social(tmp_path, asset):
    video, final = tmp_path / "in.mp4", tmp_path / "out.mp4"
    video_captions = []
    video.write_bytes(b"test-video")
    final.write_bytes(b"test-final")
    result = _delivery_result(asset, final)
    if asset == "threads":
        result["reels_aciklamasi"] = "Güvenli caption"
    sent, reports, documents = [], [], []
    logger = _Log()
    def send(text):
        if "pipeline başlatılıyor" in str(text):
            return {"result": {"message_id": 1}}
        sent.append(str(text))
        return {"ok": True}
    with patch.object(worker, "send_message", side_effect=send), \
         patch.object(worker, "edit_message", side_effect=lambda _id, text: reports.append(text)), \
         patch.object(worker, "send_video", side_effect=lambda path, caption: (video_captions.append(caption), sent.append("VIDEO:" + Path(path).name))), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "video_duration", return_value=10), \
         patch.object(worker, "_gemini_analiz_girdisi", return_value=(None, {})), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
         patch.object(worker, "pipeline_calistir", return_value=result), \
         patch.object(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir", side_effect=lambda p, *a: p), \
         patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: documents.append(doc)):
        worker.process(video)
    assert "VIDEO:out.mp4" in sent
    assert video_captions == [""], "QA-signed social text is sent separately, not through Telegram's truncating video-caption field"
    assert not any("YASAK" in message for message in sent)
    assert any(("Güvenli Threads" if asset == "caption" else "Güvenli caption") in message for message in sent)
    assert "karantinada" in reports[0] and "gönderilmedi" in reports[0]
    assert documents[0][asset] == ""


def test_video_worker_preserves_qa_pass_social_text_exactly(tmp_path):
    video, final = tmp_path / "in.mp4", tmp_path / "out.mp4"
    video.write_bytes(b"test-video")
    final.write_bytes(b"test-final")
    caption = "QA-PASS caption — exact punctuation: “Özgün cümle.”\nİkinci satır  çift boşlukla kalır."
    hashtags = ["otoXtra", "Seltos"]
    threads = (
        "QA-PASS Threads metni aynen korunuyor; noktalama, virgül ve Türkçe karakterler değişmiyor. "
        "İkinci cümlede çift  boşluk da içerik parçası olarak kalıyor; worker yeni ifade eklemiyor. "
        "Üçüncü cümle sonundaki nokta yerinde duruyor, metin kırpılmıyor. "
        "Dördüncü cümle de sağlıklı Threads varlığı olarak Telegram'a tam aktarılıyor."
    )
    result = {
        "final_video": str(final), "reels_aciklamasi": caption,
        "reels_hashtagleri": hashtags, "threads_aciklamasi": threads,
        "seslendirme_metni": "Güvenli senaryo", "ses_modu": "SOLO_FEMALE",
        "qa_pass": True, "qa_result": {"overall": "PASS", "regeneration_targets": []},
    }
    sent, video_captions, documents = [], [], []
    logger = _Log()

    def send(text):
        if "pipeline başlatılıyor" in str(text):
            return {"result": {"message_id": 1}}
        sent.append(str(text))
        return {"ok": True}

    with patch.object(worker, "send_message", side_effect=send), \
         patch.object(worker, "edit_message", return_value=None), \
         patch.object(worker, "send_video", side_effect=lambda path, value: video_captions.append(value)), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "video_duration", return_value=10), \
         patch.object(worker, "_gemini_analiz_girdisi", return_value=(None, {})), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
         patch.object(worker, "pipeline_calistir", return_value=result), \
         patch.object(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir", side_effect=lambda path, *a: path), \
         patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: documents.append(doc)):
        worker.process(video)

    assert video_captions == [""]
    assert caption + "\n\n#otoXtra #Seltos" in sent
    assert threads in sent
    assert documents[0]["caption"] == caption
    assert documents[0]["threads"] == threads


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_text_worker_reports_quarantine_and_delivers_other_asset(asset):
    result = _delivery_result(asset)
    if asset == "threads":
        result["reels_aciklamasi"] = "Güvenli caption"
    sent, reports, documents = [], [], []
    logger = _Log()
    def send(text):
        if "text-only pipeline" in str(text):
            return {"result": {"message_id": 1}}
        sent.append(str(text))
        return {"ok": True}
    with patch.object(worker, "send_message", side_effect=send), \
         patch.object(worker, "edit_message", side_effect=lambda _id, text: reports.append(text)), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
         patch.object(worker, "metin_pipeline_calistir", return_value=result), \
         patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: documents.append(doc)):
        worker.process_text("örnek")
    assert not any("YASAK" in message for message in sent)
    assert any(("Güvenli Threads" if asset == "caption" else "Güvenli caption") in message for message in sent)
    assert "Karantinada; gönderilmedi" in reports[0]
    assert "Karantinada; gönderilmedi" in reports[-1]
    assert documents[0]["telegram_delivery_status"][asset] == "quarantined"
    assert documents[0][asset] == ""


def test_qa_pass_social_text_is_unchanged_through_text_worker_telegram_delivery():
    caption = "QA-PASS caption — exact punctuation: “Özgün cümle.”\nİkinci satır  çift boşlukla kalır."
    hashtags = ["otoXtra", "Seltos"]
    threads = (
        "QA-PASS Threads metni aynen korunuyor; noktalama, virgül ve Türkçe karakterler değişmiyor. "
        "İkinci cümlede çift  boşluk da içerik parçası olarak kalıyor; worker yeni ifade eklemiyor. "
        "Üçüncü cümle sonundaki nokta yerinde duruyor, metin kırpılmıyor. "
        "Dördüncü cümle de sağlıklı Threads varlığı olarak Telegram'a tam aktarılıyor."
    )
    result = {
        "reels_aciklamasi": caption,
        "reels_hashtagleri": hashtags,
        "threads_aciklamasi": threads,
        "seslendirme_metni": "Güvenli senaryo",
        "ses_modu": "SOLO_FEMALE",
        "qa_pass": True,
        "qa_result": {"overall": "PASS", "regeneration_targets": []},
    }
    sent, reports, documents = [], [], []
    logger = _Log()

    def send(text):
        if "text-only pipeline" in str(text):
            return {"result": {"message_id": 1}}
        sent.append(str(text))
        return {"ok": True}

    with patch.object(worker, "send_message", side_effect=send), \
         patch.object(worker, "edit_message", side_effect=lambda _id, text: reports.append(text)), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
         patch.object(worker, "metin_pipeline_calistir", return_value=result), \
         patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: documents.append(doc)):
        worker.process_text("örnek")

    expected_caption_message = (
        "📝 INSTAGRAM CAPTION + HASHTAG\n\n" + caption + "\n\n#otoXtra #Seltos"
    )
    assert expected_caption_message in sent
    assert threads in sent
    assert documents[0]["caption"] == caption
    assert documents[0]["threads"] == threads
    assert documents[0]["telegram_delivery_status"]["caption"] == "delivered"
    assert documents[0]["telegram_delivery_status"]["threads"] == "delivered"


@pytest.mark.parametrize("reason", [
    "PASS: Threads fiyat bilgisi kaynakla uyumlu",
    "PASS: olgular kaynaklarla uyumlu",
    "PASS: caption hariç diğer alanlar doğru",
])
def test_unrelated_or_unscoped_fact_pass_cannot_clear_caption(tmp_path, reason):
    fail = _failure("fact_check", "caption içinde doğrulanmamış fiyat var")
    result, _, _ = _run_loop(tmp_path, [fail, {
        "overall": "PASS", "regeneration_targets": [], "fact_check": reason,
    }])
    assert result[14] and set(_quarantines(result)) == {"caption"}
    assert result[10]["overall"] == "FAIL"
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"


def test_first_qa_unavailable_still_blocks_core(tmp_path):
    unavailable = {"overall": "FAIL", "qa_unavailable": True, "qa_error_type": "api_error", "regeneration_targets": []}
    result, _, _ = _run_loop(tmp_path, [unavailable, unavailable])
    assert not result[14] and result[10]["qa_unavailable"]
    assert not result[10].get("core_qa_from_previous_round")


def test_factual_alias_without_reason_quarantines_hinted_asset(tmp_path):
    fail = {"overall": "FAIL", "regeneration_targets": ["MODEL_FAIL", "THREADS_FAIL"]}
    result, calls, _ = _run_loop(tmp_path, [fail] * 3)
    assert result[14] and set(_quarantines(result)) == {"threads"}
    assert _quarantines(result)["threads"]["checks"] == ["model_check"]
    assert result[8]["reels_aciklamasi"] == "Reddedilebilen caption"
    assert len(calls) == 1


def test_ambiguous_fact_without_any_scope_does_not_assume_core_is_safe(tmp_path):
    qa = _failure("fact_check", "doğrulanmamış fiyat var")
    result, _, _ = _run_loop(tmp_path, [qa, qa])
    assert not result[14]
    assert set(_quarantines(result)) == {"caption", "threads"}


def test_fact_rejection_in_social_tone_check_cannot_become_quality_warning(tmp_path):
    qa = _failure("tone_check", "caption içinde doğrulanmamış fiyat var", ["TONE_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}
    assert len(calls) == 1


def test_social_check_identifies_core_factual_error_and_blocks_core(tmp_path):
    qa = _failure("caption_check", "seslendirme ve caption içinde yanlış fiyat var", ["CAPTION_FAIL"])
    result, _, _ = _run_loop(tmp_path, [qa, qa])
    assert not result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_pipeline_renders_safe_video_with_only_social_quarantine(tmp_path, asset):
    qa = _failure("fact_check", f"{asset} içinde doğrulanmamış fiyat var")
    loop_result, _, _ = _run_loop(tmp_path, [qa] * 3)
    source = tmp_path / "input.mp4"
    source.write_bytes(b"video")
    output = tmp_path / "render.mp4"
    stable_wav = tmp_path / "stable.wav"
    def fake_render(_video, _audio, output_path, *_args, **_kwargs):
        Path(output_path).write_bytes(b"rendered")
        return True
    def temp_path(prefix, extension):
        return str(stable_wav if extension == "wav" else output)
    with patch.object(pipeline, "_forensic_analiz_calistir", return_value=({}, "fake")), \
         patch.object(pipeline, "_research_calistir", return_value=({}, "fake")), \
         patch.object(pipeline, "_editorial_calistir", return_value=({}, "fake")), \
         patch.object(pipeline, "_qa_regeneration_loop", return_value=loop_result), \
         patch.object(pipeline, "gecici_dosya_yolu", side_effect=temp_path), \
         patch.object(pipeline, "video_ve_sesi_birlestir", side_effect=fake_render) as render, \
         patch.object(pipeline, "medya_raporu", return_value={}), \
         patch.object(pipeline, "KAPAK_AKTIF", False), \
         patch.object(pipeline, "ALTYAZI_AKTIF", False):
        payload = pipeline.pipeline_calistir(
            object(), b"video", "video/mp4", str(source), "", "", 30,
            "dengeli", "Autonoe", lambda *_: None,
        )
    assert payload["qa_pass"] and payload["qa_result"]["overall"] == "FAIL"
    assert Path(payload["final_video"]).read_bytes() == b"rendered"
    assert render.call_count == 1
    assert payload["reels_aciklamasi" if asset == "caption" else "threads_aciklamasi"] == ""
    assert payload["qa_result"]["social_asset_status"][asset]["status"] == "QUARANTINE_ASSET"


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_target_only_social_rejection_has_unknown_class_and_is_quarantined(tmp_path, asset):
    qa = {"overall": "FAIL", "regeneration_targets": [f"{asset.upper()}_FAIL"]}
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {asset}
    assert len(calls) == 1


def test_real_qa_validation_and_decision_with_fake_router(tmp_path):
    # PR-B (Issue #21/B2) sonrası fixture: zorunlu çekirdek/sosyal kontroller
    # açık gerekçeli PASS taşır; testin özü (olgusal FACT_FAIL → yalnız caption
    # karantinada, çekirdek devam) değişmez.
    qa = {
        "overall": "FAIL", "regeneration_targets": ["FACT_FAIL"],
        "fact_check": "FAIL: caption içinde doğrulanmamış fiyat var",
        "model_check": "PASS: başka model verisi karışmadı",
        "video_check": "PASS: videoda görülmeyen olay anlatılmıyor",
        "current_data_check": "PASS: zamanla duyarlı bilgiler tutarlı",
        "hook_check": "PASS: açılış vaadi somut",
        "length_check": "PASS: kelime sayısı hedef aralıkta",
        "brand_check": "PASS: samimi ton korunuyor",
        "caption_check": "PASS: caption kurallara uygun",
        "hashtag_check": "PASS: tam 5 hashtag",
        "threads_check": "PASS: 500 karakter altında",
        "tone_check": "PASS: ton seçilen stile uyuyor",
        "viral_priority_check": "PASS: hikâye seçilen açıya uyuyor",
        "narrative_axis_check": "PASS: anlatı ekseni verilen kanıta uyuyor",
    }
    result, calls, _ = _run_loop(tmp_path, [qa] * 3, real_qa=True)
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}
    assert len(calls) == 1


def test_core_anlatim_metni_scope_does_not_escape_through_social_target(tmp_path):
    qa = _failure("fact_check", "caption ve anlatım metninde yanlış fiyat var", ["FACT_FAIL", "CAPTION_FAIL"])
    result, _, _ = _run_loop(tmp_path, [qa, qa])
    assert not result[14]
    assert set(_quarantines(result)) == {"caption"}


@pytest.mark.parametrize("check,asset,reason", [
    ("tone_check", "threads", "Threads metnindeki fiyat iddiası kaynakla desteklenmiyor."),
    ("tone_check", "caption", "Caption'daki iddia için kanıt bulunamadı."),
    ("viral_priority_check", "threads", "Threads içindeki bu bilgi kaynakta gösterilmemiş."),
    ("tone_check", "threads", "Threads içindeki bu rakam doğrulanamıyor."),
    ("threads_check", "threads", "Bu bilgi kaynakta gösterilmemiş."),
    ("caption_check", "caption", "Bu rakam doğrulanamıyor."),
])
def test_unsupported_social_claim_is_quarantined_with_real_source(tmp_path, check, asset, reason):
    qa = _failure(check, reason, [f"{asset.upper()}_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {asset}
    state = _quarantines(result)[asset]
    assert state["checks"] == [check]
    assert state["rejections"] == [{"check": check, "asset": asset, "type": "factual"}]
    assert result[8]["reels_aciklamasi"] == ("" if asset == "caption" else "Reddedilebilen caption")
    assert result[9]["threads_aciklamasi"] == ("" if asset == "threads" else "Güvenli Threads")
    assert len(calls) == 1


@pytest.mark.parametrize("check,asset,reason", [
    ("caption_check", "caption", "Caption iddiası için kanıt bulunamadı"),
    ("threads_check", "threads", "Threads içindeki rakam doğrulanamıyor"),
    ("tone_check", "caption", "Caption iddiası kaynakla desteklenmiyor"),
    ("tone_check", "threads", "Threads iddiası kaynakla desteklenmiyor"),
])
def test_original_check_pass_with_scope_clears_its_own_rejection(tmp_path, check, asset, reason):
    fail = _failure(check, reason, [f"{asset.upper()}_FAIL"])
    good = {"overall": "PASS", "regeneration_targets": [], check: f"PASS: {asset} iddiası kaynakla destekleniyor"}
    result, calls, _ = _run_loop(tmp_path, [fail, good])
    assert result[14] and result[10]["overall"] == "PASS"
    assert not _quarantines(result)
    assert len(calls) == 1


@pytest.mark.parametrize("later", [
    {"overall": "PASS", "regeneration_targets": [], "fact_check": "PASS: caption bilgisi doğrulandı"},
    {"overall": "PASS", "regeneration_targets": []},
    {"overall": "PASS", "regeneration_targets": [], "tone_check": "PASS: threads bilgisi doğrulandı"},
    {"overall": "PASS", "regeneration_targets": [], "tone_check": "PASS: tüm ifadeler uygun"},
])
def test_tone_rejection_not_cleared_by_other_or_unscoped_pass(tmp_path, later):
    fail = _failure("tone_check", "Caption iddiası için kanıt bulunamadı", ["CAPTION_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [fail, later])
    assert result[14] and result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}
    assert _quarantines(result)["caption"]["checks"] == ["tone_check"]
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert len(calls) == 1


def test_social_check_pass_about_other_asset_cannot_clear_rejection(tmp_path):
    fail = _failure("caption_check", "Caption iddiası için kanıt bulunamadı", ["CAPTION_FAIL"])
    later = {"overall": "PASS", "regeneration_targets": [], "caption_check": "PASS: Threads bilgisi doğru"}
    result, _, _ = _run_loop(tmp_path, [fail, later])
    assert result[14] and set(_quarantines(result)) == {"caption"}


def test_fact_alias_does_not_erase_concrete_social_check_source(tmp_path):
    fail = _failure("caption_check", "Caption iddiası için kanıt bulunamadı", ["FACT_FAIL", "CAPTION_FAIL"])
    later = {"overall": "PASS", "regeneration_targets": [], "caption_check": "PASS: caption bilgisi doğrulandı"}
    result, calls, _ = _run_loop(tmp_path, [fail, later])
    assert result[14] and result[10]["overall"] == "PASS"
    assert not _quarantines(result)
    assert len(calls) == 1


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_ambiguous_tone_rejection_is_unverified_for_only_one_asset(tmp_path, asset):
    fail = _failure("tone_check", f"{asset} düzeltilmeli", [f"{asset.upper()}_FAIL"])
    result, _, _ = _run_loop(tmp_path, [fail] * 3)
    assert result[14] and set(_quarantines(result)) == {asset}
    assert _quarantines(result)[asset]["rejections"] == [
        {"check": "tone_check", "asset": asset, "type": "unverified"}
    ]


def test_different_rejection_sources_on_same_asset_clear_independently(tmp_path):
    fail = _failure("tone_check", "caption iddiası kaynakla desteklenmiyor", ["CAPTION_FAIL", "FACT_FAIL"])
    fail["fact_check"] = "FAIL: caption içinde yanlış fiyat var"
    later = {"overall": "PASS", "regeneration_targets": [], "tone_check": "PASS: caption iddiası doğrulandı"}
    result, _, _ = _run_loop(tmp_path, [fail, later])
    assert _quarantines(result)["caption"]["checks"] == ["fact_check"]
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"


def test_specific_fact_alias_not_suppressed_by_other_social_fact(tmp_path):
    fail = _failure("caption_check", "caption iddiası kaynakla desteklenmiyor", ["MODEL_FAIL", "CAPTION_FAIL"])
    later = {"overall": "PASS", "regeneration_targets": [], "caption_check": "PASS: caption iddiası doğrulandı"}
    result, _, _ = _run_loop(tmp_path, [fail, later])
    assert _quarantines(result)["caption"]["checks"] == ["model_check"]


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_new_tone_fact_quarantine_reaches_real_worker_and_suppresses_fallback(tmp_path, asset):
    reason = f"{asset} fiyat iddiası kaynakla desteklenmiyor"
    qa = _failure("tone_check", reason, [f"{asset.upper()}_FAIL"])
    loop_result, _, _ = _run_loop(tmp_path, [qa] * 3)
    result = _delivery_result(asset)
    result["qa_result"] = loop_result[10]
    if asset == "threads":
        result["reels_aciklamasi"] = "Güvenli caption"
    sent, reports = [], []
    def send(text):
        if "text-only pipeline" in str(text):
            return {"result": {"message_id": 1}}
        sent.append(str(text))
        return {"ok": True}
    with patch.object(worker, "send_message", side_effect=send), \
         patch.object(worker, "edit_message", side_effect=lambda _id, text: reports.append(text)), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", _Log(), lambda *a, **k: None)), \
         patch.object(worker, "metin_pipeline_calistir", return_value=result), \
         patch("core.social_fallbacks.caption_fallback", side_effect=AssertionError("fallback forbidden")), \
         patch("core.social_fallbacks.threads_fallback", side_effect=AssertionError("fallback forbidden")), \
         patch.object(worker, "_write_pipeline_result"):
        worker.process_text("örnek")
    assert not any("YASAK" in message for message in sent)
    assert any(("Güvenli Threads" if asset == "caption" else "Güvenli caption") in message for message in sent)
    assert "Karantinada; gönderilmedi" in reports[0]
    assert "Karantinada; gönderilmedi" in reports[-1]


def test_unscoped_tone_reason_with_social_target_keeps_real_source(tmp_path):
    qa = _failure("tone_check", "yeniden yazılmalı", ["CAPTION_FAIL"])
    result, _, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and _quarantines(result)["caption"]["checks"] == ["tone_check"]
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"


def test_fact_alias_and_unscoped_social_check_reason_use_check_scope(tmp_path):
    qa = _failure("caption_check", "Bu bilgi kaynakta gösterilmemiş", ["FACT_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and _quarantines(result)["caption"]["checks"] == ["caption_check"]
    assert len(calls) == 1


def test_unscoped_viral_fact_uses_explicit_social_target_not_core(tmp_path):
    qa = _failure("viral_priority_check", "Bu bilgi kaynakta gösterilmemiş", ["THREADS_FAIL"])
    result, calls, _ = _run_loop(tmp_path, [qa] * 3)
    assert result[14] and set(_quarantines(result)) == {"threads"}
    assert _quarantines(result)["threads"]["checks"] == ["viral_priority_check"]
    assert result[8]["reels_aciklamasi"] == "Reddedilebilen caption"
    assert len(calls) == 1
