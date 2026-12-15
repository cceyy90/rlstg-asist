VIDEO_ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "video_identity": {"type": "object", "properties": {"brand": {"type": "string"}, "exact_model": {"type": "string", "description": "Tam model adı. Emin değilsen 'UNKNOWN' yaz. Benzer modelin adını uydurma."}, "variant": {"type": "string"}, "generation": {"type": "string"}, "confidence": {"type": "string", "description": "high / medium / low / unknown"}}, "required": ["brand", "exact_model", "confidence"]},
        "kapak_ani_saniye": {"type": "number", "description": "Kapak/hook için en çarpıcı anın videodaki saniyesi."},
        "timeline": {"type": "array", "description": "Videoyu görsel geçişlere göre bölen zaman çizelgesi.", "items": {"type": "object", "properties": {"baslangic": {"type": "string"}, "bitis": {"type": "string"}, "olay": {"type": "string"}, "arac_hareketi": {"type": "string"}, "kamera_hareketi": {"type": "string"}, "ekran_yazisi": {"type": "string"}, "teknik_gorsel_detay": {"type": "string"}}, "required": ["olay"]}},
        "observed_facts": {"type": "array", "items": {"type": "string"}}, "unknowns": {"type": "array", "items": {"type": "string"}}, "possible_inference": {"type": "array", "items": {"type": "string"}}, "visual_opportunities": {"type": "array", "items": {"type": "string"}}, "viral_arastirma_ihtiyaclari": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["video_identity", "kapak_ani_saniye", "timeline", "observed_facts", "unknowns", "possible_inference", "visual_opportunities"],
}

FACT_LOCK_SCHEMA = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "fact": {"type": "string"},
                    "status": {"type": "string", "description": "OBSERVED / VERIFIED / INFERENCE / UNKNOWN / CONTRADICTED"},
                    "source": {"type": "string", "description": "Kaynak adı/başlığı. VERIFIED ve CONTRADICTED için kaynak kanıtı zorunludur; kaynağı yoksa iddia VERIFIED olamaz."},
                    "source_url": {"type": "string", "description": "Varsa kaynak URL'si."},
                    "source_type": {"type": "string", "description": "official / manufacturer / industry / news / forum / video / other"},
                    "confidence": {"type": "string"},
                    "evidence": {
                        "type": "array",
                        "description": "İddiayı destekleyen/çürüten kaynak kanıtları. Çelişkide iki tarafın kaynağını ayrı ayrı yaz; tek doğruya sessizce indirgeme.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "source": {"type": "string"},
                                "url": {"type": "string"},
                                "source_type": {"type": "string"},
                                "note": {"type": "string"},
                                "supports": {"type": "string", "description": "supports / contradicts / unclear"},
                            },
                            "required": ["source"],
                        },
                    },
                },
                "required": ["fact", "status"]
            }
        },
        "turkiye_satis_durumu": {"type": "string", "description": "VAR / YOK / BILINMIYOR"},
        "turkiye_fiyati": {
            "type": "string",
            "description": "Yalnız özet alanı; sayısal Türkiye fiyatı turkiye_satis_durumu=VAR olmalı ve aynı tutar facts[] içinde kaynak URL'li VERIFIED dayanakla bulunmalı. Tek başına kanıt değildir.",
        },
        "global_fiyat_bilgisi": {"type": "string"},
        "turkiye_ilgi_sinyalleri": {
            "type": "array",
            "description": "Türkiye kitlesi için doğrulanmış, içerik değeri taşıyan aday açılar; yaratıcı hook metni değildir.",
            "items": {
                "type": "object",
                "properties": {
                    "kategori": {"type": "string", "description": "celiski / fiyat_deger / kullanim_maliyeti / vergi / teknoloji / performans / pratiklik / tasarim / diger"},
                    "bulgu": {"type": "string", "description": "OBSERVED, VERIFIED veya CONTRADICTED dayanağın kısa özeti. Çelişki varsa iki tarafı da yaz."},
                    "neden_turkiyede_ilginc": {"type": "string", "description": "Türkiye kitlesindeki somut karşılığı ve tartışma potansiyeli."},
                    "guvenli_anlatim": {"type": "string", "description": "Belirsizliği koruyan, doğrudan içerikte kullanılabilecek olgusal çerçeve."},
                    "onem_puani": {"type": "number", "description": "0-10; ekonomik/pratik önem, şaşırtıcılık, kanıt gücü ve tartışma potansiyeli birlikte."}
                },
                "required": ["kategori", "bulgu", "neden_turkiyede_ilginc", "guvenli_anlatim", "onem_puani"]
            }
        },
        "arastirma_notu": {"type": "string"}
    },
    "required": ["facts", "turkiye_satis_durumu", "turkiye_ilgi_sinyalleri"],
}


EDITORIAL_SCHEMA = {
    "type": "object",
    "properties": {
        "story_options": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "isim": {"type": "string"},
                    "kategori": {"type": "string"},
                    "fact_strength": {"type": "number"},
                    "turkish_audience_relevance": {"type": "number"},
                    "economic_or_practical_impact": {"type": "number"},
                    "surprise_gap": {"type": "number"},
                    "visual_support": {"type": "number"},
                    "shareability": {"type": "number"},
                    "repetition_risk": {"type": "number"},
                    "toplam_oncelik": {"type": "number"},
                    "dayanak": {"type": "string"}
                },
                "required": ["isim", "kategori", "fact_strength", "turkish_audience_relevance", "economic_or_practical_impact", "surprise_gap", "visual_support", "shareability", "repetition_risk", "toplam_oncelik", "dayanak"]
            }
        },
        "core_story": {"type": "string"},
        "selected_story_index": {"type": "integer", "description": "story_options içindeki seçilen adayın 0 tabanlı index'i."},
        "selected_story_category": {"type": "string"},
        "selection_rationale": {"type": "string", "description": "En yüksek öncelikli açı seçildiyse neden; seçilmediyse kanıta dayalı istisna gerekçesi."},
        "why_it_matters": {"type": "string"},
        "primary_facts": {"type": "array", "items": {"type": "string"}},
        "visual_moments": {"type": "array", "items": {"type": "string"}},
        "audience_trigger": {"type": "string"},
        "tone": {"type": "string"},
        "things_to_avoid": {"type": "array", "items": {"type": "string"}},
        "potential_hook_territories": {"type": "array", "items": {"type": "string"}},
        "discussion_territory": {"type": "string", "description": "Threads için tartışma potansiyeli olan açı."}
    },
    "required": ["story_options", "core_story", "selected_story_index", "selected_story_category", "selection_rationale", "why_it_matters", "primary_facts", "audience_trigger", "tone"],
}

CAPTION_SCHEMA = {"type": "object", "properties": {"reels_aciklamasi": {"type": "string"}, "reels_hashtagleri": {"type": "array", "items": {"type": "string"}}}, "required": ["reels_aciklamasi", "reels_hashtagleri"]}
THREADS_SCHEMA = {"type": "object", "properties": {"threads_aciklamasi": {"type": "string", "description": "280-500 karakter, 3-5 tamamlanmış cümle. Soru cümlesi ve hashtag yok; caption yeniden yazımı değil."}}, "required": ["threads_aciklamasi"]}
QA_SCHEMA = {
    "type": "object",
    "properties": {
        "fact_check": {"type": "string"}, "model_check": {"type": "string"}, "video_check": {"type": "string"},
        "current_data_check": {"type": "string"}, "cover_check": {"type": "string", "description": "Yalnız SEÇİLEN KAPAK başlığını açılışla karşılaştır; seçili başlık yoksa kapak doğrulanmamış kalır, çekirdeği bloklama."},
        "hook_check": {"type": "string", "description": "DUO'da Fact Lock destekli somut vaat ve cevabın hemen tüketilmemesi; SOLO'da mevcut genel hook ölçütü."},
        "curiosity_arc_check": {"type": "string", "description": "DUO-only: açılış vaadi orta bölümde aşamalı gelişiyor mu; SOLO'da uygulanmaz ve kararı etkilemez."},
        "payoff_check": {"type": "string", "description": "DUO-only: final açılış vaadini karşılıyor mu; SOLO'da uygulanmaz ve kararı etkilemez."},
        "visual_match_check": {"type": "string", "description": "Seçilen hook ve varsa SEÇİLEN KAPAK başlığının forensic timeline ile uyumu; kapak yoksa yalnız kapak doğrulanmamış kalır."},
        "repetition_check": {"type": "string", "description": "Çıktı katmanlarında gereksiz tekrarı değerlendir; DUO'da callback'i yanlışlıkla tekrar sayma, SOLO'da mevcut ölçütü koru."},
        "tts_check": {"type": "string", "description": "DUO'da temiz TTS transkriptinde söz alma ritmi ve aynı-speaker düşünce bloklarını değerlendir; SOLO'da mevcut genel TTS/doğallık ölçütünü uygula."},
        "length_check": {"type": "string"}, "caption_check": {"type": "string"}, "hashtag_check": {"type": "string"},
        "threads_check": {"type": "string"}, "brand_check": {"type": "string"}, "tone_check": {"type": "string"},
        "viral_priority_check": {"type": "string"},
        "narrative_axis_check": {"type": "string", "description": "ANLATI EKSENİ DENETİMİ (ZORUNLU, DUO ve SOLO): anlatı ekseni kilidiyle uyum. Tek bir PASS/FAIL hükmü ve metne bağlı kısa gerekçe yaz; örn. 'PASS: eksen kilidiyle uyumlu, kanıtsız teknik iddia yok'. Boş/çok kelimeli belirsiz cevap QA'yı doğrulanamaz yapar."},
        "duo_check": {"type": "string", "description": "DUO'da anlamlı/bağımlı cevapları bağımsız monologlardan ayır; SOLO'da yalnız gerçek tek-speaker ihlalini değerlendir."},
        "overall": {"type": "string"},
        "regeneration_targets": {"type": "array", "items": {"type": "string"}}
    },
    "required": ["tone_check", "viral_priority_check", "narrative_axis_check",
                  "overall", "regeneration_targets"],
}

# ==========================================
# AGENTİK SİSTEM İÇİN YENİ ŞEMALAR (4 AJAN)
# ==========================================

DETECTIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "kronik_sikayetler": {"type": "array", "items": {"type": "string"}, "description": "Forumlardaki en absürt ve sinir bozucu kronik şikayetler."},
        "turkiye_ozel_magduriyet": {"type": "string", "description": "Vergi, ÖTV veya yol şartlarına dair Türk izleyicisini tetikleyen veri."},
        "viral_kan_mali": {"type": "string", "description": "Dedektifin bulduğu en kışkırtıcı, tek cümlelik ham bilgi."}
    },
    "required": ["kronik_sikayetler", "turkiye_ozel_magduriyet", "viral_kan_mali"]
}

HOOK_GEN_SCHEMA = {
    "type": "object",
    "properties": {
        "secilen_sablon": {"type": "string", "enum": ["Efsane_Curutme", "Ters_Kose", "Negatif_Uyari"]},
        "kapak_basliklari": {
            "type": "array",
            "description": (
                "[Kural: Reels Kapak Yazısı Formatı] TAM 5 FARKLI kapak alternatifi; tek başlık ASLA yeterli değildir. "
                "Her alternatif iki katman: ust = dikkat çekici kanca, TAMAMI BÜYÜK HARF, 2-4 kelime (kaydırmayı durdurur, merak uyandırır); "
                "alt = tamamlayıcı detay, cümle düzeni (yalnızca ilk harf büyük), 4-7 kelime (merakı açıklar, izlemek için sebep verir)."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "ust": {"type": "string", "description": "ÜST BAŞLIK: 2-4 kelime, TAMAMI BÜYÜK HARF."},
                    "alt": {"type": "string", "description": "Alt başlık: 4-7 kelime, yalnızca ilk harf büyük."},
                    "vurgu": {"type": "string", "description": "Alt başlıktan BİREBİR alınmış 1-3 kelimelik en önemli ifade (rakam/isim/sonuç); kapakta altın sarısı vurgulanır."}
                },
                "required": ["ust", "alt"]
            }
        },
        "kapak_metni": {"type": "string", "description": "En güçlü alternatifin ÜST başlığı (2-4 kelime, TAMAMI BÜYÜK HARF). kapak_basliklari[0].ust ile aynı."},
        "ilk_3_saniye_kanca": {"type": "string", "description": "Seslendirmenin ilk cümlesi. İzleyiciyi şok etmeli; kapak başlığını birebir tekrar etmemeli."}
    },
    "required": ["secilen_sablon", "kapak_basliklari", "kapak_metni", "ilk_3_saniye_kanca"]
}

SCRIPT_WRITER_SCHEMA = {
    "type": "object",
    "properties": {
        "segments": {
            "type": "array",
            "description": "DUO modunda her segment aynı konuşmacının kesintisiz söz aldığı tek düşünce bloğudur; yalnız anlamlı söz değişiminde yeni segment aç. Bir segmentin text alanı çoğu zaman 2-3 cümledir: her cümle için yeni segment açmak, aynı konuşmacının sözünü parçalamak veya tek cümlelik bloklardan oluşan kadın-erkek paslaşması üretmek YANLIŞTIR. SOLO modunda bu DUO kuralını uygulama; mevcut tek-anlatıcı talimatını izle.",
            "items": {
                "type": "object",
                "properties": {
                    "speaker": {"type": "string", "enum": ["female", "male"], "description": "DUO'da konuşmacı; SOLO'da her segment aynı seçili anlatıcıya aittir (SOLO_FEMALE=female, SOLO_MALE=male)."},
                    "tts_tag": {"type": "string", "description": "Yalnızca bu alan; HER repliğe uygun bir duygu/tepki etiketi yaz, boş bırakma. Örn: [vurgulu], [alaycı], [savunarak], [şaşırarak], [gülerek], [meraklı], [heyecanlı], [kızgin], [fısıldayarak], [duraksayarak]. Etiketleri tekdüze yapma. Konuşulan text'e yazma; TTS bu kelimeleri okumaz. DUO'da prosodiye çevrilir; SOLO tek Part'ta segment etiketleri TTS prosodisine gönderilmez, yalnız genel anlatım stili kullanılır."},
                    "text": {"type": "string"}
                },
                "required": ["speaker", "tts_tag", "text"]
            }
        },
        "yorum_tetikleyici_soru": {"type": "string", "description": "Kanıtla desteklenen sonuca ayrı, yalnız bu alanda yazılan ve sistemin en sona eklediği kışkırtıcı tartışma sorusu; segments'e kopyalama."}
    },
    "required": ["segments", "yorum_tetikleyici_soru"]
}

CRITIC_SCALAR_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 1, "maximum": 10},
        "approved": {"type": "boolean"},
        "feedback": {"type": "string", "description": "Onaylanmadıysa yazar ajana verilecek tek ve net revize talimatı."},
    },
    "required": ["score", "approved", "feedback"],
}

CRITIC_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 1, "maximum": 10, "description": "Boyut puanlarından bağımsız genel senaryo puanı."},
        "dimensions": {
            "type": "object",
            "properties": {
                "hook": {
                    "type": "object", "properties": {"score": {"type": "integer", "minimum": 1, "maximum": 10}, "reason": {"type": "string", "minLength": 1}},
                    "required": ["score", "reason"],
                },
                "curiosity_arc": {
                    "type": "object", "properties": {"score": {"type": "integer", "minimum": 1, "maximum": 10}, "reason": {"type": "string", "minLength": 1}},
                    "required": ["score", "reason"],
                },
                "dialogue_reciprocity": {
                    "type": "object", "properties": {"score": {"type": "integer", "minimum": 1, "maximum": 10}, "reason": {"type": "string", "minLength": 1}},
                    "required": ["score", "reason"],
                },
                "rhythm": {
                    "type": "object", "properties": {"score": {"type": "integer", "minimum": 1, "maximum": 10}, "reason": {"type": "string", "minLength": 1}},
                    "required": ["score", "reason"],
                },
                "payoff": {
                    "type": "object", "properties": {"score": {"type": "integer", "minimum": 1, "maximum": 10}, "reason": {"type": "string", "minLength": 1}},
                    "required": ["score", "reason"],
                },
            },
            "required": ["hook", "curiosity_arc", "dialogue_reciprocity", "rhythm", "payoff"],
        },
        "approved": {"type": "boolean", "description": "Yalnızca genel puan >= 7 VE mod için gerekli her kalite boyutu >= 6 ise true."},
        "feedback": {"type": "string", "description": "Red durumunda başarısız boyutu ve Writer'ın uygulayacağı kısa düzeltmeyi söyle."}
    },
    "required": ["score", "dimensions", "approved", "feedback"]
}

METADATA_GEN_SCHEMA = {
    "type": "object",
    "properties": {
        "reels_baslik": {"type": "string"},
        "reels_aciklama": {"type": "string"},
        "reels_hashtag": {"type": "array", "items": {"type": "string"}}
    },
    "required": ["reels_baslik", "reels_aciklama", "reels_hashtag"]
}



KAPAK_UZMAN_SCHEMA = {
    "type": "object",
    "properties": {
        "degerlendirmeler": {
            "type": "array",
            "description": "Her kapak adayı için puanlama (index = adayın 0 tabanlı sırası).",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "durdurma_gucu": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Küçük önizlemede kaydırmayı durdurma gücü."},
                    "merak_acigi": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Cevabı vermeden izletme isteği."},
                    "netlik": {"type": "integer", "minimum": 0, "maximum": 10, "description": "2 saniyede anlaşılırlık."},
                    "dogruluk": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Fact Lock ile uyum; desteksiz iddia varsa düşük."},
                    "video_uyumu": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Videonun gerçekte vadettiği şeyle uyum."},
                    "gerekce": {"type": "string"}
                },
                "required": ["index", "durdurma_gucu", "merak_acigi", "netlik", "dogruluk", "video_uyumu", "gerekce"]
            }
        },
        "secilen_index": {"type": "integer", "description": "Bu videoyu en çok patlatacak adayın index'i."},
        "secim_gerekcesi": {"type": "string"}
    },
    "required": ["degerlendirmeler", "secilen_index", "secim_gerekcesi"]
}


KAPAK_KARE_SCHEMA = {
    "type": "object",
    "properties": {
        "degerlendirmeler": {
            "type": "array",
            "description": "Her aday kare için puanlama (kare = adayın etiketindeki numara).",
            "items": {
                "type": "object",
                "properties": {
                    "kare": {"type": "integer"},
                    "ozne_netligi": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Ana özne (araç) net, bütün ve tanınabilir mi?"},
                    "ust_alan_temizligi": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Karenin üst %20-45 bölgesi (yazı gelecek yer) temiz mi? Logo/yüz/ekran yazısı/önemli detay varsa düşük."},
                    "kompozisyon": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Özne alt-orta bölgede, açı ve ışık çekici mi?"},
                    "keskinlik": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Odak keskin mi? Hareket bulanıklığı veya geçiş/fade karesi düşük."},
                    "pozlama": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Ana özne karanlıkta kayboluyor ya da parlak alanlarda detaylar patlıyor mu?"},
                    "baslik_uyumu": {"type": "integer", "minimum": 0, "maximum": 10, "description": "Görsel seçilen başlığın vaadini destekliyor mu?"},
                    "gerekce": {"type": "string"}
                },
                "required": ["kare", "ozne_netligi", "ust_alan_temizligi", "kompozisyon", "keskinlik", "pozlama", "baslik_uyumu", "gerekce"]
            }
        },
        "secilen_kare": {"type": "integer"},
        "secim_gerekcesi": {"type": "string"}
    },
    "required": ["degerlendirmeler", "secilen_kare", "secim_gerekcesi"]
}
