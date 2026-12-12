"""QA rapor doğruluğu — aday sayısı, regeneration, TTS iddiası ve Critic eşleşmesi.

Gerçek üretim raporundaki tutarsızlık (Ocak 2026):
  * Üç DUO adayı üretilmiş,
  * rapor "QA regeneration: 0 / 1 (+1 sosyal)" diyor,
  * TTS/render hiç çalışmamış,
  * buna rağmen "🎚️ Senkron: TTS gerçek WAV süresi doğrulandı" satırı basılmış,
  * Critic'in değerlendirmediği aday son adaymış gibi tek satırda gösterilmiş.

Kök nedenler:
  1. `sync_note` varsayılanı koşulsuz "TTS gerçek WAV süresi doğrulandı" idi;
     TTS çalışmasa da rapor bunu iddia ediyordu.
  2. Aday üretimi (Writer/Critic kalite kapısı) ile QA yenileme turu aynı
     satırda okunuyordu; aday sayısı hiç gösterilmiyordu.
  3. "Nihai Critic" satırı son adayın puanıymış gibi okunuyordu; ritim
     kapısında kalan aday için Critic puanı yoktur.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from telegram.telegram_pipeline_worker import (
    _duo_aday_ozeti,
    _duo_aday_satiri,
    _duo_quality_lines,
    _final_report,
    _pipeline_result_document,
    _senkron_varsayilani,
)

TESLA_ADAYLARI = [
    {
        "candidate_number": 1, "writer_result": "received", "critic_called": True,
        "rhythm_check": {"passed": False, "turn_count": 6, "single_sentence_ratio": 1.0,
                         "alternation_ratio": 1.0},
        "critic": {"status": "rejected", "reason": "duo_rhythm_revision_failed",
                   "approved": False, "evaluations": 0},
        "decision": "rejected", "rejection_reason": "duo_rhythm_revision_failed",
    },
    {
        "candidate_number": 2, "writer_result": "received", "critic_called": True,
        "rhythm_check": {"passed": True, "turn_count": 4, "single_sentence_ratio": 1.0,
                         "alternation_ratio": 1.0},
        "critic": {"status": "rejected", "reason": "critical_dimension_failed", "score": 5,
                   "dimensions": {
                       "hook": {"score": 7, "reason": "Somut izleme sebebi var."},
                       "curiosity_arc": {"score": 5, "reason": "Merak fiyata kayıyor."},
                       "dialogue_reciprocity": {"score": 4, "reason": "Bağımsız monolog."},
                       "rhythm": {"score": 6, "reason": "Tek cümlelik salınım."},
                       "payoff": {"score": 4, "reason": "Final vaadi karşılamıyor."},
                   },
                   "feedback": "Merakı koru, karşılıklılığı geliştir."},
        "decision": "rejected", "rejection_reason": "critical_dimension_failed",
    },
    {
        "candidate_number": 3, "writer_result": "received", "critic_called": False,
        "critic_not_called_reason": "rhythm_gate_failed",
        "rhythm_check": {"passed": False, "turn_count": 8, "single_sentence_ratio": 1.0,
                         "alternation_ratio": 1.0},
        "critic": {"status": "rejected", "reason": "duo_rhythm_revision_failed",
                   "approved": False, "evaluations": 1},
        "decision": "rejected", "rejection_reason": "duo_rhythm_revision_failed",
    },
]


def _tesla_result():
    duo_script = {
        "status": "quality_failed",
        "contract": {"mode": "DUO"},
        "candidate_diagnostics": [dict(c) for c in TESLA_ADAYLARI],
        "critic": {"status": "rejected", "reason": "duo_rhythm_revision_failed",
                   "approved": False, "evaluations": 1},
        "quality_failure": {"reason": "duo_rhythm_revision_failed", "target": "DUO_SCRIPT_FAIL"},
    }
    return {
        "duo_script": duo_script,
        "duo_plan": {"mode": "DUO"},
        "ses_modu": "DUO", "ses_basarili": False, "ses_dosyasi": "",
        "seslendirme_metni": "", "qa_pass": False,
        "qa_result": {"overall": "FAIL", "regeneration_targets": ["DUO_SCRIPT_FAIL"]},
        "pipeline_state": {"duo_script": duo_script},
    }


class SenkronSatiriTestleri(unittest.TestCase):
    """TTS çalışmadıysa WAV süresi doğrulandı DENMEZ."""

    def test_tts_yokken_dogrulama_iddiasi_basilmaz(self):
        rapor = _final_report({}, [], [], _tesla_result(), "dengeli")
        self.assertIn("Senkron:", rapor)
        self.assertNotIn("TTS gerçek WAV süresi doğrulandı", rapor)
        self.assertIn("TTS üretilmedi", rapor)

    def test_tts_basarili_ama_kayit_yoksa_dogrulama_iddia_edilmez(self):
        """Yardımcı yalnız KAYIT varsa doğrulama iddia eder; dosya varlığı yetmez."""
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".wav") as ses:
            result = {**_tesla_result(), "ses_basarili": True, "ses_dosyasi": ses.name}
            self.assertEqual("TTS üretildi; süre uyumu kaydı yok", _senkron_varsayilani(result))
            # Süre kontrolü gerçekten yapıldıysa rapor bunu taşır.
            result["sync_note"] = "TTS gerçek WAV süresi doğrulandı"
            self.assertIn("WAV süresi doğrulandı", _final_report({}, [], [], result, "dengeli"))

    def test_senkron_uyarisi_varsa_o_kullanilir(self):
        result = {**_tesla_result(), "sync_note": "Süre uyumu %5 sapmayla kabul edildi."}
        self.assertIn("Süre uyumu", _final_report({}, [], [], result, "dengeli"))

    def test_dosya_yolu_olup_dosya_yoksa_dogrulama_yazilmaz(self):
        result = {**_tesla_result(), "ses_basarili": True,
                  "ses_dosyasi": "/tmp/bulunmayan-ses-dosyasi.wav"}
        self.assertEqual("TTS üretildi; süre uyumu kaydı yok", _senkron_varsayilani(result))


class AdaySayisiTestleri(unittest.TestCase):
    """Aday üretimi ile QA regeneration ayrı raporlanır."""

    def test_uc_aday_ozetlenir(self):
        ozet = _duo_aday_ozeti(_tesla_result())
        self.assertEqual(3, ozet["total"])
        # Critic gerçekten 2 adayı değerlendirdi (3. aday ritimde kaldı).
        self.assertEqual(2, ozet["critic_evaluated"])
        self.assertIsNone(ozet["accepted_candidate"])

    def test_rapor_aday_satirini_icerir(self):
        rapor = _final_report({}, [], [], _tesla_result(), "dengeli")
        self.assertIn("DUO adayları: 3 aday (en fazla 3)", rapor)
        self.assertIn("Critic değerlendirdi: 2", rapor)
        self.assertIn("kabul edilen: yok", rapor)
        # QA regeneration ayrı satırda ve sosyal tur ayrı etiketli.
        self.assertIn("QA regeneration: 0 / 1", rapor)
        self.assertIn("sosyal, ayrı sayaç", rapor)

    def test_aday_yoksa_satir_basilmaz(self):
        self.assertIsNone(_duo_aday_ozeti({"duo_script": {"contract": {"mode": "DUO"}}}))
        self.assertEqual("", _duo_aday_satiri({}))

    def test_writer_hatasi_aday_ozetinde_ayri_gorunur(self):
        result = {"duo_script": {"contract": {"mode": "DUO"}, "candidate_diagnostics": [
            {"candidate_number": 1, "writer_result": "api_error", "critic_called": False,
             "decision": "rejected", "rejection_reason": "writer_api_error"},
        ]}}
        ozet = _duo_aday_ozeti(result)
        self.assertEqual(1, ozet["writer_failed"])
        self.assertEqual(0, ozet["critic_evaluated"])
        self.assertIn("Writer hatası/boş: 1", _duo_aday_satiri(result))

    def test_json_dokumaninda_aday_ozeti_var(self):
        document = _pipeline_result_document("tesla.mp4", "dengeli", result=_tesla_result())
        diag = document["duo_quality_diagnostics"]
        self.assertEqual(3, diag["candidate_summary"]["total"])
        self.assertEqual(2, diag["candidate_summary"]["critic_evaluated"])
        self.assertEqual(3, len(diag["candidates"]))


class CriticAdayEslestirmeTestleri(unittest.TestCase):
    """Critic'in değerlendirdiği son aday ile son aday ayrı gösterilir."""

    def test_ritimde_kalan_son_aday_icin_critic_puani_ima_edilmez(self):
        satirlar = "\n".join(_duo_quality_lines(_tesla_result()))
        self.assertIn(
            "Critic'in değerlendirdiği son aday: 2 (son aday 3; o aday için Critic puanı yok)",
            satirlar,
        )
        self.assertIn("Critic çağrılmadı: rhythm_gate_failed", satirlar)
        # Aday 2'nin gerçek puanları görünür, aday 3'e puan uydurulmaz.
        self.assertIn("curiosity_arc: 5/10", satirlar)
        self.assertIn("dialogue_reciprocity: 4/10", satirlar)

    def test_critic_son_adayi_degerlendirdiyse_uyari_yok(self):
        result = _tesla_result()
        result["duo_script"]["candidate_diagnostics"] = result["duo_script"]["candidate_diagnostics"][:2]
        satirlar = "\n".join(_duo_quality_lines(result))
        self.assertNotIn("o aday için Critic puanı yok", satirlar)

    def test_critic_dogrulanamadi_ile_kalite_reddi_ayri(self):
        result = {
            "duo_script": {
                "contract": {"mode": "DUO"},
                "candidate_diagnostics": [{
                    "candidate_number": 1, "writer_result": "received", "critic_called": False,
                    "critic_not_called_reason": "parse_error",
                    "decision": "rejected", "rejection_reason": "parse_error",
                }],
                "critic": {"status": "unverified", "reason": "parse_error"},
            }
        }
        satirlar = "\n".join(_duo_quality_lines(result))
        self.assertIn("Critic çağrılmadı: parse_error", satirlar)
        self.assertNotIn("score=", satirlar.split("Critic çağrılmadı")[1].split("\n")[0])


class CriticDogrulanamadiSayaciTestleri(unittest.TestCase):
    """Çağrı girişimi ≠ geçerli değerlendirme (Ocak 2026 dar denetim).

    `critic_called` yalnız "istek atıldı" demektir. Critic API hatası veya
    geçersiz yanıtta durum `unverified` olur; adayın puanı yoktur. Rapor bu
    adayı "Critic değerlendirdi" sayacına ekleyemez.
    """

    def _result(self):
        return {"duo_script": {"contract": {"mode": "DUO"}, "candidate_diagnostics": [
            {"candidate_number": 1, "writer_result": "received", "critic_called": True,
             "critic_evaluated": False,
             "critic_not_called_reason": "",
             "critic": {"status": "unverified", "reason": "api_error", "evaluations": 1},
             "decision": "rejected", "rejection_reason": "api_error"},
            {"candidate_number": 2, "writer_result": "received", "critic_called": True,
             "critic_evaluated": True,
             "critic": {"status": "rejected", "reason": "critical_dimension_failed", "score": 5,
                        "dimensions": {"payoff": {"score": 4, "reason": "Vaat karşılanmadı."}}},
             "decision": "rejected", "rejection_reason": "critical_dimension_failed"},
        ], "critic": {"status": "unverified", "reason": "api_error"}}}

    def test_ozet_girisimi_ve_gecerli_degerlendirmeyi_ayirir(self):
        ozet = _duo_aday_ozeti(self._result())
        self.assertEqual(2, ozet["total"])
        self.assertEqual(2, ozet["critic_attempted"])
        self.assertEqual(1, ozet["critic_evaluated"])
        self.assertEqual(1, ozet["critic_unverified"])

    def test_satir_dogrulanamayan_critic_i_ayri_yazar(self):
        satir = _duo_aday_satiri(self._result())
        self.assertIn("Critic değerlendirdi: 1", satir)
        self.assertIn("Critic doğrulanamadı: 1", satir)

    def test_dogrulanamayan_aday_icin_puan_uydurulmaz(self):
        satirlar = "\n".join(_duo_quality_lines(self._result()))
        self.assertIn("Critic doğrulanamadı (api_error; puan yok)", satirlar)
        self.assertNotIn("score=None", satirlar)

    def test_degerlendirilmeyen_aday_critic_adayi_sayilmaz(self):
        result = self._result()
        # Son aday doğrulanamayan aday olsaydı "son değerlendirilen aday" 2 kalmalı.
        result["duo_script"]["candidate_diagnostics"].reverse()
        satirlar = "\n".join(_duo_quality_lines(result))
        self.assertIn("Critic'in değerlendirdiği son aday: 2", satirlar)
        self.assertIn("o aday için Critic puanı yok", satirlar)

    def test_tum_adaylar_dogrulanamazsa_degerlendirilen_sifir(self):
        result = {"duo_script": {"contract": {"mode": "DUO"}, "candidate_diagnostics": [
            {"candidate_number": 1, "writer_result": "received", "critic_called": True,
             "critic": {"status": "unverified", "reason": "invalid_response"},
             "decision": "rejected", "rejection_reason": "invalid_response"},
        ]}}
        ozet = _duo_aday_ozeti(result)
        self.assertEqual(0, ozet["critic_evaluated"])
        self.assertEqual(1, ozet["critic_unverified"])
        satirlar = "\n".join(_duo_quality_lines(result))
        self.assertNotIn("Critic'in değerlendirdiği son aday", satirlar)
        # 503 tek başına kalite reddi gerekçesi olarak yazılmaz.
        self.assertNotIn("Nihai red: 503", satirlar)


class CriticEkDenemeRaporuTestleri(unittest.TestCase):
    """Aynı aday için sınırlı ek Critic denemesi raporda ayrı görünür.

    Ocak 2026: `unverified` yanıtta döngü hemen kesiliyordu (3 aday hakkı
    kullanılmıyordu). Artık aynı metne EN FAZLA BİR ek deneme yapılır; rapor
    Writer adayı, Critic çağrısı ve doğrulanamayan adayı karıştırmadan yazar.
    """

    def _result(self):
        return {"duo_script": {"contract": {"mode": "DUO"}, "candidate_diagnostics": [
            {"candidate_number": 1, "writer_result": "received", "critic_called": True,
             "critic_attempted": 2, "critic_evaluated": True,
             "critic_retry_reason": "api_error",
             "critic": {"status": "approved", "score": 8, "evaluations": 2},
             "decision": "accepted", "rejection_reason": ""},
            {"candidate_number": 2, "writer_result": "received", "critic_called": True,
             "critic_attempted": 2, "critic_evaluated": False,
             "critic": {"status": "unverified", "reason": "api_error", "evaluations": 2},
             "decision": "rejected", "rejection_reason": "api_error"},
        ], "critic": {"status": "approved", "score": 8}}}

    def test_ek_deneme_ve_toplam_cagri_ayri_raporlanir(self):
        ozet = _duo_aday_ozeti(self._result())
        self.assertEqual(2, ozet["critic_attempted"])
        self.assertEqual(1, ozet["critic_evaluated"])
        self.assertEqual(1, ozet["critic_unverified"])
        self.assertEqual(2, ozet["critic_retried"])
        self.assertEqual(4, ozet["critic_calls"])

    def test_satir_toplam_cagriyi_ve_ek_denemeyi_gosterir(self):
        satir = _duo_aday_satiri(self._result())
        self.assertIn("Critic ek deneme: 2 aday (toplam 4 çağrı)", satir)

    def test_ek_deneme_aday_sayisini_sisirmez(self):
        ozet = _duo_aday_ozeti(self._result())
        self.assertEqual(2, ozet["total"], "Critic çağrısı yeni aday değildir")


if __name__ == "__main__":
    unittest.main()


class CriticAtlananDenemeRaporuTestleri(unittest.TestCase):
    """Aşırı yük nedeniyle ATLANAN deneme raporda API çağrısı gibi görünmez.

    Ocak 2026 (ikinci denetim): ilk Critic çağrısı API hatası verdi, ikinci
    deneme `overload_skip` ile atlandı; önceki kod `critic_called=False`
    yazdığı için rapor ilk GERÇEK çağrıyı kaybediyor, `critic_calls` 0 çıkıyordu.
    """

    def _result(self):
        return {"duo_script": {"contract": {"mode": "DUO"}, "candidate_diagnostics": [
            {"candidate_number": 1, "writer_result": "received",
             "critic_called": True, "critic_attempted": 1, "critic_api_calls": 1,
             "critic_skipped_attempts": 1, "critic_retry_skipped": "overload_skip",
             "critic_evaluated": False, "critic_unverified": True,
             "critic_not_called_reason": "overload_skip",
             "critic": {"status": "unverified", "reason": "api_error", "evaluations": 1},
             "decision": "rejected", "rejection_reason": "api_error"},
        ], "critic": {"status": "unverified", "reason": "api_error"}}}

    def test_ilk_cagri_korunur_atlanan_deneme_cagri_sayilmaz(self):
        ozet = _duo_aday_ozeti(self._result())
        self.assertEqual(1, ozet["total"])
        self.assertEqual(1, ozet["critic_attempted"], "ilk gerçek çağrı kaybolmamalı")
        self.assertEqual(0, ozet["critic_evaluated"])
        self.assertEqual(1, ozet["critic_unverified"])
        self.assertEqual(1, ozet["critic_calls"], "atlanan deneme API çağrısı değildir")
        self.assertEqual(1, ozet["critic_skipped"])
        self.assertEqual(0, ozet["critic_retried"])

    def test_satir_atlanan_denemeyi_ayri_yazar(self):
        satir = _duo_aday_satiri(self._result())
        self.assertIn("Critic doğrulanamadı: 1", satir)
        self.assertIn("Critic erişilemedi (atlanan deneme): 1", satir)
        self.assertNotIn("Critic ek deneme", satir)

    def test_ayni_adayin_iki_denemesi_iki_aday_sayilmaz(self):
        result = self._result()
        ozet = _duo_aday_ozeti(result)
        self.assertEqual(1, ozet["total"])
        satir = _duo_aday_satiri(result)
        self.assertIn("1 aday (en fazla 3)", satir)
