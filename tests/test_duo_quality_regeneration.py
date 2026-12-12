import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core.agentic import _critic_onayladi_mi, agentic_icerik_uretimi
from core.schemas import CRITIC_SCHEMA, SCRIPT_WRITER_SCHEMA


class _Router:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.requests = []

    def metin_uret(self, *args, **kwargs):
        schema = args[2] if len(args) > 2 else kwargs.get("schema")
        self.requests.append((schema, args[0] if args else kwargs.get("content")))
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


def _critic(score, approved, feedback=""):
    return {
        "score": score,
        "approved": approved,
        "feedback": feedback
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

    def _run_single_critic(self, critic_response):
        script = _script([
            {"speaker": "female", "tts_tag": "[vurgulu]", "text": "Bu fiyat gerçek mi?"},
            {"speaker": "male", "tts_tag": "[alaycı]", "text": "Türkiye fiyatına bakmadan karar verme."},
        ])
        router = _Router([_detective(), _hook(), script, critic_response, _metadata()])
        logs = []
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
            mod_karari={"mode": "DUO"},
        )
        return router, logs, result

    def _assert_unverified_critic(self, response, expected_reason, mock_tts):
        mock_tts.reset_mock()
        router, logs, result = self._run_single_critic(response)
        script, ses_ok = result[3], result[4]

        self.assertFalse(_critic_onayladi_mi(response))
        self.assertFalse(ses_ok)
        self.assertEqual("quality_failed", script["status"])
        self.assertEqual("unverified", script["critic"]["status"])
        self.assertEqual(expected_reason, script["critic"]["reason"])
        self.assertNotIn("approved", script["critic"])
        self.assertEqual(1, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(1, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(4, router.calls, "doğrulanamayan Critic revizyon veya Metadata çağrısı başlatmamalı")
        self.assertEqual(0, mock_tts.call_count)
        self.assertNotIn("conversation_quality_issues", script)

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
        self.assertNotIn("conversation_quality_issues", script, "Critic onayı ayrı bir temiz-DUO kanıtı uydurmamalı")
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

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_second_critic_rejection_blocks_production_and_stops_calls(self, mock_tts, mock_kelime, mock_ses):
        poor_script = _script([{"speaker": "female", "tts_tag": "", "text": "Kısa ve kopuk."}])
        revised_script = _script([{"speaker": "male", "tts_tag": "", "text": "Revize edilmiş diyalog."}])
        router = _Router([
            _detective(), _hook(), poor_script,
            _critic(4, False, "Diyaloğu düzelt."), revised_script,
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
        self.assertEqual(2, script["critic"]["evaluations"])
        self.assertEqual(2, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(6, router.calls, "ikinci red sonrası yeni revizyon/Metadata/API çağrısı olmamalı")
        self.assertEqual(0, mock_tts.call_count)
        self.assertTrue(any("ikinci Critic" in line and "reddetti" in line for line in logs))

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_second_critic_error_blocks_revised_script(self, mock_tts, mock_kelime, mock_ses):
        router = _Router([
            _detective(), _hook(), _script([{"speaker": "female", "tts_tag": "", "text": "İlk metin."}]),
            _critic(4, False, "Düzelt."),
            _script([{"speaker": "female", "tts_tag": "", "text": "Revize metin."}]),
            RuntimeError("503 UNAVAILABLE"), _metadata(),
        ])
        logs = []

        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", logs.append,
            mod_karari={"mode": "DUO"},
        )

        self.assertFalse(result[4])
        self.assertEqual("unverified", result[3]["critic"]["status"])
        self.assertEqual("api_error", result[3]["critic"]["reason"])
        self.assertEqual(2, result[3]["critic"]["evaluations"])
        self.assertEqual(2, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
        self.assertEqual(6, router.calls)
        self.assertEqual(0, mock_tts.call_count)
        self.assertTrue(any("Revize senaryo" in line and "doğrulanamadı" in line for line in logs))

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
            _critic(8, True),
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
    def test_solo_male_locks_speaker(self, mock_kelime, mock_ses):
        """SOLO_MALE modunda tüm speaker'lar male olmalı."""
        script_data = _script([
            {"speaker": "female", "tts_tag": "", "text": "Bu araç çok iyi."},
            {"speaker": "male", "tts_tag": "", "text": "Evet."}
        ])

        router = _Router([
            _detective(), _hook(), script_data,
            _critic(8, True),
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
