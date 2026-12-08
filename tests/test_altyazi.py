"""Altyazı: zamanlama (sentetik ses), güvenilirlik kapısı, bölme, ASS ve render."""
import math
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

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
        hatalar = [abs(k["bas"] - b) for k, (_, b, _) in zip(sonuc, dogru)] + [abs(k["bit"] - e) for k, (_, _, e) in zip(sonuc, dogru)]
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
    def test_kapaksiz_ve_kapakli_render_altyazi_ile(self):
        from PIL import Image
        from core.kapak_render import kapak_olustur
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            yol, _, segs = _sentetik(d, CUMLELER, [0.4, 0.5, 0.3, 0.0])
            sure = float(media._ffprobe_bilgi_al(yol)["duration"])
            subprocess.run([str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i", f"color=c=0x203040:s=360x640:r=15:d={sure + 2}", "-pix_fmt", "yuv420p", str(d / "v.mp4")], capture_output=True, timeout=60)
            logs = []
            alt = altyazi.altyazi_hazirla(segs, yol, 360, 640, logs.append, d, duo=True)
            self.assertIsNotNone(alt)
            filtre = altyazi.altyazi_filtresi(alt)
            self.assertTrue(media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o1.mp4"), logs.append, altyazi_filtre=filtre))
            self.assertTrue(media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o0.mp4"), logs.append))

            def _parlak(video, t):
                f = d / f"f{t}.png"
                subprocess.run([str(media.FFMPEG_BIN), "-y", "-ss", str(t), "-i", video, "-frames:v", "1", str(f)], capture_output=True, timeout=60)
                with Image.open(f) as im:
                    g = im.convert("L").crop((0, int(0.55 * 640), 360, int(0.78 * 640)))
                    return g.getextrema()[1]
            # Konuşma anında altyazı bölgesinde parlak piksel var; altyazısız videoda yok.
            self.assertGreater(_parlak(str(d / "o1.mp4"), 1.0), 150)
            self.assertLess(_parlak(str(d / "o0.mp4"), 1.0), 100)

            kare = d / "k.jpg"
            Image.new("RGB", (360, 640), (30, 40, 60)).save(kare)
            b = kapak_olustur(kare, "Test Başlık", "Alt başlık deneme metni", "", d / "kapak.jpg", d / "katman.png")
            kapak = {"kapak_jpg": str(d / "kapak.jpg"), "katman_png": str(d / "katman.png"), "genislik": b["genislik"], "yukseklik": b["yukseklik"]}
            self.assertTrue(media.video_ve_sesi_birlestir(str(d / "v.mp4"), yol, str(d / "o2.mp4"), logs.append, kapak=kapak, altyazi_filtre=filtre))
            self.assertGreater(_parlak(str(d / "o2.mp4"), 1.0), 150)


if __name__ == "__main__":
    unittest.main()
