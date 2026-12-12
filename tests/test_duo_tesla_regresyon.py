"""Tesla videosu DUO regresyonu — hikâye ekseni doğru kurulsa da diyalog kalitesi.

Gerçek üretim (Ocak 2026, Tesla sis / 3D görselleştirme videosu). Üç aday:

  Aday 1: 6 blok, tek cümle %100, geçiş %100 → ritim reddi
  Aday 2: 4 blok, tek cümle %100, geçiş %100 → ritim GEÇTİ, Critic 5 puanla reddetti
          (hook 7, curiosity_arc 5, dialogue_reciprocity 4, rhythm 6, payoff 4)
  Aday 3: 8 blok, tek cümle %100, geçiş %100 → ritim reddi

Critic bulgusu: açılış sis ve ekrandaki 3D görselleştirme üzerinden merak kuruyor,
ama konuşma fiyata/genel övgüye kayıyor; iki konuşmacı birbirinin argümanını
geliştirmiyor (bağımsız monologlar) ve final açılıştaki merakı karşılamıyor.

Bu dosya üç ayrı kök nedeni kilitler:
  1. Kısa (4 blok) metin ritim kapısından MUAF geçiyordu → mekanik diyalog
     ölçüsüz kalıyordu. İstisna kaldırılmadı, daraltıldı; kısa mekanik metin de
     yakalanır, gerçek kısa tepkiler korunur.
  2. "Kısa istisnasıyla geçen" metin Critic'e bildirilmiyordu → Critic de
     denetlemiyordu. Artık muafiyet gerekçesiyle Critic'e devredilir.
  3. Aday 1'in Critic gerekçeleri (curiosity_arc/reciprocity/payoff), aday 2'nin
     ritim hatası yüzünden aday 3'e taşınmıyordu → birikimli geri bildirim.

Kapı kolu (görsel olay) regresyonu tests/test_anlati_ekseni.py'de korunuyor.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import agentic
from core.agentic import (
    _birikimli_geri_bildirim_metni,
    _critic_calistir,
    _duo_ritim_kontrolu,
    _script_writer_calistir,
    agentic_icerik_uretimi,
)
from core.anlati_ekseni import GORSEL_OLAY, bilgi_yogunlugunu_olc
from core.schemas import CRITIC_SCHEMA

# --- Gerçek Tesla üretiminin şekli ------------------------------------------
TESLA_VIDEO = {
    "video_identity": {"brand": "Tesla", "exact_model": "UNKNOWN", "confidence": "medium"},
    "observed_facts": [
        "Ekranda 3D araç görselleştirmesi var, çevredeki nesneleri çiziyor.",
        "Görüntüde yoğun sis var; ekrandaki görselleştirme sisi 'görüyor' gibi görünüyor.",
    ],
    "unknowns": [
        "Bu görselleştirmenin hangi sensörlerden beslendiği doğrulanamıyor.",
        "Sisin algılamayı nasıl etkilediğine dair teknik veri yok.",
    ],
    "possible_inference": ["Sistem sisi fark ediyor olabilir."],
    "visual_opportunities": ["Sis içinde 3D çizimin belirdiği an."],
    "viral_arastirma_ihtiyaclari": [],
}

TESLA_FACT = {
    "facts": [
        {"fact": "Ekranda 3D araç görselleştirmesi görülüyor.", "status": "OBSERVED"},
        {"fact": "Görüntüde yoğun sis var.", "status": "OBSERVED"},
        {"fact": "Sensör/algılama performansı doğrulanamadı.", "status": "UNKNOWN"},
    ],
    "turkiye_satis_durumu": "BILINMIYOR",
    "turkiye_fiyati": "",
    "turkiye_ilgi_sinyalleri": [],
    "arastirma_notu": "Teknik performans/güvenlik iddiası doğrulanamadı.",
}

# Aday 2 — 4 blok, hepsi tek cümle, kusursuz kadın-erkek salınımı, konu fiyata kaymış.
TESLA_ADAY_2 = {
    "segments": [
        {"speaker": "female", "tts_tag": "[meraklı]",
         "text": "Ekrandaki üç boyutlu çizim sisi gösteriyor gibi."},
        {"speaker": "male", "tts_tag": "[vurgulu]",
         "text": "Bu sistemin fiyatı da bir hayli yüksek."},
        {"speaker": "female", "tts_tag": "[şaşırarak]",
         "text": "Tesla genel olarak çok iyi bir marka bence."},
        {"speaker": "male", "tts_tag": "[savunarak]",
         "text": "Yani bu paraya alınacak en mantıklı araç."},
    ],
    "yorum_tetikleyici_soru": "Siz ne düşünüyorsunuz?",
}


class _Router:
    """Sıralı yanıt veren sahte router (schema'ya göre çağrı sayar)."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.requests = []
        self.prompts = []
        self.contents = []

    def metin_uret(self, content, prompt, schema, log, **kwargs):
        self.requests.append((schema, content))
        self.prompts.append(prompt)
        self.contents.append(content)
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        if isinstance(response, Exception):
            raise response
        return response, f"fake-model-{self.calls}"

    def call_count(self, schema):
        return sum(request_schema is schema for request_schema, _ in self.requests)


def _detective():
    return {"kronik_sikayetler": ["Servis maliyeti"], "turkiye_ozel_magduriyet": "",
            "viral_kan_mali": "Sis içinde 3D çizim"}


def _hook():
    return {"secilen_sablon": "Ters_Kose", "kapak_metni": "SİSİ GÖRÜYOR",
            "ilk_3_saniye_kanca": "Sis her yeri kaplamış ama ekran hâlâ çiziyor."}


def _metadata():
    return {"reels_baslik": "Sis ve ekran", "reels_aciklama": "x" * 700,
            "reels_hashtag": ["otomobil", "tesla", "sis", "surus", "teknoloji"]}


def _blok(speaker, text, tag="[vurgulu]"):
    return {"speaker": speaker, "tts_tag": tag, "text": text}


def _critic(score, approved, feedback="", dimensions=None):
    names = ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
    normalized = {name: {"score": 8, "reason": f"{name} yeterli."} for name in names}
    for name, value in (dimensions or {}).items():
        normalized[name] = {"score": value, "reason": f"{name} başarısız; hedefli revizyon gerekli."}
    return {"score": score, "dimensions": normalized, "approved": approved, "feedback": feedback}


# Gerçek aday 2'nin Critic çıktısı (puanlar birebir üretim raporundan).
TESLA_CRITIC_2 = _critic(
    5, False,
    "Açılışta sis ve 3D görselleştirme üzerinden merak kuruluyor ama konuşma fiyata ve genel övgüye kayıyor; "
    "iki konuşmacı birbirinin argümanını geliştirmiyor ve final açılıştaki merakı karşılamıyor.",
)


def _tesla_critic_2_detayli():
    return {
        "score": 5,
        "dimensions": {
            "hook": {"score": 7, "reason": "Sis ve 3D çizim somut bir izleme sebebi veriyor."},
            "curiosity_arc": {"score": 5, "reason": "Açılıştaki sis merakı fiyata kayarak kayboluyor."},
            "dialogue_reciprocity": {"score": 4, "reason": "İki konuşmacı bağımsız monolog gibi konuşuyor."},
            "rhythm": {"score": 6, "reason": "Bloklar tek cümlelik ve kesintisiz salınımda."},
            "payoff": {"score": 4, "reason": "Final açılıştaki merakı karşılamıyor."},
        },
        "approved": False,
        "feedback": TESLA_CRITIC_2["feedback"],
    }


# Kelime/süre bütçesi bu testlerde sabitlenir: aksi halde döngü kelime
# sayısı yüzünden erken döner ve aday sırası ölçülemez.
_kelime_patch = patch("core.agentic._reels_kelime_ayarlarini_hazirla", return_value=(10, 1, 999, 2.5, 5))


def _mock_duo_ses(router, segments, output_path, log, hiz_carpani=1.0):
    Path(output_path).write_bytes(b"fake-duo-audio")
    return True, "fake-duo-tts"


_tts_patch = patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
_ses_sure_patch = patch("core.agentic._ses_suresini_al", return_value=25.0)


class TeslaKisaAdayRitimTestleri(unittest.TestCase):
    """4 bloklu, tek cümle %100 metin artık ritim kapısından sessizce geçmez."""

    def test_dort_bloklu_aday_2_mekanik_sayilir(self):
        sonuc = _duo_ritim_kontrolu(TESLA_ADAY_2)
        self.assertEqual(4, sonuc["turn_count"])
        self.assertEqual(1.0, sonuc["single_sentence_ratio"])
        self.assertEqual(1.0, sonuc["alternation_ratio"])
        self.assertFalse(sonuc["passed"], "kısa metin mekanikliği muafiyetle gizlenmemeli")
        self.assertEqual("mechanical_single_sentence_alternation", sonuc["reason"])
        self.assertEqual("", sonuc["exception_reason"])

    def test_alti_ve_sekiz_bloklu_adaylar_hala_reddedilir(self):
        for blok in (6, 8):
            with self.subTest(blok=blok):
                segments = [
                    _blok("female" if i % 2 == 0 else "male", "Sis ekranda beliren bir çizim bırakıyor.")
                    for i in range(blok)
                ]
                sonuc = _duo_ritim_kontrolu({"segments": segments})
                self.assertFalse(sonuc["passed"])
                self.assertEqual(blok, sonuc["turn_count"])

    def test_gercek_kisa_tepkiler_korunur(self):
        """Kısa video yasaklanmıyor: sözlük anlamlı tepkiler + 2 blok muaf."""
        script = {"segments": [
            _blok("female", "Bu doğru mu?", "[meraklı]"),
            _blok("male", "Oha!", "[tepki]"),
            _blok("female", "Yok artık!", "[şaşırarak]"),
            _blok("male", "Evet.", "[onaylayarak]"),
        ]}
        sonuc = _duo_ritim_kontrolu(script)
        self.assertTrue(sonuc["passed"])
        self.assertTrue(sonuc["short_video_or_reaction_exception"])
        self.assertEqual("reaction_dominant", sonuc["exception_reason"])

    def test_uc_ve_alti_blok_arasi_dogal_metin_gecer(self):
        script = {"segments": [
            _blok("female", "Ekrandaki çizim sisi görüyor gibi. Bunu neden yapıyor?", "[meraklı]"),
            _blok("male", "Sis sensörü zorluyor olabilir. Ama elimizde yalnız görüntü var.", "[düşünerek]"),
            _blok("female", "O zaman iddiayı büyütmeyelim.", "[sakin]"),
        ]}
        sonuc = _duo_ritim_kontrolu(script)
        self.assertTrue(sonuc["passed"])
        self.assertEqual("too_few_turns", sonuc["exception_reason"])

    def test_kisa_istisnasi_critic_e_devredilir(self):
        """Muafiyetle geçen kısa metin Critic promptunda işaretlenir.

        Kısa metin mekanik olduğu halde kapıdan geçebildiği için (ör. 3 blok,
        sözlük tepkileri) tek denetleyici Critic kalır; muafiyet gerekçesi ve
        oranlar ona açıkça söylenir.
        """
        kisa_muaf = {"segments": [
            _blok("female", "Sis var ya. Ekran çiziyor.", "[meraklı]"),
            _blok("male", "Fiyatı yüksek.", "[vurgulu]"),
            _blok("female", "Oha!", "[tepki]"),
        ]}
        ritim = _duo_ritim_kontrolu(kisa_muaf)
        self.assertTrue(ritim["passed"])
        self.assertTrue(ritim["exception_reason"])
        router = _Router([{"score": 8, "approved": True, "feedback": ""}])
        _critic_calistir(
            router, kisa_muaf, {}, lambda *_: None,
            video_state=TESLA_VIDEO, fact_state=TESLA_FACT, ritim_sonucu=ritim,
        )
        prompt = router.prompts[0]
        self.assertIn("RİTİM KAPISI MUAFİYETİ", prompt)
        self.assertIn("rhythm boyutunu 6'nın altında puanla", prompt)

    def test_muafiyetsiz_metinde_critic_e_muafiyet_notu_gitmez(self):
        # Beş blok, hiçbir kısa-tepki muafiyeti yok (tek cümle oranı %0):
        # kapı geçer ve Critic'e muafiyet notu GİTMEZ.
        uzun = {"segments": [
            _blok("female", "Bir düşünce. İkinci cümle. Üçüncü cümle."),
            _blok("male", "Cevap bir. Cevap iki. Cevap üç."),
            _blok("female", "İtiraz bir. İtiraz iki. Sonuç cümlesi."),
            _blok("male", "Son cevap. Gerekçe. Kapanış."),
            _blok("female", "Kapanış bir. Kapanış iki. Son söz."),
        ]}
        ritim = _duo_ritim_kontrolu(uzun)
        self.assertEqual("", ritim["exception_reason"])
        router = _Router([{"score": 8, "approved": True, "feedback": ""}])
        _critic_calistir(router, uzun, {}, lambda *_: None, ritim_sonucu=ritim)
        self.assertNotIn("RİTİM KAPISI MUAFİYETİ", router.prompts[0])


class TeslaKarsiliklilikTestleri(unittest.TestCase):
    """Critic boyutları gerçek karşılıklılık/merak/payoff ayrımını ölçmeli."""

    def test_critic_silme_testini_ve_merak_takibini_ister(self):
        router = _Router([{"score": 8, "approved": True, "feedback": ""}])
        _critic_calistir(router, TESLA_ADAY_2, {}, lambda *_: None,
                         video_state=TESLA_VIDEO, fact_state=TESLA_FACT,
                         ritim_sonucu=_duo_ritim_kontrolu(TESLA_ADAY_2))
        prompt = router.prompts[0]
        self.assertIn("SİLME TESTİ", prompt)
        self.assertIn("≤5 puan", prompt)
        self.assertIn("başka bir yere (fiyat, genel övgü, ilgisiz yan konu) kayıyorsa", prompt)
        self.assertIn("açılıştaki SOMUT ayrıntıya dönüp", prompt)

    def test_writer_duo_promptu_karşılıklılık_testini_ve_merak_zincirini_ister(self):
        router = _Router(TESLA_ADAY_2)
        _script_writer_calistir(
            router, {}, {}, TESLA_FACT, {}, TESLA_VIDEO, 40, lambda *_: None,
            mod="DUO", hedef_kelime=110, hedef_kelime_bilgisi="Hedef 110 kelime.",
        )
        prompt = router.prompts[0]
        self.assertIn("KARŞILIKLILIK TESTİ", prompt)
        self.assertIn("önceki repliği sildiğinde oku", prompt)
        self.assertIn("ilgisiz bir yan konuya kaymamalı", prompt)
        # Sabit tur/cümle zorunluluğu geri gelmemeli.
        self.assertIn("Tur/cümle kotası YOK", prompt)
        self.assertNotIn("her tur 1-3 cümle", prompt)

    def test_solo_writer_promptu_karşılıklılık_testini_almaz(self):
        router = _Router(TESLA_ADAY_2)
        _script_writer_calistir(
            router, {}, {}, TESLA_FACT, {}, TESLA_VIDEO, 40, lambda *_: None,
            mod="SOLO_FEMALE", hedef_kelime=110, hedef_kelime_bilgisi="Hedef 110 kelime.",
        )
        self.assertNotIn("KARŞILIKLILIK TESTİ", router.prompts[0])


class TeslaGeriBildirimAktarimTestleri(unittest.TestCase):
    """Aday 1'in Critic gerekçeleri, aday 2'nin ritim hatasıyla kaybolmamalı."""

    def test_birikimli_metin_tekrar_etmez_ve_sinir_koyar(self):
        birikim = [
            {"candidate": 1, "source": "Critic", "text": "Curiosity arc eksik."},
            {"candidate": 1, "source": "Critic", "text": "Curiosity arc eksik."},
            {"candidate": 2, "source": "ritim kapısı", "text": "Tek cümlelik salınım."},
        ]
        metin = _birikimli_geri_bildirim_metni(birikim)
        self.assertEqual(1, metin.count("Curiosity arc eksik."))
        self.assertIn("[Aday 1 · Critic]", metin)
        self.assertIn("[Aday 2 · ritim kapısı]", metin)
        self.assertIn("birbirine karşıt değil", metin)
        self.assertLessEqual(len(metin), 1200)

    def test_bos_birikim_bos_metin(self):
        self.assertEqual("", _birikimli_geri_bildirim_metni([]))
        self.assertEqual("", _birikimli_geri_bildirim_metni(None))

    @_tts_patch
    @_ses_sure_patch
    @_kelime_patch
    def test_critic_reddi_sonra_ritim_reddi_ucuncu_adaya_ikisini_de_tasir(self, *_):
        """Gerçek Tesla sırası: Critic reddi → ritim reddi → yeni aday."""
        aday1 = {"segments": [
            _blok("female", "Sis var. Ekran çiziyor. İlginç değil mi?"),
            _blok("male", "Fiyatı da yüksek. Marka iyi. Alınır."),
        ], "yorum_tetikleyici_soru": "Sizce?"}
        aday2 = TESLA_ADAY_2
        aday3 = {"segments": [
            _blok("female", "Sis her yeri kaplamış. Ekran yine de çiziyor. Sen bunu nasıl açıklarsın?"),
            _blok("male", "Açıklamam gerekmiyor. Elimizde yalnız görüntü var. Sensörü bilmiyoruz."),
            _blok("female", "O zaman merak ettiğimiz şey tam da bu. Çizim sisi görüyor gibi."),
            _blok("male", "Görünen o. Ama neden gördüğünü söyleyemeyiz. İşte asıl soru bu."),
        ], "yorum_tetikleyici_soru": "Sizce ekran sisi gerçekten görüyor mu?"}

        yazilacak = [(aday1, "w"), (aday2, "w"), (aday3, "w")]
        router = _Router([_detective(), _hook(), _tesla_critic_2_detayli(),
                          _critic(8, True), _metadata()])

        ritim_sirasi = [
            {"passed": True, "turn_count": 8, "total_words": 80,
             "single_sentence_ratio": 0.5, "alternation_ratio": 0.4, "exception_reason": ""},
            {"passed": False, "reason": "mechanical_single_sentence_alternation", "turn_count": 4,
             "total_words": 40, "single_sentence_ratio": 1.0, "alternation_ratio": 1.0,
             "sentence_counts": [1, 1, 1, 1], "short_video_or_reaction_exception": False,
             "exception_reason": ""},
            {"passed": True, "turn_count": 4, "total_words": 60,
             "single_sentence_ratio": 0.5, "alternation_ratio": 0.5, "exception_reason": "too_few_turns"},
        ]
        ritim_sayaci = {"n": 0}

        def ritim_olc(_state):
            sonuc = ritim_sirasi[min(ritim_sayaci["n"], len(ritim_sirasi) - 1)]
            ritim_sayaci["n"] += 1
            return dict(sonuc)
        yazilan_geri_bildirimler = []

        def writer(*args, **kwargs):
            yazilan_geri_bildirimler.append(kwargs.get("feedback") or "")
            return yazilacak[min(len(yazilan_geri_bildirimler) - 1, len(yazilacak) - 1)]

        logs = []
        with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
             patch.object(agentic, "_duo_ritim_kontrolu", side_effect=ritim_olc), \
             patch("core.agentic._ses_sure_uyumlu_mu", return_value=(True, 30.0, 1.0)):
            result = agentic_icerik_uretimi(
                router, TESLA_VIDEO, TESLA_FACT, {}, 30, "dengeli", "Autonoe", logs.append,
                mod_karari={"mode": "DUO"},
            )

        script = result[3]
        candidates = script["candidate_diagnostics"]
        # Aday 1: Critic reddi; Aday 2: ritim reddi; üçüncü aday için Critic.
        self.assertEqual(1, candidates[0]["candidate_number"])
        self.assertIn("curiosity_arc", str(candidates[0]["critic"].get("dimensions")))
        self.assertEqual("rhythm_gate_failed", candidates[1]["critic_not_called_reason"])
        # Üçüncü Writer çağrısı: hem Aday 1 Critic gerekçesi hem Aday 2 ritim gerekçesi.
        ucuncu = yazilan_geri_bildirimler[2]
        self.assertIn("[Aday 1 · Critic]", ucuncu)
        self.assertIn("[Aday 2 · ritim kapısı]", ucuncu)
        self.assertIn("merak", ucuncu.casefold())
        self.assertIn("tek cümle", ucuncu.casefold())
        # Kısa ritim istisnasıyla geçen metin Critic'e bildirildi.
        self.assertTrue(any("RİTİM KAPISI MUAFİYETİ" in p for p in router.prompts if "boyutu" in p))

    @_tts_patch
    @_ses_sure_patch
    @_kelime_patch
    def test_ritim_reddi_sonrasi_adayin_critic_puani_uydurulmaz(self, *_):
        """Ritimde kalan aday için Critic çağrılmaz, puan da üretilmez."""
        aday1 = {"segments": [
            _blok("female", "Sis var. Ekran çiziyor. İlginç."),
            _blok("male", "Fiyat yüksek. Marka iyi. Alınır."),
        ]}
        aday2 = TESLA_ADAY_2
        yazilacak = [(aday1, "w"), (aday2, "w")]
        yazilan = {"n": 0}

        def writer(*_a, **_k):
            index = min(yazilan["n"], len(yazilacak) - 1)
            yazilan["n"] += 1
            return yazilacak[index]

        ritim_sirasi = [
            {"passed": True, "turn_count": 8, "total_words": 80,
             "single_sentence_ratio": 0.5, "alternation_ratio": 0.4, "exception_reason": ""},
            {"passed": False, "reason": "mechanical_single_sentence_alternation", "turn_count": 5,
             "total_words": 55, "single_sentence_ratio": 1.0, "alternation_ratio": 1.0,
             "sentence_counts": [1] * 5, "short_video_or_reaction_exception": False,
             "exception_reason": ""},
        ]
        ritim_sayaci = {"n": 0}

        def ritim_olc(_state):
            sonuc = ritim_sirasi[min(ritim_sayaci["n"], len(ritim_sirasi) - 1)]
            ritim_sayaci["n"] += 1
            return dict(sonuc)

        router = _Router([_detective(), _hook(), _tesla_critic_2_detayli()])
        with patch.object(agentic, "_script_writer_calistir", side_effect=writer), \
             patch.object(agentic, "_duo_ritim_kontrolu", side_effect=ritim_olc):
            result = agentic_icerik_uretimi(
                router, TESLA_VIDEO, TESLA_FACT, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                mod_karari={"mode": "DUO"},
            )
        candidates = result[3]["candidate_diagnostics"]
        ikinci = [c for c in candidates if c["candidate_number"] == 2][0]
        self.assertFalse(ikinci["critic_called"])
        # Kayıtlı karar ritim kapısının hükmüdür: puan/boyut ÜRETİLMEZ.
        kayitli = ikinci.get("critic") or {}
        self.assertEqual("duo_rhythm_revision_failed", kayitli.get("reason"))
        self.assertNotIn("score", kayitli)
        self.assertNotIn("dimensions", kayitli)
        self.assertEqual(1, router.call_count(CRITIC_SCHEMA))

    @_tts_patch
    @_ses_sure_patch
    @_kelime_patch
    def test_writer_api_hatasi_kalite_reddi_olarak_gosterilmez(self, *_):
        router = _Router([_detective(), _hook()])
        with patch.object(agentic, "_script_writer_calistir", side_effect=RuntimeError("503 UNAVAILABLE")):
            result = agentic_icerik_uretimi(
                router, TESLA_VIDEO, TESLA_FACT, {}, 30, "dengeli", "Autonoe", lambda *_: None,
                mod_karari={"mode": "DUO"},
            )
        script = result[3]
        candidate = script["candidate_diagnostics"][0]
        self.assertEqual("api_error", candidate["writer_result"])
        self.assertEqual("writer_api_error", script["quality_failure"]["reason"])
        self.assertEqual(0, router.call_count(CRITIC_SCHEMA))
        self.assertFalse(result[4], "API hatasında TTS başlamamalı")


class TeslaEksenAyrimiTestleri(unittest.TestCase):
    """Sis gözlemi ile sensör/algılama iddiası ayrı kalmalı (Fact Lock)."""

    def test_tesla_videosu_gorsel_olay_ekseninde(self):
        self.assertEqual(GORSEL_OLAY, bilgi_yogunlugunu_olc(TESLA_VIDEO, TESLA_FACT)["eksen"])

    def test_sensor_iddiasi_promptta_kesin_dil_yasagiyla_isaretlenir(self):
        from core.anlati_ekseni import gozlem_ayrim_bloku

        blok = gozlem_ayrim_bloku(TESLA_VIDEO, TESLA_FACT)
        kesin = blok.split("KESİN GERÇEK gibi anlatılamaz")[0]
        self.assertIn("3D araç görselleştirmesi", kesin)
        self.assertIn("yoğun sis", kesin)
        self.assertIn("sensör", blok.casefold())
        self.assertIn("BİLİNMİYOR", blok)


if __name__ == "__main__":
    unittest.main()
