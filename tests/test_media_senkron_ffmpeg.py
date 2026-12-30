"""PR #50: Gerçek FFmpeg çıktısıyla video/TTS senkronizasyonu ve CTA koruması.

Bu testler yalnızca komut dizgesini denetlemez; ffmpeg ile üretilen gerçek
MP4'ün video/akış sürelerini, FPS'ini, ses örneklemesini ve CTA işaretinin
(son 0.5 sn'deki 880 Hz ton) çıktıda korunup korunmadığını ölçer.

CI'daki imageio-ffmpeg paketinde ffprobe bulunmadığı için akış süreleri
`ffmpeg -i <çıktı> -map <akış> -f null -` decode süresinden okunur; medya
bilgileri `core.media._ffprobe_bilgi_al` (gerekirse ffmpeg -i stderr yedeği)
üzerinden alınır.
"""
import hashlib
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import altyazi, dikey, kapak_kare, media
from core.kapak_render import kapak_olustur

FF = str(media.FFMPEG_BIN)
_FFMPEG_VAR = bool(media.FFMPEG_BIN) and Path(FF).exists()


def _ffmpeg(komut, timeout=180):
    r = subprocess.run([FF, *komut], capture_output=True, text=True, timeout=timeout)
    assert r.returncode == 0, (r.stderr or "")[-600:]
    return r


def _video_uret(yol, sure, fps=15, boyut="360x640"):
    """CFR renk kaynağı: hızlı ve kararlı kare zamanlaması."""
    _ffmpeg(["-y", "-f", "lavfi", "-i",
             f"color=c=0x2050a0:s={boyut}:r={fps}:d={sure}",
             "-pix_fmt", "yuv420p", str(yol)])


def _ses_uret(yol, sure, cta_isareti=True):
    """TTS benzeri WAV: ana ton 440 Hz, son 0.5 sn CTA işareti 880 Hz."""
    if cta_isareti and sure > 1.0:
        _ffmpeg(["-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={sure - 0.5:.3f}",
                 "-f", "lavfi", "-i", "sine=frequency=880:duration=0.5",
                 "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1",
                 "-c:a", "pcm_s16le", str(yol)])
    else:
        _ffmpeg(["-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={sure}",
                 "-c:a", "pcm_s16le", str(yol)])


def _akis_suresi(dosya, akis):
    """Akışı decode edip son time= değerinden gerçek süreyi okur (ffprobe gerekmez)."""
    r = subprocess.run([FF, "-hide_banner", "-i", str(dosya), "-map", akis,
                        "-f", "null", "-"], capture_output=True, text=True, timeout=180)
    eslesmeler = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not eslesmeler:
        return 0.0
    saat, dakika, saniye = eslesmeler[-1]
    return int(saat) * 3600 + int(dakika) * 60 + float(saniye)


def _son_pencere_cta_enerjisi(dosya, kok, pencere=(0.5, 0.0)):
    """Çıktı sesinin son (veya belirtilen) penceresinde 880 Hz / 440 Hz oranı.

    pencere=(uzunluk, sondan_kayma): örn. (0.5, 0.0) son 0.5 sn;
    ses +apad ile uzatıldıysa CTA'sını içeren aralık için kayma verilir.
    """
    wav = kok / "cikti_ses.wav"
    _ffmpeg(["-y", "-i", str(dosya), "-map", "0:a:0", "-c:a", "pcm_s16le",
             "-ar", "48000", "-ac", "1", str(wav)])
    with wave.open(str(wav), "rb") as wf:
        hiz = wf.getframerate()
        veri = wf.readframes(wf.getnframes())
    ornekler = struct.unpack(f"<{len(veri) // 2}h", veri)
    toplam = len(ornekler) / hiz
    uzunluk, kayma = pencere
    bitis = toplam - kayma
    baslangic = max(0.0, bitis - uzunluk)
    dilim = ornekler[int(baslangic * hiz):int(bitis * hiz)]
    if not dilim:
        return {"e880": 0.0, "e440": 0.0, "rms": 0.0, "cta_var": False, "sure": toplam}

    def enerji(frekans):
        w = 2 * math.pi * frekans / hiz
        re = sum(o * math.cos(w * i) for i, o in enumerate(dilim))
        im = sum(o * math.sin(w * i) for i, o in enumerate(dilim))
        return (re * re + im * im) / (len(dilim) ** 2)

    e880, e440 = enerji(880), enerji(440)
    rms = math.sqrt(sum(o * o for o in dilim) / len(dilim))
    return {"e880": e880, "e440": e440, "rms": rms,
            "cta_var": e880 > max(e440 * 4, 1e6) and rms > 100, "sure": toplam}


def _kapak_uret(kok, video_yolu):
    kapak_kare.kare_cikar(video_yolu, 1.0, kok / "kare.jpg")
    b = kapak_olustur(kok / "kare.jpg", "BU FİYAT NORMAL DEĞİL",
                      "Çin'de 119.900 Yuan'a satılıyor", "119.900 Yuan",
                      kok / "kapak.jpg", kok / "katman.png")
    return {"kapak_jpg": str(kok / "kapak.jpg"), "katman_png": str(kok / "katman.png"),
            "genislik": b["genislik"], "yukseklik": b["yukseklik"]}


@unittest.skipUnless(_FFMPEG_VAR, "ffmpeg yok")
class GerçekFfmpegSenkronTests(unittest.TestCase):
    """Sekiz gerçek senaryoda video/ses akışları ve CTA işareti doğrulanır."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kok = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _senaryo(self, no, video_sure, ses_sure, kapak=False, fps=15):
        kok = self.kok / f"s{no}"
        kok.mkdir()
        video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
        _video_uret(video, video_sure, fps=fps)
        _ses_uret(ses, ses_sure)
        kapak_arg = _kapak_uret(kok, video) if kapak else None
        logs = []
        self.assertTrue(media.video_ve_sesi_birlestir(
            str(video), str(ses), str(cikti), logs.append, kapak=kapak_arg), logs)
        bilgi = media._ffprobe_bilgi_al(str(cikti))
        v_sure = _akis_suresi(cikti, "0:v:0")
        a_sure = _akis_suresi(cikti, "0:a:0")
        self.assertGreater(v_sure, 0.5, "video akışı boş")
        self.assertGreater(a_sure, 0.5, "ses akışı boş")
        self.assertEqual((360, 640), (bilgi["width"], bilgi["height"]))
        self.assertEqual("h264", bilgi["video_codec"])
        self.assertEqual("aac", bilgi["audio_codec"])
        self.assertEqual(media.FINAL_AUDIO_SAMPLE_RATE, bilgi["audio_sample_rate"])
        self.assertEqual(1, bilgi["audio_channels"])
        self.assertAlmostEqual(float(fps), bilgi["fps"], delta=0.2)
        self.assertGreater(cikti.stat().st_size, 1024)
        # Sesin doğal bitişi (CTA) korunmalı; video ses kuyruğundan erken bitmemeli.
        self.assertAlmostEqual(v_sure, a_sure, delta=0.16,
                               msg=f"senaryo {no}: video {v_sure:.2f}s / ses {a_sure:.2f}s")
        cta_kayma = max(0.0, a_sure - ses_sure)
        cta = _son_pencere_cta_enerjisi(cikti, kok, pencere=(0.5, cta_kayma))
        self.assertTrue(cta["cta_var"], f"senaryo {no}: CTA işareti kayboldu {cta}")
        return logs, v_sure, a_sure

    def test_senaryo_1_video_uzun_tts_kisa(self):
        logs, _, a = self._senaryo(1, 30, 20)
        self.assertAlmostEqual(20.0, a, delta=0.15)
        self.assertTrue(any("1.500x" in l for l in logs))

    def test_senaryo_2_video_kisa_tts_uzun(self):
        logs, _, a = self._senaryo(2, 20, 30)
        self.assertAlmostEqual(30.0, a, delta=0.15)
        self.assertTrue(any("0.667x" in l for l in logs))

    def test_senaryo_3_sureler_esit(self):
        logs, _, a = self._senaryo(3, 30, 30)
        self.assertAlmostEqual(30.0, a, delta=0.15)
        self.assertTrue(any("1.000x (1:1)" in l for l in logs))

    def test_senaryo_4_tts_cok_kisa_apad_ve_cta_korunur(self):
        logs, v, a = self._senaryo(4, 15, 5)
        # Hızlandırma sınırı 1.5x: 10 sn çıktı, son 5 sn sessizlik (+apad);
        # CTA 4.5-5.0 sn aralığında duyulmaya devam eder.
        self.assertAlmostEqual(10.0, v, delta=0.15)
        self.assertAlmostEqual(10.0, a, delta=0.15)
        self.assertTrue(any("hızlandırma sınırı" in l for l in logs))

    def test_senaryo_5_video_15_tts_25(self):
        _, _, a = self._senaryo(5, 15, 25)
        self.assertAlmostEqual(25.0, a, delta=0.15)

    def test_senaryo_6_video_20_tts_35(self):
        _, _, a = self._senaryo(6, 20, 35)
        self.assertAlmostEqual(35.0, a, delta=0.15)

    def test_senaryo_7_cta_son_kelime_korunur(self):
        _, _, a = self._senaryo(7, 30, 30)
        self.assertAlmostEqual(30.0, a, delta=0.15)

    def test_senaryo_8_kapakli_uzun_tts_son_kare_uzatma(self):
        logs, v, a = self._senaryo(8, 6, 14, kapak=True)
        self.assertAlmostEqual(14.0, a, delta=0.15)
        self.assertAlmostEqual(14.0, v, delta=0.16)
        self.assertTrue(any("son kare dondurularak" in l for l in logs))

    def test_tpad_kapaksiz_video_ses_esitligi_ve_dondurulmus_kare(self):
        """6 sn video + 14 sn TTS: yavaşlatma clamp'i + tpad.

        Eski davranışta tpad setpts'ten sonra uygulandığı için video 12 sn'de
        biter, ses 14 sn sürerdi; artık son kare gerçekten klonlanır.
        """
        kok = self.kok / "tpad"
        kok.mkdir()
        video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
        _video_uret(video, 6)
        _ses_uret(ses, 14)
        logs = []
        self.assertTrue(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), logs.append))
        self.assertTrue(any("son kare dondurularak" in l for l in logs))
        v_sure, a_sure = _akis_suresi(cikti, "0:v:0"), _akis_suresi(cikti, "0:a:0")
        self.assertGreaterEqual(v_sure, 13.8, f"son kare uzatması uygulanmadı: {v_sure:.2f}s")
        self.assertAlmostEqual(v_sure, a_sure, delta=0.16)
        self.assertTrue(_son_pencere_cta_enerjisi(cikti, kok)["cta_var"])
        # Uzatma bölümündeki iki kare birbirinin aynısı (donmuş son kare).
        anahtarlar = []
        for t in (13.0, 13.6):
            kare = kok / f"kare_{t}.png"
            _ffmpeg(["-y", "-ss", str(t), "-i", str(cikti), "-frames:v", "1", str(kare)])
            anahtarlar.append(hashlib.md5(kare.read_bytes()).hexdigest())
        self.assertEqual(anahtarlar[0], anahtarlar[1], "son kare dondurulmadı")

    def test_fps_30_kapakli_ve_kapaksiz_tutarli(self):
        for kapak in (False, True):
            with self.subTest(kapak=kapak):
                kok = self.kok / f"fps30_{kapak}"
                kok.mkdir()
                video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
                _video_uret(video, 10, fps=30)
                _ses_uret(ses, 14)
                kapak_arg = _kapak_uret(kok, video) if kapak else None
                self.assertTrue(media.video_ve_sesi_birlestir(
                    str(video), str(ses), str(cikti), lambda m: None, kapak=kapak_arg))
                bilgi = media._ffprobe_bilgi_al(str(cikti))
                self.assertAlmostEqual(30.0, bilgi["fps"], delta=0.2)
                self.assertAlmostEqual(_akis_suresi(cikti, "0:v:0"),
                                       _akis_suresi(cikti, "0:a:0"), delta=0.16)

    def test_altyazi_nihai_zaman_cizelgesinde_calisir(self):
        """Altyazı filtresi hız/setpts ve kapak xfade sonrası zincire eklenir."""
        ass = self.kok / "test.ass"
        ass.write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 360\nPlayResY: 640\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
            "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,DejaVu Sans,40,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
            "-1,0,0,0,100,100,0,0,1,2,0,2,10,10,120,1\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:03.20,0:00:10.00,Default,,0,0,0,,CTA TEST\n",
            encoding="utf-8",
        )
        filtre = altyazi.altyazi_filtresi({"ass_yolu": str(ass), "fontsdir": "/usr/share/fonts"})
        for etiket, ek in (("kapaksiz", {}), ("dikey", {"dikey_filtre": dikey.dikey_filtresi(360)})):
            kok = self.kok / f"altyazi_{etiket}"
            kok.mkdir()
            video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
            _video_uret(video, 10)
            _ses_uret(ses, 14)
            self.assertTrue(media.video_ve_sesi_birlestir(
                str(video), str(ses), str(cikti), lambda m: None,
                altyazi_filtre=filtre, **ek))
            self.assertAlmostEqual(14.0, _akis_suresi(cikti, "0:v:0"), delta=0.16)
        # Kapaklı komutta altyazı xfade SONRASINA bağlanır (başlıkla üst üste gelmez).
        komut = media._kapakli_senkron_komutu("v.mp4", "a.wav", "o.mp4", "setpts=PTS/1",
                                              14.0, 15.0,
                                              {"kapak_jpg": "k.jpg", "katman_png": "k.png",
                                               "genislik": 360, "yukseklik": 640},
                                              altyazi_filtre=filtre)
        filtre_metni = komut[komut.index("-filter_complex") + 1]
        self.assertIn(f"[vxf];[vxf]{filtre}[vout]", filtre_metni)
        self.assertLess(filtre_metni.index("xfade="), filtre_metni.index("subtitles="))
        self.assertAlmostEqual(media.kapak_yazi_bitis_saniyesi(), 3.2)


class SenkronSinirVeHataTests(unittest.TestCase):
    """Süre/hız sınırları, tpad ölçeği ve FFmpeg hata yönetimi."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kok = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _bilgi(**uzerine):
        temel = {"width": 0, "height": 0, "fps": 0.0, "fps_rational": "", "duration": 0.0,
                 "video_bitrate": 0, "audio_sample_rate": 0, "audio_channels": 0,
                 "audio_bitrate": 0, "audio_codec": "", "video_codec": ""}
        temel.update(uzerine)
        return temel

    def _call(self, video_sure, ses_sure, kapak=None, **ek):
        video, ses, cikti = self.kok / "v.mp4", self.kok / "a.wav", self.kok / "o.mp4"
        video.write_bytes(b"video")
        ses.write_bytes(b"wav")
        bilgiler = {
            str(video): self._bilgi(duration=video_sure, width=360, height=640, fps=30.0,
                                    video_codec="h264"),
            str(ses): self._bilgi(duration=ses_sure, audio_sample_rate=48000,
                                  audio_channels=1, audio_codec="pcm_s16le"),
            str(cikti): self._bilgi(duration=max(video_sure, ses_sure), width=360, height=640,
                                    fps=30.0, audio_sample_rate=48000, video_codec="h264"),
        }
        logs = []
        komutlar = []

        def sahte_render(*a, **k):
            cikti.write_bytes(b"rendered")
            return SimpleNamespace(returncode=0, stderr="")

        with patch("core.media._ffprobe_bilgi_al", side_effect=lambda p: bilgiler.get(p, {})), \
             patch("core.media._kapakli_senkron_komutu" if kapak else "core.media._senkron_komutu",
                   side_effect=lambda *a, **k: (komutlar.append((a, k)) or ["ffmpeg"])), \
             patch("core.media.subprocess.run", side_effect=sahte_render):
            ok = media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti),
                                               logs.append, kapak=kapak, **ek)
        return ok, logs, komutlar[0][0] if komutlar else None

    def test_sozlesme_sinirlari_ve_tpad_olcegi(self):
        self.assertEqual(1.50, media.MAKS_VIDEO_HIZLANDIRMA)
        self.assertEqual(0.50, media.MIN_VIDEO_YAVASLATMA)
        self.assertEqual(8.0, media.MAKS_DONDURULMUS_UZATMA)
        self.assertEqual(48000, media.FINAL_AUDIO_SAMPLE_RATE)
        self.assertEqual("192k", media.FINAL_AUDIO_BITRATE)
        # 6 sn video + 14 sn TTS → clamp 0.5x, kuyruk 2.0 sn; tpad setpts'ten
        # ÖNCE ve girdi hızıyla ölçeklenmiş süreyle (2.5 × 0.5 = 1.25 sn) gelmeli.
        ok, logs, arg = self._call(6.0, 14.0)
        self.assertTrue(ok)
        vf = arg[3]
        self.assertLess(vf.index("tpad="), vf.index("setpts="),
                        "tpad setpts'ten önce gelmeli")
        self.assertIn("stop_duration=1.250", vf)
        self.assertIn("setpts=PTS/0.50000000", vf)
        self.assertEqual(14.0, arg[4])
        self.assertTrue(any("son kare dondurularak" in l for l in logs))

    def test_kapakli_tpad_hedef_sure_ve_ek_sure(self):
        kapak = {"enabled": True}
        ok, logs, arg = self._call(6.0, 14.0, kapak=kapak)
        self.assertTrue(ok)
        self.assertEqual(14.0, arg[4])
        self.assertIn("stop_duration=1.050", arg[3])  # (1.6 + 0.5) × 0.5
        self.assertTrue(any("Kapak sekansı" in l for l in logs))

    def test_uzun_kuyruk_sinir_asildiginda_tpad_yok_ve_acik_uyari(self):
        ok, logs, arg = self._call(6.0, 30.0)
        self.assertTrue(ok)
        self.assertNotIn("tpad=", arg[3])
        self.assertTrue(any("kesilecek" in l for l in logs))
        self.assertFalse(any("son kare dondurularak" in l for l in logs))

    def test_kisa_tts_hizlandirma_siniri(self):
        ok, logs, arg = self._call(30.0, 5.0)
        self.assertTrue(ok)
        self.assertIn("setpts=PTS/1.50000000", arg[3])
        self.assertNotIn("tpad=", arg[3])
        self.assertEqual(20.0, arg[4])
        self.assertTrue(any("hızlandırma sınırı" in l for l in logs))

    def test_kapak_cok_kisa_seste_kapaksiza_duser(self):
        ok, logs, arg = self._call(10.0, 0.6, kapak={"enabled": True})
        self.assertTrue(ok)
        self.assertTrue(any("kapaksız render" in l for l in logs))

    def test_ffmpeg_basarisiz_cikis_kodu(self):
        video, ses, cikti = self.kok / "v.mp4", self.kok / "a.wav", self.kok / "o.mp4"
        for p in (video, ses):
            p.write_bytes(b"x")
        bilgi = self._bilgi(duration=10.0, width=360, height=640, fps=30.0,
                            audio_sample_rate=48000, video_codec="h264")
        with patch("core.media._ffprobe_bilgi_al", return_value=bilgi), \
             patch("core.media.subprocess.run",
                   return_value=SimpleNamespace(returncode=1, stderr="ffmpeg hata")):
            self.assertFalse(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), lambda m: None))

    def test_ffmpeg_timeout(self):
        video, ses, cikti = self.kok / "v.mp4", self.kok / "a.wav", self.kok / "o.mp4"
        for p in (video, ses):
            p.write_bytes(b"x")
        bilgi = self._bilgi(duration=10.0, width=360, height=640, fps=30.0,
                            audio_sample_rate=48000, video_codec="h264")
        with patch("core.media._ffprobe_bilgi_al", return_value=bilgi), \
             patch("core.media.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 600)):
            self.assertFalse(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), lambda m: None))

    def test_gecersiz_cikti_basarili_sayilmaz(self):
        video, ses, cikti = self.kok / "v.mp4", self.kok / "a.wav", self.kok / "o.mp4"
        for p in (video, ses):
            p.write_bytes(b"x")
        cikti.write_bytes(b"bozuk-cikti")
        def bozuk_probe(p):
            return self._bilgi(duration=0.0 if p == str(cikti) else 10.0,
                               width=360, height=640, fps=30.0,
                               audio_sample_rate=48000,
                               video_codec="" if p == str(cikti) else "h264")

        with patch("core.media._ffprobe_bilgi_al", side_effect=bozuk_probe), \
             patch("core.media.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stderr="")):
            self.assertFalse(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), lambda m: None))

    @unittest.skipUnless(_FFMPEG_VAR, "ffmpeg yok")
    def test_gecersiz_video_ve_ses_dosyasi(self):
        video, ses, cikti = self.kok / "v.mp4", self.kok / "a.wav", self.kok / "o.mp4"
        video.write_bytes(b"gecersiz video")
        _ses_uret(ses, 3)
        self.assertFalse(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), lambda m: None))
        self.assertFalse(cikti.exists())
        _video_uret(video, 3)
        ses.write_bytes(b"gecersiz ses")
        self.assertFalse(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), lambda m: None))
        self.assertFalse(cikti.exists())


if __name__ == "__main__":
    unittest.main()
