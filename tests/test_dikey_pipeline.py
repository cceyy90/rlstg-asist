"""Üretim kaynağı ayrımı: render/kapak ORIJINAL, Gemini ANALİZ KOPYASI.

Bu dosya PR'ın kesin kabul kriterini güvenceye alır: analiz kopyası küçültülse
bile teslim edilen video orijinalden üretilir.
"""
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
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")

from core import dikey, kapak_kare, media
from core.kapak_render import kapak_olustur
from telegram import telegram_pipeline_worker as worker


def _ffmpeg_var():
    return bool(media.FFMPEG_BIN) and Path(str(media.FFMPEG_BIN)).exists()


def _uret_video(yol, boyut="640x360", sure=3, rate=15):
    r = subprocess.run(
        [str(media.FFMPEG_BIN), "-y", "-f", "lavfi",
         "-i", f"testsrc2=duration={sure}:size={boyut}:rate={rate}", "-pix_fmt", "yuv420p", str(yol)],
        capture_output=True, timeout=120,
    )
    assert r.returncode == 0, (r.stderr or b"")[-400:]
    assert Path(yol).exists() and Path(yol).stat().st_size > 1000


def _uret_ses(yol, sure=3):
    r = subprocess.run(
        [str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={sure}", str(yol)],
        capture_output=True, timeout=120,
    )
    assert r.returncode == 0, (r.stderr or b"")[-400:]


def _sha(yol):
    return hashlib.sha256(Path(yol).read_bytes()).hexdigest()


class _Log:
    def __init__(self):
        self.mesajlar = []

    def __call__(self, m):
        self.mesajlar.append(str(m))

    def close_stage(self):
        pass

    def flush_progress(self):
        pass

    def finish_timing(self, *a, **k):
        pass

    def metin(self):
        return "\n".join(self.mesajlar)


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class OrijinalKaynakTests(unittest.TestCase):
    """Render ve kapak orijinal dosyadan; kompozisyon filtre olarak uygulanır."""

    def test_render_orijinalden_ve_9_16_kompozisyonla(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            video, ses, cikti = d / "giris.mp4", d / "tts.wav", d / "final.mp4"
            _uret_video(video)
            _uret_ses(ses)
            once = _sha(video)
            logs = []
            ok = media.video_ve_sesi_birlestir(
                str(video), str(ses), str(cikti), logs.append, dikey_filtre=dikey.dikey_filtresi(),
            )
            self.assertTrue(ok, logs)
            bilgi = media._ffprobe_bilgi_al(str(cikti))
            self.assertEqual((1080, 1920), (bilgi["width"], bilgi["height"]))
            self.assertEqual(once, _sha(video), "render orijinali değiştirmemeli")
            self.assertTrue(any("SENKRONU" in m for m in logs))

    def test_kapak_karesi_teslim_kadrajiyla_ayni(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            video, kare = d / "giris.mp4", d / "kare.jpg"
            _uret_video(video)
            once = _sha(video)
            self.assertTrue(kapak_kare.kare_cikar(video, 1.0, kare, vf=dikey.dikey_filtresi()))
            self.assertEqual((1080, 1920), kapak_kare.Image.open(kare).size)
            self.assertEqual(once, _sha(video))

    def test_kapakli_render_kompozisyonu_bozmaz(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            video, ses, kare = d / "giris.mp4", d / "tts.wav", d / "kare.jpg"
            _uret_video(video)
            _uret_ses(ses)
            self.assertTrue(kapak_kare.kare_cikar(video, 1.0, kare, vf=dikey.dikey_filtresi()))
            bilgi = kapak_olustur(kare, "BU FİYAT", "Gerçek kullanım hesabı", "", d / "kapak.jpg", d / "katman.png")
            self.kapak = {"kapak_jpg": str(d / "kapak.jpg"), "katman_png": str(d / "katman.png"),
                          "genislik": bilgi["genislik"], "yukseklik": bilgi["yukseklik"]}
            cikti = d / "final.mp4"
            ok = media.video_ve_sesi_birlestir(
                str(video), str(ses), str(cikti), lambda m: None,
                kapak=self.kapak, dikey_filtre=dikey.dikey_filtresi(),
            )
            self.assertTrue(ok)
            cikti_bilgi = media._ffprobe_bilgi_al(str(cikti))
            self.assertEqual((1080, 1920), (cikti_bilgi["width"], cikti_bilgi["height"]))
            self.assertAlmostEqual(3.0, media.video_suresini_al(str(cikti)), delta=0.3)


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class WorkerKaynakAyrimiTests(unittest.TestCase):
    """worker: Gemini'ye analiz kopyası, pipeline'a orijinal gider."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.orijinal = self.d / "giris.mp4"
        self.orijinal.write_bytes(b"ORIJINAL-VERI" * 100)
        self.analiz = self.d / "analiz.mp4"
        self.analiz.write_bytes(b"KUCUK-ANALIZ" * 50)
        self.belgeler = []

    def tearDown(self):
        self.tmp.cleanup()

    def _calistir(self, analiz_donusu, dikey_beklenen):
        logger = _Log()
        result = {
            "final_video": str(self.d / "final.mp4"), "reels_aciklamasi": "Açıklama.",
            "reels_hashtagleri": ["otoxtra"], "threads_aciklamasi": "", "qa_pass": True,
            "kapak_basliklari": [],
        }
        (self.d / "final.mp4").write_bytes(b"final")

        def mesaj(text):
            if "pipeline başlatılıyor" in str(text):
                return {"result": {"message_id": 7}}
            return {"ok": True}

        with patch.object(worker, "send_message", side_effect=mesaj), \
             patch.object(worker, "edit_message", return_value={"ok": True}), \
             patch.object(worker, "send_video", return_value={"ok": True}), \
             patch.object(worker, "SmartRouter", return_value=object()), \
             patch.object(worker, "video_duration", return_value=12.0), \
             patch.object(worker, "_setup_env", return_value=(
                 {}, [], [], "dengeli", "dengeli", logger, lambda *a, **k: None)), \
             patch.object(worker, "analiz_kopyasi_olustur", return_value=analiz_donusu), \
             patch.object(worker, "pipeline_calistir", return_value=result) as pipeline, \
             patch.object(worker, "_telegram_video_boyutunu_dogrula_ve_sikistir", side_effect=lambda p, *a: p), \
             patch.object(worker, "_write_pipeline_result", side_effect=lambda doc, *a, **k: self.belgeler.append(doc)):
            worker.process(self.orijinal)
        kw = pipeline.call_args.kwargs
        self.assertEqual(str(self.orijinal), kw["temp_input_video"], "render kaynağı orijinal olmalı")
        self.assertEqual(12.0, kw["sure_saniye"])
        self.assertIs(kw["dikey_kompozisyon"], dikey_beklenen)
        return kw, logger

    def test_gemini_analiz_kopyasini_pipeline_orijinali_alir(self):
        kw, logger = self._calistir((str(self.analiz), {"dikey": True, "gerekli": True}), True)
        self.assertEqual(self.analiz.read_bytes(), kw["video_bytes"], "Gemini analiz kopyasını almalı")
        self.assertEqual("video/mp4", kw["mime_type"])
        self.assertIn("ÜRETİM KAYNAĞI: orijinal video", logger.metin())
        self.assertIn("GEMINI KAYNAĞI: analiz kopyası", logger.metin())

    def test_analiz_kopyasi_yoksa_gemini_orijinali_alir(self):
        kw, logger = self._calistir((None, {"dikey": False, "gerekli": False, "neden": "gerek yok"}), False)
        self.assertEqual(self.orijinal.read_bytes(), kw["video_bytes"])
        self.assertIn("GEMINI KAYNAĞI: orijinal video", logger.metin())


if __name__ == "__main__":
    unittest.main()


class _SahteMod:
    def result(self, *a, **k):
        return {}


class PipelineBaglantiTests(unittest.TestCase):
    """pipeline_calistir: dikey kompozisyon orijinal kaynağa bağlanıyor mu?"""

    def _akisi_calistir(self, dikey_kompozisyon, gemini_dosya_yolu=None):
        from core import pipeline as pl

        yakalanan = {}
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            wav = d / "tts.wav"
            wav.write_bytes(b"RIFF" + b"0" * 200)
            orijinal = str(d / "giris.mp4")

            def sahte_kapak(*a, **k):
                yakalanan["kapak_args"] = a
                yakalanan["kapak"] = k
                return None

            def sahte_render(*a, **k):
                yakalanan["render"] = {"args": a, "kw": k}
                return True

            qa_donus = ({}, "m", {}, {}, True, None, "DUO", str(wav), {}, {},
                        {"overall": "PASS"}, 0, "m", "m", True)
            with patch.object(pl, "_resolve_video_duration_strict", return_value=30.0), \
                 patch.object(pl, "_forensic_analiz_calistir",
                              side_effect=lambda *a, **k: yakalanan.update(forensic=k) or ({}, "m")), \
                 patch.object(pl, "_research_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_editorial_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_anlatim_modu_arka_planda", return_value=_SahteMod()), \
                 patch.object(pl, "_qa_regeneration_loop", return_value=qa_donus), \
                 patch.object(pl, "_kapak_basligini_sec_ve_uygula", side_effect=lambda *a, **k: {}), \
                 patch.object(pl, "kapak_hazirla", side_effect=sahte_kapak), \
                 patch.object(pl, "video_ve_sesi_birlestir", side_effect=sahte_render):
                pl.pipeline_calistir(
                    router=object(), video_bytes=b"ANALIZ", mime_type="video/mp4",
                    temp_input_video=orijinal, video_analiz_notlari="", metin_uretim_notlari="",
                    sure_saniye=30, icerik_tonu="dengeli", secilen_ses_ingilizce="Autonoe",
                    log_ekle=lambda m: None, dikey_kompozisyon=dikey_kompozisyon,
                    gemini_dosya_yolu=gemini_dosya_yolu,
                )
        return yakalanan, orijinal

    def test_kompozisyon_aktifken_render_ve_kapak_orijinali_kullanir(self):
        yakalanan, orijinal = self._akisi_calistir(True)
        self.assertEqual(orijinal, yakalanan["render"]["args"][0], "render orijinali okumalı")
        self.assertEqual(orijinal, yakalanan["kapak_args"][1], "kapak analysis copy yerine orijinali okumalı")
        self.assertEqual(dikey.dikey_filtresi(), yakalanan["render"]["kw"]["dikey_filtre"])
        self.assertEqual(dikey.dikey_filtresi(), yakalanan["kapak"]["kare_filtre"])

    def test_kompozisyon_kapaliyken_filtre_yok(self):
        yakalanan, orijinal = self._akisi_calistir(False)
        self.assertEqual(orijinal, yakalanan["render"]["args"][0])
        self.assertIsNone(yakalanan["render"]["kw"].get("dikey_filtre"))
        self.assertIsNone(yakalanan["kapak"]["kare_filtre"])

    def test_altyazi_klasoru_istisnada_temizlenir(self):
        """654e23e: render istisnasında altyazı klasörü finally ile silinir."""
        from core import pipeline as pl
        oncesi = {str(p) for p in Path(tempfile.gettempdir()).glob("altyazi_*")}
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            wav = d / "tts.wav"
            wav.write_bytes(b"RIFF" + b"0" * 200)
            orijinal = str(d / "giris.mp4")
            qa_donus = ({}, "m", {}, {}, True, None, "DUO", str(wav), {}, {},
                        {"overall": "PASS"}, 0, "m", "m", True)
            with patch.object(pl, "_resolve_video_duration_strict", return_value=30.0), \
                 patch.object(pl, "_forensic_analiz_calistir",
                              side_effect=lambda *a, **k: ({}, "m")), \
                 patch.object(pl, "_research_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_editorial_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_anlatim_modu_arka_planda", return_value=_SahteMod()), \
                 patch.object(pl, "_qa_regeneration_loop", return_value=qa_donus), \
                 patch.object(pl, "_kapak_basligini_sec_ve_uygula",
                              side_effect=lambda *a, **k: {}), \
                 patch.object(pl, "KAPAK_AKTIF", False), \
                 patch.object(pl, "video_ve_sesi_birlestir",
                              side_effect=RuntimeError("beklenmeyen render hatası")), \
                 patch.object(pl.tempfile, "mkdtemp", wraps=tempfile.mkdtemp) as mk:
                with self.assertRaises(RuntimeError):
                    pl.pipeline_calistir(
                        router=object(), video_bytes=b"ANALIZ", mime_type="video/mp4",
                        temp_input_video=orijinal, video_analiz_notlari="",
                        metin_uretim_notlari="", sure_saniye=30, icerik_tonu="dengeli",
                        secilen_ses_ingilizce="Autonoe", log_ekle=lambda m: None,
                        dikey_kompozisyon=True,
                    )
            acilan = [c for c in mk.call_args_list
                      if (c.kwargs.get("prefix") or "") == "altyazi_"]
            self.assertEqual(1, len(acilan),
                             "istisnadan önce altyazı klasörü açılmalı")
        kalan = {str(p) for p in Path(tempfile.gettempdir()).glob("altyazi_*")} - oncesi
        self.assertEqual(set(), kalan,
                         "istisnada altyazı geçici klasörü kalmamalı")


class AltyaziTutarliligiTests(unittest.TestCase):
    """§4: başlık/altyazı her zaman nihai 1080x1920 tuvale göre ölçülür.

    Farklı kaynak çözünürlükleri/ oranları ASS PlayRes'ini ve font ölçeğini
    etkilememeli: kompozisyon aktifken ve tuval kaynakta altyazı aynı
    (1080,1920) boyutuyla hazırlanır.
    """

    def _akis(self, dikey_kompozisyon, gercek_video=False):
        from core import pipeline as pl

        yakalanan = {}
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            wav = d / "tts.wav"
            wav.write_bytes(b"RIFF" + b"0" * 200)
            orijinal = d / "giris.mp4"
            if gercek_video:
                _uret_video(orijinal, boyut="1080x1920", sure=1, rate=30)
            else:
                orijinal.write_bytes(b"FAKE-VIDEO" * 10)
            qa_donus = ({}, "m", {}, {}, True, None, "DUO", str(wav), {}, {},
                        {"overall": "PASS"}, 0, "m", "m", True)
            with patch.object(pl, "_resolve_video_duration_strict", return_value=30.0), \
                 patch.object(pl, "_forensic_analiz_calistir",
                              return_value=({}, "m")), \
                 patch.object(pl, "_research_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_editorial_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_anlatim_modu_arka_planda",
                              return_value=_SahteMod()), \
                 patch.object(pl, "_qa_regeneration_loop", return_value=qa_donus), \
                 patch.object(pl, "_kapak_basligini_sec_ve_uygula",
                              side_effect=lambda *a, **k: {}), \
                 patch.object(pl, "kapak_hazirla", return_value=None), \
                 patch.object(pl, "video_ve_sesi_birlestir", return_value=True), \
                 patch.object(pl, "altyazi_hazirla", return_value=None) as alt:
                pl.pipeline_calistir(
                    router=object(), video_bytes=b"ANALIZ", mime_type="video/mp4",
                    temp_input_video=str(orijinal), video_analiz_notlari="",
                    metin_uretim_notlari="", sure_saniye=30, icerik_tonu="dengeli",
                    secilen_ses_ingilizce="Autonoe", log_ekle=lambda m: None,
                    dikey_kompozisyon=dikey_kompozisyon,
                )
                yakalanan["altyazi_cagrisi"] = alt.call_args
        return yakalanan

    def test_kompozisyon_aktifken_altyazi_1080x1920_ile_hazirlanir(self):
        c = self._akis(dikey_kompozisyon=True)["altyazi_cagrisi"]
        self.assertIsNotNone(c, "kompozisyon aktifken altyazı hazırlanmalı")
        self.assertEqual(1080, c.args[2], "ASS genişliği nihai tuvalden gelmeli")
        self.assertEqual(1920, c.args[3], "ASS yüksekliği nihai tuvalden gelmeli")

    @unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
    def test_tuval_kaynakta_altyazi_yine_1080x1920_ile_hazirlanir(self):
        """Kompozisyonsuz 1080x1920 kaynakta da ölçek aynı kalır."""
        c = self._akis(dikey_kompozisyon=False, gercek_video=True)["altyazi_cagrisi"]
        self.assertIsNotNone(c, "tuval kaynakta altyazı hazırlanmalı")
        self.assertEqual(1080, c.args[2])
        self.assertEqual(1920, c.args[3])


class GeminiKaynakYoluTests(unittest.TestCase):
    """Analiz kaynağının disk yolu pipeline'a geçiyor mu (Files API için)?"""

    def test_analiz_kaynagi_yolu_forensic_asamasina_gider(self):
        from core import pipeline as pl

        yakalanan = {}
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            wav = d / "tts.wav"
            wav.write_bytes(b"RIFF" + b"0" * 200)
            orijinal = str(d / "giris.mp4")
            kaynak = str(d / "analiz.mp4")
            qa_donus = ({}, "m", {}, {}, True, None, "DUO", str(wav), {}, {},
                        {"overall": "PASS"}, 0, "m", "m", True)
            with patch.object(pl, "_resolve_video_duration_strict", return_value=30.0), \
                 patch.object(pl, "_forensic_analiz_calistir",
                              side_effect=lambda *a, **k: yakalanan.update(forensic=k) or ({}, "m")), \
                 patch.object(pl, "_research_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_editorial_calistir", return_value=({}, "m")), \
                 patch.object(pl, "_anlatim_modu_arka_planda", return_value=_SahteMod()), \
                 patch.object(pl, "_qa_regeneration_loop", return_value=qa_donus), \
                 patch.object(pl, "_kapak_basligini_sec_ve_uygula", side_effect=lambda *a, **k: {}), \
                 patch.object(pl, "kapak_hazirla", return_value=None), \
                 patch.object(pl, "video_ve_sesi_birlestir", return_value=True):
                pl.pipeline_calistir(
                    router=object(), video_bytes=b"ANALIZ", mime_type="video/mp4",
                    temp_input_video=orijinal, video_analiz_notlari="", metin_uretim_notlari="",
                    sure_saniye=30, icerik_tonu="dengeli", secilen_ses_ingilizce="Autonoe",
                    log_ekle=lambda m: None, gemini_dosya_yolu=kaynak,
                )
        self.assertEqual(kaynak, yakalanan["forensic"]["dosya_yolu"],
                         "satır içi tavan aşılırsa Files API bu dosyayı yüklemeli")
