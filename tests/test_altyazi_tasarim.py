"""Altyazı tasarımı + kapak süresi + kapak Türkçe karakter regresyonları.

* Kapak başlığı ekrandayken altyazı gösterilmez (kapak_yazi_bitis_saniyesi).
* Plaka satırı sarar: satır başına genişlik, yapışık satırlar, çakışan alfa yok.
* Metin libass winAscent ölçüsüyle plakanın içine oturur (render ile ölçülür).
* Konum Reels/Shorts alt barının üstünde, eskisinden aşağıda.
* Kapak başlığında ASCII'ye inmiş Türkçe kelimeler düzeltilir.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import altyazi, media
from core.cover_titles import alt_baslik_duzenle, turkce_karakter_duzelt, ust_baslik_duzenle, vurgu_coz


def _olay(bas, bit, *satir, k="female"):
    return {"bas": bas, "bit": bit, "satirlar": list(satir), "konusmaci": k}


class KapakSuresiTests(unittest.TestCase):
    def test_bitis_saniyesi_kapak_sabitlerinden_turer(self):
        beklenen = media.KAPAK_DONUK_SANIYE + media.KAPAK_YAZI_SANIYE + media.KAPAK_YAZI_SOLMA_SANIYE
        self.assertAlmostEqual(beklenen, media.kapak_yazi_bitis_saniyesi())

    def test_kapak_suresindeki_bloklar_atilir_kesisen_kaydirilir(self):
        ol = [_olay(0.2, 1.5, "a"), _olay(3.0, 4.5, "b"), _olay(3.5, 3.8, "c"), _olay(5.0, 6.0, "d")]
        yeni = altyazi.kapak_sonrasina_kaydir(ol, 3.7)
        self.assertEqual(["b", "d"], [o["satirlar"][0] for o in yeni])
        self.assertEqual(3.7, yeni[0]["bas"])
        self.assertEqual(5.0, yeni[1]["bas"])
        self.assertEqual(3.0, ol[1]["bas"], "girdi değişmemeli")

    def test_kapaksizda_hicbir_sey_degismez(self):
        ol = [_olay(0.2, 1.5, "a")]
        self.assertEqual(ol, altyazi.kapak_sonrasina_kaydir(ol, 0.0))


class PlakaGeometriTests(unittest.TestCase):
    def test_farkli_genislikte_iki_satir_basamakli_tek_sekil(self):
        n = altyazi.plaka_cokgeni(540, 100, 50, [400, 200], 30)
        self.assertEqual(8, len(n))
        xs = sorted({round(x) for x, _ in n})
        self.assertEqual([340, 440, 640, 740], xs)
        self.assertEqual({100, 150, 200}, {round(y) for _, y in n})

    def test_yakin_genislik_tek_dikdortgen(self):
        n = altyazi.plaka_cokgeni(540, 100, 50, [400, 390], 30)
        self.assertEqual(4, len(n))

    def test_tek_satir_dikdortgen(self):
        self.assertEqual(4, len(altyazi.plaka_cokgeni(540, 100, 50, [300], 30)))

    def test_ass_tek_plaka_ve_satir_basina_metin(self):
        ass = altyazi.ass_olustur([_olay(0, 1, "Çevreyi okuma hızı", "sayesinde park", k="male")], 1080, 1920, duo=True)
        diyalog = [s for s in ass.splitlines() if s.startswith("Dialogue")]
        self.assertEqual(1, sum(",plaka,," in s for s in diyalog), "iki satır tek zemin şekli")
        self.assertEqual(2, sum(",male,," in s for s in diyalog), "her satır ayrı konumlanır")
        self.assertNotIn("\\N", ass)

    def test_konum_alt_bar_ustunde_ve_eskisinden_asagida(self):
        self.assertLess(altyazi.ALT_BOSLUK, 540)
        self.assertGreaterEqual(altyazi.ALT_BOSLUK, 420)


@unittest.skipUnless(altyazi.altyazi_destekleniyor_mu(), "libass yok")
class RenderOlcumTests(unittest.TestCase):
    """Metnin parlak pikselleri plakanın koyu zemininin içinde kalmalı."""

    def _render(self, satirlar):
        d = tempfile.mkdtemp()
        ass = Path(d) / "t.ass"
        ass.write_text(altyazi.ass_olustur([_olay(0, 2, *satirlar)], 1080, 1920), encoding="utf-8")
        png = Path(d) / "f.png"
        f = altyazi.altyazi_filtresi({"ass_yolu": str(ass), "fontsdir": str(altyazi.FONT_KLASORU)})
        subprocess.run([str(media.FFMPEG_BIN), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=0x8080e0:s=1080x1920:d=2", "-vf", f, "-ss", "1", "-frames:v", "1", str(png)],
                       check=True, timeout=60)
        from PIL import Image
        return Image.open(png).convert("RGB")

    def _kutular(self, im):
        w, h = im.size
        px = im.load()
        koyu, acik = [], []
        for y in range(int(h * 0.6), int(h * 0.85)):
            for x in range(0, w, 2):
                r, g, b = px[x, y]
                if r < 90 and g < 90 and b < 120:
                    koyu.append((x, y))
                elif r > 235 and g > 235 and b > 235:
                    acik.append((x, y))
        kutu = lambda n: (min(p[0] for p in n), min(p[1] for p in n), max(p[0] for p in n), max(p[1] for p in n))
        return kutu(koyu), kutu(acik)

    def test_metin_zeminin_icinde_ve_sik(self):
        zemin, metin = self._kutular(self._render(["Çevreyi okuma hızı", "sayesinde park"]))
        self.assertGreaterEqual(metin[0], zemin[0]); self.assertLessEqual(metin[2], zemin[2])
        self.assertGreaterEqual(metin[1], zemin[1] - 2); self.assertLessEqual(metin[3], zemin[3] + 2)
        # Zemin metni sıkı sarar: dikeyde metin yüksekliğinin en fazla %45'i kadar pay.
        self.assertLess((zemin[3] - zemin[1]) - (metin[3] - metin[1]), 0.45 * (metin[3] - metin[1]))
        # Blok alt kenarı Reels/Shorts alt barının üstünde.
        self.assertLessEqual(zemin[3], 1920 - 420)


class KapakTurkceKarakterTests(unittest.TestCase):
    def test_ascii_yazim_duzeltilir(self):
        self.assertEqual("Tesla Model 3 diğer aracın niyetini okuyor",
                         alt_baslik_duzenle("Tesla Model 3 diger aracin niyetini okuyor"))
        self.assertEqual("ARAÇ FİYATI", ust_baslik_duzenle("ARAC FIYATI"))

    def test_dogru_yazim_ve_bilinmeyen_kelime_korunur(self):
        self.assertEqual("DİĞER ARAÇ", ust_baslik_duzenle("DİĞER ARAÇ"))
        self.assertEqual("Tesla Model 3", turkce_karakter_duzelt("Tesla Model 3"))
        self.assertEqual("sok", turkce_karakter_duzelt("sok"), "belirsiz kelimeye dokunulmaz")

    def test_vurgu_duzeltilmis_alt_ile_eslesir(self):
        alt = alt_baslik_duzenle("Tesla diger aracin niyetini okuyor")
        self.assertEqual("diğer aracın", vurgu_coz(alt, "diger aracin"))


if __name__ == "__main__":
    unittest.main()
