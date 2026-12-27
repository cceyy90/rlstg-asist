"""Kapak sekansı uçtan uca: FFmpeg render, orkestrasyon ve Telegram teslimi."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")

from PIL import Image

from core import kapak, kapak_kare, media
from core.kapak_render import kapak_olustur
from telegram import telegram_pipeline_worker as worker


def _ffmpeg_var():
    return bool(media.FFMPEG_BIN) and Path(str(media.FFMPEG_BIN)).exists()


def _beyaz_piksel(yol, bolge):
    with Image.open(yol) as im:
        parca = im.convert("RGB").crop(bolge).tobytes()
    return sum(1 for i in range(0, len(parca), 3) if parca[i] > 235 and parca[i + 1] > 235 and parca[i + 2] > 235)


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class KapakliRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.k = Path(self.tmp.name)
        f = str(media.FFMPEG_BIN)
        # Düz mavi video: beyaz başlık pikselleri kolay ayırt edilir.
        subprocess.run([f, "-y", "-f", "lavfi", "-i", "color=c=0x2050a0:s=360x640:r=15:d=6", "-pix_fmt", "yuv420p", str(self.k / "v.mp4")], capture_output=True, timeout=60)
        subprocess.run([f, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=8", str(self.k / "a.wav")], capture_output=True, timeout=60)
        kapak_kare.kare_cikar(self.k / "v.mp4", 2.0, self.k / "kare.jpg")
        b = kapak_olustur(self.k / "kare.jpg", "Bu Fiyat Normal Değil", "Çin'de 119.900 Yuan'a satılıyor", "119.900 Yuan", self.k / "kapak.jpg", self.k / "katman.png")
        self.kapak = {"kapak_jpg": str(self.k / "kapak.jpg"), "katman_png": str(self.k / "katman.png"), "genislik": b["genislik"], "yukseklik": b["yukseklik"]}
        self.metin_bolgesi = (0, int(0.22 * 640), 360, int(0.42 * 640))

    def tearDown(self):
        self.tmp.cleanup()

    def _kare(self, t):
        yol = self.k / f"o{t}.jpg"
        self.assertTrue(kapak_kare.kare_cikar(self.k / "out.mp4", t, yol))
        return yol

    def test_sure_boyut_ve_baslik_zamanlamasi(self):
        logs = []
        self.assertTrue(media.video_ve_sesi_birlestir(str(self.k / "v.mp4"), str(self.k / "a.wav"), str(self.k / "out.mp4"), logs.append, kapak=self.kapak))
        # Süre = ceil(ses): kapak sekansı ek süre getirmez, video kısmı kısalır (senkron korunur).
        self.assertAlmostEqual(8.0, media.video_suresini_al(str(self.k / "out.mp4")), delta=0.15)
        bilgi = media._ffprobe_bilgi_al(str(self.k / "out.mp4"))
        self.assertEqual((360, 640), (bilgi["width"], bilgi["height"]))
        self.assertTrue(any("Kapak sekansı" in l for l in logs))
        # 0.3 sn: donuk kapak (başlık var); 2.0 sn: video + başlık hâlâ var; 4.8 sn: başlık kayboldu.
        self.assertGreater(_beyaz_piksel(self._kare(0.3), self.metin_bolgesi), 150)
        self.assertGreater(_beyaz_piksel(self._kare(2.0), self.metin_bolgesi), 150)
        self.assertLess(_beyaz_piksel(self._kare(4.8), self.metin_bolgesi), 20)

    def test_ses_cok_kisaysa_kapaksiz_render(self):
        subprocess.run([str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6", str(self.k / "kisa.wav")], capture_output=True, timeout=60)
        logs = []
        self.assertTrue(media.video_ve_sesi_birlestir(str(self.k / "v.mp4"), str(self.k / "kisa.wav"), str(self.k / "out.mp4"), logs.append, kapak=self.kapak))
        self.assertTrue(any("kapaksız render" in l for l in logs))

    def test_kapaksiz_cagri_eski_davranisi_korur(self):
        self.assertTrue(media.video_ve_sesi_birlestir(str(self.k / "v.mp4"), str(self.k / "a.wav"), str(self.k / "out.mp4"), lambda m: None))
        self.assertLess(_beyaz_piksel(self._kare(0.3), self.metin_bolgesi), 20)


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class KapakHazirlaTests(unittest.TestCase):
    def test_secilen_baslik_ve_kare_kapaga_donusur(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            subprocess.run([str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i", "testsrc2=duration=6:size=360x640:rate=15", "-pix_fmt", "yuv420p", str(d / "v.mp4")], capture_output=True, timeout=60)

            class _Router:
                def gorsel_analiz_et(self, *a, **k):
                    raise RuntimeError("503")

            reels = {"kapak_basliklari": [
                {"ust": "BU FİYAT NORMAL DEĞİL", "alt": "Çin'de 119.900 Yuan'a satılıyor", "vurgu": "119.900 Yuan", "secilen": True},
                {"ust": "DİĞER BAŞLIK", "alt": "Başka alt başlık metni"},
            ], "kapak_secim": {"kaynak": "model"}}
            sonuc = kapak.kapak_hazirla(_Router(), d / "v.mp4", 6.0, reels, {}, {}, {}, "", lambda m: None, d / "k")
            self.assertEqual("BU FİYAT NORMAL DEĞİL", sonuc["ust"])
            self.assertEqual("model", sonuc["baslik_kaynagi"])
            self.assertEqual("yerel", sonuc["kare_kaynagi"])
            self.assertTrue(Path(sonuc["kapak_jpg"]).exists() and Path(sonuc["katman_png"]).exists())
            self.assertEqual((360, 640), (sonuc["genislik"], sonuc["yukseklik"]))

    def test_baslik_yoksa_none(self):
        self.assertIsNone(kapak.kapak_hazirla(object(), "x.mp4", 6.0, {}, {}, {}, {}, "", lambda m: None, "/tmp/x"))


class _Log:
    def __init__(self):
        self.mesajlar = []

    def __call__(self, m):
        self.mesajlar.append(str(m))

    def close_stage(self):
        pass

    def flush_progress(self):
        pass

    def finish_timing(self, _s="SUCCESS"):
        pass


class TelegramTeslimTests(unittest.TestCase):
    def test_caption_mesaji_kopyalamaya_hazir_basliksiz(self):
        self.assertEqual("Açıklama.\n\n#otoxtra #kia", worker._caption_mesaji("Açıklama.", ["otoxtra", "#kia"]))
        self.assertEqual("#a", worker._caption_mesaji("", ["a"]))
        self.assertEqual("", worker._caption_mesaji("", []))

    def test_rapor_etiketleri(self):
        self.assertIn("uygulanmadı", worker._kapak_karesi_etiketi({}))
        et = worker._kapak_karesi_etiketi({"kapak": {"saniye": 3.24, "kare_kaynagi": "model"}})
        self.assertIn("3.2. saniyesi", et)
        self.assertIn("AI seçimi", et)
        rapor = worker._final_report({}, [], [], {"kapak_basliklari": [{"ust": "A B", "alt": "c d e f", "secilen": True}], "kapak": {"saniye": 1.0, "kare_kaynagi": "yerel"}}, "dengeli")
        self.assertIn("🏆 Seçilen kapak: A B — c d e f", rapor)
        self.assertIn("🖼️ Kapak karesi", rapor)

    def test_video_modu_sadece_kapakli_video_sonra_ayri_aciklama_ve_threads(self):
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "giris.mp4"
            video.write_bytes(b"x" * 100)
            final = Path(d) / "final.mp4"
            final.write_bytes(b"y" * 100)
            result = {
                "final_video": str(final), "reels_aciklamasi": "Açıklama metni.", "reels_hashtagleri": ["otoxtra", "kia"],
                "threads_aciklamasi": "Threads metni.", "kapak_basliklari": [{"ust": "A B", "alt": "c d e f", "secilen": True}],
                "kapak": {"saniye": 2.0, "kare_kaynagi": "model"}, "qa_pass": True,
            }
            olaylar = []
            logger = _Log()

            def mesaj(text):
                text = str(text)
                if "pipeline başlatılıyor" in text:
                    return {"result": {"message_id": 7}}
                olaylar.append(("mesaj", text))
                return {"ok": True}

            belgeler = []
            with patch.object(worker, "send_message", side_effect=mesaj), \
                 patch.object(worker, "edit_message", side_effect=lambda i, t: olaylar.append(("rapor", t))), \
                 patch.object(worker, "send_video", side_effect=lambda p, c: olaylar.append(("video", c))), \
                 patch.object(worker, "SmartRouter", return_value=object()), \
                 patch.object(worker, "video_duration", return_value=10.0), \
                 patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
                 patch.object(worker, "pipeline_calistir", return_value=result), \
                 patch.object(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir", side_effect=lambda p, *a: p), \
                 patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: belgeler.append(doc)):
                worker.process(video)

        turler = [o[0] for o in olaylar]
        self.assertEqual(["rapor", "video", "mesaj", "mesaj", "rapor"], turler)
        self.assertIn("PIPELINE RAPORU", olaylar[0][1])
        self.assertEqual("", olaylar[1][1], "video açıklamasız gitmeli")
        self.assertEqual("Açıklama metni.\n\n#otoxtra #kia", olaylar[2][1])
        self.assertEqual("Threads metni.", olaylar[3][1])
        self.assertFalse(any("KAPAK BAŞLIĞI ALTERNATİFLERİ" in o[1] for o in olaylar if o[0] == "mesaj"))
        self.assertEqual({"saniye": 2.0, "kare_kaynagi": "model"}, belgeler[0]["kapak"])


class TextModeReportTests(unittest.TestCase):
        def test_text_mode_sends_report_before_assets_and_updates_it_in_place(self):
        events = []
        logger = _Log()
    
        def send_initial(_text):
            return {"result": {"message_id": 7}}
    
        def send_report(message_id, report, on_page_sent=None):
            events.append(("report", message_id, report))
            if callable(on_page_sent):
                on_page_sent(message_id)
            return [7]
    
        def update_report(message_ids, report, log=None):
            events.append(("report_update", list(message_ids), report))
            return message_ids
    
        def deliver(key, _label, _callback, status, _errors, _log):
            events.append(("asset", key))
            status[key] = "delivered"
    
        with patch.object(worker, "send_message", side_effect=send_initial), \
             patch.object(worker, "_setup_env", return_value=({}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
             patch.object(worker, "metin_pipeline_calistir", return_value={"qa_pass": True}), \
             patch.object(worker, "_ensure_social_outputs", return_value=("caption", ["tag"], "threads")), \
             patch.object(worker, "_worker_stage"), \
             patch.object(worker, "_worker_finish_details"), \
             patch.object(worker, "_worker_detail_snapshot", return_value={}), \
             patch.object(worker, "_sync_pipeline_step_status"), \
             patch.object(worker, "_mark_production_end"), \
             patch.object(worker, "_deliver_text_asset", side_effect=deliver), \
             patch.object(worker, "_text_final_report", side_effect=lambda *a, **k: repr(a[5].copy())), \
             patch.object(worker, "_send_final_report", side_effect=send_report), \
             patch.object(worker, "_update_final_report", side_effect=update_report), \
             patch.object(worker, "_write_pipeline_result"):
            worker.process_text("test metni")
    
            self.assertEqual([event[0] for event in events], [
            "report", "asset", "asset", "asset", "report_update",
            ])
            self.assertIn("'caption': 'pending'", events[0][2])
            self.assertIn("'caption': 'delivered'", events[-1][2])
            self.assertIn("'threads': 'delivered'", events[-1][2])
    

if __name__ == "__main__":
    unittest.main()
