"""Anlatı ekseni regresyonları — bilgi yoğunluğu düşük videoda doğru hikâye ekseni.

Regresyon kaynağı (Aralık 2026, son başarısız üretim): kapı kolu / donmayan
yüzey videosu. Videoda dışarıdan doğrulanabilir teknik veri yoktu; görüntüde
yalnız "kapı kolu donmamış, üzerindeki uygulama kaldırılmış" gözleniyordu.
Zincir yine de fiyat/ÖTV/teknik hikâyesi kurdu ve uygulamanın malzemesini
(seramik kaplama / boya koruma filmi) kesin gerçek gibi anlattı; DUO adayları
bu yüzden kalite reddine düştü.

Bu dosya şunları kilitler:
  * eksen deterministik olarak kanıt sayımından hesaplanır (modele sorulmaz),
  * eksen kilidi Research/Editorial/Detective/Hook/Writer/Critic/QA'ya gider,
  * gözlem ≠ çıkarım ayrımı Fact Lock durumlarından üretilir,
  * kanıtlı videoda eksen kilidi içeriği tekniksizleştirmez,
  * DUO ritim kapısı, Critic boyutları ve SOLO sözleşmesi değişmez.
"""
import os
import sys
import unittest
import unittest.mock
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core.agentic import (
    _critic_calistir,
    _critic_kontrolu,
    _detective_calistir,
    _duo_ritim_kontrolu,
    _hook_gen_calistir,
    _script_writer_calistir,
    _segment_butcesi_olustur,
)
from core.anlati_ekseni import (
    GORSEL_OLAY,
    KANIT_YOGUN,
    SINYAL_ESIK_PUANI,
    anlati_ekseni_talimati,
    bilgi_yogunlugunu_olc,
    gozlem_ayrim_bloku,
)
from core.pipeline import _qa_calistir
from core.prompts import (
    editorial_promptunu_olustur,
    qa_promptunu_olustur,
    research_promptunu_olustur,
)
from core.schemas import CRITIC_SCHEMA, QA_SCHEMA

SURE = 45


# --- Son başarısız üretimin gerçek şekli ------------------------------------
# Kapı kolu donmamış; yüzeydeki uygulama kaldırılmış. Malzeme/kaplama adı
# doğrulanamıyor; teknik neden bilinmiyor.
KAPI_VIDEO = {
    "video_identity": {"brand": "UNKNOWN", "exact_model": "UNKNOWN", "confidence": "unknown"},
    "observed_facts": [
        "Kapı kolu buzlanmış, tutulan yüzey donmamış.",
        "Koldaki uygulama bir kısmı kaldırılmış, altındaki yüzey görünüyor.",
    ],
    "unknowns": ["Uygulamanın malzemesi ne?", "Etki gerçekten kaplamadan mı geliyor?"],
    "possible_inference": ["Uygulama muhtemelen bir kaplama ürünü."],
    "visual_opportunities": ["Koldaki katmanın kalktığı yakın plan."],
    "viral_arastirma_ihtiyaclari": [],
}

KAPI_FACT = {
    "facts": [
        {"fact": "Kapı kolu buzlanmış, tutulan yüzey donmamış.", "status": "OBSERVED"},
        {"fact": "Kolun üzerindeki uygulamanın bir kısmı kaldırılmış.", "status": "OBSERVED"},
        {"fact": "Kaplamanın seramik olduğu iddiası doğrulanamadı.", "status": "UNKNOWN"},
    ],
    "turkiye_satis_durumu": "BILINMIYOR",
    "turkiye_fiyati": "",
    "turkiye_ilgi_sinyalleri": [],
    "arastirma_notu": "Dışarıdan doğrulanabilir teknik veri yok.",
}

# Kanıt yoğun karşı örnek: doğrulanmış fiyat + çelişki var.
FIYAT_FACT = {
    "facts": [
        {"fact": "Model Türkiye'de 1.325.000 TL başlangıç fiyatıyla satılıyor.", "status": "VERIFIED", "source_url": "https://oem.example/pricing"},
        {"fact": "Kullanıcılar kışın menzilin belirgin düştüğünü bildiriyor.", "status": "CONTRADICTED"},
    ],
    "turkiye_satis_durumu": "VAR",
    "turkiye_fiyati": "1.325.000 TL",
    "turkiye_ilgi_sinyalleri": [
        {"kategori": "celiski", "bulgu": "Marka 500 km diyor, kullanıcı 380 km diyor.",
         "neden_turkiyede_ilginc": "Kış kullanımı", "guvenli_anlatim": "Marka 500 km, kullanıcı 380 km.",
         "onem_puani": 9},
    ],
    "arastirma_notu": "",
}


class _Router:
    def __init__(self, response=None):
        self.response = response if response is not None else {}
        self.prompts = []
        self.contents = []

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        self.prompts.append(prompt)
        self.contents.append(content)
        return self.response, "fake-model"


class EksenOlcumTestleri(unittest.TestCase):
    """Eksen model yorumuna değil Fact Lock kanıt sayımına bağlıdır."""

    def test_kanitsiz_video_gorsel_olay_eksenine_duser(self):
        olcum = bilgi_yogunlugunu_olc(KAPI_VIDEO, KAPI_FACT)
        self.assertEqual(GORSEL_OLAY, olcum["eksen"])
        self.assertEqual(0, olcum["dis_kanit"])
        self.assertFalse(olcum["dogrulanmis_fiyat"])
        self.assertEqual(2, olcum["video_gozlem_sayisi"])

    def test_dogrulanmis_kanit_varsa_kanit_yogun_eksen_korunur(self):
        olcum = bilgi_yogunlugunu_olc({}, FIYAT_FACT)
        self.assertEqual(KANIT_YOGUN, olcum["eksen"])
        self.assertEqual(2, olcum["dis_kanit"])
        self.assertTrue(olcum["dogrulanmis_fiyat"])

    def test_top_level_turkiye_fiyati_tek_basina_kanit_degildir(self):
        fact = {**FIYAT_FACT, "facts": [], "turkiye_ilgi_sinyalleri": []}
        olcum = bilgi_yogunlugunu_olc({}, fact)
        self.assertEqual(GORSEL_OLAY, olcum["eksen"])
        self.assertFalse(olcum["dogrulanmis_fiyat"])

    def test_olumsuz_fiyat_ifadesi_kanit_sayilmaz(self):
        fact = {"facts": [], "turkiye_ilgi_sinyalleri": [], "turkiye_fiyati": "Türkiye'de resmi satışı yok"}
        self.assertEqual(GORSEL_OLAY, bilgi_yogunlugunu_olc({}, fact)["eksen"])

    def test_dusuk_puanli_sinyal_kanit_sayilmaz(self):
        fact = {
            "facts": [], "turkiye_fiyati": "",
            "turkiye_ilgi_sinyalleri": [{"bulgu": "Belirsiz", "onem_puani": SINYAL_ESIK_PUANI - 0.5}],
        }
        self.assertEqual(GORSEL_OLAY, bilgi_yogunlugunu_olc({}, fact)["eksen"])


class SinyalPuaniEksenBelirlemezTestleri(unittest.TestCase):
    """Bulgu E (Ocak 2026): modelin kendi `onem_puani`/`bulgu` alanı ekseni çeviremez.

    Kök neden: `guclu_sinyal` eksen kararına girdiği için TEK bir uydurulmuş
    sinyal (`onem_puani=9`) videoyu `kanit_yogun` yapabiliyordu. Ölçüm kendi
    kendini doğruluyordu: sinyalleri üreten model, puanı da kendisi veriyordu.
    Sinyaller silinmez; Editorial/Hook/Detective onları aynen kullanır, yalnız
    eksen kararına girmez.
    """

    def _sinyal(self, puan=9, bulgu="Seramik kaplama kullanılıyor."):
        return {"kategori": "teknoloji", "bulgu": bulgu,
                "neden_turkiyede_ilginc": "Kış kullanımı", "guvenli_anlatim": bulgu,
                "onem_puani": puan}

    def _fact(self, **kw):
        fact = {"facts": [], "turkiye_satis_durumu": "BILINMIYOR", "turkiye_fiyati": "",
                "turkiye_ilgi_sinyalleri": [], "arastirma_notu": ""}
        fact.update(kw)
        return fact

    def test_verified_fact_yok_yuksek_puanli_tek_sinyal_gorsel_olay(self):
        olcum = bilgi_yogunlugunu_olc(KAPI_VIDEO, self._fact(turkiye_ilgi_sinyalleri=[self._sinyal()]))
        self.assertEqual(GORSEL_OLAY, olcum["eksen"])
        self.assertEqual(0, olcum["dis_kanit"])
        self.assertEqual(1, olcum["guclu_turkiye_sinyali"], "sinyal sayısı raporda görünür")

    def test_verified_fact_yok_birden_fazla_yuksek_puanli_sinyal_gorsel_olay(self):
        sinyaller = [self._sinyal(10, "Birinci iddia"), self._sinyal(9.5, "İkinci iddia"),
                     self._sinyal(9, "Üçüncü iddia")]
        olcum = bilgi_yogunlugunu_olc(KAPI_VIDEO, self._fact(turkiye_ilgi_sinyalleri=sinyaller))
        self.assertEqual(GORSEL_OLAY, olcum["eksen"])
        self.assertEqual(3, olcum["guclu_turkiye_sinyali"])

    def test_verified_fact_varsa_sinyal_olmasa_da_kanit_yogun(self):
        fact = self._fact(
            turkiye_satis_durumu="VAR",
            facts=[{"fact": "Model 1.325.000 TL fiyatla satılıyor.", "status": "VERIFIED"}],
        )
        olcum = bilgi_yogunlugunu_olc({}, fact)
        self.assertEqual(KANIT_YOGUN, olcum["eksen"])
        self.assertEqual(1, olcum["dis_kanit"])

    def test_observed_fact_ve_yuksek_puanli_sinyal_gorsel_olay(self):
        fact = self._fact(
            facts=[{"fact": "Kaputta buz tabakası var.", "status": "OBSERVED"}],
            turkiye_ilgi_sinyalleri=[self._sinyal(10)],
        )
        olcum = bilgi_yogunlugunu_olc(KAPI_VIDEO, fact)
        self.assertEqual(GORSEL_OLAY, olcum["eksen"], "OBSERVED dış doğrulama değildir")
        self.assertEqual(1, olcum["kanit_sayimi"]["OBSERVED"])
        self.assertEqual(0, olcum["dis_kanit"])

    def test_dogrulanmis_turkiye_fiyati_davranisi_korunur(self):
        evidence = "Türkiye başlangıç fiyatı 2.450.000 TL."
        fact = self._fact(
            turkiye_satis_durumu="VAR",
            turkiye_fiyati="2.450.000 TL",
            facts=[{"fact": evidence, "status": "VERIFIED", "source_url": "https://oem.example/pricing"}],
        )
        self.assertEqual(KANIT_YOGUN, bilgi_yogunlugunu_olc({}, fact)["eksen"])
        self.assertEqual(evidence, bilgi_yogunlugunu_olc({}, fact)["dogrulanmis_fiyat_metni"])
        # Fiyat + sinyal birlikte de fiyat sayesinde kanıt yoğun kalır.
        fact_sinyalli = self._fact(
            turkiye_satis_durumu="VAR",
            turkiye_fiyati="2.450.000 TL",
            facts=[{"fact": evidence, "status": "VERIFIED", "source_url": "https://oem.example/pricing"}],
            turkiye_ilgi_sinyalleri=[self._sinyal()],
        )
        self.assertEqual(KANIT_YOGUN, bilgi_yogunlugunu_olc({}, fact_sinyalli)["eksen"])

    def test_gerekce_sinyalin_kanit_sayilmadigini_soyler(self):
        olcum = bilgi_yogunlugunu_olc(KAPI_VIDEO, self._fact(turkiye_ilgi_sinyalleri=[self._sinyal()]))
        self.assertIn("model öz-değerlendirmesidir", olcum["gerekce"])
        self.assertIn("eksen kanıtı sayılmaz", olcum["gerekce"])

    def test_rakam_goren_ama_fiyat_olmayan_metin_kanit_sayilmaz(self):
        """Fiyat kanıtı fiyat kilidiyle AYNI doğrulamadan geçer.

        Kök neden (Ocak 2026): eksen "metinde rakam var mı" diye bakıyordu;
        `turkiye_fiyati="2025 model, 450 beygir"` fiyat kanıtı sayılıyordu.
        """
        for metin in ("2025 model, 450 beygir", "450 beygir, 2025 model",
                      "0-100 km/s 4.5 saniye", "321 km menzil"):
            with self.subTest(metin=metin):
                olcum = bilgi_yogunlugunu_olc({}, self._fact(turkiye_fiyati=metin))
                self.assertEqual(GORSEL_OLAY, olcum["eksen"])
                self.assertFalse(olcum["dogrulanmis_fiyat"])
                self.assertEqual("", olcum["dogrulanmis_fiyat_metni"])

    def test_tl_cinsinden_fiyat_kanit_yogun_kalir(self):
        for metin in ("2.450.000 TL", "850 bin TL", "1.3 milyon TL", "1.325.000 ₺"):
            with self.subTest(metin=metin):
                evidence = f"Türkiye fiyatı {metin}."
                olcum = bilgi_yogunlugunu_olc({}, self._fact(
                    turkiye_satis_durumu="VAR",
                    turkiye_fiyati=metin,
                    facts=[{"fact": evidence, "status": "VERIFIED", "source_url": "https://oem.example/pricing"}],
                ))
                self.assertEqual(KANIT_YOGUN, olcum["eksen"])
                self.assertTrue(olcum["dogrulanmis_fiyat"])
                self.assertEqual(evidence, olcum["dogrulanmis_fiyat_metni"])

    def test_yurt_disi_fiyati_ve_kur_karsiligi_turkiye_fiyati_sayilmaz(self):
        for metin in ("25.000 EUR", "45.000 USD", "$52.000", "yurt dışında 1.100.000 TL",
                      "1.325.000 TL (yurt dışında 45.000 USD)"):
            with self.subTest(metin=metin):
                olcum = bilgi_yogunlugunu_olc({}, self._fact(turkiye_fiyati=metin))
                self.assertEqual(GORSEL_OLAY, olcum["eksen"])
                self.assertFalse(olcum["dogrulanmis_fiyat"])

    def test_fiyat_kilidi_ile_ayni_dogrulama_kullanilir(self):
        """Eksen, fiyat kilidinin fonksiyonunu kullanır; ikinci mekanizma yok."""
        from core.fiyat_kilidi import turkiye_fiyati_metni
        for fact in (self._fact(turkiye_fiyati="2.450.000 TL"),
                     self._fact(turkiye_fiyati="2025 model, 450 beygir"),
                     self._fact(turkiye_fiyati="45.000 USD"),
                     self._fact(
                         turkiye_satis_durumu="VAR",
                         facts=[{"fact": "Model 1.900.000 TL fiyatla satılıyor.", "status": "VERIFIED", "source_url": "https://oem.example/pricing"}],
                     ),
                     self._fact(facts=[{"fact": "Model 1.900.000 TL fiyatla satılıyor.", "status": "INFERENCE"}])):
            with self.subTest(fact=fact):
                olcum = bilgi_yogunlugunu_olc({}, fact)
                self.assertEqual(turkiye_fiyati_metni(fact), olcum["dogrulanmis_fiyat_metni"])
                self.assertEqual(bool(turkiye_fiyati_metni(fact)), olcum["dogrulanmis_fiyat"])

    def test_yuksek_puanli_sinyaller_tek_basina_ekseni_degistirmez(self):
        """Fiyat düzeltmesi sinyal kuralını gevşetmez (Bulgu E korunur)."""
        fact = self._fact(turkiye_fiyati="2025 model, 450 beygir",
                          turkiye_ilgi_sinyalleri=[self._sinyal(10), self._sinyal(9.5)])
        olcum = bilgi_yogunlugunu_olc(KAPI_VIDEO, fact)
        self.assertEqual(GORSEL_OLAY, olcum["eksen"])
        self.assertEqual(2, olcum["guclu_turkiye_sinyali"])
        self.assertFalse(olcum["dogrulanmis_fiyat"])

    def test_sinyaller_editorial_ve_hook_asamalarinda_kullanilmaya_devam_eder(self):
        """Sinyal üretimi engellenmez: Fact Lock sinyalleri ve prompt blokları korunur."""
        from core.schemas import FACT_LOCK_SCHEMA
        from core.prompts import editorial_promptunu_olustur, research_promptunu_olustur

        # Şemada sinyal listesi zorunlu alan olarak durur (üretim engellenmiyor).
        self.assertIn("turkiye_ilgi_sinyalleri", FACT_LOCK_SCHEMA["required"])
        sinyal_alanlari = FACT_LOCK_SCHEMA["properties"]["turkiye_ilgi_sinyalleri"]["items"]["required"]
        for alan in ("kategori", "bulgu", "neden_turkiyede_ilginc", "guvenli_anlatim", "onem_puani"):
            self.assertIn(alan, sinyal_alanlari)
        # Research/Editorial promptları sinyalleri üretmeyi/kullanmayı sürdürür.
        self.assertIn("TÜRKİYE İLGİ SİNYALLERİ", research_promptunu_olustur())
        self.assertIn("TÜRKİYE İLGİ ÖNCELİĞİ", editorial_promptunu_olustur("dengeli"))
        # Sinyaller fact_state içinde aynen taşınır (silinmez, kırpılmaz).
        sinyaller = [self._sinyal(), self._sinyal(7, "İkinci")]
        fact = self._fact(turkiye_ilgi_sinyalleri=sinyaller)
        bilgi_yogunlugunu_olc(KAPI_VIDEO, fact)
        self.assertEqual(sinyaller, fact["turkiye_ilgi_sinyalleri"])
        # Editorial eksen denetimi sinyal sayısını raporlar (ret kararı değil).
        from core.pipeline import _editorial_eksen_denetimi
        state = _editorial_eksen_denetimi({"story_options": []}, KAPI_VIDEO, fact, lambda *_: None)
        self.assertEqual(2, state["_anlati_ekseni_audit"]["kanit_ozeti"]["guclu_turkiye_sinyali"])

    def test_bos_state_cokmez(self):
        olcum = bilgi_yogunlugunu_olc(None, None)
        self.assertEqual(GORSEL_OLAY, olcum["eksen"])
        # State yoksa da eksen kilidi güvenli tarafta kalır (görsel olay);
        # kanıt listesi olmadığı için gözlem/çıkarım bloğu boş döner.
        self.assertIn("Eksen: gorsel_olay", anlati_ekseni_talimati(None, None))
        self.assertEqual("", gozlem_ayrim_bloku(None, None))


class GozlemCikarimAyrimiTestleri(unittest.TestCase):
    """Fact Lock ihlali: gözlem, çıkarım ve bilinmeyen ayrı tutulmalı."""

    def test_gozlem_ve_cikarim_ayri_bloklarda(self):
        blok = gozlem_ayrim_bloku(KAPI_VIDEO, KAPI_FACT)
        self.assertIn("GÖZLEM / ÇIKARIM AYRIMI", blok)
        self.assertIn("tutulan yüzey donmamış", blok)
        self.assertIn("KESİN GERÇEK gibi anlatılamaz", blok)
        self.assertIn("BİLİNMİYOR", blok)
        # Gözlem satırı tahmin bölümüne düşmemeli.
        kesin_bolum = blok.split("KESİN GERÇEK gibi anlatılamaz")[0]
        self.assertIn("tutulan yüzey donmamış", kesin_bolum)

    def test_blok_tekrarsiz_ve_sinirli(self):
        blok = gozlem_ayrim_bloku(KAPI_VIDEO, KAPI_FACT)
        self.assertLessEqual(len(blok.splitlines()), 20)
        self.assertEqual(blok.count("tutulan yüzey donmamış"), 1)

    def test_kanit_yogun_eksende_uydurma_yasagi_yine_yazilir(self):
        talimat = anlati_ekseni_talimati({}, FIYAT_FACT)
        self.assertIn("Eksen: kanit_yogun", talimat)
        self.assertIn("INFERENCE ve UNKNOWN", talimat)


class EksenKilidiZincirTestleri(unittest.TestCase):
    """Aynı kilit Research → Editorial → Detective → Hook → Writer → Critic → QA."""

    def setUp(self):
        self.gorsel_talimat = anlati_ekseni_talimati(KAPI_VIDEO, KAPI_FACT)

    def test_research_promptu_kanitsiz_videoda_uydurma_yasagi_tasir(self):
        prompt = research_promptunu_olustur()
        self.assertIn("ANLATI EKSENİ", prompt)
        self.assertIn("boş liste döndür", prompt)
        self.assertIn("En az 3 sinyal üretmek için zorlama YOK", prompt)
        self.assertIn('status: "INFERENCE"', prompt)
        # Mevcut research sözleşmesi korunur.
        self.assertIn("TÜRKİYE İLGİ SİNYALLERİ", prompt)

    def test_editorial_promptu_eksen_secimini_zorunlu_kilar(self):
        prompt = editorial_promptunu_olustur("dengeli")
        self.assertIn("BİLGİ YOĞUNLUĞU DÜŞÜK VİDEOLAR", prompt)
        self.assertIn("core_story) VİDEODA GÖRÜLEN OLAYDIR", prompt)
        self.assertIn("görsel olay ekseni", prompt)
        # Türkiye önceliği kuralı kanıtlı videolar için korunur.
        self.assertIn("TÜRKİYE İLGİ ÖNCELİĞİ", prompt)

    def test_gorsel_olay_talimati_teknik_uydurmayi_yasaklar(self):
        self.assertIn("Eksen: gorsel_olay", self.gorsel_talimat)
        self.assertIn("TEKNİK AÇIKLAMA UYDURMA YASAĞI", self.gorsel_talimat)
        self.assertIn("seramik kaplama", self.gorsel_talimat)
        self.assertIn("boya koruma filmi", self.gorsel_talimat)
        self.assertIn("FİYAT/ÖTV/MENZİL/GÜÇ/MENŞE üretme", self.gorsel_talimat)

    def test_gorsel_olay_talimati_dogal_hikaye_eksenini_tarif_eder(self):
        for ifade in ("şaşkınlık", "beklenmedik sonuç", "komikliği", "iki kişinin farklı tepkisi"):
            self.assertIn(ifade, self.gorsel_talimat)
        self.assertIn("GÖZLEM ≠ ÇIKARIM", self.gorsel_talimat)

    def test_detective_ekseni_ve_ayrimi_gorur(self):
        router = _Router()
        _detective_calistir(router, KAPI_VIDEO, KAPI_FACT, {}, lambda *_: None)
        self.assertIn("Eksen: gorsel_olay", router.prompts[0])
        self.assertIn("GÖZLEM / ÇIKARIM AYRIMI", router.contents[0])

    def test_hook_ekseni_gorur_ve_kalite_cubugunu_korur(self):
        router = _Router()
        _hook_gen_calistir(router, {}, KAPI_FACT, {}, lambda *_: None)
        self.assertIn("Eksen: gorsel_olay", router.prompts[0])
        self.assertIn("SOMUT DAYANAK ZORUNLU", router.prompts[0])

    def test_writer_duo_promptunda_eksen_ve_ayrim_var(self):
        router = _Router()
        _script_writer_calistir(
            router, {}, {}, KAPI_FACT, {}, KAPI_VIDEO, SURE, lambda *_: None,
            mod="DUO", hedef_kelime=120, hedef_kelime_bilgisi="Hedef 120 kelime.",
            segment_butcesi=_segment_butcesi_olustur(120, 108, 132, "DUO"),
        )
        self.assertIn("Eksen: gorsel_olay", router.prompts[0])
        self.assertIn("GÖZLEM / ÇIKARIM AYRIMI", router.contents[0])

    def test_qa_promptu_eksen_denetimini_tasir(self):
        prompt = qa_promptunu_olustur("dengeli")
        self.assertIn("narrative_axis_check", prompt)
        self.assertIn("narrative_axis_check", QA_SCHEMA["properties"])
        # Mevcut QA kontrolleri korunur.
        for kontrol in ("fact_check", "viral_priority_check", "duo_check", "curiosity_arc_check", "payoff_check"):
            self.assertIn(kontrol, prompt)

    def test_qa_girdisinde_eksen_kilidi_ve_ayrim_bulunur(self):
        router = _Router({"tone_check": "PASS", "viral_priority_check": "PASS",
                          "overall": "PASS", "regeneration_targets": []})
        _qa_calistir(router, KAPI_VIDEO, KAPI_FACT, {}, {}, {}, {}, SURE, lambda *_: None,
                     {"mode": "DUO"}, {"contract": {"mode": "DUO"}}, "dengeli")
        self.assertIn("ANLATI EKSENİ KİLİDİ", router.contents[0])
        self.assertIn("GÖZLEM / ÇIKARIM AYRIMI", router.contents[0])


class CriticEksenTestleri(unittest.TestCase):
    """Critic boyutları korunur; eksen ihlali kalite kusuru olarak denetlenir."""

    def test_critic_bes_boyutu_korunur(self):
        for name in ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff"):
            self.assertIn(name, CRITIC_SCHEMA["properties"]["dimensions"]["required"])

    def test_critic_eksen_denetimini_gorur_ama_boyut_eklemez(self):
        router = _Router({"score": 8, "approved": True, "feedback": ""})
        _critic_calistir(router, {"segments": []}, {}, lambda *_: None,
                         video_state=KAPI_VIDEO, fact_state=KAPI_FACT)
        prompt = router.prompts[0]
        self.assertIn("Eksen: gorsel_olay", prompt)
        self.assertIn("EKSEN VE KANIT DENETİMİ", prompt)
        self.assertIn("boyutlara EK bir boyut değil", prompt)
        self.assertEqual(
            ["hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff"],
            CRITIC_SCHEMA["properties"]["dimensions"]["required"],
        )
        self.assertIn("GÖZLEM / ÇIKARIM AYRIMI", router.contents[0])

    def test_critic_kontrolu_eksen_baglamini_iletir(self):
        router = _Router({"score": 9, "approved": True, "feedback": "", "dimensions": {
            name: {"score": 9, "reason": "yeterli"}
            for name in ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
        }})
        sonuc = _critic_kontrolu(router, {"segments": []}, {}, lambda *_: None, "", 1, mod="DUO",
                                video_state=KAPI_VIDEO, fact_state=KAPI_FACT)
        self.assertIn("Eksen: gorsel_olay", router.prompts[0])
        self.assertEqual("approved", sonuc["status"])


class SoloVeRitimKorumasiTestleri(unittest.TestCase):
    """Kapsam sınırı: SOLO davranışı ve DUO ritim kapısı değişmez."""

    def test_solo_writer_promptunda_diyalog_kilidi_korunur(self):
        router = _Router()
        _script_writer_calistir(
            router, {}, {}, KAPI_FACT, {}, KAPI_VIDEO, SURE, lambda *_: None,
            mod="SOLO_FEMALE", hedef_kelime=120, hedef_kelime_bilgisi="Hedef 120 kelime.",
            segment_butcesi=_segment_butcesi_olustur(120, 108, 132, "SOLO_FEMALE"),
        )
        prompt = router.prompts[0]
        self.assertIn("Diyalog kalıbı, ikinci karaktere hitap veya soru-cevap boşluğu YASAK", prompt)
        self.assertNotIn("DİYALOG BU OLAYDAN BESLENİR", prompt)
        self.assertNotIn("ATIŞMA VE KIŞKIRTMA", prompt)
        # SOLO da eksen kilidini görür (tek anlatıcı notuyla).
        self.assertIn("Eksen: gorsel_olay", prompt)
        self.assertIn("tek anlatıcıyla kurulur", prompt)

    def test_solo_critic_scalar_sozlesmesi_degismez(self):
        router = _Router({"score": 8, "approved": True, "feedback": ""})
        _critic_calistir(router, {"segments": []}, {}, lambda *_: None,
                         mod="SOLO_FEMALE", video_state=KAPI_VIDEO, fact_state=KAPI_FACT)
        prompt = router.prompts[0]
        self.assertIn("Eğer 10 üzerinden 7 veya üzeriyse approved: true yap", prompt)
        self.assertNotIn("EKSEN VE KANIT DENETİMİ", prompt)
        self.assertNotIn("GÖZLEM / ÇIKARIM AYRIMI", router.contents[0])

    def test_duo_ritim_kapisi_aynen_calisir(self):
        tek_cumle = {
            "segments": [
                {"speaker": "female" if i % 2 == 0 else "male",
                 "text": "Burada tek başına duran bir replik var."}
                for i in range(12)
            ]
        }
        sonuc = _duo_ritim_kontrolu(tek_cumle)
        self.assertFalse(sonuc["passed"])
        self.assertEqual("mechanical_single_sentence_alternation", sonuc["reason"])
        blok = {
            "segments": [
                {"speaker": "female", "text": "Kolu tutan yüzey donmamış. Buz her yerde ama tam orada yok. Bu bir tesadüf olamaz."},
                {"speaker": "male", "text": "Belki de kaplama işe yarıyordur. Ama kolun üstündeki katman kalkmış görünüyor. O zaman aynı yüzeyde iki farklı sonuç var."},
            ]
        }
        self.assertTrue(_duo_ritim_kontrolu(blok)["passed"])

    def test_ritim_kapisi_olu_duo_govdesi_temizlendi_ve_calisan_yol_korundu(self):
        """Bulgu F: DUO rewrite gövdesi ulaşılamazdı; çalışan yol birebir kalmalı.

        İki çağrı yeri de mod != "DUO" dalında. Ölü gövde kaldırıldı; DUO ile
        çağrılırsa fail-open "geçti" yerine fail-closed dönülür.
        """
        from core.agentic import _duo_ritim_kapisi

        script = {"segments": [{"speaker": "female", "text": "Tek cümle."}]}
        cagri = []

        def _writer(*args, **kwargs):
            cagri.append(kwargs.get("feedback"))
            return {"segments": [{"speaker": "male", "text": "Yeni cümle."}]}, "m"

        with patch("core.agentic._script_writer_calistir", side_effect=_writer):
            hazir, model, sonuc, rewrite, hata = _duo_ritim_kapisi(
                object(), script, {}, {}, {}, {}, {}, 30, lambda *_: None,
                mod="SOLO_FEMALE", hedef_kelime=100, hedef_kelime_bilgisi="",
                segment_butcesi="",
            )
            self.assertEqual({"passed": True, "reason": "not_duo"}, sonuc)
            self.assertIsNone(model)
            self.assertFalse(rewrite)
            self.assertIsNone(hata)
            self.assertTrue(hazir.get("segments"), "TTS için normalize edilmiş metin dönmeli")

            # DUO ile yanlış yerden çağrılırsa Writer çağrılmaz ve onay verilmez.
            _, _, duo_sonuc, duo_rewrite, _ = _duo_ritim_kapisi(
                object(), script, {}, {}, {}, {}, {}, 30, lambda *_: None,
                mod="DUO", hedef_kelime=100, hedef_kelime_bilgisi="", segment_butcesi="",
            )
        self.assertFalse(duo_sonuc["passed"], "ölü yol fail-open olmamalı")
        self.assertEqual("duo_rhythm_gate_misrouted", duo_sonuc["reason"])
        self.assertFalse(duo_rewrite)
        self.assertEqual([], cagri, "ölü yoldan Writer çağrısı yapılmamalı")


class EditorialEksenDenetimiTestleri(unittest.TestCase):
    """Kanıtsız videoda yüksek fact_strength veren Editorial adayı işaretlenir."""

    def test_kanitsiz_videoda_uydurulmus_guclu_aday_isaretlenir(self):
        from core.pipeline import _editorial_eksen_denetimi

        logs = []
        state = {
            "story_options": [
                {"isim": "Seramik kaplama etkisi", "kategori": "teknoloji", "fact_strength": 9},
                {"isim": "Kapı kolu ayrıntısı", "kategori": "tasarim", "fact_strength": 6},
            ],
            "selected_story_index": 0,
        }
        sonuc = _editorial_eksen_denetimi(state, KAPI_VIDEO, KAPI_FACT, logs.append)
        audit = sonuc["_anlati_ekseni_audit"]
        self.assertEqual("review", audit["status"])
        self.assertEqual(GORSEL_OLAY, audit["eksen"])
        self.assertEqual(1, len(audit["dusuk_kanitli_guclu_adaylar"]))
        self.assertEqual(0, audit["dusuk_kanitli_guclu_adaylar"][0]["index"])
        self.assertTrue(any("Editorial eksen uyarısı" in line for line in logs))

    def test_kanitli_videoda_adaylar_isaretlenmez(self):
        from core.pipeline import _editorial_eksen_denetimi

        state = {"story_options": [{"isim": "Fiyat çelişkisi", "kategori": "celiski", "fact_strength": 9}]}
        sonuc = _editorial_eksen_denetimi(state, {}, FIYAT_FACT, lambda *_: None)
        self.assertEqual("aligned", sonuc["_anlati_ekseni_audit"]["status"])
        self.assertEqual([], sonuc["_anlati_ekseni_audit"]["dusuk_kanitli_guclu_adaylar"])

    def test_denetim_oncelik_denetimiyle_birlikte_korunur(self):
        from core.pipeline import _editorial_eksen_denetimi, _editorial_oncelik_denetimi

        state = {"story_options": [
            {"isim": "Fiyat", "kategori": "fiyat_deger", "toplam_oncelik": 9},
            {"isim": "Kapı", "kategori": "tasarim", "toplam_oncelik": 5},
        ], "selected_story_index": 1}
        ara = _editorial_eksen_denetimi(state, KAPI_VIDEO, KAPI_FACT, lambda *_: None)
        son = _editorial_oncelik_denetimi(ara, lambda *_: None)
        self.assertIn("_anlati_ekseni_audit", son)
        self.assertEqual("review", son["_runtime_priority_audit"]["status"])


class PipelineEksenKaydiTestleri(unittest.TestCase):
    """Eksen ölçümü pipeline state'ine yazılır (teşhis + rapor)."""

    def test_metin_pipeline_ekseni_state_e_yazar(self):
        from core import pipeline as pl

        class _R:
            def metin_uret(self, content, prompt, schema, log, **kwargs):
                if schema.get("properties", {}).get("story_options"):
                    return {
                        "story_options": [{
                            "isim": "Görsel olay", "kategori": "tasarim",
                            "fact_strength": 8, "turkish_audience_relevance": 5,
                            "economic_or_practical_impact": 3, "surprise_gap": 7,
                            "visual_support": 9, "shareability": 8,
                            "repetition_risk": 2, "toplam_oncelik": 7.5,
                            "dayanak": "Kapı kolu donmamış.",
                        }],
                        "core_story": "Kapı kolu donmuyor.", "selected_story_index": 0,
                        "selected_story_category": "tasarim",
                        "selection_rationale": "Dış kanıt yok, görsel olay esas.",
                        "why_it_matters": "Merak uyandırıyor.", "primary_facts": ["Kol donmamış."],
                        "audience_trigger": "merak", "tone": "eğlence",
                    }, "fake-model"
                if schema.get("properties", {}).get("anlatim_modu"):
                    return {"anlatim_modu": "SOLO_FEMALE", "duo_katma_degeri": "yok",
                            "solo_katma_degeri": "yeterli", "guven": 0.9, "gerekce": "kısa"}, "fake-model"
                return {}, "fake-model"

            def istek_profili(self, *a, **k):
                import contextlib
                return contextlib.nullcontext()

        logs = []
        with unittest.mock.patch.object(pl, "agentic_icerik_uretimi", return_value=(
                {}, "m", {}, {}, False, None, "LEGACY", "", {})), \
             unittest.mock.patch.object(pl, "_research_calistir", return_value=(KAPI_FACT, "m")), \
             unittest.mock.patch.object(pl, "_caption_eksikse_tamamla", side_effect=lambda *a, **k: ({}, "m")):
            payload = pl.metin_pipeline_calistir(_R(), "Kapı kolu videosu", "dengeli", "Autonoe", logs.append, sure_saniye=30)
        self.assertEqual(GORSEL_OLAY, payload["pipeline_state"]["anlati_ekseni"]["eksen"])
        self.assertTrue(any("Anlatı ekseni: gorsel_olay" in line for line in logs))


if __name__ == "__main__":
    unittest.main()


class QaEksenKararZinciriTestleri(unittest.TestCase):
    """Bulgu A: narrative_axis_check karar zincirinde GERÇEKTEN etkili olmalı.

    Kök neden (Ocak 2026 bağımsız denetimi): alan promptta ve şemada vardı ama
    `QA_CHECK_TARGETS` / `QA_TARGET_ALIASES` haritalarında YOKTU. Model
    overall=PASS + boş hedef listesi verip eksen denetimine FAIL yazdığında
    üretim render'a gidiyordu (fail-open); tersinde hedef çözülemediği için
    hedefli yenileme yerine tam duruş oluyordu.
    """

    EKSEN_FAIL = ("FAIL: metin ekrandaki 3D gösterimden sensör algısı sonucunu "
                  "kesin dille çıkarıyor")
    EKSEN_PASS = "PASS: eksen kilidiyle uyumlu, kanıtsız teknik iddia yok"
    OK = "PASS: kontrol uygulandı ve sorun bulunmadı"

    def _qa_state(self, axis, overall="PASS", targets=None):
        durum = {
            key: self.OK for key in (
                "fact_check", "model_check", "video_check", "current_data_check",
                "hook_check", "length_check", "tts_check", "repetition_check",
                "brand_check", "tone_check", "viral_priority_check",
                "curiosity_arc_check", "payoff_check", "duo_check", "cover_check",
                "visual_match_check", "caption_check", "hashtag_check", "threads_check",
            )
        }
        durum.update({
            "overall": overall,
            "regeneration_targets": list(targets or []),
            "narrative_axis_check": axis,
        })
        return durum

    def _router(self, state):
        class _R:
            def metin_uret(self, content, prompt, schema, log, **kwargs):
                return dict(state), "fake-qa"
        return _R()

    @property
    def _son_model(self):
        return getattr(self, "_model", None)

    def _qa_state_for_mode(self, mode):
        """Açık PASS'lı state, yalnız eksen alanı eksik."""
        state = self._qa_state(self.EKSEN_PASS)
        state.pop("narrative_axis_check")
        return state

    def _calistir(self, state, mode):
        sonuc, self._model = _qa_calistir(
            self._router(state), {}, {}, {}, {}, {}, {}, SURE, lambda *_: None,
            duo_plan={"mode": mode}, duo_script={"segments": []},
        )
        return sonuc

    def test_eksen_fail_genel_pass_ile_silinemez_duo(self):
        sonuc = self._calistir(self._qa_state(self.EKSEN_FAIL, "PASS"), "DUO")
        self.assertEqual("FAIL", sonuc["overall"])
        self.assertEqual("PASS", sonuc["overall_model"])
        from core.pipeline import _qa_sonucunu_coz
        overall, hedefler, failing = _qa_sonucunu_coz(sonuc, {}, SURE, lambda *_: None,
                                                      expected_mode="DUO")
        self.assertEqual("FAIL", overall)
        self.assertEqual(["DUO_SCRIPT_FAIL"], hedefler)
        self.assertIn("narrative_axis_check", failing)

    def test_eksen_fail_genel_pass_ile_silinemez_solo(self):
        sonuc = self._calistir(self._qa_state(self.EKSEN_FAIL, "PASS"), "SOLO_FEMALE")
        from core.pipeline import _qa_sonucunu_coz
        overall, hedefler, _ = _qa_sonucunu_coz(sonuc, {}, SURE, lambda *_: None,
                                                expected_mode="SOLO_FEMALE")
        self.assertEqual("FAIL", overall)
        # SOLO'da DUO hedefi üretilmez; seslendirme yenilenir.
        self.assertEqual(["VOICEOVER_FAIL"], hedefler)

    def test_hedefsiz_fail_eksen_uzerinden_cozulur(self):
        sonuc = self._calistir(self._qa_state(self.EKSEN_FAIL, "FAIL", []), "DUO")
        from core.pipeline import _qa_sonucunu_coz
        overall, hedefler, failing = _qa_sonucunu_coz(sonuc, {}, SURE, lambda *_: None,
                                                      expected_mode="DUO")
        self.assertEqual("FAIL", overall)
        self.assertEqual(["DUO_SCRIPT_FAIL"], hedefler)
        geri_bildirim = __import__("core.pipeline", fromlist=["x"])._qa_geri_bildirimi_olustur(failing, hedefler)
        self.assertIn("narrative_axis_check", geri_bildirim)

    def test_bos_veya_belirsiz_eksen_karari_degerlendirilmedi_sayilir(self):
        """Bulgu A (ikinci denetim): alan ZORUNLU; yoksa da PASS verilmez.

        Önceki halde alan tamamen silindiğinde `overall=PASS` kabul ediliyordu:
        model yalnız alanı atlayarak eksen denetiminden kaçabiliyordu.
        """
        for axis in ("", None, "belirsiz", "   "):
            with self.subTest(axis=axis):
                state = self._qa_state(self.EKSEN_PASS)
                if axis is None:
                    state.pop("narrative_axis_check")
                else:
                    state["narrative_axis_check"] = axis
                sonuc = self._calistir(state, "DUO")
                self.assertEqual("FAIL", sonuc["overall"])
                self.assertTrue(sonuc.get("qa_unavailable"), "QA doğrulanamamış sayılmalı")
                self.assertEqual("unverified", sonuc["qa_status"])
                self.assertEqual("qa-schema-error", self._son_model)
                self.assertIn("narrative_axis_check", sonuc["reason"])

    def test_eksen_denetimi_ikinci_hukum_tasirsa_dogrulanamaz(self):
        for axis in ("PASS: eksen uyumlu. FAIL: ama payoff zayıf.",
                     "FAIL: eksen ihlali. PASS: sonra düzeldi."):
            with self.subTest(axis=axis):
                sonuc = self._calistir(self._qa_state(axis, "PASS"), "DUO")
                self.assertEqual("FAIL", sonuc["overall"])
                self.assertTrue(sonuc["qa_unavailable"])
                self.assertEqual("qa-schema-error", self._son_model)

    def test_eksen_alani_semada_zorunlu(self):
        self.assertIn("narrative_axis_check", QA_SCHEMA["required"])
        self.assertEqual("string", QA_SCHEMA["properties"]["narrative_axis_check"]["type"])

    def test_solo_modda_da_eksen_alani_zorunlu(self):
        state = self._qa_state(self.EKSEN_PASS)
        state.pop("narrative_axis_check")
        sonuc = self._calistir(state, "SOLO_FEMALE")
        self.assertEqual("FAIL", sonuc["overall"])
        self.assertTrue(sonuc["qa_unavailable"])

    def test_eksik_eksen_alani_duo_ve_solo_modlarinda_fail_closed(self):
        """Eksik alan QA'yı doğrulanamaz yapar: iki modda da render hedefi yoktur.

        Açık `FAIL` hükmü taşıyan eksen alanı ise (aşağıdaki testler) DUO/SOLO
        hedef eşlemesini korur: DUO_SCRIPT_FAIL / VOICEOVER_FAIL.
        """
        from core.pipeline import _qa_sonucunu_coz
        for mode in ("DUO", "SOLO_FEMALE"):
            with self.subTest(mode=mode):
                sonuc = self._calistir(self._qa_state_for_mode(mode), mode)
                self.assertTrue(sonuc["qa_unavailable"])
                overall, hedefler, failing = _qa_sonucunu_coz(
                    dict(sonuc), {}, SURE, lambda *_: None, expected_mode=mode,
                )
                self.assertEqual("FAIL", overall)
                self.assertEqual([], hedefler, "doğrulanamayan QA yenileme hedefi üretmez")
                self.assertEqual({}, failing)

    def test_eksen_pass_ise_genel_pass_korunur(self):
        sonuc = self._calistir(self._qa_state(self.EKSEN_PASS, "PASS"), "DUO")
        self.assertEqual("PASS", sonuc["overall"])
        self.assertNotIn("narrative_axis_unverified", sonuc)

    def test_eksen_hedefi_sosyal_nonblocking_yola_kacmaz(self):
        from core.pipeline import QA_SOCIAL_NONBLOCKING_TARGETS, _qa_sonucunu_coz
        sonuc = self._calistir(self._qa_state(self.EKSEN_FAIL, "FAIL", ["DUO_SCRIPT_FAIL"]), "DUO")
        _, hedefler, _ = _qa_sonucunu_coz(sonuc, {}, SURE, lambda *_: None, expected_mode="DUO")
        self.assertFalse(set(hedefler) <= QA_SOCIAL_NONBLOCKING_TARGETS)
