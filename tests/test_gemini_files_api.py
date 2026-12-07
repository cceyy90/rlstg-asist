"""Gemini video analizi: satır içi tavan ve Files API yolu (fake client ile).

Kural: analiz kaynağı INLINE_VIDEO_MAKS_MB altındaysa satır içi gönderilir;
üstündeyse dosya Gemini Files API ile yüklenip aynı generate_content akışında
kullanılır ve iş sonunda silinir. Satır içi sınırı aşan bayt ASLA inline
gönderilmez.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from google.genai import types  # noqa: E402

from core import router as router_mod  # noqa: E402


class _SahteDosya:
    def __init__(self, ad="files/abc123", state=types.FileState.ACTIVE, hata=None):
        self.name = ad
        self.uri = f"https://generativelanguage.googleapis.com/v1beta/{ad}"
        self.mime_type = "video/mp4"
        self.state = state
        self.error = hata


class _SahteFiles:
    def __init__(self, durumlar=None, silme_hatasi=False):
        self.yuklemeler = []
        self.silmeler = []
        self._durumlar = list(durumlar or [])
        self._silme_hatasi = silme_hatasi

    def upload(self, *, file, config=None):
        self.yuklemeler.append({"file": str(file), "config": config})
        return self._durumlar[0] if self._durumlar else _SahteDosya()

    def get(self, *, name):
        if len(self._durumlar) > 1:
            self._durumlar.pop(0)
            return self._durumlar[0]
        return self._durumlar[0] if self._durumlar else _SahteDosya(name)

    def delete(self, *, name):
        if self._silme_hatasi:
            raise RuntimeError("delete başarısız (test)")
        self.silmeler.append(name)
        return types.DeleteFileResponse()


class _SahteClient:
    def __init__(self, files):
        self.files = files


class FilesApiTests(unittest.TestCase):
    def setUp(self):
        # __init__ API anahtarı istemez ama tam kurulum gereksiz: yardımcı
        # metotlar yalnızca kendi argümanlarını kullanıyor.
        self.router = router_mod.SmartRouter.__new__(router_mod.SmartRouter)
        self.log = []
        self._dizin = tempfile.TemporaryDirectory()
        self.dosya = Path(self._dizin.name) / "analiz.mp4"
        self.dosya.write_bytes(b"0" * 1024)

    def tearDown(self):
        self._dizin.cleanup()

    def _buyuk_bayt(self):
        return b"0" * (router_mod.INLINE_VIDEO_MAKS_BAYT + 1024)

    def test_kucuk_dosya_satir_ici_gonderilir(self):
        kucuk = b"0" * (router_mod.INLINE_VIDEO_MAKS_BAYT - 1024)
        icerik, temizle = self.router._video_icerigi(kucuk, "video/mp4", str(self.dosya), self.log.append)
        self.assertIsNone(temizle)
        self.assertEqual(1, len(icerik))
        self.assertIsNotNone(icerik[0].inline_data, "küçük dosya Part.from_bytes ile gitmeli")
        self.assertIsNone(icerik[0].file_data)

    def test_buyuk_dosya_files_api_ile_yuklenir(self):
        sahte = _SahteFiles(durumlar=[_SahteDosya(state=types.FileState.PROCESSING),
                                      _SahteDosya(state=types.FileState.ACTIVE)])
        client = _SahteClient(sahte)
        icerik, temizle = self.router._video_icerigi(self._buyuk_bayt(), "video/mp4", str(self.dosya), self.log.append)
        self.assertTrue(callable(icerik), "büyük dosyada Part key başına üretilmeli")
        with patch.object(router_mod, "FILES_YOKLAMA_ARALIGI_S", 0):
            parcalar = icerik(client, "GEMINI_API_KEY")
        self.assertEqual(1, len(sahte.yuklemeler), "dosya bir kez yüklenmeli")
        self.assertEqual(str(self.dosya), sahte.yuklemeler[0]["file"])
        self.assertEqual("video/mp4", sahte.yuklemeler[0]["config"].mime_type)
        self.assertEqual("https://generativelanguage.googleapis.com/v1beta/files/abc123",
                         parcalar[0].file_data.file_uri)
        self.assertIsNone(parcalar[0].inline_data, "büyük dosya inline gönderilmemeli")
        # Aynı key için ikinci çağrı yeni yükleme yapmamalı (önbellek).
        icerik(client, "GEMINI_API_KEY")
        self.assertEqual(1, len(sahte.yuklemeler))
        temizle()
        self.assertEqual(["files/abc123"], sahte.silmeler, "yüklenen dosya silinmeli")

    def test_silme_hatasi_isi_bozmaz(self):
        sahte = _SahteFiles(silme_hatasi=True)
        icerik, temizle = self.router._video_icerigi(self._buyuk_bayt(), "video/mp4", str(self.dosya), self.log.append)
        with patch.object(router_mod, "FILES_YOKLAMA_ARALIGI_S", 0):
            icerik(_SahteClient(sahte), "GEMINI_API_KEY")
        temizle()  # istisna fırlatmamalı
        self.assertTrue(any("silinemedi" in m for m in self.log), "silme hatası loglanmalı")

    def test_dosya_yolu_yoksa_anlasilir_hata_ve_inline_denenmez(self):
        with self.assertRaises(RuntimeError) as ctx:
            self.router._video_icerigi(self._buyuk_bayt(), "video/mp4", None, self.log.append)
        mesaj = str(ctx.exception)
        self.assertIn("Files API", mesaj)
        self.assertIn(f"{router_mod.INLINE_VIDEO_MAKS_MB} MB", mesaj)

    def test_failed_durumu_anlasilir_hata(self):
        sahte = _SahteFiles(durumlar=[_SahteDosya(state=types.FileState.FAILED)])
        icerik, _temizle = self.router._video_icerigi(self._buyuk_bayt(), "video/mp4", str(self.dosya), self.log.append)
        with self.assertRaises(RuntimeError) as ctx:
            icerik(_SahteClient(sahte), "GEMINI_API_KEY")
        self.assertIn("Files API", str(ctx.exception))
        self.assertIn("FAILED", str(ctx.exception))

    def test_hazirlanmayan_dosya_da_temizlige_aliniyor(self):
        """Yükleme başarılı ama PROCESSING zaman aşımı/FAILED ise dosya silinebilmeli."""
        for durum in (types.FileState.PROCESSING, types.FileState.FAILED):
            with self.subTest(durum=durum):
                sahte = _SahteFiles(durumlar=[_SahteDosya(state=durum)])
                icerik, temizle = self.router._video_icerigi(
                    self._buyuk_bayt(), "video/mp4", str(self.dosya), self.log.append)
                with patch.object(router_mod, "FILES_YOKLAMA_ARALIGI_S", 0), \
                     patch.object(router_mod, "FILES_HAZIR_ZAMAN_ASIMI_S", 0):
                    with self.assertRaises(RuntimeError):
                        icerik(_SahteClient(sahte), "GEMINI_API_KEY")
                self.assertEqual(1, len(sahte.yuklemeler))
                temizle()
                self.assertEqual(["files/abc123"], sahte.silmeler,
                                 "hazırlanmayan yüklenmiş dosya da silinmeli")

    def test_processing_zaman_asimi(self):
        sahte = _SahteFiles(durumlar=[_SahteDosya(state=types.FileState.PROCESSING)])
        icerik, _temizle = self.router._video_icerigi(self._buyuk_bayt(), "video/mp4", str(self.dosya), self.log.append)
        with patch.object(router_mod, "FILES_YOKLAMA_ARALIGI_S", 0), \
             patch.object(router_mod, "FILES_HAZIR_ZAMAN_ASIMI_S", 0):
            with self.assertRaises(RuntimeError) as ctx:
                icerik(_SahteClient(sahte), "GEMINI_API_KEY")
        self.assertIn("hazır olmadı", str(ctx.exception))


class _Cevap:
    def __init__(self, metin):
        self.text = metin


class _SahteModels:
    def __init__(self, cevap):
        self.cagrilar = []
        self._cevap = cevap

    def generate_content(self, *, model, contents, config=None):
        self.cagrilar.append({"model": model, "contents": contents})
        return self._cevap


class _AnalizClient:
    def __init__(self, cevap):
        self.files = _SahteFiles()
        self.models = _SahteModels(cevap)


class InlineDosyaSiniriTests(unittest.TestCase):
    """Satır içi tavan, base64 (4/3) payıyla 20 MB toplam istek altında kalmalı."""

    def test_base64_payiyla_toplam_istek_20mb_altinda(self):
        ham_mb = router_mod.INLINE_VIDEO_MAKS_BAYT / (1024 * 1024)
        encoded_mb = ham_mb * 4 / 3          # SDK inline veriyi base64'e çeviriyor
        self.assertLess(encoded_mb + 0.5, 20.0,
                        f"{ham_mb:.1f} MB ham veri base64 ile {encoded_mb:.1f} MB gövde olur")
        self.assertGreater(router_mod.INLINE_VIDEO_MAKS_MB, 8,
                           "tavan gereğinden küçük olmamalı")

    def test_tavan_asilinca_files_api_yolu_seciliyor(self):
        router = router_mod.SmartRouter.__new__(router_mod.SmartRouter)
        with tempfile.TemporaryDirectory() as d:
            yol = Path(d) / "analiz.mp4"
            yol.write_bytes(b"0" * 1024)
            sinirda, temiz = router._video_icerigi(b"0" * router_mod.INLINE_VIDEO_MAKS_BAYT,
                                                   "video/mp4", str(yol), lambda m: None)
            self.assertIsNone(temiz)
            self.assertIsNotNone(sinirda[0].inline_data)
            asan, _temiz = router._video_icerigi(b"0" * (router_mod.INLINE_VIDEO_MAKS_BAYT + 1),
                                                "video/mp4", str(yol), lambda m: None)
            self.assertTrue(callable(asan), "tavan aşılınca Files API yolu seçilmeli")


class CallableIcerikTests(unittest.TestCase):
    """`_make_request`, Files API yolundaki callable içeriği key başına kurmalı."""

    def test_make_request_callable_icerigi_kullanir(self):
        router = router_mod.SmartRouter()
        client = _AnalizClient(_Cevap('{"ok": true}'))
        router.clients = {"GEMINI_API_KEY": client}
        cagrildi = []

        def icerik(c, mail):
            cagrildi.append(mail)
            return ["PARCA"]

        cevap, info = router._make_request(
            ["model-x"], icerik, types.GenerateContentConfig(), lambda m: None,
            require_text=True, profil="video",
        )
        self.assertEqual('{"ok": true}', cevap.text)
        self.assertEqual(["GEMINI_API_KEY"], cagrildi)
        self.assertEqual(["PARCA"], client.models.cagrilar[0]["contents"])
        self.assertEqual("model-x", client.models.cagrilar[0]["model"])
        self.assertIn("GEMINI_API_KEY", info)


if __name__ == "__main__":
    unittest.main()
