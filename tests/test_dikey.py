"""Dikey kompozisyon ve Gemini analiz kopyası testleri.

Kabul kriteri: analiz kopyası küçültülebilir, ama ORIJINAL dosya hiçbir zaman
değişmez ve render/kapak orijinali kullanır (bkz. tests/test_dikey_pipeline.py).
"""
import glob
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import dikey, media


def _ffmpeg_var():
    return bool(media.FFMPEG_BIN) and Path(str(media.FFMPEG_BIN)).exists()


def _uret(yol, boyut, sure=3, rate=15, ses=False):
    """Test videosu üretir; ffmpeg başarısız olursa test SESSİZCE geçmesin."""
    komut = [str(media.FFMPEG_BIN), "-y", "-f", "lavfi",
             "-i", f"testsrc2=duration={sure}:size={boyut}:rate={rate}"]
    if ses:
        komut += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={sure}", "-c:a", "aac", "-shortest"]
    komut += ["-pix_fmt", "yuv420p", str(yol)]
    r = subprocess.run(komut, capture_output=True, timeout=120)
    assert r.returncode == 0, (r.stderr or b"")[-400:]
    assert Path(yol).exists() and Path(yol).stat().st_size > 1000, f"test videosu üretilemedi: {yol}"


def _imza(yol):
    """(sha256, boyut, mtime_ns): orijinal dosyanın değişmediğini kanıtlar."""
    veri = Path(yol).read_bytes()
    return hashlib.sha256(veri).hexdigest(), len(veri), Path(yol).stat().st_mtime_ns


def _gecici_kaliplar(onek):
    return set(glob.glob(os.path.join(tempfile.gettempdir(), f"{onek}_*")))


class _Log:
    def __init__(self):
        self.mesajlar = []

    def __call__(self, m):
        self.mesajlar.append(str(m))

    def metin(self):
        return "\n".join(self.mesajlar)


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class AnalizKopyasiTests(unittest.TestCase):
    def setUp(self):
        self.log = _Log()

    def test_yatay_videoda_dikey_analiz_kopyasi_ve_orijinal_degismez(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "1280x720", 3, 15, ses=True)
            once = _imza(v)
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log)
            try:
                self.assertTrue(bilgi["dikey"], "yatay video 9:16 kompozisyon istemeli")
                self.assertTrue(bilgi["gerekli"])
                self.assertIsNotNone(yol)
                self.assertEqual((1080, 1920), dikey.gorunen_boyut(yol))
                # Ses analiz için korunur (Gemini sesli ipuçlarını da görsün).
                self.assertGreater(media._ffprobe_bilgi_al(yol)["audio_sample_rate"], 0)
                self.assertLessEqual(bilgi["mb"], dikey.ANALIZ_MAKS_MB)
                # Orijinal bit bazında değişmedi ve kopya ondan ayrı bir dosya.
                self.assertEqual(once, _imza(v))
                self.assertNotEqual(os.path.abspath(yol), os.path.abspath(str(v)))
            finally:
                if yol:
                    os.remove(yol)

    def test_dikey_video_sinir_icindeyse_kopya_uretilmez(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "dikey.mp4"
            _uret(v, "360x640", 3, 15)
            once = _imza(v)
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log)
            self.assertIsNone(yol, "dikey ve küçük video için kopya üretilmemeli")
            self.assertFalse(bilgi["dikey"])
            self.assertFalse(bilgi["gerekli"])
            self.assertEqual("gerek yok", bilgi["neden"])
            self.assertEqual(once, _imza(v))

    def test_boyut_siniri_asilirsa_kademeli_kucultme(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "1280x720", 3, 15)
            baslangic = _gecici_kaliplar("analiz")
            # İlk tahmin bilerek şişirilir: gerçek boyut ölçümü kademeyi tetiklemeli.
            with patch.object(dikey, "_video_kbps", return_value=8000):
                yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log, maks_mb=0.3)
            try:
                self.assertGreaterEqual(bilgi["deneme"], 2, "sınır aşıldığında yeniden denenmeli")
                self.assertLessEqual(bilgi["mb"], 0.3)
                self.assertFalse(bilgi["asildi"])
                self.assertIn("daha küçük kademe", self.log.metin())
            finally:
                if yol:
                    os.remove(yol)
            # Ara kademelerin dosyaları temizlenmeli (yalnızca sonuç kalır).
            self.assertEqual(baslangic, _gecici_kaliplar("analiz"))

    def test_kucuk_asimda_once_bitrate_dusurulur_cozunurluk_korunur(self):
        """Sınırı aşan kopyada önce bitrate düşer; genişlik ancak tabanda küçülür."""
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "1280x720", 1, 15)
            cagrilar = []

            def sahte_kodla(giris, cikti, zaten_dikey, genislik, kbps, hdr, ses_kopyala, zaman_asimi):
                cagrilar.append((genislik, kbps))
                Path(cikti).write_bytes(b"0" * (3 * 1024 * 1024))  # her denemede 3 MB
                return True

            with patch.object(dikey, "_kopya_kodla", side_effect=sahte_kodla), \
                 patch.object(dikey, "_video_kbps", return_value=6000), \
                 patch.object(dikey, "gecici_dosya_yolu",
                              side_effect=lambda ad, uzanti: os.path.join(d, f"{ad}_{len(cagrilar)}.{uzanti}")):
                yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log, maks_mb=2.0)

            self.assertTrue(bilgi["asildi"], "ulaşılamaz sınır raporlanmalı")
            self.assertEqual([1080, 1080, 1080], [g for g, _ in cagrilar[:3]],
                             "bitrate payı varken genişlik korunmalı")
            kbps_listesi = [k for _, k in cagrilar]
            self.assertEqual(sorted(kbps_listesi, reverse=True), kbps_listesi, "bitrate düşmeli")
            genislikler = [g for g, _ in cagrilar]
            self.assertEqual(sorted(genislikler, reverse=True), genislikler,
                             "genişlik kademesi geri çıkmamalı")
            self.assertLessEqual(len(cagrilar), 5, "deneme sayısı sınırlı olmalı")
            self.assertLess(genislikler[-1], 1080, "bitrate tabanında genişlik de inmeli")

    def test_sinir_asilamazsa_acik_uyari_verir(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "1280x720", 3, 15)
            baslangic = _gecici_kaliplar("analiz")
            with patch.object(dikey, "_video_kbps", return_value=8000):
                yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log, maks_mb=0.02)
            try:
                self.assertTrue(bilgi["asildi"], "ulaşılamaz sınır açıkça raporlanmalı")
                self.assertIsNotNone(yol, "en küçük kopya yine de üretilmeli")
                self.assertIn("sınırını aşıyor", self.log.metin())
                self.assertLessEqual(bilgi["mb"], 1.0, "en küçük kademede kalınmalı")
            finally:
                if yol:
                    os.remove(yol)
            self.assertEqual(baslangic, _gecici_kaliplar("analiz"))

    def test_ffmpeg_hatasinda_gecici_dosya_kalmaz_ve_orijinal_doner(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "1280x720", 3, 15)
            once = _imza(v)
            baslangic = _gecici_kaliplar("analiz")
            gercek_run = subprocess.run

            def sahte_run(komut, *a, **k):
                if "-c:v" in komut:  # kodlama adımı: ffmpeg timeout/hatası
                    raise subprocess.TimeoutExpired(komut, k.get("timeout") or 1)
                return gercek_run(komut, *a, **k)

            with patch.object(dikey.subprocess, "run", side_effect=sahte_run):
                yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log)
            self.assertIsNone(yol, "kodlama başarısızsa kopya dönmemeli (orijinal kullanılır)")
            self.assertTrue(bilgi["gerekli"])
            self.assertEqual(once, _imza(v))
            self.assertEqual(baslangic, _gecici_kaliplar("analiz"), "yarım kalan dosya silinmeli")
            self.assertIn("⚠️", self.log.metin())

    def test_zaman_butcesi_asilirsa_temiz_doner(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "yatay.mp4"
            _uret(v, "1280x720", 3, 15)
            once = _imza(v)
            baslangic = _gecici_kaliplar("analiz")
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), self.log, zaman_asimi=1)
            self.assertIsNone(yol)
            self.assertEqual(once, _imza(v))
            self.assertEqual(baslangic, _gecici_kaliplar("analiz"))
            self.assertIn("süre kalmadı", self.log.metin())


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class YonOlcumuTests(unittest.TestCase):
    def test_rotation_etiketli_telefon_videosu_dikey_sayilir(self):
        with tempfile.TemporaryDirectory() as d:
            kaynak = Path(d) / "kayit.mp4"
            _uret(kaynak, "640x360", 2, 15)
            donuk = Path(d) / "telefon.mp4"
            r = subprocess.run(
                [str(media.FFMPEG_BIN), "-y", "-display_rotation", "90", "-i", str(kaynak),
                 "-c", "copy", str(donuk)],
                capture_output=True, timeout=60,
            )
            if r.returncode != 0:
                self.skipTest("ffmpeg -display_rotation desteklenmiyor")
            # Kodlanmış kare 640x360; görünen (döndürülmüş) kare 360x640 olmalı.
            self.assertEqual((360, 640), dikey.gorunen_boyut(donuk))
            self.assertFalse(dikey.dikey_gerekli(dikey.gorunen_boyut(donuk)))
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(donuk), lambda m: None)
            self.assertIsNone(yol)
            self.assertFalse(bilgi["dikey"])

    def test_bozuk_dosyada_kopya_uretilmez(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "bozuk.mp4"
            v.write_bytes(b"x" * 100)
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), lambda m: None)
            self.assertIsNone(yol)
            self.assertEqual("yön ölçülemedi", bilgi["neden"])
            self.assertFalse(bilgi["dikey"])


if __name__ == "__main__":
    unittest.main()
