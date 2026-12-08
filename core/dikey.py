"""Dikey (9:16) kompozisyon ve Gemini analiz kopyası.

ÖNEMLİ AYRIM (tek doğruluk kaynağı):
- Orijinal video HİÇBİR ZAMAN yeniden kodlanmaz/değiştirilmez. Final render,
  kapak karesi ve medya raporları orijinali kullanır.
- Dikey kompozisyon (blurlu arka plan + ortada ön plan) bir FİLTRE olarak render
  sırasında orijinal kareye uygulanır: `dikey_filtresi()`.
- Gemini'ye gönderilecek küçük dosya ayrı bir ANALİZ KOPYASIDIR:
  `analiz_kopyasi_olustur()`. Bu dosya üretim hattına geri verilmez.

Böylece analiz kopyası küçültülse bile teslim edilen videonun görüntü ve ses
kalitesi orijinalden gelir.
"""
import os
import re
import subprocess
import time

from core.media import (
    FFMPEG_BIN, _ffprobe_bilgi_al, gecici_dosya_yolu, temp_dosya_temizle,
)

HEDEF_W, HEDEF_H = 1080, 1920
# Gemini analiz kopyası için boyut hedefi ve zaman bütçesi.
# Bu bir Telegram limiti değildir (Telegram gelen 20 MB / giden 50 MB). Kopya bu
# hedefin üstünde kalırsa analiz yine yapılır: core.router dosyayı Gemini Files
# API ile yükler. Satır içi gönderim tavanı ayrıdır ve base64 (4/3) payını da
# hesaba katar (bkz. core.router.INLINE_VIDEO_MAKS_MB); bu yüzden 13-18 MB arası
# kopyalar Files API ile gidebilir.
# 30 dakikalık iş bütçesinin kontrolsüz tüketilmemesi için ayrı bir tavan var.
ANALIZ_MAKS_MB = 18.0
ANALIZ_ZAMAN_ASIMI = 300
ANALIZ_PRESET = "superfast"
ANALIZ_CRF = 26
# Boyut sınırı aşılırsa sırayla denenen genişlikler (kademeli küçültme).
KUCULTME_GENISLIKLERI = (1080, 720, 540)
_SES_KOPYALANABILIR = {"aac", "mp3", "alac"}
_HDR_TRC = ("arib-std-b67", "smpte2084")


def _mb(yol):
    try:
        return os.path.getsize(yol) / (1024 * 1024)
    except OSError:
        return 0.0


def _boyutlar(genislik):
    """9:16 hedef boyutu (genişlik çift sayıya yuvarlanır)."""
    g = max(2, int(genislik) // 2 * 2)
    return g, max(2, g * 16 // 9 // 2 * 2)


def _hdr_mi(ffmpeg_ciktisi):
    """`ffmpeg -i` çıktısındaki akış satırından 10/12-bit veya HDR bilgisini okur."""
    for satir in (ffmpeg_ciktisi or "").splitlines():
        if " Video:" not in satir:
            continue
        pix = re.search(r",\s*([a-z0-9_]+)\((?:tv|pc),", satir)
        renk = re.search(r"\((?:tv|pc),\s*([^/,)]+)/([^/,)]+)/([^/,)]+)", satir)
        pix_fmt = pix.group(1) if pix else ""
        renk_uzayi, transfer, primaries = renk.groups() if renk else ("", "", "")
        if any(etiket in pix_fmt for etiket in ("p10", "p12", "p16")):
            return True
        if transfer in _HDR_TRC:
            return True
        if "bt2020" in renk_uzayi or "bt2020" in primaries:
            return True
    return False


def _kare_olcumu(video_yolu):
    """(görünen boyut, hdr_mi). Boyut, döndürme etiketi uygulanmış İLK kareden ölçülür."""
    kare = gecici_dosya_yolu("dikey_kontrol", "jpg")
    try:
        r = subprocess.run(
            [FFMPEG_BIN, "-hide_banner", "-y", "-i", str(video_yolu), "-frames:v", "1", "-q:v", "5", kare],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0 or not os.path.exists(kare):
            return None, False
        from PIL import Image
        with Image.open(kare) as im:
            boyut = im.size
        return boyut, _hdr_mi(r.stderr or "")
    except Exception:
        return None, False
    finally:
        temp_dosya_temizle(kare)


def gorunen_boyut(video_yolu):
    """Döndürme etiketi uygulanmış GERÇEK görüntü boyutu; okunamazsa None."""
    return _kare_olcumu(video_yolu)[0]


def dikey_gerekli(boyut):
    """Yatay/kare videolar 9:16 kompozisyon ister; dikey videolara dokunulmaz."""
    return bool(boyut) and int(boyut[0]) >= int(boyut[1])


def dikey_filtresi(genislik=HEDEF_W):
    """Blurlu arka plan + ortada ön plan filtre grafiği (yeniden kodlama değil).

    Etiketsiz ve tek çıkışlı bir parçadır: `-vf` zincirinin sonuna eklenebildiği
    gibi filter_complex içinde `[0:v]{parça},...` biçiminde de kullanılabilir.
    """
    g, y = _boyutlar(genislik)
    bg_g, bg_y = max(2, g // 4), max(2, y // 4)
    return (
        "split=2[bg][fg];"
        f"[bg]scale={bg_g}:{bg_y}:force_original_aspect_ratio=increase,crop={bg_g}:{bg_y},"
        f"boxblur=12:2,eq=brightness=-0.05,scale={g}:{y},setsar=1[b];"
        f"[fg]scale={g}:-2,setsar=1[f];"
        "[b][f]overlay=(W-w)/2:(H-h)/2"
    )


def _ses_ayarlari(bilgi):
    """(ses kopyalanabilir mi, ses kbps). Kopyalama mümkinse kalite korunur."""
    kodek = str((bilgi or {}).get("audio_codec") or "").lower()
    kbps = int((bilgi or {}).get("audio_bitrate") or 0) // 1000
    if kodek in _SES_KOPYALANABILIR:
        return True, (kbps or 128)
    return False, 128


def _video_kbps(maks_mb, sure, ses_kbps):
    """Analiz kopyası için video bitrate tahmini (ilk adım; gerçek boyut ayrıca ölçülür)."""
    if sure <= 0:
        return 4000
    return int(max(500, min(8000, int(maks_mb * 8192 / sure) - ses_kbps)))


def _kopya_kodla(video_yolu, cikti, zaten_dikey, genislik, kbps, hdr, ses_kopyala, zaman_asimi):
    filtreler = []
    if hdr:
        # Renk dönüşümü YALNIZCA analiz kopyasında; orijinale/render kaynağına uygulanmaz.
        filtreler.append("colorspace=all=bt709:iall=bt2020:fast=1")
    if zaten_dikey:
        if genislik:
            filtreler.append(f"scale={int(genislik)}:-2,setsar=1")
    else:
        # Yatay/kare kaynak: teslim edilecek 9:16 kadrajın aynısı (analiz tutarlılığı).
        filtreler.append(dikey_filtresi(genislik or HEDEF_W))
    filtreler.append("format=yuv420p")
    ses = ["-c:a", "copy"] if ses_kopyala else ["-c:a", "aac", "-b:a", "128k"]
    komut = [
        FFMPEG_BIN, "-y", "-i", str(video_yolu),
        "-vf", ",".join(filtreler),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", ANALIZ_PRESET, "-crf", str(ANALIZ_CRF),
        "-maxrate", f"{int(kbps)}k", "-bufsize", f"{2 * int(kbps)}k",
        "-pix_fmt", "yuv420p",
        *ses, "-movflags", "+faststart", str(cikti),
    ]
    try:
        r = subprocess.run(komut, capture_output=True, text=True, timeout=zaman_asimi)
    except Exception:
        return False
    return r.returncode == 0 and os.path.exists(cikti) and os.path.getsize(cikti) > 1024


def analiz_kopyasi_olustur(video_yolu, log, maks_mb=None, zaman_asimi=None):
    """Gemini'ye gönderilecek AYRI ve küçük analiz kopyası. Orijinale dokunmaz.

    Dönüş: (kopya_yolu | None, bilgi)
      bilgi = {"dikey", "gerekli", "boyut", "orijinal_mb", "mb", "genislik",
               "deneme", "asildi", "neden"}
    Kopya gerekmiyorsa/üretilemezse (None, bilgi) döner ve çağıran orijinali
    kullanır. Asla istisna fırlatmaz.
    """
    maks_mb = float(ANALIZ_MAKS_MB if maks_mb is None else maks_mb)
    zaman_asimi = float(ANALIZ_ZAMAN_ASIMI if zaman_asimi is None else zaman_asimi)
    bilgi = {"dikey": False, "gerekli": False, "boyut": None, "orijinal_mb": 0.0,
             "mb": 0.0, "genislik": None, "deneme": 0, "asildi": False, "neden": ""}
    en_iyi = None
    try:
        boyut, hdr = _kare_olcumu(video_yolu)
        if not boyut:
            bilgi["neden"] = "yön ölçülemedi"
            log("⚠️ Video yönü ölçülemedi; Gemini'ye orijinal video gönderilecek.")
            return None, bilgi
        bilgi["boyut"] = boyut
        bilgi["dikey"] = dikey_gerekli(boyut)     # True → render'da 9:16 kompozisyon şart
        zaten_dikey = not bilgi["dikey"]
        bilgi["orijinal_mb"] = round(_mb(video_yolu), 1)

        if zaten_dikey and bilgi["orijinal_mb"] <= maks_mb:
            bilgi["neden"] = "gerek yok"
            log(f"🧪 Analiz kopyası gerekmedi: video zaten dikey ve "
                f"{bilgi['orijinal_mb']:.1f} MB ≤ {maks_mb:.0f} MB; Gemini orijinali alacak.")
            return None, bilgi

        bilgi["gerekli"] = True
        prob = _ffprobe_bilgi_al(str(video_yolu))
        sure = float(prob.get("duration") or 0.0)
        ses_kopyala, ses_kbps = _ses_ayarlari(prob)
        kbps = _video_kbps(maks_mb, sure, ses_kbps)
        # Dikey videoda ilk adım çözünürlüğü korur (yalnızca bitrate sınırlanır).
        genislikler = (None,) + KUCULTME_GENISLIKLERI[1:] if zaten_dikey else KUCULTME_GENISLIKLERI
        hdr_dusuruldu = False
        bitis = time.monotonic() + zaman_asimi

        denemeler = 0
        i = 0
        while i < len(genislikler) and denemeler < 5:
            denemeler += 1
            genislik = genislikler[i]
            kalan = bitis - time.monotonic()
            if kalan <= 15:
                log("⚠️ Analiz kopyası için süre kalmadı; üretilen en küçük kopya kullanılacak.")
                break
            cikti = gecici_dosya_yolu("analiz", "mp4")
            ok = _kopya_kodla(video_yolu, cikti, zaten_dikey, genislik, kbps,
                              hdr and not hdr_dusuruldu, ses_kopyala, kalan)
            if not ok and hdr and not hdr_dusuruldu:
                hdr_dusuruldu = True
                temp_dosya_temizle(cikti)
                ok = _kopya_kodla(video_yolu, cikti, zaten_dikey, genislik, kbps,
                                  False, ses_kopyala, max(20.0, bitis - time.monotonic()))
            if not ok:
                temp_dosya_temizle(cikti)
                log(f"⚠️ Analiz kopyası adımı başarısız ({genislik or 'orijinal'} genişlik); "
                    "bir sonraki kademe denenecek.")
                i += 1
                continue

            mb = _mb(cikti)
            if en_iyi:
                temp_dosya_temizle(en_iyi[0])
            en_iyi = (cikti, mb, genislik)
            bilgi["deneme"] += 1
            bilgi["mb"] = round(mb, 1)
            bilgi["genislik"] = genislik
            if mb <= maks_mb:
                break
            # Gerçek çıktı boyutuna göre bitrate'i düzelt (VBV/konteyner payı).
            yeni_kbps = max(250, int(kbps * (maks_mb / mb) * 0.9))
            if yeni_kbps >= 800 and yeni_kbps < kbps:
                # Bitrate'te hâlâ pay var: çözünürlük KORUNUR (analiz kopyasında
                # genişlik, metin/etiket okunabilirliğini belirler).
                kbps = yeni_kbps
            else:
                # Bitrate tabana indi: daha düşük çözünürlük aynı bitte daha okunur.
                kbps = yeni_kbps
                i += 1
            log(f"⚠️ Analiz kopyası {mb:.1f} MB > {maks_mb:.0f} MB; "
                f"daha küçük kademe deneniyor (video {kbps} kbps).")

        if not en_iyi:
            bilgi["neden"] = "kopya üretilemedi"
            log("⚠️ Analiz kopyası üretilemedi; Gemini'ye orijinal video gönderilecek.")
            return None, bilgi

        if en_iyi[1] > maks_mb:
            bilgi["asildi"] = True
            log(f"⚠️ Analiz kopyası {en_iyi[1]:.1f} MB, hedef {maks_mb:.0f} MB sınırını aşıyor "
                f"({bilgi['deneme']} kademe denendi); bu kopya Gemini'ye satır içi değil "
                "Files API ile gönderilecek.")
        else:
            log(f"🧪 Gemini analiz kopyası hazır: {bilgi['genislik'] or 'orijinal'} genişlik | "
                f"{en_iyi[1]:.1f} MB ≤ {maks_mb:.0f} MB (orijinal {bilgi['orijinal_mb']:.1f} MB değişmedi).")
        bilgi["neden"] = "üretildi"
        return en_iyi[0], bilgi
    except Exception as exc:
        log(f"⚠️ Analiz kopyası atlandı: {type(exc).__name__}: {str(exc)[:160]}")
        if en_iyi:
            temp_dosya_temizle(en_iyi[0])
        bilgi["neden"] = f"hata: {type(exc).__name__}"
        return None, bilgi
