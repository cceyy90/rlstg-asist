"""Kapak orkestrasyonu: seçilen başlık + seçilen kare → kapak JPG + video katmanı.

Çağıran (pipeline) sonucu `video_ve_sesi_birlestir(..., kapak=sonuc)` ile videoya
ekler. Herhangi bir adım düşerse None döner; üretim kapaksız devam eder.
"""
from pathlib import Path

from core.kapak_kare import kapak_karesi_sec
from core.kapak_render import kapak_olustur


def kapak_hazirla(router, video_yolu, sure, reels_state, video_state, fact_state, editorial_state,
                  kullanici_notu, log, klasor, kare_filtre=None):
    """Dönüş: render için gereken yollar + rapor bilgisi sözlüğü veya None.

    `kare_filtre` yalnızca tam çözünürlüklü kapak karesine uygulanır; böylece
    kapak, teslim edilecek videonun kadrajıyla (ör. dikey kompozisyon) aynı olur.
    """
    reels = reels_state if isinstance(reels_state, dict) else {}
    basliklar = [b for b in (reels.get("kapak_basliklari") or []) if isinstance(b, dict)]
    if not basliklar or not str(basliklar[0].get("ust") or "").strip():
        log("⚠️ Kapak başlığı yok; kapak sekansı atlandı.")
        return None
    secili = basliklar[0]  # Reels uzmanının seçtiği (veya ajan düşmüşse 1.) başlık
    klasor = Path(klasor)
    kare = kapak_karesi_sec(
        router, video_yolu, sure, secili, video_state, fact_state, editorial_state, log,
        klasor, kullanici_notu=kullanici_notu, kare_filtre=kare_filtre,
    )
    if not kare:
        log("⚠️ Kapak karesi çıkarılamadı; kapak sekansı atlandı.")
        return None
    jpg, png = klasor / "kapak.jpg", klasor / "katman.png"
    bilgi = kapak_olustur(kare["yol"], secili.get("ust", ""), secili.get("alt", ""), secili.get("vurgu", ""), jpg, png, log)
    log(f"🎨 Kapak görseli hazır: {bilgi['genislik']}x{bilgi['yukseklik']} | başlık {bilgi['ust_satir']}+{bilgi['alt_satir']} satır.")
    return {
        "kapak_jpg": str(jpg),
        "katman_png": str(png),
        "genislik": bilgi["genislik"],
        "yukseklik": bilgi["yukseklik"],
        "saniye": kare["saniye"],
        "kare_kaynagi": kare.get("kaynak"),
        "kare_gerekcesi": str((kare.get("rapor") or {}).get("secim_gerekcesi") or ""),
        "ust": secili.get("ust", ""),
        "alt": secili.get("alt", ""),
        "baslik_kaynagi": (reels.get("kapak_secim") or {}).get("kaynak"),
    }
