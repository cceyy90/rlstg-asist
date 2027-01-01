"""PR-C: Research -> Fact Lock provenance.

Kaynak izi araştırma çıktısından Fact Lock'a ve sonraki aşamalara korunmalı.
Belirsizlik yalnızca etkilenen iddiayı etkilemeli.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GEMINI_API_KEY", "test-only")

from core import web_search
from core.fiyat_kilidi import turkiye_fiyati_metni
from core.pipeline import _normalize_fact_lock, _research_calistir


class WebSonucuKaynakIziTests(unittest.TestCase):
    def test_web_arastirma_kaynak_urlini_metne_tasir(self):
        state = {"video_identity": {"brand": "Kia", "exact_model": "Seltos"}}

        def fake_sorgu(sorgu, max_sonuc=4, log_ekle=None, hata_bildir=None):
            return [{
                "baslik": "Kia Seltos özellikleri",
                "icerik": "1.6 turbo benzinli motor.",
                "kaynak": "https://example.com/seltos",
            }]

        with patch.object(web_search, "duckduckgo_sorgu", side_effect=fake_sorgu), \
             patch.dict(os.environ, {"WEB_SEARCH_PARALLEL": "1"}):
            metin = web_search.web_arastirma_yap(state, lambda m: None)

        self.assertIn("Kaynak: https://example.com/seltos", metin)
        self.assertIn("1.6 turbo", metin)

    def test_kullanici_notu_arastirmasi_kaynagi_korur(self):
        def fake_sorgu(sorgu, max_sonuc=4, log_ekle=None, hata_bildir=None):
            return [{"baslik": "X", "icerik": "Y", "kaynak": "https://ornek.test/a"}]

        with patch.object(web_search, "duckduckgo_sorgu", side_effect=fake_sorgu):
            metin = web_search.kullanici_notu_arastirmasi("Kia Seltos fiyat", lambda m: None)
        self.assertIn("Kaynak: https://ornek.test/a", metin)

    def test_otv_ek_arastirma_kaynagi_korur(self):
        def fake_sorgu(sorgu, max_sonuc=4, log_ekle=None, hata_bildir=None):
            return [{"baslik": "ÖTV", "icerik": "Detay", "kaynak": "https://resmi.test/otv"}]

        with patch.object(web_search, "duckduckgo_sorgu", side_effect=fake_sorgu):
            metin = web_search.otv_ek_arastirma(
                {"video_identity": {"brand": "Kia", "exact_model": "Seltos"}}, lambda m: None,
            )
        self.assertIn("Kaynak: https://resmi.test/otv", metin)


class FactLockProvenanceNormalizationTests(unittest.TestCase):
    def test_kaynaksiz_verified_inference_a_duser(self):
        state = {
            "facts": [
                {"fact": "Fiyat 2 milyon TL.", "status": "VERIFIED", "source": "", "confidence": "high"},
                {"fact": "Kaputta logo var.", "status": "OBSERVED", "source": "Forensic video analysis", "source_type": "video"},
            ],
            "turkiye_satis_durumu": "BILINMIYOR",
            "turkiye_ilgi_sinyalleri": [],
        }
        logs = []
        out = _normalize_fact_lock(state, logs.append)
        facts = out["facts"]
        self.assertEqual("INFERENCE", facts[0]["status"])
        self.assertEqual("low", facts[0]["confidence"])
        self.assertEqual("missing_source", facts[0]["provenance_status"])
        # Sağlam gözlem etkilenmez.
        self.assertEqual("OBSERVED", facts[1]["status"])
        self.assertEqual("Forensic video analysis", facts[1]["source"])
        self.assertTrue(any("INFERENCE" in line for line in logs))

    def test_top_level_price_needs_var_and_matching_verified_fact(self):
        for sale_status in ("VAR", "YOK", "BILINMIYOR"):
            with self.subTest(sale_status=sale_status):
                out = _normalize_fact_lock({
                    "facts": [{
                        "fact": "Modelin menzili 500 km.", "status": "VERIFIED",
                        "source_url": "https://oem.example/spec",
                    }],
                    "turkiye_satis_durumu": sale_status,
                    "turkiye_fiyati": "1.325.000 TL",
                }, lambda _message: None)
                self.assertEqual("", out["turkiye_fiyati"])
                self.assertEqual("", turkiye_fiyati_metni(out))

    def test_top_level_price_replaced_with_matching_verified_evidence(self):
        evidence = "Kia Seltos Türkiye başlangıç fiyatı 1.325.000 TL."
        out = _normalize_fact_lock({
            "facts": [{
                "fact": evidence, "status": "VERIFIED",
                "source": "Kia Türkiye", "source_url": "https://kia.example/pricing",
            }],
            "turkiye_satis_durumu": "VAR",
            "turkiye_fiyati": "1.325.000 TL; 2026 model",
        }, lambda _message: None)
        self.assertEqual(evidence, out["turkiye_fiyati"])
        self.assertEqual(evidence, turkiye_fiyati_metni(out))

        unsupported_extra_price = _normalize_fact_lock({
            "facts": [{
                "fact": evidence, "status": "VERIFIED",
                "source": "Kia Türkiye", "source_url": "https://kia.example/pricing",
            }],
            "turkiye_satis_durumu": "VAR",
            "turkiye_fiyati": "1.325.000 TL; hibrit donanım 1.550.000 TL",
        }, lambda _message: None)
        self.assertEqual("", unsupported_extra_price["turkiye_fiyati"])

    def test_top_level_price_cannot_be_backed_by_untraceable_verified_fact(self):
        out = _normalize_fact_lock({
            "facts": [{"fact": "Türkiye fiyatı 1.325.000 TL.", "status": "VERIFIED"}],
            "turkiye_satis_durumu": "VAR",
            "turkiye_fiyati": "1.325.000 TL",
        }, lambda _message: None)
        self.assertEqual("INFERENCE", out["facts"][0]["status"])
        self.assertEqual("", out["turkiye_fiyati"])
        self.assertEqual("", turkiye_fiyati_metni(out))

    def test_kaynakli_verified_korunur(self):
        state = {
            "facts": [
                {"fact": "Menzil 500 km.", "status": "VERIFIED", "source": "Resmi site", "source_url": "https://oem.test/spec", "confidence": "high"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("VERIFIED", fact["status"])
        self.assertEqual("Resmi site", fact["source"])
        self.assertEqual("https://oem.test/spec", fact["source_url"])

    def test_source_url_varsa_kaynak_olarak_korunur(self):
        state = {
            "facts": [
                {"fact": "Menzil 500 km.", "status": "VERIFIED", "source": "", "source_url": "https://oem.test/spec"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("VERIFIED", fact["status"])
        self.assertEqual("https://oem.test/spec", fact["source"])
        self.assertEqual("https://oem.test/spec", fact["source_url"])

    def test_evidence_kaynagi_verified_icin_yeterlidir(self):
        state = {
            "facts": [
                {
                    "fact": "Batarya 87 kWh.",
                    "status": "VERIFIED",
                    "evidence": [
                        {"source": "Üretici sayfası", "url": "https://oem.test/battery", "supports": "supports"}
                    ],
                }
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("VERIFIED", fact["status"])
        self.assertEqual("Üretici sayfası", fact["source"])
        self.assertEqual("https://oem.test/battery", fact["source_url"])
        self.assertEqual(fact["evidence"][0]["url"], "https://oem.test/battery")

    def test_observed_kaynaksizsa_video_kaynagi_eklenir(self):
        state = {"facts": [{"fact": "Kapı açılıyor.", "status": "OBSERVED"}]}
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("OBSERVED", fact["status"])
        self.assertEqual("Forensic video analysis", fact["source"])
        self.assertEqual("video", fact["source_type"])

    def test_celiski_kaynaksizsa_statuyu_gizlemez(self):
        state = {
            "facts": [
                {"fact": "Marka 500 km diyor; kullanıcılar 380 km diyor.", "status": "CONTRADICTED", "source": ""}
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("CONTRADICTED", fact["status"])
        self.assertEqual("missing_source", fact["provenance_status"])

    def test_celiski_evidence_iki_tarafi_korur(self):
        state = {
            "facts": [
                {
                    "fact": "Menzil iddiası çelişkili.",
                    "status": "CONTRADICTED",
                    "evidence": [
                        {"source": "Üretici", "url": "https://oem.test/range", "supports": "supports", "note": "500 km iddiası"},
                        {"source": "Forum", "url": "https://forum.test/range", "supports": "contradicts", "note": "Kışın 380 km"},
                    ],
                }
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("CONTRADICTED", fact["status"])
        self.assertEqual(2, len(fact["evidence"]))
        self.assertEqual("supports", fact["evidence"][0]["supports"])
        self.assertEqual("contradicts", fact["evidence"][1]["supports"])
        self.assertIn("Forum", fact["source_summary"])

    def test_normalizasyon_diger_iddialari_silmez(self):
        state = {
            "facts": [
                {"fact": "Kaynaklı.", "status": "VERIFIED", "source": "https://a.test"},
                {"fact": "Kaynak yok.", "status": "VERIFIED"},
                {"fact": "Bilinmiyor.", "status": "UNKNOWN"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        self.assertEqual(3, len(out["facts"]))
        self.assertEqual("VERIFIED", out["facts"][0]["status"])
        self.assertEqual("INFERENCE", out["facts"][1]["status"])
        self.assertEqual("UNKNOWN", out["facts"][2]["status"])

    def test_ust_alanlar_korunur(self):
        state = {
            "facts": [],
            "turkiye_satis_durumu": "YOK",
            "turkiye_fiyati": "",
            "global_fiyat_bilgisi": "42.000 USD",
            "arastirma_notu": "Not korunmalı",
            "turkiye_ilgi_sinyalleri": [{"bulgu": "  Fiyat farkı  ", "neden_turkiyede_ilginc": "x", "guvenli_anlatim": "y", "kategori": "fiyat_deger", "onem_puani": 8}],
            "ek_alan": {"korun": True},
        }
        out = _normalize_fact_lock(state, lambda m: None)
        self.assertEqual("YOK", out["turkiye_satis_durumu"])
        self.assertEqual("42.000 USD", out["global_fiyat_bilgisi"])
        self.assertEqual("Not korunmalı", out["arastirma_notu"])
        self.assertEqual({"korun": True}, out["ek_alan"])
        self.assertEqual("Fiyat farkı", out["turkiye_ilgi_sinyalleri"][0]["bulgu"])


class ResearchPipelineProvenanceTests(unittest.TestCase):
    def _calistir(self, router, video_state=None):
        logs = []
        # otv_ek_arastirma da yamalanır: kilit "YOK" dönünce _research_calistir
        # onu çağırır; yamalanmazsa marka içeren state'lerde gerçek
        # duckduckgo_sorgu ile ağa çıkardı (Ö-2). ÖTV ek-arama davranışı
        # yukarıdaki mock'lu testlerde doğrulanır.
        with patch("core.pipeline.web_arastirma_yap", return_value="WEB"), \
             patch("core.pipeline.otv_ek_arastirma", return_value=""), \
             patch("core.pipeline.otv_kilidi_hesapla", return_value={"durum": "YOK"}), \
             patch("core.pipeline.vergi_kilidini_uygula", side_effect=lambda s, k, *a, **b: s):
            state, model = _research_calistir(router, video_state or {}, logs.append)
        return state, model, logs

    def test_llm_kaynaksiz_verified_dondurse_de_verified_kalmaz(self):
        class _Router:
            def metin_uret(self, *a, **k):
                return {
                    "facts": [
                        {"fact": "Fiyat 1.500.000 TL.", "status": "VERIFIED", "source": "", "confidence": "high"},
                        {"fact": "Resmi menzil 480 km.", "status": "VERIFIED", "source": "https://oem.test", "confidence": "high"},
                    ],
                    "turkiye_satis_durumu": "VAR",
                    "turkiye_ilgi_sinyalleri": [],
                }, "fake"

        state, model, logs = self._calistir(_Router())
        self.assertEqual("fake", model)
        self.assertEqual("INFERENCE", state["facts"][0]["status"])
        self.assertEqual("VERIFIED", state["facts"][1]["status"])
        self.assertEqual("https://oem.test", state["facts"][1]["source"])
        self.assertTrue(any("INFERENCE" in line for line in logs))

    def test_fallback_olgulari_observed_ve_kaynakli_kalir(self):
        class _BosRouter:
            def metin_uret(self, *a, **k):
                return {}, "fake-bos"

        state, model, _ = self._calistir(_BosRouter(), {
            "video_identity": {"brand": "Kia", "exact_model": "EV3"},
            "observed_facts": ["Kaputta Kia logosu görülüyor."],
        })
        self.assertEqual("forensic-fallback", model)
        self.assertTrue(state["facts"])
        self.assertTrue(all(f["status"] == "OBSERVED" for f in state["facts"]))
        self.assertTrue(all(_kaynak_var(f) for f in state["facts"]))


def _kaynak_var(fact):
    return bool(str(fact.get("source") or "").strip() or str(fact.get("source_url") or "").strip() or fact.get("evidence"))


class TraceableUrlProvenanceTests(unittest.TestCase):
    def test_verified_source_name_without_url_is_not_verified(self):
        # İstenen negatif senaryo: kaynak adı var ama izlenebilir URL yok.
        state = {
            "facts": [
                {"fact": "Batarya 87 kWh.", "status": "VERIFIED", "source": "Resmi üretici sitesi", "confidence": "high"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("INFERENCE", fact["status"])
        self.assertEqual("missing_traceable_url", fact["provenance_status"])
        # Kaynak adı metadata olarak korunur; sadece doğrulanmış sayılmaz.
        self.assertEqual("Resmi üretici sitesi", fact["source"])

    def test_verified_invalid_source_url_placeholder_is_not_verified(self):
        state = {
            "facts": [
                {"fact": "Menzil 500 km.", "status": "VERIFIED", "source": "Resmi site", "source_url": "yok"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("INFERENCE", fact["status"])
        self.assertNotIn("source_url", fact)

    def test_verified_with_traceable_source_url_remains_verified(self):
        state = {
            "facts": [
                {"fact": "Menzil 500 km.", "status": "VERIFIED", "source": "Resmi site", "source_url": "https://oem.test/spec", "confidence": "high"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("VERIFIED", fact["status"])
        self.assertEqual("https://oem.test/spec", fact["source_url"])

    def test_verified_with_traceable_evidence_url_remains_verified(self):
        state = {
            "facts": [
                {
                    "fact": "Batarya 87 kWh.",
                    "status": "VERIFIED",
                    "source": "Resmi üretici sitesi",
                    "evidence": [{"source": "Üretici", "url": "https://oem.test/battery", "supports": "supports"}],
                }
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("VERIFIED", fact["status"])
        self.assertEqual("https://oem.test/battery", fact["evidence"][0]["url"])

    def test_contradicted_without_traceable_url_is_marked_but_not_hidden(self):
        state = {
            "facts": [
                {
                    "fact": "Marka 500 km diyor; kullanıcılar 380 km diyor.",
                    "status": "CONTRADICTED",
                    "source": "Forum ve üretici",
                    "evidence": [
                        {"source": "Üretici", "url": "", "supports": "supports"},
                        {"source": "Forum", "url": "", "supports": "contradicts"},
                    ],
                }
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("CONTRADICTED", fact["status"])
        self.assertEqual("missing_traceable_url", fact["provenance_status"])
        # İki tarafın destek/çürütme ilişkisi korunur.
        self.assertEqual("supports", fact["evidence"][0]["supports"])
        self.assertEqual("contradicts", fact["evidence"][1]["supports"])

    def test_contradicted_two_sided_evidence_needs_traceable_url_for_each_side(self):
        state = {
            "facts": [
                {
                    "fact": "Menzil çelişkili.",
                    "status": "CONTRADICTED",
                    "evidence": [
                        {"source": "Üretici", "url": "https://oem.test/range", "supports": "supports"},
                        {"source": "Forum", "url": "not-a-url", "supports": "contradicts"},
                    ],
                }
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("CONTRADICTED", fact["status"])
        self.assertEqual("missing_traceable_url", fact["provenance_status"])
        self.assertEqual(2, len(fact["evidence"]))

    def test_contradicted_two_sided_traceable_evidence_preserved(self):
        state = {
            "facts": [
                {
                    "fact": "Menzil çelişkili.",
                    "status": "CONTRADICTED",
                    "evidence": [
                        {"source": "Üretici", "url": "https://oem.test/range", "supports": "supports"},
                        {"source": "Forum", "url": "https://forum.test/range", "supports": "contradicts"},
                    ],
                }
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("CONTRADICTED", fact["status"])
        self.assertNotIn("provenance_status", fact)
        self.assertEqual("supports", fact["evidence"][0]["supports"])
        self.assertEqual("contradicts", fact["evidence"][1]["supports"])
        self.assertEqual("https://oem.test/range", fact["evidence"][0]["url"])
        self.assertEqual("https://forum.test/range", fact["evidence"][1]["url"])

    def test_observed_forensic_exception_still_applies_without_url(self):
        state = {"facts": [{"fact": "Kapı açılıyor.", "status": "OBSERVED", "source": "Forensic video analysis", "source_type": "video"}]}
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("OBSERVED", fact["status"])
        self.assertEqual("Forensic video analysis", fact["source"])
        self.assertNotIn("provenance_status", fact)

    def test_observed_tl_price_is_inference_in_final_payload(self):
        state = {
            "facts": [{"fact": "Türkiye fiyatı 1.325.000 TL.", "status": "OBSERVED"}],
            "turkiye_satis_durumu": "VAR",
            "turkiye_fiyati": "1.325.000 TL",
        }
        out = _normalize_fact_lock(state, lambda _message: None)
        fact = out["facts"][0]
        self.assertEqual("INFERENCE", fact["status"])
        self.assertEqual("price_requires_verified_source", fact["provenance_status"])
        self.assertNotIn("source", fact)
        self.assertEqual("", out["turkiye_fiyati"])

        from core.pipeline import _payload
        payload = _payload(
            {}, {}, {}, False, "", "Autonoe", "writer", None, "threads-model",
            "SOLO_FEMALE", 0, "", "", out, {}, {}, {},
            {"overall": "PASS"}, True, {},
        )
        self.assertEqual("INFERENCE", payload["fact_lock"]["facts"][0]["status"])
        self.assertEqual("", payload["fact_lock"]["turkiye_fiyati"])


class TraceableUrlValidationTests(unittest.TestCase):
    def test_rejects_missing_host_and_whitespace_urls(self):
        from core.pipeline import _izlenebilir_url_mi

        for value in ("https://", "http://", "https:///path", "   ", "\nhttps://\t"):
            with self.subTest(value=value):
                self.assertFalse(_izlenebilir_url_mi(value))

    def test_rejects_malformed_or_non_http_urls(self):
        from core.pipeline import _izlenebilir_url_mi

        for value in ("not-a-url", "ftp://example.com/spec", "http:///only-path", "https://exa mple.com"):
            with self.subTest(value=value):
                self.assertFalse(_izlenebilir_url_mi(value))

    def test_invalid_port_or_parse_error_returns_false(self):
        from core.pipeline import _izlenebilir_url_mi

        # Port parse hatası (ValueError) güvenli biçimde False dönmeli.
        self.assertFalse(_izlenebilir_url_mi("https://example.com:99999/path"))
        self.assertFalse(_izlenebilir_url_mi("http://["))

    def test_valid_http_https_urls_are_accepted(self):
        from core.pipeline import _izlenebilir_url_mi

        for value in ("https://oem.test/spec", "http://example.com", "https://example.com:8080/path?q=1"):
            with self.subTest(value=value):
                self.assertTrue(_izlenebilir_url_mi(value))

    def test_invalid_scheme_source_url_does_not_verify_fact(self):
        state = {
            "facts": [
                {"fact": "Menzil 500 km.", "status": "VERIFIED", "source": "Resmi site", "source_url": "ftp://oem.test/spec"},
            ]
        }
        out = _normalize_fact_lock(state, lambda m: None)
        fact = out["facts"][0]
        self.assertEqual("INFERENCE", fact["status"])
        self.assertEqual("missing_traceable_url", fact["provenance_status"])


class ResearchPromptSchemaTests(unittest.TestCase):
    def test_research_prompt_kaynak_izi_talimatini_icerir(self):
        from core.prompts import research_promptunu_olustur
        prompt = research_promptunu_olustur().lower()
        self.assertIn("source_url", prompt)
        self.assertIn("evidence", prompt)
        self.assertIn("kaynağı olmayan iddia verified olamaz", prompt)
        self.assertIn("çelişen kaynakları tek bir doğruya sessizce indirgeme", prompt)

    def test_fact_lock_schema_evidence_alanini_tasir(self):
        from core.schemas import FACT_LOCK_SCHEMA
        fact_props = FACT_LOCK_SCHEMA["properties"]["facts"]["items"]["properties"]
        self.assertIn("source_url", fact_props)
        self.assertIn("evidence", fact_props)
        evidence_items = fact_props["evidence"]["items"]["properties"]
        for alan in ("source", "url", "supports", "note"):
            self.assertIn(alan, evidence_items)


if __name__ == "__main__":
    unittest.main()
