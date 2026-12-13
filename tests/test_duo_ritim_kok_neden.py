"""DUO doğal diyalog ritmi — kök neden regresyonları (PR #18).

SON BAŞARISIZ ÜRETİM (Aralık 2026, Tesla görsel-olay videosu)
-------------------------------------------------------------
Üç DUO adayı da ritim kapısından reddedildi, Critic çağrılmadı, TTS çalışmadı:

    Aday 1: 6 anlamlı blok, tek cümle oranı %100, geçiş oranı %100
    Aday 2: 4 anlamlı blok, tek cümle oranı %100, geçiş oranı %100
    Aday 3: 4 anlamlı blok, tek cümle oranı %100, geçiş oranı %100

KÖK NEDEN (kod ve test bulgularıyla)
------------------------------------
1. NORMALİZASYON/SEGMENTASYON SUÇLU DEĞİL.  Writer yanıtı şu hattan geçer:
   `router.metin_uret` (JSON + şema doğrulama) → `_kapanis_sorusunu_ayristir`
   (yalnız kapanış sorusunun replik KOPYASINI siler) → `_scripti_tts_icin_hazirla`
   (`script_metnini_konusmaya_cek`: segment metninden TTS etiketini siler) →
   `senaryoyu_otv_kilidine_cek` (doğrulanmamış vergi cümlesini çıkarır) →
   `dusunce_bloklarini_birlestir` (yalnızca BİTİŞİK AYNI konuşmacıyı BİRLEŞTİRİR).
   Bu hattın hiçbir adımı cümle bölmez. Yani metrikler Writer'ın gerçek yapısıdır:
   model N cümleyi N tek cümlelik repliğe bölmüş. (Kanıt: bu dosyadaki
   `NormalizasyonSegmentKanitTestleri`.)

2. WRITER'IN SAYILABİLİR TEK KISITI CÜMLE SAYISIYDI.  Süre bütçesi
   ("TAM N CÜMLE", "Cümleleri TEK TEK SAY", "hedefe ulaşmadan bitirmek YASAK")
   kısa videoda N=4-8 verir; "bir tur 3-5 cümle olabilir" cümlesi ise bu bütçenin
   TAMAMINI tek turda yutar — model için TUTARSIZDIR. Blok yapısının hiçbir
   sayılabilir hedefi yoktu; model sayılabilir kısıtı uyguladı ve N cümle → N
   replik üretti. Ritim kapısı da tam bu yapıyı mekanik saydı. Üç adayın kimisi
   6, kimisi 4 blok üretti: ikisi de "N cümle = N replik" yapısıdır.

3. RİTİM GERİ BİLDİRİMİ YAPISAL DEĞİLDİ VE KESİLİYORDU.  Eski talimat
   "aynı düşünceyi tek konuşmacının tek segmentte tamamlamasını sağla" diyordu:
   ne kaç blok, ne kaç tek cümlelik blok, ne de cümle bütçesiyle ilişkisi
   veriliyordu. Üstelik birikimli geri bildirim metni her maddeye eşit bütçe
   paylaştırıp KARAKTERDEN kırpıyordu; iki ritim maddesi geldiğinde talimat
   "... Aynı düşünceyi tek konuşmacının tek se…" diye kesiliyordu. Yani sonraki
   adaylar tanıyı görüyor, DÜZELTMEYİ görmüyordu. Bu yüzden üç aday aynı kalıbı
   tekrarladı.

DÜZELTME (kapı eşiği DEĞİŞMEDİ, Critic atlanmadı, aday bütçesi 3 kaldı)
------------------------------------------------------------------------
* Çelişki kaldırıldı: cümle bütçesi ile blok yapısı aynı metinde sayılabilir
  biçimde uzlaştırıldı ("N cümle N replik değildir"; tek cümlelik blok sayısı
  blok sayısının yarısını geçmez). Konuşmacı sırası SERBEST.
* Ritim geri bildirimi artık YAPISAL + SAYILABİLİR ve talimat EN BAŞTA (kırpma
  olsa bile etkili). Aynı yapı tekrarlandığında "önceki talimat uygulanmadı"
  bilgisi eklenir → aday 2/3 aynı kalıbı tekrarlamaz.
* Ölçümde tek yanlış pozitif kapatıldı: bitişik kapanış tırnağı/parantezi ile
  biten cümleler (`... dedi."`) artık sayılıyor; çok cümleli blok 1 cümle
  ölçülmüyor. Eşikler aynı.

Bu dosya A-I kabul senaryolarını gerçek segment içeriğiyle sınar; amaç yalnız
prompt içinde kelime aramak değil, kapının ve pipeline'ın DAVRANIŞINI ölçmektir.
"""
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core.agentic import (
    _duo_cumle_hedefi,
    _duo_cumle_sayisi,
    _duo_ritim_geri_bildirimi,
    _duo_ritim_kontrolu,
    _reels_kelime_ayarlarini_hazirla,
    _script_writer_calistir,
    _segment_butcesi_olustur,
    agentic_icerik_uretimi,
)
from core.config import KELIME_HIZI_ORANI
from core.schemas import (
    CRITIC_SCHEMA,
    DETECTIVE_SCHEMA,
    HOOK_GEN_SCHEMA,
    SCRIPT_WRITER_SCHEMA,
)
from core.tts_delivery import dusunce_bloklarini_birlestir


# --- Yardımcılar -------------------------------------------------------------

class _Router:
    """Şemaya göre yanıt veren sahte router.

    Writer/Critic listeleri sırayla tüketilir; liste bitince SON yanıt tekrar
    eder. Böylece "Writer aynı mekanik yapıyı üç kez üretiyor" gibi gerçek
    üretim senaryoları birebir kurulabilir.
    """

    def __init__(self, *, writer, critic, detective=None, hook=None, metadata=None):
        self.writer = list(writer) if isinstance(writer, (list, tuple)) else [writer]
        self.critic = list(critic) if isinstance(critic, (list, tuple)) else [critic]
        self.detective = detective or _detective()
        self.hook = hook or _hook()
        self.metadata = metadata or _metadata()
        self.requests = []
        self.prompts = []

    @staticmethod
    def _siradaki(liste, sayac):
        return liste[min(sayac, len(liste) - 1)]

    def metin_uret(self, *args, **kwargs):
        schema = args[2] if len(args) > 2 else kwargs.get("schema")
        self.requests.append((schema, args[0] if args else kwargs.get("content")))
        self.prompts.append(args[1] if len(args) > 1 else kwargs.get("prompt", ""))
        if schema is SCRIPT_WRITER_SCHEMA:
            yanit = self._siradaki(self.writer, self.call_count(SCRIPT_WRITER_SCHEMA) - 1)
        elif schema is CRITIC_SCHEMA:
            yanit = self._siradaki(self.critic, self.call_count(CRITIC_SCHEMA) - 1)
        elif schema is DETECTIVE_SCHEMA:
            yanit = self.detective
        elif schema is HOOK_GEN_SCHEMA:
            yanit = self.hook
        else:
            yanit = self.metadata
        if isinstance(yanit, Exception):
            raise yanit
        return yanit, f"fake-model-{len(self.requests)}"

    def call_count(self, schema):
        return sum(request_schema is schema for request_schema, _ in self.requests)

    def writer_prompts(self):
        return [
            prompt for (schema, _), prompt in zip(self.requests, self.prompts)
            if schema is SCRIPT_WRITER_SCHEMA
        ]


def _blok(speaker, metin, tag="[meraklı]"):
    return {"speaker": speaker, "tts_tag": tag, "text": metin}


def _senaryo(bloklar, soru="Sizce ekran sisi gerçekten görüyor mu?"):
    return {"segments": bloklar, "yorum_tetikleyici_soru": soru}


def _detective():
    return {"kronik_sikayetler": ["Servis maliyeti"],
            "turkiye_ozel_magduriyet": "",
            "viral_kan_mali": "Sis içinde 3D çizim"}


def _hook():
    return {"secilen_sablon": "Ters_Kose", "kapak_metni": "SİSİ GÖRÜYOR",
            "ilk_3_saniye_kanca": "Sis her yeri kaplamış ama ekran hâlâ çiziyor."}


def _critic(score=8, approved=True, feedback="", dimensions=None):
    isimler = ("hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff")
    normalize = {ad: {"score": 8, "reason": f"{ad} yeterli."} for ad in isimler}
    for ad, deger in (dimensions or {}).items():
        normalize[ad] = {"score": deger, "reason": f"{ad} başarısız; hedefli revizyon gerekli."}
    return {"score": score, "dimensions": normalize, "approved": approved,
            "feedback": feedback}


def _metadata():
    return {"reels_baslik": "Sis ve ekran", "reels_aciklama": "x" * 700,
            "reels_hashtag": ["otomobil", "tesla", "sis", "surus", "teknoloji"]}


def _mock_duo_ses(router, segments, output_path, log, hiz_carpani=1.0):
    Path(output_path).write_bytes(b"fake-duo-audio")
    return True, "fake-duo-tts"


_kelime_patch = patch("core.agentic._reels_kelime_ayarlarini_hazirla",
                      return_value=(10, 1, 999, 2.5, 5))
_ses_sure_patch = patch("core.agentic._ses_suresini_al", return_value=25.0)


# --- DOĞAL ve MEKANİK metin örnekleri ---------------------------------------

def dogal_dusunce_bloklari():
    """A/B: aynı konuşmacı düşüncesini 2-3 cümlede TAMAMLIYOR, diğeri gerçek
    tepki/karşı çıkma/tamamlayıcı yorum getiriyor. Cümleler birbirine bağlı."""
    return _senaryo([
        _blok("female",
              "Ekrandaki çizim sisi görüyor gibi. Sis her yeri kaplamış ama araç "
              "hâlâ nesneleri çiziyor. İlk gördüğümde gerçekten şaşırdım.",
              "[şaşırarak]"),
        _blok("male",
              "Şaşırmakta haklısın ama dikkat: elimizde yalnız ekran görüntüsü var. "
              "Sensörün ne gördüğünü bilmiyoruz, o yüzden kesin konuşmayalım.",
              "[düşünerek]"),
        _blok("female",
              "Tamam, nedenini bilmiyoruz. Yine de sisin içinde çizimin sürüyor olması "
              "küçük bir ayrıntı değil. Sence bu bir yazılım hilesi olabilir mi?",
              "[meraklı]"),
        _blok("male", "Hah, işte asıl soru bu. Ama hile demek için kanıt gerekir.",
              "[tepki]"),
    ])


def mekanik_paslasma():
    """C: her cümle sırayla kadın-erkek; kimse düşüncesini tamamlamıyor."""
    return _senaryo([
        _blok("female", "Ekrandaki üç boyutlu çizim sisi görüyor gibi görünüyor."),
        _blok("male", "Ama bu görüntünün nereden geldiğini kimse söylemiyor.", "[vurgulu]"),
        _blok("female", "Sisin içinde nesneleri çizmeye devam ediyor.", "[şaşırarak]"),
        _blok("male", "Yine de bu bir kanıt değil, sadece ekran görüntüsü.", "[savunarak]"),
        _blok("female", "Peki bu kadar sis varken sistem nasıl çalışıyor?"),
        _blok("male", "Onu doğrulamadan kesin konuşmayalım bence.", "[vurgulu]"),
    ])


# --- A, B, C: ritim kapısının davranışı -------------------------------------

class RitimKarariTestleri(unittest.TestCase):
    def test_A_ayni_konusmacinin_cok_cumleli_dusuncesi_PASS(self):
        sonuc = _duo_ritim_kontrolu(dogal_dusunce_bloklari())
        self.assertTrue(sonuc["passed"], sonuc)
        self.assertEqual([3, 2, 3, 2], sonuc["sentence_counts"])
        self.assertEqual(4, sonuc["turn_count"])
        self.assertLess(sonuc["single_sentence_ratio"], 0.5)
        self.assertEqual("", sonuc["reason"])

    def test_B_karsilikli_anlamli_tepki_PASS(self):
        """Diğer konuşmacı yalnız "sıradaki cümle" değil, gerçek karşılık veriyor."""
        senaryo = _senaryo([
            _blok("male",
                  "Bu görüntüde sis var ve ekran hâlâ çiziyor. Ne olduğunu bilmiyoruz "
                  "ama görüntü net. Bence asıl mesele bu belirsizlik.", "[vurgulu]"),
            _blok("female",
                  "Belirsizlik ilgi çekici, doğru. Ama 'bilmiyoruz' demek videoyu "
                  "boşaltmaz: gözlemlediğimiz şey gerçekten ilginç. "
                  "Sisin içinde çizim sürüyorsa bunu göstermek yeterli.", "[vurgulu]"),
            _blok("male", "Kabul, o zaman iddiayı büyütmeden anlatalım.", "[onaylayarak]"),
        ])
        sonuc = _duo_ritim_kontrolu(senaryo)
        self.assertTrue(sonuc["passed"], sonuc)
        self.assertEqual([3, 3, 1], sonuc["sentence_counts"])
        self.assertLess(sonuc["single_sentence_ratio"], 0.8)

    def test_C_cumle_cumle_alternation_FAIL(self):
        sonuc = _duo_ritim_kontrolu(mekanik_paslasma())
        self.assertFalse(sonuc["passed"])
        self.assertEqual("mechanical_single_sentence_alternation", sonuc["reason"])
        self.assertEqual(6, sonuc["turn_count"])
        self.assertEqual(1.0, sonuc["single_sentence_ratio"])
        self.assertEqual(1.0, sonuc["alternation_ratio"])

    def test_C_uzun_cumleler_mekanik_salinimi_kurtarmaz(self):
        """Tek cümlelik bloklar UZUN olsa da mekanik salınım hâlâ mekaniktir."""
        uzun = [
            ("female", "Bu görüntüde sisin içinde çizilen nesnelerin sayısı beklediğimden çok daha fazla görünüyor."),
            ("male", "Ama elimizde bu çizimin hangi sensörden beslendiğine dair doğrulanmış tek bir bilgi yok."),
            ("female", "Yine de ekranın sisin içinde çalışmaya devam etmesi izleyici için ilginç bir ayrıntı olabilir."),
            ("male", "Bence asıl mesele bunun bir kanıt değil yalnızca bir gözlem olduğunu net söyleyebilmek."),
        ]
        sonuc = _duo_ritim_kontrolu(_senaryo([_blok(k, v) for k, v in uzun]))
        self.assertFalse(sonuc["passed"])
        self.assertEqual(1.0, sonuc["single_sentence_ratio"])


class NormalizasyonSegmentKanitTestleri(unittest.TestCase):
    """D: normalizasyon/segmentasyon doğal metni cümlelere BÖLMÜYOR.

    Kök neden ayrımı bu testlerle kanıtlanır: doğal çok-cümleli bloklar boru
    hattından geçtikten sonra da çok-cümleli kalır; okunan transkriptte aynı
    konuşmacının sözü TEK satırdır.
    """

    def setUp(self):
        from core.agentic import _scripti_tts_icin_hazirla
        self.hazirla = _scripti_tts_icin_hazirla

    def test_normalizasyon_blok_sayisini_degistirmez(self):
        senaryo = dogal_dusunce_bloklari()
        hazir = self.hazirla(senaryo, {}, lambda *_: None, "DUO")
        self.assertEqual(len(senaryo["segments"]), len(hazir["segments"]))
        sonuc = _duo_ritim_kontrolu(hazir)
        self.assertEqual([3, 2, 3, 2], sonuc["sentence_counts"])
        self.assertTrue(sonuc["passed"])

    def test_tts_transkripti_ayni_konusmacinin_dusuncesini_tek_satirda_tutar(self):
        from core.duo_audio import _duo_transcript
        satirlar = _duo_transcript(dogal_dusunce_bloklari()["segments"]).splitlines()
        self.assertEqual(4, len(satirlar), "blok sayısı cümle sayısına bölünmemeli")
        # İlk satır 3 cümleyi birlikte taşır.
        self.assertEqual(3, _duo_cumle_sayisi(satirlar[0].split(": ", 1)[1]))

    def test_birlesik_ayni_konusmaci_tek_blok_olur_ama_farkli_konusmaci_bolunmez(self):
        bolunmus = [
            _blok("female", "Ekrandaki çizim sisi görüyor gibi."),
            _blok("female", "Sis her yeri kaplamış ama araç hâlâ çiziyor."),
            _blok("male", "Ama sensörü bilmiyoruz."),
        ]
        birlesik = dusunce_bloklarini_birlestir(bolunmus)
        self.assertEqual(["female", "male"], [s["speaker"] for s in birlesik])
        self.assertEqual(2, _duo_cumle_sayisi(birlesik[0]["text"]))

    def test_cumle_sayaci_kapanis_tirnagi_ve_parantezini_tanir(self):
        """Yanlış pozitif: `dedi."` / `(gerçekten?)` gibi kapanışlar cümleyi gizlemez."""
        metin = (
            'Kadın "sis var mı?" diye sordu. Adam "var." dedi. '
            "Sonra ekrana baktı (gerçekten mi?)"
        )
        self.assertEqual(3, _duo_cumle_sayisi(metin))
        tek = _duo_ritim_kontrolu(_senaryo([
            _blok("female", metin),
            _blok("male", 'O da "ekran çiziyor." dedi. Sonra sustu (bir süre?)'),
        ]))
        self.assertEqual([3, 2], tek["sentence_counts"])
        self.assertTrue(tek["passed"], tek)


# --- Bütçe ↔ kapı aritmetiği ------------------------------------------------

class ButceBlokAritmetigiTestleri(unittest.TestCase):
    def test_butce_cumle_sayisini_soz_alma_kotasi_gibi_sunmaz(self):
        hedef, mn, mx, _, _ = _reels_kelime_ayarlarini_hazirla(30, KELIME_HIZI_ORANI)
        butce = _segment_butcesi_olustur(hedef, mn, mx, "DUO")
        self.assertIn("BLOK ARİTMETİĞİ", butce)
        self.assertIn("ayrı replik demek DEĞİLDİR", butce)
        self.assertIn("blok sayısının yarısını geçmesin", butce)
        # Sabit bir diyalog sırası dayatılmaz.
        self.assertIn("Hangi konuşmacının hangi sırada gireceğini biz belirlemiyoruz", butce)
        self.assertNotIn("sırayla konuş", butce.casefold())
        # Mevcut cümle bütçesi sözleşmesi korunur.
        self.assertIn("CÜMLE TABANLI", butce)
        self.assertIn("TEK TEK SAY", butce)

    def test_solo_butcesi_blok_aritmetigi_almaz(self):
        hedef, mn, mx, _, _ = _reels_kelime_ayarlarini_hazirla(30, KELIME_HIZI_ORANI)
        butce = _segment_butcesi_olustur(hedef, mn, mx, "SOLO_FEMALE")
        self.assertNotIn("BLOK ARİTMETİĞİ", butce)

    def test_hedefe_uyan_her_dagitim_kapidan_gecer(self):
        """Sayılabilir hedef kapıyı garantiler: tek cümlelik bloklar ≤ blok/2."""
        cumleler = ["Bu ayrıntı gerçekten ilginç.", "Ama kanıt yok.",
                    "Ekran sisin içinde çiziyor.", "Sensörü bilmiyoruz.",
                    "Yine de görüntü net.", "Bence bekleyelim.",
                    "Sis her yeri kaplamış.", "Araç nesneleri çiziyor.",
                    "Bu bir tahmin olabilir.", "Finalde dönelim."]
        for oran in (0.5, 0.4, 0.34):
            with self.subTest(oran=oran):
                for blok_sayisi in range(2, 6):
                    tek = int(blok_sayisi * oran)
                    cok = blok_sayisi - tek
                    if tek > blok_sayisi // 2 or cok == 0:
                        continue
                    # Dağıtım: her çok-cümleli blok 2 cümle, her tek-cümleli blok 1.
                    toplam = cok * 2 + tek
                    if toplam > len(cumleler):
                        continue
                    bloklar, i = [], 0
                    for j in range(blok_sayisi):
                        boy = 2 if j < cok else 1
                        bloklar.append(_blok("female" if j % 2 == 0 else "male",
                                             " ".join(cumleler[i:i + boy])))
                        i += boy
                    sonuc = _duo_ritim_kontrolu(_senaryo(bloklar))
                    if sonuc["turn_count"] < 4:
                        # Kapı bu kadar az blokta hüküm vermez (mevcut davranış).
                        self.assertTrue(sonuc["passed"] or sonuc["exception_reason"], sonuc)
                        continue
                    self.assertTrue(sonuc["passed"], (oran, blok_sayisi, sonuc))

    def test_butce_ve_geri_bildirim_ayni_cumle_hedefini_kullanir(self):
        """Tek kaynak: bütçenin "TAM N CÜMLE" hedefi ile revizyonun cümle hedefi eşit."""
        for sure in (15, 20, 30, 45, 60, 90):
            with self.subTest(sure=sure):
                hedef, mn, mx, _, _ = _reels_kelime_ayarlarini_hazirla(sure, KELIME_HIZI_ORANI)
                butce = _segment_butcesi_olustur(hedef, mn, mx, "DUO")
                eslesme = re.search(r"TAM (\d+) CÜMLE", butce)
                self.assertIsNotNone(eslesme)
                cumle = int(eslesme.group(1))
                self.assertEqual(_duo_cumle_hedefi(hedef), cumle)
                fb = _duo_ritim_geri_bildirimi(
                    {"turn_count": cumle, "single_sentence_ratio": 1.0,
                     "alternation_ratio": 1.0, "sentence_counts": [1] * cumle,
                     "reason": "mechanical_single_sentence_alternation"},
                    hedef_kelime=hedef,
                )
                self.assertIn(f"cümle bütçesi yaklaşık {cumle} cümle", fb)


# --- E: revizyon talimatı yapısal ve tekrar önleyici -------------------------

class RevizyonTalimatiTestleri(unittest.TestCase):
    def _ritim(self, blok=6):
        return {"turn_count": blok, "single_sentence_ratio": 1.0, "alternation_ratio": 1.0,
                "sentence_counts": [1] * blok, "total_words": 11 * blok,
                "reason": "mechanical_single_sentence_alternation"}

    def test_talimat_sayilabilir_ve_yapisal(self):
        fb = _duo_ritim_geri_bildirimi(self._ritim(), hedef_kelime=85)
        self.assertIn("Deterministik DUO ritim kapısı", fb)
        self.assertIn("tek cümlelik bloklar blok sayısının yarısını GEÇMESİN", fb)
        self.assertIn("2-3 cümleyle kesintisiz", fb)
        # Ölçüm gerçek sayıları taşır (aday bazlı teşhis).
        self.assertIn("6 anlamlı blok", fb)
        self.assertIn("6 tanesi tek cümle", fb)
        # Kapıyı gevşetme talimatı YOK.
        self.assertNotIn("eşiği", fb.casefold())
        self.assertNotIn("görmezden gel", fb.casefold())

    def test_talimat_kirpilsa_bile_basta_ve_etkili(self):
        """Birikimli geri bildirim maddeyi kısaltsa da YAPILACAK İŞ başta kalır."""
        fb = _duo_ritim_geri_bildirimi(self._ritim(), hedef_kelime=85)
        self.assertTrue(
            fb[:240].count("tek cümlelik bloklar blok sayısının yarısını GEÇMESİN") == 1,
            fb[:240],
        )

    def test_ayni_yapi_tekrarinda_uyari_eklenir(self):
        ilk = _duo_ritim_geri_bildirimi(self._ritim(), hedef_kelime=85, tekrar_sayisi=0)
        ikinci = _duo_ritim_geri_bildirimi(self._ritim(), hedef_kelime=85, tekrar_sayisi=1)
        self.assertNotIn("aynı çıktı", ilk)
        self.assertIn("aynı çıktı", ikinci)
        self.assertIn("2. adayda", ikinci)
        self.assertNotEqual(ilk, ikinci)

    def test_writer_revizyon_promptu_yapisal_talimati_tasir(self):
        router = _Router(writer=mekanik_paslasma(), critic=_critic())
        _script_writer_calistir(
            router, {"kapak_metni": "X"}, {"viral_kan_mali": "bilgi"}, {}, {}, {},
            30, lambda *_: None, mod="DUO", hedef_kelime=85,
            feedback=_duo_ritim_geri_bildirimi(self._ritim(), hedef_kelime=85),
            segment_butcesi=_segment_butcesi_olustur(85, 76, 94, "DUO"),
        )
        prompt = router.prompts[0]
        self.assertIn("tek cümlelik bloklar blok sayısının yarısını GEÇMESİN", prompt)
        # Aynı metinde cümle bütçesi ve blok aritmetiği birlikte, çelişkisiz.
        self.assertIn("CÜMLE BÜTÇESİ ≠ SÖZ ALMA KOTASI", prompt)
        self.assertIn("BLOK ARİTMETİĞİ", prompt)


# --- F, G, H, I: pipeline davranışı -----------------------------------------

class PipelineRitimDavranisiTestleri(unittest.TestCase):
    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_F_ritim_PASS_olan_aday_critic_e_ulasir_ve_tts_calisir(self, mock_tts, *_):
        router = _Router(writer=dogal_dusunce_bloklari(), critic=_critic(8, True))
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )
        self.assertEqual(1, router.call_count(CRITIC_SCHEMA))
        self.assertEqual("ready", result[3]["status"])
        self.assertTrue(result[4])
        self.assertEqual(1, mock_tts.call_count)
        # Critic, kapının ÖLÇTÜĞÜ ritim sonucunu devralır (aynı metin).
        self.assertEqual(result[3]["rhythm_check"]["sentence_counts"], [3, 2, 3, 2])

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_G_ritim_FAIL_olan_aday_critic_e_ve_TTS_e_gonderilmez(self, mock_tts, *_):
        router = _Router(writer=mekanik_paslasma(), critic=_critic(9, True))
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )
        self.assertEqual(0, router.call_count(CRITIC_SCHEMA))
        self.assertEqual(0, mock_tts.call_count)
        self.assertFalse(result[4])
        adaylar = result[3]["candidate_diagnostics"]
        self.assertTrue(adaylar)
        for aday in adaylar:
            self.assertEqual("rhythm_gate_failed", aday["critic_not_called_reason"])
            self.assertFalse(aday["critic_called"])

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_E_ayni_mekanik_yapi_tekrarlanirsa_geri_bildirim_tekrari_engeller(
            self, mock_tts, *_):
        router = _Router(writer=mekanik_paslasma(), critic=_critic(8, True))
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )
        prompts = router.writer_prompts()
        self.assertEqual(3, len(prompts), "üç aday sınırı korunur")
        # Aday 2 ve 3 yapısal, sayılabilir revizyon talimatı alır.
        for prompt in prompts[1:]:
            self.assertIn("tek cümlelik bloklar blok sayısının yarısını GEÇMESİN", prompt)
            self.assertIn("BLOK ARİTMETİĞİ", prompt)
        # Aynı yapı tekrarlandığında "aynı çıktı" uyarısı eklenir → aday 3'ün
        # talimatı aday 2'den FARKLIDIR (aynı kalıbı kör tekrar etmez).
        self.assertNotIn("Bu yapı 2. adayda da aynı çıktı", prompts[1])
        self.assertIn("Bu yapı 2. adayda da aynı çıktı", prompts[2])
        adaylar = result[3]["candidate_diagnostics"]
        self.assertEqual(3, len(adaylar))
        self.assertEqual(0, adaylar[0].get("rhythm_repeat_count", 0))
        self.assertGreaterEqual(adaylar[2].get("rhythm_repeat_count", 0), 1)
        self.assertEqual("duo_rhythm_revision_failed", result[3]["quality_failure"]["reason"])
        self.assertEqual(0, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_I_uc_aday_da_basarisizsa_TTS_ve_render_calismaz(self, mock_tts, *_):
        router = _Router(writer=mekanik_paslasma(), critic=_critic(9, True))
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )
        self.assertFalse(result[4])
        self.assertEqual(0, mock_tts.call_count)
        self.assertFalse(result[5], "ses üretilmedi olarak raporlanmalı")
        self.assertEqual("", result[7] or "")
        self.assertEqual("quality_failed", result[3]["status"])

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_H_critic_reddi_kontrollu_yeniden_uretim_dongusunu_korur(self, mock_tts, *_):
        """Ritim PASS + Critic FAIL → hedefli revizyon → onay → TTS."""
        red = _critic(5, False, "Karşılıklılık zayıf.", {"dialogue_reciprocity": 4})
        router = _Router(writer=dogal_dusunce_bloklari(), critic=[red, _critic(8, True)])
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )
        adaylar = result[3]["candidate_diagnostics"]
        self.assertTrue(adaylar[0]["rhythm_check"]["passed"])
        self.assertEqual("critical_dimension_failed", adaylar[0]["rejection_reason"])
        # Yeniden üretim yapıldı ve BAŞARISIZ BOYUT revizyon talimatında taşındı.
        self.assertEqual(2, router.call_count(SCRIPT_WRITER_SCHEMA))
        revizyon = router.writer_prompts()[1]
        self.assertIn("Dialogue reciprocity", revizyon)
        self.assertIn("Fact Lock dışına çıkmadan", revizyon)
        # Ritim maddesi burada YOKTUR: aday 1 ritimden geçmişti.
        self.assertNotIn("RİTİM REVİZYONU", revizyon)
        self.assertEqual("ready", result[3]["status"])
        self.assertEqual(1, mock_tts.call_count)

    @_ses_sure_patch
    @_kelime_patch
    @patch("core.agentic.duo_ses_uret", side_effect=_mock_duo_ses)
    def test_A_ucdan_uca_dogal_metin_segment_yapisini_bozmaz(self, mock_tts, *_):
        router = _Router(writer=dogal_dusunce_bloklari(), critic=_critic(8, True))
        result = agentic_icerik_uretimi(
            router, {}, {}, {}, 30, "dengeli", "Autonoe", lambda *_: None,
            mod_karari={"mode": "DUO"},
        )
        script = result[3]
        self.assertEqual("ready", script["status"])
        self.assertEqual([3, 2, 3, 2], script["rhythm_check"]["sentence_counts"])
        self.assertEqual(1, mock_tts.call_count)
        self.assertEqual({"female", "male"}, {s["speaker"] for s in script["segments"]})
        # TTS'e giden segmentler konuşmacı bazlı ve etiketsiz metin taşır.
        for segment in script["segments"]:
            self.assertNotIn("[", segment["text"])
            self.assertIn("tts_tag", segment)


if __name__ == "__main__":
    unittest.main()
