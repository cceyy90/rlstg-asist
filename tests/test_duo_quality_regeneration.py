import copy
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

import core.agentic as agentic
from core.agentic import (
    _critic_kayitli_onay_gecerli_mi,
    _critic_onayladi_mi,
    _critic_yanitini_dogrula,
    agentic_icerik_uretimi,
)
from core.schemas import CRITIC_SCHEMA, SCRIPT_WRITER_SCHEMA
from telegram.telegram_pipeline_worker import _duo_aday_ozeti, _duo_aday_satiri


class _Router:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.requests = []
        self.prompts = []

    def metin_uret(self, *args, **kwargs):
        schema = args[2] if len(args) > 2 else kwargs.get("schema")
        self.requests.append((schema, args[0] if args else kwargs.get("content")))
        self.prompts.append(args[1] if len(args) > 1 else kwargs.get("prompt", ""))
        response = self.responses[self.calls % len(self.responses)]
        self.calls += 1
        if isinstance(response, Exception):
            raise response
        return response, f"fake-model-{self.calls}"

    def call_count(self, schema):
        return sum(request_schema is schema for request_schema, _ in self.requests)

    def ses_uret(self, text, voice, output, log, hiz_carpani=1.0, **kwargs):
        Path(output).write_bytes(b"fake-audio-data")
        return True, "fake-tts-model"


def _detective():
    return {
        "kronik_sikayetler": ["Yakıt tüketimi yüksek"],
        "turkiye_ozel_magduriyet": "ÖTV dilimi dezavantajı",
        "viral_kan_mali": "Türkiye fiyatı Avrupa'nın 2 katı"
    }


def _hook():
    return {
        "secilen_sablon": "Ters_Kose",
        "kapak_metni": "Fiyat Şoku",
        "ilk_3_saniye_kanca": "Bu fiyat herkesi şaşırttı"
    }


def _script(segments, question="Siz ne düşünüyorsunuz?"):
    return {
        "segments": segments,
        "yorum_tetikleyici_soru": question
    }


def _critic(score, approved, feedback="", dimensions=None):
    names = ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
    normalized = {
        name: {"score": 8, "reason": f"{name} yeterli."}
        for name in names
    }
    for name, value in (dimensions or {}).items():
        if isinstance(value, dict):
            normalized[name] = {**normalized.get(name, {}), **value}
        else:
            normalized[name] = {"score": value, "reason": f"{name} başarısız; hedefli revizyon gerekli."}
    return {
        "score": score,
        "dimensions": normalized,
        "approved": approved,
        "feedback": feedback,
    }


def _metadata():
    return {
        "reels_baslik": "Fiyat Şoku",
        "reels_aciklama": "Bu fiyat herkesi şaşırttı",
        "reels_hashtag": ["#otomobil", "#fiyat"]
    }


def _mock_duo_ses(router, segments, output_path, log, hiz_carpani=1.0):
    Path(output_path).write_bytes(b"fake-duo-audio")
    return True, "fake-duo-tts"


_kelime_patch = patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5))
_ses_sure_patch = patch("core.agentic._ses_suresini_al", return_value=25.0)


class AgenticQualityRegenerationTests(unittest.TestCase):

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_three_candidate_budget_and_fresh_gates(self, mock_tts, *_):
        for outcomes in (("rhythm", "pass"), ("critic", "pass"),
                         ("rhythm", "critic", "pass"),
                         ("critic", "rhythm", "pass"),
                         ("rhythm", "rhythm", "rhythm"),
                         ("critic", "critic", "critic")):
            with self.subTest(outcomes=outcomes):
                scripts = [_script([{"speaker": "female", "text": f"Aday {n}.", "tts_tag": ""},
                                    {"speaker": "male", "text": f"Yanıt {n}.", "tts_tag": ""}])
                           for n in range(len(outcomes))]
                responses = [_detective(), _hook()]
                for script, outcome in zip(scripts, outcomes):
                    responses.append(script)
                    if outcome != "rhythm":
                        responses.append(_critic(4, False, "Karşılıklı yanıt eksik.") if outcome == "critic"
                                         else _critic(8, True))
                if outcomes[-1] == "pass":
                    responses.append(_metadata())
                router = _Router(responses)
                checks = []
                def rhythm(state):
                    index = int(state["segments"][0]["text"].split()[1].rstrip("."))
                    checks.append(index)
                    return {"passed": outcomes[index] != "rhythm", "turn_count": 8,
                            "single_sentence_ratio": 1.0, "alternation_ratio": 1.0}
                mock_tts.reset_mock()
                with patch("core.agentic._duo_ritim_kontrolu", side_effect=rhythm):
                    result = agentic_icerik_uretimi(router, {}, {}, {}, 30, "dengeli",
                                                    "Autonoe", lambda *_: None,
                                                    mod_karari={"mode": "DUO"})
                # Ritim ölçümü aday başına BİR kez yapılır: kapı ölçer, Critic
                # aynı ölçümü `ritim_sonucu` ile devralır (aynı metne iki farklı
                # sonuç üretilmesi ve mükerrer ölçüm önlenir).
                self.assertEqual(list(range(len(outcomes))), checks)
                self.assertEqual(len(outcomes), router.call_count(SCRIPT_WRITER_SCHEMA))
                critic_calls = sum(x != "rhythm" for x in outcomes)
                # Doğrulanamayan Critic yanıtı için aday başına EN FAZLA BİR ek
                # deneme yapılır (Ocak 2026: unverified → döngü hemen kesiliyordu).
                self.assertEqual(critic_calls, router.call_count(CRITIC_SCHEMA))
                self.assertEqual(critic_calls, result[3]["critic"]["evaluations"])
                self.assertEqual(outcomes[-1] == "pass", result[4])
                self.assertEqual(int(outcomes[-1] == "pass"), mock_tts.call_count)
                if outcomes[-1] == "pass":
                    self.assertIn(f"Aday {len(outcomes)-1}.", result[3]["segments"][0]["text"])
                else:
                    self.assertEqual("quality_failed", result[3]["status"])
                for index in range(1, len(outcomes)):
                    prompt = [p for schema, p in zip((r[0] for r in router.requests), router.prompts)
                              if schema is SCRIPT_WRITER_SCHEMA][index]
                    self.assertNotIn("mevcut senaryo", prompt.casefold())
                    self.assertIn("Karşılıklı yanıt eksik" if outcomes[index-1] == "critic"
                                  else "Deterministik DUO ritim", prompt)

    def _run_single_critic(self, critic_response, extra_critic_responses=()):
        """Tek adaylık akış: Writer bir kez, Critic denemeleri `critic_response`
        (+ gerekirse `extra_critic_responses`) sırasıyla."""
        script = _script([
            {"speaker": "female", "tts_tag": "[vurgulu]", "text": "Bu fiyat gerçek mi?"},
            {"speaker": "male", "tts_tag": "[alaycı]", "text": "Türkiye fiyatına bakmadan karar verme."},
        ])
        # Her aday için (senaryo + Critic denemeleri) sırayla; kalan aday hakkı
        # kullanılırsa aynı senaryo yeniden yazılır (Writer üretimi taklit edilir).
        responses = [_detective(), _hook()]
        for _ in range(3):
            responses.extend([copy.deepcopy(script), critic_response, *extra_critic_responses])
        responses.extend([_metadata()] * 4)
        router = _Router(responses)
        logs = []
        with patch("core.agentic._duo_ritim_kontrolu", side_effect=lambda _s: {
                "passed": True, "not_measured": False, "turn_count": 8, "total_words": 80,
                "single_sentence_ratio": 0.2, "alternation_ratio": 0.4, "exception_reason": ""}):
            result = agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
                mod_karari={"mode": "DUO"},
            )
        return router, logs, result

    def _assert_unverified_critic(self, response, expected_reason, mock_tts):
        """Doğrulanamayan yanıt ONAY üretmez; aday başına en fazla 1 ek deneme.

        Ocak 2026 dar denetimi: `unverified` durumunda döngü hemen kesiliyordu ve
        3 aday hakkı varken üretim ilk adayda bitiyordu. Artık aynı metin için
        bir ek Critic denemesi yapılır; ikincisi de doğrulanamazsa aday
        onaylanmaz ve kalan aday hakkı kullanılır.
        """
        mock_tts.reset_mock()
        router, logs, result = self._run_single_critic(response, [response])
        script, ses_ok = result[3], result[4]

        self.assertFalse(ses_ok)
        self.assertEqual("quality_failed", script["status"])
        self.assertEqual("unverified", script["critic"]["status"])
        self.assertEqual(expected_reason, script["critic"]["reason"])
        self.assertNotIn("approved", script["critic"])
        candidate = script["candidate_diagnostics"][0]
        self.assertTrue(candidate["critic_called"])
        self.assertEqual(expected_reason, candidate["critic"]["reason"])
        self.assertFalse(candidate["critic_evaluated"])
        # Aynı aday için en fazla 2 deneme; sonra kalan aday hakkı kullanılır.
        self.assertIn(candidate["critic_attempted"], (1, 2))
        self.assertEqual(3, router.call_count(SCRIPT_WRITER_SCHEMA),
                         "doğrulanamayan Critic aday hakkını yakmamalı")
        self.assertEqual(3, len(script["candidate_diagnostics"]))
        self.assertEqual(0, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_transient_error_recovers_on_single_retry(self, mock_tts, mock_kelime, mock_ses):
        """Geçici Critic hatası: aynı aday için 1 ek deneme yeterli, onay alınır."""
        mock_tts.reset_mock()
        router, logs, result = self._run_single_critic(RuntimeError("503 UNAVAILABLE"),
                                                       [_critic(8, True)])
        script, ses_ok = result[3], result[4]
        candidate = script["candidate_diagnostics"][0]
        self.assertTrue(ses_ok)
        self.assertEqual("approved", script["critic"]["status"])
        self.assertEqual(2, candidate["critic_attempted"])
        self.assertTrue(candidate["critic_evaluated"])
        self.assertEqual(1, router.call_count(SCRIPT_WRITER_SCHEMA), "ek deneme yeni aday üretmemeli")
        self.assertEqual(2, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(1, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_reject_triggers_single_rewrite(self, mock_tts, mock_kelime, mock_ses):
        """Critic red verirse Script Writer 1 kez yeniden yazmalı."""
        poor_script = _script([
            {"speaker": "female", "tts_tag": "[vurgulu]", "text": "Bu araç çok iyi."},
            {"speaker": "male", "tts_tag": "", "text": "Evet."}
        ])
        good_script = _script([
            {"speaker": "female", "tts_tag": "[şaşırarak]", "text": "Kapıyı bırak, şu fiyata bak."},
            {"speaker": "male", "tts_tag": "[gülerek]", "text": "Bakıyorum da o Türkiye fiyatı değil."}
        ])

        router = _Router([
            _detective(), _hook(), poor_script,
            _critic(4, False, "Daha doğal yap."),
            good_script,
            _critic(8, True),
            _metadata()
        ])
        logs = []

        reels, model, plan, script, ses_ok, ses_model, ses_modu, ses_dosyasi, meta = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append, mod_karari={"mode": "DUO"}
        )

        self.assertTrue(ses_ok)
        self.assertEqual("ready", script["status"])
        self.assertEqual("approved", script["critic"]["status"])
        self.assertEqual(2, script["critic"]["evaluations"])
        self.assertEqual(2, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
        critic_inputs = [content for schema, content in router.requests if schema is CRITIC_SCHEMA]
        self.assertIn("Bu araç çok iyi.", str(critic_inputs[0]))
        self.assertIn("Kapıyı bırak, şu fiyata bak.", str(critic_inputs[1]))
        # Etiket konuşulan metne yazılmaz; prosodi style alanındadır.
        self.assertEqual("Kapıyı bırak, şu fiyata bak.", script["segments"][0]["text"])
        self.assertNotIn("şaşırarak", script["segments"][0]["text"].casefold())
        self.assertIn("surprise", script["segments"][0].get("style", "").casefold())
        self.assertTrue(any("Revize başlatılıyor" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_failed_payoff_dimension_gets_targeted_revision_then_passes(self, mock_tts, mock_kelime, mock_ses):
        no_payoff = _script([
            {"speaker": "female", "tts_tag": "", "text": "Açılışta verilen somut soru burada hâlâ cevapsız."},
            {"speaker": "male", "tts_tag": "", "text": "Siz bu araç hakkında ne düşünüyorsunuz?"},
        ])
        paid_off = _script([
            {"speaker": "female", "tts_tag": "", "text": "Açılıştaki sorunun cevabı artık netleşti."},
            {"speaker": "male", "tts_tag": "", "text": "Görüntü yalnız bu ayrıntıyı doğruluyor; daha büyük iddia için kanıt yok."},
        ])
        low_payoff = _critic(
            9, True,
            dimensions={"payoff": {"score": 3, "reason": "Final açılış vaadini karşılamıyor."}},
        )
        router = _Router([_detective(), _hook(), no_payoff, low_payoff, paid_off, _critic(8, True), _metadata()])
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )

        self.assertTrue(result[4])
        self.assertEqual("approved", result[3]["critic"]["status"])
        self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(2, router.call_count(CRITIC_SCHEMA))
        self.assertIn("Payoff 3/10", router.prompts[4])
        self.assertEqual(1, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_approve_no_rewrite(self, mock_tts, mock_kelime, mock_ses):
        """Critic onay verirse yeniden yazım olmamalı."""
        good_script = _script([
            {"speaker": "female", "tts_tag": "[şaşırarak]", "text": "Kapıyı bırak, şu fiyata bak."},
            {"speaker": "male", "tts_tag": "[gülerek]", "text": "Bakıyorum da o Türkiye fiyatı değil."}
        ])

        router = _Router([
            _detective(), _hook(), good_script,
            _critic(8, True),
            _metadata()
        ])
        logs = []

        reels, model, plan, script, ses_ok, ses_model, ses_modu, ses_dosyasi, meta = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append, mod_karari={"mode": "DUO"}
        )

        self.assertTrue(ses_ok)
        self.assertTrue(_critic_onayladi_mi(_critic(8, True)))
        self.assertEqual("ready", script["status"])
        self.assertEqual("approved", script["critic"]["status"])
        self.assertEqual("accepted", script["candidate_diagnostics"][0]["decision"])
        self.assertTrue(script["candidate_diagnostics"][0]["critic_called"])
        self.assertEqual(1, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(1, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertFalse(any("Revize başlatılıyor" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_empty_response_is_not_approved(self, mock_tts, mock_kelime, mock_ses):
        for response in (None, {}, "", "   "):
            with self.subTest(response=response):
                self._assert_unverified_critic(response, "empty_response", mock_tts)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_api_error_is_not_approved(self, mock_tts, mock_kelime, mock_ses):
        self._assert_unverified_critic(RuntimeError("503 UNAVAILABLE"), "api_error", mock_tts)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_missing_decision_fields_are_not_approved(self, mock_tts, mock_kelime, mock_ses):
        responses = (
            {"approved": True, "feedback": ""},
            {"score": 8, "feedback": ""},
            {"score": 8, "approved": True},
        )
        for response in responses:
            with self.subTest(response=response):
                self._assert_unverified_critic(response, "missing_fields", mock_tts)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_invalid_scores_are_not_approved(self, mock_tts, mock_kelime, mock_ses):
        for score in (0, 11, -1, 7.5, "8", None, True):
            response = _critic(score, True)
            with self.subTest(score=score):
                self._assert_unverified_critic(response, "schema_error", mock_tts)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_non_boolean_approved_and_broken_json_are_not_approved(self, mock_tts, mock_kelime, mock_ses):
        for approved in ("true", "evet", "yes", "1", 1, 0, None):
            with self.subTest(approved=approved):
                self._assert_unverified_critic(_critic(8, approved), "schema_error", mock_tts)
        self._assert_unverified_critic('{"score": 8,', "parse_error", mock_tts)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_conflicting_score_and_approved_are_not_approved(self, mock_tts, mock_kelime, mock_ses):
        for response in (_critic(8, False, "Çelişkili"), _critic(4, True, "Çelişkili")):
            with self.subTest(response=response):
                self._assert_unverified_critic(response, "inconsistent_decision", mock_tts)

    def test_a_supported_paid_promise_can_pass_the_critic_payoff_dimension(self):
        response = _critic(
            9, True,
            dimensions={"payoff": {"score": 8, "reason": "Final, açılıştaki soruyu doğrulanmış ayrıntıyla yanıtlıyor."}},
        )
        state, error = _critic_yanitini_dogrula(response)
        self.assertIsNone(error)
        self.assertTrue(state["approved"])
        self.assertEqual(8, state["dimensions"]["payoff"]["score"])

    def test_high_general_score_cannot_hide_a_failed_critical_dimension(self):
        response = _critic(
            9, True,
            dimensions={"payoff": 3},
        )
        state, error = _critic_yanitini_dogrula(response)
        self.assertIsNone(error)
        self.assertFalse(state["approved"])
        self.assertEqual(["payoff"], [item["dimension"] for item in state["dimension_failures"]])
        self.assertIn("Payoff 3/10", state["feedback"])
        self.assertFalse(_critic_onayladi_mi(response))
        self.assertFalse(_critic_kayitli_onay_gecerli_mi({
            "status": "approved", "score": 9, "approved": True, "evaluations": 1,
            "dimensions": response["dimensions"],
        }))

    def test_critic_blank_dimension_reason_is_unverifiable(self):
        response = _critic(8, True, dimensions={"payoff": {"score": 8, "reason": "   "}})
        state, error = _critic_yanitini_dogrula(response)
        self.assertIsNone(state)
        self.assertEqual("schema_error", error)

        stored = {
            "status": "approved", "score": 8, "approved": True, "evaluations": 1,
            "dimensions": response["dimensions"],
        }
        self.assertFalse(_critic_kayitli_onay_gecerli_mi(stored))

    def test_solo_critic_keeps_pr13_scalar_approval_contract(self):
        response = {"score": 8, "approved": True, "feedback": ""}
        state, error = _critic_yanitini_dogrula(response, mod="SOLO_FEMALE")
        self.assertIsNone(error)
        self.assertTrue(state["approved"])
        self.assertTrue(_critic_onayladi_mi(response, mod="SOLO_MALE"))
        self.assertFalse(_critic_onayladi_mi(response, mod="DUO"))

        stored = {"status": "approved", "score": 8, "approved": True, "evaluations": 1}
        self.assertTrue(_critic_kayitli_onay_gecerli_mi(stored, mod="SOLO_FEMALE"))
        self.assertFalse(_critic_kayitli_onay_gecerli_mi(stored, mod="DUO"))

        with_low_duo_dimensions = _critic(8, True, dimensions={"payoff": 2})
        self.assertTrue(_critic_onayladi_mi(with_low_duo_dimensions, mod="SOLO_FEMALE"))
        self.assertFalse(_critic_onayladi_mi(with_low_duo_dimensions, mod="DUO"))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_repeated_one_sentence_speaker_alternation_gets_targeted_writer_revision(self, mock_tts, mock_kelime, mock_ses):
        mechanical = _script([
            {"speaker": "female", "tts_tag": "", "text": "Bu otomobil ilk bakışta rakamlarıyla herkesi şaşırtıyor."},
            {"speaker": "male", "tts_tag": "", "text": "Ama bu rakamın nereden geldiğini de birlikte anlamalıyız."},
            {"speaker": "female", "tts_tag": "", "text": "Çünkü videoda görünen ayrıntı hikâyeyi başka yere götürüyor."},
            {"speaker": "male", "tts_tag": "", "text": "Yine de asıl sonucu yalnızca görüntüden çıkarmak doğru olmaz."},
            {"speaker": "female", "tts_tag": "", "text": "Önce doğrulanmış bilgiyi, tahminden dikkatlice ayırmak gerekiyor."},
            {"speaker": "male", "tts_tag": "", "text": "Bu ayrım yapılınca ilk iddianın kapsamı da değişiyor."},
            {"speaker": "female", "tts_tag": "", "text": "Son bölümde başlangıçtaki soruya daha sağlam cevap bulacağız."},
            {"speaker": "male", "tts_tag": "", "text": "Yani gördüğümüz her şeyi kesin sonuç diye anlatamayız."},
        ])
        revised = _script([
            {"speaker": "female", "tts_tag": "[meraklı]", "text": "Bu görüntü bana tek bir soru sorduruyor: ilk iddia gerçekten videonun gösterdiği şey mi? Önce cevabı vermeyeyim; çünkü küçük ayrıntı kararın yönünü değiştiriyor."},
            {"speaker": "male", "tts_tag": "[düşünerek]", "text": "Haklısın, görüntü tek başına kesin sonucu kanıtlamıyor. Ama az önceki ayrıntı, iddianın hangi kısmını doğrulayabileceğimizi daraltıyor."},
            {"speaker": "female", "tts_tag": "[net]", "text": "O zaman açılıştaki sorunun cevabı şu: görüntü merak uyandırıyor, fakat kanıtlamadığı sonucu vaat etmemeliyiz."},
        ])
        router = _Router([_detective(), _hook(), mechanical, revised, _critic(8, True), _metadata()])

        with patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
             patch("core.agentic._ses_suresini_al", return_value=25.0):
            result = agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                mod_karari={"mode": "DUO"},
            )

        self.assertTrue(result[4])
        self.assertEqual("ready", result[3]["status"])
        self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(1, router.call_count(CRITIC_SCHEMA))
        self.assertIn("Deterministik DUO ritim kapısı", router.prompts[3])
        self.assertEqual(1, mock_tts.call_count)
        self.assertTrue(result[3]["rhythm_check"]["passed"])

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_rhythm_revision_that_still_alternates_is_not_approved(self, mock_tts, mock_kelime, mock_ses):
        lines = [
            ("female", "Bu araç ilk bakışta söylediğimizden daha farklı görünüyor."),
            ("male", "Ama teknik ayrıntıyı görmeden kesin sonuca varmayalım."),
            ("female", "Çünkü açılıştaki iddianın kapsamı burada değişmeye başlıyor."),
            ("male", "Yine de görüntü tek başına bu sonucu kanıtlamıyor."),
            ("female", "Önce doğrulanmış bilgiyi tahminden dikkatlice ayıralım."),
            ("male", "O zaman ilk sorunun cevabını birlikte bulabiliriz."),
            ("female", "Finalde bu ayrımın neden önemli olduğu anlaşılacak."),
            ("male", "Yani her görünen ayrıntı kesin bilgi değildir."),
        ]
        still_mechanical = _script([
            {"speaker": speaker, "tts_tag": "", "text": text}
            for speaker, text in lines
        ])
        router = _Router([_detective(), _hook(), still_mechanical, still_mechanical, _critic(9, True), _metadata()])
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )

        self.assertFalse(result[4])
        self.assertEqual("quality_failed", result[3]["status"])
        self.assertEqual("duo_rhythm_revision_failed", result[3]["quality_failure"]["reason"])
        self.assertEqual(3, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(0, router.call_count(CRITIC_SCHEMA), "Ritim kusuru sürerken Critic onayı aranmaz")
        self.assertEqual(0, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_independent_monologues_fail_reciprocity_and_never_reach_tts(self, mock_tts, mock_kelime, mock_ses):
        monologues = _script([
            {"speaker": "female", "tts_tag": "", "text": "Bu tasarımı beğeniyorum. Kabin ferah duruyor. Renkler de güzel seçilmiş."},
            {"speaker": "male", "tts_tag": "", "text": "Motor hacmi iki litre. Şanzıman otomatik. Bagaj da geniş görünüyor."},
            {"speaker": "female", "tts_tag": "", "text": "Benim için önemli olan günlük kullanım rahatlığı. Uzun yolda konfor isterim."},
            {"speaker": "male", "tts_tag": "", "text": "Jantlar yirmi inç. Ekran büyük. Farlar da oldukça keskin."},
        ])
        low_reciprocity = _critic(9, True, dimensions={"dialogue_reciprocity": 3})
        router = _Router([
            _detective(), _hook(), monologues, low_reciprocity,
            monologues, low_reciprocity, monologues, low_reciprocity,
        ])
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )

        self.assertFalse(result[4])
        self.assertEqual("quality_failed", result[3]["status"])
        self.assertEqual("rejected_after_revision", result[3]["critic"]["reason"])
        self.assertEqual(3, result[3]["critic"]["dimension_failures"][0]["score"])
        self.assertIn("Dialogue reciprocity 3/10", router.prompts[4])
        self.assertEqual(3, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(3, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(0, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_second_critic_rejection_blocks_production_and_stops_calls(self, mock_tts, mock_kelime, mock_ses):
        poor_script = _script([{"speaker": "female", "tts_tag": "", "text": "Kısa ve kopuk."}])
        revised_script = _script([{"speaker": "male", "tts_tag": "", "text": "Revize edilmiş diyalog."}])
        router = _Router([
            _detective(), _hook(), poor_script,
            _critic(4, False, "Diyaloğu düzelt."), revised_script,
            _critic(5, False, "Hâlâ doğal değil."), revised_script,
            _critic(5, False, "Hâlâ doğal değil."), _metadata(),
        ])
        logs = []

        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
            mod_karari={"mode": "DUO"},
        )

        script, ses_ok = result[3], result[4]
        self.assertFalse(ses_ok)
        self.assertEqual("quality_failed", script["status"])
        self.assertEqual("rejected", script["critic"]["status"])
        self.assertEqual("rejected_after_revision", script["critic"]["reason"])
        self.assertEqual(3, script["critic"]["evaluations"])
        self.assertEqual(3, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(3, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(8, router.calls, "üçüncü red sonrası yeni revizyon/Metadata/API çağrısı olmamalı")
        self.assertEqual(0, mock_tts.call_count)
        self.assertTrue(any("quality" in line or "kalite" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_revised_script_with_unverified_critic_is_never_rendered(self, mock_tts, mock_kelime, mock_ses):
        """Revize adayın Critic'i doğrulanamazsa aday onaylanmaz ve render yok.

        Ocak 2026: ilk aday gerçekten reddedildi, sonraki adayların Critic'i API
        hatası verdi. Hata kalite reddi sayılmaz (aday hakkı yakılmaz) ama onay
        da üretmez: TTS/render başlamaz.
        """
        hata = RuntimeError("503 UNAVAILABLE")
        router = _Router([
            _detective(), _hook(),
            _script([{"speaker": "female", "tts_tag": "", "text": "İlk metin."}]),
            _critic(4, False, "Düzelt."),
            _script([{"speaker": "female", "tts_tag": "", "text": "Revize metin."}]),
            hata, hata,
            _script([{"speaker": "female", "tts_tag": "", "text": "Revize metin 2."}]),
            hata, hata, _metadata(),
        ])
        logs = []

        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
            mod_karari={"mode": "DUO"},
        )

        self.assertFalse(result[4], "doğrulanmamış senaryo render edilmemeli")
        self.assertEqual("quality_failed", result[3]["status"])
        self.assertEqual("unverified", result[3]["critic"]["status"])
        self.assertEqual("api_error", result[3]["critic"]["reason"])
        self.assertEqual(3, router.call_count(SCRIPT_WRITER_SCHEMA),
                         "API hatası aday hakkını yakmamalı")
        self.assertEqual(5, router.call_count(CRITIC_SCHEMA),
                         "ilk aday 1 gerçek değerlendirme + sonraki adaylar 2'şer deneme")
        diagnostics = result[3]["candidate_diagnostics"]
        self.assertEqual(3, len(diagnostics))
        self.assertEqual([2, 2], [d["critic_attempted"] for d in diagnostics[1:]])
        self.assertTrue(all(not d["critic_evaluated"] for d in diagnostics[1:]))
        self.assertEqual(0, mock_tts.call_count)
        self.assertTrue(any("doğrulan" in line or "api_error" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_empty_or_failed_revision_is_not_sent_as_approved_script(self, mock_tts, mock_kelime, mock_ses):
        for revision_response, expected in (({}, "empty_response"), (RuntimeError("503"), "api_error")):
            with self.subTest(revision=expected):
                mock_tts.reset_mock()
                router = _Router([
                    _detective(), _hook(), _script([{"speaker": "female", "tts_tag": "", "text": "İlk metin."}]),
                    _critic(4, False, "Düzelt."), revision_response, _metadata(),
                ])
                result = agentic_icerik_uretimi(
                    router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                    mod_karari={"mode": "DUO"},
                )
                self.assertFalse(result[4])
                self.assertEqual("quality_failed", result[3]["status"])
                self.assertEqual(expected, result[3]["critic"]["revision_status"])
                self.assertEqual(1, router.call_count(CRITIC_SCHEMA), "kullanılamayan revize metin Critic'e gönderilmemeli")
                self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
                self.assertEqual(5, router.calls)
                self.assertEqual(0, mock_tts.call_count)

    @patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(80, 72, 88, 2.5, 5))
    @patch("core.agentic._ses_suresini_al", return_value=25.0)
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_avatr_80_88_126_word_budget_never_reaches_tts(self, mock_tts, mock_ses, mock_kelime):
        # Depoda Avatr'ın kaynak senaryosu/konuşmacı etiketleri bulunmuyor; bu
        # sentetik gövde yalnızca belirtilen 80/88/126 kelime sınırını sınar.
        overlong = _script([
            {"speaker": "female", "tts_tag": "", "text": " ".join(["sözcük"] * 126)},
        ], question="")
        router = _Router([
            _detective(), _hook(), overlong, _critic(8, True),
            overlong, _critic(8, True), overlong, _critic(8, True), _metadata(),
        ])
        logs = []

        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
            mod_karari={"mode": "DUO"},
        )

        script = result[3]
        self.assertFalse(result[4])
        self.assertEqual("quality_failed", script["status"])
        self.assertEqual("word_count_outside_tolerance", script["quality_failure"]["reason"])
        self.assertEqual(126, script["quality_failure"]["word_count"])
        self.assertEqual(80, script["quality_failure"]["target_words"])
        self.assertEqual(3, router.call_count(SCRIPT_WRITER_SCHEMA), "ilk üretim + iki izinli yeniden yazım")
        self.assertEqual(3, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(0, mock_tts.call_count, "kelime toleransı dışındaki son sürüm TTS'e ulaşmamalı")
        self.assertTrue(any("TTS başlatılmıyor" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_tts_tags_preserved_in_segments(self, mock_tts, mock_kelime, mock_ses):
        """TTS etiketleri konuşulan metne sızmaz; style alanında teslimat notu olarak kalır."""
        script_data = _script([
            {"speaker": "female", "tts_tag": "[şaşırarak]", "text": "Bu fiyat gerçek mi?"},
            {"speaker": "male", "tts_tag": "[gülerek]", "text": "Maalesef gerçek."}
        ])

        router = _Router([
            _detective(), _hook(), script_data,
            _critic(8, True),
            _metadata()
        ])
        logs = []

        reels, model, plan, script, ses_ok, ses_model, ses_modu, ses_dosyasi, meta = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append, mod_karari={"mode": "DUO"}
        )

        self.assertEqual("ready", script["status"])
        self.assertTrue(any("surprise" in seg.get("style", "") for seg in script["segments"]))
        self.assertFalse(any("şaşırarak" in seg.get("text", "").casefold() or "[" in seg.get("text", "") for seg in script["segments"]))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_comment_trigger_added_as_final_segment(self, mock_tts, mock_kelime, mock_ses):
        """Yorum tetikleyici soru final segment olarak eklenmeli."""
        script_data = _script([
            {"speaker": "female", "tts_tag": "", "text": "Bu araç çok iyi."}
        ], question="Bu fiyat normal mi sizce?")

        router = _Router([
            _detective(), _hook(), script_data,
            _critic(8, True),
            _metadata()
        ])
        logs = []

        reels, model, plan, script, ses_ok, ses_model, ses_modu, ses_dosyasi, meta = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append, mod_karari={"mode": "DUO"}
        )

        self.assertEqual("ready", script["status"])
        last_segment = script["segments"][-1]
        self.assertIn("Bu fiyat normal mi sizce?", last_segment.get("text", ""))
        self.assertNotIn("vurgulu", last_segment.get("text", "").casefold())
        self.assertNotIn("[", last_segment.get("text", ""))
        self.assertIn("stress", last_segment.get("style", "").casefold())

    @_ses_sure_patch
    @_kelime_patch
    def test_solo_female_locks_speaker(self, mock_kelime, mock_ses):
        """SOLO_FEMALE modunda tüm speaker'lar female olmalı."""
        script_data = _script([
            {"speaker": "female", "tts_tag": "", "text": "Bu araç çok iyi."},
            {"speaker": "male", "tts_tag": "", "text": "Evet."}
        ])

        router = _Router([
            _detective(), _hook(), script_data,
            {"score": 8, "approved": True, "feedback": ""},
            _metadata()
        ])
        logs = []

        reels, model, plan, script, ses_ok, ses_model, ses_modu, ses_dosyasi, meta = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append, mod_karari={"mode": "SOLO_FEMALE"}
        )

        self.assertEqual("ready", script["status"])
        speakers = {seg.get("speaker") for seg in script["segments"]}
        self.assertEqual({"female"}, speakers)

    @_ses_sure_patch
    @_kelime_patch
    def test_all_three_rejected_candidates_keep_full_diagnostics_and_final_rejection(self, mock_kelime, mock_ses):
        scripts = [
            _script([{"speaker": "female", "text": f"Özel aday metni {i}.", "tts_tag": ""},
                     {"speaker": "male", "text": "Bu doğrulanmış yanıttır.", "tts_tag": ""}])
            for i in range(1, 4)
        ]
        critics = [
            _critic(4 + i, False, f"Aday {i} için hedefli geri bildirim.",
                    {"payoff": {"score": 3, "reason": f"Aday {i} final vaadini karşılamıyor."}})
            for i in range(3)
        ]
        router = _Router([_detective(), _hook(), *critics])
        writer_outputs = iter(scripts)
        logs = []
        with patch("core.agentic._script_writer_calistir", side_effect=lambda *a, **k: (next(writer_outputs), "writer")), \
             patch("core.agentic._duo_ritim_kontrolu", return_value={
                 "passed": True, "turn_count": 8, "total_words": 80,
                 "single_sentence_ratio": 0.5, "alternation_ratio": 0.4,
             }):
            result = agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
                mod_karari={"mode": "DUO"},
            )

        script = result[3]
        candidates = script["candidate_diagnostics"]
        self.assertEqual("quality_failed", script["status"])
        self.assertEqual(3, len(candidates))
        self.assertEqual([1, 2, 3], [item["candidate_number"] for item in candidates])
        self.assertEqual(["received"] * 3, [item["writer_result"] for item in candidates])
        self.assertEqual(["rejected"] * 3, [item["decision"] for item in candidates])
        self.assertTrue(all(item["rhythm_check"]["passed"] for item in candidates))
        self.assertTrue(all(item["critic_called"] for item in candidates))
        self.assertEqual("", candidates[0]["revision_feedback"])
        # Geri bildirim artık BİRİKİMLİ: sonraki aday önceki adayların
        # gerekçelerini de taşır (üzerine yazılmaz). Metnin kendisi ortak
        # değilse bile her adayın kendi reddi sonrakine eksiksiz gider.
        self.assertIn(candidates[0]["critic"]["feedback"], candidates[1]["revision_feedback"])
        self.assertIn(candidates[1]["critic"]["feedback"], candidates[2]["revision_feedback"])
        self.assertIn(candidates[0]["critic"]["feedback"], candidates[2]["revision_feedback"])
        self.assertEqual(
            [{"candidate": 1, "source": "Critic"}, {"candidate": 2, "source": "Critic"}],
            candidates[2]["carried_feedback"],
        )
        self.assertEqual(6, script["critic"]["score"])
        self.assertEqual("rejected_after_revision", script["critic"]["reason"])
        self.assertEqual("Aday 2 final vaadini karşılamıyor.", script["critic"]["dimensions"]["payoff"]["reason"])
        self.assertIn("Aday 2 final vaadini karşılamıyor.", script["critic"]["feedback"])
        self.assertTrue(all("Özel aday metni" not in line for line in logs), "loglara script metni sızmamalı")
        self.assertTrue(any('"candidate_number": 3' in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    def test_writer_api_error_and_empty_response_are_distinct_and_skip_critic(self, mock_kelime, mock_ses):
        for writer_result, side_effect, expected_reason in (
            ("api_error", RuntimeError("writer transport failed"), "writer_api_error"),
            ("empty_response", ({}, "writer"), "writer_empty_response"),
        ):
            with self.subTest(writer_result=writer_result):
                router = _Router([_detective(), _hook()])
                logs = []
                writer_patch = (patch("core.agentic._script_writer_calistir", side_effect=side_effect)
                                if isinstance(side_effect, Exception)
                                else patch("core.agentic._script_writer_calistir", return_value=side_effect))
                with writer_patch:
                    result = agentic_icerik_uretimi(
                        router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
                        mod_karari={"mode": "DUO"},
                    )
                script = result[3]
                candidate = script["candidate_diagnostics"][0]
                self.assertEqual(writer_result, candidate["writer_result"])
                self.assertFalse(candidate["critic_called"])
                self.assertEqual(expected_reason, candidate["critic_not_called_reason"])
                self.assertEqual(expected_reason, script["quality_failure"]["reason"])
                self.assertEqual(0, router.call_count(CRITIC_SCHEMA))
                self.assertTrue(any("Script Writer API hatası" in line for line in logs) if writer_result == "api_error"
                                else any("boş senaryo" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    def test_critic_reject_then_revision_writer_api_error_stays_distinct(self, mock_kelime, mock_ses):
        script_state = _script([
            {"speaker": "female", "text": "İlk aday açılışı.", "tts_tag": ""},
            {"speaker": "male", "text": "İlk aday yanıtı.", "tts_tag": ""},
        ])
        rejected_critic = _critic(
            5, False, "Diyalog karşılıklılığını geliştir.",
            {"dialogue_reciprocity": {"score": 3, "reason": "Yanıt önceki kaygıyı ele almıyor."}},
        )
        router = _Router([_detective(), _hook(), rejected_critic])
        with patch("core.agentic._script_writer_calistir", side_effect=[
            (script_state, "writer"), RuntimeError("writer transport error"),
        ]), patch("core.agentic._duo_ritim_kontrolu", return_value={
            "passed": True, "turn_count": 8, "total_words": 80,
            "single_sentence_ratio": 0.5, "alternation_ratio": 0.4,
        }):
            result = agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                mod_karari={"mode": "DUO"},
            )

        script = result[3]
        candidates = script["candidate_diagnostics"]
        self.assertEqual([1, 2], [item["candidate_number"] for item in candidates])
        self.assertEqual("critical_dimension_failed", candidates[0]["critic"]["reason"])
        self.assertEqual(5, candidates[0]["critic"]["score"])
        self.assertEqual("Yanıt önceki kaygıyı ele almıyor.",
                         candidates[0]["critic"]["dimensions"]["dialogue_reciprocity"]["reason"])
        self.assertEqual("api_error", candidates[1]["writer_result"])
        self.assertEqual("writer_api_error", script["quality_failure"]["reason"])
        self.assertEqual("critical_dimension_failed", script["critic"]["reason"])
        self.assertEqual(5, script["quality_failure"]["critic"]["score"])
        self.assertEqual("Yanıt önceki kaygıyı ele almıyor.",
                         script["quality_failure"]["critic"]["dimensions"]["dialogue_reciprocity"]["reason"])

    @_ses_sure_patch
    @_kelime_patch
    def test_critic_reject_then_revision_writer_empty_response_stays_distinct(self, mock_kelime, mock_ses):
        script_state = _script([
            {"speaker": "female", "text": "İlk aday açılışı.", "tts_tag": ""},
            {"speaker": "male", "text": "İlk aday yanıtı.", "tts_tag": ""},
        ])
        rejected_critic = _critic(
            5, False, "Diyalog karşılıklılığını geliştir.",
            {"dialogue_reciprocity": {"score": 3, "reason": "Yanıt önceki kaygıyı ele almıyor."}},
        )
        router = _Router([_detective(), _hook(), rejected_critic])
        with patch("core.agentic._script_writer_calistir", side_effect=[
            (script_state, "writer"), ({}, "writer"),
        ]), patch("core.agentic._duo_ritim_kontrolu", return_value={
            "passed": True, "turn_count": 8, "total_words": 80,
            "single_sentence_ratio": 0.5, "alternation_ratio": 0.4,
        }):
            result = agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                mod_karari={"mode": "DUO"},
            )

        script = result[3]
        candidates = script["candidate_diagnostics"]
        self.assertEqual([1, 2], [item["candidate_number"] for item in candidates])
        self.assertEqual("critical_dimension_failed", candidates[0]["critic"]["reason"])
        self.assertEqual(5, candidates[0]["critic"]["score"])
        self.assertEqual("Yanıt önceki kaygıyı ele almıyor.",
                         candidates[0]["critic"]["dimensions"]["dialogue_reciprocity"]["reason"])
        self.assertEqual("empty_response", candidates[1]["writer_result"])
        self.assertEqual("writer_empty_response", script["quality_failure"]["reason"])
        self.assertEqual("critical_dimension_failed", script["critic"]["reason"])
        self.assertEqual(5, script["quality_failure"]["critic"]["score"])
        self.assertEqual("Yanıt önceki kaygıyı ele almıyor.",
                         script["quality_failure"]["critic"]["dimensions"]["dialogue_reciprocity"]["reason"])

    @_ses_sure_patch
    @_kelime_patch
    def test_rhythm_rejection_is_recorded_and_explains_critic_skip(self, mock_kelime, mock_ses):
        router = _Router([_detective(), _hook()])
        script_state = _script([{"speaker": "female", "text": "Aday metni.", "tts_tag": ""}])
        with patch("core.agentic._script_writer_calistir", return_value=(script_state, "writer")), \
             patch("core.agentic._duo_ritim_kontrolu", return_value={
                 "passed": False, "reason": "mechanical_single_sentence_alternation",
                 "turn_count": 8, "total_words": 80, "single_sentence_ratio": 1.0,
                 "alternation_ratio": 1.0, "sentence_counts": [1] * 8,
                 "short_video_or_reaction_exception": False,
             }):
            result = agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                mod_karari={"mode": "DUO"},
            )
        candidate = result[3]["candidate_diagnostics"][0]
        self.assertEqual("rhythm_gate_failed", candidate["critic_not_called_reason"])
        self.assertFalse(candidate["critic_called"])
        self.assertEqual(1.0, candidate["rhythm_check"]["single_sentence_ratio"])
        self.assertEqual("duo_rhythm_revision_failed", candidate["rejection_reason"])
        self.assertEqual(0, router.call_count(CRITIC_SCHEMA))

    @_ses_sure_patch
    @_kelime_patch
    def test_solo_male_locks_speaker(self, mock_kelime, mock_ses):
        """SOLO_MALE modunda tüm speaker'lar male olmalı."""
        script_data = _script([
            {"speaker": "female", "tts_tag": "", "text": "Bu araç çok iyi."},
            {"speaker": "male", "tts_tag": "", "text": "Evet."}
        ])

        router = _Router([
            _detective(), _hook(), script_data,
            {"score": 8, "approved": True, "feedback": ""},
            _metadata()
        ])
        logs = []

        reels, model, plan, script, ses_ok, ses_model, ses_modu, ses_dosyasi, meta = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Charon", logs.append, mod_karari={"mode": "SOLO_MALE"}
        )

        self.assertEqual("ready", script["status"])
        speakers = {seg.get("speaker") for seg in script["segments"]}
        self.assertEqual({"male"}, speakers)


    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_critic_revizesi_segment_butcesi_tasir(self, mock_tts, mock_kelime, mock_ses):
        """Critic revizesi ilk üretimle AYNI kelime/sayım bütçesini almalı.

        segment_butcesi aktarılmıyorsa 'TAM N CÜMLE' bloğu revizede düşüyor ve
        eksik üretim tam da düzeltilmesi gereken yerde tekrar ediyordu."""
        poor_script = _script([
            {"speaker": "female", "tts_tag": "[vurgulu]", "text": "Bu araç çok iyi."},
            {"speaker": "male", "tts_tag": "", "text": "Evet."}
        ])

        cagri_kwargs = []

        def _sw(*args, **kwargs):
            cagri_kwargs.append(kwargs)
            return poor_script, "fake-sw"

        # _script_writer_calistir patch'li olduğu için router'ı TÜKETMEZ:
        # kuyrukta script yok; iki Critic değerlendirmesi 3. ve 4. çağrıdır.
        router = _Router([
            _detective(), _hook(),
            _critic(4, False, "Daha doğal yap."),
            _critic(8, True),
            _metadata(),
        ])
        with patch("core.agentic._script_writer_calistir", side_effect=_sw):
            agentic_icerik_uretimi(
                router, {}, {}, {}, 30, "dengeli", "Autonoe",
                lambda *_: None, mod_karari={"mode": "DUO"},
            )
        self.assertGreaterEqual(len(cagri_kwargs), 2, "critic reddi revize çağrısı tetiklemeli")
        revize = cagri_kwargs[1]
        self.assertTrue(revize.get("segment_butcesi"), "revize çağrısı segment_butcesi içermiyor")
        self.assertTrue(revize.get("hedef_kelime"), "revize çağrısı hedef_kelime içermiyor")
        # İlk çağrıyla aynı bütçe bloğu: tutarlılık.
        self.assertEqual(cagri_kwargs[0].get("segment_butcesi"), revize.get("segment_butcesi"))
        self.assertEqual(2, len(cagri_kwargs))
        self.assertEqual(2, router.call_count(CRITIC_SCHEMA))


if __name__ == "__main__":
    unittest.main()


class AdayButcesiDonguTestleri(unittest.TestCase):
    """Bulgu D: tek üretim işinde Writer adayı sayısı 3'ü aşmamalı.

    Ocak 2026 bulgusu: dış TTS/kelime döngüsü her turda 3 adaylık iç döngüyü
    yeniden başlatıyordu. TTS hatasından sonra Writer yeniden yazıyor, tek işte
    6 Writer çağrısı yapılıyor ama rapor "3 aday (en fazla 3)" diyordu.
    """

    def _calistir(self, tts_hatalari, critic_red_sayisi=0):
        """Critic ilk `critic_red_sayisi` adayı reddeder, sonra onaylar.
        `tts_hatalari`: TTS'in kaç kez başarısız olacağı (aynı metinle)."""
        senaryo = _script([{"speaker": "female", "tts_tag": "", "text": "Ekranda çok yoğun sis var."},
                           {"speaker": "male", "tts_tag": "", "text": "Bu görüntü gerçekten çok tuhaf."}])
        responses = [_detective(), _hook()]
        for aday in range(3):
            responses.append(copy.deepcopy(senaryo))
            responses.append(_critic(4, False, "Payoff zayıf.") if aday < critic_red_sayisi
                             else _critic(8, True))
        responses.extend([_metadata()] * 4)
        router = _Router(responses)
        tts_cagri = {"n": 0}

        def tts(*_a, **_k):
            tts_cagri["n"] += 1
            if tts_cagri["n"] <= tts_hatalari:
                return False, None
            return _mock_duo_ses(*_a, **_k)

        with patch("core.agentic.duo_ses_uret", side_effect=tts), \
                patch("core.agentic._ses_suresini_al", return_value=25.0), \
                patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
                patch("core.agentic._duo_ritim_kontrolu", side_effect=lambda _s: {
                    "passed": True, "not_measured": False, "turn_count": 8, "total_words": 80,
                    "single_sentence_ratio": 0.2, "alternation_ratio": 0.4, "exception_reason": ""}):
            result = agentic_icerik_uretimi(router, {}, {}, {}, 30, "dengeli", "Autonoe",
                                            lambda *_: None, mod_karari={"mode": "DUO"})
        return router, result, tts_cagri["n"]

    def test_tts_hatasi_writer_adaylarini_yeniden_baslatmaz(self):
        router, result, tts_n = self._calistir(tts_hatalari=2)
        self.assertLessEqual(router.call_count(SCRIPT_WRITER_SCHEMA), 3,
                             "tek işte Writer adayı 3'ü geçmemeli")
        script = result[3]
        diagnostics = script["candidate_diagnostics"]
        self.assertLessEqual(len(diagnostics), 3)
        self.assertEqual([1, 2, 3][:len(diagnostics)], [d["candidate_number"] for d in diagnostics])
        # Aday numarası tekrar etmez (dış döngü numaralandırmayı sıfırlamaz).

    def test_tts_tekrari_yeni_aday_sayilmaz_ve_ayri_raporlanir(self):
        router, result, tts_n = self._calistir(tts_hatalari=1)
        self.assertEqual(2, tts_n, "TTS aynı onaylı metinle yeniden denenmeli")
        self.assertEqual(1, router.call_count(SCRIPT_WRITER_SCHEMA),
                         "TTS hatası yeni Writer adayı üretmemeli")
        ozet = _duo_aday_ozeti({"duo_script": result[3]})
        self.assertEqual(1, ozet["total"])
        self.assertEqual(2, ozet["tts_attempts"], "TTS denemesi raporda ayrı görünmeli")
        self.assertEqual(1, ozet["writer_calls"])
        self.assertEqual(3, ozet["candidate_budget"])

    def test_writer_cagrisi_aday_sayisi_ve_tts_denemesi_ayri_alanlarda(self):
        router, result, tts_n = self._calistir(tts_hatalari=2)
        ozet = _duo_aday_ozeti({"duo_script": result[3]})
        self.assertIn("writer_calls", ozet)
        self.assertIn("tts_attempts", ozet)
        self.assertLessEqual(ozet["writer_calls"], 3)
        self.assertEqual(3, ozet["tts_attempts"])
        satir = _duo_aday_satiri({"duo_script": result[3]})
        self.assertIn("TTS denemesi: 3", satir)
        self.assertIn("Writer çağrısı:", satir)


class CriticSayacDogruluguTestleri(unittest.TestCase):
    """Critic ek denemesi atlanınca ilk API çağrısı kaybolmamalı.

    Ocak 2026 (ikinci denetim) kök nedeni: ikinci deneme `overload_skip`
    döndürdüğünde `critic_called=False` yazılıyor ve ilk GERÇEK çağrının
    bilgisi siliniyordu. Rapor adayı "Critic çağrılmadı" gösteriyor,
    `critic_attempted` 0 çıkıyordu.
    """

    SENARYO = [{"speaker": "female", "tts_tag": "", "text": "Ekranda çok yoğun sis var."},
               {"speaker": "male", "tts_tag": "", "text": "Bu görüntü gerçekten çok tuhaf."}]

    def _calistir(self, ilk_yanit, ikinci_skip=True):
        senaryo = _script(self.SENARYO)
        responses = [_detective(), _hook()]
        for _ in range(3):
            responses += [copy.deepcopy(senaryo), ilk_yanit]
        responses += [_metadata()] * 4
        router = _Router(responses)
        gercek = agentic._critic_kontrolu
        durum = {"n": 0}

        def sahte(*args, **kwargs):
            durum["n"] += 1
            if ikinci_skip and durum["n"] % 2 == 0:
                return {"status": "skipped", "reason": "overload_skip", "evaluations": 0}
            return gercek(*args, **kwargs)

        with patch.object(agentic, "_critic_kontrolu", side_effect=sahte), \
                patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses), \
                patch("core.agentic._ses_suresini_al", return_value=25.0), \
                patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
                patch("core.agentic._duo_ritim_kontrolu", side_effect=lambda _s: {
                    "passed": True, "not_measured": False, "turn_count": 8, "total_words": 80,
                    "single_sentence_ratio": 0.2, "alternation_ratio": 0.4, "exception_reason": ""}):
            result = agentic_icerik_uretimi(router, {}, {}, {}, 30, "dengeli", "Autonoe",
                                            lambda *_: None, mod_karari={"mode": "DUO"})
        return router, result

    def test_ilk_cagri_api_hatasi_ikinci_deneme_atlanirsa_ilk_cagri_korunur(self):
        router, result = self._calistir(RuntimeError("503 UNAVAILABLE"))
        script = result[3]
        diagnostics = script["candidate_diagnostics"]
        self.assertEqual(1, len(diagnostics), "aynı adayın iki denemesi iki aday sayılmaz")
        candidate = diagnostics[0]
        # 1) İlk gerçek API çağrısı korunur.
        self.assertTrue(candidate["critic_called"])
        self.assertEqual(1, candidate["critic_attempted"])
        self.assertEqual(1, candidate["critic_api_calls"])
        # 2) İkinci deneme gerçekten yapılmadı.
        self.assertEqual("overload_skip", candidate["critic_retry_skipped"])
        self.assertEqual(1, candidate["critic_skipped_attempts"])
        self.assertNotIn(True, [candidate.get("critic_retry_called")])
        self.assertEqual("api_error", candidate["critic"]["reason"])
        # İlk gerçek çağrının kanıtı teşhiste korunur.
        self.assertEqual({"status": "unverified", "reason": "api_error"},
                         candidate["critic_first_result"])
        # 3) Aday onaylanmadı.
        self.assertEqual("rejected", candidate["decision"])
        self.assertFalse(candidate["critic_evaluated"])
        self.assertTrue(candidate.get("critic_unverified"))
        self.assertFalse(result[4], "TTS/render başlamamalı")
        self.assertEqual("quality_failed", script["status"])
        # 4) Kalan aday bütçesi korunur: yeni Writer adayı harcanmaz.
        self.assertEqual(1, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(1, script["production_metrics"]["writer_calls"])
        # 5) Rapor ilk çağrıyı kaybetmez, atlanan denemeyi API çağrısı saymaz.
        ozet = _duo_aday_ozeti({"duo_script": script})
        self.assertEqual(1, ozet["total"])
        self.assertEqual(1, ozet["critic_attempted"])
        self.assertEqual(0, ozet["critic_evaluated"])
        self.assertEqual(1, ozet["critic_unverified"])
        self.assertEqual(1, ozet["critic_calls"], "atlanan deneme API çağrısı değildir")
        self.assertEqual(1, ozet["critic_skipped"])
        self.assertEqual(0, ozet["critic_retried"], "ek deneme yapılmadı")
        satir = _duo_aday_satiri({"duo_script": script})
        self.assertIn("Critic doğrulanamadı: 1", satir)
        self.assertIn("Critic erişilemedi (atlanan deneme): 1", satir)
        self.assertNotIn("Critic çağrılmadı", satir)

    def test_gercek_ek_deneme_yapilirsa_ayri_sayilir(self):
        # İlk çağrı API hatası, ikinci çağrı GERÇEKTEN yapılır ve onaylar.
        senaryo = _script(self.SENARYO)
        router = _Router([_detective(), _hook(), copy.deepcopy(senaryo),
                          RuntimeError("503 UNAVAILABLE"), _critic(8, True), _metadata()])
        with patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses), \
                patch("core.agentic._ses_suresini_al", return_value=25.0), \
                patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
                patch("core.agentic._duo_ritim_kontrolu", side_effect=lambda _s: {
                    "passed": True, "not_measured": False, "turn_count": 8, "total_words": 80,
                    "single_sentence_ratio": 0.2, "alternation_ratio": 0.4, "exception_reason": ""}):
            result = agentic_icerik_uretimi(router, {}, {}, {}, 30, "dengeli", "Autonoe",
                                            lambda *_: None, mod_karari={"mode": "DUO"})
        candidate = result[3]["candidate_diagnostics"][0]
        self.assertEqual(2, candidate["critic_api_calls"])
        self.assertEqual(0, candidate["critic_skipped_attempts"])
        self.assertTrue(candidate["critic_retry_called"])
        self.assertTrue(candidate["critic_retry_evaluated"])
        self.assertEqual(1, len(result[3]["candidate_diagnostics"]))
        self.assertEqual(1, router.call_count(SCRIPT_WRITER_SCHEMA))
        ozet = _duo_aday_ozeti({"duo_script": result[3]})
        self.assertEqual(1, ozet["critic_retried"])
        self.assertEqual(2, ozet["critic_calls"])

    def test_ilk_deneme_de_atlanirsa_hic_cagri_yok_ve_fail_closed(self):
        router, result = self._calistir(RuntimeError("503 UNAVAILABLE"), ikinci_skip=False)
        # ikinci_skip=False ile ikinci çağrı gerçek; burada ayrı senaryo: hiç çağrı yok.
        senaryo = _script(self.SENARYO)
        responses = [_detective(), _hook(), copy.deepcopy(senaryo)]
        responses += [_metadata()] * 3
        router2 = _Router(responses)
        with patch.object(agentic, "_critic_kontrolu",
                          return_value={"status": "skipped", "reason": "overload_skip", "evaluations": 0}), \
                patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses), \
                patch("core.agentic._ses_suresini_al", return_value=25.0), \
                patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5)), \
                patch("core.agentic._duo_ritim_kontrolu", side_effect=lambda _s: {
                    "passed": True, "not_measured": False, "turn_count": 8, "total_words": 80,
                    "single_sentence_ratio": 0.2, "alternation_ratio": 0.4, "exception_reason": ""}):
            sonuc = agentic_icerik_uretimi(router2, {}, {}, {}, 30, "dengeli", "Autonoe",
                                           lambda *_: None, mod_karari={"mode": "DUO"})
        aday = sonuc[3]["candidate_diagnostics"][0]
        self.assertFalse(aday["critic_called"])
        self.assertEqual(0, aday["critic_api_calls"])
        self.assertEqual("overload_skip", aday["critic_not_called_reason"])
        self.assertFalse(sonuc[4])
        ozet = _duo_aday_ozeti({"duo_script": sonuc[3]})
        self.assertEqual(0, ozet["critic_attempted"])
        self.assertEqual(0, ozet["critic_calls"])
        self.assertEqual(1, ozet["critic_skipped"])
