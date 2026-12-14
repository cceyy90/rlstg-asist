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
    rapor = reels.get("kapak_secim")
    rapor = rapor if isinstance(rapor, dict) else {}
    if rapor.get("status") in {"UNVERIFIED", "PENDING"}:
        log("⚠️ Kapak başlığı doğrulanmadı; kare çıkarımı ve kapak sekansı atlandı.")
        return None
    ham = reels.get("kapak_basliklari")
    basliklar = [b for b in ham if isinstance(b, dict)] if isinstance(ham, list) else []
    secili = reels.get("secilen_kapak")
    if (not isinstance(secili, dict) or not str(secili.get("ust") or "").strip()
            or not any(all(str(secili.get(k) or "").strip() == str(b.get(k) or "").strip()
                           for k in ("ust", "alt", "vurgu")) for b in basliklar)):
        secili = next((b for b in basliklar if b.get("secilen") and str(b.get("ust") or "").strip()), None)
    if not secili:
        log("⚠️ Doğrulanmış kapak başlığı yok; kapak sekansı atlandı.")
        return None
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
