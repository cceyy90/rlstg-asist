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
    # B-5: Yalniz test GIRDISI uretilir; ultrafast sinanmayan uretim render'ina
    # dokunmaz (girdi, kaynagin kendisinden karsilastirilan karelerle olculur).
    komut += ["-preset", "ultrafast", "-pix_fmt", "yuv420p", str(yol)]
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
        # Ö-1: analiz_* geçici dosyaları paylaşılan /tmp yerine yalnızca bu
        # testin özel dizininde görünür. core.media.gecici_dosya_yolu
        # tempfile.gettempdir() kullandığından tempdir yamalanır; üretim kodu
        # ve tarama mantığı değişmez, yalnızca taranan kök bu teste özeldir.
        # Böylece eşzamanlı pytest süreçlerinin dosyaları _gecici_kaliplar
        # karşılaştırmasına karışamaz (kök benzersizdir, otomatik silinir).
        self._ozel_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._ozel_tmp.cleanup)
        tempdir_yamasi = patch.object(tempfile, "tempdir", self._ozel_tmp.name)
        tempdir_yamasi.start()
        self.addCleanup(tempdir_yamasi.stop)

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
            # 360x640 tuval (1080x1920) değil → render kompozisyonu şart; ama
            # analiz kopyası dar kaynak olduğu için üretilmez (Gemini orijinali alır).
            self.assertTrue(bilgi["dikey"], "portre kaynak tuval değil; kompozisyon şart")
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
            # Görünen boyut tuval (1080x1920) değil → render kompozisyonu şart.
            self.assertTrue(dikey.dikey_gerekli(dikey.gorunen_boyut(donuk)))
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(donuk), lambda m: None)
            # Dar kaynak olduğu için analiz kopyası yine üretilmez (Gemini orijinali alır).
            self.assertIsNone(yol)
            self.assertTrue(bilgi["dikey"])

    def test_bozuk_dosyada_kopya_uretilmez(self):
        with tempfile.TemporaryDirectory() as d:
            v = Path(d) / "bozuk.mp4"
            v.write_bytes(b"x" * 100)
            yol, bilgi = dikey.analiz_kopyasi_olustur(str(v), lambda m: None)
            self.assertIsNone(yol)
            self.assertEqual("yön ölçülemedi", bilgi["neden"])
            self.assertFalse(bilgi["dikey"])


class DikeyGerekliTests(unittest.TestCase):
    """Kompozisyon kararı: tuval dışındaki HER kaynak 1080x1920 kompozisyonu ister."""

    def test_tuval_disi_her_oran_ve_cozunurluk_kompozisyon_ister(self):
        ornekler = [
            ((1920, 1080), "16:9 yatay"),
            ((640, 360), "16:9 küçük"),
            ((3840, 2160), "16:9 4K"),
            ((720, 1350), "8:15"),
            ((700, 1500), "7:15"),
            ((1080, 1080), "1:1"),
            ((720, 1280), "9:16 küçük"),
            ((1440, 2560), "9:16 büyük"),
            ((1079, 1919), "9:16 tam olmayan"),
        ]
        for boyut, ad in ornekler:
            with self.subTest(kaynak=ad):
                self.assertTrue(dikey.dikey_gerekli(boyut),
                                f"{ad} kaynağı kompozisyon istemeli")

    def test_tuval_kendisi_kompozisyon_istemez(self):
        self.assertFalse(dikey.dikey_gerekli((1080, 1920)))

    def test_olcum_yoksa_kompozisyon_istemez(self):
        self.assertFalse(dikey.dikey_gerekli(None))

    def test_analiz_kopyasi_yolu_portrede_korunur(self):
        """Dar kaynakta kopya yolu değişmez: kompozisyonsuz, genişlik merdiveni."""
        self.assertTrue(dikey._yatay_mi((1920, 1080)))
        self.assertTrue(dikey._yatay_mi((1080, 1080)))
        self.assertFalse(dikey._yatay_mi((720, 1350)))
        self.assertFalse(dikey._yatay_mi((720, 1280)))
        self.assertFalse(dikey._yatay_mi((1080, 1920)))


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class EvrenselOranRenderTests(unittest.TestCase):
    """§8: farklı kaynak oranları gerçek FFmpeg render'ıyla 1080x1920 Reels'e dönüşür.

    Her vaka için doğrulanır: çıktı tam 1080x1920, 30 FPS, süre senkronu,
    ana görüntü esnetilmeden/kırpılmadan ortalanmış, boş alanlar bulanık
    arka planla dolu, arka plan bulanıklığı ön plana taşmamış.
    """

    KAYNAKLAR = (
        ("16:9-1920", "1920x1080"),
        ("16:9-640", "640x360"),
        ("8:15", "720x1350"),
        ("8:15-tuhaf", "717x1350"),      # tek boyutlu fg (odd) ara kare riski
        ("7:15", "700x1500"),
        ("1:1", "1080x1080"),
        ("9:16-720", "720x1280"),
        ("9:16-1440", "1440x2560"),
    )
    VIDEO_SURE, SES_SURE, HIZ = 2.0, 1.5, 30     # hedef = ceil(1.5) = 2.0 → video hızı tam 1.0x

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls._tmp.name)
        cls.ses = cls.d / "tts.wav"
        r = subprocess.run(
            [str(media.FFMPEG_BIN), "-y", "-f", "lavfi",
             "-i", f"sine=frequency=440:duration={cls.SES_SURE}",
             "-ar", "48000", "-ac", "1", str(cls.ses)],
            capture_output=True, timeout=60,
        )
        assert r.returncode == 0, (r.stderr or b"")[-400:]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _kare(self, video, zaman, etiket):
        png = self.d / f"{etiket}.png"
        r = subprocess.run([str(media.FFMPEG_BIN), "-y", "-i", str(video),
                            "-ss", str(zaman), "-frames:v", "1", str(png)],
                           capture_output=True, timeout=60)
        self.assertEqual(0, r.returncode, (r.stderr or b"")[-400:])
        with Image.open(png) as im:
            return im.convert("RGB")

    def _maks_gradyan(self, img):
        """Örneklendi komşuluk farkının maksimumu (yüksek = keskin kenar/doku).

        Bulanık arka plan testsrc2 gibi keskin kaynaklarda bile ölçümde ≤4
        çıkıyor; keskin kopya 50+ verir — mutlak eşik güvenilir ayırıcı.
        """
        g = img.convert("L")
        w, h = g.size
        px = g.load()
        maks = 0
        for x in range(0, w - 1, 2):
            for y in range(0, h - 1, 2):
                maks = max(maks, abs(px[x, y] - px[x + 1, y]),
                           abs(px[x, y] - px[x, y + 1]))
        return maks

    def _beklenen_fg(self, kaynak_kare, etiket):
        """Filtredeki fg ile AYNI formülle ölçeklenmiş beklenen ön plan."""
        kaynak_png = self.d / f"{etiket}_beklenen_kaynak.png"
        fg_png = self.d / f"{etiket}_beklenen_fg.png"
        kaynak_kare.save(kaynak_png)
        r = subprocess.run(
            [str(media.FFMPEG_BIN), "-y", "-i", str(kaynak_png),
             "-vf", "scale=1080:1920:force_original_aspect_ratio=decrease",
             str(fg_png)],
            capture_output=True, timeout=60,
        )
        self.assertEqual(0, r.returncode, (r.stderr or b"")[-400:])
        with Image.open(fg_png) as im:
            return im.convert("RGB")

    def _en_iyi_fark(self, beklenen, cikti, x, y):
        """(x,y) merkez±1 px aralığında ortalama mutlak fark (min)."""
        en_iyi = float("inf")
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                x0, y0 = x + dx, y + dy
                if x0 < 0 or y0 < 0 or x0 + beklenen.width > cikti.width \
                        or y0 + beklenen.height > cikti.height:
                    continue
                crop = cikti.crop((x0, y0, x0 + beklenen.width, y0 + beklenen.height))
                fark = ImageChops.difference(crop, beklenen)
                ort = sum(ImageStat.Stat(fark).mean) / len(ImageStat.Stat(fark).mean)
                en_iyi = min(en_iyi, ort)
        return en_iyi

    def test_her_oran_kirpmasiz_esnetmesiz_1080x1920e_oturur(self):
        for ad, boyut in self.KAYNAKLAR:
            with self.subTest(kaynak=ad):
                src, out = self.d / f"{ad}.mp4", self.d / f"{ad}_cikti.mp4"
                if not src.exists():
                    _uret(src, boyut, self.VIDEO_SURE, self.HIZ)
                logs = []
                ok = media.video_ve_sesi_birlestir(
                    str(src), str(self.ses), str(out), logs.append,
                    dikey_filtre=dikey.dikey_filtresi(),
                )
                self.assertTrue(ok, logs)
                self.assertTrue(any("1.000x" in m for m in logs),
                                "video hızı tam 1.0x olmalı (zaman çizelgesi kaymasın)")

                bilgi = media._ffprobe_bilgi_al(str(out))
                self.assertEqual((1080, 1920), (bilgi["width"], bilgi["height"]),
                                 "çıktı tam tuval olmalı")
                self.assertAlmostEqual(self.HIZ, bilgi["fps"], delta=0.5, msg="FPS 30")
                self.assertAlmostEqual(self.VIDEO_SURE, bilgi["duration"], delta=0.15,
                                       msg="ses-görüntü süre senkronu")

                kare_cikti = self._kare(out, self.VIDEO_SURE / 2, f"{ad}_out")
                kare_kaynak = self._kare(src, self.VIDEO_SURE / 2, f"{ad}_src")
                fg = self._beklenen_fg(kare_kaynak, ad)
                fw, fh = fg.size
                self.assertLessEqual(fw, 1080, "fg tuvali aşmamalı (dikey kırpma yok)")
                self.assertLessEqual(fh, 1920, "fg tuvali aşmamalı (dikey kırpma yok)")
                x, y = (1080 - fw) // 2, (1920 - fh) // 2

                fark = self._en_iyi_fark(fg, kare_cikti, x, y)
                self.assertLess(
                    fark, 12.0,
                    f"ana görüntü tuvale yanlış oturdu (fark={fark:.1f}): "
                    "esnetme/kırpma/yanlış ölçek var",
                )

                # Orana özgü beklenen geometri.
                if ad.startswith(("16:9", "1:1")):
                    self.assertEqual(1080, fw, "yatay/kare kaynak tuval genişliğini doldurmalı")
                if ad.startswith(("7:15", "8:15")):
                    # Yuvarlama payı ±2 px: kırpma olsa fg 2000+ px olurdu.
                    self.assertGreaterEqual(fh, 1918,
                                            "dar dikey kaynak tam yükseklikte görünmeli")
                if ad.startswith("9:16"):
                    self.assertEqual((1080, 1920), (fw, fh),
                                     "9:16 kaynak tuvali tam doldurmalı")

                # Ön plan netliği korunmuş: çıktı ortası, beklenen ölçeklenmiş
                # kaynakla aynı bölgede keskinliğini kaybetmemiş olmalı.
                merkez = kare_cikti.crop((390, 810, 690, 1110))       # tuval ortası
                bek_merkez = fg.crop((390 - x, 810 - y, 690 - x, 1110 - y))
                self.assertGreater(
                    self._maks_gradyan(merkez),
                    0.4 * max(1, self._maks_gradyan(bek_merkez)),
                    "ön plan netliği kaybolmuş (gereksiz ölçekleme/sıkıştırma)",
                )

                # Boş alanlar: bulanık arka planla dolu (siyah değil) ve
                # bulanıklık ön planın keskinliğine taşmamış.
                if (fw, fh) != (1080, 1920):
                    if fh < 1920:      # üst/alt boşluk (yatay, kare)
                        bos = kare_cikti.crop((0, 0, 1080, max(1, y - 8)))
                    else:              # yan boşluk (dar dikey)
                        bos = kare_cikti.crop((0, 0, max(1, x - 8), 1920))
                    parlaklik = sum(ImageStat.Stat(bos.convert("L")).mean)
                    self.assertGreater(parlaklik, 5, "arka plan siyah kalmış")
                    self.assertLess(
                        self._maks_gradyan(bos), 15,
                        "arka plan bulanık değil (keskin kenar var)",
                    )

    def test_tuval_kaynagi_filtrasiz_ayni_tuvele_cikar(self):
        """1080x1920 kaynak kompozisyonsuz işlenir; çıktı yine tam tuvaldir."""
        src, out = self.d / "canvas.mp4", self.d / "canvas_cikti.mp4"
        _uret(src, "1080x1920", self.VIDEO_SURE, self.HIZ)
        logs = []
        ok = media.video_ve_sesi_birlestir(str(src), str(self.ses), str(out), logs.append)
        self.assertTrue(ok, logs)
        bilgi = media._ffprobe_bilgi_al(str(out))
        self.assertEqual((1080, 1920), (bilgi["width"], bilgi["height"]))
        self.assertAlmostEqual(self.HIZ, bilgi["fps"], delta=0.5)
        # Kompozisyon yok → kare doğrudan kaynaktan (yalnızca kodlama farkı).
        kare_cikti = self._kare(out, self.VIDEO_SURE / 2, "canvas_out")
        kare_kaynak = self._kare(src, self.VIDEO_SURE / 2, "canvas_src")
        fark = ImageChops.difference(kare_cikti, kare_kaynak)
        ort = sum(ImageStat.Stat(fark).mean) / 3
        self.assertLess(ort, 6.0, f"kaynak kare bozulmuş (fark={ort:.1f})")


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class KaynakFpsKorumaTests(unittest.TestCase):
    """§8 + PR incelemesi: kaynak FPS korunur; encode'a FPS zorlanmaz.

    Mevcut render davranışı (onaylı karar): `output_fps = kaynak fps`
    (yoksa 30). Yeni entegrasyon testleri 30 FPS kaynaklarla çalıştığı için
    24/25/60 FPS kaynaklarla gerçek render doğrulaması burada yapılır.
    """

    KAYNAK_FPS = (24, 25, 60)
    KAYNAK_BOYUT, VIDEO_SURE, SES_SURE = "1280x720", 2.0, 1.5

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls._tmp.name)
        cls.ses = cls.d / "tts.wav"
        r = subprocess.run(
            [str(media.FFMPEG_BIN), "-y", "-f", "lavfi",
             "-i", f"sine=frequency=440:duration={cls.SES_SURE}",
             "-ar", "48000", "-ac", "1", str(cls.ses)],
            capture_output=True, timeout=60,
        )
        assert r.returncode == 0, (r.stderr or b"")[-400:]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_cikti_kaynak_fpsini_korur(self):
        for fps in self.KAYNAK_FPS:
            with self.subTest(kaynak_fps=fps):
                src, out = self.d / f"fps{fps}.mp4", self.d / f"fps{fps}_cikti.mp4"
                _uret(src, self.KAYNAK_BOYUT, self.VIDEO_SURE, fps)
                kaynak_bilgi = media._ffprobe_bilgi_al(str(src))
                self.assertAlmostEqual(fps, kaynak_bilgi["fps"], delta=0.5,
                                       msg="kaynak test videosu üretilemedi")

                logs = []
                ok = media.video_ve_sesi_birlestir(
                    str(src), str(self.ses), str(out), logs.append,
                    dikey_filtre=dikey.dikey_filtresi(),
                )
                self.assertTrue(ok, logs)
                self.assertTrue(any("1.000x" in m for m in logs),
                                "video hızı tam 1.0x olmalı (zaman çizelgesi kaymasın)")

                bilgi = media._ffprobe_bilgi_al(str(out))
                self.assertEqual((1080, 1920), (bilgi["width"], bilgi["height"]))
                self.assertAlmostEqual(
                    fps, bilgi["fps"], delta=0.5,
                    msg=f"çıktı {fps} FPS kaynak FPS'ini korumalı "
                        f"(algılanan: {bilgi['fps']})",
                )
                self.assertAlmostEqual(self.VIDEO_SURE, bilgi["duration"], delta=0.15,
                                       msg="ses-görüntü süre senkronu")


if __name__ == "__main__":
    unittest.main()
