"""Kapak başlığı seçimi: 5 adaydan videoyu en çok patlatacak olanı 'Reels uzmanı'
ajanı seçer.

Hook ajanı 5 alternatif üretir (core.agentic). Eskiden videoya yazılan hep
1. sıradaki idi; kimse "hangisi patlatır" diye değerlendirmiyordu. Burada ayrı
bir ajan adayları durdurma gücü, merak, netlik, doğruluk ve video uyumuna göre
puanlar ve 1 tanesini seçer. Ajan düşerse aday sırası değişmez; ilk başlık
seçilmiş/doğrulanmış sayılmaz, üretim bloke olmaz.
"""
import math

from core.agentic import _istek_profili, _object_state_or_empty, _run_timed
from core.config import KAPAK_MODELLERI
from core.fiyat_kilidi import fiyat_talimati
from core.otv_kilidi import vergi_kilidi_talimati
from core.prompts import (
    durumu_metne_donustur, girdi_birlestir, icerik_tonu_talimati,
    kullanici_notu_icerik, kullanici_notu_kurallari, kullanici_notu_temizle,
)
from core.schemas import KAPAK_UZMAN_SCHEMA

# Ağırlıklar toplamı 1.0. Doğruluk ayrıca kapı görevi görür (bkz. DOGRULUK_ESIGI).
AGIRLIKLAR = {
    "durdurma_gucu": 0.30,
    "merak_acigi": 0.25,
    "netlik": 0.15,
    "dogruluk": 0.20,
    "video_uyumu": 0.10,
}
DOGRULUK_ESIGI = 5

KAPAK_UZMAN_PROMPTU = (
    "Sen Instagram Reels'te milyonlarca izlenme alan Türk otomobil sayfalarının kapak ve kanca editörüsün. "
    "Sana BU VİDEO için 5 kapak başlığı adayı (ÜST + Alt) verilecek. Görevin 'hangisi güzel' demek değil: "
    "'Bu videoyu hangisi patlatır?' sorusuna cevap vermek.\n\n"
    "HER ADAYI 0-10 PUANLA:\n"
    "- durdurma_gucu: Telefonda küçük önizlemede, akışı kaydırırken ilk yarım saniyede gözü yakalar mı? Somut isim/rakam, sürpriz, çarpışma var mı?\n"
    "- merak_acigi: Cevabı vermeden izletiyor mu? 'Neden?' veya 'Ne oldu?' sorusu doğuruyor mu? Her şeyi söyleyen başlık düşük puan alır.\n"
    "- netlik: 2 saniyede anlaşılıyor mu? Bulanık, soyut, kelime oyunuyla boğulmuş başlık düşük puan alır.\n"
    "- dogruluk: Fact Lock'ta OBSERVED/VERIFIED olan olgulara mı dayanıyor? Desteksiz rakam/iddia, uydurma karşılaştırma veya Türkiye'de satılmayan aracı satılıyormuş gibi gösteren ifade VARSA en fazla 3 ver.\n"
    "- video_uyumu: Video ve seslendirme gerçekten bu vaadi karşılıyor mu? Videonun vermediği şeyi vaat eden tık tuzağı en fazla 3 alır.\n\n"
    "KURALLAR:\n"
    "- Jenerik kalıplar ('BUNU KİMSE SÖYLEMEDİ', 'HERKES YANLIŞ BİLİYOR', 'GERÇEK ŞOK' gibi somut dayanağı olmayanlar) düşük durdurma_gucu ve merak_acigi alır.\n"
    "- Her adayın gerekçesi tek kısa cümle olsun.\n"
    "- secilen_index: genel olarak en çok patlatacak ADAYIN index'i; doğruluğu 5'in altında olan aday seçilemez.\n"
    "- Başlık yeniden YAZMA; yalnızca değerlendir ve seç."
)


def _kisa_liste(deger, n):
    if isinstance(deger, list):
        return [str(x)[:220] for x in deger[:n] if str(x or "").strip()]
    return []


def _video_ozeti(video_state):
    state = _object_state_or_empty(video_state)
    kimlik = state.get("video_identity") if isinstance(state.get("video_identity"), dict) else {}
    timeline = []
    for olay in (state.get("timeline") or [])[:8]:
        if isinstance(olay, dict) and str(olay.get("olay") or "").strip():
            timeline.append(str(olay.get("olay"))[:160])
    return {
        "video_identity": kimlik,
        "observed_facts": _kisa_liste(state.get("observed_facts"), 12),
        "timeline": timeline,
    }


def _editorial_ozeti(editorial_state):
    state = _object_state_or_empty(editorial_state)
    return {
        k: state.get(k) for k in (
            "core_story", "why_it_matters", "audience_trigger", "selected_story_category", "discussion_territory",
        ) if state.get(k)
    }


def _adaylari_metne_dok(basliklar):
    satirlar = []
    for i, b in enumerate(basliklar):
        satirlar.append(f"[{i}] ÜST: {b.get('ust', '')} | ALT: {b.get('alt', '')}")
    return "\n".join(satirlar)


def agirlikli_skor(degerlendirme):
    """0-10 alt puanlardan ağırlıklı toplam (eksik/hatalı alan 0 sayılır)."""
    toplam = 0.0
    for alan, agirlik in AGIRLIKLAR.items():
        try:
            puan = float(degerlendirme.get(alan))
            puan = max(0.0, min(10.0, puan)) if math.isfinite(puan) else 0.0
        except (TypeError, ValueError):
            puan = 0.0
        toplam += puan * agirlik
    return round(toplam, 2)


def secimi_coz(uzman_state, aday_sayisi):
    """Uzman çıktısından (secilen_index, puanlı liste, kaynak) üretir.

    Modelin seçimi geçerliyse ve doğruluğu eşikteyse korunur; aksi halde
    doğruluk eşiğini geçen en yüksek ağırlıklı skor seçilir; hiçbiri yoksa 0
    yalnız geriye uyumlu aday sırasıdır, `varsayilan` seçilmiş sayılmaz.
    """
    state = _object_state_or_empty(uzman_state)
    puanlar = {}
    ham_liste = state.get("degerlendirmeler")
    for ham in ham_liste if isinstance(ham_liste, list) else []:
        if not isinstance(ham, dict):
            continue
        try:
            idx = int(ham.get("index"))
        except (TypeError, ValueError):
            continue
        if not 0 <= idx < aday_sayisi or idx in puanlar:
            continue
        kopya = dict(ham)
        kopya["index"] = idx
        kopya["skor"] = agirlikli_skor(ham)
        puanlar[idx] = kopya
    liste = [puanlar[i] for i in sorted(puanlar)]

    def _dogru(idx):
        try:
            puan = float(puanlar[idx].get("dogruluk"))
            return math.isfinite(puan) and DOGRULUK_ESIGI <= puan <= 10
        except (TypeError, ValueError, KeyError):
            return False

    try:
        model_secimi = int(state.get("secilen_index"))
    except (TypeError, ValueError):
        model_secimi = -1
    if model_secimi in puanlar and _dogru(model_secimi):
        return model_secimi, liste, "model"
    uygun = [i for i in puanlar if _dogru(i)]
    if uygun:
        return max(uygun, key=lambda i: (puanlar[i]["skor"], -i)), liste, "skor"
    return 0, liste, "varsayilan"


def basliklari_sirala(basliklar, secilen_index):
    """Seçilen başlığı 1. sıraya alır (diğerlerinin sırası korunur) ve işaretler."""
    kopyalar = [dict(b) for b in basliklar]
    if not kopyalar:
        return []
    for item in kopyalar:
        item.pop("secilen", None)
    if secilen_index is None:
        return kopyalar
    if not isinstance(secilen_index, int) or not 0 <= secilen_index < len(kopyalar):
        secilen_index = 0
    secilen = kopyalar.pop(secilen_index)
    secilen["secilen"] = True
    return [secilen] + kopyalar


def kapak_basligini_sec(router, basliklar, video_state, fact_state, editorial_state, seslendirme, log,
                        ton=None, kullanici_notu="", turkiye_kancasi=""):
    """(secilen_index, rapor) döner. Hata/boş çıktıda (0, rapor kaynak='varsayilan')."""
    kullanici_notu = kullanici_notu_temizle(kullanici_notu)
    baglam = {
        "VIDEO": _video_ozeti(video_state),
        "EDİTORYAL": _editorial_ozeti(editorial_state),
        "SESLENDİRME": str(seslendirme or "")[:1800],
        "TÜRKİYE İLGİ KANCASI": str(turkiye_kancasi or "")[:300],
    }
    content = girdi_birlestir(
        durumu_metne_donustur("VIDEO ÖZETİ", baglam["VIDEO"]),
        durumu_metne_donustur("FACT LOCK", fact_state),
        durumu_metne_donustur("EDİTORYAL ÖZET", baglam["EDİTORYAL"]),
        durumu_metne_donustur("SESLENDİRME METNİ", baglam["SESLENDİRME"]),
        durumu_metne_donustur("TÜRKİYE İLGİ KANCASI", baglam["TÜRKİYE İLGİ KANCASI"]),
        kullanici_notu_icerik(kullanici_notu),
        durumu_metne_donustur("KAPAK ADAYLARI", _adaylari_metne_dok(basliklar)),
    )
    prompt = (
        KAPAK_UZMAN_PROMPTU
        + vergi_kilidi_talimati(fact_state)
        + fiyat_talimati(fact_state)
        + kullanici_notu_kurallari(kullanici_notu)
        + icerik_tonu_talimati(ton, "Kapak Seçimi")
    )
    try:
        with _istek_profili(router, "metin"):
            sonuc, model = _run_timed(
                log, "🏆 Kapak Uzmanı Ajan (başlık seçimi)",
                lambda: router.metin_uret(
                    content, prompt, KAPAK_UZMAN_SCHEMA, log,
                    arama_kullan=False, model_listesi=KAPAK_MODELLERI,
                ),
            )
    except Exception as exc:
        log(f"⚠️ Kapak Uzmanı kullanılamadı; ilk başlık yalnız aday olarak korunuyor, seçilmiş sayılmıyor: {type(exc).__name__}: {str(exc)[:160]}")
        return 0, {"kaynak": "varsayilan", "secilen_index": None, "degerlendirmeler": [], "secim_gerekcesi": "", "model": "hata"}
    index, liste, kaynak = secimi_coz(sonuc, len(basliklar))
    rapor = {
        "kaynak": kaynak,
        "model": model,
        "secilen_index": index if kaynak != "varsayilan" else None,
        "degerlendirmeler": liste,
        "secim_gerekcesi": str(_object_state_or_empty(sonuc).get("secim_gerekcesi") or "")[:400],
    }
    return index, rapor
