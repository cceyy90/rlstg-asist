"""Kapak karesi seçimi: videodan en iyi kapak anını bulur.

Akış:
  1. Videodan ~16 aday kare çıkarılır (eşit aralık + Forensic'in `kapak_ani_saniye`
     ipucu çevresi), küçük çözünürlükte.
  2. Kodla elenir: siyah/beyaz, bulanık (hareket), birbirine çok benzeyen kareler.
  3. En iyi ≤10 kare seçilen başlıkla birlikte Gemini'ye GÖRSEL olarak gösterilir;
     ajan özne netliği, yazı alanı temizliği, kompozisyon, keskinlik ve başlık
     uyumuna göre puanlar ve 1 kare seçer.
  4. Ajan düşerse yerel skorla (keskinlik/pozlama/kontrast + ipucuna yakınlık)
     seçilir. Seçilen anın TAM ÇÖZÜNÜRLÜKLÜ karesi çıkarılır.
Hiçbir adımda üretim bloke olmaz: en kötü durumda ipucu/orta nokta karesi kullanılır.
"""
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageFilter, ImageStat

from core.agentic import _istek_profili, _object_state_or_empty, _run_timed
from core.config import KAPAK_MODELLERI
from core.media import FFMPEG_BIN
from core.otv_kilidi import vergi_kilidi_talimati
from core.prompts import durumu_metne_donustur, kullanici_notu_kurallari, kullanici_notu_temizle
from core.schemas import KAPAK_KARE_SCHEMA

ADAY_ADEDI = 16
GEMINI_ADAY_MAX = 10
ADAY_MIN_ARALIK = 0.25          # saniye: bu kadar yakın kareler tekrar sayılır
ADAY_YUKSEKLIK = 720            # Gemini'ye giden küçük karelerin yüksekliği
IPUCU_BONUSU = 0.15             # yerel seçimde ipucuna yakın kareye bonus
IPUCU_YAKINLIK = 1.0            # saniye

AGIRLIKLAR = {
    "ozne_netligi": 0.25,
    "ust_alan_temizligi": 0.25,
    "kompozisyon": 0.20,
    "keskinlik": 0.15,
    "baslik_uyumu": 0.15,
}
# Kapı: bulanık ya da yazı alanı dolu kare seçilemez.
KESKINLIK_ESIGI = 4
UST_ALAN_ESIGI = 4

KARE_UZMAN_PROMPTU = (
    "Sen Instagram Reels kapak art direktörüsün. Sana bir videodan çıkarılmış ADAY KARELER ve seçilmiş kapak başlığı verilecek. "
    "Başlık bu karenin ÜST kısmına (yaklaşık %22-45 bölgesine) yazılacak; karenin ana öznesi (araç) alt-orta bölgede (%45-72) görünecek. "
    "Görevin: bu başlıkla birlikte telefonda küçük önizlemede en çok tıklanacak kareyi seçmek.\n\n"
    "HER KAREYİ 0-10 PUANLA:\n"
    "- ozne_netligi: Ana özne bütün, tanınabilir ve ilgi çekici mi? Yarım kesilmiş, uzak, önü engellenmiş özne düşük.\n"
    "- ust_alan_temizligi: Üst %20-45 bölgesinde logo, yüz, ekran yazısı, önemli detay, parlak ışık kaynağı var mı? Temiz gökyüzü/arka plan yüksek; yazının altında kalacak önemli detay düşük.\n"
    "- kompozisyon: Özne alt-orta bölgede mi, açı çekici mi (3/4 ön açı, yakın plan far/iç mekan gibi dikkat çekici anlar), ışık güzel mi?\n"
    "- keskinlik: Odak keskin mi? Hareket bulanıklığı, geçiş/fade karesi, siyah veya aşırı parlak kare düşük.\n"
    "- baslik_uyumu: Görüntü başlığın vaadini destekliyor mu? (Fiyat başlığına araç net görünmeli; teknoloji başlığına ilgili detay.)\n\n"
    "KURALLAR:\n"
    "- Videoda zaten büyük metin/filigran/altyazı olan kareler, yazı karışacağı için düşük ust_alan_temizligi alır.\n"
    "- secilen_kare: genel olarak en iyi KARENİN numarası; keskinliği veya üst alan temizliği 4'ün altında olan kare seçilemez.\n"
    "- Her karenin gerekçesi tek kısa cümle olsun."
)


# --- Zaman ve kare çıkarma --------------------------------------------------

def aday_zamanlari(sure, ipucu=None, adet=ADAY_ADEDI):
    """Eşit aralıklı + ipucu çevresindeki saniyeler (başı/sonu hariç, tekrarsız)."""
    try:
        sure = float(sure)
    except (TypeError, ValueError):
        return [0.0]
    if sure <= 0:
        return [0.0]
    bas = min(max(0.3, sure * 0.05), max(0.0, sure - 0.1))
    son = max(bas, sure * 0.95 - 0.1)
    if adet <= 1 or son - bas < 0.2:
        zamanlar = [(bas + son) / 2]
    else:
        adim = (son - bas) / (adet - 1)
        zamanlar = [bas + i * adim for i in range(adet)]
    ipucular = []
    try:
        ipucu = float(ipucu)
        if 0 <= ipucu <= sure:
            ipucular = [ipucu - 0.4, ipucu, ipucu + 0.4]
    except (TypeError, ValueError):
        pass
    ust = max(0.0, sure - 0.1)
    tum = sorted({round(min(max(t, 0.0), ust), 2) for t in zamanlar + ipucular})
    sonuc = []
    korunan = {round(min(max(t, 0.0), ust), 2) for t in ipucular}
    for t in tum:
        if not sonuc or t - sonuc[-1] >= ADAY_MIN_ARALIK or t in korunan:
            sonuc.append(t)
    return sonuc


def kare_cikar(video_yolu, saniye, hedef_yolu, max_yukseklik=None, zaman_asimi=60, vf=None):
    """Videodan tek kare (JPG) çıkarır. Başarılıysa True."""
    komut = [FFMPEG_BIN, "-y", "-ss", f"{float(saniye):.3f}", "-i", str(video_yolu), "-frames:v", "1"]
    filtreler = []
    if max_yukseklik:
        filtreler.append(f"scale=-2:'min({int(max_yukseklik)},ih)'")
    if vf:
        # Kapak karesi, videonun teslim edilecek kadrajıyla aynı olmalı (bkz. core.dikey).
        filtreler.append(vf)
    if filtreler:
        komut += ["-vf", ",".join(filtreler)]
    komut += ["-q:v", "2", str(hedef_yolu)]
    try:
        sonuc = subprocess.run(komut, capture_output=True, text=True, timeout=zaman_asimi)
    except Exception:
        return False
    return sonuc.returncode == 0 and os.path.exists(hedef_yolu) and os.path.getsize(hedef_yolu) > 1000


# --- Yerel kalite ölçümü ----------------------------------------------------

_LAPLACE = ImageFilter.Kernel((3, 3), (0, 1, 0, 1, -4, 1, 0, 1, 0), scale=1, offset=128)


def kare_kalitesi(yol):
    """Keskinlik (Laplace varyansı), parlaklık, kontrast ve küçük imza."""
    with Image.open(yol) as im:
        gri = im.convert("L")
    gri.thumbnail((320, 320))
    istatistik = ImageStat.Stat(gri)
    keskinlik = ImageStat.Stat(gri.filter(_LAPLACE)).var[0]
    imza = list(gri.resize((16, 16)).tobytes())
    return {
        "keskinlik": float(keskinlik),
        "parlaklik": float(istatistik.mean[0]),
        "kontrast": float(istatistik.stddev[0]),
        "imza": imza,
    }


def yerel_skor(kalite, azami_keskinlik):
    """0-1 arası yerel kalite: göreli keskinlik + pozlama + kontrast."""
    goreli = min(1.0, kalite["keskinlik"] / azami_keskinlik) if azami_keskinlik > 0 else 0.0
    pozlama = 1.0 if 45 <= kalite["parlaklik"] <= 210 else 0.4
    kontrast = min(1.0, kalite["kontrast"] / 60.0)
    return round(0.55 * goreli + 0.25 * pozlama + 0.20 * kontrast, 4)


def _imza_farki(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


def adaylari_hazirla(video_yolu, sure, ipucu, klasor, log, adet=ADAY_ADEDI):
    """Küçük aday kareleri çıkarır, eler ve zamana göre sıralı liste döndürür.

    Her öğe: {id, saniye, yol, kalite, yerel_skor}.
    """
    klasor = Path(klasor)
    klasor.mkdir(parents=True, exist_ok=True)
    zamanlar = aday_zamanlari(sure, ipucu, adet)

    def _cikar(sira_zaman):
        sira, t = sira_zaman
        yol = klasor / f"aday_{sira:02d}.jpg"
        if not kare_cikar(video_yolu, t, yol, max_yukseklik=ADAY_YUKSEKLIK):
            return None
        try:
            return {"saniye": t, "yol": str(yol), "kalite": kare_kalitesi(yol)}
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="kare") as havuz:
        ham = [x for x in havuz.map(_cikar, enumerate(zamanlar)) if x]
    if not ham:
        return []

    # Siyah / aşırı parlak kareler.
    pozlu = [x for x in ham if 18 <= x["kalite"]["parlaklik"] <= 240] or ham
    # Bulanık kareler (medyanın %35'inin altı) — yeterli kare kalıyorsa.
    keskinlikler = sorted(x["kalite"]["keskinlik"] for x in pozlu)
    medyan = keskinlikler[len(keskinlikler) // 2]
    keskin = [x for x in pozlu if x["kalite"]["keskinlik"] >= 0.35 * medyan]
    adaylar = keskin if len(keskin) >= 4 else pozlu
    azami = max(x["kalite"]["keskinlik"] for x in adaylar)
    for x in adaylar:
        x["yerel_skor"] = yerel_skor(x["kalite"], azami)
    # Birbirine neredeyse aynı kareler: yüksek skorlu kalır.
    secilen = []
    for x in sorted(adaylar, key=lambda a: -a["yerel_skor"]):
        if all(_imza_farki(x["kalite"]["imza"], y["kalite"]["imza"]) >= 3.0 for y in secilen):
            secilen.append(x)
    secilen = sorted(secilen[:GEMINI_ADAY_MAX], key=lambda a: a["saniye"])
    for i, x in enumerate(secilen):
        x["id"] = i
    log(f"🖼️ Kapak adayları: {len(zamanlar)} kare çıkarıldı → {len(secilen)} aday kaldı (bulanık/siyah/tekrar elendi).")
    return secilen


# --- Seçim ------------------------------------------------------------------

def agirlikli_skor(degerlendirme):
    toplam = 0.0
    for alan, agirlik in AGIRLIKLAR.items():
        try:
            puan = max(0.0, min(10.0, float(degerlendirme.get(alan))))
        except (TypeError, ValueError):
            puan = 0.0
        toplam += puan * agirlik
    return round(toplam, 2)


def _kapidan_gecer(d):
    try:
        return float(d.get("keskinlik")) >= KESKINLIK_ESIGI and float(d.get("ust_alan_temizligi")) >= UST_ALAN_ESIGI
    except (TypeError, ValueError):
        return False


def yerel_en_iyi(adaylar, ipucu=None):
    """Ajan yokken: yerel skor (+ ipucuna yakınlık bonusu) en yüksek kare."""
    def puan(x):
        bonus = 0.0
        try:
            if ipucu is not None and abs(x["saniye"] - float(ipucu)) <= IPUCU_YAKINLIK:
                bonus = IPUCU_BONUSU
        except (TypeError, ValueError):
            pass
        return x.get("yerel_skor", 0.0) + bonus
    return max(adaylar, key=puan)


def secimi_coz(uzman_state, adaylar, ipucu=None):
    """(secilen_aday, puanli_liste, kaynak). Model seçimi kapıdan geçiyorsa korunur;
    yoksa kapıdan geçen en yüksek skor; hiçbiri yoksa yerel en iyi."""
    state = _object_state_or_empty(uzman_state)
    idler = {x["id"]: x for x in adaylar}
    puanlar = {}
    for ham in state.get("degerlendirmeler") or []:
        if not isinstance(ham, dict):
            continue
        try:
            kare = int(ham.get("kare"))
        except (TypeError, ValueError):
            continue
        if kare not in idler or kare in puanlar:
            continue
        kopya = dict(ham)
        kopya["kare"] = kare
        kopya["skor"] = agirlikli_skor(ham)
        # Model puanını kodla ölçülen yerel kaliteyle harmanla (kararlılık).
        kopya["harman"] = round(kopya["skor"] / 10.0 * 0.8 + idler[kare].get("yerel_skor", 0.0) * 0.2, 4)
        puanlar[kare] = kopya
    liste = [puanlar[k] for k in sorted(puanlar)]
    try:
        model_secimi = int(state.get("secilen_kare"))
    except (TypeError, ValueError):
        model_secimi = -1
    if model_secimi in puanlar and _kapidan_gecer(puanlar[model_secimi]):
        return idler[model_secimi], liste, "model"
    uygun = [k for k in puanlar if _kapidan_gecer(puanlar[k])]
    if uygun:
        return idler[max(uygun, key=lambda k: (puanlar[k]["harman"], -k))], liste, "skor"
    return yerel_en_iyi(adaylar, ipucu), liste, "yerel"


def _gemini_parcalari(adaylar, baslik, video_state, fact_state, editorial_state):
    state = _object_state_or_empty(video_state)
    timeline = []
    for olay in (state.get("timeline") or [])[:10]:
        if isinstance(olay, dict) and str(olay.get("olay") or "").strip():
            timeline.append(f"{olay.get('baslangic', '?')}-{olay.get('bitis', '?')}: {str(olay.get('olay'))[:140]}")
    editorial = _object_state_or_empty(editorial_state)
    baglam = {
        "SEÇİLEN KAPAK BAŞLIĞI": {"ust": baslik.get("ust", ""), "alt": baslik.get("alt", "")},
        "ARAÇ": state.get("video_identity") or {},
        "VİDEO AKIŞI": timeline,
        "ANA HİKAYE": str(editorial.get("core_story") or "")[:300],
    }
    parcalar = [{"text": "\n\n".join(durumu_metne_donustur(k, v) for k, v in baglam.items())}]
    for x in adaylar:
        parcalar.append({"text": f"KARE {x['id']} (videonun {x['saniye']:.1f}. saniyesi):"})
        parcalar.append({"image": Path(x["yol"]).read_bytes(), "mime": "image/jpeg"})
    parcalar.append({"text": "Yukarıdaki karelerin her birini puanla ve en iyisini seç."})
    return parcalar


def kare_sec_ai(router, adaylar, baslik, video_state, fact_state, editorial_state, log, kullanici_notu="", ipucu=None):
    """(secilen_aday, rapor). Ajan düşerse yerel seçim (kaynak='yerel')."""
    kullanici_notu = kullanici_notu_temizle(kullanici_notu)
    if len(adaylar) < 2:
        return adaylar[0], {"kaynak": "tek_aday", "degerlendirmeler": []}
    prompt = KARE_UZMAN_PROMPTU + vergi_kilidi_talimati(fact_state) + kullanici_notu_kurallari(kullanici_notu)
    try:
        with _istek_profili(router, "uzun_metin"):
            sonuc, model = _run_timed(
                log, "🖼️ Kapak Karesi Ajanı (görsel seçim)",
                lambda: router.gorsel_analiz_et(
                    _gemini_parcalari(adaylar, baslik, video_state, fact_state, editorial_state),
                    prompt, KAPAK_KARE_SCHEMA, log, model_listesi=KAPAK_MODELLERI,
                    profil="uzun_metin", etiket="Gemini kapak karesi",
                ),
            )
    except Exception as exc:
        log(f"⚠️ Kapak Karesi Ajanı kullanılamadı; yerel kalite skoruyla seçiliyor: {type(exc).__name__}: {str(exc)[:160]}")
        return yerel_en_iyi(adaylar, ipucu), {"kaynak": "yerel", "model": "hata", "degerlendirmeler": []}
    secilen, liste, kaynak = secimi_coz(sonuc, adaylar, ipucu)
    return secilen, {
        "kaynak": kaynak,
        "model": model,
        "degerlendirmeler": liste,
        "secim_gerekcesi": str(_object_state_or_empty(sonuc).get("secim_gerekcesi") or "")[:400],
    }


def kapak_karesi_sec(router, video_yolu, sure, baslik, video_state, fact_state, editorial_state, log,
                     klasor, kullanici_notu="", kare_filtre=None):
    """Kapak karesini seçer ve TAM ÇÖZÜNÜRLÜKLÜ halini `klasor/kapak_kare.jpg` yapar.

    `kare_filtre` verilirse yalnızca TAM ÇÖZÜNÜRLÜKLÜ kareye uygulanır (teslim
    edilecek kadraj, bkz. core.dikey.dikey_filtresi): kapak görseli videoyla
    aynı kompozisyonda olur. Aday seçimi orijinal karelerle yapılır.
    Dönüş: {"saniye", "yol", "kaynak", "rapor"} veya kare çıkarılamazsa None.
    """
    klasor = Path(klasor)
    klasor.mkdir(parents=True, exist_ok=True)
    try:
        ipucu = float(_object_state_or_empty(video_state).get("kapak_ani_saniye"))
    except (TypeError, ValueError):
        ipucu = None
    adaylar = adaylari_hazirla(video_yolu, sure, ipucu, klasor / "adaylar", log)
    rapor = {"kaynak": "orta_nokta", "degerlendirmeler": []}
    if adaylar:
        secilen, rapor = kare_sec_ai(router, adaylar, baslik, video_state, fact_state, editorial_state, log, kullanici_notu, ipucu)
        saniye = secilen["saniye"]
    else:
        log("⚠️ Aday kare çıkarılamadı; ipucu/orta nokta karesi kullanılacak.")
        try:
            saniye = ipucu if ipucu is not None and 0 <= ipucu <= float(sure) else float(sure) * 0.3
        except (TypeError, ValueError):
            saniye = 0.5
    hedef = klasor / "kapak_kare.jpg"
    if not kare_cikar(video_yolu, saniye, hedef, vf=kare_filtre):
        return None
    log(f"🖼️ Kapak karesi seçildi: {saniye:.2f}. saniye ({rapor.get('kaynak')}).")
    return {"saniye": round(float(saniye), 2), "yol": str(hedef), "kaynak": rapor.get("kaynak"), "rapor": rapor}
