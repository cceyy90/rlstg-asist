"""B5: Final QA denetlediği kapak başlığı gerçekten kullanılan aday olmalı."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import pipeline
from core.kapak import kapak_hazirla
from core.kapak_baslik import basliklari_sirala
from telegram import telegram_pipeline_worker as worker


TITLES = [
    {"ust": "BİRİNCİ BAŞLIK", "alt": "Birinci adayın alt başlığı", "vurgu": "alt başlığı"},
    {"ust": "İKİNCİ BAŞLIK", "alt": "İkinci adayın alt başlığı", "vurgu": "alt başlığı"},
    {"ust": "ÜÇÜNCÜ BAŞLIK", "alt": "Üçüncü adayın alt başlığı", "vurgu": "alt başlığı"},
]
NEW_TITLES = [
    {"ust": "YENİ BİRİNCİ", "alt": "Yeni birinci adayın açıklaması", "vurgu": "açıklaması"},
    {"ust": "YENİ İKİNCİ", "alt": "Yeni ikinci adayın açıklaması", "vurgu": "açıklaması"},
]
OK = "PASS: kontrol uygulandı ve sorun bulunmadı"


def _qa():
    return {**{key: OK for key in (
        "fact_check", "model_check", "video_check", "current_data_check", "tone_check",
        "viral_priority_check", "hook_check", "length_check", "brand_check", "caption_check",
        "hashtag_check", "threads_check", "cover_check", "visual_match_check",
    )}, "narrative_axis_check": "PASS: eksen kilidiyle uyumlu, kanıtsız teknik iddia yok",
        "overall": "PASS", "regeneration_targets": []}


def _cover_fail(targets=None, check="cover_check"):
    return {**_qa(), "overall": "FAIL", "regeneration_targets": targets or ["COVER_FAIL"],
            check: "FAIL: kapak ilk cümleyi tekrar ediyor"}


def _expert(index=1, low=False):
    return {"secilen_index": index, "secim_gerekcesi": "Aday videoyla uyumlu.",
            "degerlendirmeler": [{"index": i, "durdurma_gucu": 8, "merak_acigi": 8,
                                   "netlik": 8, "dogruluk": 2 if low else 8,
                                   "video_uyumu": 8, "gerekce": "Somut aday."}
                                  for i in range(3)]}


class _Router:
    def __init__(self, qa, expert=None):
        self.qa = iter(qa)
        self.expert = iter(expert) if expert is not None else iter([_expert()])
        self.expert_calls, self.qa_calls = [], []

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        props = schema.get("properties", {})
        if "secilen_index" in props:
            self.expert_calls.append((content, prompt))
            value = next(self.expert)
            if isinstance(value, Exception):
                raise value
            return value, "expert"
        if "overall" in props:
            self.qa_calls.append((content, prompt))
            return dict(next(self.qa)), "qa"
        raise AssertionError("Beklenmeyen model çağrısı")


def _agentic(wav, titles):
    return ({"seslendirme_metni": "Güvenli seslendirme.", "kapak_basliklari": [dict(x) for x in titles],
             "hook_families": [{"kapak_ana": titles[0]["ust"], "kapak_alt": titles[0]["alt"],
                                "ilk_uc_saniye": "Açılış kancası"}] if titles else []},
            "writer", {"mode": "SOLO_FEMALE"},
            {"contract": {"mode": "SOLO_FEMALE"}, "critic": {}}, True, "tts", "SOLO_FEMALE", str(wav),
            {"reels_aciklama": "Güvenli caption", "reels_hashtag": ["oto"]})


def _run(tmp_path, qa, expert=None, titles=TITLES, regenerated=None):
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF-fake-wav")
    router = _Router(qa, expert)
    logs = []

    def renew(*_args, **_kwargs):
        if regenerated is False:
            return None
        if regenerated is None:
            return _agentic(wav, titles)[0]
        return _agentic(wav, regenerated)[0]

    with patch.object(pipeline, "agentic_icerik_uretimi", return_value=_agentic(wav, titles)) as agentic, \
         patch.object(pipeline, "_critic_kayitli_onay_gecerli_mi", return_value=True), \
         patch.object(pipeline, "kapaklari_yeniden_uret", side_effect=renew) as hook, \
         patch.object(pipeline, "_caption_calistir", return_value=({"reels_aciklamasi": "Yenilenmiş caption", "reels_hashtagleri": ["oto"]}, "caption")), \
         patch.object(pipeline, "_threads_calistir", return_value=({"threads_aciklamasi": "Güvenli Threads"}, "threads")):
        result = pipeline._qa_regeneration_loop(
            router, {}, {}, {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
        )
    return result, router, agentic, hook, logs


def _selected_qa_content(router, index=0):
    return router.qa_calls[index][0].split("### SEÇİLEN KAPAK\n", 1)[1].split("\n\n", 1)[0]


def test_second_title_is_selected_before_qa_and_verified(tmp_path):
    result, router, agentic, hook, _ = _run(tmp_path, [_qa()])
    assert len(router.expert_calls) == len(router.qa_calls) == 1
    assert "İKİNCİ BAŞLIK" in _selected_qa_content(router)
    assert "BİRİNCİ BAŞLIK" not in _selected_qa_content(router)
    assert result[0]["kapak_basliklari"][0]["ust"] == "İKİNCİ BAŞLIK"
    assert sum(bool(x.get("secilen")) for x in result[0]["kapak_basliklari"]) == 1
    assert result[0]["hook_families"][0]["kapak_ana"] == "İKİNCİ BAŞLIK"
    assert result[0]["kapak_secim"]["status"] == "VERIFIED"
    assert result[10]["cover_asset_status"]["status"] == "VERIFIED"
    assert result[14] is True
    agentic.assert_called_once()
    hook.assert_not_called()


def test_regenerated_titles_are_reselected_before_next_qa(tmp_path):
    result, router, agentic, hook, _ = _run(
        tmp_path, [_cover_fail(), _qa()], expert=[_expert(), _expert(1)], regenerated=NEW_TITLES,
    )
    assert len(router.expert_calls) == len(router.qa_calls) == 2
    assert "İKİNCİ BAŞLIK" in _selected_qa_content(router, 0)
    assert "YENİ İKİNCİ" in _selected_qa_content(router, 1)
    assert "BİRİNCİ BAŞLIK" not in _selected_qa_content(router, 1)
    assert result[0]["kapak_basliklari"][0]["ust"] == "YENİ İKİNCİ"
    assert result[0]["kapak_secim"]["status"] == "VERIFIED"
    assert result[10]["cover_asset_status"]["status"] == "VERIFIED"
    assert result[14] is True
    agentic.assert_called_once()
    hook.assert_called_once()


def test_same_regenerated_set_reuses_expert_and_persistent_cover_fail_is_not_verified(tmp_path):
    result, router, agentic, hook, _ = _run(tmp_path, [_cover_fail()] * 3)
    assert len(router.expert_calls) == 1
    assert len(router.qa_calls) == 3
    assert all("İKİNCİ BAŞLIK" in _selected_qa_content(router, i) for i in range(3))
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert result[10]["nonblocking_targets"] == ["COVER_FAIL"]
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    assert result[0]["kapak_secim"]["status"] == "UNVERIFIED"
    assert not any(x.get("secilen") for x in result[0]["kapak_basliklari"])
    assert "secilen_kapak" not in result[0] or result[0]["secilen_kapak"] is None
    agentic.assert_called_once()
    assert hook.call_count == 2


@pytest.mark.parametrize("expert", [RuntimeError("503"), _expert(low=True), {}])
def test_expert_failure_or_low_truth_never_autoselects_first_title(tmp_path, expert):
    result, router, agentic, hook, _ = _run(tmp_path, [_qa()], expert=[expert])
    assert len(router.expert_calls) == len(router.qa_calls) == 1
    assert "YOK" in _selected_qa_content(router)
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    assert result[0]["kapak_secim"]["status"] == "UNVERIFIED"
    assert not any(x.get("secilen") for x in result[0]["kapak_basliklari"])
    assert not result[0].get("secilen_kapak")
    agentic.assert_called_once()
    hook.assert_not_called()


@pytest.mark.parametrize("value", [None, "belirsiz", "PASS", "PASS: iyi; FAIL: kötü",
                                   "PASS: görsel zaman çizelgesi yok", "PASS: kapak başlığı belirsiz"])
def test_missing_or_ambiguous_cover_checks_only_skip_cover(tmp_path, value):
    qa = _qa()
    if value is None:
        qa.pop("visual_match_check")
    else:
        qa["visual_match_check"] = value
    result, router, agentic, hook, _ = _run(tmp_path, [qa])
    assert len(router.expert_calls) == len(router.qa_calls) == 1
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert "visual_match_check" in result[10]["unverified_checks"]
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    assert not result[0].get("secilen_kapak")
    agentic.assert_called_once()
    hook.assert_not_called()


@pytest.mark.parametrize("value, targets", [(None, []), ("UNKNOWN: seçili kapak yok", []),
                                             ("belirsiz", ["COVER_FAIL"])])
def test_cover_ambiguity_does_not_turn_overall_fail_into_core_failure(tmp_path, value, targets):
    qa = _qa()
    qa.update(overall="FAIL", regeneration_targets=targets)
    if value is None:
        qa.pop("cover_check")
    else:
        qa["cover_check"] = value
    result, router, agentic, hook, _ = _run(tmp_path, [qa])
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    assert len(router.expert_calls) == len(router.qa_calls) == 1
    agentic.assert_called_once()
    hook.assert_not_called()


@pytest.mark.parametrize("check", ["cover_check", "visual_match_check"])
def test_cover_failure_misrouted_to_voiceover_stays_cover_only(tmp_path, check):
    result, router, agentic, hook, _ = _run(
        tmp_path, [_cover_fail(["VOICEOVER_FAIL"], check), _qa()], regenerated=NEW_TITLES,
        expert=[_expert(), _expert(1)],
    )
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert result[10]["cover_asset_status"]["status"] == "VERIFIED"
    assert len(router.expert_calls) == 2
    agentic.assert_called_once()
    hook.assert_called_once()


def test_cover_only_factual_rejection_never_quarantines_social_or_blocks_core(tmp_path):
    qa = {**_qa(), "overall": "FAIL", "regeneration_targets": ["FACT_FAIL"],
          "fact_check": "FAIL: kapak başlığında yanlış fiyat var"}
    result, router, agentic, hook, _ = _run(tmp_path, [qa] * 3)
    assert result[14] is True
    assert result[10]["overall"] == "PASS"
    assert result[10]["nonblocking_targets"] == ["COVER_FAIL"]
    assert not result[10].get("social_asset_status")
    assert result[8]["reels_aciklamasi"] == "Güvenli caption"
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    assert len(router.expert_calls) == 1
    agentic.assert_called_once()
    assert hook.call_count == 2


def test_cover_and_caption_fact_scope_never_reruns_voice(tmp_path):
    qa = {**_qa(), "overall": "FAIL", "regeneration_targets": ["FACT_FAIL", "VOICEOVER_FAIL"],
          "fact_check": "FAIL: kapak ve caption içinde yanlış fiyat var"}
    result, _, agentic, hook, _ = _run(tmp_path, [qa] * 3)
    assert result[14] is True
    assert result[10]["overall"] == "FAIL"
    assert set(result[10]["social_asset_status"]) == {"caption"}
    assert result[8]["reels_aciklamasi"] == ""
    assert result[9]["threads_aciklamasi"] == "Güvenli Threads"
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    agentic.assert_called_once()
    assert hook.call_count == 2


def test_fact_rejection_with_explicit_voice_scope_still_blocks_core(tmp_path):
    qa = {**_qa(), "overall": "FAIL", "regeneration_targets": ["FACT_FAIL"],
          "fact_check": "FAIL: seslendirme ve kapak yanlış fiyat söylüyor"}
    result, _, agentic, hook, _ = _run(tmp_path, [qa, qa])
    assert result[14] is False
    assert result[10]["overall"] == "FAIL"
    assert "VOICEOVER_FAIL" in result[10]["regeneration_targets"]
    assert not result[10].get("social_asset_status")
    assert agentic.call_count == 2
    hook.assert_not_called()


def test_no_selection_ignores_cover_only_target_without_hook_retry(tmp_path):
    result, router, agentic, hook, _ = _run(
        tmp_path, [_cover_fail()], expert=[_expert(low=True)],
    )
    assert result[14] is True
    assert result[10]["cover_asset_status"]["status"] == "UNVERIFIED"
    assert len(router.expert_calls) == len(router.qa_calls) == 1
    agentic.assert_called_once()
    hook.assert_not_called()


def test_social_regeneration_reuses_expert_for_same_titles(tmp_path):
    qa = {**_qa(), "overall": "FAIL", "regeneration_targets": ["CAPTION_FAIL"],
          "caption_check": "FAIL: 600 karakter altında"}
    result, router, agentic, hook, _ = _run(tmp_path, [qa, _qa()])
    assert len(router.expert_calls) == 1
    assert len(router.qa_calls) == 2
    assert result[14] is True
    assert result[10]["cover_asset_status"]["status"] == "VERIFIED"
    agentic.assert_called_once()
    hook.assert_not_called()


def test_single_candidate_uses_qa_without_expert_call(tmp_path):
    result, router, _, _, _ = _run(tmp_path, [_qa()], titles=[TITLES[0]])
    assert not router.expert_calls
    assert "BİRİNCİ BAŞLIK" in _selected_qa_content(router)
    assert result[0]["kapak_secim"]["kaynak"] == "tek_aday"
    assert result[10]["cover_asset_status"]["status"] == "VERIFIED"


def test_reordering_clears_previous_selected_flags():
    titles = [dict(TITLES[0], secilen=True), dict(TITLES[1], secilen=True)]
    ordered = basliklari_sirala(titles, 1)
    assert [bool(x.get("secilen")) for x in ordered] == [True, False]
    assert all(x.get("secilen") for x in titles)
    assert not any(x.get("secilen") for x in basliklari_sirala(titles, None))


def test_unverified_cover_never_extracts_frames_in_direct_orchestration(tmp_path):
    reels = {"kapak_basliklari": [dict(TITLES[0], secilen=True)],
             "kapak_secim": {"kaynak": "model", "status": "UNVERIFIED"}}
    with patch("core.kapak.kapak_karesi_sec") as frame:
        assert kapak_hazirla(object(), "x.mp4", 10, reels, {}, {}, {}, "", lambda *_: None, tmp_path) is None
    frame.assert_not_called()


def test_worker_never_reports_unverified_title_or_frame_as_selected():
    result = {"kapak_basliklari": [dict(TITLES[0], secilen=True)],
              "kapak": {"saniye": 2, "kare_kaynagi": "model"},
              "qa_result": {"cover_asset_status": {"status": "UNVERIFIED"}}}
    assert "doğrulanmadı" in worker._secilen_kapak_etiketi(result)
    assert "BİRİNCİ BAŞLIK" not in worker._secilen_kapak_etiketi(result)
    assert "uygulanmadı" in worker._kapak_karesi_etiketi(result)


def test_pipeline_skips_frame_extraction_but_renders_safe_video(tmp_path):
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF-fake-wav")
    video = tmp_path / "input.mp4"
    video.write_bytes(b"video")
    router = _Router([_qa()], [_expert(low=True)])
    logs = []

    def render(_video, _audio, output, *_args, **_kwargs):
        Path(output).write_bytes(b"final-video")
        return True

    with patch.object(pipeline, "_forensic_analiz_calistir", return_value=({}, "forensic")), \
         patch.object(pipeline, "_research_calistir", return_value=({}, "research")), \
         patch.object(pipeline, "_editorial_calistir", return_value=({}, "editorial")), \
         patch.object(pipeline, "agentic_icerik_uretimi", return_value=_agentic(wav, TITLES)), \
         patch.object(pipeline, "_critic_kayitli_onay_gecerli_mi", return_value=True), \
         patch.object(pipeline, "_threads_calistir", return_value=({"threads_aciklamasi": "Güvenli Threads"}, "threads")), \
         patch.object(pipeline, "KAPAK_AKTIF", True), \
         patch.object(pipeline, "ALTYAZI_AKTIF", False), \
         patch.object(pipeline, "gecici_dosya_yolu", side_effect=lambda prefix, ext: str(tmp_path / f"{prefix}.{ext}")), \
         patch.object(pipeline, "medya_raporu", return_value={}), \
         patch.object(pipeline, "kapak_hazirla") as frame, \
         patch.object(pipeline, "video_ve_sesi_birlestir", side_effect=render) as video_render:
        result = pipeline.pipeline_calistir(router, b"video", "video/mp4", str(video), "", "", 30,
                                            "dengeli", "Autonoe", logs.append)
    assert result["qa_pass"] is True
    assert result["final_video"]
    assert result["kapak"] == {}
    assert result["qa_result"]["cover_asset_status"]["status"] == "UNVERIFIED"
    frame.assert_not_called()
    video_render.assert_called_once()
    assert video_render.call_args.kwargs["kapak"] is None


def test_cover_only_otv_issue_targets_cover_not_caption():
    fact = {"vergi_kilidi": {"durum": "KESIN", "oran": 220}}
    reels = {"seslendirme_metni": "ÖTV yüzde iki yüz yirmi.",
             "kapak_basliklari": [{"ust": "ÖTV", "alt": "Vergi yüzde yetmiş"}]}
    qa = pipeline._otv_qa_zorla({"overall": "PASS", "regeneration_targets": []}, reels, {}, {}, fact, lambda *_: None)
    assert qa["overall"] == "FAIL"
    assert "COVER_FAIL" in qa["regeneration_targets"]
    assert "CAPTION_FAIL" not in qa["regeneration_targets"]
    assert "VOICEOVER_FAIL" not in qa["regeneration_targets"]
    assert "seslendirme" not in qa["fact_check"]
    _, targets, _ = pipeline._qa_sonucunu_coz(qa, reels, 30, lambda *_: None)
    assert targets == ["COVER_FAIL"]


def test_generic_fact_scope_still_fails_closed_even_with_cover_hint():
    qa = {**_cover_fail(), "regeneration_targets": ["FACT_FAIL", "COVER_FAIL"],
          "fact_check": "FAIL: doğrulanmamış fiyat var"}
    _, targets, _ = pipeline._qa_sonucunu_coz(qa, {}, 30, lambda *_: None)
    assert targets == ["VOICEOVER_FAIL", "COVER_FAIL"]


def test_invalid_cover_regeneration_never_erases_safe_narration(tmp_path):
    result, router, agentic, hook, _ = _run(tmp_path, [_cover_fail(), _qa()], regenerated=False)
    assert result[14] is True
    assert result[0]["seslendirme_metni"] == "Güvenli seslendirme."
    assert result[0]["kapak_basliklari"][0]["ust"] == "İKİNCİ BAŞLIK"
    assert len(router.expert_calls) == 1
    assert hook.call_count == 1
    agentic.assert_called_once()


def test_text_entrypoint_selects_once_before_qa(tmp_path):
    wav = tmp_path / "voice.wav"
    wav.write_bytes(b"RIFF-fake-wav")
    router = _Router([_qa()], [_expert()])
    with patch.object(pipeline, "_research_calistir", return_value=({}, "research")), \
         patch.object(pipeline, "_editorial_calistir", return_value=({}, "editorial")), \
         patch.object(pipeline, "_anlatim_modu_arka_planda") as mode, \
         patch.object(pipeline, "agentic_icerik_uretimi", return_value=_agentic(wav, TITLES)), \
         patch.object(pipeline, "_critic_kayitli_onay_gecerli_mi", return_value=True), \
         patch.object(pipeline, "_threads_calistir", return_value=({"threads_aciklamasi": "Güvenli Threads"}, "threads")):
        mode.return_value.result.return_value = {}
        result = pipeline.metin_pipeline_calistir(router, "Güvenli metin", "dengeli", "Autonoe", lambda *_: None)
    assert result["qa_pass"] is True
    assert len(router.expert_calls) == len(router.qa_calls) == 1
    assert "İKİNCİ BAŞLIK" in _selected_qa_content(router)
    assert result["kapak_basliklari"][0]["ust"] == "İKİNCİ BAŞLIK"
    assert result["qa_result"]["cover_asset_status"]["status"] == "VERIFIED"
