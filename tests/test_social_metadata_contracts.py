"""Regression coverage for B6 Metadata context and B9 social fallbacks/Threads."""
import os
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import pipeline
from core.agentic import _metadata_arka_planda_baslat, _metadata_sonucu_al
from core.prompts import qa_promptunu_olustur, threads_promptunu_olustur
from core.schemas import THREADS_SCHEMA
from core.social_fallbacks import (
    _ARTIFACT_EXTENSIONS,
    caption_fallback,
    looks_like_artifact,
    threads_fallback,
)
from telegram import telegram_pipeline_worker as worker


class _Log:
    def __init__(self):
        self.messages = []

    def __call__(self, message):
        self.messages.append(str(message))


def _qa_pass():
    return {
        "fact_check": "PASS: Fact Lock dayanaklarıyla uyumlu",
        "model_check": "PASS: seçilen araç ve varyant korunuyor",
        "video_check": "PASS: video dışı olay eklenmedi",
        "current_data_check": "PASS: güncel veri tutarlı",
        "tone_check": "PASS: seçilen ton korunuyor",
        "viral_priority_check": "PASS: seçilen Türkiye açısı korunuyor",
        "narrative_axis_check": "PASS: anlatı ekseniyle uyumlu, kanıtsız teknik iddia yok",
        "hook_check": "PASS: açılış vaadi somut",
        "length_check": "PASS: seslendirme hedef aralıkta",
        "brand_check": "PASS: doğal otoXtra tonu korunuyor",
        "caption_check": "PASS: caption katmanları ve uzunluğu uygun",
        "hashtag_check": "PASS: hashtag sözleşmesi uygun",
        "threads_check": "PASS: Threads sözleşmesi uygun",
        "overall": "PASS",
        "regeneration_targets": [],
    }


def test_metadata_agent_gets_only_the_selected_editorial_angle_without_extra_call():
    class _Router:
        def __init__(self):
            self.content = ""
            self.calls = 0

        def metin_uret(self, content, _prompt, _schema, _log, **_kwargs):
            self.calls += 1
            self.content = content
            return {
                "reels_baslik": "Türkiye'de fiyat-değer dengesi",
                "reels_aciklama": "Caption metni.",
                "reels_hashtag": ["oto"],
            }, "metadata-model"

    editorial = {
        "core_story": "Doğrulanmış fiyat/değer hikâyesi",
        "selected_story_index": 1,
        "selected_story_category": "fiyat_deger",
        "selection_rationale": "Türkiye açısından daha güçlü sinyal.",
        "why_it_matters": "Kullanıcı bütçesine etkisi.",
        "primary_facts": ["Fact Lock dayanağı"],
        "audience_trigger": "erişilebilirlik",
        "story_options": [
            {"isim": "Seçilmemiş tasarım detayı", "kategori": "tasarım", "dayanak": "görsel"},
            {"isim": "Seçilmiş fiyat açısı", "kategori": "fiyat", "dayanak": "doğrulanmış fiyat"},
        ],
    }
    router = _Router()
    future = _metadata_arka_planda_baslat(
        router, {"script": "senaryo"}, {"hook": "kanca"}, {"facts": []},
        _Log(), editorial_state=editorial,
    )
    state = _metadata_sonucu_al(future, _Log())

    assert state["reels_baslik"] == "Türkiye'de fiyat-değer dengesi"
    assert "EDITORIAL BRIEF (seçilmiş ana açı)" in router.content
    assert "Seçilmiş fiyat açısı" in router.content
    assert "Seçilmemiş tasarım detayı" not in router.content
    assert router.content.count("EDITORIAL BRIEF") == 1
    assert router.calls == 1


def test_threads_generation_contract_matches_final_qa_contract():
    schema_contract = THREADS_SCHEMA["properties"]["threads_aciklamasi"]["description"]
    producer = threads_promptunu_olustur()
    qa = qa_promptunu_olustur()

    for contract in (schema_contract, producer, qa):
        assert "280" in contract
        assert "500" in contract
        assert "3-5" in contract or "3-5 TAMAMLANMIŞ cümle" in contract
    assert "incomplete=true" in qa
    assert "Soru cümlesi" in producer
    assert "Soru cümlesi ve hashtag yok" in schema_contract
    assert "soru cümlesi (`?`) veya hashtag (`#`) bulunmamalı" in qa.casefold()


def test_metadata_title_survives_caption_completion_and_result_handoff():
    metadata = {
        "reels_baslik": "Türkiye fiyatı şaşırtıyor",
        "reels_aciklama": "Ek bilgiyle tamamlanan caption.",
        "reels_hashtag": ["oto", "otomobil"],
    }
    with patch.object(pipeline, "_caption_calistir", return_value=(
        {"reels_aciklamasi": "Caption ajanının tamamlaması.", "reels_hashtagleri": ["oto"]},
        "caption-model",
    )):
        completed, _ = pipeline._caption_eksikse_tamamla(
            object(), {"reels_baslik": metadata["reels_baslik"]}, "agentic",
            {}, {}, {}, {}, _Log(), "dengeli",
        )
    caption = pipeline._caption_state_normalize(metadata, preserve_diagnostics=False)
    payload = pipeline._payload(
        {"seslendirme_metni": "Seslendirme", "metadata": metadata},
        caption, {"threads_aciklamasi": "Threads."},
        False, "", "Autonoe", "writer", None, "threads-model", "SOLO_FEMALE",
        0, "", "", {}, {}, {"mode": "SOLO_FEMALE"},
        {"contract": {"mode": "SOLO_FEMALE"}},
        {"overall": "PASS", "social_asset_provenance": {"caption": {"source": "metadata-agent"}}},
        True, {},
    )

    assert completed["reels_baslik"] == metadata["reels_baslik"]
    assert caption["reels_baslik"] == metadata["reels_baslik"]
    assert payload["reels_baslik"] == metadata["reels_baslik"]
    assert payload["reels_aciklamasi"] == caption["reels_aciklamasi"]
    assert payload["reels_hashtagleri"] == caption["reels_hashtagleri"]
    assert payload["threads_aciklamasi"] == "Threads."
    assert payload["social_asset_provenance"]["caption"]["source"] == "metadata-agent"
    document = worker._pipeline_result_document("text", "dengeli", result=payload)
    assert document["reels_title"] == metadata["reels_baslik"]
    assert document["social_asset_provenance"]["caption"]["source"] == "metadata-agent"
    report = worker._text_final_report({}, [], [], payload, "dengeli", {})
    assert f"Reels metadata başlığı: {metadata['reels_baslik']}" in report
    assert "caption=metadata-agent" in report


def test_qa_sees_metadata_title_source_and_final_normalized_threads_text():
    class _Router:
        content = ""

        def metin_uret(self, content, _prompt, _schema, _log, **_kwargs):
            self.content = content
            return _qa_pass(), "qa-model"

    router = _Router()
    raw_threads = "Net görüş. " * 55
    normalized_threads = pipeline._threads_state_normalize(raw_threads)
    title = "Fiyat-değer dengesi"

    result, _ = pipeline._qa_calistir(
        router, {}, {"facts": []}, {"core_story": "Fiyat"},
        {"metadata": {"reels_baslik": title}},
        {"reels_baslik": title, "reels_aciklamasi": "Caption.", "reels_hashtagleri": ["oto"]},
        raw_threads, 30, _Log(), duo_plan={"mode": "SOLO_FEMALE"},
        duo_script={"contract": {"mode": "SOLO_FEMALE"}},
        social_provenance={
            "caption": {"source": "local-fallback"},
            "threads": {"source": "threads-model", "model": "threads-v1"},
        },
    )

    assert f"### REELS METADATA BAŞLIĞI\n{{'reels_baslik': '{title}'}}" in router.content
    assert router.content.count(title) == 1, "title has one canonical QA input, not stale metadata/caption duplicates"
    assert "'source': 'local-fallback'" in router.content
    assert "'source': 'threads-model'" in router.content
    assert "### THREADS\n" + repr(normalized_threads) in router.content
    assert result["social_asset_provenance"]["caption"]["source"] == "local-fallback"
    assert result["social_output_diagnostics"]["threads"]["truncated"] is True


def test_qa_input_marks_unverified_observed_price_as_inference():
    class _Router:
        content = ""
        prompt = ""

        def metin_uret(self, content, prompt, _schema, _log, **_kwargs):
            self.content = content
            self.prompt = prompt
            return _qa_pass(), "qa-model"

    fact_state = pipeline._normalize_fact_lock({
        "facts": [{"fact": "Türkiye fiyatı 1.325.000 TL.", "status": "OBSERVED"}],
        "turkiye_satis_durumu": "VAR",
        "turkiye_fiyati": "1.325.000 TL",
    })
    router = _Router()
    pipeline._qa_calistir(
        router, {}, fact_state, {}, {"seslendirme_metni": "Güvenli seslendirme."},
        {"reels_aciklamasi": "Caption.", "reels_hashtagleri": ["oto"]},
        {"threads_aciklamasi": "Threads."}, 30, _Log(),
        duo_plan={"mode": "SOLO_FEMALE"},
        duo_script={"contract": {"mode": "SOLO_FEMALE"}},
    )

    assert "Türkiye fiyatı 1.325.000 TL." in router.content
    assert "'status': 'INFERENCE'" in router.content
    assert "'status': 'OBSERVED'" not in router.content
    assert "Fact Lock'ta OBSERVED/VERIFIED olmayan hiçbir iddia" in router.prompt
    assert "FİYAT KİLİDİ" not in router.prompt


def test_incomplete_threads_cut_cannot_be_passed_by_model_or_republished():
    class _Router:
        def metin_uret(self, *_args, **_kwargs):
            return _qa_pass(), "qa-model"

    incomplete = pipeline._threads_state_normalize("kelime " * 100)
    qa, _ = pipeline._qa_calistir(
        _Router(), {}, {}, {}, {},
        {"reels_aciklamasi": "Caption.", "reels_hashtagleri": ["oto"]},
        incomplete, 30, _Log(), duo_plan={"mode": "SOLO_FEMALE"},
        duo_script={"contract": {"mode": "SOLO_FEMALE"}},
        social_provenance={"threads": {"source": "local-fallback"}},
    )
    assert qa["threads_check"].startswith("FAIL:")
    assert "THREADS_FAIL" in qa["regeneration_targets"]
    assert qa["social_output_diagnostics"]["threads"]["incomplete"] is True

    pending = {"caption": set(), "threads": set()}
    pipeline._qa_sosyal_retleri_guncelle(pending, qa, {"THREADS_FAIL"})
    assert ("threads_check", "incomplete") in pending["threads"]
    qa, caption, threads = pipeline._qa_sosyal_karantinayi_uygula(
        qa, pending, {"reels_aciklamasi": "Caption.", "reels_hashtagleri": ["oto"]}, incomplete,
    )
    result = {
        "qa_pass": True,
        "qa_result": qa,
        "reels_aciklamasi": caption["reels_aciklamasi"],
        "reels_hashtagleri": caption["reels_hashtagleri"],
        "threads_aciklamasi": threads["threads_aciklamasi"],
        "social_output_diagnostics": qa["social_output_diagnostics"],
    }
    with patch("core.social_fallbacks.caption_fallback", side_effect=AssertionError("late fallback")), \
         patch("core.social_fallbacks.threads_fallback", side_effect=AssertionError("late fallback")):
        delivered = worker._ensure_social_outputs(result, [])
    assert delivered == ("Caption.", ["oto"], "")
    assert result["threads_aciklamasi"] == ""


def test_safe_fallback_ignores_unverified_editorial_prose_and_uses_fact_lock_only():
    fact_state = {"facts": [{
        "fact": "Doğrulanmış tüketim 5,2 L/100 km.", "status": "VERIFIED",
        "source_url": "https://oem.example/consumption",
    }]}
    editorial = {
        "core_story": "Bu model Türkiye'de 1 milyon TL'ye satılıyor.",
        "why_it_matters": "Hayali garanti bilgisi.",
        "discussion_territory": "Kesin olarak en ucuz model budur.",
    }

    caption, hashtags = caption_fallback(fact_state, editorial, {"video_identity": {"exact_model": "UNVERIFIED X"}})
    threads = threads_fallback(fact_state, editorial, {"video_identity": {"exact_model": "UNVERIFIED X"}})

    for fallback in (caption, threads):
        assert "Türkiye'de 1 milyon TL" not in fallback
        assert "Hayali garanti" not in fallback
        assert "en ucuz model" not in fallback
        assert "Doğrulanmış tüketim 5,2 L/100 km." in fallback
    assert hashtags


def test_social_fallbacks_reject_unbacked_top_level_price_and_use_matching_fact():
    editorial = {"core_story": "Model 1.325.000 TL'ye satılıyor."}
    video = {"video_identity": {"exact_model": "UNVERIFIED X"}}
    unbacked_states = [
        {
            "facts": [], "turkiye_satis_durumu": "VAR",
            "turkiye_fiyati": "1.325.000 TL",
        },
        {
            "facts": [{
                "fact": "Doğrulanmış tüketim 5,2 L/100 km.", "status": "VERIFIED",
                "source_url": "https://oem.example/consumption",
            }],
            "turkiye_satis_durumu": "VAR", "turkiye_fiyati": "1.325.000 TL",
        },
        {
            "facts": [{
                "fact": "Doğrulanmış tüketim 5,2 L/100 km.", "status": "VERIFIED",
                "source_url": "https://oem.example/consumption",
            }],
            "turkiye_satis_durumu": "BILINMIYOR", "turkiye_fiyati": "1.325.000 TL",
        },
    ]

    for fact_state in unbacked_states:
        caption, _ = caption_fallback(fact_state, editorial, video)
        threads = threads_fallback(fact_state, editorial, video)
        for fallback in (caption, threads):
            assert "1.325.000 TL" not in fallback
            if fact_state["facts"]:
                assert "5,2 L/100 km" in fallback
            else:
                assert "OBSERVED veya VERIFIED" in fallback
            assert "1.325.000 TL'ye satılıyor" not in fallback

    supported_fact = "Türkiye fiyatı 1.325.000 TL olarak doğrulandı."
    supported = {
        "facts": [{
            "fact": supported_fact, "status": "VERIFIED",
            "source_url": "https://kia.example/pricing",
        }],
        "turkiye_satis_durumu": "VAR",
        "turkiye_fiyati": "1.325.000 TL",
    }
    caption, _ = caption_fallback(supported, editorial, video)
    threads = threads_fallback(supported, editorial, video)
    assert supported_fact in caption
    assert supported_fact in threads


def test_social_fallbacks_do_not_promote_unverified_observed_price_or_repeat_verified_price():
    observed = {
        "facts": [{"fact": "Türkiye fiyatı 1.325.000 TL.", "status": "OBSERVED"}],
        "turkiye_satis_durumu": "VAR",
        "turkiye_fiyati": "1.325.000 TL",
    }
    caption, _ = caption_fallback(observed, {}, {})
    threads = threads_fallback(observed, {}, {})
    assert "1.325.000 TL" not in caption
    assert "1.325.000 TL" not in threads

    fact_text = "Türkiye fiyatı 1.325.000 TL olarak doğrulandı."
    verified = {
        "facts": [{
            "fact": fact_text, "status": "VERIFIED",
            "source_url": "https://kia.example/pricing",
        }],
        "turkiye_satis_durumu": "VAR",
        "turkiye_fiyati": "1.325.000 TL",
    }
    caption, _ = caption_fallback(verified, {}, {})
    assert caption.count("1.325.000 TL") == 1
    assert caption.count(fact_text) == 1


def test_fallback_truncation_diagnostics_survive_normalization_to_qa():
    class _EmptyRouter:
        def metin_uret(self, *_args, **_kwargs):
            return {}, "empty-model"

    fact_state = {"facts": [{"fact": "doğrulanmış dayanak " * 100, "status": "VERIFIED"}]}
    caption, _ = pipeline._caption_calistir(
        _EmptyRouter(), {}, fact_state, {}, {}, _Log(), "dengeli",
    )
    threads, _ = pipeline._threads_calistir(
        _EmptyRouter(), {}, fact_state, {}, _Log(), "dengeli",
    )

    caption_diagnostics = caption["_social_text_diagnostics"]["reels_aciklamasi"]
    threads_diagnostics = threads["_social_text_diagnostics"]["threads_aciklamasi"]
    assert caption_diagnostics == {"truncated": True, "incomplete": True}
    assert threads_diagnostics == {"truncated": True, "incomplete": True}
    assert caption["reels_aciklamasi"].endswith("…")
    assert threads["threads_aciklamasi"].endswith("…")


def test_worker_never_fills_blank_social_text_after_qa():
    result = {
        "qa_pass": True,
        "qa_result": {"overall": "PASS"},
        "reels_aciklamasi": "",
        "reels_hashtagleri": [],
        "threads_aciklamasi": "",
    }
    warnings = []
    with patch("core.social_fallbacks.caption_fallback", side_effect=AssertionError("late caption fallback")), \
         patch("core.social_fallbacks.threads_fallback", side_effect=AssertionError("late Threads fallback")):
        caption, hashtags, threads = worker._ensure_social_outputs(result, warnings)

    assert (caption, hashtags, threads) == ("", [], "")
    assert "yeni fallback üretilmedi" in " ".join(warnings)


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_worker_withholds_over_limit_qa_text_without_truncating_other_assets(asset):
    result = {
        "qa_pass": True,
        "qa_result": {"overall": "PASS"},
        "reels_aciklamasi": "Caption.",
        "reels_hashtagleri": ["oto"],
        "threads_aciklamasi": "Threads.",
    }
    if asset == "caption":
        result["reels_aciklamasi"] = "C" * 901
        expected = ("", [], result["threads_aciklamasi"])
    else:
        result["threads_aciklamasi"] = "T" * 501
        expected = (result["reels_aciklamasi"], ["oto"], "")

    warnings = []
    with patch("core.social_fallbacks.caption_fallback", side_effect=AssertionError("late caption fallback")), \
         patch("core.social_fallbacks.threads_fallback", side_effect=AssertionError("late Threads fallback")):
        delivered = worker._ensure_social_outputs(result, warnings)

    assert delivered == expected
    assert "sınırını aştı" in " ".join(warnings)


@pytest.mark.parametrize("asset", ["caption", "threads"])
def test_payload_never_truncates_qa_approved_social_text(asset):
    caption_text = "Caption." if asset == "threads" else "C" * 901
    threads_text = "T" * 501 if asset == "threads" else "Threads."
    payload = pipeline._payload(
        {"seslendirme_metni": "Seslendirme"},
        {"reels_aciklamasi": caption_text, "reels_hashtagleri": ["oto"]},
        {"threads_aciklamasi": threads_text},
        False, "", "Autonoe", "writer", None, "threads-model", "SOLO_FEMALE",
        0, "", "", {}, {}, {"mode": "SOLO_FEMALE"},
        {"contract": {"mode": "SOLO_FEMALE"}},
        {"overall": "PASS", "regeneration_targets": []}, True, {},
    )

    assert payload["reels_aciklamasi"] == caption_text
    assert payload["threads_aciklamasi"] == threads_text
    warnings = []
    delivered = worker._ensure_social_outputs(payload, warnings)
    if asset == "caption":
        assert delivered == ("", [], "Threads.")
    else:
        assert delivered == ("Caption.", ["oto"], "")
    assert "sınırını aştı" in " ".join(warnings)


def test_video_transport_refuses_to_truncate_oversize_caption():
    with patch.object(worker.requests, "post") as post, pytest.raises(ValueError, match="refusing to truncate"):
        worker.send_video("unused.mp4", "X" * (worker.TELEGRAM_VIDEO_CAPTION_LIMIT + 1))
    post.assert_not_called()


def test_worker_skips_social_text_when_final_qa_did_not_pass():
    result = {
        "qa_pass": False,
        "qa_result": {"overall": "FAIL", "qa_unavailable": True},
        "reels_aciklamasi": "QA görmedi",
        "reels_hashtagleri": ["oto"],
        "threads_aciklamasi": "QA görmedi",
    }
    warnings = []
    assert worker._ensure_social_outputs(result, warnings) == ("", [], "")
    assert "QA PASS yok" in " ".join(warnings)


@pytest.mark.parametrize("extension", _ARTIFACT_EXTENSIONS)
def test_artifact_guard_uses_the_canonical_media_extension_list(extension):
    assert looks_like_artifact(f"generated{extension}") is True
    assert looks_like_artifact(f"generated{extension},") is True


def test_artifact_guard_does_not_reject_plain_text_without_a_media_suffix():
    assert looks_like_artifact("Bu modelin MP4 desteği bulunuyor.") is False
