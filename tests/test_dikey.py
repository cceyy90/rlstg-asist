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

from PIL import Image, ImageChops, ImageStat

from core import dikey, kapak_kare, media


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


class HDRDetectionTests(unittest.TestCase):
    def test_hdr_10bit_ve_bt2020_ile_degil_pq_hlg_transferiyle_tespit_edilir(self):
        self.assertTrue(dikey._hdr_mi(
            "Stream #0:0: Video: hevc, yuv420p10le(tv, bt2020nc/bt2020/smpte2084, progressive)"))
        self.assertTrue(dikey._hdr_mi(
            "Stream #0:0: Video: hevc, yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67, progressive)"))
        self.assertFalse(dikey._hdr_mi(
            "Stream #0:0: Video: hevc, yuv420p10le(tv, bt2020nc/bt2020/bt709, progressive)"))
        self.assertFalse(dikey._hdr_mi(
            "Stream #0:0: Video: hevc, yuv420p10le(tv, unknown/unknown/unknown, progressive)"))
        self.assertFalse(dikey._hdr_mi(
            "Stream #0:0: Video: h264, yuv420p(tv, bt709, progressive)"))

    def test_hdr_filter_gercek_tonemap_zinciridir(self):
        self.assertIn("zscale=transfer=linear", dikey.HDR_TO_SDR_FILTER)
        self.assertIn("tonemap=tonemap=hable", dikey.HDR_TO_SDR_FILTER)
        self.assertIn("transfer=bt709", dikey.HDR_TO_SDR_FILTER)

    def test_ffmpeg_filtre_listesinde_eksik_hdr_filtreleri_bulunur(self):
        sonuc = subprocess.CompletedProcess(
            [str(media.FFMPEG_BIN), "-filters"], 0,
            stdout="Filters:" + chr(10) + " .SC zscale V->V colorspace conversion",
            stderr="",
        )
        with patch.object(dikey.subprocess, "run", return_value=sonuc):
            self.assertEqual(("tonemap",), dikey._eksik_hdr_filtreleri())

    def test_kare_olcum_basarisiz_olsa_da_ffmpeg_ciktisindaki_hdr_korunur(self):
        with tempfile.TemporaryDirectory() as d:
            kare = Path(d) / "probe.jpg"
            hata = subprocess.CompletedProcess(
                [str(media.FFMPEG_BIN), "-i", "hdr.mp4"], 1, stdout="",
                stderr="Stream #0:0: Video: hevc, yuv420p10le(tv, bt2020nc/bt2020/smpte2084, progressive)",
            )
            with (
                patch.object(dikey, "gecici_dosya_yolu", return_value=str(kare)),
                patch.object(dikey.subprocess, "run", return_value=hata),
            ):
                self.assertEqual((None, True), dikey._kare_olcumu("hdr.mp4"))

    def test_kare_dosyasi_okunamazsa_da_hdr_bilgisi_korunur(self):
        with tempfile.TemporaryDirectory() as d:
            kare = Path(d) / "probe.jpg"
            hdr_log = "Stream #0:0: Video: hevc, yuv420p10le(tv, bt2020nc/bt2020/smpte2084, progressive)"

            def sahte_run(komut, *args, **kwargs):
                Path(komut[-1]).write_bytes(b"invalid image")
                return subprocess.CompletedProcess(komut, 0, stdout="", stderr=hdr_log)

            with (
                patch.object(dikey, "gecici_dosya_yolu", return_value=str(kare)),
                patch.object(dikey.subprocess, "run", side_effect=sahte_run),
            ):
                self.assertEqual((None, True), dikey._kare_olcumu("hdr.mp4"))


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class HDRToneMapTests(unittest.TestCase):
    def test_hdr_kare_ve_analiz_kopyasi_tone_map_edilir(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            hdr_video = d / "hdr.mp4"
            r = subprocess.run(
                [str(media.FFMPEG_BIN), "-hide_banner", "-y", "-f", "lavfi", "-i",
                 "testsrc2=duration=1:size=64x64:rate=1", "-vf", "format=yuv420p10le",
                 "-frames:v", "1", "-c:v", "libx265", "-x265-params", "log-level=error",
                 "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
                 "-pix_fmt", "yuv420p10le", str(hdr_video)], capture_output=True, timeout=120,
            )
            self.assertEqual(0, r.returncode, (r.stderr or b"")[-500:])
            self.assertTrue(dikey._kare_olcumu(hdr_video)[1], "PQ video HDR olarak tanınmalı")

            ham, tone_map = d / "ham.jpg", d / "tone_map.jpg"
            self.assertTrue(kapak_kare.kare_cikar(hdr_video, 0, ham))
            self.assertTrue(kapak_kare.kare_cikar(hdr_video, 0, tone_map, hdr=True))
            with Image.open(ham) as once, Image.open(tone_map) as sonra:
                fark = ImageChops.difference(once.convert("RGB"), sonra.convert("RGB")).convert("L")
                self.assertGreater(ImageStat.Stat(fark).mean[0], 1.0,
                                   "tone-map, yalnızca renk etiketi değiştirmekten farklı piksel üretmeli")

            analiz = d / "analiz.mp4"
            self.assertTrue(dikey._kopya_kodla(
                hdr_video, analiz, zaten_dikey=True, genislik=None, kbps=1000,
                hdr=True, ses_kopyala=False, zaman_asimi=60,
            ), "HDR analiz kopyası zincir başarısız olmadan üretilmeli")
            probe = subprocess.run(
                [str(media.FFMPEG_BIN), "-hide_banner", "-i", str(analiz)],
                capture_output=True, text=True, timeout=30,
            )
            self.assertFalse(dikey._hdr_mi(probe.stderr), "analiz kopyası SDR transferinde olmalı")


class HDRFilterFallbackTests(unittest.TestCase):
    def test_hdr_filtreleri_eksikse_yanlis_renkli_sdr_kopya_yerine_orijinal_kullanilir(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "hdr.mp4"
            video.write_bytes(b"test hdr input")
            log = _Log()
            with (
                patch.object(dikey, "_kare_olcumu", return_value=((1920, 1080), True)),
                patch.object(dikey, "_eksik_hdr_filtreleri", return_value=("zscale", "tonemap")),
                patch.object(dikey, "_kopya_kodla") as encode,
            ):
                yol, bilgi = dikey.analiz_kopyasi_olustur(str(video), log)

            self.assertIsNone(yol, "filtre eksikken bozuk/yanlış renkli SDR kopya dönmemeli")
            self.assertEqual("HDR tone-map filtreleri kullanılamıyor", bilgi["neden"])
            encode.assert_not_called()
            self.assertIn("orijinal HDR video verilecek", log.metin())
            self.assertIn("yanlış renkli SDR kopya üretilmeyecek", log.metin())

    def test_hdr_kodlama_hatasinda_tonemapsiz_sdr_geri_donus_yapilmaz(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "hdr.mp4"
            video.write_bytes(b"test hdr input")
            log = _Log()
            with (
                patch.object(dikey, "_kare_olcumu", return_value=((1920, 1080), True)),
                patch.object(dikey, "_eksik_hdr_filtreleri", return_value=()),
                patch.object(dikey, "_ffprobe_bilgi_al", return_value={"duration": 3.0}),
                patch.object(dikey, "_kopya_kodla", return_value=False) as encode,
            ):
                yol, bilgi = dikey.analiz_kopyasi_olustur(str(video), log, maks_mb=1.0)

            self.assertIsNone(yol)
            self.assertEqual("kopya üretilemedi", bilgi["neden"])
            self.assertGreater(encode.call_count, 0)
            self.assertTrue(all(c.args[5] is True for c in encode.call_args_list),
                            "HDR kodlama hatasında hdr=False ile SDR taklidi yapılmamalı")
            self.assertIn("yanlış renkli SDR kopya üretilmedi", log.metin())
            self.assertIn("orijinal HDR video verilecek", log.metin())

    def test_sdr_analiz_ve_kapak_karelerinde_hdr_filtreleri_uygulanmaz(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "sdr.mp4"
            cover_frame = Path(d) / "cover.jpg"
            analysis_copy = Path(d) / "analysis.mp4"
            komutlar = []

            def sahte_ffmpeg(komut, *args, **kwargs):
                komutlar.append(komut)
                Path(komut[-1]).write_bytes(b"x" * 2048)
                return subprocess.CompletedProcess(komut, 0, stdout="", stderr="")

            with patch.object(dikey.subprocess, "run", side_effect=sahte_ffmpeg):
                self.assertTrue(dikey._kopya_kodla(
                    video, analysis_copy, zaten_dikey=True, genislik=None, kbps=1000,
                    hdr=False, ses_kopyala=False, zaman_asimi=30,
                ))
                self.assertTrue(kapak_kare.kare_cikar(video, 0, cover_frame, hdr=False))

            self.assertEqual(2, len(komutlar))
            for komut in komutlar:
                filtre = komut[komut.index("-vf") + 1] if "-vf" in komut else ""
                self.assertNotIn("zscale", filtre)
                self.assertNotIn("tonemap", filtre)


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
