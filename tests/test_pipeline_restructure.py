"""Yeniden yapılandırma regresyon testleri.

Korunan davranışlar:
  * _qa_regeneration_loop 15'lü döndürme sıralaması; DUO_SCRIPT_FAIL her durumda
    blocking, yalnız sosyal katman hataları sınırlı nonblocking davranışına sahip.
  * Research tamamen düşerse yalnızca OBSERVED gerçeklerle Fact Lock fallback'i.
  * Caption/Threads sosyal koruması: artifact/boş çıktı reddi + Fact Lock fallback'i.
  * Agentic reels_state'in turkiye_ilgi_kancasi alanını Fact Lock'tan doldurması.
"""
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core.pipeline import (
    _caption_calistir,
    _qa_calistir,
    _qa_regeneration_loop,
    _qa_sonucunu_coz,
    _research_calistir,
    _solo_duo_qa_korumasini_uygula,
    _threads_calistir,
    _threads_state_normalize,
)
from core.agentic import agentic_icerik_uretimi
from core.media import gecici_ses_yolu


class _FakeRouter:
    def __init__(self, value, raise_exc=None):
        self.value = value
        self.raise_exc = raise_exc
        self.calls = 0

    def metin_uret(self, content, prompt, schema, log, arama_kullan=False, **_):
        self.calls += 1
        if self.raise_exc:
            raise self.raise_exc
        return self.value, "fake-model"


class _SequenceRouter:
    """Return a deterministic sequence of QA responses/errors for retry tests."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def metin_uret(self, content, prompt, schema, log, arama_kullan=False, **_):
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        response = self.responses[index]
        if isinstance(response, BaseException):
            raise response
        return response, "fake-model"


def _make_wav(path):
    Path(path).write_bytes(b"RIFF-fake-wav")
    return str(path)


class _AgenticRouter:
    """Agentic döngüdeki ajanları sırayla yanıtlar."""

    def __init__(self):
        self.calls = 0
        self.schemas = []

    def metin_uret(self, content, prompt, schema, log, arama_kullan=False, **_):
        self.calls += 1
        self.schemas.append(schema)
        props = schema.get("properties", {})
        if "kronik_sikayetler" in props:
            return {"kronik_sikayetler": [], "turkiye_ozel_magduriyet": "", "viral_kan_mali": ""}, "m"
        if "kapak_basliklari" in props:
            return {
                "secilen_sablon": "Ters_Kose",
                "kapak_basliklari": [
                    {"ust": "BU SUV NORMAL DEĞİL", "alt": "Aile arabası gibi duruyor ama değil"},
                    {"ust": "GERÇEK RAKAM ŞOK", "alt": "Kağıt üzerindeki rakam gerçeği anlatmıyor"},
                    {"ust": "KİMSE BEKLEMİYORDU", "alt": "Sonuna kadar izleyince mesele netleşiyor"},
                    {"ust": "ALMADAN ÖNCE İZLE", "alt": "Bu kararı vermeden önce bunu bil"},
                    {"ust": "DETAY FARKI BÜYÜK", "alt": "Kullanıcıların şikayet ettiği nokta bu"},
                ],
                "kapak_metni": "BU SUV NORMAL DEĞİL",
                "ilk_3_saniye_kanca": "Bu fiyat herkesi şaşırttı",
            }, "m"
        if "segments" in props:
            return {
                "segments": [
                    {"speaker": "female", "tts_tag": "", "text": "Bu fiyat gerçek mi?"},
                    {"speaker": "male", "tts_tag": "", "text": "Türkiye fiyatı değil."},
                ],
                "yorum_tetikleyici_soru": "Siz alır mıydınız?",
            }, "m"
        if "score" in props:
            return {
                "score": 8,
                "dimensions": {
                    name: {"score": 8, "reason": "boyut yeterli."}
                    for name in ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
                },
                "approved": True,
                "feedback": "",
            }, "m"
        return {"reels_baslik": "T", "reels_aciklama": "açıklama", "reels_hashtag": ["#oto"]}, "m"

    def ses_uret(self, text, voice, output, log, hiz_carpani=1.0, **kwargs):
        _make_wav(output)
        return True, "fake-tts"




class _ControlledSelectionRouter(_AgenticRouter):
    """Returns valid Writer/Critic/Selector results for durable selection resume tests."""

    def __init__(self):
        super().__init__()
        self.tts_calls = 0

    def ses_uret(self, text, voice, output, log, hiz_carpani=1.0, **kwargs):
        self.tts_calls += 1
        return super().ses_uret(text, voice, output, log, hiz_carpani=hiz_carpani, **kwargs)

    def metin_uret(self, content, prompt, schema, log, arama_kullan=False, **kwargs):
        props = schema.get("properties", {})
        if "safety" in props and "dimensions" in props:
            names = props["dimensions"]["required"]
            return {
                "score": 8,
                "dimensions": {name: {"score": 8, "reason": "Yeterli."} for name in names},
                "approved": True,
                "safety": "SAFE",
                "safety_reason": "Fact Lock ile uyumlu.",
                "feedback": "",
            }, "selection-test"
        if "segments" in props:
            if "Autonoe" in prompt and "Charon" in prompt:
                speakers = ("female", "male")
            elif "Charon" in prompt:
                speakers = ("male", "male")
            else:
                speakers = ("female", "female")
            return {
                "segments": [
                    {
                        "speaker": speakers[0], "tts_tag": "[meraklı]",
                        "text": "Bu fiyat gerçek mi? İlk bakışta cazip görünüyor. Ama karar vermeden önce toplam maliyete bakmak gerekiyor.",
                    },
                    {
                        "speaker": speakers[1], "tts_tag": "[vurgulu]",
                        "text": "Evet, çünkü görünen rakam tek başına yeterli değil. Donanım ve kullanım koşulları hesabı değiştiriyor. Kararı verirken bütün tabloya bakmak gerekiyor.",
                    },
                ],
                "yorum_tetikleyici_soru": "Sizce değer mi?",
            }, "selection-test"
        if "winner_id" in props and "other_candidates" in props:
            ids = list(dict.fromkeys(re.findall(r'"id"\s*:\s*"([^"]+)"', content)))
            if not ids:
                raise ValueError("Aday ID bulunamadı")
            winner = ids[0]
            return {
                "winner_id": winner,
                "reason": "En iyi doğrulanmış aday.",
                "weakness": "Küçük anlatım tercihi.",
                "other_candidates": [
                    {"id": candidate_id, "reason": "Diğer aday daha zayıf."}
                    for candidate_id in ids[1:]
                ],
            }, "selection-test"
        return super().metin_uret(content, prompt, schema, log, arama_kullan=arama_kullan, **kwargs)


def _mock_duo_ses(router, segments, output_path, log, hiz_carpani=1.0):
    _make_wav(output_path)
    return True, "fake-duo-tts"


def _agentic_result(wav, mode="DUO"):
    speakers = [{"speaker": "female", "text": "a"}, {"speaker": "male", "text": "b"}]
    if mode == "SOLO_FEMALE":
        speakers = [{"speaker": "female", "text": "a"}, {"speaker": "female", "text": "b"}]
    elif mode == "SOLO_MALE":
        speakers = [{"speaker": "male", "text": "a"}, {"speaker": "male", "text": "b"}]
    duo_script = {
        "status": "ready",
        "segments": speakers,
        "contract": {"mode": mode},
        "critic": {
            "status": "approved", "score": 8, "approved": True, "evaluations": 1,
            "dimensions": {
                name: {"score": 8, "reason": "boyut yeterli."}
                for name in ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
            },
        },
    }
    return (
        {"seslendirme_metni": "metin", "kapak_basliklari": [], "turkiye_ilgi_kancasi": "kanca"},
        "m-reels",
        {"mode": mode},
        duo_script,
        True,
        "m-ses",
        mode,
        wav,
        {"reels_aciklama": "caption", "reels_hashtag": ["#oto"]},
    )


def _qa_pass():
    return {
        # PR-B (Issue #21/B2) sözleşmesi: zorunlu çekirdek (olgusal aile,
        # eksen, ton/viral, uzunluk, marka, kanca) + zorunlu sosyal (caption/
        # hashtag/threads) kontrolleri açık gerekçeli PASS hükmü taşır.
        "fact_check": "PASS: içerikteki iddialar Fact Lock ile uyumlu",
        "model_check": "PASS: başka model verisi karışmadı, kullanıcı notu korunuyor",
        "video_check": "PASS: videoda görülmeyen olay anlatılmıyor",
        "current_data_check": "PASS: zamanla duyarlı bilgiler Fact Lock ile tutarlı",
        "tone_check": "PASS: seçilen ton korunuyor",
        "viral_priority_check": "PASS: ana açı merkezde",
        "hook_check": "PASS: somut vaat var ve cevap hemen verilmiyor",
        "curiosity_arc_check": "PASS: bilgi aşamalı gelişiyor",
        "payoff_check": "PASS: final açılış vaadini karşılıyor",
        "duo_check": "PASS: diyalog karşılıklı ve doğal",
        "tts_check": "PASS: söz alma ritmi doğal, TTS transkripti korunuyor",
        "repetition_check": "PASS: gereksiz tekrar yok",
        "length_check": "PASS: kelime sayısı hedef aralıkta",
        "brand_check": "PASS: samimi halk ağzı tonu korunuyor",
        "cover_check": "PASS: kapak başlığı ilk cümleyi tekrar etmiyor",
        "visual_match_check": "PASS: seçilen hook görsel akışla uyumlu",
        "caption_check": "PASS: caption katman ve karakter kurallarına uygun",
        "hashtag_check": "PASS: tam 5 hashtag, yasaklı etiket yok",
        "threads_check": "PASS: 500 karakter altında, tartışma başlatan metin",
        # Ocak 2026: narrative_axis_check final QA şemasında ZORUNLU; eksik
        # fixture gerçek QA akışında doğrulanamaz sayılır (fail-closed).
        "narrative_axis_check": "PASS: eksen kilidiyle uyumlu, kanıtsız teknik iddia yok",
        "overall": "PASS",
        "regeneration_targets": [],
    }


class QaRegenerationLoopTests(unittest.TestCase):
    def _run_loop(self, qa_result, mode="DUO"):
        wav = _make_wav(gecici_ses_yolu())
        qa_results = qa_result if isinstance(qa_result, list) else [qa_result]
        qa_index = {"value": 0}
        agentic_ret = _agentic_result(wav, mode)

        def _qa_response(*_args, **_kwargs):
            index = min(qa_index["value"], len(qa_results) - 1)
            qa_index["value"] += 1
            return qa_results[index], "m-qa"

        with patch("core.pipeline.agentic_icerik_uretimi", return_value=agentic_ret), \
             patch("core.pipeline._qa_calistir", side_effect=_qa_response), \
             patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
            router = _FakeRouter({})
            logs = []
            result = _qa_regeneration_loop(
                router, {}, {}, {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
            )
        if os.path.exists(wav):
            os.remove(wav)
        return result

    def test_return_order_contract(self):
        r = self._run_loop({"overall": "PASS", "regeneration_targets": []})
        self.assertEqual(len(r), 15)
        reels, model_reels, duo_plan, duo_script, ses_ok, ses_model, ses_modu, ses_dosyasi, caption, threads, qa_state, qa_rounds, model_caption, model_threads, qa_pass = r
        self.assertIn("seslendirme_metni", reels)
        self.assertEqual(model_reels, "m-reels")
        self.assertEqual(duo_plan["mode"], "DUO")
        self.assertEqual(duo_script["status"], "ready")
        self.assertTrue(ses_ok)
        self.assertEqual(ses_modu, "DUO")
        self.assertEqual(caption["reels_aciklamasi"], "caption")
        self.assertEqual(threads["threads_aciklamasi"], "t")
        self.assertEqual(qa_rounds, 0)
        self.assertEqual(model_threads, "m-threads")
        self.assertTrue(qa_pass)

    def test_duo_script_fail_is_always_blocking_with_valid_tts_and_critic(self):
        r = self._run_loop({"overall": "FAIL", "regeneration_targets": ["DUO_SCRIPT_FAIL"]})
        qa_state, qa_pass = r[10], r[14]
        self.assertTrue(r[4], "mevcut geçerli DUO WAV tanı için korunur")
        self.assertEqual("approved", r[3]["critic"]["status"])
        self.assertFalse(qa_pass, "Critic onayı ve geçerli WAV, Final QA DUO_SCRIPT_FAIL'ini nonblocking yapmaz")
        self.assertEqual("FAIL", qa_state["overall"])
        self.assertEqual(["DUO_SCRIPT_FAIL"], qa_state["regeneration_targets"])
        self.assertNotIn("nonblocking_targets", qa_state)
        self.assertEqual(1, r[11], "mevcut tek olağan yenileme hakkı aşılmaz")

    def test_social_nonblocking_cannot_mask_remaining_duo_script_fail(self):
        r = self._run_loop({
            "overall": "FAIL",
            "regeneration_targets": ["DUO_SCRIPT_FAIL", "CAPTION_FAIL"],
            "duo_check": "FAIL: iki bağımsız monolog",
            "caption_check": "FAIL: caption kısa",
        })
        self.assertFalse(r[14])
        self.assertEqual("FAIL", r[10]["overall"])
        self.assertEqual({"DUO_SCRIPT_FAIL", "CAPTION_FAIL"}, set(r[10]["regeneration_targets"]))
        self.assertNotIn("nonblocking_targets", r[10])
        self.assertNotIn("social_nonblocking_fallback", r[10])

    def test_real_agentic_duo_fail_is_not_silenced_by_tts_or_critic_approval(self):
        router = _AgenticRouter()
        wavs = []

        def _duo(*args, **kwargs):
            output = args[2] if len(args) > 2 else kwargs["output_path"]
            wavs.append(output)
            return _mock_duo_ses(*args, **kwargs)

        try:
            with patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
                 patch("core.agentic._ses_suresini_al", return_value=25.0), \
                 patch("core.agentic.duo_ses_uret", side_effect=_duo) as duo_tts, \
                 patch("core.pipeline._qa_calistir", return_value=({"overall": "FAIL", "regeneration_targets": ["DUO_SCRIPT_FAIL"]}, "m-qa")) as final_qa, \
                 patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
                result = _qa_regeneration_loop(
                    router, {}, {}, {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                )
            self.assertTrue(result[4])
            self.assertFalse(result[14])
            self.assertEqual("FAIL", result[10]["overall"])
            self.assertEqual(2, final_qa.call_count)
            self.assertEqual(2, duo_tts.call_count)
            self.assertEqual(2, sum("score" in schema.get("properties", {}) for schema in router.schemas))
        finally:
            for wav in wavs:
                if os.path.exists(wav):
                    os.remove(wav)

    def test_legacy_qa_unavailable_pass_payload_cannot_pass_loop(self):
        r = self._run_loop({"overall": "PASS", "regeneration_targets": [], "qa_unavailable": True})
        self.assertFalse(r[14])
        self.assertEqual("FAIL", r[10]["overall"])

    def test_second_critic_rejection_is_not_hidden_by_valid_tts_or_final_qa(self):
        wav = _make_wav(gecici_ses_yolu())
        agentic_ret = _agentic_result(wav)
        agentic_ret[3]["status"] = "quality_failed"
        agentic_ret[3]["critic"] = {
            "status": "rejected", "reason": "rejected_after_revision",
            "score": 5, "approved": False, "evaluations": 2,
        }
        logs = []
        try:
            with patch("core.pipeline.agentic_icerik_uretimi", return_value=agentic_ret), \
                 patch("core.pipeline._qa_calistir") as final_qa, \
                 patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
                result = _qa_regeneration_loop(
                    _FakeRouter({}), {}, {}, {}, {}, {}, {}, {}, {},
                    30, "dengeli", "Autonoe", logs.append,
                )
            final_qa.assert_not_called()
            self.assertTrue(result[4])
            self.assertFalse(result[14])
            self.assertEqual("FAIL", result[10]["overall"])
            self.assertEqual("rejected", result[10]["critic_status"])
            self.assertTrue(any("Critic kalite kontrolü" in line for line in logs))
        finally:
            if os.path.exists(wav):
                os.remove(wav)

    def test_missing_or_contradictory_stored_critic_approval_cannot_reach_final_qa(self):
        invalid_critics = (
            None,
            {"status": "approved", "approved": True, "evaluations": 1},
            {"status": "approved", "score": 6, "approved": True, "evaluations": 1},
            {"status": "approved", "score": 8, "approved": False, "evaluations": 1},
            {"status": "approved", "score": True, "approved": True, "evaluations": 1},
            {"status": "approved", "score": 8, "approved": True, "evaluations": 0},
        )
        for critic in invalid_critics:
            with self.subTest(critic=critic):
                wav = _make_wav(gecici_ses_yolu())
                agentic_ret = _agentic_result(wav)
                if critic is None:
                    agentic_ret[3].pop("critic")
                else:
                    agentic_ret[3]["critic"] = critic
                try:
                    with patch("core.pipeline.agentic_icerik_uretimi", return_value=agentic_ret), \
                         patch("core.pipeline._qa_calistir") as final_qa, \
                         patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
                        result = _qa_regeneration_loop(
                            _FakeRouter({}), {}, {}, {}, {}, {}, {}, {}, {},
                            30, "dengeli", "Autonoe", lambda *_: None,
                        )
                    final_qa.assert_not_called()
                    self.assertFalse(result[14])
                    self.assertEqual("FAIL", result[10]["overall"])
                    if critic is not None:
                        self.assertEqual("unverified", result[10]["critic_status"])
                        self.assertEqual("critic_invalid_stored_decision", result[10]["reason"])
                finally:
                    if os.path.exists(wav):
                        os.remove(wav)

    def test_failed_critic_regen_does_not_restore_old_tts_and_approval(self):
        wav = _make_wav(gecici_ses_yolu())
        initial = _agentic_result(wav)
        rejected = list(_agentic_result(""))
        rejected[3]["status"] = "quality_failed"
        rejected[3]["critic"] = {
            "status": "rejected", "reason": "rejected_after_revision",
            "score": 4, "approved": False, "evaluations": 2,
        }
        rejected[4:8] = [False, None, "DUO", ""]
        logs = []
        try:
            with patch("core.pipeline.agentic_icerik_uretimi", side_effect=[initial, tuple(rejected)]) as agentic, \
                 patch("core.pipeline._qa_calistir", return_value=({"overall": "FAIL", "regeneration_targets": ["DUO_SCRIPT_FAIL"]}, "m-qa")) as final_qa, \
                 patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
                result = _qa_regeneration_loop(
                    _FakeRouter({}), {}, {}, {}, {}, {}, {}, {}, {},
                    30, "dengeli", "Autonoe", logs.append,
                )
            self.assertEqual(2, agentic.call_count)
            self.assertEqual(1, final_qa.call_count, "Critic reddi eski TTS ile ikinci bir PASS turuna gizlenmemeli")
            self.assertFalse(result[4])
            self.assertFalse(result[14])
            self.assertEqual("rejected", result[10]["critic_status"])
            self.assertTrue(any("önceki TTS/onay" in line for line in logs))
        finally:
            if os.path.exists(wav):
                os.remove(wav)

    def test_other_targets_remain_blocking(self):
        r = self._run_loop({"overall": "FAIL", "regeneration_targets": ["DUO_SCRIPT_FAIL", "VOICEOVER_FAIL"]})
        self.assertFalse(r[14])

    def test_no_targets_fail_stays_failing(self):
        r = self._run_loop({"overall": "FAIL", "regeneration_targets": []})
        self.assertFalse(r[14])

    def test_solo_modes_keep_critic_gate_and_legacy_single_voice_tts_flow(self):
        for mode, expected_voice in (("SOLO_FEMALE", "Autonoe"), ("SOLO_MALE", "Charon")):
            with self.subTest(mode=mode):
                router = _AgenticRouter()
                tts_calls = []
                wavs = []

                def _tracked(text, voice, output, log, hiz_carpani=1.0, **kwargs):
                    wavs.append(output)
                    tts_calls.append((voice, hiz_carpani, kwargs.get("segments")))
                    _make_wav(output)
                    return True, "fake-tts"

                router.ses_uret = _tracked
                try:
                    with patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
                         patch("core.agentic._ses_suresini_al", return_value=25.0), \
                         patch("core.agentic.duo_ses_uret") as duo_tts, \
                         patch("core.pipeline._qa_calistir", return_value=(_qa_pass(), "m-qa")) as final_qa, \
                         patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
                        result = _qa_regeneration_loop(
                            router, {}, {}, {"anlatim_modu_karari": {"mode": mode}}, {}, {}, {}, {}, {},
                            30, "dengeli", "Autonoe", lambda *_: None,
                        )
                    self.assertTrue(result[14])
                    self.assertTrue(result[4])
                    self.assertEqual(mode, result[6])
                    self.assertEqual("approved", result[3]["critic"]["status"])
                    self.assertEqual(1, final_qa.call_count)
                    self.assertEqual(1, sum("score" in schema.get("properties", {}) for schema in router.schemas))
                    self.assertEqual(expected_voice, tts_calls[0][0])
                    self.assertTrue(all(segment["speaker"] == mode.split("_")[1].lower() for segment in tts_calls[0][2]))
                    duo_tts.assert_not_called()
                finally:
                    for wav in wavs:
                        if os.path.exists(wav):
                            os.remove(wav)

    def test_solo_mode_ignores_unsubstantiated_duo_target_after_caption_regen(self):
        qa_caption_fail = {
            "overall": "FAIL",
            "regeneration_targets": ["CAPTION_FAIL"],
            "caption_check": "FAIL: açıklama yeniden yazılmalı",
        }
        # CI logundaki durum: model yalnız DUO_SCRIPT_FAIL dedi, duo_check dahil
        # herhangi bir kontrol alanında FAIL açıklaması döndürmedi.
        qa_false_duo_fail = {"overall": "FAIL", "regeneration_targets": ["DUO_SCRIPT_FAIL"]}
        result = self._run_loop([qa_caption_fail, qa_false_duo_fail], mode="SOLO_FEMALE")

        self.assertTrue(result[14], "SOLO moddaki temelsiz DUO etiketi geçerli TTS render'ını durdurmamalı")
        self.assertEqual(result[11], 1)
        self.assertEqual(result[10]["overall"], "FAIL")
        self.assertEqual(result[10]["social_asset_status"]["caption"]["status"], "QUARANTINE_ASSET")
        self.assertEqual(result[10]["ignored_qa_targets"], ["DUO_SCRIPT_FAIL"])
        self.assertEqual(result[10]["regeneration_targets"], [])

    def test_solo_mode_ignores_explicit_failure_for_missing_duo_only_features(self):
        qa_result = {
            "overall": "FAIL",
            "regeneration_targets": ["DUO_SCRIPT_FAIL"],
            "duo_check": "FAIL: no second speaker is present, no friction, reactions, and back-and-forth",
        }
        result = self._run_loop(qa_result, mode="SOLO_FEMALE")

        self.assertTrue(result[14], "Eksik duo özellikleri SOLO modda render'ı engellememeli")
        self.assertIn("duo_check", result[10]["ignored_qa_checks"])

    def test_solo_mode_explicit_dialogue_shaped_failure_is_not_silenced(self):
        for raw_targets, expected in (
            (["DUO_SCRIPT_FAIL"], {"VOICEOVER_FAIL"}),
            (["CAPTION_FAIL"], {"VOICEOVER_FAIL", "CAPTION_FAIL"}),
        ):
            with self.subTest(raw_targets=raw_targets):
                qa_result = {
                    "overall": "FAIL",
                    "regeneration_targets": raw_targets,
                    "duo_check": "FAIL: metin hâlâ soru-cevap kalıbında",
                }
                result = self._run_loop(qa_result, mode="SOLO_FEMALE")

                self.assertFalse(result[14], "Açık script FAIL'i SOLO modda da render'ı durdurmalı")
                self.assertEqual(expected, set(result[10]["regeneration_targets"]))
                self.assertNotIn("DUO_SCRIPT_FAIL", result[10]["regeneration_targets"])


class FinalQaFailureTests(unittest.TestCase):
    def _run_qa(self, value=None, exc=None, mode="DUO"):
        router = _FakeRouter(value, raise_exc=exc)
        logs = []
        state, model = _qa_calistir(
            router, {}, {}, {}, {"seslendirme_metni": "metin"}, {}, {},
            30, logs.append, duo_plan={"mode": mode}, duo_script={"contract": {"mode": mode}},
        )
        self.assertEqual(1, router.calls)
        return state, model, logs

    def _run_real_qa_loop(self, value=None, exc=None, expected_qa_calls=1, router=None):
        wav = _make_wav(gecici_ses_yolu())
        router = router or _FakeRouter(value, raise_exc=exc)
        logs = []
        try:
            with patch("core.pipeline.agentic_icerik_uretimi", return_value=_agentic_result(wav)) as agentic, \
                 patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")):
                result = _qa_regeneration_loop(
                    router, {}, {}, {}, {}, {}, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
                )
            self.assertEqual(1, agentic.call_count)
            self.assertEqual(expected_qa_calls, router.calls, "QA çağrı sayısı hata türüne göre sınırlı olmalı")
            return result, logs
        finally:
            if os.path.exists(wav):
                os.remove(wav)

    def test_final_qa_with_paid_opening_promise_and_curiosity_arc_remains_pass(self):
        qa = _qa_pass()
        qa.update({
            "hook_check": "PASS: somut vaat açılışta kuruluyor, cevabı hemen vermiyor",
            "curiosity_arc_check": "PASS: orta bölüm yeni kanıtla vaadi daraltıp geliştiriyor",
            "payoff_check": "PASS: final başlangıçtaki soruyu kanıta dayalı biçimde yanıtlıyor",
        })
        state, model, _logs = self._run_qa(qa)
        self.assertEqual("PASS", state["overall"])
        self.assertNotIn("qa_unavailable", state)
        self.assertEqual("fake-model", model)

        for overall in ("PASS: tüm kontroller geçti", "✅ PASS: tüm kontroller geçti"):
            with self.subTest(overall=overall):
                state, _model, _logs = self._run_qa({**_qa_pass(), "overall": overall})
                self.assertEqual(overall, state["overall"])
                self.assertNotIn("qa_unavailable", state)

    def test_qa_api_error_is_fail_not_pass_and_valid_tts_does_not_complete_qa(self):
        state, model, _logs = self._run_qa(exc=RuntimeError("503 UNAVAILABLE"))
        self.assertEqual("FAIL", state["overall"])
        self.assertTrue(state["qa_unavailable"])
        self.assertEqual("api_error", state["qa_error_type"])
        self.assertEqual("qa-unavailable", model)

        result, logs = self._run_real_qa_loop(
            exc=RuntimeError("503 UNAVAILABLE"), expected_qa_calls=2,
        )
        self.assertTrue(result[4], "geçerli TTS dosyası mevcut")
        self.assertFalse(result[14])
        self.assertEqual("FAIL", result[10]["overall"])
        self.assertEqual("api_error", result[10]["qa_error_type"])
        self.assertTrue(any("QA PASS verilmedi" in line for line in logs))

    def test_qa_retry_budget_is_one_extra_call_for_the_whole_production(self):
        social_failure = _qa_pass()
        social_failure.update({
            "overall": "FAIL",
            "regeneration_targets": ["THREADS_FAIL"],
            "threads_check": "FAIL: Threads metni açılışı tekrar ediyor",
        })
        # First QA call fails transiently, its one retry reports a social
        # failure, and the next QA round fails transiently again. The latter
        # must not receive a second retry in the same production run.
        router = _SequenceRouter([
            RuntimeError("503 UNAVAILABLE"),
            social_failure,
            RuntimeError("503 UNAVAILABLE"),
            RuntimeError("503 UNAVAILABLE"),
        ])
        result, _logs = self._run_real_qa_loop(
            expected_qa_calls=3, router=router,
        )
        self.assertEqual(3, router.calls)
        self.assertTrue(result[10]["qa_retry_attempted"])
        self.assertFalse(result[10]["qa_retry_recovered"])
        self.assertEqual("api_error", result[10]["qa_error_type"])
        self.assertTrue(result[10]["qa_unavailable"])
        self.assertEqual(
            "QUARANTINE_ASSET",
            result[10]["social_asset_status"]["threads"]["status"],
        )

    def test_qa_empty_and_broken_responses_are_distinguished_and_never_pass(self):
        for value in (None, "", "   ", {}, "{}", "null"):
            with self.subTest(kind="empty", value=value):
                state, model, _logs = self._run_qa(value)
                self.assertEqual("FAIL", state["overall"])
                self.assertEqual("empty_response", state["qa_error_type"])
                self.assertEqual("qa-empty-response", model)

        for value in ("not-json", '{"overall": "PASS"'):
            with self.subTest(kind="parse", value=value):
                state, model, _logs = self._run_qa(value)
                self.assertEqual("FAIL", state["overall"])
                self.assertEqual("parse_error", state["qa_error_type"])
                self.assertEqual("qa-parse-error", model)

        state, _model, _logs = self._run_qa({"overall": "PASS"})
        self.assertEqual("FAIL", state["overall"])
        self.assertEqual("schema_error", state["qa_error_type"])

    def test_router_empty_and_parse_exceptions_keep_distinct_error_types(self):
        empty, _, _ = self._run_qa(exc=ValueError("Model boş yanıt verdi."))
        broken, _, _ = self._run_qa(exc=json.JSONDecodeError("bozuk", "{", 1))
        self.assertEqual("empty_response", empty["qa_error_type"])
        self.assertEqual("parse_error", broken["qa_error_type"])

    def test_contradictory_qa_pass_with_any_failing_duo_required_check_is_not_pass(self):
        for check in ("hook_check", "curiosity_arc_check", "payoff_check", "duo_check", "tts_check", "repetition_check"):
            with self.subTest(check=check):
                qa = _qa_pass()
                qa[check] = "FAIL: somut kalite sorunu"
                state, _model, _logs = self._run_qa(qa)
                self.assertEqual("FAIL", state["overall"])
                self.assertEqual("PASS", state["overall_model"])
                self.assertNotIn("qa_unavailable", state)

    def test_final_qa_mechanical_rhythm_and_unpaid_opening_block_pass(self):
        qa = _qa_pass()
        qa.update({
            "tts_check": "FAIL: tek cümlelik kadın/erkek dönüşleri mekanik paslaşma yaratıyor.",
            "payoff_check": "FAIL: açılışta verilen merak vaadi finalde karşılanmıyor.",
            "overall": "PASS",  # Çelişkili genel karar iki FAIL'i örtemez.
            "regeneration_targets": [],
        })
        state, _model, _logs = self._run_qa(qa)
        overall, targets, failing = _qa_sonucunu_coz(
            state, {"seslendirme_metni": "Başlangıç vaadi cevapsız kaldı."},
            30, lambda *_: None, expected_mode="DUO",
        )
        self.assertEqual("FAIL", state["overall"])
        self.assertEqual("FAIL", overall)
        self.assertIn("tts_check", failing)
        self.assertIn("payoff_check", failing)
        self.assertIn("VOICEOVER_FAIL", targets)
        self.assertIn("DUO_SCRIPT_FAIL", targets)

    def test_ambiguous_overall_prefix_is_not_a_qa_verdict(self):
        for value in (
            "PASSWORD", "FAILSAFE", "belirsiz", "PASS/FAIL", "FAIL/PASS",
            "PASS veya FAIL", "PASS or FAIL", "PASS değil",
            "PASS: iyi; FAIL: kötü", "PASS. FAIL.",
        ):
            with self.subTest(value=value):
                qa = _qa_pass()
                qa["overall"] = value
                state, _model, _logs = self._run_qa(qa)
                self.assertEqual("FAIL", state["overall"])
                self.assertEqual("schema_error", state["qa_error_type"])

        state, _model, _logs = self._run_qa({**_qa_pass(), "overall": "", "status": "PASS"})
        self.assertEqual("schema_error", state["qa_error_type"], "boş overall yerine ek status alanı PASS üretmemeli")

        result, _logs = self._run_real_qa_loop({**_qa_pass(), "overall": "PASS/FAIL"})
        self.assertFalse(result[14], "çelişkili overall gerçek QA döngüsünde PASS'e dönüşmemeli")
        self.assertEqual("schema_error", result[10]["qa_error_type"])
        self.assertEqual("unverified", result[10]["qa_status"])

    def test_duo_qa_requires_verifiable_duo_hook_arc_tts_and_repetition_verdicts(self):
        invalid_values = (
            None, "", "   ", "belirsiz", "N/A", "PASSWORD", "FAILSAFE", "PASS/FAIL", "PASS veya FAIL",
            "PASS", "FAIL", "PASS: ok", "FAIL: bad",
        )
        for check in ("hook_check", "curiosity_arc_check", "payoff_check", "duo_check", "tts_check", "repetition_check"):
            with self.subTest(check=check, kind="missing"):
                qa = _qa_pass()
                qa.pop(check)
                state, model, _logs = self._run_qa(qa)
                self.assertEqual("FAIL", state["overall"])
                self.assertEqual("schema_error", state["qa_error_type"])
                self.assertEqual("unverified", state["qa_status"])
                self.assertTrue(state["qa_unavailable"])
                self.assertIn(check, state["reason"])
                self.assertEqual("qa-schema-error", model)
            for value in invalid_values:
                with self.subTest(check=check, value=value):
                    qa = _qa_pass()
                    qa[check] = value
                    state, model, _logs = self._run_qa(qa)
                    self.assertEqual("FAIL", state["overall"], "overall=PASS eksik/belirsiz DUO kontrolünü geçersiz kılamaz")
                    self.assertEqual("schema_error", state["qa_error_type"])
                    self.assertEqual("unverified", state["qa_status"])
                    self.assertTrue(state["qa_unavailable"])
                    self.assertIn(check, state["reason"])
                    self.assertEqual("qa-schema-error", model)

    def test_duo_qa_rejects_second_independent_verdict_in_required_check(self):
        double_verdicts = (
            "PASS: diyalog doğal. FAIL: son replik tekrarlı.",
            "FAIL: mekanik ritim. PASS: kapanış doğal.",
            "PASS: ilk hüküm\nFAIL: ikinci hüküm",
            "FAIL: ilk hüküm; PASS: ikinci hüküm",
            "PASS: ilk hüküm. PASS: aynı hükmün tekrarı",
            "FAIL: ilk hüküm. FAIL: aynı hükmün tekrarı",
            "PASS: açıklama; FAIL",
            "FAIL: açıklama\nPASS",
            "PASS: açıklama PASS/FAIL",
            "PASS: ilk hüküm. FAIL.",
            "FAIL: ilk hüküm. PASS!",
            "PASS: ilk hüküm. PASS?",
        )
        for check in ("hook_check", "curiosity_arc_check", "payoff_check", "duo_check", "tts_check", "repetition_check"):
            for value in double_verdicts:
                with self.subTest(check=check, value=value):
                    qa = _qa_pass()
                    qa[check] = value
                    state, model, _logs = self._run_qa(qa)
                    self.assertEqual("FAIL", state["overall"])
                    self.assertEqual("schema_error", state["qa_error_type"])
                    self.assertEqual("unverified", state["qa_status"])
                    self.assertTrue(state["qa_unavailable"])
                    self.assertIn(check, state["reason"])
                    self.assertEqual("qa-schema-error", model)

    def test_duo_qa_accepts_single_verdict_with_natural_explanation(self):
        examples = (
            ("PASS: karşılıklı cevaplar önceki kaygıya bağlı", "PASS"),
            ("pass: küçük harf hüküm; iki replik aynı konuya yanıt veriyor", "PASS"),
            ("PASS: Önceki FAIL bulgusu giderildi; DUO_SCRIPT_FAIL hedefi yok.", "PASS"),
            ("FAIL: iki bağımsız monolog var, önceki söz yanıtı değiştirmiyor", "FAIL"),
            ("fail: tekrar var; önceki PASS artık geçerli değil", "FAIL"),
        )
        for check in ("hook_check", "curiosity_arc_check", "payoff_check", "duo_check", "tts_check", "repetition_check"):
            for value, overall in examples:
                with self.subTest(check=check, value=value):
                    qa = _qa_pass()
                    qa[check] = value
                    qa["overall"] = overall
                    state, model, _logs = self._run_qa(qa)
                    self.assertEqual(overall, state["overall"])
                    self.assertNotIn("qa_unavailable", state)
                    self.assertEqual("fake-model", model)

    def test_duo_missing_required_check_stops_real_qa_loop_without_regen(self):
        for check in ("hook_check", "curiosity_arc_check", "payoff_check", "duo_check", "tts_check", "repetition_check"):
            with self.subTest(check=check):
                qa = _qa_pass()
                qa.pop(check)
                result, _logs = self._run_real_qa_loop(qa)
                self.assertTrue(result[4])
                self.assertFalse(result[14])
                self.assertEqual("FAIL", result[10]["overall"])
                self.assertEqual("schema_error", result[10]["qa_error_type"])
                self.assertEqual("unverified", result[10]["qa_status"])
                self.assertEqual(0, result[11])

    def test_missing_or_ambiguous_narrative_axis_check_blocks_render_in_real_loop(self):
        """Ocak 2026 (ikinci denetim): eksen alanı zorunlu; yoksa render yok.

        Gerçek QA yenileme döngüsü kullanılır: TTS geçerli olsa bile alan eksik,
        boş veya belirsizse QA doğrulanamaz sayılır ve üretim geçmez.
        """
        for variant in ("missing", "empty", "ambiguous"):
            with self.subTest(variant=variant):
                qa = _qa_pass()
                if variant == "missing":
                    qa.pop("narrative_axis_check")
                elif variant == "empty":
                    qa["narrative_axis_check"] = ""
                else:
                    qa["narrative_axis_check"] = "belirsiz"
                result, logs = self._run_real_qa_loop(qa)
                self.assertTrue(result[4], "geçerli TTS dosyası mevcut")
                self.assertFalse(result[14], "eksen denetimi yoksa render onaylanmamalı")
                self.assertEqual("FAIL", result[10]["overall"])
                self.assertEqual("schema_error", result[10]["qa_error_type"])
                self.assertEqual("unverified", result[10]["qa_status"])
                self.assertIn("narrative_axis_check", result[10]["reason"])
                self.assertTrue(any("QA PASS verilmedi" in line for line in logs))

    def test_solo_qa_does_not_require_duo_trio_or_explicit_duo_verdict(self):
        # PR-B (Issue #21/B2) sonrası fixture: zorunlu çekirdek (olgusal aile,
        # eksen, ton/viral, uzunluk, marka, kanca) ve sosyal kontroller açık
        # gerekçeli PASS taşır; testin özü değişmez — SOLO'da duo/tts/repetition
        # üçlüsü zorunlu değildir (eksik/ambiguöz/yorumlanamayan hâli PASS'i engellemez).
        base = {
            "fact_check": "PASS: içerikteki iddialar Fact Lock ile uyumlu",
            "model_check": "PASS: başka model verisi karışmadı",
            "video_check": "PASS: videoda görülmeyen olay anlatılmıyor",
            "current_data_check": "PASS: zamanla duyarlı bilgiler tutarlı",
            "tone_check": "PASS: seçilen ton korunuyor",
            "viral_priority_check": "PASS: ana açı merkezde",
            "hook_check": "PASS: açılış üç saniyesi merak uyandırıyor",
            "length_check": "PASS: kelime sayısı hedef aralıkta",
            "brand_check": "PASS: samimi ton korunuyor",
            "caption_check": "PASS: caption kurallara uygun",
            "hashtag_check": "PASS: tam 5 hashtag",
            "threads_check": "PASS: 500 karakter altında",
            "narrative_axis_check": "PASS: eksen kilidiyle uyumlu, kanıtsız teknik iddia yok",
            "overall": "PASS",
            "regeneration_targets": [],
        }
        variants = (
            ("missing", {}),
            ("ambiguous", {"duo_check": "belirsiz", "tts_check": "belirsiz", "repetition_check": "belirsiz"}),
            ("duo_only_guard", {
                "duo_check": "PASS: serbest metin FAIL: SOLO'da ayrıca ayrıştırılmaz",
                "tts_check": "PASS: serbest metin FAIL: SOLO'da ayrıca ayrıştırılmaz",
                "repetition_check": "PASS: serbest metin FAIL: SOLO'da ayrıca ayrıştırılmaz",
            }),
        )
        for mode in ("SOLO_FEMALE", "SOLO_MALE"):
            for kind, extra in variants:
                with self.subTest(mode=mode, fields=kind):
                    state, model, _logs = self._run_qa({**base, **extra}, mode=mode)
                    self.assertEqual("PASS", state["overall"])
                    self.assertNotIn("qa_unavailable", state)
                    self.assertEqual("fake-model", model)

    def test_duo_required_fail_cannot_hide_behind_social_regeneration_target(self):
        cases = (
            ("duo_check", "DUO_SCRIPT_FAIL"),
            ("tts_check", "VOICEOVER_FAIL"),
            ("repetition_check", "VOICEOVER_FAIL"),
        )
        for check, blocking_target in cases:
            with self.subTest(check=check):
                wav = _make_wav(gecici_ses_yolu())
                qa = _qa_pass()
                qa[check] = "FAIL: açık DUO/ses kalite sorunu"
                qa["regeneration_targets"] = ["CAPTION_FAIL"]
                router = _FakeRouter(qa)
                try:
                    with patch("core.pipeline.agentic_icerik_uretimi", return_value=_agentic_result(wav)) as agentic, \
                         patch("core.pipeline._threads_calistir", return_value=({"threads_aciklamasi": "t"}, "m-threads")), \
                         patch("core.pipeline._caption_calistir", return_value=({"reels_aciklamasi": "yeni", "reels_hashtagleri": ["#a"]}, "m-caption")) as caption:
                        result = _qa_regeneration_loop(
                            router, {}, {}, {}, {}, {}, {}, {}, {},
                            30, "dengeli", "Autonoe", lambda *_: None,
                        )
                    self.assertFalse(result[14], "sosyal hedef/nonblocking açık DUO kalite hatasını PASS yapamaz")
                    self.assertEqual("FAIL", result[10]["overall"])
                    self.assertEqual("PASS", result[10]["overall_model"])
                    self.assertEqual({blocking_target, "CAPTION_FAIL"}, set(result[10]["regeneration_targets"]))
                    self.assertNotIn("nonblocking_targets", result[10])
                    self.assertEqual(1, result[11], "blocking DUO/ses hedefi sosyal ek turuna dönüşmemeli")
                    self.assertEqual(2, router.calls, "ilk hata + tek sınırlı yenileme sonrası QA")
                    self.assertEqual(2, agentic.call_count, "açık DUO/ses hatası gerçek yenileme zincirine girmeli")
                    self.assertEqual(1, caption.call_count)
                finally:
                    if os.path.exists(wav):
                        os.remove(wav)

    def test_qa_parse_failure_with_valid_tts_does_not_trigger_unbounded_regeneration(self):
        result, _logs = self._run_real_qa_loop("bozuk-json")
        self.assertTrue(result[4])
        self.assertFalse(result[14])
        self.assertEqual("parse_error", result[10]["qa_error_type"])


class SoloDuoQaGuardTests(unittest.TestCase):
    def test_solo_ignores_duo_only_curiosity_and_payoff_checks(self):
        failures = (
            ("curiosity_arc_check", "CURIOSITY_ARC_FAIL"),
            ("payoff_check", "PAYOFF_FAIL"),
        )
        for mode in ("SOLO_FEMALE", "SOLO_MALE"):
            for check, alias in failures:
                with self.subTest(mode=mode, check=check):
                    qa_state = {
                        "overall": "FAIL",
                        "regeneration_targets": [alias],
                        check: "FAIL: açılış vaadi geliştirilmedi ve sonuçla karşılanmadı",
                    }
                    qa_state = _solo_duo_qa_korumasini_uygula(qa_state, mode, lambda *_: None)
                    overall, targets, failing = _qa_sonucunu_coz(
                        qa_state, {}, 30, lambda *_: None, expected_mode=mode,
                    )
                    self.assertEqual("PASS", overall)
                    self.assertEqual([], targets)
                    self.assertEqual({}, failing)
                    self.assertIn(check, qa_state["ignored_qa_checks"])
                    self.assertIn(alias, qa_state["ignored_qa_targets"])

    def test_real_qa_does_not_apply_duo_only_arc_checks_to_solo(self):
        for check in ("curiosity_arc_check", "payoff_check"):
            with self.subTest(check=check):
                qa = _qa_pass()
                qa[check] = "FAIL: bu alan SOLO için uygulanamaz"
                state, _model = _qa_calistir(
                    _FakeRouter(qa), {}, {}, {}, {"seslendirme_metni": "metin"}, {}, {}, 30,
                    lambda *_: None, duo_plan={"mode": "SOLO_FEMALE"},
                    duo_script={"contract": {"mode": "SOLO_FEMALE"}},
                )
                self.assertEqual("PASS", state["overall"])
                self.assertNotIn("qa_unavailable", state)

    def test_concrete_voiceover_fact_and_caption_failures_remain_blocking(self):
        failures = {
            "tts_check": ("FAIL: seslendirme cümlesi kesilmiş", "VOICEOVER_FAIL"),
            "fact_check": ("FAIL: doğrulanmamış iddia", "VOICEOVER_FAIL"),
            "caption_check": ("FAIL: açıklama yanlış bilgiyi tekrar ediyor", "CAPTION_FAIL"),
        }
        for check, (message, expected_target) in failures.items():
            with self.subTest(check=check):
                qa_state = {
                    "overall": "FAIL",
                    "regeneration_targets": ["DUO_SCRIPT_FAIL"],
                    check: message,
                }
                qa_state = _solo_duo_qa_korumasini_uygula(qa_state, "SOLO_FEMALE", lambda *_: None)
                overall, targets, _ = _qa_sonucunu_coz(qa_state, {}, 30, lambda *_: None)

                self.assertEqual(overall, "FAIL")
                self.assertIn(expected_target, targets)


class ResearchFallbackTests(unittest.TestCase):
    def test_observed_facts_fallback_when_research_fails(self):
        video_state = {
            "video_identity": {"brand": "BYD", "exact_model": "Great Tang"},
            "observed_facts": ["650 km menzil yazısı ekranda görülüyor"],
        }
        router = _FakeRouter({}, raise_exc=RuntimeError("503 UNAVAILABLE"))
        with patch("core.pipeline.web_arastirma_yap", return_value=""), \
             patch("core.pipeline.otv_ek_arastirma") as ek_arastirma:
            state, model = _research_calistir(router, video_state, lambda m: None)
        ek_arastirma.assert_not_called()
        self.assertEqual(model, "forensic-fallback")
        self.assertTrue(any(f["fact"].startswith("Videoda tanımlanan araç: BYD Great Tang") for f in state["facts"]))
        gozlenen = [f for f in state["facts"] if not f.get("_otv_kilidi")]
        self.assertTrue(gozlenen)
        self.assertTrue(all(f["status"] == "OBSERVED" for f in gozlenen))
        self.assertEqual(state["vergi_kilidi"]["durum"], "YASAK")
        self.assertEqual(state["turkiye_satis_durumu"], "BILINMIYOR")


class SocialGuardTests(unittest.TestCase):
    def setUp(self):
        self.fact = {"facts": [{"fact": "Çin'de 119.900 Yuan.", "status": "VERIFIED"}]}
        self.editorial = {"core_story": "Fiyat şoku"}
        self.video = {"video_identity": {"brand": "BYD", "exact_model": "Great Tang"}}

    def test_caption_artifact_rejected_then_fact_lock_fallback(self):
        router = _FakeRouter({"reels_aciklamasi": "/tmp/ses_x.wav", "reels_hashtagleri": ["#x"]})
        state, model = _caption_calistir(router, {}, self.fact, self.editorial, self.video, lambda m: None, "dengeli")
        self.assertEqual(model, "local-fallback")
        self.assertNotIn(".wav", state["reels_aciklamasi"])
        self.assertTrue(state["reels_hashtagleri"])
        self.assertEqual(router.calls, 2)  # 1 kontrollü yeniden üretim

    def test_caption_valid_output_passes_through(self):
        router = _FakeRouter({"reels_aciklamasi": "Gerçek caption.", "reels_hashtagleri": ["#a", "#b"]})
        state, model = _caption_calistir(router, {}, self.fact, self.editorial, self.video, lambda m: None, "dengeli")
        self.assertEqual(model, "fake-model")
        self.assertEqual(state["reels_aciklamasi"], "Gerçek caption.")
        self.assertEqual(router.calls, 1)

    def test_threads_empty_output_gets_fact_lock_fallback(self):
        router = _FakeRouter({"threads_aciklamasi": ""})
        state, model = _threads_calistir(router, self.video, self.fact, self.editorial, lambda m: None, "dengeli")
        self.assertEqual(model, "local-fallback")
        self.assertTrue(state["threads_aciklamasi"])

    def test_threads_text_is_capped_at_500_characters_at_sentence_boundary(self):
        sentence = "Otomobilde fiyat algısı kadar gerçek kullanım deneyimi de belirleyici."
        text = (sentence + " ") * 5 + ("İkinci görüşü genişleten ek açıklama. " * 20)

        normalized = _threads_state_normalize({"threads_aciklamasi": text})["threads_aciklamasi"]

        self.assertLessEqual(len(normalized), 500)
        self.assertTrue(normalized.endswith("."))

    def test_threads_text_without_sentence_boundary_is_cut_at_word_boundary(self):
        text = "kelime " * 120
        normalized = _threads_state_normalize(text)["threads_aciklamasi"]

        self.assertLessEqual(len(normalized), 500)
        self.assertFalse(normalized.endswith("kelim"))

    def test_qa_receives_the_same_capped_threads_text_that_will_be_delivered(self):
        class _CaptureRouter:
            content = ""

            def metin_uret(self, content, _prompt, _schema, _log, **_kwargs):
                self.content = content
                return _qa_pass(), "fake-qa"

        raw_threads = ("Net görüş burada. " * 40) + ("Devam eden açıklama. " * 15)
        normalized = _threads_state_normalize({"threads_aciklamasi": raw_threads})
        router = _CaptureRouter()

        _qa_calistir(
            router, {}, {}, {}, {}, {},
            {"threads_aciklamasi": raw_threads},
            30, lambda *_: None, ton="dengeli",
        )

        self.assertIn("### THREADS\n" + repr(normalized), router.content)
        self.assertNotIn(raw_threads, router.content)
        self.assertLessEqual(len(normalized["threads_aciklamasi"]), 500)


class TurkiyeKancaTests(unittest.TestCase):
    @patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5))
    @patch("core.agentic._ses_suresini_al", return_value=25.0)
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_reels_state_carries_top_turkey_signal(self, mock_tts, mock_ses, mock_kelime):
        fact_state = {
            "turkiye_ilgi_sinyalleri": [
                {"kategori": "fiyat_deger", "bulgu": "Çin'de 119.900 Yuan", "guvenli_anlatim": "Çin pazarında 119.900 Yuan ile konumlanıyor.", "onem_puani": 9},
                {"kategori": "tasarim", "bulgu": "27 inç ekran", "guvenli_anlatim": "27 inç ekran görülüyor.", "onem_puani": 4},
            ]
        }
        router = _AgenticRouter()
        reels, *_ = agentic_icerik_uretimi(
            router, {}, fact_state, {}, 30, "dengeli", "Autonoe", lambda m: None, mod_karari={"mode": "DUO"}
        )
        self.assertEqual(reels["turkiye_ilgi_kancasi"], "Çin pazarında 119.900 Yuan ile konumlanıyor.")


if __name__ == "__main__":
    unittest.main()


class ControlledAgenticCheckpointTests(unittest.TestCase):
    @patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5))
    @patch("core.agentic._ses_suresini_al", return_value=25.0)
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_script_checkpoint_defers_tts_and_resume_does_not_rewrite(self, mock_tts, mock_ses, mock_kelime):
        router = _AgenticRouter()
        first = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"}, baglam={}, defer_tts=True,
        )
        pending = first[8]
        self.assertTrue(pending["controlled_pending"])
        self.assertEqual(mock_tts.call_count, 0)
        checkpoint = pending["checkpoint"]
        self.assertEqual(checkpoint["mode"], "DUO")
        self.assertTrue(checkpoint["critic"]["status"] == "approved")
        script_writer_calls = sum(1 for schema in router.schemas if "segments" in schema.get("properties", {}))
        critic_calls = sum(1 for schema in router.schemas if "score" in schema.get("properties", {}))
        detective_calls = sum(1 for schema in router.schemas if "kronik_sikayetler" in schema.get("properties", {}))
        hook_calls = sum(1 for schema in router.schemas if "kapak_basliklari" in schema.get("properties", {}))

        resumed = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            baglam={}, approved_checkpoint=checkpoint,
        )
        self.assertTrue(resumed[4])
        self.assertTrue(resumed[7])
        self.assertEqual(mock_tts.call_count, 1)
        self.assertEqual(
            sum(1 for schema in router.schemas if "segments" in schema.get("properties", {})),
            script_writer_calls,
        )
        self.assertEqual(
            sum(1 for schema in router.schemas if "score" in schema.get("properties", {})),
            critic_calls,
        )
        self.assertEqual(
            sum(1 for schema in router.schemas if "kronik_sikayetler" in schema.get("properties", {})),
            detective_calls,
        )
        self.assertEqual(
            sum(1 for schema in router.schemas if "kapak_basliklari" in schema.get("properties", {})),
            hook_calls,
        )


class ControlledDualFormatCheckpointTests(unittest.TestCase):
    @patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5))
    @patch("core.agentic._ses_suresini_al", return_value=25.0)
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_dual_format_selection_checkpoint_resumes_without_writer_or_critic(self, mock_tts, _mock_duration, _mock_words):
        router = _ControlledSelectionRouter()
        first = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            baglam={"dual_format_selection": True}, defer_tts=True,
        )
        pending = first[8]
        self.assertTrue(pending["controlled_pending"])
        checkpoint = pending["checkpoint"]
        self.assertEqual(checkpoint["selection"]["status"], "approved")
        self.assertEqual(checkpoint["selection"]["selected"]["mode"], first[2]["mode"])
        self.assertIn(first[2]["mode"], {"DUO", "SOLO_FEMALE", "SOLO_MALE"})
        writer_calls = sum(1 for schema in router.schemas if "segments" in schema.get("properties", {}))
        critic_calls = sum(1 for schema in router.schemas if "safety" in schema.get("properties", {}))
        selector_calls = sum(1 for schema in router.schemas if "winner_id" in schema.get("properties", {}))

        resumed = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            baglam={}, approved_checkpoint=checkpoint,
        )
        self.assertTrue(resumed[4])
        self.assertEqual(mock_tts.call_count + router.tts_calls, 1)
        self.assertEqual(
            sum(1 for schema in router.schemas if "segments" in schema.get("properties", {})),
            writer_calls,
        )
        self.assertEqual(
            sum(1 for schema in router.schemas if "safety" in schema.get("properties", {})),
            critic_calls,
        )
        self.assertEqual(
            sum(1 for schema in router.schemas if "winner_id" in schema.get("properties", {})),
            selector_calls,
        )
