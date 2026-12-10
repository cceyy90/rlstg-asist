"""Kapak karesi seçimi + kapak görseli render testleri (ağ yok, gerçek ffmpeg/Pillow)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from PIL import Image, ImageDraw, ImageFilter, ImageStat

from core import kapak_kare, kapak_render, media
from core.router import SmartRouter


def _ffmpeg_var():
    return bool(media.FFMPEG_BIN) and Path(str(media.FFMPEG_BIN)).exists()


def _kare(yol, w=1080, h=1920, renk=(90, 140, 200)):
    im = Image.new("RGB", (w, h), renk)
    d = ImageDraw.Draw(im)
    for i in range(0, w, 40):
        d.line([(i, 0), (i, h)], fill=(20, 30, 40), width=3)
    im.save(yol, quality=92)
    return yol


class AdayZamanTests(unittest.TestCase):
    def test_baş_son_haric_ve_sirali(self):
        z = kapak_kare.aday_zamanlari(30)
        self.assertEqual(sorted(z), z)
        self.assertGreaterEqual(z[0], 1.0)
        self.assertLess(z[-1], 30)
        self.assertEqual(kapak_kare.ADAY_ADEDI, len(z))

    def test_ipucu_korunur_ve_cevresine_aday_eklenir(self):
        z = kapak_kare.aday_zamanlari(30, ipucu=12.3)
        self.assertIn(12.3, z)
        self.assertIn(11.9, z)
        self.assertIn(12.7, z)

    def test_gecersiz_girdi_guvenli(self):
        self.assertEqual([0.0], kapak_kare.aday_zamanlari(0))
        self.assertEqual([0.0], kapak_kare.aday_zamanlari("x"))
        self.assertTrue(kapak_kare.aday_zamanlari(2, ipucu=99))


class KaliteTests(unittest.TestCase):
    def test_bulanik_kare_daha_dusuk_keskinlik(self):
        with tempfile.TemporaryDirectory() as d:
            net = _kare(Path(d) / "net.jpg", 540, 960)
            bulanik = Path(d) / "bulanik.jpg"
            Image.open(net).filter(ImageFilter.GaussianBlur(6)).save(bulanik)
            kn, kb = kapak_kare.kare_kalitesi(net), kapak_kare.kare_kalitesi(bulanik)
            self.assertGreater(kn["keskinlik"], kb["keskinlik"] * 3)
            self.assertLess(kb["keskinlik"], 0.15 * kn["keskinlik"],
                            "bariz bulanık kare en net adayın %15 eşiğinin altında kalmalı")
            azami = kn["keskinlik"]
            self.assertGreater(kapak_kare.yerel_skor(kn, azami), kapak_kare.yerel_skor(kb, azami))

    def test_siyah_ve_patlak_beyaz_kare_pozlama_cezasi(self):
        with tempfile.TemporaryDirectory() as d:
            siyah = Path(d) / "s.jpg"
            beyaz = Path(d) / "b.jpg"
            Image.new("RGB", (300, 500), (0, 0, 0)).save(siyah)
            Image.new("RGB", (300, 500), (255, 255, 255)).save(beyaz)
            self.assertLess(kapak_kare.kare_kalitesi(siyah)["parlaklik"], 18)
            self.assertEqual(0.0, kapak_kare.kare_kalitesi(siyah)["pozlama"])
            self.assertEqual(0.0, kapak_kare.kare_kalitesi(beyaz)["pozlama"])


class SecimTests(unittest.TestCase):
    def _adaylar(self):
        return [
            {"id": 0, "saniye": 2.0, "yerel_skor": 0.9},
            {"id": 1, "saniye": 5.0, "yerel_skor": 0.5},
            {"id": 2, "saniye": 9.0, "yerel_skor": 0.6},
        ]

    def _p(self, kare, o=8, u=8, k=8, ks=8, poz=8, b=8):
        return {"kare": kare, "ozne_netligi": o, "ust_alan_temizligi": u, "kompozisyon": k,
                "keskinlik": ks, "pozlama": poz, "baslik_uyumu": b, "gerekce": "x"}

    def test_model_secimi_kapidan_geciyorsa_korunur(self):
        state = {"degerlendirmeler": [self._p(0), self._p(1, o=10), self._p(2)], "secilen_kare": 1}
        secilen, _l, kaynak = kapak_kare.secimi_coz(state, self._adaylar())
        self.assertEqual((1, "model"), (secilen["id"], kaynak))

    def test_ust_alani_dolu_kare_secilemez(self):
        state = {"degerlendirmeler": [self._p(0, u=2, o=10), self._p(1, u=9), self._p(2, u=8)], "secilen_kare": 0}
        secilen, _l, kaynak = kapak_kare.secimi_coz(state, self._adaylar())
        self.assertNotEqual(0, secilen["id"])
        self.assertEqual("skor", kaynak)

    def test_bulanik_kare_secilemez(self):
        state = {"degerlendirmeler": [self._p(0, ks=1), self._p(1, ks=2), self._p(2, ks=9)], "secilen_kare": 0}
        self.assertEqual(2, kapak_kare.secimi_coz(state, self._adaylar())[0]["id"])

    def test_kapanmis_ozne_ve_asiri_pozlama_kapidan_gecemez(self):
        state = {
            "degerlendirmeler": [
                self._p(0, o=2),
                self._p(1, poz=2),
                self._p(2),
            ],
            "secilen_kare": 0,
        }
        secilen, _liste, kaynak = kapak_kare.secimi_coz(state, self._adaylar())
        self.assertEqual((2, "skor"), (secilen["id"], kaynak))

    def test_hic_kapidan_gecen_yoksa_yerel_en_iyi_ve_ipucu_bonusu(self):
        state = {"degerlendirmeler": [self._p(0, u=1), self._p(1, u=1)], "secilen_kare": 0}
        secilen, _l, kaynak = kapak_kare.secimi_coz(state, self._adaylar())
        self.assertEqual((0, "yerel"), (secilen["id"], kaynak))
        # İpucu 9. saniyedeyse 2 numaralı (0.6+0.15 < 0.9) yine 0 kazanır; 5. sn ipucu 1'i yükseltir.
        self.assertEqual(1, kapak_kare.yerel_en_iyi([{"id": 0, "saniye": 2, "yerel_skor": 0.5}, {"id": 1, "saniye": 5, "yerel_skor": 0.45}], ipucu=5.2)["id"])

    def test_bos_ve_gecersiz_cikti_guvenli(self):
        self.assertEqual("yerel", kapak_kare.secimi_coz({}, self._adaylar())[2])
        state = {"degerlendirmeler": [self._p(77)], "secilen_kare": "x"}
        self.assertEqual("yerel", kapak_kare.secimi_coz(state, self._adaylar())[2])


@unittest.skipUnless(_ffmpeg_var(), "ffmpeg yok")
class FfmpegKareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kok = Path(self.tmp.name)
        self.video = self.kok / "v.mp4"
        subprocess.run([str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i",
                        "testsrc2=duration=6:size=360x640:rate=15", "-pix_fmt", "yuv420p", str(self.video)],
                       capture_output=True, timeout=60)

    def tearDown(self):
        self.tmp.cleanup()

    def test_adaylar_hazirlanir_sirali_ve_idli(self):
        logs = []
        adaylar = kapak_kare.adaylari_hazirla(self.video, 6.0, 3.0, self.kok / "a", logs.append)
        self.assertTrue(2 <= len(adaylar) <= kapak_kare.GEMINI_ADAY_MAX)
        self.assertEqual(list(range(len(adaylar))), [a["id"] for a in adaylar])
        self.assertEqual(sorted(a["saniye"] for a in adaylar), [a["saniye"] for a in adaylar])
        self.assertTrue(all(Path(a["yol"]).exists() for a in adaylar))
        self.assertTrue(any("Kapak adayları" in l for l in logs))

    def test_kare_sec_ai_gorselleri_ve_basligi_ajana_gonderir(self):
        adaylar = kapak_kare.adaylari_hazirla(self.video, 6.0, None, self.kok / "a", lambda m: None)
        gelen = {}

        class _Router:
            def gorsel_analiz_et(self, parcalar, prompt, schema, log, **kw):
                gelen.update(parcalar=parcalar, prompt=prompt, kw=kw)
                hedef = adaylar[-1]["id"]
                return {"degerlendirmeler": [{"kare": a["id"], "ozne_netligi": 9 if a["id"] == hedef else 5, "ust_alan_temizligi": 8,
                                              "kompozisyon": 8, "keskinlik": 8, "pozlama": 8, "baslik_uyumu": 8, "gerekce": "x"} for a in adaylar],
                        "secilen_kare": hedef, "secim_gerekcesi": "En net kare."}, "fake"

        secilen, rapor = kapak_kare.kare_sec_ai(
            _Router(), adaylar, {"ust": "BU FİYAT", "alt": "Çin'de 119.900 Yuan"}, {"video_identity": {"brand": "BYD"}},
            {}, {"core_story": "Fiyat"}, lambda m: None, kullanici_notu="Bu araç BYD Seal",
        )
        self.assertEqual(adaylar[-1]["id"], secilen["id"])
        self.assertEqual("model", rapor["kaynak"])
        gorseller = [p for p in gelen["parcalar"] if p.get("image")]
        self.assertEqual(len(adaylar), len(gorseller))
        self.assertTrue(all(p.get("media_resolution") == "MEDIA_RESOLUTION_HIGH" for p in gorseller))
        metin = " ".join(p.get("text", "") for p in gelen["parcalar"])
        self.assertIn("BU FİYAT", metin)
        self.assertIn("KULLANICI NOTU KİLİDİ", gelen["prompt"])
        self.assertEqual(kapak_kare.KAPAK_MODELLERI, gelen["kw"]["model_listesi"])

    def test_aday_jpeg_960px_444_kalite_ve_final_png_orijinal_cozunurlukte(self):
        video = self.kok / "cozunurluk.mp4"
        r = subprocess.run(
            [str(media.FFMPEG_BIN), "-y", "-f", "lavfi", "-i",
             "testsrc2=duration=1:size=1920x1080:rate=1", "-frames:v", "1",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(video)],
            capture_output=True, timeout=60,
        )
        self.assertEqual(0, r.returncode, (r.stderr or b"")[-500:])
        aday = self.kok / "aday.jpg"
        final = self.kok / "final.png"
        self.assertTrue(kapak_kare.kare_cikar(video, 0, aday, max_yukseklik=960))
        self.assertTrue(kapak_kare.kare_cikar(video, 0, final))
        with Image.open(aday) as im:
            self.assertEqual((1706, 960), im.size)
            self.assertEqual(1, len({(h, v) for _component, h, v, _table in im.layer}),
                             "JPEG bileşenleri aynı örnekleme faktörünü kullanmalı (4:4:4)")
            self.assertLessEqual(max(max(q) for q in im.quantization.values()), 24,
                                 "-q:v 2 yüksek kalite JPEG üretmeli")
        with Image.open(final) as im:
            self.assertEqual("PNG", im.format)
            self.assertEqual((1920, 1080), im.size, "final kare kaynak çözünürlüğünde kalmalı")

    def test_ajan_dusunce_yerel_secim_ve_tam_cozunurluk_kare(self):
        class _Hata:
            def gorsel_analiz_et(self, *a, **k):
                raise RuntimeError("503")

        sonuc = kapak_kare.kapak_karesi_sec(
            _Hata(), self.video, 6.0, {"ust": "A B", "alt": "c d e f"}, {"kapak_ani_saniye": 3.0}, {}, {},
            lambda m: None, self.kok / "kapak",
        )
        self.assertIsNotNone(sonuc)
        self.assertEqual("yerel", sonuc["kaynak"])
        with Image.open(sonuc["yol"]) as im:
            self.assertEqual("PNG", im.format, "final kare JPEG olarak ikinci kez kayıplı sıkıştırılmamalı")
            self.assertEqual((360, 640), im.size)

    def test_kare_cikarilamazsa_none(self):
        self.assertIsNone(kapak_kare.kapak_karesi_sec(
            SimpleNamespace(), self.kok / "yok.mp4", 6.0, {}, {}, {}, {}, lambda m: None, self.kok / "k"))

    def test_hdr_filtreleri_yoksa_kapak_yanlis_renkli_kare_uretmeden_atlanir(self):
        logs = []
        with (
            patch.object(kapak_kare, "_kare_olcumu", return_value=((360, 640), True)),
            patch.object(kapak_kare, "_eksik_hdr_filtreleri", return_value=("zscale",)),
            patch.object(kapak_kare, "adaylari_hazirla") as prepare,
        ):
            sonuc = kapak_kare.kapak_karesi_sec(
                SimpleNamespace(), self.video, 6.0, {"ust": "HDR test"}, {}, {}, {},
                logs.append, self.kok / "hdr_cover",
            )

        self.assertIsNone(sonuc)
        prepare.assert_not_called()
        self.assertIn("kapak atlanıyor", " ".join(logs))
        self.assertIn("zscale", " ".join(logs))

    def test_hdr_durumu_ve_boyut_okunamazsa_kapak_atlanir(self):
        logs = []
        with (
            patch.object(kapak_kare, "_kare_olcumu", return_value=(None, False)),
            patch.object(kapak_kare, "adaylari_hazirla") as prepare,
        ):
            sonuc = kapak_kare.kapak_karesi_sec(
                SimpleNamespace(), self.video, 6.0, {"ust": "Test"}, {}, {}, {},
                logs.append, self.kok / "unreadable_cover",
            )

        self.assertIsNone(sonuc)
        prepare.assert_not_called()
        self.assertIn("HDR durumu doğrulanamadı", " ".join(logs))


class RenderTests(unittest.TestCase):
    def test_local_scrim_kontrast_saglar_fotografin_kalanini_degistirmez(self):
        with tempfile.TemporaryDirectory() as d:
            kaynak_yolu = _kare(Path(d) / "kaynak.jpg")
            with Image.open(kaynak_yolu) as kaynak:
                kaynak = kaynak.convert("RGB")
                katman, bilgi = kapak_render.kapak_katmani_olustur(
                    *kaynak.size, "BU FİYAT NORMAL DEĞİL", "Çin'de 119.900 Yuan'a satılıyor",
                    "119.900 Yuan", kaynak,
                )
            scrim = kapak_render._gradyan_katmani(
                *kaynak.size, bilgi["metin_kutusu"], bilgi["arka_plan_parlakligi"],
            ).getchannel("A")
            x0, y0, x1, y1 = bilgi["metin_kutusu"]
            self.assertGreater(scrim.getpixel(((x0 + x1) // 2, (y0 + y1) // 2)), 70,
                               "metin altında kontrast scrim bulunmalı")
            self.assertEqual(0, scrim.getpixel((0, 0)), "fotoğrafın üst köşesi global karartılmamalı")
            self.assertLess(scrim.getpixel((0, (y0 + y1) // 2)), 50,
                            "scrim kenarlara doğalca sönmeli")

            sonuc = Image.alpha_composite(kaynak.convert("RGBA"), katman).convert("RGB")
            bolge = (0, int(0.64 * kaynak.height), kaynak.width, int(0.78 * kaynak.height))
            self.assertEqual(kaynak.crop(bolge).tobytes(), sonuc.crop(bolge).tobytes(),
                             "yazı dışındaki ana fotoğraf blur/karartma almamalı")
            kaynak_keskinligi = ImageStat.Stat(
                kaynak.crop(bolge).convert("L").filter(kapak_kare._LAPLACE)
            ).var[0]
            self.assertEqual(
                kaynak_keskinligi,
                ImageStat.Stat(sonuc.crop(bolge).convert("L").filter(kapak_kare._LAPLACE)).var[0],
                "ana öznenin dış bölgesinde keskinlik korunmalı",
            )
            jpg = Path(d) / "final.jpg"
            png = Path(d) / "katman.png"
            kapak_render.kapak_olustur(
                kaynak_yolu, "BU FİYAT NORMAL DEĞİL", "Çin'de 119.900 Yuan'a satılıyor",
                "119.900 Yuan", jpg, png,
            )
            with Image.open(jpg) as final:
                self.assertEqual((1080, 1920), final.size)
                final_keskinligi = ImageStat.Stat(
                    final.crop(bolge).convert("L").filter(kapak_kare._LAPLACE)
                ).var[0]
                self.assertGreaterEqual(final_keskinligi, kaynak_keskinligi * 0.9,
                                        "quality=95 final JPEG ana fotoğraf keskinliğini korumalı")

    def test_guvenli_alanlar_ve_satir_sinirlari(self):
        with tempfile.TemporaryDirectory() as d:
            kare = _kare(Path(d) / "k.jpg")
            for ust, alt, vurgu in (
                ("Bu Fiyat Normal Değil", "Çin'de 119.900 Yuan'a satılıyor", "119.900 Yuan"),
                ("DETAY HER ŞEYİ DEĞİŞTİRİR", "Kağıt üzerindeki rakam gerçeği anlatmıyor", "rakam gerçeği"),
                ("İŞ ŞÖYLE ÇIĞ", "Üç ğ ı ş ö ç karakter testi burada", ""),
            ):
                with self.subTest(ust=ust):
                    b = kapak_render.kapak_olustur(kare, ust, alt, vurgu, Path(d) / "c.jpg", Path(d) / "k.png")
                    x0, y0, x1, y1 = b["metin_kutusu"]
                    self.assertGreaterEqual(y0, 260)
                    self.assertLessEqual(y1, 1920 - 480)
                    self.assertGreaterEqual(x0, 85)
                    self.assertLessEqual(x1, 1080 - 85)
                    self.assertLessEqual(b["ust_satir"], 2)
                    self.assertLessEqual(b["alt_satir"], 2)
                    # Ana özne bölgesi (45-72%) başlıktan boş.
                    self.assertLess(y1, 0.45 * 1920)
                    with Image.open(Path(d) / "c.jpg") as im:
                        self.assertEqual((1080, 1920), im.size)
                        self.assertEqual("JPEG", im.format)
                    with Image.open(Path(d) / "k.png") as im:
                        self.assertEqual("RGBA", im.mode)
                        self.assertEqual((1080, 1920), im.size)

    def test_montserrat_fontlari_repoda_ve_turkce_glifleri_var(self):
        for yol in (kapak_render.FONT_EXTRABOLD, kapak_render.FONT_SEMIBOLD):
            self.assertTrue(yol.exists(), f"{yol.name} repoda yok")
            font = kapak_render._font(yol, 96)
            for harf in "İıŞşĞğÜüÖöÇç":
                self.assertIsNotNone(font.getmask(harf).getbbox(), f"{harf} glifi yok")

    def test_vurgu_rengi_sari_piksel_uretir(self):
        with tempfile.TemporaryDirectory() as d:
            kare = _kare(Path(d) / "k.jpg")
            kapak_render.kapak_olustur(kare, "Test Başlık", "Fiyatı 2.5 milyon TL oldu", "2.5 milyon", Path(d) / "c.jpg", Path(d) / "k.png")
            katman = Image.open(Path(d) / "k.png")
            ham = katman.tobytes()
            sari = sum(1 for i in range(0, len(ham), 4) if ham[i + 3] > 200 and ham[i] > 230 and 180 < ham[i + 1] < 225 and ham[i + 2] < 80)
            self.assertGreater(sari, 200)

    def test_yatay_ve_kucuk_kare_olceklenir(self):
        with tempfile.TemporaryDirectory() as d:
            kare = _kare(Path(d) / "k.jpg", 1280, 720)
            b = kapak_render.kapak_olustur(kare, "Yatay Test", "Alt başlık deneme metni", "", Path(d) / "c.jpg", Path(d) / "k.png")
            self.assertEqual((1280, 720), (b["genislik"], b["yukseklik"]))
            self.assertLessEqual(b["metin_kutusu"][2], 1280)

    def test_tek_sayili_boyut_cift_yapilir(self):
        with tempfile.TemporaryDirectory() as d:
            kare = _kare(Path(d) / "k.jpg", 541, 961)
            self.assertEqual((540, 960), kapak_render.kare_boyutu(kare))


class RouterGorselTests(unittest.TestCase):
    def test_gorsel_analiz_parcalari_ve_dogrulamayi_kullanir(self):
        router = SmartRouter.__new__(SmartRouter)
        yakalanan = {}

        def sahte_istek(modeller, icerik, config, log, **kw):
            yakalanan.update(modeller=modeller, icerik=icerik, kw=kw)
            kw["response_validator"](SimpleNamespace(text='{"ok": true}'))
            return SimpleNamespace(text='{"ok": true}'), "k+m"

        router._make_request = sahte_istek
        sema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        sonuc, info = router.gorsel_analiz_et(
            [{"text": "KARE 0"}, {"image": b"\xff\xd8jpeg", "mime": "image/jpeg",
                                  "media_resolution": "MEDIA_RESOLUTION_HIGH"}],
            "prompt", sema, lambda m: None, model_listesi=["m"], profil="uzun_metin",
        )
        self.assertEqual(({"ok": True}, "k+m"), (sonuc, info))
        self.assertEqual(2, len(yakalanan["icerik"]))
        self.assertEqual("uzun_metin", yakalanan["kw"]["profil"])
        self.assertEqual("MEDIA_RESOLUTION_HIGH", yakalanan["icerik"][1].media_resolution.level.value)

    def test_eski_sdk_media_resolution_yoksa_uyariyla_standart_gorsel_fallbacki(self):
        from google.genai import types

        router = SmartRouter.__new__(SmartRouter)
        yakalanan, girisler, loglar = {}, [], []

        def sahte_istek(modeller, icerik, config, log, **kw):
            yakalanan["icerik"] = icerik
            kw["response_validator"](SimpleNamespace(text='{"ok": true}'))
            return SimpleNamespace(text='{"ok": true}'), "fake"

        router._make_request = sahte_istek
        standart_from_bytes = types.Part.from_bytes

        def eski_sdk_from_bytes(**kwargs):
            girisler.append(dict(kwargs))
            if "media_resolution" in kwargs:
                raise TypeError("unexpected keyword argument 'media_resolution'")
            return standart_from_bytes(**kwargs)

        sema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        with patch.object(types.Part, "from_bytes", side_effect=eski_sdk_from_bytes):
            sonuc, _info = router.gorsel_analiz_et(
                [
                    {"image": b"image-a", "mime": "image/jpeg", "media_resolution": "MEDIA_RESOLUTION_HIGH"},
                    {"image": b"image-b", "mime": "image/jpeg", "media_resolution": "MEDIA_RESOLUTION_HIGH"},
                ],
                "prompt", sema, loglar.append, model_listesi=["m"],
            )

        self.assertEqual({"ok": True}, sonuc)
        self.assertEqual([True, False, False], ["media_resolution" in item for item in girisler])
        self.assertEqual(2, len(yakalanan["icerik"]))
        self.assertTrue(all(part.media_resolution is None for part in yakalanan["icerik"]))
        self.assertEqual(1, sum("media_resolution" in line and "desteklemiyor" in line for line in loglar))

    def test_standart_gorsel_gonderimi_high_resolution_olmadan_surur(self):
        router = SmartRouter.__new__(SmartRouter)
        yakalanan, loglar = {}, []

        def sahte_istek(modeller, icerik, config, log, **kw):
            yakalanan["icerik"] = icerik
            kw["response_validator"](SimpleNamespace(text='{"ok": true}'))
            return SimpleNamespace(text='{"ok": true}'), "fake"

        router._make_request = sahte_istek
        sema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        sonuc, _info = router.gorsel_analiz_et(
            [{"image": b"image", "mime": "image/jpeg"}], "prompt", sema,
            loglar.append, model_listesi=["m"],
        )

        self.assertEqual({"ok": True}, sonuc)
        self.assertIsNone(yakalanan["icerik"][0].media_resolution)
        self.assertEqual([], loglar)

    def test_bos_icerik_hata(self):
        router = SmartRouter.__new__(SmartRouter)
        with self.assertRaises(ValueError):
            router.gorsel_analiz_et([], "p", {"type": "object"}, lambda m: None)


if __name__ == "__main__":
    unittest.main()
