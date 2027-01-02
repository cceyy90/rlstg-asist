"""PR-B (Issue #21/B2): Eksik/belirsiz zorunlu QA kontrolü PASS üretemez.

Kontrol sonuçları PASS / FAIL / UNKNOWN / MISSING olarak ayrılır; gereksinim
mod, çıktı türü ve kontrolün kapsamına göre belirlenir:

  * çekirdek (olgusal aile + eksen + ton/viral/uzunluk/marka/kanca ve DUO'da
    duo/tts/repetition + arc/payoff) → eksik/UNKNOWN: BLOCK_CORE,
  * caption (caption_check/hashtag_check), threads (threads_check) →
    eksik/UNKNOWN: yalnız o varlık QUARANTINE_ASSET,
  * kapak (cover_check/visual_match_check; FAIL'i nonblocking) →
    eksik/UNKNOWN: WARN_CONTINUE (`unverified_checks`),
  * SOLO'da duo/tts/repetition üçlüsü ve arc/payoff zorunlu değildir.

Karar yalnız yeni yardımcılarda değil, gerçek `_qa_calistir` →
`_qa_regeneration_loop` → `pipeline_calistir` / Telegram teslimat sınırına
kadar uygulandığı yollarda test edilir.
"""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import pipeline
from core.pipeline import (
    QA_ASSET_REQUIRED_CHECKS,
    QA_CORE_REQUIRED_CHECKS,
    QA_DUO_SCRIPT_REQUIRED_CHECKS,
    _qa_calistir,
    _qa_kontrol_durumu,
    _zorunlu_cekirdek_kontrolleri,
)
from telegram import telegram_pipeline_worker as worker

OK = "PASS: kontrol uygulandı ve sorun bulunmadı"


def _full_qa(mode="DUO"):
    """Sözleşmeye tam uyan, tüm zorunlu kontrolleri açık gerekçeyle PASS taşıyan QA."""
    qa = {check: OK for check in (
        "fact_check", "model_check", "video_check", "current_data_check",
        "tone_check", "viral_priority_check", "hook_check", "length_check",
        "brand_check", "cover_check", "visual_match_check",
        "caption_check", "hashtag_check", "threads_check",
    )}
    qa.update({
        "narrative_axis_check": "PASS: eksen kilidiyle uyumlu, kanıtsız teknik iddia yok",
        "overall": "PASS",
        "regeneration_targets": [],
    })
    if mode == "DUO":
        qa.update({
            "duo_check": "PASS: diyalog karşılıklı ve doğal",
            "tts_check": "PASS: söz alma ritmi doğal",
            "repetition_check": "PASS: gereksiz tekrar yok",
            "curiosity_arc_check": "PASS: bilgi aşamalı gelişiyor",
            "payoff_check": "PASS: final açılış vaadini karşılıyor",
        })
    return qa


class _FakeRouter:
    def __init__(self, value, raise_exc=None):
        self.value = value
        self.raise_exc = raise_exc
        self.calls = 0

    def metin_uret(self, content, prompt, schema, log, arama_kullan=False, **_):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        return dict(self.value), "fake-model"


def _calistir(qa, mode="DUO"):
    router = _FakeRouter(qa)
    logs = []
    state, model = _qa_calistir(
        router, {}, {}, {}, {"seslendirme_metni": "metin"}, {}, {}, 30, logs.append,
        duo_plan={"mode": mode}, duo_script={"contract": {"mode": mode}},
    )
    return state, model, logs


def _run_loop(tmp_path, qa, mode="DUO", qa_results=None, qa_call_count_out=None):
    """Gerçek `_qa_calistir` ile çalışan sahte üretim döngüsü (PR-A deseni)."""
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF-fake-wav")
    calls = []

    def agentic(*args, **kwargs):
        calls.append(kwargs)
        return (
            {"seslendirme_metni": "Güvenli seslendirme."}, "writer",
            {"mode": mode}, {"contract": {"mode": mode}, "critic": {}},
            True, "tts", mode, str(wav),
            {"reels_aciklama": "Reddedilebilen caption", "reels_hashtag": ["oto"]},
        )

    class FakeRouter:
        def metin_uret(self, *_args, **_kwargs):
            return dict(qa), "fake"

    logs = []
    qa_patch = (
        patch.object(pipeline, "_qa_calistir", side_effect=qa_results)
        if qa_results is not None
        else patch.object(pipeline, "_qa_calistir", wraps=pipeline._qa_calistir)
    )
    with qa_patch as qa_mock, \
         patch.object(pipeline, "agentic_icerik_uretimi", side_effect=agentic), \
         patch.object(pipeline, "_critic_kayitli_onay_gecerli_mi", return_value=True), \
         patch.object(pipeline, "_caption_calistir", return_value=(
             {"reels_aciklamasi": "Yenilenmiş caption", "reels_hashtagleri": ["oto"]}, "m-caption")), \
         patch.object(pipeline, "_threads_calistir", return_value=(
             {"threads_aciklamasi": "Güvenli Threads"}, "m-threads")):
        result = pipeline._qa_regeneration_loop(
            FakeRouter(), {}, {}, {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
        )
    if qa_call_count_out is not None:
        qa_call_count_out.append(qa_mock.call_count)
    return result, calls, logs


def _quarantines(result):
    return result[10].get("social_asset_status", {})


def _qa_unavailable(error_type):
    return ({
        "overall": "FAIL",
        "regeneration_targets": [],
        "qa_unavailable": True,
        "qa_status": "unverified",
        "qa_error_type": error_type,
        "reason": "test transient QA failure",
    }, f"qa-{error_type}")


@pytest.mark.parametrize("error_type", ["api_error", "empty_response"])
def test_auto_qa_transient_failure_retries_only_qa_once_and_recovers(tmp_path, error_type):
    qa_calls = []
    result, agentic_calls, _logs = _run_loop(
        tmp_path, _full_qa("DUO"),
        qa_results=[_qa_unavailable(error_type), (_full_qa("DUO"), "fake-model")],
        qa_call_count_out=qa_calls,
    )
    assert qa_calls == [2], "yalnız QA bir kez yeniden çağrılmalı"
    assert len(agentic_calls) == 1, "senaryo/TTS üretimi tekrarlanmamalı"
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert result[10]["qa_retry_attempted"] is True
    assert result[10]["qa_retry_recovered"] is True


def test_auto_qa_transient_failure_still_blocks_after_single_failed_retry(tmp_path):
    qa_calls = []
    result, agentic_calls, _logs = _run_loop(
        tmp_path, _full_qa("DUO"),
        qa_results=[_qa_unavailable("api_error"), _qa_unavailable("empty_response")],
        qa_call_count_out=qa_calls,
    )
    assert qa_calls == [2]
    assert len(agentic_calls) == 1
    assert result[14] is False, "ikinci doğrulanamayan QA PASS sayılmamalı"
    assert result[10]["qa_unavailable"] is True
    assert result[10]["qa_retry_attempted"] is True
    assert result[10]["qa_retry_recovered"] is False


@pytest.mark.parametrize("error_type", ["missing_check", "schema_error"])
def test_auto_qa_non_transient_validation_failure_is_not_retried(tmp_path, error_type):
    qa_calls = []
    result, agentic_calls, _logs = _run_loop(
        tmp_path, _full_qa("DUO"),
        qa_results=[_qa_unavailable(error_type)],
        qa_call_count_out=qa_calls,
    )
    assert qa_calls == [1], "şema/zorunlu kontrol hatası tekrar çağrı üretmemeli"
    assert len(agentic_calls) == 1
    assert result[14] is False
    assert result[10]["qa_unavailable"] is True
    assert "qa_retry_attempted" not in result[10]


# --- 1) Temel sınıflandırma ---------------------------------------------------

@pytest.mark.parametrize("value,expected", [
    (None, "MISSING"),
    ("", "MISSING"),
    ("   ", "MISSING"),
    ("ok", "UNKNOWN"),
    ("belirsiz", "UNKNOWN"),
    ("N/A", "UNKNOWN"),
    ("PASS", "UNKNOWN"),            # gerekçesiz hükmü kanıt sayma
    ("PASS: iyi; FAIL: kötü", "UNKNOWN"),  # ikinci hüküm
    ("PASS: iddialar Fact Lock ile uyumlu", "PASS"),
    ("FAIL: doğrulanmamış fiyat var", "FAIL"),
    ("❌ açıklama yanlış bilgi tekrar ediyor", "FAIL"),
])
def test_kontrol_durumu_ayirma(value, expected):
    assert _qa_kontrol_durumu(value) == expected


# --- 1) Gerekli kontrol PASS → ilgili çıktı PASS ------------------------------

def test_tum_zorunlu_kontroller_pass_ise_qa_pass(tmp_path):
    state, model, _logs = _calistir(_full_qa("DUO"))
    assert state["overall"] == "PASS"
    assert "qa_unavailable" not in state
    assert model == "fake-model"

    qa_calls = []
    result, calls, _ = _run_loop(
        tmp_path, _full_qa("DUO"), qa_call_count_out=qa_calls,
    )
    assert qa_calls == [1], "normal PASS yolunda ek QA çağrısı olmamalı"
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert not _quarantines(result)
    assert len(calls) == 1


# --- 3/4) Gerekli kontrol MISSING / UNKNOWN → PASS olamamalı ------------------

@pytest.mark.parametrize("check", sorted(QA_CORE_REQUIRED_CHECKS | QA_DUO_SCRIPT_REQUIRED_CHECKS))
@pytest.mark.parametrize("value", [None, "", "belirsiz", "PASS"])
def test_eksik_veya_belirsiz_cekirdek_kontrol_qa_pass_uretemez(check, value):
    qa = _full_qa("DUO")
    if value is None:
        qa.pop(check)
    else:
        qa[check] = value
    state, model, _logs = _calistir(qa, mode="DUO")
    assert state["overall"] == "FAIL"
    assert state.get("qa_unavailable") is True
    assert state["qa_status"] == "unverified"
    # Eksen/DUO kontrolleri kendi fail-closed denetimiyle, diğerleri yeni
    # `missing_check` denetimiyle yakalanır; ikisi de doğrulanamaz sayılmaz.
    assert state["qa_error_type"] in {"missing_check", "schema_error"}
    assert model in {"qa-missing-check", "qa-schema-error"}
    assert check in state["reason"]


@pytest.mark.parametrize("check", ["fact_check", "model_check", "video_check", "current_data_check",
                                   "tone_check", "viral_priority_check", "length_check", "brand_check"])
def test_yeni_missing_check_denetimi_olgusal_ve_olcu_kontrollerini_kapatir(check):
    qa = _full_qa("DUO")
    qa[check] = "belirsiz"  # alan var ama hüküm yorumlanamıyor (UNKNOWN)
    state, model, _logs = _calistir(qa, mode="DUO")
    assert state["qa_error_type"] == "missing_check"
    assert model == "qa-missing-check"
    assert check in state["reason"]
    assert state.get("qa_unavailable") is True


def test_duo_argsiz_cagrida_da_zorunlu_kontroller_kapatilir():
    """DUO argümanları yokken altı script kontrolü de doğrulanmadan PASS kalamaz."""
    qa = _full_qa("DUO")
    qa.pop("duo_check")
    router = _FakeRouter(qa)
    state, model = _qa_calistir(
        router, {}, {}, {}, {"seslendirme_metni": "metin"}, {}, {}, 30, lambda *_: None,
    )
    assert state.get("qa_unavailable") is True
    assert state["qa_error_type"] == "missing_check"
    assert model == "qa-missing-check"
    assert "duo_check" in state["reason"]


@pytest.mark.parametrize("check", ["fact_check", "model_check", "video_check", "current_data_check"])
def test_solo_modda_da_eksik_olgusal_kontrol_fail_closed(check):
    qa = _full_qa("SOLO_FEMALE")
    qa.pop(check)
    state, _model, _logs = _calistir(qa, mode="SOLO_FEMALE")
    assert state["overall"] == "FAIL"
    assert state.get("qa_unavailable") is True
    assert state["qa_error_type"] == "missing_check"
    assert check in state["reason"]


# --- 9) Çekirdek olgusal kontrol eksikse güvenli olmayan video teslim edilmez --

def test_eksik_cekirdek_olgusal_kontrol_dongude_qa_pass_vermez(tmp_path):
    qa = _full_qa("DUO")
    qa.pop("fact_check")
    result, calls, logs = _run_loop(tmp_path, qa)
    assert result[4] is True, "geçerli TTS dosyası mevcut"
    assert result[14] is False, "olgusal kontrol doğrulanmadan render onaylanmamalı"
    assert result[10]["overall"] == "FAIL"
    assert result[10].get("qa_unavailable") is True
    assert result[10]["qa_error_type"] == "missing_check"
    assert "fact_check" in result[10]["reason"]
    assert len(calls) == 1, "eksik kontrol yenilemeyle kapatılmaz; ek QA/üretim yapılmaz"
    assert any("QA PASS verilmedi" in line for line in logs)


def test_pipeline_calistir_eksik_cekirdek_kontrolde_render_yapmaz(tmp_path):
    qa = _full_qa("SOLO_FEMALE")
    qa["video_check"] = "belirsiz"
    loop_result, _, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert loop_result[14] is False

    source = tmp_path / "input.mp4"
    source.write_bytes(b"video")
    output = tmp_path / "render.mp4"
    stable_wav = tmp_path / "stable.wav"

    def fake_render(*_args, **_kwargs):
        Path(output).write_bytes(b"rendered")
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
    assert payload["qa_pass"] is False
    assert payload["final_video"] == ""
    assert render.call_count == 0, "doğrulanamamış çekirdek render edilmez"


# --- 7) Caption kontrolü eksikse video + güvenli Threads durmaz ---------------

def test_final_qa_approved_social_text_is_not_relocked_after_qa(tmp_path):
    calls = []

    def lock_before_qa(_reels, caption, threads, _facts, _log):
        calls.append((caption["reels_aciklamasi"], threads["threads_aciklamasi"]))
        return caption, threads

    with patch.object(pipeline, "_otv_sosyal_kilitle", side_effect=lock_before_qa):
        result, _agentic_calls, _logs = _run_loop(
            tmp_path, _full_qa("SOLO_FEMALE"), mode="SOLO_FEMALE",
        )

    assert len(calls) == 1, "social lock must run before QA, not mutate approved text after it"
    assert result[8]["reels_aciklamasi"] == "Reddedilebilen caption"
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"


def test_eksik_caption_kontrolu_yalniz_captioni_karantinaya_alir(tmp_path):
    qa = _full_qa("SOLO_FEMALE")
    qa.pop("caption_check")
    result, calls, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert result[14] is True, "çekirdek video devam eder"
    assert result[10]["overall"] == "FAIL"
    assert set(_quarantines(result)) == {"caption"}
    assert _quarantines(result)["caption"]["status"] == "QUARANTINE_ASSET"
    assert _quarantines(result)["caption"]["checks"] == ["caption_check"]
    assert _quarantines(result)["caption"]["rejections"] == [
        {"check": "caption_check", "asset": "caption", "type": "missing"}
    ]
    assert result[8]["reels_aciklamasi"] == "", "doğrulanmamış caption teslim edilmez"
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads", "sağlam Threads durmaz"
    assert len(calls) == 1, "eksik kontrol için ek üretim yapılmaz"


def test_eksik_hashtag_kontrolu_da_captioni_etkiler_threads_etkilemez(tmp_path):
    qa = _full_qa("DUO")
    qa.pop("hashtag_check")
    result, _, _ = _run_loop(tmp_path, qa, mode="DUO")
    assert result[14] is True
    assert set(_quarantines(result)) == {"caption"}
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"


# --- 8) Threads kontrolü eksikse video + güvenli caption durmaz ---------------

@pytest.mark.parametrize("value", [None, "belirsiz"])
def test_eksik_veya_belirsiz_threads_kontrolu_yalniz_threadsi_karantinaya_alir(tmp_path, value):
    qa = _full_qa("SOLO_FEMALE")
    if value is None:
        qa.pop("threads_check")
    else:
        qa["threads_check"] = value
    result, calls, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert result[14] is True, "çekirdek video devam eder"
    assert set(_quarantines(result)) == {"threads"}
    assert _quarantines(result)["threads"]["status"] == "QUARANTINE_ASSET"
    assert _quarantines(result)["threads"]["rejections"] == [
        {"check": "threads_check", "asset": "threads",
         "type": "missing" if value is None else "unknown"}
    ]
    assert result[8]["reels_aciklamasi"] == "Reddedilebilen caption", "güvenli caption durmaz"
    assert result[9]["threads_aciklamasi"] == ""
    assert len(calls) == 1


# --- 5) İlgili olmayan kontrol MISSING → gereksiz ret oluşmaz -----------------

def test_eksik_kapak_kontrolu_hicbir_varligi_geri_cevmez(tmp_path):
    qa = _full_qa("DUO")
    qa.pop("cover_check")
    qa.pop("visual_match_check")
    result, _, logs = _run_loop(tmp_path, qa, mode="DUO")
    assert result[14] is True
    assert result[10]["overall"] == "PASS", "nonblocking kapak kontrolü çekirdeği durdurmaz"
    assert not _quarantines(result)
    assert result[8]["reels_aciklamasi"] == "Reddedilebilen caption"
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert result[10]["unverified_checks"] == ["cover_check", "visual_match_check"]
    assert any("Kapak kontrolü eksik/belirsiz" in line for line in logs)


def test_eksik_caption_kontrolu_ilgisiz_ciktiya_ret_olusturmaz(tmp_path):
    qa = _full_qa("SOLO_FEMALE")
    qa.pop("caption_check")
    result, _, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert result[14] is True
    assert "threads" not in _quarantines(result), "ilgisiz varlık karantinaya girmez"
    assert result[10]["overall"] == "FAIL"  # yalnız caption kapsamı


# --- 6) SOLO ve DUO için farklı kontrol gereksinimleri ------------------------

def test_zorunlu_cekirdek_kontrolleri_mode_sozlesmesi():
    duo = _zorunlu_cekirdek_kontrolleri("DUO")
    solo = _zorunlu_cekirdek_kontrolleri("SOLO_FEMALE")
    assert QA_CORE_REQUIRED_CHECKS <= duo
    assert QA_CORE_REQUIRED_CHECKS <= solo
    assert (QA_DUO_SCRIPT_REQUIRED_CHECKS | {"curiosity_arc_check", "payoff_check"}) <= duo
    assert not QA_DUO_SCRIPT_REQUIRED_CHECKS & solo, "SOLO'da duo/tts/repetition üçlüsü zorunlu değil"
    assert not {"curiosity_arc_check", "payoff_check"} & solo, "SOLO'da arc/payoff uygulanmaz"
    assert _zorunlu_cekirdek_kontrolleri("SOLO_MALE") == solo


def test_solo_zorunlu_olmayan_duo_uclusunu_ve_arc_i_istemez(tmp_path):
    qa = _full_qa("SOLO_FEMALE")
    for check in ("duo_check", "tts_check", "repetition_check",
                  "curiosity_arc_check", "payoff_check"):
        qa.pop(check, None)
    state, model, _logs = _calistir(qa, mode="SOLO_FEMALE")
    assert state["overall"] == "PASS"
    assert "qa_unavailable" not in state
    assert model == "fake-model"

    result, _, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert not _quarantines(result)


@pytest.mark.parametrize("check", sorted(QA_DUO_SCRIPT_REQUIRED_CHECKS | {"curiosity_arc_check", "payoff_check"}))
def test_duo_zorunlu_kontrolu_eksikse_qa_gecmez(check):
    qa = _full_qa("DUO")
    qa.pop(check)
    state, _model, _logs = _calistir(qa, mode="DUO")
    assert state["overall"] == "FAIL"
    assert state.get("qa_unavailable") is True
    assert check in state["reason"]


def test_solo_eksik_uclusu_duo_gereksinimiyle_karistirilmaz():
    # SOLO'da eksik trio zorunlu değilken DUO'da zorunludur: aynı fixture
    # farklı modda farklı sonuç üretir.
    qa = _full_qa("DUO")
    for check in QA_DUO_SCRIPT_REQUIRED_CHECKS:
        qa.pop(check)
    duo_state, _, _ = _calistir(qa, mode="DUO")
    solo_state, _, _ = _calistir(qa, mode="SOLO_MALE")
    assert duo_state.get("qa_unavailable") is True
    assert solo_state["overall"] == "PASS"


# --- 10) Birden fazla kontrol bir arada → PASS yanlışlıkla oluşmaz -------------

def test_iki_eksik_sosyal_kontrol_ayn_anda_cekirdege_ret_uretmez(tmp_path):
    qa = _full_qa("SOLO_FEMALE")
    qa.pop("caption_check")
    qa.pop("threads_check")
    result, _, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert result[14] is True, "çekirdek güvenli"
    assert set(_quarantines(result)) == {"caption", "threads"}
    assert result[10]["overall"] == "FAIL", "genel sonuç PASS'a dönüşmez"
    assert result[8]["reels_aciklamasi"] == ""
    assert result[9]["threads_aciklamasi"] == ""


def test_tek_belirsiz_kontrol_bircok_pass_arasinda_passi_ortmez():
    qa = _full_qa("DUO")
    qa["length_check"] = "ok"  # diğer tüm kontroller açık PASS
    state, _model, _logs = _calistir(qa, mode="DUO")
    assert state["overall"] == "FAIL"
    assert state.get("qa_unavailable") is True
    assert "length_check" in state["reason"]


# --- 2) Gerekli kontrol FAIL → doğru etki alanında ret (gerçek QA yolu) -------

def test_eksik_degil_acik_fail_sosyal_varlik_kapsamini_degistirmez(tmp_path):
    qa = _full_qa("SOLO_FEMALE")
    qa["overall"] = "FAIL"
    qa["regeneration_targets"] = ["CAPTION_FAIL"]
    qa["caption_check"] = "FAIL: açıklama yanlış bilgiyi tekrar ediyor"
    result, calls, _ = _run_loop(tmp_path, qa, mode="SOLO_FEMALE")
    assert result[14] is True
    assert set(_quarantines(result)) == {"caption"}
    assert _quarantines(result)["caption"]["rejections"] == [
        {"check": "caption_check", "asset": "caption", "type": "factual"}
    ]
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert len(calls) == 1


# --- Teslimat sınırı: karantina Telegram worker'da uygulanır ------------------

def _loop_result(tmp_path, check, mode="SOLO_FEMALE"):
    qa = _full_qa(mode)
    qa.pop(check)
    result, _, _ = _run_loop(tmp_path, qa, mode=mode)
    assert result[14] is True
    assert set(_quarantines(result)) == {"caption" if check in QA_ASSET_REQUIRED_CHECKS["caption"] else "threads"}
    return result


class _Log:
    def __call__(self, message):
        pass

    def close_stage(self):
        pass

    def flush_progress(self):
        pass

    def finish_timing(self, *_args):
        pass


@pytest.mark.parametrize("asset,check", [
    ("caption", "caption_check"),
    ("threads", "threads_check"),
])
def test_eksik_kontrol_karantinasi_text_worker_teslimatinda_uygulanir(tmp_path, asset, check):
    loop_result = _loop_result(tmp_path, check)
    result = {
        "final_video": "", "reels_aciklamasi": "YASAK CAPTION",
        "reels_hashtagleri": ["oto"], "threads_aciklamasi": "YASAK THREADS",
        "seslendirme_metni": "Güvenli senaryo", "ses_modu": "SOLO_FEMALE",
        "qa_pass": loop_result[14], "qa_result": loop_result[10],
    }
    # Karantinaya girmeyen varlık güvenli metnini taşır; karantinadaki varlık
    # payload'da riskli metinle kalır — worker bunu teslim etmemek zorunda.
    if asset == "caption":
        result["threads_aciklamasi"] = "Güvenli Threads"
    else:
        result["reels_aciklamasi"] = "Güvenli caption"
    sent, reports, documents = [], [], []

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
         patch.object(worker, "_write_pipeline_result",
                      side_effect=lambda doc, *a, **k: documents.append(doc)):
        worker.process_text("örnek")
    assert not any("YASAK" in message for message in sent)
    assert any(("Güvenli Threads" if asset == "caption" else "Güvenli caption") in message for message in sent)
    assert "Karantinada; gönderilmedi" in reports[0]
    assert "Karantinada; gönderilmedi" in reports[-1]
    assert documents[0][asset] == ""
    assert documents[0]["telegram_delivery_status"][asset] == "quarantined"


@pytest.mark.parametrize("asset,check", [
    ("caption", "caption_check"),
    ("threads", "threads_check"),
])
def test_eksik_kontrol_karantinasi_video_worker_teslimatinda_uygulanir(tmp_path, asset, check):
    loop_result = _loop_result(tmp_path, check)
    source, final = tmp_path / "in.mp4", tmp_path / "out.mp4"
    source.write_bytes(b"test-video")
    final.write_bytes(b"test-final")
    result = {
        "final_video": str(final), "reels_aciklamasi": "YASAK CAPTION",
        "reels_hashtagleri": ["oto"], "threads_aciklamasi": "YASAK THREADS",
        "seslendirme_metni": "Güvenli senaryo", "ses_modu": "SOLO_FEMALE",
        "qa_pass": loop_result[14], "qa_result": loop_result[10],
    }
    if asset == "caption":
        result["threads_aciklamasi"] = "Güvenli Threads"
    else:
        result["reels_aciklamasi"] = "Güvenli caption"
    sent, reports, documents = [], [], []

    def send(text):
        if "pipeline başlatılıyor" in str(text):
            return {"result": {"message_id": 1}}
        sent.append(str(text))
        return {"ok": True}

    with patch.object(worker, "send_message", side_effect=send), \
         patch.object(worker, "edit_message", side_effect=lambda _id, text: reports.append(text)), \
         patch.object(worker, "send_video", side_effect=lambda path, caption: sent.append("VIDEO:" + Path(path).name)), \
         patch.object(worker, "SmartRouter", return_value=object()), \
         patch.object(worker, "video_duration", return_value=10), \
         patch.object(worker, "_gemini_analiz_girdisi", return_value=(None, {})), \
         patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", _Log(), lambda *a, **k: None)), \
         patch.object(worker, "pipeline_calistir", return_value=result), \
         patch.object(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir", side_effect=lambda p, *a: p), \
         patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: documents.append(doc)):
        worker.process(tmp_path / "in.mp4")
    assert documents, "teslimat raporu yazılmalı"
    assert "VIDEO:out.mp4" in sent
    assert not any("YASAK" in message for message in sent)
    assert any(("Güvenli Threads" if asset == "caption" else "Güvenli caption") in message for message in sent)
    assert "karantinada" in reports[0] and "gönderilmedi" in reports[0]
    assert documents[0][asset] == ""
