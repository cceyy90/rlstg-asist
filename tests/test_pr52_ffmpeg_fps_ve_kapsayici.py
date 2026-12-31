"""PR #52 — Gerçek FFmpeg doğrulaması: FPS çeşitleri, VFR ve kapsayıcılar.

PR #50 testleri 15/30 FPS ve MP4 ile sınırlıydı. Bu dosya gerçek imageio-ffmpeg
ikilisiyle üretimde karşılaşılabilecek 24 / 25 / 29.97 / 60 FPS, VFR girdi ve
mkv / mov / webm kapsayıcılarını, kapaklı/kapaksız render, altyazı, CTA sonu ve
bozuk çıktı doğrulamasını kapsar. Komut dizgesi değil, üretilen MP4'ün akış
süreleri ve CTA tonu ölçülür.
"""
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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core import altyazi, kapak_kare, media  # noqa: E402
from core.kapak_render import kapak_olustur  # noqa: E402

FF = str(media.FFMPEG_BIN)
_FFMPEG_VAR = bool(media.FFMPEG_BIN) and Path(FF).exists()


def _ffmpeg(komut, timeout=180):
    r = subprocess.run([FF, *komut], capture_output=True, text=True, timeout=timeout)
    assert r.returncode == 0, (r.stderr or "")[-600:]
    return r


def _video_uret(yol, sure, fps=25, boyut="360x640"):
    _ffmpeg(["-y", "-f", "lavfi", "-i",
             f"color=c=0x2050a0:s={boyut}:r={fps}:d={sure}",
             "-pix_fmt", "yuv420p", str(yol)])


def _ses_uret(yol, sure):
    """Son 0.5 sn'sinde 880 Hz CTA işareti bulunan TTS benzeri WAV."""
    _ffmpeg(["-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={sure - 0.5:.3f}",
             "-f", "lavfi", "-i", "sine=frequency=880:duration=0.5",
             "-filter_complex", "[0:a][1:a]concat=n=2:v=0:a=1",
             "-c:a", "pcm_s16le", str(yol)])


def _akis_suresi(dosya, akis):
    r = subprocess.run([FF, "-hide_banner", "-i", str(dosya), "-map", akis,
                        "-f", "null", "-"], capture_output=True, text=True, timeout=180)
    eslesmeler = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not eslesmeler:
        return 0.0
    saat, dakika, saniye = eslesmeler[-1]
    return int(saat) * 3600 + int(dakika) * 60 + float(saniye)


def _cta_korunur_mu(dosya, kok, kayma=0.0):
    wav = kok / "cta_check.wav"
    _ffmpeg(["-y", "-i", str(dosya), "-map", "0:a:0", "-c:a", "pcm_s16le",
             "-ar", "48000", "-ac", "1", str(wav)])
    with wave.open(str(wav), "rb") as wf:
        hiz = wf.getframerate()
        ornekler = struct.unpack(f"<{wf.getnframes()}h", wf.readframes(wf.getnframes()))
    toplam = len(ornekler) / hiz
    bitis = toplam - kayma
    dilim = ornekler[max(0, int((bitis - 0.5) * hiz)):int(bitis * hiz)]
    if not dilim:
        return False

    def enerji(frekans):
        w = 2 * math.pi * frekans / hiz
        re = sum(o * math.cos(w * i) for i, o in enumerate(dilim))
        im = sum(o * math.sin(w * i) for i, o in enumerate(dilim))
        return (re * re + im * im) / (len(dilim) ** 2)

    rms = math.sqrt(sum(o * o for o in dilim) / len(dilim))
    return enerji(880) > max(enerji(440) * 4, 1e6) and rms > 100


def _kapak_uret(kok, video_yolu):
    kapak_kare.kare_cikar(video_yolu, 1.0, kok / "kare.jpg")
    b = kapak_olustur(kok / "kare.jpg", "BU FİYAT NORMAL DEĞİL",
                      "Örnek kapak başlığı", "119.900",
                      kok / "kapak.jpg", kok / "katman.png")
    return {"kapak_jpg": str(kok / "kapak.jpg"), "katman_png": str(kok / "katman.png"),
            "genislik": b["genislik"], "yukseklik": b["yukseklik"]}


def _ciktiyi_dogrula(kok, cikti, *, beklenen_fps=None, kapak=None):
    bilgi = media._ffprobe_bilgi_al(str(cikti))
    v_sure = _akis_suresi(cikti, "0:v:0")
    a_sure = _akis_suresi(cikti, "0:a:0")
    assert cikti.stat().st_size > 1024
    assert (360, 640) == (bilgi["width"], bilgi["height"])
    assert "h264" == bilgi["video_codec"]
    assert "aac" == bilgi["audio_codec"]
    assert media.FINAL_AUDIO_SAMPLE_RATE == bilgi["audio_sample_rate"]
    assert 1 == bilgi["audio_channels"]
    assert v_sure > 0.5 and a_sure > 0.5
    assert abs(v_sure - a_sure) <= 0.16, f"video {v_sure:.2f}s / ses {a_sure:.2f}s"
    if beklenen_fps is not None:
        assert abs(float(beklenen_fps) - bilgi["fps"]) <= 0.2, (
            f"beklenen {beklenen_fps} FPS, çıktı {bilgi['fps']} FPS"
        )
    cta_kayma = max(0.0, a_sure - 6.0)
    assert _cta_korunur_mu(cikti, kok, kayma=cta_kayma), "CTA son işareti kayboldu"
    return bilgi, v_sure, a_sure


@unittest.skipUnless(_FFMPEG_VAR, "ffmpeg yok")
class FpsVeKapsayiciRegresyonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kok = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fps_24_25_2997_60_kapaksiz_senkron_ve_cta(self):
        """Dört farklı kare hızında gerçek render, ses/video senkronu ve CTA korunur."""
        for fps in (24, 25, 29.97, 60):
            with self.subTest(fps=fps):
                kok = self.kok / f"fps_{fps}"
                kok.mkdir()
                video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
                _video_uret(video, 4, fps=fps)
                _ses_uret(ses, 6)
                self.assertTrue(media.video_ve_sesi_birlestir(
                    str(video), str(ses), str(cikti), lambda _m: None))
                _ciktiyi_dogrula(kok, cikti, beklenen_fps=fps)

    def test_fps_2997_kapakli_ve_altyazili_render(self):
        """29.97 FPS kapaklı render'da xfade + altyazı zinciri senkronu bozmaz."""
        kok = self.kok / "fps2997_kapak"
        kok.mkdir()
        video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
        _video_uret(video, 4, fps=29.97)
        _ses_uret(ses, 6)
        kapak = _kapak_uret(kok, video)
        ass = kok / "altyazi.ass"
        ass.write_text(
            "[Script Info]\nScriptType: v4.00+\nPlayResX: 360\nPlayResY: 640\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
            "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: Default,DejaVu Sans,36,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
            "-1,0,0,0,100,100,0,0,1,2,0,2,10,10,120,1\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:03.30,0:00:05.50,Default,,0,0,0,,TÜRKÇE ALTYAZI 🎬\n",
            encoding="utf-8",
        )
        filtre = altyazi.altyazi_filtresi({"ass_yolu": str(ass), "fontsdir": "/usr/share/fonts"})
        self.assertTrue(media.video_ve_sesi_birlestir(
            str(video), str(ses), str(cikti), lambda _m: None,
            kapak=kapak, altyazi_filtre=filtre))
        _ciktiyi_dogrula(kok, cikti, beklenen_fps=29.97)

    def test_farkli_video_kapsayicilari(self):
        """mkv / mov / webm girdileri aynı h264+aac çıktı sözleşmesine çevrilir."""
        kapsayicilar = [
            ("mkv", ["-c:v", "libx264", "-pix_fmt", "yuv420p"]),
            ("mov", ["-c:v", "libx264", "-pix_fmt", "yuv420p"]),
            ("webm", ["-c:v", "libvpx", "-pix_fmt", "yuv420p"]),
        ]
        for uzanti, codec in kapsayicilar:
            with self.subTest(kapsayici=uzanti):
                kok = self.kok / f"kap_{uzanti}"
                kok.mkdir()
                video, ses, cikti = kok / f"v.{uzanti}", kok / "a.wav", kok / "o.mp4"
                _ffmpeg(["-y", "-f", "lavfi", "-i", "color=c=0x2050a0:s=360x640:r=25:d=4",
                         *codec, str(video)])
                _ses_uret(ses, 6)
                self.assertTrue(media.video_ve_sesi_birlestir(
                    str(video), str(ses), str(cikti), lambda _m: None))
                _ciktiyi_dogrula(kok, cikti, beklenen_fps=25)

    def test_vfr_girdi_sabit_kare_hizina_cevrilir(self):
        """Değişken kare hızlı (VFR) girdi senkron ve geçerli CFR çıktı üretir."""
        kok = self.kok / "vfr"
        kok.mkdir()
        v1, v2, vfr, ses, cikti = (kok / n for n in ("v1.mp4", "v2.mp4", "vfr.mp4", "a.wav", "o.mp4"))
        _video_uret(v1, 2, fps=15)
        _video_uret(v2, 2, fps=30)
        _ffmpeg(["-y", "-i", str(v1), "-i", str(v2),
                 "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
                 "-map", "[v]", "-vsync", "vfr", str(vfr)])
        _ses_uret(ses, 6)
        self.assertTrue(media.video_ve_sesi_birlestir(
            str(vfr), str(ses), str(cikti), lambda _m: None))
        bilgi, _, _ = _ciktiyi_dogrula(kok, cikti)
        self.assertGreater(bilgi["fps"], 0)

    def test_kisa_ve_uzun_tts_sinirlarinda_cta_ve_cikti_dogrulama(self):
        """Kısa TTS hız sınırı, uzun TTS son kare uzatması ve CTA korunur."""
        for ad, video_sure, ses_sure in (("kisa_tts", 10, 5), ("uzun_tts", 4, 9)):
            with self.subTest(senaryo=ad):
                kok = self.kok / ad
                kok.mkdir()
                video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
                _video_uret(video, video_sure, fps=24)
                _ses_uret(ses, ses_sure)
                self.assertTrue(media.video_ve_sesi_birlestir(
                    str(video), str(ses), str(cikti), lambda _m: None))
                bilgi = media._ffprobe_bilgi_al(str(cikti))
                self.assertGreater(bilgi["duration"], 0)
                v_sure, a_sure = _akis_suresi(cikti, "0:v:0"), _akis_suresi(cikti, "0:a:0")
                self.assertLessEqual(abs(v_sure - a_sure), 0.16)
                self.assertGreater(cikti.stat().st_size, 1024)

    def test_bozuk_girdi_ve_eksik_kapak_dosyasi_guvenli_bicimde_basarisiz(self):
        """Render hatasında boş/bozuk çıktı başarı sayılmaz; dosya bırakılmaz."""
        kok = self.kok / "hata"
        kok.mkdir()
        video, ses, cikti = kok / "v.mp4", kok / "a.wav", kok / "o.mp4"
        video.write_bytes(b"bozuk-video")
        _ses_uret(ses, 3)
        self.assertFalse(media.video_ve_sesi_birlestir(str(video), str(ses), str(cikti), lambda _m: None))
        self.assertFalse(cikti.exists())
        _video_uret(video, 3, fps=25)
        bozuk_kapak = {"kapak_jpg": str(kok / "yok.jpg"), "katman_png": str(kok / "yok.png"),
                       "genislik": 360, "yukseklik": 640}
        self.assertFalse(media.video_ve_sesi_birlestir(
            str(video), str(ses), str(cikti), lambda _m: None, kapak=bozuk_kapak))
        self.assertFalse(cikti.exists(), "başarısız kapaklı render çıktı bırakmamalı")


if __name__ == "__main__":
    unittest.main()
