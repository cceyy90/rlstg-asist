"""Kapak başlığı motoru: vurgu, Hook ustalık kuralı, Reels uzmanı seçimi."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import config
from core.agentic import KAPAK_USTALIK_KURALI, _hook_gen_calistir
from core.cover_titles import kapak_basliklarini_normalize_et, vurgu_belirle, vurgu_coz
from core.kapak_baslik import (
    AGIRLIKLAR, agirlikli_skor, basliklari_sirala, kapak_basligini_sec, secimi_coz,
)
from core.pipeline import _kapak_basligini_sec_ve_uygula

ADAYLAR = [
    {"ust": "BU FİYAT NORMAL DEĞİL", "alt": "Çin'de 119.900 Yuan'a satılıyor", "ana": "BU FİYAT NORMAL DEĞİL"},
    {"ust": "BUNU KİMSE SÖYLEMEDİ", "alt": "Videoda anlatılan detay hesabı değiştiriyor", "ana": "BUNU KİMSE SÖYLEMEDİ"},
    {"ust": "ÖTV'Yİ UNUTUN", "alt": "Asıl maliyet başka yerde", "ana": "ÖTV'Yİ UNUTUN"},
]


def _puan(index, d=8, m=8, n=8, dg=8, v=8):
    return {"index": index, "durdurma_gucu": d, "merak_acigi": m, "netlik": n, "dogruluk": dg, "video_uyumu": v, "gerekce": "x"}


class _Router:
    def __init__(self, cevap=None, hata=None):
        self.cevap, self.hata, self.cagrilar = cevap, hata, []

    def metin_uret(self, content, prompt, schema, log, arama_kullan=False, **kw):
        self.cagrilar.append({"content": content, "prompt": prompt, "schema": schema, "kw": kw})
        if self.hata:
            raise self.hata
        return self.cevap, "fake-model"


class VurguTests(unittest.TestCase):
    def test_agent_vurgusu_altta_birebir_gecerse_korunur(self):
        self.assertEqual("119.900 Yuan", vurgu_coz("Çin'de 119.900 Yuan'a satılıyor", "119.900 yuan"))

    def test_gecersiz_vurgu_yerel_yedege_duser(self):
        self.assertEqual("119.900 Yuan", vurgu_coz("Çin'de 119.900 Yuan'a satılıyor", "olmayan ifade"))

    def test_rakam_ve_birim_vurgulanir(self):
        self.assertEqual("2.5 milyon", vurgu_belirle("Fiyatı 2.5 milyon TL oldu"))

    def test_rakam_yoksa_son_iki_kelime(self):
        self.assertEqual("başka yerde", vurgu_belirle("Asıl maliyet başka yerde"))

    def test_normalize_vurgu_alanini_tasir(self):
        ham = [{"ust": "BU FİYAT NORMAL DEĞİL", "alt": "Çin'de 119.900 Yuan'a satılıyor", "vurgu": "119.900 Yuan"}]
        out = kapak_basliklarini_normalize_et(ham)
        self.assertEqual(5, len(out))
        self.assertEqual("119.900 Yuan", out[0]["vurgu"])
        for item in out:
            self.assertIn(item["vurgu"].casefold(), item["alt"].casefold())


class HookPromptTests(unittest.TestCase):
    def test_hook_promptu_ustalik_kuralini_ve_guclu_modeli_kullanir(self):
        router = _Router({})
        try:
            _hook_gen_calistir(router, {}, {}, {}, lambda m: None)
        except Exception:
            pass
        cagri = router.cagrilar[0]
        self.assertIn(KAPAK_USTALIK_KURALI, cagri["prompt"])
        self.assertIn("5 FARKLI formül", cagri["prompt"])
        self.assertIn("vurgu alanına", cagri["prompt"])
        self.assertEqual(config.KAPAK_MODELLERI, cagri["kw"]["model_listesi"])

    def test_kapak_modellerinde_guclu_model_onde_lite_yedek(self):
        modeller = [m for m in config.KAPAK_MODELLERI if m != "gemini-4-argon"]
        self.assertEqual("gemini-3.8-flash", modeller[0])
        self.assertIn("gemini-3.5-flash-lite", modeller)


class SecimCozmeTests(unittest.TestCase):
    def test_agirliklar_toplami_bir(self):
        self.assertAlmostEqual(1.0, sum(AGIRLIKLAR.values()))
        self.assertEqual(10.0, agirlikli_skor(_puan(0, 10, 10, 10, 10, 10)))

    def test_model_secimi_gecerliyse_korunur(self):
        state = {"degerlendirmeler": [_puan(0), _puan(1), _puan(2)], "secilen_index": 2, "secim_gerekcesi": "x"}
        self.assertEqual((2, "model"), secimi_coz(state, 3)[::2])

    def test_dusuk_dogruluklu_secim_reddedilir_en_iyi_uygun_secilir(self):
        state = {
            "degerlendirmeler": [_puan(0, d=6), _puan(1, d=10, m=10, dg=2), _puan(2, d=9, m=9)],
            "secilen_index": 1, "secim_gerekcesi": "x",
        }
        idx, _liste, kaynak = secimi_coz(state, 3)
        self.assertEqual((2, "skor"), (idx, kaynak))

    def test_hepsi_dogrulugu_dusukse_ilk_baslik(self):
        state = {"degerlendirmeler": [_puan(0, dg=1), _puan(1, dg=2)], "secilen_index": 1}
        self.assertEqual((0, "varsayilan"), secimi_coz(state, 2)[::2])

    def test_gecersiz_index_ve_bos_cikti_guvenli(self):
        self.assertEqual(0, secimi_coz({}, 3)[0])
        state = {"degerlendirmeler": [_puan(7), _puan(0)], "secilen_index": 9}
        idx, liste, _ = secimi_coz(state, 3)
        self.assertEqual(0, idx)
        self.assertEqual([0], [d["index"] for d in liste])

    def test_siralama_secileni_basa_alir_digerlerinin_sirasini_korur(self):
        sirali = basliklari_sirala(ADAYLAR, 2)
        self.assertEqual(["ÖTV'Yİ UNUTUN", "BU FİYAT NORMAL DEĞİL", "BUNU KİMSE SÖYLEMEDİ"], [b["ust"] for b in sirali])
        self.assertTrue(sirali[0]["secilen"])
        self.assertNotIn("secilen", sirali[1])
        self.assertNotIn("secilen", ADAYLAR[2])  # girdi bozulmaz


class UzmanAjanTests(unittest.TestCase):
    def _cagir(self, router, **kw):
        return kapak_basligini_sec(
            router, ADAYLAR, {"video_identity": {"brand": "BYD", "exact_model": "Seal"}, "observed_facts": ["Logo görülüyor"]},
            {"facts": [{"fact": "Çin'de 119.900 Yuan", "status": "VERIFIED"}]},
            {"core_story": "Fiyat şoku"}, "Seslendirme metni burada.", lambda m: None, ton="dengeli", **kw,
        )

    def test_ajan_secer_prompt_kurallari_ve_adaylari_tasir(self):
        cevap = {"degerlendirmeler": [_puan(0, d=9), _puan(1, d=3), _puan(2, d=5)], "secilen_index": 0, "secim_gerekcesi": "Somut rakam."}
        router = _Router(cevap)
        idx, rapor = self._cagir(router, kullanici_notu="Bu araç BYD Seal")
        self.assertEqual(0, idx)
        self.assertEqual("model", rapor["kaynak"])
        cagri = router.cagrilar[0]
        self.assertIn("hangisi patlatır", cagri["prompt"])
        self.assertIn("KULLANICI NOTU KİLİDİ", cagri["prompt"])
        self.assertIn("[2] ÜST: ÖTV'Yİ UNUTUN", cagri["content"])
        self.assertIn("119.900 Yuan", cagri["content"])
        self.assertEqual(config.KAPAK_MODELLERI, cagri["kw"]["model_listesi"])

    def test_ajan_dusunce_ilk_baslik_ve_varsayilan_rapor(self):
        idx, rapor = self._cagir(_Router(hata=RuntimeError("503")))
        self.assertEqual(0, idx)
        self.assertEqual("varsayilan", rapor["kaynak"])


class PipelineEntegrasyonTests(unittest.TestCase):
    def _reels(self):
        return {
            "seslendirme_metni": "Bir iki üç.", "kapak_basliklari": [dict(x) for x in ADAYLAR],
            "hook_families": [{"kapak_ana": "X", "kapak_alt": "Y", "ilk_uc_saniye": "Kanca"}],
        }

    def test_secilen_basa_alinir_ve_hook_families_guncellenir(self):
        cevap = {"degerlendirmeler": [_puan(0, d=4), _puan(1, d=3), _puan(2, d=9)], "secilen_index": 2, "secim_gerekcesi": "x"}
        logs = []
        reels = _kapak_basligini_sec_ve_uygula(_Router(cevap), self._reels(), {}, {}, {}, "dengeli", "", logs.append)
        self.assertEqual("ÖTV'Yİ UNUTUN", reels["kapak_basliklari"][0]["ust"])
        self.assertEqual("ÖTV'Yİ UNUTUN", reels["hook_families"][0]["kapak_ana"])
        self.assertEqual("Kanca", reels["hook_families"][0]["ilk_uc_saniye"])
        self.assertEqual("model", reels["kapak_secim"]["kaynak"])
        self.assertTrue(any("Seçilen kapak" in l for l in logs))

    def test_ajan_dusunce_reels_state_degismez(self):
        reels = self._reels()
        yeni = _kapak_basligini_sec_ve_uygula(_Router(hata=RuntimeError("x")), reels, {}, {}, {}, "dengeli", "", lambda m: None)
        self.assertEqual([b["ust"] for b in ADAYLAR], [b["ust"] for b in yeni["kapak_basliklari"]])

    def test_tek_aday_veya_bos_state_ajan_cagirmaz(self):
        router = _Router({})
        self.assertEqual({}, _kapak_basligini_sec_ve_uygula(router, {}, {}, {}, {}, "dengeli", "", lambda m: None))
        self.assertEqual([], router.cagrilar)


if __name__ == "__main__":
    unittest.main()
