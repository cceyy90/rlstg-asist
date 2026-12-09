"""Altyazı: zamanlama (sentetik ses), güvenilirlik kapısı, bölme, ASS ve render.

Kapsam (PR incelemesi bulguları):
  * F1 — kısa duraklı hızlı ses bile çapa üretir (ikinci eşik 0.12s).
  * Bulgu #1 — 0/1 cümle sınırında doğrulanmamış zamanlama ÜRETİLMEZ.
  * Bulgu #2 — olaylar asla çakışmaz (özellik testi, fuzz).
  * Bulgu #6 — render'da pencere içi görünürlük, sonunda gizlenme,
    DUO konuşmacı renkleri ve altyazısız/kapaklı/dikey/SOLO yolları doğrulanır.
  * 654e23e — Python tepe ölçümü (dBFS), tek FFmpeg analiz geçişi,
    volumedetect fallback ve pipeline'da istisnada ASS klasör temizliği.

Zamanlama toleransları ölçülebilir: sentetik fikstürde çapalar tam durak
konumunda olduğundan ortalama hata 0ms'dir; testler 50ms ortalama / 100ms
maksimum üst sınırı (≈5-10 kat marj) dayatır.
"""
import math
import os
import random
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import altyazi, media

RATE = 16000


def _wav(yol, parcalar):
    """parcalar: (sure, konusma_mi) — konuşma = 220 Hz ton, değilse sessizlik."""
    kare = bytearray()
    for sure, konusma in parcalar:
        n = int(RATE * sure)
        for i in range(n):
            v = int(9000 * math.sin(2 * math.pi * 220 * i / RATE)) if konusma else 0
            kare += v.to_bytes(2, "little", signed=True)
    with wave.open(str(yol), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(bytes(kare))


def _sentetik(tmp, cumleler, duraklar, hiz=25.0):
    """Cümle süresi = ağırlık/hız; doğru kelime zamanlarıyla birlikte döner."""
    parcalar, dogru, t = [(0.2, False)], [], 0.2
    for (spk, metin), dur in zip(cumleler, duraklar):
        toks = metin.split()
        ws = [altyazi.okunus_agirligi(x) for x in toks]
        sure = sum(ws) / hiz
        c = t
        for x, w in zip(toks, ws):
            dogru.append((x, c, c + sure * w / sum(ws)))
            c += sure * w / sum(ws)
        parcalar += [(sure, True), (dur, False)]
        t += sure + dur
    yol = Path(tmp) / "s.wav"
    _wav(yol, parcalar)
    return str(yol), dogru, [{"speaker": s, "text": m} for s, m in cumleler]


def _hatalar(sonuc, dogru):
    return ([abs(k["bas"] - b) for k, (_, b, _) in zip(sonuc, dogru)]
            + [abs(k["bit"] - e) for k, (_, _, e) in zip(sonuc, dogru)])


CUMLELER = [
    ("female", "Bu fiyat gerçekten normal mi acaba?"),
    ("male", "Fiyat gerçek ama Türkiye fiyatı değil."),
    ("female", "Peki neden bu kadar ucuz, kimse açıklamıyor."),
    ("male", "Çünkü 1.325.000 TL ile başlıyor ve donanım çok geniş."),
]


class SayiOkumaTests(unittest.TestCase):
    def test_sayi_oku(self):
        self.assertEqual("yüzyirmibeş", altyazi.sayi_oku(125))
        self.assertEqual("birmilyonüçyüzyirmibeşbin", altyazi.sayi_oku(1325000))
        self.assertEqual("bin", altyazi.sayi_oku(1000))

    def test_rakamli_token_agir_sayilir(self):
        self.assertGreater(altyazi.okunus_agirligi("1.325.000"), 3 * altyazi.okunus_agirligi("fiyat"))
        self.assertGreater(altyazi.okunus_agirligi("%80"), altyazi.okunus_agirligi("80"))


class ZamanlamaTests(unittest.TestCase):
    def test_kelime_zamanlari_dogru_ve_kelime_kaybi_yok(self):
        with tempfile.TemporaryDirectory() as d:
            yol, dogru, segs = _sentetik(d, CUMLELER, [0.4, 0.5, 0.3, 0.0])
            sonuc = altyazi.kelime_zamanlari(segs, yol)
        self.assertIsNotNone(sonuc)
        self.assertEqual([x for x, _, _ in dogru], [k["t"] for k in sonuc])
        hatalar = _hatalar(sonuc, dogru)
        self.assertLess(sum(hatalar) / len(hatalar), 0.08)
        self.assertLess(max(hatalar), 0.25)
        self.assertEqual(sorted(k["bas"] for k in sonuc), [k["bas"] for k in sonuc])

    def test_metin_ses_uyusmuyorsa_altyazi_uretilmez(self):
        with tempfile.TemporaryDirectory() as d:
            yol, _, segs = _sentetik(d, CUMLELER, [0.4, 0.5, 0.3, 0.0])
            # Ses 4 cümlelik; metin çok daha uzun/farklı yapıda → hız/çapa kapısı.
            uzun = [{"speaker": "female", "text": " ".join(["kelime"] * 400)}]
            self.assertIsNone(altyazi.kelime_zamanlari(uzun, yol))

    def test_sessiz_ses_none(self):
        with tempfile.TemporaryDirectory() as d:
            yol = Path(d) / "s.wav"
            _wav(yol, [(3.0, False)])
            self.assertIsNone(altyazi.kelime_zamanlari([{"speaker": "female", "text": "bir iki üç dört"}], str(yol)))

    def test_cumle_sinirlari_duraklarla_dogrulanamazsa_none(self):
        with tempfile.TemporaryDirectory() as d:
            # Cümleler arası durak yok: çapa oranı kapısı tahmini zamanlamayı reddeder.
            yol, _, segs = _sentetik(d, CUMLELER, [0.0, 0.0, 0.0, 0.0])
            self.assertIsNone(altyazi.kelime_zamanlari(segs, yol))

    # --- F1: kısa duraklı hızlı ses (regresyon) ----------------------------
    def test_hizli_kisa_durakli_ses_altyazi_uretir(self):
        """Duraklar 0.14s < varsayılan eşik 0.18s: ikinci eşik (0.12s) devreye
        girer, altyazı üretilir ve zamanlama tamdır (ölçülen 0ms; sınır 50ms)."""
        with tempfile.TemporaryDirectory() as d:
            yol, dogru, segs = _sentetik(d, CUMLELER, [0.14, 0.14, 0.14, 0.0])
            sonuc = altyazi.kelime_zamanlari(segs, yol)
        self.assertIsNotNone(sonuc, "kısa duraklı hızlı ses altyazı üretmeli (F1)")
        hatalar = _hatalar(sonuc, dogru)
        self.assertLess(sum(hatalar) / len(hatalar), 0.05)
        self.assertLess(max(hatalar), 0.10)

    def test_karisik_durak_esigi_altyazi_uretir(self):
        """Karışık duraklar (0.13-0.25s): hem varsayılan hem esnek eşik çalışır."""
        with tempfile.TemporaryDirectory() as d:
            yol, dogru, segs = _sentetik(d, CUMLELER, [0.15, 0.25, 0.13, 0.0])
            sonuc = altyazi.kelime_zamanlari(segs, yol)
        self.assertIsNotNone(sonuc)
        hatalar = _hatalar(sonuc, dogru)
        self.assertLess(sum(hatalar) / len(hatalar), 0.05)
        self.assertLess(max(hatalar), 0.10)

    # --- Bulgu #1: 0/1 sınırda doğrulanmamış zamanlama kabul edilmez ------
    def test_tek_sinir_durakla_dogrulanirsa_kabul(self):
        """Tek cümle sınırı + ölçülür durak: 1/1 çapa → zamanlama doğrulanır."""
        with tempfile.TemporaryDirectory() as d:
            yol, dogru, segs = _sentetik(d, CUMLELER[:2], [0.4, 0.0])
            sonuc = altyazi.kelime_zamanlari(segs, yol)
        self.assertIsNotNone(sonuc)
        hatalar = _hatalar(sonuc, dogru)
        self.assertLess(sum(hatalar) / len(hatalar), 0.05)

    def test_tek_sinir_dogrulanamazsa_none(self):
        """Tek sınır var ama sesle doğrulanamıyor (durak yok) → RED (bulgu #1):
        PR bu durumda doğrulanmamış zamanlamayı kabul ediyordu."""
        with tempfile.TemporaryDirectory() as d:
            yol, _, segs = _sentetik(d, CUMLELER[:2], [0.0, 0.0])
            self.assertIsNone(altyazi.kelime_zamanlari(segs, yol))

    def test_sifir_sinirda_altyazi_uretilmez(self):
        """Tek cümle (0 sınır): doğrulanabilir çapa yok → RED (bulgu #1)."""
        with tempfile.TemporaryDirectory() as d:
            yol, _, segs = _sentetik(d, CUMLELER[:1], [0.0])
            self.assertIsNone(altyazi.kelime_zamanlari(segs, yol))


class TepeVeTekGecisTests(unittest.TestCase):
    """654e23e regresyonu: tepe ölçümü (dBFS), tek FFmpeg geçişi, fallback."""

    def test_wav_tepe_db_sessiz_ve_genliklerde_dogrudur(self):
        with tempfile.TemporaryDirectory() as d:
            sessiz = Path(d) / "sessiz.wav"
            _wav(sessiz, [(0.3, False)])
            self.assertAlmostEqual(altyazi._wav_tepe_db(str(sessiz)), -91.0, places=2,
                                   msg="dijital sessizlik volumedetect tabanıyla aynı")
            for tepe in (32767, 16384, 4096, 1000):
                yol = Path(d) / f"g{tepe}.wav"
                kare = bytearray()
                for i in range(200):
                    kare += (tepe if i % 2 == 0 else -tepe).to_bytes(2, "little", signed=True)
                with wave.open(str(yol), "wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
                    w.writeframes(bytes(kare))
                beklenen = 20.0 * math.log10(tepe / 32768.0)
                self.assertAlmostEqual(altyazi._wav_tepe_db(str(yol)), beklenen,
                                       places=6, msg=f"PCM16 tepe={tepe}")
            # S16 dışı biçim ölçülemez → None (volumedetect fallback tetiklenir).
            yari = Path(d) / "yari.wav"
            with wave.open(str(yari), "wb") as w:
                w.setnchannels(1); w.setsampwidth(1); w.setframerate(RATE)
                w.writeframes(bytes(100))
            self.assertIsNone(altyazi._wav_tepe_db(str(yari)))

    def test_konusma_araliklari_normal_wavda_tek_gecis_yapar(self):
        with tempfile.TemporaryDirectory() as d:
            yol = Path(d) / "n.wav"
            _wav(yol, [(1.0, True), (0.4, False), (1.0, True)])
            cagirilan = []
            orijinal = altyazi._ffmpeg_stderr

            def kayit(args, *a, **k):
                cagirilan.append(" ".join(str(x) for x in args))
                return orijinal(args, *a, **k)

            with patch.object(altyazi, "_ffmpeg_stderr", side_effect=kayit):
                kon, ses = altyazi.konusma_araliklari(str(yol), 2.4)
            self.assertTrue(kon, "konuşma aralıkları ölçülmeli")
            self.assertTrue(ses, "0.4s durak sessizlik olarak bulunmalı")
            self.assertEqual(1, len(cagirilan),
                             f"tek FFmpeg analiz süreci beklenir: {cagirilan}")
            self.assertIn("silencedetect", cagirilan[0])
            self.assertFalse(any("volumedetect" in c for c in cagirilan),
                             "PCM16 WAV'da volumedetect çağrılmamalı")

    def test_wav_okunamazsa_volumedetect_fallback_korunur(self):
        with tempfile.TemporaryDirectory() as d:
            bozuk = Path(d) / "bozuk.wav"
            bozuk.write_bytes(b"bu bir ses dosyasi degil")
            self.assertIsNone(altyazi._wav_tepe_db(str(bozuk)))
            # Eski davranış: volumedetect tepe -12.0 dB → eşik = -46.0 dB.
            ciktilar = {"volumedetect": "max_volume: -12.0 dB\n",
                        "silencedetect": "silence_start: 0.05\nsilence_end: 0.5\n"}
            cagirilan = []

            def kayit(args, *a, **k):
                metin = " ".join(str(x) for x in args)
                cagirilan.append(metin)
                for ad, cikti in ciktilar.items():
                    if ad in metin:
                        return cikti
                return ""

            with patch.object(altyazi, "_ffmpeg_stderr", side_effect=kayit):
                kon, ses = altyazi.konusma_araliklari(str(bozuk), 2.0)
            self.assertEqual(2, len(cagirilan), f"volumedetect+silencedetect: {cagirilan}")
            self.assertIn("volumedetect", cagirilan[0])
            self.assertIn("silencedetect", cagirilan[1])
            self.assertIn("noise=-46.0dB", cagirilan[1],
                          "eski eşik formülü korunmalı: max(-55, min(-30, tepe-34))")
            self.assertEqual([(0.05, 0.5)], ses)
            self.assertTrue(kon)


class BolmeVeAssTests(unittest.TestCase):
    def _kelimeler(self):
        with tempfile.TemporaryDirectory() as d:
            yol, _, segs = _sentetik(d, CUMLELER, [0.4, 0.5, 0.3, 0.0])
            return altyazi.kelime_zamanlari(segs, yol)

    def test_bloklar_okunur_ve_tum_kelimeler_korunur(self):
        kel = self._kelimeler()
        olaylar = altyazi.altyazi_olaylari(kel, 1080, 1920, kel[-1]["bit"])
        metin = " ".join(" ".join(o["satirlar"]) for o in olaylar).split()
        self.assertEqual([k["t"].rstrip(",;:") for k in kel], [m.rstrip(",;:") for m in metin])  # kelime kaybı/sıra bozulması yok
        self.assertEqual(len(metin), len(kel))
        for o in olaylar:
            self.assertLessEqual(len(o["satirlar"]), altyazi.MAKS_SATIR)
            self.assertLessEqual(len(o["satirlar"][0].split()) + (len(o["satirlar"][1].split()) if len(o["satirlar"]) > 1 else 0), altyazi.MAKS_KELIME)
        for a, b in zip(olaylar, olaylar[1:]):
            self.assertLessEqual(a["bit"], b["bas"] + 1e-6)
            self.assertGreater(a["bit"], a["bas"])

    def test_konusmaci_degisince_blok_ayrilir(self):
        kel = self._kelimeler()
        for o in altyazi.altyazi_olaylari(kel, 1080, 1920):
            self.assertIn(o["konusmaci"], ("female", "male"))

    # --- Bulgu #2: çakışma özelliği testi (fuzz) ---------------------------
    def test_olaylar_asla_cakismaz(self):
        """Rastgele kelime zamanlarında bile bloklar çakışmaz, bit > bas (bulgu #2).
        MIN_SURE uzatması çakışma önlemeden önce gelebilir; bu bilinçli kabuldür
        (kısa blok > çakışan iki satır)."""
        r = random.Random(20261209)
        words = ["evet", "tamam", "bu", "fiyat", "gerçekten", "çok", "pahalı",
                 "değil.", "peki", "neden?", "işte", "araç", "model", "2024", "TL"]
        for _ in range(400):
            m = r.randint(2, 8)
            kel = []
            cur = round(r.uniform(0, 1.5), 2)
            spk = r.choice(["female", "male"])
            for i in range(m):
                if r.random() < 0.25:
                    spk = r.choice(["female", "male"])
                dur = round(r.uniform(0.03, 0.5), 2)
                w = r.choice(words)
                if i == m - 1 and r.random() < 0.5:
                    w = w if w.endswith((".", "?", "!")) else w + "."
                kel.append({"t": w, "k": spk, "bas": cur, "bit": round(cur + dur, 2)})
                cur = round(cur + dur + r.choice([0, 0, 0.01, 0.02, 0.05, 0.1, 0.2, 0.4]), 2)
            ol = altyazi.altyazi_olaylari(kel, 1080, 1920, cur + 0.5)
            for a, b in zip(ol, ol[1:]):
                self.assertLessEqual(a["bit"], b["bas"] + 1e-6,
                                     f"çakışan bloklar: girdi={kel} çıktı={ol}")
            for o in ol:
                self.assertGreater(o["bit"], o["bas"],
                                   f"geçersiz aralık: girdi={kel} çıktı={ol}")

    def test_ass_duo_renkleri_guvenli_alan_ve_turkce(self):
        kel = self._kelimeler()
        olaylar = altyazi.altyazi_olaylari(kel, 1080, 1920)
        ass = altyazi.ass_olustur(olaylar, 1080, 1920, duo=True)
        self.assertIn("PlayResX: 1080", ass)
        self.assertIn(altyazi.RENKLER["female"], ass)
        self.assertIn(altyazi.RENKLER["male"], ass)
        self.assertIn("Türkiye", ass)
        solo = altyazi.ass_olustur(olaylar, 1080, 1920, duo=False)
        self.assertNotIn("Dialogue: 1,0:00:00.20,0:00:01.00,female", solo)
        self.assertTrue(all(",solo,," in s or ",plaka,," in s for s in solo.splitlines() if s.startswith("Dialogue")))

    def test_filtre_kacisi(self):
        f = altyazi.altyazi_filtresi({"ass_yolu": "/tmp/a b/x:y.ass", "fontsdir": "/f"})
        self.assertIn(r"x\:y.ass", f)
        self.assertTrue(f.startswith("subtitles=filename='"))


@unittest.skipUnless(altyazi.altyazi_destekleniyor_mu(), "libass yok")
class RenderTests(unittest.TestCase):
    """Tek fikstürde tüm render yolları: kapaksız (DUO), altyazısız, kapaklı,
    dikey kompozisyon ve SOLO.

    Bulgu #6: parlak piksel tek başına yetmez — altyazı BLOK PENCERESİ içinde
    görünür, son bloktan sonra kaybolur, DUO'da konuşmacı rengi doğru anda
    doğru renkte olur.
    """
    # Ölçülmüş kalibrasyon (360x640): pencere içi L≈201-214, dışı L=44;
    # dişi anında pembe piksel 574, erkek anında sarı 545, tersi ≤13.
    ESİK_IC = 150
    ESİK_DIS = 100
    ESİK_RENK = 100
    ESİK_TERS_RENK = 50
    PEMBE = (255, 179, 207)    # RENKLER["female"] &H00CFB3FF
    SARI = (142, 216, 255)     # RENKLER["male"]   &H00FFD88E

    @classmethod
    def setUpClass(cls):
        from PIL import Image

        from core.dikey import dikey_filtresi
        from core.kapak_render import kapak_olustur

        cls._Image = Image
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls.d = d
        yol, _, segs = _sentetik(d, CUMLELER, [0.4, 0.5, 0.3, 0.0])
        sure = float(media._ffprobe_bilgi_al(yol)["duration"])
        subprocess.run([str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i",
                        f"color=c=0x203040:s=360x640:r=15:d={sure + 2}",
                        "-pix_fmt", "yuv420p", str(d / "v.mp4")], capture_output=True, timeout=60, check=False)
        logs = []
        cls.logs = logs

        # Zamanlama/olaylar: üretimle aynı fonksiyonlar (pencereler için).
        kel = altyazi.kelime_zamanlari(segs, yol)
        if not kel:
            raise AssertionError("zamanlama üretilemedi")
        cls.olaylar = altyazi.altyazi_olaylari(kel, 360, 640, sure)
        if not cls.olaylar:
            raise AssertionError("olay üretilemedi")

        for k in ("a1", "a3", "a4"):
            (d / k).mkdir(exist_ok=True)
        # o1: DUO altyazılı, kapaksız (düz yol).
        alt = altyazi.altyazi_hazirla(segs, yol, 360, 640, logs.append, d / "a1", duo=True)
        if alt is None:
            raise AssertionError("altyazi_hazirla None döndü")
        filtre = altyazi.altyazi_filtresi(alt)
        if not media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o1.mp4"), logs.append, altyazi_filtre=filtre):
            raise AssertionError("o1 (DUO altyazılı) render başarısız")
        # o0: altyazısız (altyazı kapalı senaryosu).
        if not media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o0.mp4"), logs.append):
            raise AssertionError("o0 (altyazısız) render başarısız")
        # o2: kapaklı + altyazılı.
        kare = d / "k.jpg"
        Image.new("RGB", (360, 640), (30, 40, 60)).save(kare)
        b = kapak_olustur(kare, "Test Başlık", "Alt başlık deneme metni", "", d / "kapak.jpg", d / "katman.png")
        kapak = {"kapak_jpg": str(d / "kapak.jpg"), "katman_png": str(d / "katman.png"),
                 "genislik": b["genislik"], "yukseklik": b["yukseklik"]}
        if not media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o2.mp4"), logs.append,
                                              kapak=kapak, altyazi_filtre=filtre):
            raise AssertionError("o2 (kapaklı altyazılı) render başarısız")
        # o3: dikey kompozisyon (1080x1920) + altyazı — üretim dikey yolu.
        alt_d = altyazi.altyazi_hazirla(segs, yol, 1080, 1920, logs.append, d / "a3", duo=True)
        if alt_d is None:
            raise AssertionError("dikey ASS üretilemedi")
        if not media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o3.mp4"), logs.append,
                                              dikey_filtre=dikey_filtresi(), altyazi_filtre=altyazi.altyazi_filtresi(alt_d)):
            raise AssertionError("o3 (dikey altyazılı) render başarısız")
        # o4: SOLO altyazılı, kapaksız.
        alt_s = altyazi.altyazi_hazirla(segs, yol, 360, 640, logs.append, d / "a4", duo=False)
        if alt_s is None:
            raise AssertionError("SOLO ASS üretilemedi")
        if not media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o4.mp4"), logs.append,
                                              altyazi_filtre=altyazi.altyazi_filtresi(alt_s)):
            raise AssertionError("o4 (SOLO altyazılı) render başarısız")

        cls.cikti_sure = float(media._ffprobe_bilgi_al(str(d / "o1.mp4"))["duration"])

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    # --- yardımcılar -------------------------------------------------------
    def _kare(self, video, t):
        f = self.d / f"fr_{Path(video).stem}_{round(t * 100):04d}.png"
        subprocess.run([str(media.FFMPEG_BIN), "-y", "-ss", str(t), "-i", str(video),
                        "-frames:v", "1", str(f)], capture_output=True, timeout=60, check=False)
        if not f.exists():
            self.fail(f"kare alınamadı: video={video} t={t}")
        return f

    def _bolge(self, im):
        w, h = im.size
        return (0, int(0.55 * h), w, int(0.80 * h))

    def _parlak(self, video, t):
        with self._Image.open(self._kare(video, t)) as im:
            return im.convert("L").crop(self._bolge(im)).getextrema()[1]

    def _renk_say(self, video, t, hedef, tol=70):
        with self._Image.open(self._kare(video, t)) as im:
            rgb = im.convert("RGB").crop(self._bolge(im)).tobytes()
        return sum(1 for i in range(0, len(rgb), 3)
                   if abs(rgb[i] - hedef[0]) <= tol
                   and abs(rgb[i + 1] - hedef[1]) <= tol
                   and abs(rgb[i + 2] - hedef[2]) <= tol)

    def _orta(self, o):
        return (o["bas"] + o["bit"]) / 2

    def _t_dis(self):
        son = self.olaylar[-1]
        t = min(son["bit"] + 0.4, self.cikti_sure - 0.1)
        self.assertGreater(t, son["bit"], "son bloktan sonraki örnek an hesaplanamadı")
        return t

    # --- testler -----------------------------------------------------------
    def test_pencere_icinde_gorunur_sonunda_gizlenir(self):
        """Bulgu #6: altyazı blok penceresi içinde görünür, bittikten sonra
        kaybolur; altyazısız render'da hiç görünmez."""
        ilk, son = self.olaylar[0], self.olaylar[-1]
        self.assertGreater(self._parlak(str(self.d / "o1.mp4"), self._orta(ilk)), self.ESİK_IC)
        self.assertGreater(self._parlak(str(self.d / "o1.mp4"), self._orta(son)), self.ESİK_IC)
        self.assertLess(self._parlak(str(self.d / "o1.mp4"), self._t_dis()), self.ESİK_DIS)
        self.assertLess(self._parlak(str(self.d / "o0.mp4"), self._orta(ilk)), self.ESİK_DIS)

    def test_duo_konusmaci_renkleri_karede_dogrulanir(self):
        """Bulgu #6: dişi blokta pembe, erkek blokta sarı metin; tersi yok."""
        disi = next(o for o in self.olaylar if o["konusmaci"] == "female")
        erkek = next(o for o in self.olaylar if o["konusmaci"] == "male")
        o1 = str(self.d / "o1.mp4")
        self.assertGreater(self._renk_say(o1, self._orta(disi), self.PEMBE), self.ESİK_RENK)
        self.assertGreater(self._renk_say(o1, self._orta(erkek), self.SARI), self.ESİK_RENK)
        self.assertLess(self._renk_say(o1, self._orta(disi), self.SARI), self.ESİK_TERS_RENK)
        self.assertLess(self._renk_say(o1, self._orta(erkek), self.PEMBE), self.ESİK_TERS_RENK)

    def test_kapakli_render_altyazi_ile(self):
        o2 = str(self.d / "o2.mp4")
        self.assertGreater(self._parlak(o2, self._orta(self.olaylar[0])), self.ESİK_IC)
        self.assertLess(self._parlak(o2, self._t_dis()), self.ESİK_DIS)

    def test_dikey_kompozisyon_render_altyazi_ile(self):
        """Üretim dikey yolu: blurlu arka plan üzerinde de altyazı görünür/gizlenir."""
        o3 = str(self.d / "o3.mp4")
        disi = next(o for o in self.olaylar if o["konusmaci"] == "female")
        self.assertGreater(self._parlak(o3, self._orta(disi)), self.ESİK_IC)
        self.assertLess(self._parlak(o3, self._t_dis()), self.ESİK_DIS)
        # Dikey yolda DUO rengi de korunur.
        self.assertGreater(self._renk_say(o3, self._orta(disi), self.PEMBE), self.ESİK_RENK)

    def test_solo_render_altyazi_ile(self):
        """SOLO modda altyazı üretilir ve görünür (tek renk metin)."""
        o4 = str(self.d / "o4.mp4")
        self.assertGreater(self._parlak(o4, self._orta(self.olaylar[0])), self.ESİK_IC)
        self.assertLess(self._parlak(o4, self._t_dis()), self.ESİK_DIS)


if __name__ == "__main__":
    unittest.main()
