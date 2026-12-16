"""PR #2 — Render & Compression Optimization regresyon testleri.

Üretim gözlemi: 74.4s video, 45 MB Telegram limiti. İlk render CRF20 tavansız
~181s sürüp 45+ MB üretiyor; ardından CRF26 ile ikinci encode (~110s) gerekiyor.
Çözüm: ilk render'ı Telegram limitine göre planla (VBV tavanı maxrate/bufsize);
tavan etkisizse komut mevcut davranışla birebir aynı kalır. 45 MB güvenli
fallback (telegram_limitine_sigdir + 413 yolu) korunur; kadeleme artık
zincirleme değil, her deneme orijinali girdi alır.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import media


def _ffmpeg_var() -> bool:
    return bool(media.FFMPEG_BIN) and Path(str(media.FFMPEG_BIN)).exists()


class RenderBoyutPlaniTests(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("TELEGRAM_VIDEO_MAX_MB", None)

    def test_uzun_video_icin_tavan_hesaplanir(self):
        # Üretim vakası: 74.4s → hedef 75s, 45 MB limit.
        plan = media.render_boyut_plani(75.0, limit_mb=45.0)
        self.assertEqual(45.0, plan["limit_mb"])
        self.assertEqual(43.0, plan["butce_mb"])
        self.assertIsNotNone(plan["maxrate_kbps"])
        # 43 MB * 8192 / 75s * 0.9 = 4227 kbps toplam; -192k ses = 4035 kbps video.
        self.assertLessEqual(plan["maxrate_kbps"], 4100)
        self.assertGreater(plan["maxrate_kbps"], 3800)
        self.assertEqual(plan["maxrate_kbps"] * 2, plan["bufsize_kbps"])

    def test_kisa_videoda_tavan_baglayici_degil_plan_bos(self):
        # 5s video, 45 MB: video bitrate bütçesi ~63 Mbps → CRF20 zaten altında.
        plan = media.render_boyut_plani(5.0, limit_mb=45.0)
        self.assertIsNone(plan["maxrate_kbps"], "kısa videoda davranış değişmemeli (maxrate yok)")
        self.assertEqual(0, plan["bufsize_kbps"])

    def test_limit_kucukse_tavan_daha_dusuk(self):
        dar = media.render_boyut_plani(20.0, limit_mb=12.0)
        genis = media.render_boyut_plani(20.0, limit_mb=45.0)
        self.assertIsNotNone(dar["maxrate_kbps"])
        self.assertLess(dar["maxrate_kbps"], 4000)
        # 12 MB limit → (12-2) * 8192 / 20 * 0.9 = 3686 kbps toplam → 3494 video.
        self.assertEqual(3494, dar["maxrate_kbps"])
        self.assertIsNone(genis["maxrate_kbps"])

    def test_env_limiti_configi_ezer(self):
        os.environ["TELEGRAM_VIDEO_MAX_MB"] = "12"
        self.assertEqual(12.0, media.telegram_video_limit_mb())
        plan = media.render_boyut_plani(20.0)
        self.assertEqual(12.0, plan["limit_mb"])
        self.assertEqual(3494, plan["maxrate_kbps"])

    def test_gecersiz_sure_ve_limit_plani_bos_dondurur(self):
        self.assertIsNone(media.render_boyut_plani(0.0, 45.0)["maxrate_kbps"])
        self.assertIsNone(media.render_boyut_plani(5.0, 0.0)["maxrate_kbps"])
        self.assertIsNone(media.render_boyut_plani(-3.0, 45.0)["maxrate_kbps"])

    def test_butce_limiti_asmaz_ve_taban_korunur(self):
        # Limit TELEGRAM_SAFE_MARGIN_MB'den küçükse bütçe 0.5 MB tabanına düşer
        # ama limitin üstüne çıkmaz (hedef her zaman ≤ limit).
        plan = media.render_boyut_plani(10.0, limit_mb=1.0)
        self.assertLessEqual(plan["butce_mb"], plan["limit_mb"])
        self.assertGreaterEqual(plan["butce_mb"], 0.5)
        self.assertGreater(plan["maxrate_kbps"], 0)
        self.assertLess(plan["maxrate_kbps"], 1000)


class SenkronKomutuTavanTests(unittest.TestCase):
    def test_plansiz_komut_degismez(self):
        komut = media._senkron_komutu("v.mp4", "a.wav", "cikti.mp4", "setpts=PTS/1.0", 10.0, 30.0)
        self.assertNotIn("-maxrate", komut)
        self.assertNotIn("-bufsize", komut)
        # CRF ve preset korunur (kalite davranışı değişmez).
        self.assertEqual(komut[komut.index("-crf") + 1], str(media.VIDEO_CRF))
        self.assertEqual(komut[komut.index("-preset") + 1], media.VIDEO_PRESET)

    def test_planli_komut_vbv_tavani_icerir(self):
        plan = {"maxrate_kbps": 3494, "bufsize_kbps": 6988}
        komut = media._senkron_komutu("v.mp4", "a.wav", "cikti.mp4", "setpts=PTS/1.0", 20.0, 30.0, boyut_plani=plan)
        self.assertEqual(komut[komut.index("-maxrate") + 1], "3494k")
        self.assertEqual(komut[komut.index("-bufsize") + 1], "6988k")
        self.assertFalse(komut[komut.index("-maxrate") + 2].startswith("3494k"))
        # Tavan CRF'nin yerini almaz; ikisi birlikte kaliteden ödün vermeden sınırlar.
        self.assertEqual(komut[komut.index("-crf") + 1], str(media.VIDEO_CRF))
        self.assertEqual("cikti.mp4", komut[-1])

    def test_kapakli_komut_da_tavani_icerir_ve_kapaksiz_ile_ayni_encode_ayarina_sahip(self):
        kapak = {"kapak_jpg": "k.jpg", "katman_png": "t.png", "genislik": 1080, "yukseklik": 1920}
        plan = {"maxrate_kbps": 4000, "bufsize_kbps": 8000}
        komut = media._kapakli_senkron_komutu(
            "v.mp4", "a.wav", "cikti.mp4", "setpts=PTS/1.0", 20.0, 30.0, kapak,
            altyazi_filtre="ass=x.ass", boyut_plani=plan,
        )
        self.assertEqual(komut[komut.index("-maxrate") + 1], "4000k")
        self.assertEqual(komut[komut.index("-bufsize") + 1], "8000k")
        self.assertEqual(komut[komut.index("-crf") + 1], str(media.VIDEO_CRF))
        self.assertIn("ass=x.ass", " ".join(komut))
        # Plan yoksa kapaklı komut da tavan içermez.
        sade = media._kapakli_senkron_komutu("v.mp4", "a.wav", "cikti.mp4", "setpts=PTS/1.0", 20.0, 30.0, kapak)
        self.assertNotIn("-maxrate", sade)


class TelegramKademeTests(unittest.TestCase):
    def test_kademeler_zincirlemez_orijinali_girdi_alir(self):
        """Her kademe orijinali kodlar (önceki çıktıyı değil): nesil kaybı yok."""
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            f.write(b"0" * 1024 * 64)
            giris = f.name
        cagrilar = []
        tmpdir = tempfile.mkdtemp()
        boyutlar = {"telegram_sikistir_1": 50 * 1024 * 1024,
                    "telegram_sikistir_2": 48 * 1024 * 1024,
                    "telegram_sikistir_3": 46 * 1024 * 1024,
                    "telegram_sikistir_4": 20 * 1024 * 1024}

        def sahte_sikistir(giris_yolu, cikti, log_ekle, **kwargs):
            cagrilar.append({"giris": giris_yolu, **kwargs})
            Path(cikti).write_bytes(b"0" * 1024)
            return True

        def sahte_getsize(yol):
            ad = os.path.basename(str(yol))
            for anahtar, boyut in boyutlar.items():
                if ad.startswith(anahtar.split(".")[0]):
                    return boyut
            return 60 * 1024 * 1024

        try:
            with patch.object(media, "videoyu_telegram_icin_sikistir", side_effect=sahte_sikistir), \
                 patch.object(media, "medya_raporu", return_value={}), \
                 patch.object(media, "_ffprobe_bilgi_al", return_value={"duration": 180.0}), \
                 patch.object(media, "gecici_dosya_yolu",
                              side_effect=lambda ad, uz: os.path.join(tmpdir, f"{ad}.{uz}")), \
                 patch("os.path.getsize", side_effect=sahte_getsize), \
                 patch("os.path.exists", return_value=True):
                sonuc = media.telegram_limitine_sigdir(giris, lambda m: None, limit_mb=45)
        finally:
            Path(giris).unlink(missing_ok=True)
            for p in Path(tmpdir).glob("*"):
                p.unlink(missing_ok=True)
            Path(tmpdir).rmdir()

        self.assertEqual(len(cagrilar), 4, "4 kademe de denenmeli")
        self.assertTrue(all(c["giris"] == giris for c in cagrilar),
                        "her kademe orijinal girdiyi kullanmalı (zincirleme encode yok)")
        self.assertEqual([26, 28, 28, 30], [c["crf"] for c in cagrilar])
        self.assertTrue(os.path.basename(sonuc).startswith("telegram_sikistir_4"),
                        f"limit altına inen (4. kademe) çıktı dönmeli: {sonuc}")
        # Kademeler ek encode ayarı ALMAZ (VBV tavanı yalnız ilk render'da):
        # ölçümde CRF30 kademesine VBV eklemek kaliteyi bozuyordu
        # (PSNR 36.76 → 33.09 dB, 2 MB aşırı limit senaryosu).
        self.assertTrue(all(c.get("boyut_plani") is None for c in cagrilar))
        # Eski davranışla aynı kademe parametreleri korunur (boyut/kalite güvencesi).
        self.assertEqual([None, 1280, 1280, 1280], [c.get("max_dimension") for c in cagrilar])
        self.assertEqual([None, None, 30, 30], [c.get("fps_limit") for c in cagrilar])

    def test_ilke_sigamiyorsa_en_kucuk_dosya_ve_uyari_doner(self):
        """Güvenli fallback: hiçbir kademe sığmazsa en küçük dosya + 413 uyarısı."""
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            f.write(b"0" * 1024 * 64)
            giris = f.name
        tmpdir = tempfile.mkdtemp()
        boyutlar = {"telegram_sikistir_1": 80 * 1024 * 1024,
                    "telegram_sikistir_2": 70 * 1024 * 1024,
                    "telegram_sikistir_3": 65 * 1024 * 1024,
                    "telegram_sikistir_4": 60 * 1024 * 1024}

        def sahte_sikistir(giris_yolu, cikti, log_ekle, **kwargs):
            Path(cikti).write_bytes(b"0" * 1024)
            return True

        def sahte_getsize(yol):
            ad = os.path.basename(str(yol))
            for anahtar, boyut in boyutlar.items():
                if ad.startswith(anahtar.split(".")[0]):
                    return boyut
            return 90 * 1024 * 1024

        logs = []
        try:
            with patch.object(media, "videoyu_telegram_icin_sikistir", side_effect=sahte_sikistir), \
                 patch.object(media, "medya_raporu", return_value={}), \
                 patch.object(media, "_ffprobe_bilgi_al", return_value={"duration": 20.0}), \
                 patch.object(media, "gecici_dosya_yolu",
                              side_effect=lambda ad, uz: os.path.join(tmpdir, f"{ad}.{uz}")), \
                 patch("os.path.getsize", side_effect=sahte_getsize), \
                 patch("os.path.exists", return_value=True):
                sonuc = media.telegram_limitine_sigdir(giris, logs.append, limit_mb=45)
        finally:
            Path(giris).unlink(missing_ok=True)
            for p in Path(tmpdir).glob("*"):
                p.unlink(missing_ok=True)
            Path(tmpdir).rmdir()

        self.assertTrue(os.path.basename(sonuc).startswith("telegram_sikistir_4"),
                        f"en küçük (4. kademe) dosya dönmeli: {sonuc}")
        self.assertTrue(any("413" in m for m in logs),
                        "hâlâ limit üstünde kalınca 413 uyarısı loglanmalı")


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class IlkRenderLimitAltindaTests(unittest.TestCase):
    """Gerçek FFmpeg: ilk render limiti aşmayacak şekilde planlanır ve kalite korunur."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls.d = d
        cls.video = d / "v.mp4"
        cls.ses = d / "a.wav"
        r = subprocess.run([
            str(media.FFMPEG_BIN), "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30:duration=3",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-pix_fmt", "yuv420p", str(cls.video),
        ], capture_output=True, timeout=120)
        assert r.returncode == 0, (r.stderr or b"")[-400:]
        r = subprocess.run([
            str(media.FFMPEG_BIN), "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-ar", "48000", "-ac", "1", str(cls.ses),
        ], capture_output=True, timeout=60)
        assert r.returncode == 0, (r.stderr or b"")[-400:]

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        os.environ.pop("TELEGRAM_VIDEO_MAX_MB", None)

    def test_render_limiti_asmaz_ve_cikti_ozelliklerini_korur(self):
        os.environ["TELEGRAM_VIDEO_MAX_MB"] = "1.2"
        try:
            cikti = self.d / "cikti.mp4"
            logs = []
            ok = media.video_ve_sesi_birlestir(str(self.video), str(self.ses), str(cikti), logs.append)
            self.assertTrue(ok, logs)
            mb = media.dosya_boyutu_mb(str(cikti))
            self.assertLessEqual(mb, 1.2, f"ilk render limiti aştı: {mb:.2f} MB")
            self.assertTrue(any("Render boyut planı" in m for m in logs),
                            "boyut planı loglanmalı")
            self.assertTrue(any("İlk render limit altında" in m for m in logs))
            # Kalite/sözleşme korunur: 1080x1920, kaynak FPS, ses AAC 48k, süre ~3s.
            bilgi = media._ffprobe_bilgi_al(str(cikti))
            self.assertEqual((1080, 1920), (bilgi["width"], bilgi["height"]))
            self.assertAlmostEqual(30.0, bilgi["fps"], delta=0.5)
            self.assertAlmostEqual(3.0, bilgi["duration"], delta=0.2)
            self.assertEqual("aac", bilgi["audio_codec"])
            self.assertEqual(48000, bilgi["audio_sample_rate"])
            # Timing kaydı (PR #1) ile uyumlu render süresi satırı korunur.
            self.assertTrue(any(m.startswith("🎬 FFmpeg render süresi:") for m in logs))
            self.assertTrue(any("OUTPUT:" in m for m in logs))
            # Uyarı sınıflandırmasına düşecek işaret olmamalı (log() ⚠️/error taraması).
            self.assertFalse(any(m.startswith("⚠️") or "❌" in m for m in logs), logs)
        finally:
            os.environ.pop("TELEGRAM_VIDEO_MAX_MB", None)

    def test_kisa_videoda_mevcut_davranis_korunur(self):
        # 45 MB limit + 3s video: tavan bağlayıcı değil → maxrate eklenmez.
        os.environ.pop("TELEGRAM_VIDEO_MAX_MB", None)
        cikti = self.d / "serbest.mp4"
        logs = []
        self.assertTrue(media.video_ve_sesi_birlestir(str(self.video), str(self.ses), str(cikti), logs.append))
        self.assertFalse(any("Render boyut planı" in m for m in logs),
                         "bağlayıcı olmayan planda davranış/log değişmemeli")
        self.assertFalse(any("İlk render limit altında" in m for m in logs))
        bilgi = media._ffprobe_bilgi_al(str(cikti))
        self.assertEqual((1080, 1920), (bilgi["width"], bilgi["height"]))
        self.assertAlmostEqual(30.0, bilgi["fps"], delta=0.5)


if __name__ == "__main__":
    unittest.main()
